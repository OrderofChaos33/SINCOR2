"""W-246 (PLAUSIBLE, money path) — the x402 trust API must validate
the EIP-3009 authorization LOCALLY before trusting the facilitator.

Red-team PoC (red-team-log W-246, check F): with a facilitator stub
that returns verify/settle success for a BAD authorization
(value=1 atomic against a $0.50 resource, ``to`` = an attacker
address instead of payTo, validBefore expired in 1970), the server
served the paid answer — ``_paid`` never locally checked the
authorization's value / to / network / validity window / nonce
against its own requirement.

Post-fix: the server refuses with 402, never serves the paid answer,
and never calls settle (and never calls the facilitator at all for a
locally-invalid authorization). A correct authorization still flows
through (control).
"""
from __future__ import annotations

import base64
import json
import time

import pytest
from flask import Flask

from sincor2.x402_trust_api import (
    USDC_BASE,
    SettleResult,
    VerifyResult,
    attach_x402_trust_api,
)

PAY_TO = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
PAYER = "0x1111111111111111111111111111111111111111"
ATTACKER = "0x9999999999999999999999999999999999999999"
MOCK_TX = "0x" + "12" * 32
LEAD_PRICE = 500000  # $0.50


class TrustingFacilitator:
    """Returns verify/settle success for ANY authorization — the
    compromised / misconfigured facilitator of the W-246 PoC."""

    def __init__(self) -> None:
        self.verify_calls = 0
        self.settle_calls = 0

    def verify(self, payment_payload, payment_requirements):
        self.verify_calls += 1
        auth = (payment_payload.get("payload") or {}).get("authorization") or {}
        return VerifyResult(is_valid=True, payer=str(auth.get("from", "")))

    def settle(self, payment_payload, payment_requirements):
        self.settle_calls += 1
        auth = (payment_payload.get("payload") or {}).get("authorization") or {}
        return SettleResult(
            success=True, transaction=MOCK_TX,
            payer=str(auth.get("from", "")))


def _header(*, value=LEAD_PRICE, to=PAY_TO, nonce=1, valid_after="0",
            valid_before="9999999999", network="base",
            include_nonce=True):
    auth = {
        "from": PAYER, "to": to, "value": str(value),
        "validAfter": str(valid_after), "validBefore": str(valid_before),
    }
    if include_nonce:
        auth["nonce"] = "0x" + f"{nonce:064x}"
    payload = {
        "x402Version": 1, "scheme": "exact", "network": network,
        "payload": {
            "signature": "0x" + "ab" * 65,
            "authorization": auth,
        },
        "accepted": {
            "scheme": "exact", "network": "base",
            "maxAmountRequired": str(LEAD_PRICE), "asset": USDC_BASE,
            "payTo": PAY_TO, "maxTimeoutSeconds": 120,
        },
    }
    return base64.b64encode(json.dumps(payload).encode()).decode()


@pytest.fixture()
def facilitator():
    return TrustingFacilitator()


@pytest.fixture()
def client(facilitator):
    app = Flask(__name__)
    attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
    return app.test_client()


def _buy(client, header):
    return client.get(
        "/api/x402/leads/lookup?q=meridian",
        headers={"X-PAYMENT": header})


class TestW246LocalValidation:
    def test_control_good_authorization_still_serves(self, client, facilitator):
        resp = _buy(client, _header(nonce=101))
        assert resp.status_code == 200
        assert resp.get_json()["ok"] is True
        assert facilitator.settle_calls == 1

    def test_poc_bad_authorization_refused_despite_trusting_facilitator(
            self, client, facilitator):
        # The exact PoC combination: value=1, to=attacker, expired.
        resp = _buy(client, _header(
            value=1, to=ATTACKER, valid_before="1", nonce=102))
        assert resp.status_code == 402
        assert resp.get_json().get("results") is None
        assert facilitator.settle_calls == 0

    @pytest.mark.parametrize("kwargs", [
        {"value": 1},                                  # underpaid
        {"value": LEAD_PRICE - 1},                     # one atomic short
        {"to": ATTACKER},                              # wrong payee
        {"valid_before": "1"},                         # expired 1970
        {"valid_before": str(int(time.time()) - 10)},  # just expired
        {"valid_after": str(int(time.time()) + 3600)},  # not yet valid
        {"network": "ethereum"},                       # wrong network
        {"include_nonce": False},                      # missing nonce
    ])
    def test_each_local_check_refuses(self, client, facilitator, kwargs):
        resp = _buy(client, _header(nonce=103, **kwargs))
        assert resp.status_code == 402, kwargs
        assert facilitator.settle_calls == 0
        assert facilitator.verify_calls == 0, (
            "locally-invalid authorization must be refused BEFORE "
            "the facilitator is consulted")
