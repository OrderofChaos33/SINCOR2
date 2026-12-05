"""W-239 fix: durable treasury spend counter + SAL-1 audit chain.

W-239 (red-team PoC poc88) proved the daily cap was dead code:
``_daily_spent()`` summed only ``live_spend_success`` audit events —
an event nothing writes — so two armed live intents totaling $220
counted as $0, deleting the audit log reset the count, and ``status()``
always reported $0. These tests prove the replacement: a durable
counter store with atomic reservation (counts armed intents from the
moment they are taken, fails closed when unreadable), honest
``status()``, and SAL-1 chaining of the treasury audit log with the
legacy JSONL sealed by manifest.
"""
from __future__ import annotations

import json

import pytest

import sincor2.agents.treasury_execution_agent as tea
from sincor2.agents.treasury_spend_store import (
    DailyCapExceeded,
    TreasurySpendStore,
)
from sincor2.audit_chain import verify_chain
from sincor2.locked_store import LockedStoreError


@pytest.fixture
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(tea, "HALT_FILE", tmp_path / "HALT")
    monkeypatch.setattr(tea, "HALT_ARMED", tmp_path / "HALT.armed")
    monkeypatch.setattr(tea, "AUDIT_LOG", tmp_path / "audit.jsonl")
    monkeypatch.setattr(tea, "INTENT_QUEUE", tmp_path / "queue.jsonl")
    monkeypatch.setattr(tea, "SPEND_STORE", None)
    return tmp_path


# -- the counter store itself -----------------------------------------------------

def test_reserve_counts_immediately_and_blocks_over_cap(tmp_path):
    store = TreasurySpendStore(tmp_path / "spend.json")
    entry = store.reserve(110.0, daily_cap_usd=150.0)
    assert entry["status"] == "reserved"
    assert store.spent_today_usd() == 110.0
    with pytest.raises(DailyCapExceeded):
        store.reserve(50.0, daily_cap_usd=150.0)
    # The refused reservation recorded nothing.
    assert store.spent_today_usd() == 110.0
    store.reserve(40.0, daily_cap_usd=150.0)
    assert store.spent_today_usd() == 150.0


def test_reservation_is_atomic_across_instances(tmp_path):
    path = tmp_path / "spend.json"
    one = TreasurySpendStore(path)
    two = TreasurySpendStore(path)
    one.reserve(100.0, daily_cap_usd=150.0)
    # A second process/instance sees the first one's reservation.
    assert two.spent_today_usd() == 100.0
    with pytest.raises(DailyCapExceeded):
        two.reserve(100.0, daily_cap_usd=150.0)
    two.reserve(50.0, daily_cap_usd=150.0)
    assert one.spent_today_usd() == 150.0


def test_reservation_lifecycle_counting(tmp_path):
    store = TreasurySpendStore(tmp_path / "spend.json")
    r1 = store.reserve(30.0, daily_cap_usd=150.0)
    r2 = store.reserve(20.0, daily_cap_usd=150.0)
    r3 = store.reserve(10.0, daily_cap_usd=150.0)
    store.settle(r1["id"])            # confirmed spend: still counts
    store.mark_unreconciled(r2["id"])  # ambiguous: still counts
    store.release(r3["id"])           # definite non-spend: stops counting
    assert store.spent_today_usd() == 50.0
    with pytest.raises(ValueError):
        store.release(r1["id"])  # a settled spend cannot be released


def test_record_spend_counts_without_reservation(tmp_path):
    store = TreasurySpendStore(tmp_path / "spend.json")
    store.record_spend(25.0, meta={"kind": "adapter_settled"})
    assert store.spent_today_usd() == 25.0


def test_corrupt_store_fails_closed_never_zero(tmp_path):
    path = tmp_path / "spend.json"
    path.write_text("{not json", encoding="utf-8")
    store = TreasurySpendStore(path)
    with pytest.raises(LockedStoreError):
        store.spent_today_usd()
    with pytest.raises(LockedStoreError):
        store.reserve(10.0, daily_cap_usd=150.0)


# -- agent wiring -------------------------------------------------------------------

def test_daily_spent_reads_store_not_audit_log(_isolated):
    assert tea._daily_spent() == 0.0
    tea._spend_store().reserve(42.0, daily_cap_usd=150.0)
    assert tea._daily_spent() == 42.0
    # The old failure mode: hand-written audit events change nothing.
    tea.AUDIT_LOG.write_text(
        '{"ts": "2099-01-01", "event": "live_spend_success", "usd": 999}\n')
    assert tea._daily_spent() == 42.0


def test_status_reports_true_counted_figure(_isolated):
    agent = tea.TreasuryExecutionAgent()
    assert agent.status()["spent_today_usd"] == 0.0
    tea._spend_store().record_spend(12.5)
    status = agent.status()
    assert status["spent_today_usd"] == 12.5
    assert status["spend_store_error"] is None
    assert status["execute_live_env"] is False  # default stays OFF


def test_status_with_corrupt_store_reports_unknown_not_zero(_isolated):
    tea._spend_store_path().write_text("{corrupt", encoding="utf-8")
    status = tea.TreasuryExecutionAgent().status()
    assert status["spent_today_usd"] is None
    assert status["spend_store_error"]


def test_run_cycle_fails_closed_when_counter_unreadable(_isolated, monkeypatch):
    tea._spend_store_path().write_text("{corrupt", encoding="utf-8")
    agent = tea.TreasuryExecutionAgent()
    res = agent.run_cycle(force_capital=500.0)
    assert res.success is False
    assert res.mode == "blocked"
    assert "spend counter unavailable" in (res.error or "")


def test_queued_intents_do_not_count_as_spend(_isolated, monkeypatch):
    # EXECUTE_LIVE off: intents queue, nothing is armed, nothing counts.
    monkeypatch.setattr(tea, "EXECUTE_LIVE", False)
    monkeypatch.setattr(
        tea.TreasuryExecutionAgent, "plan",
        lambda self, capital_usd=None: {
            "allocations": [{"strategy_id": "shared_liq_vault",
                             "capital_usd": 500.0}],
            "expected_blended_apr": 0.0, "fee_to_treasury_bps": 10})
    monkeypatch.setattr(tea, "_import_record_inflow",
                        lambda: (lambda *a, **k: None))
    agent = tea.TreasuryExecutionAgent()
    res = agent.run_cycle(force_capital=500.0)
    assert res.mode == "intent_queue"
    assert tea._daily_spent() == 0.0


# -- full-loop integration: armed cycle, spend cycle, cap refusal, chain -------------

def _live_agent(monkeypatch):
    monkeypatch.setattr(tea, "EXECUTE_LIVE", True)
    monkeypatch.setenv("ONCHAIN_EXECUTOR_PRIVATE_KEY", "0x" + "11" * 32)
    monkeypatch.setattr(tea, "_check_money_effect",
                        lambda **kw: (True, "stub-allow"))
    monkeypatch.setattr(
        tea.TreasuryExecutionAgent, "plan",
        lambda self, capital_usd=None: {
            "allocations": [{"strategy_id": "shared_liq_vault",
                             "capital_usd": 500.0}],
            "expected_blended_apr": 0.0, "fee_to_treasury_bps": 10})
    monkeypatch.setattr(tea, "_import_record_inflow",
                        lambda: (lambda *a, **k: None))
    return tea.TreasuryExecutionAgent()


def test_full_loop_armed_cycles_hit_cap_and_chain_verifies(
        _isolated, monkeypatch):
    # A legacy pre-chain audit log exists: it gets sealed, not rewritten.
    tea.AUDIT_LOG.write_text(
        '{"ts": "2026-01-01T00:00:00+00:00", "event": "legacy_event"}\n')
    agent = _live_agent(monkeypatch)
    assert agent.is_live_capable()

    # Cycle 1: $500 plan capped to the $110 single-tx max, armed live.
    r1 = agent.run_cycle(force_capital=500.0)
    assert r1.mode == "live", r1.error
    assert r1.intents_queued == 1
    assert tea._daily_spent() == 110.0  # PoC case B: was $0 before the fix
    assert agent.status()["spent_today_usd"] == 110.0

    # Cycle 2: only $40 of the $150 daily cap remains; the intent arms
    # at $40 and the counter reaches the cap exactly.
    r2 = agent.run_cycle(force_capital=500.0)
    assert r2.mode == "live", r2.error
    assert tea._daily_spent() == 150.0

    # Cycle 3: the cap refuses — the PoC's second-cycle bypass is closed.
    r3 = agent.run_cycle(force_capital=500.0)
    assert r3.success is False
    assert r3.mode == "blocked"
    assert "daily cap" in (r3.error or "")

    # Deleting the legacy audit log no longer resets anything (PoC C).
    tea.AUDIT_LOG.unlink()
    assert tea._daily_spent() == 150.0
    assert agent.status()["spent_today_usd"] == 150.0

    # The audit chain verifies end to end, genesis seal first.
    report = verify_chain(_isolated, "treasury-exec")
    assert report.ok, report.breaks
    segments = sorted(_isolated.glob("treasury-exec-*.jsonl"))
    entries = [json.loads(ln) for seg in segments
               for ln in seg.read_text().splitlines() if ln.strip()]
    events = [e["event"] for e in entries]
    assert events[0] == "chain.genesis"
    assert events.count("live_intent_armed") == 2
    assert "blocked_daily_cap" in events
    armed = [e for e in entries if e["event"] == "live_intent_armed"]
    assert all(e["detail"]["reservation_id"].startswith("tsr-")
               for e in armed)
    assert armed[0]["detail"]["allocation"]["capital_usd"] == "110.00"
    genesis_manifest = json.loads(
        (_isolated / "treasury-exec-genesis-manifest.json").read_text())
    assert genesis_manifest["line_count"] == 1
