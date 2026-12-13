"""Tests for the Layer 3 escalation dispatcher (src/sincor2/healing).

Implements build item 2 of ~/workspace/org/SELF-HEALING-ARCHITECTURE-2026-12-13.md:
the swarm-escalation layer that takes over a fault Layer 2 could not heal.

Self-contained: no app imports. All state lives in tmp dirs.
Run with --noconftest.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from sincor2.healing.bounds import NeverTouchViolation, check_action
from sincor2.healing.dispatcher import Dispatcher, EscalationError
from sincor2.healing.drill import run_drill
from sincor2.healing.faults import fault_from_dict
from sincor2.healing.log import ReceiptError, append_receipt, read_receipts, verify_receipt
from sincor2.healing.triggers import (
    TRIGGER_AGE_EXCEEDED,
    TRIGGER_LAYER2_EXHAUSTED,
    TRIGGER_UNKNOWN_CLASS,
    TRIGGER_WITNESS_SILENCE,
    evaluate_triggers,
)
from sincor2.healing.cli import main as cli_main

T0 = datetime(2026, 12, 13, 18, 0, 0, tzinfo=timezone.utc)
KEY = b"test-verifier-key-0123456789abcdef"
OWNERS = {"diagnoser": "diag-1", "fixer": "fix-1", "verifier": "ver-1",
          "second_reviewer": "rev-1"}


def make_fault(**overrides):
    base = {
        "fault_id": "flt-001",
        "component": "widget-loop",
        "fault_class": "wedged_pass",
        "first_seen": T0.isoformat(),
        "last_seen": T0.isoformat(),
        "cadence_window_s": 600,
        "layer2_attempts": 0,
        "healed": False,
        "has_repair_path": True,
        "path": "other",
        "evidence": "pass exited 1 three runs running",
        "source": "loop-health",
    }
    base.update(overrides)
    return fault_from_dict(base)


def make_dispatcher(tmp_path):
    return Dispatcher(tmp_path / "state", healing_log_path=tmp_path / "healing-log.jsonl",
                      verifier_key=KEY)


# ---------------------------------------------------------------- triggers

def test_trigger_layer2_exhausted_fires_at_two_attempts():
    fault = make_fault(layer2_attempts=2)
    assert TRIGGER_LAYER2_EXHAUSTED in evaluate_triggers(fault, T0)


def test_trigger_layer2_does_not_fire_below_two_attempts():
    fault = make_fault(layer2_attempts=1)
    assert evaluate_triggers(fault, T0) == []


def test_trigger_age_exceeded_fires_past_double_cadence():
    fault = make_fault(first_seen=(T0 - timedelta(seconds=1201)).isoformat())
    assert TRIGGER_AGE_EXCEEDED in evaluate_triggers(fault, T0)


def test_trigger_age_does_not_fire_inside_double_cadence():
    fault = make_fault(first_seen=(T0 - timedelta(seconds=1199)).isoformat())
    assert evaluate_triggers(fault, T0) == []


def test_trigger_unknown_fault_class_fires_immediately():
    fault = make_fault(fault_class="unknown", has_repair_path=False)
    assert TRIGGER_UNKNOWN_CLASS in evaluate_triggers(fault, T0)


def test_trigger_witness_silence_fires_past_lateness_budget():
    fault = make_fault(silent_for_s=3600, lateness_budget_s=1800)
    assert TRIGGER_WITNESS_SILENCE in evaluate_triggers(fault, T0)


def test_trigger_witness_silence_quiet_within_budget():
    fault = make_fault(silent_for_s=900, lateness_budget_s=1800)
    assert evaluate_triggers(fault, T0) == []


def test_healed_fault_never_triggers():
    fault = make_fault(layer2_attempts=5, healed=True, fault_class="unknown",
                       has_repair_path=False, silent_for_s=99999, lateness_budget_s=1,
                       first_seen=(T0 - timedelta(days=2)).isoformat())
    assert evaluate_triggers(fault, T0) == []


# ------------------------------------------------------------------ bounds

@pytest.mark.parametrize("kind", [
    "spend", "delete", "deploy", "arm_executor", "move_money", "sign_legal",
    "file_legal", "phone_code", "override_execution_risk", "merge",
    "memory_write", "withdraw",
])
def test_never_touch_actions_refused(kind):
    with pytest.raises(NeverTouchViolation):
        check_action({"kind": kind, "description": "nope"})


@pytest.mark.parametrize("kind", [
    "restart", "reinstall", "rerun_pass", "state_repair", "config_repair",
    "branch_patch", "redispatch", "snapshot_state",
])
def test_allowed_actions_pass(kind):
    check_action({"kind": kind, "description": "fine"})


def test_unknown_action_kind_fails_closed():
    with pytest.raises(NeverTouchViolation):
        check_action({"kind": "teleport", "description": "unknown"})


# -------------------------------------------------------------- dispatcher

def test_dispatch_creates_three_seat_swarm(tmp_path):
    d = make_dispatcher(tmp_path)
    created = d.evaluate([make_fault(layer2_attempts=2)], now=T0)
    assert len(created) == 1
    esc = created[0]
    assert esc.roles == ["diagnoser", "fixer", "verifier"]
    assert esc.trigger == TRIGGER_LAYER2_EXHAUSTED
    assert esc.deadline == T0 + timedelta(minutes=60)
    assert "60" in esc.kill_condition or "deadline" in esc.kill_condition


def test_dispatch_money_path_adds_second_reviewer(tmp_path):
    d = make_dispatcher(tmp_path)
    created = d.evaluate([make_fault(layer2_attempts=2, path="money")], now=T0)
    assert created[0].roles == ["diagnoser", "fixer", "verifier", "second_reviewer"]


def test_dispatch_security_path_adds_second_reviewer(tmp_path):
    d = make_dispatcher(tmp_path)
    created = d.evaluate([make_fault(layer2_attempts=3, path="security")], now=T0)
    assert "second_reviewer" in created[0].roles


def test_dispatch_dedupes_open_escalation(tmp_path):
    d = make_dispatcher(tmp_path)
    fault = make_fault(layer2_attempts=2)
    assert len(d.evaluate([fault], now=T0)) == 1
    assert d.evaluate([fault], now=T0 + timedelta(minutes=5)) == []


def test_dispatch_ignores_untriggered_fault(tmp_path):
    d = make_dispatcher(tmp_path)
    assert d.evaluate([make_fault(layer2_attempts=0)], now=T0) == []


def test_task_contracts_carry_kill_condition_and_expiry(tmp_path):
    d = make_dispatcher(tmp_path)
    created = d.evaluate([make_fault(layer2_attempts=2)], now=T0)
    contracts = [json.loads(line) for line in
                 (tmp_path / "state" / "tasks.jsonl").read_text().splitlines() if line]
    assert {c["role"] for c in contracts} == {"diagnoser", "fixer", "verifier"}
    for c in contracts:
        assert c["escalation_id"] == created[0].escalation_id
        assert c["kill_condition"]
        assert c["expires_at"] == created[0].deadline.isoformat()
        assert c["status"] == "queued"
        assert c["consumer"]


def test_claim_before_work_and_no_double_claim(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    d.claim(esc.escalation_id, "diagnoser", "diag-1", now=T0)
    with pytest.raises(EscalationError):
        d.claim(esc.escalation_id, "diagnoser", "diag-2", now=T0)


def test_claim_after_deadline_refused(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    with pytest.raises(EscalationError):
        d.claim(esc.escalation_id, "diagnoser", "diag-1",
                now=T0 + timedelta(minutes=61))


def test_claim_unknown_role_refused(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    with pytest.raises(EscalationError):
        d.claim(esc.escalation_id, "second_reviewer", "rev-1", now=T0)


# --------------------------------------------------------------- run_swarm

def _healthy_swarm(state):
    def diagnoser(ctx):
        return {"diagnosis": "derived counter diverged from journal"}

    def fixer(ctx, diagnosis):
        # Actions are data; the effect handler is the component adapter.
        return [{"kind": "state_repair", "description": "re-fold counter"}]

    def effect_handler(action):
        if action["kind"] == "state_repair":
            state["counter"] = 7

    def verifier(ctx):
        ok = state["counter"] == 7
        return {"method": "re-read component state", "result": "pass" if ok else "fail",
                "details": f"counter={state['counter']}"}
    return diagnoser, fixer, verifier, effect_handler


def test_run_swarm_heals_and_writes_verifier_signed_receipt(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    state = {"counter": -1}
    diag, fix, ver, eff = _healthy_swarm(state)
    receipt = d.run_swarm(esc.escalation_id, diagnoser=diag, fixer=fix, verifier=ver,
                          effect_handler=eff,
                          owners=OWNERS, state_probe=lambda: json.dumps(state).encode(),
                          now=T0 + timedelta(minutes=10))
    assert receipt["closing_state"] == "healed"
    assert receipt["signature"]["signer_role"] == "verifier"
    assert receipt["signature"]["signer"] == "ver-1"
    assert verify_receipt(receipt, KEY)
    assert receipt["before_hash"] != receipt["after_hash"]
    logged = read_receipts(tmp_path / "healing-log.jsonl")
    assert len(logged) == 1 and logged[0]["fault_id"] == "flt-001"
    for field in ("fault_id", "component", "trigger", "evidence", "actions",
                  "verification", "before_hash", "after_hash", "closing_state"):
        assert field in receipt


def test_run_swarm_verifier_fail_closes_still_stuck(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    diag, fix, _, eff = _healthy_swarm({"counter": 0})

    def verifier(ctx):
        return {"method": "re-read", "result": "fail", "details": "still diverged"}

    receipt = d.run_swarm(esc.escalation_id, diagnoser=diag, fixer=fix, verifier=verifier,
                          effect_handler=eff,
                          owners=OWNERS, state_probe=lambda: b"state",
                          now=T0 + timedelta(minutes=5))
    assert receipt["closing_state"] == "still_stuck"
    assert verify_receipt(receipt, KEY)


def test_run_swarm_forbidden_action_aborts_without_healing(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]

    def diagnoser(ctx):
        return {"diagnosis": "x"}

    def fixer(ctx, diagnosis):
        return [{"kind": "delete", "description": "delete the state file"}]

    def verifier(ctx):
        return {"method": "re-read", "result": "pass", "details": ""}

    with pytest.raises(NeverTouchViolation):
        d.run_swarm(esc.escalation_id, diagnoser=diagnoser, fixer=fixer,
                    verifier=verifier,
                    owners=OWNERS, state_probe=lambda: b"s", now=T0)
    assert read_receipts(tmp_path / "healing-log.jsonl") == []


def test_run_swarm_past_deadline_parks_with_receipt(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    diag, fix, ver, eff = _healthy_swarm({"counter": 0})
    receipt = d.run_swarm(esc.escalation_id, diagnoser=diag, fixer=fix, verifier=ver,
                          effect_handler=eff,
                          owners=OWNERS, state_probe=lambda: b"s",
                          now=T0 + timedelta(minutes=61))
    assert receipt["closing_state"] == "parked"
    assert verify_receipt(receipt, KEY)
    assert read_receipts(tmp_path / "healing-log.jsonl")[0]["closing_state"] == "parked"


def test_money_path_receipt_requires_second_reviewer_signature(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2, path="money")], now=T0)[0]
    state = {"counter": -1}
    diag, fix, ver, eff = _healthy_swarm(state)

    def reviewer(ctx):
        return {"method": "independent re-read", "result": "pass", "details": "agrees"}

    receipt = d.run_swarm(esc.escalation_id, diagnoser=diag, fixer=fix, verifier=ver,
                          second_reviewer=reviewer, effect_handler=eff,
                          owners=OWNERS,
                          state_probe=lambda: json.dumps(state).encode(),
                          now=T0 + timedelta(minutes=10))
    assert receipt["closing_state"] == "healed"
    assert receipt["reviewer_signature"]["signer_role"] == "second_reviewer"
    assert verify_receipt(receipt, KEY)


def test_money_path_without_reviewer_cannot_close_healed(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2, path="money")], now=T0)[0]
    diag, fix, ver, eff = _healthy_swarm({"counter": -1})
    with pytest.raises(EscalationError):
        d.run_swarm(esc.escalation_id, diagnoser=diag, fixer=fix, verifier=ver,
                    effect_handler=eff,
                    owners=OWNERS, state_probe=lambda: b"s",
                    now=T0 + timedelta(minutes=10))


# ------------------------------------------------------------------- log

def _base_receipt(**overrides):
    receipt = {
        "fault_id": "flt-001", "component": "widget-loop",
        "trigger": TRIGGER_LAYER2_EXHAUSTED, "evidence": "ev",
        "actions": [{"kind": "restart", "description": "restarted"}],
        "verification": {"method": "re-read", "result": "pass", "details": "",
                         "verifier": "ver-1"},
        "before_hash": "a" * 64, "after_hash": "b" * 64,
        "closing_state": "healed", "path": "other",
        "swarm_id": "esc-1", "started_at": T0.isoformat(),
        "closed_at": (T0 + timedelta(minutes=5)).isoformat(),
    }
    receipt.update(overrides)
    return receipt


def test_append_receipt_rejects_unsigned(tmp_path):
    with pytest.raises(ReceiptError):
        append_receipt(tmp_path / "log.jsonl", _base_receipt(), KEY)


def test_append_receipt_rejects_fixer_signature(tmp_path):
    from sincor2.healing.log import sign_receipt
    receipt = _base_receipt()
    receipt["signature"] = sign_receipt(receipt, KEY, signer="fix-1",
                                        signer_role="fixer")
    with pytest.raises(ReceiptError):
        append_receipt(tmp_path / "log.jsonl", receipt, KEY)


def test_tampered_receipt_fails_verification(tmp_path):
    from sincor2.healing.log import sign_receipt
    receipt = _base_receipt()
    receipt["signature"] = sign_receipt(receipt, KEY, signer="ver-1",
                                        signer_role="verifier")
    append_receipt(tmp_path / "log.jsonl", receipt, KEY)
    assert verify_receipt(receipt, KEY)
    receipt["evidence"] = "tampered"
    assert not verify_receipt(receipt, KEY)


# ------------------------------------------------------------------ drill

def test_drill_escalates_and_heals_stuck_fault(tmp_path):
    log_path = tmp_path / "healing-log.jsonl"
    receipt = run_drill(tmp_path / "drill", healing_log_path=log_path,
                        verifier_key=KEY, now=T0)
    assert receipt["closing_state"] == "healed"
    assert receipt["trigger"] == TRIGGER_LAYER2_EXHAUSTED
    assert receipt["component"] == "drill-stuck-component"
    assert verify_receipt(receipt, KEY)
    assert receipt["before_hash"] != receipt["after_hash"]
    logged = read_receipts(log_path)
    assert len(logged) == 1 and logged[0]["drill"] is True
    # The component itself is healthy after the drill: state re-folded.
    state = json.loads((tmp_path / "drill" / "component" / "state.json").read_text())
    journal = (tmp_path / "drill" / "component" / "journal.jsonl").read_text().splitlines()
    assert state["processed"] == len([line for line in journal if line])
    assert state["wedged"] is False


# -------------------------------------------------------------------- cli

def test_cli_scan_dispatches_and_reports(tmp_path):
    faults_path = tmp_path / "faults.jsonl"
    faults_path.write_text(json.dumps({
        "fault_id": "flt-cli", "component": "widget-loop",
        "fault_class": "wedged_pass", "first_seen": T0.isoformat(),
        "last_seen": T0.isoformat(), "cadence_window_s": 600,
        "layer2_attempts": 2, "healed": False, "has_repair_path": True,
        "path": "other", "evidence": "ev", "source": "loop-health",
    }) + "\n")
    out = tmp_path / "out.txt"
    rc = cli_main(["scan", "--state-dir", str(tmp_path / "state"),
                   "--faults", str(faults_path),
                   "--healing-log", str(tmp_path / "log.jsonl"),
                   "--now", T0.isoformat()], out=out)
    assert rc == 0
    printed = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert len(printed) == 1 and printed[0]["fault_id"] == "flt-cli"
    # Second scan at the same state: deduped, nothing new.
    out2 = tmp_path / "out2.txt"
    rc = cli_main(["scan", "--state-dir", str(tmp_path / "state"),
                   "--faults", str(faults_path),
                   "--healing-log", str(tmp_path / "log.jsonl"),
                   "--now", T0.isoformat()], out=out2)
    assert rc == 0
    assert [line for line in out2.read_text().splitlines() if line] == []


# ------------------------------------------- regression: independent review
# Findings 1-14 from the Loop's independent review, each with a test that
# fails on the reviewed code and passes on the fix.

def test_f1_action_carrying_callable_is_refused():
    with pytest.raises(NeverTouchViolation):
        check_action({"kind": "restart", "description": "x",
                      "apply": lambda: None})
    with pytest.raises(NeverTouchViolation):
        check_action({"kind": "state_repair", "params": {"fn": lambda: None}})


def test_f1_fixer_callable_never_reaches_effect_handler(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    seen = []

    def fixer(ctx, diagnosis):
        return [{"kind": "restart", "description": "x", "apply": lambda: None}]

    with pytest.raises(NeverTouchViolation):
        d.run_swarm(esc.escalation_id,
                    diagnoser=lambda ctx: {"diagnosis": "x"}, fixer=fixer,
                    verifier=lambda ctx: {"method": "m", "result": "pass",
                                          "details": ""},
                    effect_handler=seen.append,
                    owners=OWNERS, state_probe=lambda: b"s", now=T0)
    assert seen == []


def test_f2_receipt_extra_cannot_rewrite_receipt(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    diag, fix, ver, eff = _healthy_swarm({"counter": 0})

    def failing_verifier(ctx):
        return {"method": "re-read", "result": "fail", "details": "no"}

    with pytest.raises(EscalationError):
        d.run_swarm(esc.escalation_id, diagnoser=diag, fixer=fix,
                    verifier=failing_verifier, effect_handler=eff,
                    owners=OWNERS, state_probe=lambda: b"s", now=T0,
                    receipt_extra={"closing_state": "healed"})
    assert read_receipts(tmp_path / "healing-log.jsonl") == []


def test_f3_concurrent_claims_exactly_one_winner(tmp_path):
    import threading
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    barrier = threading.Barrier(2)
    results = []

    def attempt(owner):
        barrier.wait()
        try:
            d.claim(esc.escalation_id, "diagnoser", owner, now=T0)
            results.append(("ok", owner))
        except EscalationError:
            results.append(("refused", owner))

    threads = [threading.Thread(target=attempt, args=(f"diag-{i}",))
               for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r[0] for r in results) == ["ok", "refused"]
    assert len(d.get(esc.escalation_id).claims) == 1


def test_f4_seat_owners_must_be_distinct(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    diag, fix, ver, eff = _healthy_swarm({"counter": 0})
    same = {"diagnoser": "solo", "fixer": "solo", "verifier": "solo"}
    with pytest.raises(EscalationError):
        d.run_swarm(esc.escalation_id, diagnoser=diag, fixer=fix, verifier=ver,
                    effect_handler=eff, owners=same, state_probe=lambda: b"s",
                    now=T0)


def test_f4_reviewer_key_is_separate(tmp_path):
    reviewer_key = b"reviewer-key-abcdef0123456789"
    d = Dispatcher(tmp_path / "state",
                   healing_log_path=tmp_path / "healing-log.jsonl",
                   verifier_key=KEY, reviewer_key=reviewer_key)
    esc = d.evaluate([make_fault(layer2_attempts=2, path="security")], now=T0)[0]
    state = {"counter": -1}
    diag, fix, ver, eff = _healthy_swarm(state)

    def reviewer(ctx):
        return {"method": "independent re-read", "result": "pass", "details": ""}

    receipt = d.run_swarm(esc.escalation_id, diagnoser=diag, fixer=fix,
                          verifier=ver, second_reviewer=reviewer,
                          effect_handler=eff, owners=OWNERS,
                          state_probe=lambda: json.dumps(state).encode(),
                          now=T0 + timedelta(minutes=10))
    assert verify_receipt(receipt, KEY, reviewer_key=reviewer_key)
    assert not verify_receipt(receipt, KEY)  # reviewer sig is under its own key


def test_f5_signer_name_is_inside_the_signature(tmp_path):
    from sincor2.healing.log import sign_receipt
    receipt = _base_receipt()
    receipt["signature"] = sign_receipt(receipt, KEY, signer="ver-1",
                                        signer_role="verifier")
    assert verify_receipt(receipt, KEY)
    receipt["signature"]["signer"] = "mallory"
    assert not verify_receipt(receipt, KEY)


def test_f5_anonymous_verifier_rejected(tmp_path):
    from sincor2.healing.log import sign_receipt
    receipt = _base_receipt()
    receipt["verification"].pop("verifier")
    receipt["signature"] = sign_receipt(receipt, KEY, signer=None,
                                       signer_role="verifier")
    with pytest.raises(ReceiptError):
        append_receipt(tmp_path / "log.jsonl", receipt, KEY)


def test_f6_expiry_sweep_parks_never_run_escalation(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    parked = d.sweep_expired(now=T0 + timedelta(minutes=61))
    assert [e.escalation_id for e in parked] == [esc.escalation_id]
    assert d.get(esc.escalation_id).status == "parked"
    logged = read_receipts(tmp_path / "healing-log.jsonl")
    assert len(logged) == 1 and logged[0]["closing_state"] == "parked"
    assert verify_receipt(logged[0], KEY)
    # Not yet expired: a fresh escalation is untouched by the sweep.
    esc2 = d.evaluate([make_fault(fault_id="flt-002", layer2_attempts=2)],
                      now=T0 + timedelta(minutes=61))[0]
    assert d.sweep_expired(now=T0 + timedelta(minutes=62)) == []
    assert d.get(esc2.escalation_id).status == "open"


def test_f6_mid_run_deadline_crossing_parks_not_backdates(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    diag, fix, ver, eff = _healthy_swarm({"counter": 0})
    times = iter([T0 + timedelta(minutes=30), T0 + timedelta(minutes=61),
                  T0 + timedelta(minutes=61)])
    receipt = d.run_swarm(esc.escalation_id, diagnoser=diag, fixer=fix,
                          verifier=ver, effect_handler=eff, owners=OWNERS,
                          state_probe=lambda: b"s", now=T0,
                          clock=lambda: next(times))
    assert receipt["closing_state"] == "parked"
    assert receipt["closed_at"] == (T0 + timedelta(minutes=61)).isoformat()


def test_f7_string_false_healed_does_not_suppress_escalation():
    fault = fault_from_dict({
        "fault_id": "flt-str", "component": "widget-loop",
        "fault_class": "wedged_pass", "first_seen": T0.isoformat(),
        "last_seen": T0.isoformat(), "cadence_window_s": 600,
        "layer2_attempts": "2", "healed": "false", "has_repair_path": True,
        "path": "other", "evidence": "ev", "source": "loop-health",
    })
    assert fault.healed is False and fault.layer2_attempts == 2
    assert TRIGGER_LAYER2_EXHAUSTED in evaluate_triggers(fault, T0)


def test_f7_malformed_fault_fields_raise_value_error():
    with pytest.raises(ValueError):
        fault_from_dict({"fault_id": "x"})  # no component
    with pytest.raises(ValueError):
        fault_from_dict({"fault_id": "x", "component": "y",
                         "layer2_attempts": "two"})
    with pytest.raises(ValueError):
        fault_from_dict({"fault_id": "x", "component": "y",
                         "first_seen": "not-a-date"})


def test_f7_cli_scan_isolates_bad_lines(tmp_path):
    faults_path = tmp_path / "faults.jsonl"
    good = {"fault_id": "flt-good", "component": "widget-loop",
            "fault_class": "wedged_pass", "first_seen": T0.isoformat(),
            "last_seen": T0.isoformat(), "cadence_window_s": 600,
            "layer2_attempts": 2, "healed": False, "has_repair_path": True,
            "path": "other", "evidence": "ev", "source": "loop-health"}
    faults_path.write_text('{"fault_id": "broken"}\n' + json.dumps(good) + "\n")
    out = tmp_path / "out.txt"
    rc = cli_main(["scan", "--state-dir", str(tmp_path / "state"),
                   "--faults", str(faults_path),
                   "--healing-log", str(tmp_path / "log.jsonl"),
                   "--now", T0.isoformat()], out=out)
    assert rc == 0
    lines = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert any("error" in line for line in lines)
    assert any(line.get("fault_id") == "flt-good" for line in lines)


def test_f8_minimal_report_does_not_escalate_as_unknown_class():
    fault = fault_from_dict({"fault_id": "flt-min", "component": "widget-loop"})
    assert evaluate_triggers(fault, T0) == []
    no_path = fault_from_dict({"fault_id": "flt-np", "component": "widget-loop",
                               "has_repair_path": False})
    assert TRIGGER_UNKNOWN_CLASS in evaluate_triggers(no_path, T0)


def test_f9_release_requires_the_claim_holder(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    d.claim(esc.escalation_id, "fixer", "fix-1", now=T0)
    with pytest.raises(EscalationError):
        d.release(esc.escalation_id, "fixer", "mallory", now=T0)
    assert d.get(esc.escalation_id).claims.get("fixer") == "fix-1"
    d.release(esc.escalation_id, "fixer", "fix-1", now=T0)
    d.claim(esc.escalation_id, "fixer", "fix-2", now=T0)  # seat is free again


def test_f10_still_stuck_cooldown_blocks_immediate_redispatch(tmp_path):
    d = make_dispatcher(tmp_path)
    fault = make_fault(layer2_attempts=2)
    esc = d.evaluate([fault], now=T0)[0]
    diag, fix, _, eff = _healthy_swarm({"counter": 0})

    def verifier(ctx):
        return {"method": "re-read", "result": "fail", "details": "no"}

    d.run_swarm(esc.escalation_id, diagnoser=diag, fixer=fix, verifier=verifier,
                effect_handler=eff, owners=OWNERS, state_probe=lambda: b"s",
                now=T0 + timedelta(minutes=10))
    assert d.evaluate([fault], now=T0 + timedelta(minutes=15)) == []
    later = d.evaluate([fault], now=T0 + timedelta(minutes=71))
    assert len(later) == 1 and later[0].escalation_id != esc.escalation_id


def test_f11_receipt_recording_forbidden_action_is_rejected(tmp_path):
    from sincor2.healing.log import sign_receipt
    receipt = _base_receipt(actions=[{"kind": "delete",
                                      "description": "deleted the thing"}])
    receipt["signature"] = sign_receipt(receipt, KEY, signer="ver-1",
                                        signer_role="verifier")
    with pytest.raises(ReceiptError):
        append_receipt(tmp_path / "log.jsonl", receipt, KEY)


def test_f12_aborted_run_releases_its_claims(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]

    def fixer(ctx, diagnosis):
        return [{"kind": "state_repair", "description": "first, fine"},
                {"kind": "delete", "description": "second, forbidden"}]

    with pytest.raises(NeverTouchViolation):
        d.run_swarm(esc.escalation_id,
                    diagnoser=lambda ctx: {"diagnosis": "x"}, fixer=fixer,
                    verifier=lambda ctx: {"method": "m", "result": "pass",
                                          "details": ""},
                    effect_handler=lambda action: None,
                    owners=OWNERS, state_probe=lambda: b"s", now=T0)
    after = d.get(esc.escalation_id)
    assert after.status == "open" and after.claims == {}
    d.claim(esc.escalation_id, "fixer", "someone-else", now=T0)


def test_f13_torn_event_line_does_not_wedge_the_state_dir(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    with open(tmp_path / "state" / "escalations.jsonl", "a") as fh:
        fh.write('{"type": "claimed", "escalation_id": "torn')
    assert d.get(esc.escalation_id).escalation_id == esc.escalation_id


def test_f14_check_action_type_safety():
    with pytest.raises(NeverTouchViolation):
        check_action(None)
    with pytest.raises(NeverTouchViolation):
        check_action({"kind": ["restart"]})
    with pytest.raises(NeverTouchViolation):
        check_action("restart")


# ------------------------------------------- regression: re-review round 2
# Residuals F1/F3 and new findings N1-N5 from the second independent
# review, each with a test that fails on the re-reviewed code.

def test_f1r_callables_in_sets_and_dict_keys_refused():
    with pytest.raises(NeverTouchViolation):
        check_action({"kind": "restart", "params": {"fns": {lambda: 1}}})
    with pytest.raises(NeverTouchViolation):
        check_action({"kind": "restart",
                      "params": {"fns": frozenset([lambda: 1])}})
    with pytest.raises(NeverTouchViolation):
        check_action({"kind": "restart", "params": {lambda: 1: "x"}})


def test_n2_unserializable_params_refused_before_effect(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    seen = []

    def fixer(ctx, diagnosis):
        return [{"kind": "state_repair", "description": "x",
                 "params": {"blob": b"\x00\x01"}}]

    with pytest.raises(NeverTouchViolation):
        d.run_swarm(esc.escalation_id,
                    diagnoser=lambda ctx: {"diagnosis": "x"}, fixer=fixer,
                    verifier=lambda ctx: {"method": "m", "result": "pass",
                                          "details": ""},
                    effect_handler=seen.append,
                    owners=OWNERS, state_probe=lambda: b"s", now=T0)
    assert seen == []  # no effect, so no double-apply on retry
    assert read_receipts(tmp_path / "healing-log.jsonl") == []


def test_f3r_concurrent_sweeps_park_exactly_once(tmp_path):
    import threading
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    barrier = threading.Barrier(2)
    results = []

    def sweep():
        barrier.wait()
        results.append(d.sweep_expired(now=T0 + timedelta(minutes=61)))

    threads = [threading.Thread(target=sweep) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(len(r) for r in results) == 1
    assert len(read_receipts(tmp_path / "healing-log.jsonl")) == 1
    assert d.get(esc.escalation_id).status == "parked"


def test_f3r_concurrent_run_swarm_refused(tmp_path):
    import threading
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    state = {"counter": -1}
    diag, fix, ver, eff = _healthy_swarm(state)
    entered = threading.Event()
    release = threading.Event()
    effects = []

    def slow_diagnoser(ctx):
        entered.set()
        release.wait(timeout=10)
        return diag(ctx)

    def counting_effect(action):
        effects.append(action["kind"])
        eff(action)

    outcome = {}

    def run_a():
        outcome["a"] = d.run_swarm(
            esc.escalation_id, diagnoser=slow_diagnoser, fixer=fix,
            verifier=ver, effect_handler=counting_effect, owners=OWNERS,
            state_probe=lambda: json.dumps(state).encode(), now=T0)

    thread_a = threading.Thread(target=run_a)
    thread_a.start()
    assert entered.wait(timeout=10)
    with pytest.raises(EscalationError):
        d.run_swarm(esc.escalation_id, diagnoser=diag, fixer=fix, verifier=ver,
                    effect_handler=counting_effect, owners=OWNERS,
                    state_probe=lambda: b"s", now=T0)
    release.set()
    thread_a.join(timeout=10)
    assert outcome["a"]["closing_state"] == "healed"
    assert effects == ["state_repair"]  # applied exactly once
    assert len(read_receipts(tmp_path / "healing-log.jsonl")) == 1


def test_n1_healed_money_receipt_requires_reviewer_pass(tmp_path):
    from sincor2.healing.log import sign_receipt
    receipt = _base_receipt(path="money")
    receipt["reviewer_verification"] = {
        "method": "independent re-read", "result": "fail",
        "details": "disagrees", "reviewer": "rev-1",
    }
    receipt["signature"] = sign_receipt(receipt, KEY, signer="ver-1",
                                        signer_role="verifier")
    receipt["reviewer_signature"] = sign_receipt(
        receipt, KEY, signer="rev-1", signer_role="second_reviewer")
    with pytest.raises(ReceiptError):
        append_receipt(tmp_path / "log.jsonl", receipt, KEY)


def test_n3_cli_expire_uses_reviewer_key(tmp_path):
    reviewer_key = b"reviewer-key-abcdef0123456789"
    key_file = tmp_path / "verifier.key"
    key_file.write_bytes(KEY)
    reviewer_key_file = tmp_path / "reviewer.key"
    reviewer_key_file.write_bytes(reviewer_key)
    d = Dispatcher(tmp_path / "state",
                   healing_log_path=tmp_path / "log.jsonl",
                   verifier_key=KEY, reviewer_key=reviewer_key)
    d.evaluate([make_fault(layer2_attempts=2, path="money")], now=T0)
    out = tmp_path / "out.txt"
    rc = cli_main(["expire", "--state-dir", str(tmp_path / "state"),
                   "--healing-log", str(tmp_path / "log.jsonl"),
                   "--key-file", str(key_file),
                   "--reviewer-key-file", str(reviewer_key_file),
                   "--now", (T0 + timedelta(minutes=61)).isoformat()], out=out)
    assert rc == 0
    logged = read_receipts(tmp_path / "log.jsonl")
    assert len(logged) == 1 and logged[0]["closing_state"] == "parked"
    assert verify_receipt(logged[0], KEY, reviewer_key=reviewer_key)


def test_n4_schema_incomplete_event_line_does_not_wedge_fold(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    with open(tmp_path / "state" / "escalations.jsonl", "a") as fh:
        fh.write('{"type": "triggered", "escalation_id": "esc-bogus"}\n')
        fh.write('{"type": "receipt", "escalation_id": "%s", '
                 '"receipt": {}}\n' % esc.escalation_id)
    assert d.get(esc.escalation_id).status == "open"
    assert d.evaluate([make_fault(fault_id="flt-002", layer2_attempts=2)],
                      now=T0)


def test_n5_coercion_edges_refused():
    with pytest.raises(ValueError):
        fault_from_dict({"fault_id": "x", "component": "y",
                         "layer2_attempts": 2.9})
    with pytest.raises(ValueError):
        fault_from_dict({"fault_id": "x", "component": "y",
                         "cadence_window_s": "nan"})
    with pytest.raises(ValueError):
        fault_from_dict({"fault_id": "x", "component": "y",
                         "silent_for_s": "inf"})
    with pytest.raises(ValueError):
        fault_from_dict({"fault_id": 5, "component": "y"})


# ------------------------------------------- regression: re-review round 3

def test_f3s_sweep_never_parks_a_live_run(tmp_path):
    import threading
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    state = {"counter": -1}
    diag, fix, ver, eff = _healthy_swarm(state)
    entered = threading.Event()
    release = threading.Event()

    def blocking_effect(action):
        entered.set()
        release.wait(timeout=10)
        eff(action)

    outcome = {}

    def run():
        outcome["receipt"] = d.run_swarm(
            esc.escalation_id, diagnoser=diag, fixer=fix, verifier=ver,
            effect_handler=blocking_effect, owners=OWNERS,
            state_probe=lambda: json.dumps(state).encode(), now=T0)

    thread = threading.Thread(target=run)
    thread.start()
    assert entered.wait(timeout=10)
    # The deadline passes while the swarm is mid-fix: the sweep must not
    # park the escalation out from under the live run.
    assert d.sweep_expired(now=T0 + timedelta(minutes=61)) == []
    release.set()
    thread.join(timeout=10)
    assert outcome["receipt"]["closing_state"] == "healed"
    logged = read_receipts(tmp_path / "healing-log.jsonl")
    assert len(logged) == 1 and logged[0]["closing_state"] == "healed"
    assert d.get(esc.escalation_id).status == "healed"


def test_new1_non_finite_action_params_refused():
    with pytest.raises(NeverTouchViolation):
        check_action({"kind": "restart", "params": {"x": float("nan")}})
    with pytest.raises(NeverTouchViolation):
        check_action({"kind": "restart", "params": {"x": float("inf")}})


def test_new2_fold_does_not_believe_unsigned_receipt_events(tmp_path):
    d = make_dispatcher(tmp_path)
    esc = d.evaluate([make_fault(layer2_attempts=2)], now=T0)[0]
    with open(tmp_path / "state" / "escalations.jsonl", "a") as fh:
        fh.write(json.dumps({
            "type": "receipt", "escalation_id": esc.escalation_id,
            "receipt": {"closing_state": "healed"},
        }) + "\n")
        fh.write(json.dumps({
            "type": "receipt", "escalation_id": esc.escalation_id,
            "receipt": {"closing_state": "bogus"},
        }) + "\n")
    after = d.get(esc.escalation_id)
    assert after.status == "open" and after.receipt is None
