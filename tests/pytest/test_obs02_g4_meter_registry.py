"""OBS-02 G4 meter-registry tests.

The registry is the persistent customer_id -> deployment_id -> chain
location mapping (Part 1 identity, Part 3 invoiced side). Fixtures use
tmp_path so every test gets a real JSON file on disk.
"""
from __future__ import annotations

import pytest

from sincor2.obs_skus.meter_registry import MeterRegistry
from sincor2.obs_skus.signing_policy import SigningException

NOW = 1_760_000_000_000
FP_A = "9f2ac41bd077e013"
FP_B = "1b2c3d4e5f607182"
CHAIN_A = "/data/cust-acme/dep-alpha/audit_log.jsonl"
CHAIN_B = "/data/cust-acme/dep-alpha-restored/audit_log.jsonl"


@pytest.fixture
def reg_path(tmp_path):
    return tmp_path / "meter_registry.json"


@pytest.fixture
def reg(reg_path):
    return MeterRegistry(reg_path)


def _register_alpha(reg, **kw):
    return reg.register_deployment(
        "cust-acme",
        "dep-alpha",
        CHAIN_A,
        verify_key_fp=kw.get("verify_key_fp", FP_A),
        registered_at_ms=kw.get("registered_at_ms", NOW),
    )


# ---------------------------------------------------------------- register

def test_register_and_get_roundtrip_persisted(reg_path):
    reg = MeterRegistry(reg_path)
    _register_alpha(reg)

    fresh = MeterRegistry(reg_path)
    got = fresh.get_deployment("dep-alpha")
    assert got is not None
    assert got["customer_id"] == "cust-acme"
    assert got["deployment_id"] == "dep-alpha"
    assert got["chain_paths"] == [CHAIN_A]
    assert got["verify_key_fps"] == [FP_A]
    assert got["registered_at_ms"] == NOW
    assert got["deregistered_at_ms"] is None


def test_get_unknown_deployment_returns_none(reg):
    assert reg.get_deployment("dep-nope") is None


def test_register_without_fingerprint(reg):
    reg.register_deployment("cust-acme", "dep-unsigned", CHAIN_A)
    got = reg.get_deployment("dep-unsigned")
    assert got["verify_key_fps"] == []
    assert got["registered_at_ms"] is None


def test_idempotent_reregister_same_deployment_and_chain(reg_path):
    reg = MeterRegistry(reg_path)
    _register_alpha(reg)
    _register_alpha(reg)  # exact repeat: no duplicate chain, no dup fp

    fresh = MeterRegistry(reg_path)
    got = fresh.get_deployment("dep-alpha")
    assert got["chain_paths"] == [CHAIN_A]
    assert got["verify_key_fps"] == [FP_A]
    assert fresh.find_duplicate_identities() == []
    assert len(fresh.all_deployments()) == 1


def test_reregister_same_chain_with_new_fingerprint_updates_fp_list(reg):
    _register_alpha(reg)
    reg.register_deployment(
        "cust-acme", "dep-alpha", CHAIN_A,
        verify_key_fp=FP_B, registered_at_ms=NOW,
    )
    got = reg.get_deployment("dep-alpha")
    assert got["chain_paths"] == [CHAIN_A]
    assert got["verify_key_fps"] == [FP_A, FP_B]
    assert reg.find_duplicate_identities() == []


def test_deployments_for_customer_and_all(reg):
    _register_alpha(reg)
    reg.register_deployment("cust-acme", "dep-beta", "/data/beta.jsonl")
    reg.register_deployment("cust-other", "dep-gamma", "/data/gamma.jsonl")

    acme = reg.deployments_for_customer("cust-acme")
    assert {d["deployment_id"] for d in acme} == {"dep-alpha", "dep-beta"}
    assert all(d["customer_id"] == "cust-acme" for d in acme)
    assert reg.deployments_for_customer("cust-nobody") == []
    assert {d["deployment_id"] for d in reg.all_deployments()} == {
        "dep-alpha", "dep-beta", "dep-gamma",
    }


def test_returned_records_are_copies(reg):
    _register_alpha(reg)
    got = reg.get_deployment("dep-alpha")
    got["chain_paths"].append("/evil.jsonl")
    assert reg.get_deployment("dep-alpha")["chain_paths"] == [CHAIN_A]


# ------------------------------------------------------- duplicate identity

def test_second_chain_under_one_deployment_kept_and_flagged(reg_path):
    reg = MeterRegistry(reg_path)
    _register_alpha(reg)
    reg.register_deployment("cust-acme", "dep-alpha", CHAIN_B)

    fresh = MeterRegistry(reg_path)
    got = fresh.get_deployment("dep-alpha")
    # Kept, never silently merged or rejected: both chain paths visible.
    assert got["chain_paths"] == [CHAIN_A, CHAIN_B]
    findings = fresh.find_duplicate_identities()
    assert len(findings) == 1
    assert findings[0]["kind"] == "deployment_on_multiple_chains"
    assert findings[0]["deployment_ids"] == ["dep-alpha"]
    assert set(findings[0]["chain_paths"]) == {CHAIN_A, CHAIN_B}


def test_chain_path_shared_across_deployments_is_detectable(reg):
    reg.register_deployment("cust-acme", "dep-alpha", CHAIN_A)
    reg.register_deployment("cust-acme", "dep-beta", CHAIN_A)
    # Each deployment has exactly one chain and no shared fingerprint,
    # so the Part 1 duplicate classes stay empty; the shared path is
    # still visible in the records themselves (kept, not rejected).
    assert reg.get_deployment("dep-beta")["chain_paths"] == [CHAIN_A]
    assert reg.find_duplicate_identities() == []


def test_one_fingerprint_under_two_deployments_flagged(reg):
    reg.register_deployment("cust-acme", "dep-alpha", CHAIN_A, verify_key_fp=FP_A)
    reg.register_deployment("cust-acme", "dep-beta", "/data/beta.jsonl", verify_key_fp=FP_A)

    findings = reg.find_duplicate_identities()
    assert len(findings) == 1
    assert findings[0]["kind"] == "fingerprint_on_multiple_deployments"
    assert findings[0]["fingerprints"] == [FP_A]
    assert set(findings[0]["deployment_ids"]) == {"dep-alpha", "dep-beta"}


def test_clean_registry_has_no_duplicate_findings(reg):
    _register_alpha(reg)
    reg.register_deployment("cust-acme", "dep-beta", "/data/beta.jsonl", verify_key_fp=FP_B)
    assert reg.find_duplicate_identities() == []


# ----------------------------------------------------------------- rotation

def test_key_rotation_appends_fingerprint_no_new_deployment(reg_path):
    reg = MeterRegistry(reg_path)
    _register_alpha(reg)
    reg.record_key_rotation("dep-alpha", FP_B)

    fresh = MeterRegistry(reg_path)
    got = fresh.get_deployment("dep-alpha")
    assert got["verify_key_fps"] == [FP_A, FP_B]
    assert len(fresh.all_deployments()) == 1
    # Rotation is identity-preserving: not a duplicate-identity finding.
    assert fresh.find_duplicate_identities() == []


def test_key_rotation_noop_when_fingerprint_already_present(reg):
    _register_alpha(reg)
    reg.record_key_rotation("dep-alpha", FP_A)
    assert reg.get_deployment("dep-alpha")["verify_key_fps"] == [FP_A]


def test_key_rotation_unknown_deployment_raises(reg):
    with pytest.raises(KeyError):
        reg.record_key_rotation("dep-nope", FP_B)


# -------------------------------------------------------------- deregistration

def test_mark_deregistered_persists(reg_path):
    reg = MeterRegistry(reg_path)
    _register_alpha(reg)
    reg.mark_deregistered("dep-alpha", NOW + 86_400_000)

    fresh = MeterRegistry(reg_path)
    assert fresh.get_deployment("dep-alpha")["deregistered_at_ms"] == NOW + 86_400_000


def test_mark_deregistered_unknown_deployment_raises(reg):
    with pytest.raises(KeyError):
        reg.mark_deregistered("dep-nope", NOW)


# ------------------------------------------------------------------ invoiced

def test_invoice_lines_recorded_per_month(reg_path):
    reg = MeterRegistry(reg_path)
    reg.record_invoice_line("2026-11", "cust-acme", "dep-alpha", 199, "paypal-sub-1")
    reg.record_invoice_line("2026-11", "cust-acme", "dep-beta", 199, "paypal-sub-2")
    reg.record_invoice_line("2026-12", "cust-acme", "dep-alpha", 199, "paypal-sub-1")

    fresh = MeterRegistry(reg_path)
    nov = fresh.invoice_lines("2026-11")
    assert len(nov) == 2
    assert nov[0] == {
        "month": "2026-11",
        "customer_id": "cust-acme",
        "deployment_id": "dep-alpha",
        "amount_usd": 199,
        "payment_ref": "paypal-sub-1",
    }
    assert len(fresh.invoice_lines("2026-12")) == 1
    assert fresh.invoice_lines("2027-01") == []


def test_invoiced_deployment_ids_deduplicates(reg):
    reg.record_invoice_line("2026-11", "cust-acme", "dep-alpha", 199, "ref-1")
    reg.record_invoice_line("2026-11", "cust-acme", "dep-alpha", 199, "ref-1-dup")
    reg.record_invoice_line("2026-11", "cust-acme", "dep-beta", 199, "ref-2")
    reg.record_invoice_line("2026-12", "cust-acme", "dep-gamma", 199, "ref-3")

    assert reg.invoiced_deployment_ids("2026-11") == {"dep-alpha", "dep-beta"}
    assert reg.invoiced_deployment_ids("2026-12") == {"dep-gamma"}
    assert reg.invoiced_deployment_ids("2027-01") == set()


# ---------------------------------------------------------- signing exceptions

def _exception(**kw):
    return SigningException(
        deployment_id=kw.get("deployment_id", "dep-alpha"),
        customer_id=kw.get("customer_id", "cust-acme"),
        reason=kw.get("reason", "legacy unsigned deployment"),
        approved_by=kw.get("approved_by", "founder"),
        recorded_at_ms=kw.get("recorded_at_ms", NOW),
    )


def test_signing_exception_via_dataclass_persists(reg_path):
    reg = MeterRegistry(reg_path)
    reg.add_signing_exception(_exception())

    fresh = MeterRegistry(reg_path)
    excs = fresh.signing_exceptions()
    assert excs == [_exception()]
    assert isinstance(excs[0], SigningException)


def test_signing_exception_via_dict(reg):
    reg.add_signing_exception({
        "deployment_id": "dep-beta",
        "customer_id": "cust-other",
        "reason": "unsigned by customer request",
        "approved_by": "ops",
        "recorded_at_ms": NOW + 1,
    })
    excs = reg.signing_exceptions()
    assert len(excs) == 1
    assert excs[0].deployment_id == "dep-beta"
    assert excs[0].customer_id == "cust-other"
    assert excs[0].recorded_at_ms == NOW + 1


def test_signing_exceptions_for_filters_on_both_ids(reg):
    reg.add_signing_exception(_exception())
    reg.add_signing_exception(_exception(deployment_id="dep-beta"))
    reg.add_signing_exception(_exception(customer_id="cust-other"))

    hits = reg.signing_exceptions_for("dep-alpha", "cust-acme")
    assert len(hits) == 1
    assert hits[0].deployment_id == "dep-alpha"
    assert hits[0].customer_id == "cust-acme"
    assert reg.signing_exceptions_for("dep-alpha", "cust-nobody") == []
    assert reg.signing_exceptions_for("dep-nope", "cust-acme") == []
    assert len(reg.signing_exceptions()) == 3


# --------------------------------------------------------------- persistence

def test_missing_file_loads_as_empty_registry(reg_path):
    reg = MeterRegistry(reg_path)
    assert reg.all_deployments() == []
    assert reg.signing_exceptions() == []
    assert reg.invoice_lines("2026-11") == []


def test_corrupt_registry_file_raises_on_load(reg_path):
    reg_path.write_text("{ this is not json", encoding="utf-8")
    with pytest.raises(ValueError):
        MeterRegistry(reg_path)


def test_structurally_invalid_registry_file_raises_on_load(reg_path):
    reg_path.write_text('["not", "a", "registry"]', encoding="utf-8")
    with pytest.raises(ValueError):
        MeterRegistry(reg_path)


def test_no_temp_files_left_after_mutations(reg_path, tmp_path):
    before = {p.name for p in tmp_path.iterdir()}
    reg = MeterRegistry(reg_path)
    _register_alpha(reg)
    reg.record_invoice_line("2026-11", "cust-acme", "dep-alpha", 199, "ref-1")
    after = {p.name for p in tmp_path.iterdir()}
    # The atomic save leaves exactly one new file: the registry itself.
    assert after - before == {reg_path.name}
