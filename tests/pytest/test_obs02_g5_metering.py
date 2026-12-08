"""OBS-02 gap G5 tests: the production meter service.

Contract under test (OBS-02-METERING-SPEC.md Part 2 section 3 record
format + section 4 derivation, OBS-02-BILLING-RECONCILIATION.md Part 3
classes, and the reference prototype metering/obs02_meter.py whose
counting semantics are canonical):

* ``meter_deployment`` verifies every chain of a deployment (any
  failure -> CHAIN_UNVERIFIABLE hold, no record), binds identity via
  ``deployment_id_of`` (mismatch or conflicting stamps ->
  IDENTITY_MISMATCH hold), applies the G2 signing gate (blocked gate ->
  NOT-billable record carrying the gate reason in flags, never a silent
  skip; gate passed via exception -> UNSIGNED_CHAIN_EXCEPTION flag),
  and derives billability exactly like the prototype's meter_chain().
* ``run_monthly_meter`` appends every record to the append-only meter
  log, links corrected re-runs via ``corrects`` with an incremented
  record_id suffix, and emits one staged_for_review invoice feed line
  per billable record. No charges are made.
* ``reconcile`` reproduces the Part 3 worked example exactly.

Fixtures are built with the real provisioning actor + MeterRegistry on
tmp_path, with explicit timestamp_ms values (Nov/Dec 2026 bounds via
calendar.timegm, like the prototype).
"""
from __future__ import annotations

import calendar
import json
from pathlib import Path

import pytest

from sincor2.obs_skus import audit_trail
from sincor2.obs_skus.audit_trail import AuditTrail, generate_keypair
from sincor2.obs_skus.meter_registry import MeterRegistry
from sincor2.obs_skus.metering import main, meter_deployment, reconcile, run_monthly_meter
from sincor2.obs_skus.provisioning import deregister_deployment, emit_heartbeat, provision_deployment
from sincor2.obs_skus.signing_policy import SigningException

NOV = "2026-11"
DEC = "2026-12"


def _ms(year, month, day, hour=0):
    return calendar.timegm((year, month, day, hour, 0, 0, 0, 0, 0)) * 1000


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("SINCOR_AUDIT_TRAIL_ENABLED", "SINCOR_AUDIT_SIGNING_KEY"):
        monkeypatch.delenv(var, raising=False)
    audit_trail._default_trail = None
    yield
    audit_trail._default_trail = None


@pytest.fixture
def keyed(monkeypatch):
    seed_hex, verify_hex = generate_keypair()
    monkeypatch.setenv("SINCOR_AUDIT_SIGNING_KEY", seed_hex)
    return seed_hex, verify_hex


def _act(path, deployment_id, timestamp_ms, agent_id="agent-1", action="work.done"):
    trail = AuditTrail(Path(path), enabled=True, deployment_id=deployment_id)
    return trail.record(
        agent_id=agent_id, action=action, timestamp_ms=timestamp_ms
    )


def _registry(tmp_path):
    return MeterRegistry(tmp_path / "registry.json")


def _register(reg, customer_id, deployment_id, path, **kw):
    return reg.register_deployment(
        customer_id, deployment_id, str(path), **kw
    )


def _read_jsonl(path):
    p = Path(path)
    if not p.exists():
        return []
    return [
        json.loads(line)
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ------------------------------------------------------- two deployments

def test_two_active_deployments_billable_with_full_records(tmp_path, keyed):
    _seed, verify_hex = keyed
    reg = _registry(tmp_path)

    chain_a = tmp_path / "a.jsonl"
    provision_deployment("cust-acme", "dep-a", chain_a, timestamp_ms=_ms(2026, 11, 2))
    _act(chain_a, "dep-a", _ms(2026, 11, 5))
    _register(reg, "cust-acme", "dep-a", chain_a)

    chain_b = tmp_path / "b.jsonl"
    provision_deployment("cust-beta", "dep-b", chain_b, timestamp_ms=_ms(2026, 10, 20))
    _act(chain_b, "dep-b", _ms(2026, 11, 1))
    _act(chain_b, "dep-b", _ms(2026, 11, 20), agent_id="agent-2")
    _register(reg, "cust-beta", "dep-b", chain_b)

    meter_log = tmp_path / "meter.jsonl"
    feed = tmp_path / "feed.jsonl"
    summary = run_monthly_meter(
        reg, NOV, meter_log_path=meter_log, invoice_feed_path=feed
    )

    assert summary["month"] == NOV
    assert summary["holds"] == []
    assert summary["billable_count"] == 2
    assert summary["invoice_total_usd"] == 398
    assert summary["duplicate_identities"] == []
    assert len(summary["records"]) == 2

    expected_fields = {
        "record_id", "sku", "customer_id", "deployment_id", "verify_key_fp",
        "month", "registered_at_ms", "deregistered_at_ms", "entry_count",
        "active_days", "agent_ids_seen", "first_seq", "last_seq",
        "head_hash", "chain_verified", "flags", "billable", "amount_usd",
        "derived_from", "corrects",
    }
    by_dep = {r["deployment_id"]: r for r in summary["records"]}
    for dep, rec in by_dep.items():
        assert expected_fields <= set(rec)
        assert rec["sku"] == "OBS-02"
        assert rec["month"] == NOV
        assert rec["billable"] is True
        assert rec["amount_usd"] == 199
        assert rec["chain_verified"] is True
        assert rec["verify_key_fp"] == verify_hex[:16]
        assert rec["corrects"] is None
        assert rec["record_id"] == f"mtr_2026-11_{dep}_01"
        assert rec["derived_from"]["entries_checked"] >= 2
        assert rec["derived_from"]["archive_head_hash"] == rec["head_hash"]

    rec_a = by_dep["dep-a"]
    assert rec_a["registered_at_ms"] == _ms(2026, 11, 2)
    assert rec_a["deregistered_at_ms"] is None
    assert rec_a["entry_count"] == 2
    assert rec_a["active_days"] == 2
    assert rec_a["agent_ids_seen"] == 2  # provisioning actor + agent-1
    assert rec_a["first_seq"] == 0
    assert rec_a["last_seq"] == 1

    lines = _read_jsonl(feed)
    assert len(lines) == 2
    assert sum(line["amount_usd"] for line in lines) == 398
    for line in lines:
        assert line["month"] == NOV
        assert line["quantity"] == 1
        assert line["unit_amount_usd"] == 199
        assert line["amount_usd"] == 199
        assert line["currency"] == "USD"
        assert line["payment_reference"] is None
        assert line["status"] == "staged_for_review"
        assert line["meter_record_id"] == f"mtr_2026-11_{line['deployment_id']}_01"

    # Every record also landed in the append-only meter log.
    assert _read_jsonl(meter_log) == summary["records"]


# ------------------------------------------------------------ silent month

def test_silent_month_not_billable_record_emitted_no_invoice(tmp_path, keyed):
    reg = _registry(tmp_path)
    chain = tmp_path / "silent.jsonl"
    provision_deployment("cust-acme", "dep-silent", chain, timestamp_ms=_ms(2026, 10, 10))
    _act(chain, "dep-silent", _ms(2026, 10, 12))
    _register(reg, "cust-acme", "dep-silent", chain)

    feed = tmp_path / "feed.jsonl"
    summary = run_monthly_meter(
        reg, NOV, meter_log_path=tmp_path / "meter.jsonl", invoice_feed_path=feed
    )
    assert summary["billable_count"] == 0
    assert summary["invoice_total_usd"] == 0
    assert len(summary["records"]) == 1
    rec = summary["records"][0]
    assert rec["billable"] is False
    assert rec["amount_usd"] == 0
    assert rec["entry_count"] == 0
    assert rec["active_days"] == 0
    assert rec["head_hash"] is None
    assert _read_jsonl(feed) == []


# -------------------------------------------------------------- trial grace

def test_trial_grace_lifecycle_only_within_72h_not_billable(tmp_path, keyed):
    reg = _registry(tmp_path)
    chain = tmp_path / "trial.jsonl"
    provision_deployment("cust-acme", "dep-trial", chain, timestamp_ms=_ms(2026, 11, 5))
    emit_heartbeat("dep-trial", chain, timestamp_ms=_ms(2026, 11, 5, 12))
    deregister_deployment("dep-trial", chain, timestamp_ms=_ms(2026, 11, 7))
    record = _register(reg, "cust-acme", "dep-trial", chain)

    rec, hold = meter_deployment(record, NOV)
    assert hold is None
    assert rec is not None
    assert rec["billable"] is False
    assert rec["amount_usd"] == 0
    assert rec["deregistered_at_ms"] == _ms(2026, 11, 7)


def test_trial_grace_broken_by_real_workload_is_billable(tmp_path, keyed):
    reg = _registry(tmp_path)
    chain = tmp_path / "trialwork.jsonl"
    provision_deployment("cust-acme", "dep-tw", chain, timestamp_ms=_ms(2026, 11, 5))
    _act(chain, "dep-tw", _ms(2026, 11, 5, 6))
    deregister_deployment("dep-tw", chain, timestamp_ms=_ms(2026, 11, 6))
    record = _register(reg, "cust-acme", "dep-tw", chain)

    rec, hold = meter_deployment(record, NOV)
    assert hold is None
    assert rec["billable"] is True
    assert rec["amount_usd"] == 199


# --------------------------------------------------------------- stop month

def test_stop_month_billable_then_not_billable_next_month(tmp_path, keyed):
    reg = _registry(tmp_path)
    chain = tmp_path / "stop.jsonl"
    provision_deployment("cust-acme", "dep-stop", chain, timestamp_ms=_ms(2026, 10, 1))
    _act(chain, "dep-stop", _ms(2026, 11, 3))
    deregister_deployment("dep-stop", chain, timestamp_ms=_ms(2026, 11, 15))
    record = _register(reg, "cust-acme", "dep-stop", chain)

    rec_nov, hold_nov = meter_deployment(record, NOV)
    assert hold_nov is None
    assert rec_nov["billable"] is True
    assert rec_nov["amount_usd"] == 199
    assert rec_nov["deregistered_at_ms"] == _ms(2026, 11, 15)

    rec_dec, hold_dec = meter_deployment(record, DEC)
    assert hold_dec is None
    assert rec_dec["billable"] is False
    assert rec_dec["amount_usd"] == 0


# -------------------------------------------------------------- legacy chain

def test_legacy_chain_no_registration_entry_billable_with_flag(tmp_path, keyed):
    reg = _registry(tmp_path)
    chain = tmp_path / "legacy.jsonl"
    # Hand-built legacy chain: no deployment.registered entry, no
    # deployment_id stamp (AuditTrail without a deployment_id).
    trail = AuditTrail(chain, enabled=True)
    trail.record(agent_id="agent-1", action="work.done", timestamp_ms=_ms(2026, 11, 4))
    trail.record(agent_id="agent-1", action="work.done", timestamp_ms=_ms(2026, 11, 9))
    record = _register(reg, "cust-acme", "dep-legacy", chain)

    rec, hold = meter_deployment(record, NOV)
    assert hold is None
    assert rec is not None
    assert rec["billable"] is True
    assert "LEGACY_NO_REGISTRATION" in rec["flags"]
    # Provisional registration = first entry of the chain (prototype).
    assert rec["registered_at_ms"] == _ms(2026, 11, 4)
    assert rec["deployment_id"] == "dep-legacy"  # registry identity fallback


# ------------------------------------------------------- pre-registration flag

def test_pre_registration_activity_flagged(tmp_path, keyed):
    reg = _registry(tmp_path)
    chain = tmp_path / "pre.jsonl"
    # Activity stamped for the deployment but timestamped BEFORE the
    # registration entry that provisioning appends after it.
    _act(chain, "dep-pre", _ms(2026, 11, 5))
    provision_deployment("cust-acme", "dep-pre", chain, timestamp_ms=_ms(2026, 11, 10))
    record = _register(reg, "cust-acme", "dep-pre", chain)

    rec, hold = meter_deployment(record, NOV)
    assert hold is None
    assert "PRE_REGISTRATION_ACTIVITY" in rec["flags"]
    assert rec["registered_at_ms"] == _ms(2026, 11, 10)
    assert rec["billable"] is True


# ------------------------------------------------------------- signing gate

def test_unsigned_chain_blocked_then_exception_allows(tmp_path):
    # No signing key in env (autouse fixture): the chain is unsigned.
    reg = _registry(tmp_path)
    chain = tmp_path / "unsigned.jsonl"
    provision_deployment("cust-acme", "dep-unsigned", chain, timestamp_ms=_ms(2026, 11, 2))
    _act(chain, "dep-unsigned", _ms(2026, 11, 3))
    record = _register(reg, "cust-acme", "dep-unsigned", chain)

    rec, hold = meter_deployment(record, NOV)
    assert hold is None
    assert rec is not None
    assert rec["billable"] is False
    assert rec["amount_usd"] == 0
    assert rec["verify_key_fp"] is None
    # The gate's reason is stated in flags, never a silent skip.
    assert "SIGNING_GATE_BLOCKED" in rec["flags"]
    assert any("SigningException" in flag for flag in rec["flags"])

    reg.add_signing_exception(SigningException(
        deployment_id="dep-unsigned",
        customer_id="cust-acme",
        reason="legacy unsigned deployment",
        approved_by="founder",
        recorded_at_ms=_ms(2026, 11, 1),
    ))
    rec2, hold2 = meter_deployment(
        record, NOV,
        exceptions=reg.signing_exceptions_for("dep-unsigned", "cust-acme"),
    )
    assert hold2 is None
    assert rec2["billable"] is True
    assert rec2["amount_usd"] == 199
    assert "UNSIGNED_CHAIN_EXCEPTION" in rec2["flags"]


# ------------------------------------------------------------ tampered chain

def test_tampered_chain_hold_no_record_no_invoice(tmp_path, keyed):
    reg = _registry(tmp_path)
    chain = tmp_path / "tampered.jsonl"
    provision_deployment("cust-acme", "dep-tamper", chain, timestamp_ms=_ms(2026, 11, 2))
    _act(chain, "dep-tamper", _ms(2026, 11, 3))
    _register(reg, "cust-acme", "dep-tamper", chain)

    lines = chain.read_text(encoding="utf-8").splitlines()
    entry = json.loads(lines[1])
    entry["action"] = "work.forged"
    lines[1] = json.dumps(entry)
    chain.write_text("\n".join(lines) + "\n", encoding="utf-8")

    feed = tmp_path / "feed.jsonl"
    summary = run_monthly_meter(
        reg, NOV, meter_log_path=tmp_path / "meter.jsonl", invoice_feed_path=feed
    )
    assert summary["records"] == []
    assert summary["billable_count"] == 0
    assert len(summary["holds"]) == 1
    hold = summary["holds"][0]
    assert hold["kind"] == "CHAIN_UNVERIFIABLE"
    assert hold["deployment_id"] == "dep-tamper"
    assert hold["customer_id"] == "cust-acme"
    assert hold["month"] == NOV
    assert _read_jsonl(feed) == []
    assert _read_jsonl(tmp_path / "meter.jsonl") == []


# ---------------------------------------------------------- identity mismatch

def test_identity_mismatch_stamped_other_deployment_hold(tmp_path, keyed):
    reg = _registry(tmp_path)
    chain = tmp_path / "mismatch.jsonl"
    provision_deployment("cust-acme", "dep-x", chain, timestamp_ms=_ms(2026, 11, 2))
    _act(chain, "dep-x", _ms(2026, 11, 3))
    # Registry claims this chain belongs to dep-y; its entries say dep-x.
    record = _register(reg, "cust-acme", "dep-y", chain)

    rec, hold = meter_deployment(record, NOV)
    assert rec is None
    assert hold is not None
    assert hold["kind"] == "IDENTITY_MISMATCH"
    assert hold["deployment_id"] == "dep-y"
    assert hold["month"] == NOV


def test_identity_mismatch_conflicting_stamps_hold(tmp_path, keyed):
    reg = _registry(tmp_path)
    chain_a = tmp_path / "ca.jsonl"
    provision_deployment("cust-acme", "dep-y", chain_a, timestamp_ms=_ms(2026, 11, 2))
    chain_b = tmp_path / "cb.jsonl"
    provision_deployment("cust-acme", "dep-x", chain_b, timestamp_ms=_ms(2026, 11, 2))
    _register(reg, "cust-acme", "dep-y", chain_a)
    record = _register(reg, "cust-acme", "dep-y", chain_b)

    rec, hold = meter_deployment(record, NOV)
    assert rec is None
    assert hold is not None
    assert hold["kind"] == "IDENTITY_MISMATCH"


# --------------------------------------------------------- duplicate identity

def test_duplicate_identity_metered_once(tmp_path, keyed):
    reg = _registry(tmp_path)
    chain_a = tmp_path / "dup-a.jsonl"
    provision_deployment("cust-acme", "dep-dup", chain_a, timestamp_ms=_ms(2026, 11, 1))
    _act(chain_a, "dep-dup", _ms(2026, 11, 2))
    chain_b = tmp_path / "dup-b.jsonl"
    provision_deployment("cust-acme", "dep-dup", chain_b, timestamp_ms=_ms(2026, 11, 1, 1))
    _act(chain_b, "dep-dup", _ms(2026, 11, 3))
    _register(reg, "cust-acme", "dep-dup", chain_a)
    _register(reg, "cust-acme", "dep-dup", chain_b)

    feed = tmp_path / "feed.jsonl"
    summary = run_monthly_meter(
        reg, NOV, meter_log_path=tmp_path / "meter.jsonl", invoice_feed_path=feed
    )
    records = [r for r in summary["records"] if r["deployment_id"] == "dep-dup"]
    assert len(records) == 1
    assert records[0]["billable"] is True
    # Entries from BOTH chains were merged into the single record.
    assert records[0]["entry_count"] == 4
    assert records[0]["derived_from"]["entries_checked"] == 4
    assert len(_read_jsonl(feed)) == 1
    assert summary["billable_count"] == 1
    assert any(
        f["deployment_id"] == "dep-dup"
        for f in summary["duplicate_identities"]
    )


# ------------------------------------------------------------ re-run corrects

def test_rerun_links_corrects_and_increments_suffix(tmp_path, keyed):
    reg = _registry(tmp_path)
    chain = tmp_path / "rerun.jsonl"
    provision_deployment("cust-acme", "dep-rerun", chain, timestamp_ms=_ms(2026, 11, 2))
    _act(chain, "dep-rerun", _ms(2026, 11, 4))
    _register(reg, "cust-acme", "dep-rerun", chain)

    meter_log = tmp_path / "meter.jsonl"
    first = run_monthly_meter(reg, NOV, meter_log_path=meter_log)
    second = run_monthly_meter(reg, NOV, meter_log_path=meter_log)

    first_rec = first["records"][0]
    second_rec = second["records"][0]
    assert first_rec["record_id"] == "mtr_2026-11_dep-rerun_01"
    assert first_rec["corrects"] is None
    assert second_rec["record_id"] == "mtr_2026-11_dep-rerun_02"
    assert second_rec["corrects"] == first_rec["record_id"]
    assert len(_read_jsonl(meter_log)) == 2


# ------------------------------------------------- Part 3 worked example

def _build_worked_example(tmp_path, reg):
    """The six deployments of the Part 3 worked example (Nov 2026)."""
    def dep(customer, name, chain_name):
        return tmp_path / chain_name

    # dep-alpha: registered Oct 15, 5 entries in Nov.
    p = dep("cust-acme", "dep-alpha", "alpha.jsonl")
    provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=_ms(2026, 10, 15))
    for day in (3, 5, 7, 9, 11):
        _act(p, "dep-alpha", _ms(2026, 11, day))
    _register(reg, "cust-acme", "dep-alpha", p)

    # dep-beta: registered Nov 3, entries in Nov.
    p = dep("cust-acme", "dep-beta", "beta.jsonl")
    provision_deployment("cust-acme", "dep-beta", p, timestamp_ms=_ms(2026, 11, 3))
    _act(p, "dep-beta", _ms(2026, 11, 4))
    _act(p, "dep-beta", _ms(2026, 11, 10))
    _register(reg, "cust-acme", "dep-beta", p)

    # dep-gamma: registered Sep 1, deregistered Oct 20, no Nov entries.
    p = dep("cust-acme", "dep-gamma", "gamma.jsonl")
    provision_deployment("cust-acme", "dep-gamma", p, timestamp_ms=_ms(2026, 9, 1))
    _act(p, "dep-gamma", _ms(2026, 9, 10))
    deregister_deployment("dep-gamma", p, timestamp_ms=_ms(2026, 10, 20))
    _register(reg, "cust-acme", "dep-gamma", p)

    # dep-delta: registered Nov 10, deregistered Nov 11, lifecycle only.
    p = dep("cust-acme", "dep-delta", "delta.jsonl")
    provision_deployment("cust-acme", "dep-delta", p, timestamp_ms=_ms(2026, 11, 10))
    deregister_deployment("dep-delta", p, timestamp_ms=_ms(2026, 11, 11))
    _register(reg, "cust-acme", "dep-delta", p)

    # dep-epsilon: registered Nov 1, same deployment_id on two chains.
    pa = dep("cust-acme", "dep-epsilon", "epsilon-a.jsonl")
    provision_deployment("cust-acme", "dep-epsilon", pa, timestamp_ms=_ms(2026, 11, 1))
    _act(pa, "dep-epsilon", _ms(2026, 11, 2))
    pb = dep("cust-acme", "dep-epsilon", "epsilon-b.jsonl")
    provision_deployment("cust-acme", "dep-epsilon", pb, timestamp_ms=_ms(2026, 11, 1, 1))
    _act(pb, "dep-epsilon", _ms(2026, 11, 3))
    _register(reg, "cust-acme", "dep-epsilon", pa)
    _register(reg, "cust-acme", "dep-epsilon", pb)

    # dep-zeta: registered Aug 1, deregistered Nov 15, entries Nov 1-14.
    p = dep("cust-acme", "dep-zeta", "zeta.jsonl")
    provision_deployment("cust-acme", "dep-zeta", p, timestamp_ms=_ms(2026, 8, 1))
    _act(p, "dep-zeta", _ms(2026, 11, 2))
    _act(p, "dep-zeta", _ms(2026, 11, 10))
    deregister_deployment("dep-zeta", p, timestamp_ms=_ms(2026, 11, 15))
    _register(reg, "cust-acme", "dep-zeta", p)


def test_reconcile_part3_worked_example(tmp_path, keyed):
    reg = _registry(tmp_path)
    _build_worked_example(tmp_path, reg)

    summary = run_monthly_meter(reg, NOV, meter_log_path=tmp_path / "meter.jsonl")
    assert summary["billable_count"] == 4
    assert summary["holds"] == []

    # The invoiced list that month charged alpha, gamma, epsilon, zeta.
    invoice_lines = [
        {
            "month": NOV,
            "customer_id": "cust-acme",
            "deployment_id": dep,
            "amount_usd": 199,
            "payment_ref": f"paypal-{dep}",
        }
        for dep in ("dep-alpha", "dep-gamma", "dep-epsilon", "dep-zeta")
    ]
    result = reconcile(
        NOV,
        summary["records"],
        invoice_lines,
        duplicate_findings=reg.find_duplicate_identities(),
    )
    assert result["billable_deployment_ids"] == [
        "dep-alpha", "dep-beta", "dep-epsilon", "dep-zeta",
    ]
    assert result["billable_count"] == 4
    assert result["correct_total_usd"] == 796
    assert result["invoiced_total_usd"] == 796
    assert result["discrepancies"]["UNBILLED_ACTIVE"] == ["dep-beta"]
    assert result["discrepancies"]["BILLED_INACTIVE"] == ["dep-gamma"]
    assert "dep-epsilon" in result["discrepancies"]["DUPLICATE_IDENTITY"]
    assert result["discrepancies"]["AMOUNT_MISMATCH"] == []
    assert result["net_adjustment_usd"] == 0


def test_reconcile_amount_mismatch_and_net_adjustment():
    records = [
        {"month": NOV, "deployment_id": "dep-a", "billable": True},
        {"month": NOV, "deployment_id": "dep-b", "billable": True},
        {"month": NOV, "deployment_id": "dep-c", "billable": False},
    ]
    lines = [
        {"month": NOV, "deployment_id": "dep-a", "amount_usd": 99},
        {"month": NOV, "deployment_id": "dep-c", "amount_usd": 199},
    ]
    result = reconcile(NOV, records, lines)
    assert result["discrepancies"]["UNBILLED_ACTIVE"] == ["dep-b"]
    assert result["discrepancies"]["BILLED_INACTIVE"] == ["dep-c"]
    assert result["discrepancies"]["AMOUNT_MISMATCH"] == ["dep-a"]
    assert result["discrepancies"]["DUPLICATE_IDENTITY"] == []
    assert result["correct_total_usd"] == 398
    assert result["invoiced_total_usd"] == 298
    assert result["net_adjustment_usd"] == 0  # 199 * (1 - 1)


# -------------------------------------------------------------------- CLI

def test_cli_entry_point_prints_summary_json(tmp_path, keyed, capsys):
    reg = _registry(tmp_path)
    chain = tmp_path / "cli.jsonl"
    provision_deployment("cust-acme", "dep-cli", chain, timestamp_ms=_ms(2026, 11, 2))
    _act(chain, "dep-cli", _ms(2026, 11, 3))
    _register(reg, "cust-acme", "dep-cli", chain)

    rc = main([
        "--registry", str(tmp_path / "registry.json"),
        "--month", NOV,
        "--meter-log", str(tmp_path / "meter.jsonl"),
        "--invoice-feed", str(tmp_path / "feed.jsonl"),
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["month"] == NOV
    assert out["billable_count"] == 1
    assert out["invoice_total_usd"] == 199
    assert len(_read_jsonl(tmp_path / "feed.jsonl")) == 1
