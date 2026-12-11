"""Runnable SEAL envelope check tests (founder order, 2026-12-11).

/seal/check runs the REAL production authorization verifier
(sincor2.onchain.fee_authorization: verify_authorization +
check_plan_scope) against a demo envelope on Base Sepolia-shaped data:
one payment inside the envelope passes every check, one payment over
the envelope's cap stops at the bounds check.  These tests pin:

* the demo envelope verifies under the unmodified production verifier;
* the step-by-step outcomes the page shows agree with the production
  functions called directly;
* a replayed envelope stops at the nonce journal step;
* a signature from a non-approver stops at the quorum step;
* the page keeps the SEAL claims discipline (no revocation claim, no
  replay-proof claim, no named signature scheme, no superlatives,
  no price, no em dashes).
"""
from __future__ import annotations

import re

import pytest

from sincor2.onchain.fee_authorization import (
    AuthorizationError,
    check_plan_scope,
    sign_record,
    verify_authorization,
)
from sincor2 import seal_demo

STEP_ORDER = ["hash", "window", "recovery", "quorum", "bounds", "nonce"]


# --- module level: the demo runs the real verifier ---------------------------

def test_demo_envelope_verifies_under_production_verifier():
    record, signatures = seal_demo.build_demo_envelope()
    # The unmodified production verifier accepts the demo envelope.
    assert verify_authorization(record, signatures) is record
    assert record.chain_ids == (84532,)  # Base Sepolia, testnet only


def test_in_scope_attempt_passes_every_step():
    result = seal_demo.run_demo_checks()
    attempt = result["attempts"][0]
    assert attempt["authorized"] is True
    assert [s["name"] for s in attempt["steps"]] == STEP_ORDER
    assert all(s["status"] == "pass" for s in attempt["steps"])


def test_over_cap_attempt_stops_at_bounds():
    result = seal_demo.run_demo_checks()
    attempt = result["attempts"][1]
    assert attempt["authorized"] is False
    by_name = {s["name"]: s for s in attempt["steps"]}
    for name in ("hash", "window", "recovery", "quorum"):
        assert by_name[name]["status"] == "pass", name
    assert by_name["bounds"]["status"] == "stop"
    assert "max_wei_per_run" in by_name["bounds"]["detail"]
    assert by_name["nonce"]["status"] == "not_reached"


def test_step_outcomes_agree_with_production_scope_check():
    # Called directly, the production scope check refuses the over-cap
    # payment and accepts the in-scope one: the page shows the same
    # verdicts the code gives.  Plans come from the run output itself,
    # so the values checked here are the values the page evaluated.
    result = seal_demo.run_demo_checks()
    plans = {a["id"]: a["plan"] for a in result["attempts"]}
    record, _signatures = seal_demo.build_demo_envelope()
    with pytest.raises(AuthorizationError):
        check_plan_scope(record, **plans["over-cap"])
    check_plan_scope(record, **plans["within-cap"])


def test_replayed_envelope_stops_at_nonce_journal():
    record, signatures = seal_demo.build_demo_envelope()
    journal: set = set()
    first = seal_demo.evaluate_attempt(
        record, signatures, seal_demo.ATTEMPT_IN_SCOPE, journal)
    assert first["authorized"] is True
    assert record.nonce in journal
    second = seal_demo.evaluate_attempt(
        record, signatures, seal_demo.ATTEMPT_IN_SCOPE, journal)
    assert second["authorized"] is False
    by_name = {s["name"]: s for s in second["steps"]}
    assert by_name["nonce"]["status"] == "stop"


def test_outsider_signature_stops_at_quorum():
    from eth_account import Account
    from eth_hash.auto import keccak

    record, signatures = seal_demo.build_demo_envelope()
    outsider = Account.from_key(keccak(b"sincor-seal-check-test-outsider"))
    forged = [sign_record(record, outsider), signatures[1]]
    result = seal_demo.evaluate_attempt(
        record, forged, seal_demo.ATTEMPT_IN_SCOPE, set())
    assert result["authorized"] is False
    by_name = {s["name"]: s for s in result["steps"]}
    assert by_name["recovery"]["status"] == "pass"
    assert by_name["quorum"]["status"] == "stop"
    assert by_name["bounds"]["status"] == "not_reached"


def test_demo_keys_are_public_label_derivations():
    # The demo approvers are derived from a published label string:
    # anyone can recompute them, they hold no funds, and they are the
    # only keys the demo ever uses.
    from eth_account import Account
    from eth_hash.auto import keccak

    for i, account in enumerate(seal_demo.demo_approvers()):
        expect = Account.from_key(
            keccak(f"sincor-seal-demo-approver-{i}".encode()))
        assert account.address == expect.address


# --- HTTP level: the public page ---------------------------------------------

@pytest.fixture(scope="module")
def client():
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


def test_check_page_serves(client):
    resp = client.get("/seal/check")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Run both checks" in html
    assert "Base Sepolia" in html
    assert "/seal/check/run" in html


def test_check_page_claims_discipline(client):
    html = client.get("/seal/check").get_data(as_text=True)
    low = html.lower()
    # Same discipline as /seal (test_seal_page.py): the v1 record has
    # no revocation store, the transfer verifier carries an open
    # finding, the signature scheme stays unnamed, no superlatives.
    assert "revok" not in low
    assert "replay-proof" not in low
    assert "replay proof" not in low
    assert "safest" not in low
    assert "eip-712" not in low
    assert "eip-191" not in low
    assert "eip712" not in low
    assert "eip191" not in low
    # Copy rules: no em dashes, no price, no checkout on a SEAL page.
    assert "—" not in html
    assert "$" not in html
    assert "paypal.com" not in low


def test_run_endpoint_returns_both_verdicts(client):
    resp = client.post("/seal/check/run")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["demo"]["chain_id"] == 84532
    attempts = {a["id"]: a for a in data["attempts"]}
    assert attempts["within-cap"]["authorized"] is True
    assert attempts["over-cap"]["authorized"] is False
    over_steps = {s["name"]: s for s in attempts["over-cap"]["steps"]}
    assert over_steps["bounds"]["status"] == "stop"
    # The envelope block names the record the approvers signed.
    envelope = data["envelope"]
    assert envelope["capability"] == "sincor.fee-conversion.v1"
    assert envelope["quorum"] == 2
    assert len(envelope["approvers"]) == 3
    assert re.fullmatch(r"0x[0-9a-f]{64}", envelope["auth_hash"])


def test_check_page_in_sitemap_xml(client):
    resp = client.get("/sitemap.xml")
    assert resp.status_code == 200
    assert "/seal/check" in resp.get_data(as_text=True)
