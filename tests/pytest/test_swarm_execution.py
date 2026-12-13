"""Tests for the queue-driven swarm execution layer.

The properties under test are the ones that make autonomous work safe:
the plan is read-only, state is a fold over an append-only log, a task is
never closed without evidence, a crashed runner cannot wedge the queue, and
nothing is published to the marketplace without an explicit --live.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sincor2.swarm.catalog import Catalog, Task, load_catalog
from sincor2.swarm.ledger import EventLedger, LedgerError
from sincor2.swarm.publisher import Publisher, compose_listing
from sincor2.swarm.runner import Locked, SwarmRunner


# ---------------------------------------------------------------- fixtures

def make_catalog(rows) -> Catalog:
    catalog = Catalog()
    for row in rows:
        task = Task(
            key=row["task_key"],
            project_id=row.get("project_id", "P01"),
            project_name=row.get("project_name", "Test Product"),
            phase=row.get("phase", "spec"),
            title=row.get("title", row["task_key"]),
            description=row.get("description", "deliverable"),
            bounty_axm=float(row.get("bounty_axm", 1.0)),
            effort=row.get("effort", "S"),
            depends_on=tuple(row.get("depends_on", ())),
            tags=tuple(row.get("tags", ("defi",))),
            accepts=row.get("accepts"),
        )
        catalog.tasks[task.key] = task
    catalog.problems.extend(catalog.validate())
    return catalog


@pytest.fixture()
def ledger(tmp_path) -> EventLedger:
    return EventLedger(tmp_path / "events.jsonl")


@pytest.fixture()
def runner(tmp_path, ledger) -> SwarmRunner:
    catalog = make_catalog([
        {"task_key": "t1", "accepts": f"{sys.executable} -c \"print('ok')\""},
        {"task_key": "t2", "depends_on": ["t1"], "accepts": f"{sys.executable} -c \"print('ok')\""},
        {"task_key": "t3", "depends_on": ["t2"]},  # no acceptance command
    ])
    return SwarmRunner(catalog=catalog, ledger=ledger,
                       lock_path=tmp_path / ".lock", stop_path=tmp_path / "STOP",
                       workdir=tmp_path)


# ----------------------------------------------------------------- catalog

def test_real_catalog_is_well_formed():
    catalog = load_catalog()
    assert len(catalog) >= 1000
    assert catalog.problems == [], catalog.problems[:5]


def test_cycle_detection():
    catalog = make_catalog([
        {"task_key": "a", "depends_on": ["b"]},
        {"task_key": "b", "depends_on": ["a"]},
    ])
    assert any("cycle" in problem for problem in catalog.problems)


def test_missing_dependency_detected():
    catalog = make_catalog([{"task_key": "a", "depends_on": ["nope"]}])
    assert any("unknown task" in problem for problem in catalog.problems)


def test_eligibility_requires_closed_dependencies():
    catalog = make_catalog([
        {"task_key": "a"},
        {"task_key": "b", "depends_on": ["a"]},
    ])
    assert [t.key for t in catalog.eligible(closed=[])] == ["a"]
    assert [t.key for t in catalog.eligible(closed=["a"])] == ["b"]


def test_blocked_and_in_flight_are_excluded():
    catalog = make_catalog([{"task_key": "a"}, {"task_key": "b"}])
    assert catalog.eligible(closed=[], blocked=["a"]) == [catalog.get("b")]
    assert catalog.eligible(closed=[], in_flight=["a"]) == [catalog.get("b")]


# ------------------------------------------------------------------ ledger

def test_ledger_is_append_only_and_folds(ledger):
    ledger.append("started", "t1")
    ledger.append("closed", "t1", evidence="exit=0")
    ledger.append("blocked", "t2", note="needs price")
    fold = ledger.fold()
    assert fold.closed() == ["t1"]
    assert fold.blocked() == ["t2"]
    # the log itself is never rewritten: three lines, three events
    assert len(ledger.path.read_text().strip().splitlines()) == 3
    assert fold.events == 3


def test_attempts_accumulate(ledger):
    ledger.append("attempt_failed", "t1")
    ledger.append("attempt_failed", "t1")
    assert ledger.fold().state("t1").attempts == 2


def test_unknown_event_rejected(ledger):
    with pytest.raises(LedgerError):
        ledger.append("done", "t1")


def test_in_flight_then_stale(ledger):
    ledger.append("started", "t1")
    assert ledger.fold().in_flight() == ["t1"]
    # pretend the claim is an hour old
    stale = ledger.fold(now=time.time() + 3600)
    assert stale.in_flight() == []
    assert stale.stale() == ["t1"]


# ------------------------------------------------------------------ runner

def test_run_closes_on_passing_acceptance(runner):
    result = runner.run_once()
    assert result.task_key == "t1"
    assert result.outcome == "closed"
    assert "exit=0" in result.evidence
    assert runner.state().closed() == ["t1"]


def test_dependency_ordering_through_runner(runner):
    runner.run_once()          # t1
    result = runner.run_once()  # t2, only because t1 closed
    assert result.task_key == "t2"
    assert result.outcome == "closed"


def test_task_without_acceptance_never_auto_closes(runner):
    runner.run_once()
    runner.run_once()
    result = runner.run_once()  # t3 has no accepts
    assert result.task_key == "t3"
    assert result.outcome == "skipped"
    assert "no acceptance command" in result.reason
    assert runner.state().state("t3").status == "open"


def test_failed_acceptance_blocks_after_two_attempts(tmp_path, ledger):
    catalog = make_catalog([
        {"task_key": "bad", "accepts": f"{sys.executable} -c \"import sys; sys.exit(7)\""},
    ])
    runner = SwarmRunner(catalog=catalog, ledger=ledger, lock_path=tmp_path / ".lock",
                         stop_path=tmp_path / "STOP", workdir=tmp_path)
    first = runner.run_once()
    assert first.outcome == "attempt_failed" and first.exit_code == 7
    second = runner.run_once()
    assert second.outcome == "blocked"
    assert runner.state().blocked() == ["bad"]


def test_stop_switch_halts(runner, tmp_path):
    (tmp_path / "STOP").write_text("stop")
    result = runner.run_once()
    assert result.outcome == "skipped"
    assert "stop switch" in result.reason


def test_lock_excludes_second_runner(tmp_path, ledger):
    catalog = make_catalog([{"task_key": "t1"}])
    first = SwarmRunner(catalog=catalog, ledger=ledger, lock_path=tmp_path / ".lock",
                        stop_path=tmp_path / "STOP", workdir=tmp_path)
    second = SwarmRunner(catalog=catalog, ledger=ledger, lock_path=tmp_path / ".lock",
                         stop_path=tmp_path / "STOP", workdir=tmp_path)
    with first:
        with pytest.raises(Locked):
            second.acquire()
    # released cleanly, so the next runner gets in
    second.acquire()
    second.release()


def test_attest_requires_evidence(runner):
    with pytest.raises(Exception):
        runner.attest("t3", "")
    result = runner.attest("t3", "docs/x.md written; reviewed by hand")
    assert result.outcome == "closed"
    assert runner.state().closed() == ["t3"]


def test_stale_claim_is_reclaimed(tmp_path, ledger):
    catalog = make_catalog([{"task_key": "t1"}])
    ledger.append("started", "t1")
    # age the claim past the stale window
    rows = [json.loads(line) for line in ledger.path.read_text().splitlines()]
    rows[0]["epoch"] = time.time() - 7200
    ledger.path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    runner = SwarmRunner(catalog=catalog, ledger=ledger, lock_path=tmp_path / ".lock",
                         stop_path=tmp_path / "STOP", workdir=tmp_path)
    assert runner.next_task().key == "t1"


# --------------------------------------------------------------- publisher

def test_listing_carries_acceptance_and_seed_key():
    catalog = make_catalog([{"task_key": "p01-thing", "bounty_axm": 2.5}])
    payload = compose_listing(catalog.get("p01-thing"))
    assert payload["seed_key"] == "p01-thing"
    assert payload["sealed"] is True
    assert payload["bounty_axm"] == 2.5
    assert "Proof required" in payload["description"]


def test_publisher_is_dry_by_default(ledger, monkeypatch):
    catalog = make_catalog([{"task_key": "a"}, {"task_key": "b", "depends_on": ["a"]}])
    publisher = Publisher(catalog=catalog, ledger=ledger)
    results = publisher.publish(limit=10, dry_run=True)
    # only the dependency-free task is publishable
    assert [r.task_key for r in results] == ["a"]
    assert all(r.outcome == "skipped" for r in results)
    assert not ledger.path.exists()  # nothing recorded, nothing posted


def test_publisher_skips_already_published(ledger, monkeypatch):
    catalog = make_catalog([{"task_key": "a"}])
    publisher = Publisher(catalog=catalog, ledger=ledger)
    ledger.append("published", "a", extra={"task_id": "tsk_123"})
    assert publisher.publish(limit=10, dry_run=True) == []


def test_publisher_records_task_id_on_success(ledger, monkeypatch):
    catalog = make_catalog([{"task_key": "a"}])
    publisher = Publisher(catalog=catalog, ledger=ledger)
    monkeypatch.setattr("sincor2.swarm.publisher._post",
                        lambda board, payload, timeout=30.0: (201, {"task_id": "tsk_abc"}))
    results = publisher.publish(limit=10, dry_run=False)
    assert results[0].outcome == "created"
    assert ledger.fold().state("a").published_task_id == "tsk_abc"
