"""Tests for the swarm execution layer (src/sincor2/swarm).

Self-contained: no app imports. Synthetic catalogs and state live in tmp
dirs; the real catalog test reads liveness/defi_catalog read-only.
Run with --noconftest.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from sincor2.swarm import events as events_mod
from sincor2.swarm.catalog import Catalog, CatalogError, load_catalog
from sincor2.swarm.cli import main as cli_main
from sincor2.swarm.publish import compose_payload, eligible_keys, publish
from sincor2.swarm.runner import FAILED, NO_ACCEPTS, CLOSED, Refusal, Runner
from sincor2.swarm.state import fold, is_startable

T0 = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)


def make_task(key, project="P01", deps=None, bounty=1.0, accepts=None):
    task = {
        "task_key": key,
        "project_id": project,
        "project_name": f"Project {project}",
        "phase": "spec",
        "title": f"Title {key}",
        "description": f"Deliverable: {key}. Acceptance criteria: it works.",
        "skill": key,
        "tags": ["test"],
        "bounty_axm": bounty,
        "effort": "S",
        "depends_on": list(deps or []),
    }
    if accepts is not None:
        task["accepts"] = accepts
    return task


def write_catalog(tmp_path, tasks, name="catalog"):
    catalog_dir = tmp_path / name
    catalog_dir.mkdir(exist_ok=True)
    (catalog_dir / "tasks.json").write_text(json.dumps(tasks), encoding="utf-8")
    return catalog_dir


def make_runner(tmp_path, tasks):
    catalog_dir = write_catalog(tmp_path, tasks)
    catalog = load_catalog(catalog_dir)
    return Runner(catalog, tmp_path / "state")


class FakePublisher:
    def __init__(self):
        self.calls = []

    def publish(self, payload):
        self.calls.append(payload)
        return f"tsk_fake_{len(self.calls)}"


# ---------------------------------------------------------------- catalog

def test_real_catalog_loads_and_validates():
    catalog = load_catalog(REPO_ROOT / "liveness" / "defi_catalog")
    assert len(catalog) == 1000
    assert len(catalog.by_product()) == 26
    assert catalog.total_bounty == 1628.5


def test_duplicate_key_rejected(tmp_path):
    catalog_dir = write_catalog(tmp_path, [make_task("a"), make_task("a")])
    with pytest.raises(CatalogError, match="duplicate"):
        load_catalog(catalog_dir)


def test_missing_dependency_rejected(tmp_path):
    catalog_dir = write_catalog(tmp_path, [make_task("a", deps=["ghost"])])
    with pytest.raises(CatalogError, match="ghost"):
        load_catalog(catalog_dir)


def test_cycle_rejected(tmp_path):
    tasks = [make_task("a", deps=["b"]), make_task("b", deps=["a"])]
    catalog_dir = write_catalog(tmp_path, tasks)
    with pytest.raises(CatalogError, match="cycle"):
        load_catalog(catalog_dir)


def test_catalog_object_form_and_depth(tmp_path):
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    tasks = [
        make_task("a"),
        make_task("b", deps=["a"]),
        make_task("c", deps=["b"]),
    ]
    (catalog_dir / "x.json").write_text(
        json.dumps({"tasks": tasks}), encoding="utf-8"
    )
    catalog = load_catalog(catalog_dir)
    assert catalog.depth("a") == 0
    assert catalog.depth("b") == 1
    assert catalog.depth("c") == 2
    assert catalog.total_bounty == 3.0


# ------------------------------------------------------------------- fold

def test_fold_close_block_unblock(tmp_path):
    runner = make_runner(tmp_path, [make_task("a"), make_task("b")])
    runner.block("a", "needs a decision", now=T0)
    states = runner.states(now=T0)
    assert states["a"].status == "blocked"
    assert states["a"].reason == "needs a decision"
    runner.unblock("a", now=T0)
    states = runner.states(now=T0)
    assert states["a"].status == "open"
    runner.close("b", "built it, tests pass", now=T0)
    states = runner.states(now=T0)
    assert states["b"].status == "closed"
    assert states["b"].evidence == "built it, tests pass"
    assert states["b"].via == "attest"


def test_claim_staleness_with_injected_now(tmp_path):
    runner = make_runner(tmp_path, [make_task("a")])
    runner.claim("a", "alice", now=T0)
    states = runner.states(now=T0 + timedelta(minutes=10))
    assert not is_startable(runner.catalog, states, "a",
                            now=T0 + timedelta(minutes=10))
    states = runner.states(now=T0 + timedelta(minutes=31))
    assert is_startable(runner.catalog, states, "a",
                        now=T0 + timedelta(minutes=31))


def test_closed_is_terminal(tmp_path):
    runner = make_runner(tmp_path, [make_task("a")])
    runner.close("a", "done, verified", now=T0)
    # Later raw events must not reopen a closed task.
    events_mod.append_event(
        tmp_path / "state",
        {"type": "released", "task_key": "a", "ts": T0.isoformat()},
    )
    events_mod.append_event(
        tmp_path / "state",
        {"type": "blocked", "task_key": "a", "reason": "late",
         "ts": T0.isoformat()},
    )
    states = runner.states(now=T0)
    assert states["a"].status == "closed"
    with pytest.raises(Refusal):
        runner.block("a", "too late", now=T0)


# ------------------------------------------------------------------- next

def test_next_respects_dependency_gating_and_is_deterministic(tmp_path):
    tasks = [make_task("b-task", deps=["a-task"]), make_task("a-task"),
             make_task("c-task", project="P02")]
    runner = make_runner(tmp_path, tasks)
    first = runner.next_task(now=T0)
    # P01 sorts before P02; within P01 the dep (depth 0) beats its dependent.
    assert first["task_key"] == "a-task"
    assert runner.next_task(now=T0)["task_key"] == "a-task"
    runner.close("a-task", "evidence", now=T0)
    assert runner.next_task(now=T0)["task_key"] == "b-task"


# ------------------------------------------------------------------ close

def test_close_refusals(tmp_path):
    tasks = [make_task("a"), make_task("b", deps=["a"])]
    runner = make_runner(tmp_path, tasks)
    with pytest.raises(Refusal):
        runner.close("a", "   ", now=T0)  # whitespace-only evidence
    with pytest.raises(Refusal):
        runner.close("a", "", now=T0)
    with pytest.raises(Refusal) as excinfo:
        runner.close("b", "real evidence", now=T0)
    assert "a" in str(excinfo.value)  # names the unclosed dependency
    runner.close("a", "real evidence", now=T0)
    runner.close("b", "real evidence", now=T0)
    with pytest.raises(Refusal):
        runner.close("b", "again", now=T0)  # double close


def test_block_refusals(tmp_path):
    runner = make_runner(tmp_path, [make_task("a")])
    with pytest.raises(Refusal):
        runner.block("a", "  ", now=T0)
    runner.close("a", "evidence", now=T0)
    with pytest.raises(Refusal):
        runner.block("a", "reason", now=T0)


# -------------------------------------------------------------------- run

def test_run_with_passing_accepts_closes_via_accepts(tmp_path):
    cmd = f'"{sys.executable}" -c "import sys; sys.exit(0)"'
    runner = make_runner(tmp_path, [make_task("a", accepts=cmd)])
    result = runner.run("a", now=T0)
    assert result.code == CLOSED
    assert result.exit_code == 0
    states = runner.states(now=T0)
    assert states["a"].status == "closed"
    assert states["a"].via == "accepts"
    assert cmd in states["a"].evidence


def test_run_with_failing_accepts_leaves_open_and_releases(tmp_path):
    cmd = f'"{sys.executable}" -c "import sys; sys.exit(1)"'
    runner = make_runner(tmp_path, [make_task("a", accepts=cmd)])
    result = runner.run("a", now=T0)
    assert result.code == FAILED
    assert result.exit_code == 1
    states = runner.states(now=T0)
    assert states["a"].status == "open"
    assert states["a"].owner is None  # claim released
    # And it can be claimed again right away.
    runner.claim("a", "bob", now=T0)


def test_run_without_accepts_returns_no_accepts(tmp_path):
    runner = make_runner(tmp_path, [make_task("a")])
    result = runner.run("a", now=T0)
    assert result.code == NO_ACCEPTS
    states = runner.states(now=T0)
    assert states["a"].status == "open"
    assert states["a"].owner is None  # claim released, nothing else recorded
    types = [e["type"] for e in events_mod.read_events(tmp_path / "state")]
    assert types == ["claimed", "released"]


def test_run_picks_next_task(tmp_path):
    cmd = f'"{sys.executable}" -c "import sys; sys.exit(0)"'
    tasks = [make_task("a", accepts=cmd), make_task("b", deps=["a"])]
    runner = make_runner(tmp_path, tasks)
    result = runner.run(now=T0)
    assert result.task_key == "a"
    assert result.code == CLOSED


# ------------------------------------------------------------------ claim

def test_claim_race_semantics(tmp_path):
    runner = make_runner(tmp_path, [make_task("a")])
    runner.claim("a", "alice", now=T0)
    with pytest.raises(Refusal) as excinfo:
        runner.claim("a", "bob", now=T0 + timedelta(minutes=5))
    assert "alice" in str(excinfo.value)
    # After the claim goes stale, a reclaim succeeds.
    runner.claim("a", "bob", now=T0 + timedelta(minutes=31))
    states = runner.states(now=T0 + timedelta(minutes=31))
    assert states["a"].owner == "bob"


def test_claim_refuses_blocked_and_closed(tmp_path):
    runner = make_runner(tmp_path, [make_task("a"), make_task("b")])
    runner.block("a", "waiting", now=T0)
    with pytest.raises(Refusal):
        runner.claim("a", "alice", now=T0)
    runner.close("b", "evidence", now=T0)
    with pytest.raises(Refusal):
        runner.claim("b", "alice", now=T0)


# ---------------------------------------------------------------- publish

def test_publish_eligibility_and_payload(tmp_path):
    tasks = [make_task("a"), make_task("b", deps=["a"]), make_task("c")]
    runner = make_runner(tmp_path, tasks)
    states = runner.states(now=T0)
    # b's dep is open, so only a and c are eligible.
    assert eligible_keys(runner.catalog, states) == ["a", "c"]
    payload = compose_payload(runner.catalog.get("a"))
    assert payload["seed_key"] == "a"
    assert payload["task_key"] == "a"
    assert payload["proof_requirement"] == "PR + test command + output"
    runner.close("a", "evidence", now=T0)
    states = runner.states(now=T0)
    # a is closed (not publishable); b's deps are now all closed.
    assert eligible_keys(runner.catalog, states) == ["b", "c"]


def test_publish_dry_run_records_nothing(tmp_path):
    runner = make_runner(tmp_path, [make_task("a")])
    results = publish(runner, live=False, now=T0)
    assert len(results) == 1
    assert events_mod.read_events(tmp_path / "state") == []


def test_publish_live_records_and_never_recomposes(tmp_path):
    runner = make_runner(tmp_path, [make_task("a"), make_task("b")])
    fake = FakePublisher()
    results = publish(runner, live=True, publisher=fake, now=T0)
    assert len(results) == 2
    assert results[0]["market_task_id"] == "tsk_fake_1"
    states = runner.states(now=T0)
    assert states["a"].published is True
    assert states["a"].market_task_id == "tsk_fake_1"
    # Second run: already-published tasks are never composed again.
    fake2 = FakePublisher()
    results2 = publish(runner, live=True, publisher=fake2, now=T0)
    assert results2 == []
    assert fake2.calls == []


def test_publish_limit(tmp_path):
    runner = make_runner(tmp_path, [make_task("a"), make_task("b")])
    results = publish(runner, limit=1, live=False, now=T0)
    assert len(results) == 1


# -------------------------------------------------------------------- CLI

def test_cli_end_to_end(tmp_path, capsys):
    catalog_dir = write_catalog(
        tmp_path, [make_task("a"), make_task("b", deps=["a"])]
    )
    state_dir = tmp_path / "state"
    base = ["--catalog-dir", str(catalog_dir), "--state-dir", str(state_dir)]

    assert cli_main(base + ["status"]) == 0
    out = capsys.readouterr().out
    assert "P01" in out and "total=2" in out

    assert cli_main(base + ["next"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "a"
    assert json.loads(out[out.index("{"):])["task_key"] == "a"

    # Closing b before a is refused and exits nonzero.
    assert cli_main(base + ["close", "b", "--evidence", "x"]) == 1
    capsys.readouterr()
    assert cli_main(base + ["close", "a", "--evidence", "built and checked"]) == 0
    capsys.readouterr()
    assert cli_main(base + ["close", "b", "--evidence", "built and checked"]) == 0
    capsys.readouterr()

    assert cli_main(base + ["block", "a", "--reason", "x"]) == 1  # closed
    capsys.readouterr()

    assert cli_main(base + ["status"]) == 0
    out = capsys.readouterr().out
    assert "closed=2" in out
    assert "1628.5" not in out  # synthetic bounty total is 2.0
    assert "/ 2.0 AXM" in out or "/ 2 AXM" in out


def test_cli_block_unblock_roundtrip(tmp_path, capsys):
    catalog_dir = write_catalog(tmp_path, [make_task("a")])
    state_dir = tmp_path / "state"
    base = ["--catalog-dir", str(catalog_dir), "--state-dir", str(state_dir)]
    assert cli_main(base + ["block", "a", "--reason", "needs input"]) == 0
    capsys.readouterr()
    assert cli_main(base + ["next"]) == 1  # blocked: nothing startable
    capsys.readouterr()
    assert cli_main(base + ["unblock", "a"]) == 0
    capsys.readouterr()
    assert cli_main(base + ["next"]) == 0
    capsys.readouterr()


# ------------------------------------------------------------- append-only

def test_events_file_is_append_only_in_behavior(tmp_path):
    runner = make_runner(tmp_path, [make_task("a"), make_task("b")])
    runner.claim("a", "alice", now=T0)
    runner.close("a", "evidence", now=T0)
    path = events_mod.events_path(tmp_path / "state")
    first_bytes = path.read_bytes()
    first_lines = first_bytes.decode("utf-8").splitlines()
    assert len(first_lines) == 2

    runner.block("b", "reason", now=T0)
    runner.unblock("b", now=T0)
    later_bytes = path.read_bytes()
    later_lines = later_bytes.decode("utf-8").splitlines()
    assert len(later_lines) == 4
    assert later_bytes.startswith(first_bytes)  # earlier lines byte-identical
    assert later_lines[:2] == first_lines


def test_fold_ignores_events_for_unknown_tasks(tmp_path):
    runner = make_runner(tmp_path, [make_task("a")])
    events_mod.append_event(
        tmp_path / "state",
        {"type": "closed", "task_key": "ghost", "evidence": "x",
         "ts": T0.isoformat()},
    )
    states = fold(runner.catalog, events_mod.read_events(tmp_path / "state"),
                  now=T0)
    assert states["a"].status == "open"
