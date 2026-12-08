"""Independent confirmation tests for OBS-02 meter G1-G5.

Authored by the independent confirmation builder (not the build author).

Two groups:
* Prototype parity: replicate the reference prototype's sample_dataset
  as REAL production AuditTrail chains (fresh Ed25519 keypair per
  deployment, entries replayed via AuditTrail.record with the sample
  timestamps), register them in a MeterRegistry, load the sample
  invoices, run run_monthly_meter + reconcile, and assert the
  production result equals the prototype result on billable ids,
  counts, money totals, all four discrepancy classes, and net
  adjustment.
* Adversarial identity: tampered / stripped / mis-registered /
  mis-excepted / shared-key chains must end in a hold or a
  not-billable record -- never a silent successful meter.
"""
from __future__ import annotations

import calendar
import json
from pathlib import Path

import pytest

from sincor2.obs_skus import audit_trail
from sincor2.obs_skus.audit_trail import AuditTrail, generate_keypair
from sincor2.obs_skus.meter_registry import MeterRegistry
from sincor2.obs_skus.metering import meter_deployment, reconcile, run_monthly_meter
from sincor2.obs_skus.provisioning import provision_deployment
from sincor2.obs_skus.signing_policy import SigningException

MONTH = "2026-11"

# Dataset lives outside the repo worktree:
#   <workspace>/goals/agent-observability-and-audit-skus/files/metering/sample_dataset
# This file is at <workspace>/sincor2-obs02-wt/tests/pytest/<this file>.
DATASET = (
    Path(__file__).resolve().parents[3]
    / "goals" / "agent-observability-and-audit-skus" / "files"
    / "metering" / "sample_dataset"
)

EXPECTED_BILLABLE = ["dep-alpha", "dep-beta", "dep-epsilon", "dep-zeta"]
EXPECTED_DISCREPANCIES = {
    "UNBILLED_ACTIVE": ["dep-beta"],
    "BILLED_INACTIVE": ["dep-gamma"],
    "DUPLICATE_IDENTITY": ["dep-epsilon"],
    "AMOUNT_MISMATCH": [],
}


def _ms(year, month, day, hour=0):
    return calendar.timegm((year, month, day, hour, 0, 0, 0, 0, 0)) * 1000


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("SINCOR_AUDIT_TRAIL_ENABLED", "SINCOR_AUDIT_SIGNING_KEY"):
        monkeypatch.delenv(var, raising=False)
    audit_trail._default_trail = None
    yield
    audit_trail._default_trail = None


def _act(path, deployment_id, timestamp_ms, agent_id="agent-1", action="work.done"):
    trail = AuditTrail(Path(path), enabled=True, deployment_id=deployment_id)
    return trail.record(agent_id=agent_id, action=action, timestamp_ms=timestamp_ms)


# ---------------------------------------------------------------------------
# Job 2: prototype parity over real production chains
# ---------------------------------------------------------------------------

def test_prototype_parity_on_real_production_chains(tmp_path, monkeypatch):
    assert DATASET.is_dir(), f"sample dataset not found at {DATASET}"
    registry_rows = json.loads((DATASET / "registry.json").read_text(encoding="utf-8"))
    invoice_rows = json.loads(
        (DATASET / f"invoices_{MONTH}.json").read_text(encoding="utf-8")
    )

    # One Ed25519 keypair per DEPLOYMENT.
    keypairs = {}
    for row in registry_rows:
        dep = row["deployment_id"]
        if dep not in keypairs:
            keypairs[dep] = generate_keypair()  # (seed_hex, verify_hex)

    # Replay each sample chain file as a real production chain.
    chain_paths = {}  # chain_file (dataset-relative) -> tmp path
    for row in registry_rows:
        rel = row["chain_file"]
        if rel in chain_paths:
            continue
        dep = row["deployment_id"]
        seed_hex, _verify_hex = keypairs[dep]
        sample_entries = [
            json.loads(line)
            for line in (DATASET / rel).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        sample_entries.sort(key=lambda e: e["seq"])
        dest = tmp_path / "chains" / Path(rel).name
        dest.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("SINCOR_AUDIT_SIGNING_KEY", seed_hex)
        trail = AuditTrail(dest, enabled=True, deployment_id=dep)
        for entry in sample_entries:
            written = trail.record(
                entry["agent_id"],
                entry["action"],
                timestamp_ms=entry["timestamp_ms"],
            )
            assert written is not None
            assert written["deployment_id"] == dep
        chain_paths[rel] = dest

    # Register every registry.json row, with the actual replay key fp.
    registry = MeterRegistry(tmp_path / "registry.json")
    for row in registry_rows:
        dep = row["deployment_id"]
        _seed, verify_hex = keypairs[dep]
        registry.register_deployment(
            row["customer_id"],
            dep,
            str(chain_paths[row["chain_file"]]),
            verify_key_fp=verify_hex[:16],
        )

    # Load the sample invoice feed into the registry's invoiced side.
    for line in invoice_rows:
        registry.record_invoice_line(
            MONTH,
            line["customer_id"],
            line["deployment_id"],
            line["amount_usd"],
            line["payment_ref"],
        )

    summary = run_monthly_meter(
        registry,
        MONTH,
        meter_log_path=tmp_path / "meter.jsonl",
        invoice_feed_path=tmp_path / "feed.jsonl",
    )
    assert summary["holds"] == [], f"unexpected holds: {summary['holds']}"

    result = reconcile(
        MONTH,
        summary["records"],
        registry.invoice_lines(MONTH),
        registry.find_duplicate_identities(),
    )

    # Parity with the prototype (obs02_meter.py --check PASS output).
    assert result["billable_deployment_ids"] == EXPECTED_BILLABLE
    assert result["billable_count"] == 4
    assert result["correct_total_usd"] == 796
    assert result["invoiced_total_usd"] == 796
    assert result["discrepancies"] == EXPECTED_DISCREPANCIES
    assert result["net_adjustment_usd"] == 0
    # Cross-check the run summary agrees on the money path.
    assert summary["billable_count"] == 4
    assert summary["invoice_total_usd"] == 796


# ---------------------------------------------------------------------------
# Job 3: adversarial identity tests
# ---------------------------------------------------------------------------

def _provision_signed(tmp_path, monkeypatch, dep="dep-adv", customer="cust-acme"):
    seed_hex, verify_hex = generate_keypair()
    monkeypatch.setenv("SINCOR_AUDIT_SIGNING_KEY", seed_hex)
    chain = tmp_path / f"{dep}.jsonl"
    provision_deployment(customer, dep, chain, timestamp_ms=_ms(2026, 11, 2))
    _act(chain, dep, _ms(2026, 11, 5))
    return chain, verify_hex


def _rewrite_entry(chain: Path, seq: int, mutate):
    lines = chain.read_text(encoding="utf-8").splitlines()
    entries = [json.loads(line) for line in lines if line.strip()]
    for entry in entries:
        if entry["seq"] == seq:
            mutate(entry)
    chain.write_text(
        "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8"
    )


def test_adv_a_edited_deployment_id_not_billed_chain_unverifiable(tmp_path, monkeypatch):
    chain, _vk = _provision_signed(tmp_path, monkeypatch, dep="dep-adv-a")
    _rewrite_entry(chain, 1, lambda e: e.__setitem__("deployment_id", "dep-forged"))

    registry = MeterRegistry(tmp_path / "registry.json")
    record = registry.register_deployment("cust-acme", "dep-adv-a", str(chain))
    rec, hold = meter_deployment(record, MONTH)
    assert rec is None, f"tampered chain was metered: {rec}"
    assert hold is not None
    assert hold["kind"] == "CHAIN_UNVERIFIABLE"
    assert hold["deployment_id"] == "dep-adv-a"


def test_adv_b_deleted_deployment_id_field_not_billed(tmp_path, monkeypatch):
    chain, _vk = _provision_signed(tmp_path, monkeypatch, dep="dep-adv-b")
    _rewrite_entry(chain, 1, lambda e: e.pop("deployment_id", None))

    registry = MeterRegistry(tmp_path / "registry.json")
    record = registry.register_deployment("cust-acme", "dep-adv-b", str(chain))
    rec, hold = meter_deployment(record, MONTH)
    assert rec is None, f"field-stripped chain was metered: {rec}"
    assert hold is not None
    assert hold["kind"] == "CHAIN_UNVERIFIABLE"
    assert hold["deployment_id"] == "dep-adv-b"


def test_adv_c_registry_points_dep_y_at_dep_x_chain_identity_mismatch(tmp_path, monkeypatch):
    chain, _vk = _provision_signed(tmp_path, monkeypatch, dep="dep-x")
    registry = MeterRegistry(tmp_path / "registry.json")
    # Registry claims this chain belongs to dep-y; entries are stamped dep-x.
    record = registry.register_deployment("cust-acme", "dep-y", str(chain))
    rec, hold = meter_deployment(record, MONTH)
    assert rec is None, f"mismatched chain was metered under dep-y: {rec}"
    assert hold is not None
    assert hold["kind"] == "IDENTITY_MISMATCH"
    assert hold["deployment_id"] == "dep-y"


def test_adv_d_unsigned_chain_exception_for_different_customer_blocked(tmp_path):
    # No signing key configured (autouse fixture): chain is unsigned.
    chain = tmp_path / "dep-adv-d.jsonl"
    provision_deployment("cust-acme", "dep-adv-d", chain, timestamp_ms=_ms(2026, 11, 2))
    _act(chain, "dep-adv-d", _ms(2026, 11, 5))

    registry = MeterRegistry(tmp_path / "registry.json")
    record = registry.register_deployment("cust-acme", "dep-adv-d", str(chain))
    # Exception exists, but for a DIFFERENT customer.
    registry.add_signing_exception(SigningException(
        deployment_id="dep-adv-d",
        customer_id="cust-other",
        reason="wrong-customer exception",
        approved_by="founder",
        recorded_at_ms=_ms(2026, 11, 1),
    ))

    # Direct gate path with ALL exceptions on record.
    rec, hold = meter_deployment(record, MONTH, exceptions=registry.signing_exceptions())
    assert hold is None
    assert rec is not None
    assert rec["billable"] is False, f"unsigned chain billed on wrong-customer exception: {rec}"
    assert rec["amount_usd"] == 0
    assert "SIGNING_GATE_BLOCKED" in rec["flags"]
    assert "UNSIGNED_CHAIN_EXCEPTION" not in rec["flags"]

    # Full monthly-run path must agree.
    summary = run_monthly_meter(registry, MONTH, meter_log_path=tmp_path / "meter.jsonl")
    assert summary["billable_count"] == 0
    assert summary["invoice_total_usd"] == 0


def test_adv_e_shared_signing_key_flagged_duplicate_identity(tmp_path, monkeypatch):
    seed_hex, verify_hex = generate_keypair()
    monkeypatch.setenv("SINCOR_AUDIT_SIGNING_KEY", seed_hex)
    fp = verify_hex[:16]

    registry = MeterRegistry(tmp_path / "registry.json")
    for dep in ("dep-shared-a", "dep-shared-b"):
        chain = tmp_path / f"{dep}.jsonl"
        provision_deployment("cust-acme", dep, chain, timestamp_ms=_ms(2026, 11, 2))
        _act(chain, dep, _ms(2026, 11, 5))
        registry.register_deployment("cust-acme", dep, str(chain), verify_key_fp=fp)
        registry.record_invoice_line(MONTH, "cust-acme", dep, 199, f"pay-{dep}")

    findings = registry.find_duplicate_identities()
    fp_findings = [
        f for f in findings if f["kind"] == "fingerprint_on_multiple_deployments"
    ]
    assert fp_findings, f"shared fingerprint not flagged: {findings}"
    assert any(
        set(f["deployment_ids"]) == {"dep-shared-a", "dep-shared-b"}
        and f["fingerprint"] == fp
        for f in fp_findings
    ), f"unexpected fingerprint findings: {fp_findings}"

    summary = run_monthly_meter(registry, MONTH, meter_log_path=tmp_path / "meter.jsonl")
    assert summary["holds"] == []
    assert summary["billable_count"] == 2  # both active in the month

    result = reconcile(
        MONTH,
        summary["records"],
        registry.invoice_lines(MONTH),
        registry.find_duplicate_identities(),
    )
    assert result["discrepancies"]["DUPLICATE_IDENTITY"] == [
        "dep-shared-a", "dep-shared-b",
    ]
