"""x402 v2 / Bazaar showcase — Lane K2 tests.

Covers the Dec 29, 2026 showcase build on sincor2.x402_trust_api:

- the discovery document is x402 v2, config-driven (prices equal
  config/x402_pricing.yaml trust_api.resources), and every listed
  resource carries a v2 ``accepts`` entry and a locally-valid
  ``extensions.bazaar`` declaration;
- ``/.well-known/x402`` serves the same document;
- unpaid challenges are v2 by default (with PAYMENT-REQUIRED) and
  v1 when a legacy client asks;
- a v2 payment (PAYMENT-SIGNATURE) settles through the standard
  facilitator interface and returns both response headers;
- the CDP facilitator client receives a v2 facilitator payload
  whose paymentPayload carries ``resource`` and ``extensions``
  (the Bazaar indexing fields), with server-side injection when
  the client omitted them;
- facilitator selection: CDP only when CDP credentials/host are in
  play, the keyless path otherwise; CDP credentials are attached
  only to the allowlisted CDP host;
- no SINC asset or SINC pricing anywhere on the payment surface
  (config defaults, discovery document, agent card).
"""
from __future__ import annotations

import base64
import datetime
import json
import re
from pathlib import Path

import pytest
import yaml
from flask import Flask

import sincor2.sanctions_screen as ss
from sincor2.x402_trust_api import (
    USDC_BASE,
    CdpFacilitatorClient,
    HttpFacilitatorClient,
    SettleResult,
    VerifyResult,
    attach_x402_trust_api,
    discovery_document,
    facilitator_from_env,
)

PAY_TO = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
PAYER = "0x1111111111111111111111111111111111111111"
MOCK_TX = "0x" + "34" * 32
CLEAN = "0x000000000000000000000000000000000000dEaD"
FLAGGED = "0x252a8bd2319d8a555b872990601221b3a2053bce"

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG = yaml.safe_load(
    (REPO_ROOT / "config" / "x402_pricing.yaml").read_text("utf-8"))


def _vendored_validator():
    import sys
    vendored = REPO_ROOT / "packages" / "sincor-x402" / "src"
    if str(vendored) not in sys.path:
        sys.path.insert(0, str(vendored))
    from sincor_x402.discovery import validate_bazaar_extension
    return validate_bazaar_extension


class MockFacilitator:
    """Same contract as test_x402_trust_api's mock: verify against
    the SERVER's (v1) requirement, settle with a fixed tx."""

    def __init__(self) -> None:
        self.verify_calls = 0
        self.settle_calls = 0

    def verify(self, payment_payload, payment_requirements):
        self.verify_calls += 1
        auth = (payment_payload.get("payload") or {}).get(
            "authorization") or {}
        ok = (
            int(auth.get("value", 0))
            >= int(payment_requirements["maxAmountRequired"])
            and str(auth.get("to", "")).lower()
            == str(payment_requirements["payTo"]).lower()
        )
        return VerifyResult(
            is_valid=ok, payer=str(auth.get("from", "")),
            invalid_reason="" if ok else "invalid_amount_or_payto")

    def settle(self, payment_payload, payment_requirements):
        self.settle_calls += 1
        auth = (payment_payload.get("payload") or {}).get(
            "authorization") or {}
        return SettleResult(
            success=True, transaction=MOCK_TX,
            payer=str(auth.get("from", "")))


class CapturingCdpClient(CdpFacilitatorClient):
    """CDP client with the network replaced by a recorder: captures
    the exact facilitator bodies _post would send."""

    def __init__(self) -> None:
        super().__init__("https://api.cdp.coinbase.com/platform/v2/x402")
        self.bodies = []

    def _post(self, path, payment_payload, payment_requirements):
        self.bodies.append({
            "path": path,
            "x402Version": 2,
            "paymentPayload": payment_payload,
            "paymentRequirements": payment_requirements,
        })
        if path == "/verify":
            return {"isValid": True, "payer": PAYER}
        return {"success": True, "transaction": MOCK_TX, "payer": PAYER}


@pytest.fixture()
def facilitator():
    return MockFacilitator()


@pytest.fixture()
def client(facilitator):
    app = Flask(__name__)
    attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
    return app.test_client()


@pytest.fixture()
def fresh_snapshot(monkeypatch):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    snap = {
        "source": "OFAC SDN (test fixture)",
        "source_url": "https://example.invalid/sdn.xml",
        "publication_date": "2026-10-21",
        "fetched_at": now,
        "entry_count": 1,
        "record_count": 1,
        "entries": [{
            "uid": "99999", "name": "TEST, Listed", "type": "individual",
            "programs": ["CYBER2"],
            "digital_currency_addresses": [
                {"currency": "ETH", "address": FLAGGED}],
        }],
    }
    monkeypatch.setattr(ss, "load_screen_snapshot", lambda: snap)
    return snap


def _auth(amount: int, nonce: int = 7) -> dict:
    return {
        "from": PAYER, "to": PAY_TO, "value": str(amount),
        "validAfter": "0", "validBefore": "9999999999",
        "nonce": "0x" + f"{nonce:064x}",
    }


def _v2_header(amount: int, *, with_resource_extensions: bool = True,
               nonce: int = 7) -> str:
    payload = {
        "x402Version": 2,
        "accepted": {
            "scheme": "exact", "network": "eip155:8453",
            "amount": str(amount), "asset": USDC_BASE,
            "payTo": PAY_TO, "maxTimeoutSeconds": 120,
            "extra": {"name": "USD Coin", "version": "2"},
        },
        "payload": {
            "signature": "0x" + "ab" * 65,
            "authorization": _auth(amount, nonce),
        },
    }
    if with_resource_extensions:
        payload["resource"] = {
            "url": "/api/x402/sanctions-screen",
            "description": "client-supplied",
            "mimeType": "application/json",
        }
    return base64.b64encode(json.dumps(payload).encode()).decode()


# ---------------------------------------------------------------------------
# Discovery document: v2, config-driven, Bazaar-declared
# ---------------------------------------------------------------------------

class TestDiscoveryV2:
    def test_document_is_v2_and_matches_config(self):
        doc = discovery_document(PAY_TO)
        assert doc["x402Version"] == 2
        cfg = CONFIG["trust_api"]["resources"]
        by_id = {r["id"]: r for r in doc["resources"]}
        assert set(by_id) == set(cfg)
        for rid, entry in cfg.items():
            res = by_id[rid]
            atomic = str(int(round(float(entry["amount_usdc"]) * 1_000_000)))
            assert res["amount_atomic"] == atomic
            (accepts,) = res["accepts"]
            assert accepts["scheme"] == "exact"
            assert accepts["network"] == "eip155:8453"
            assert accepts["amount"] == atomic
            assert accepts["asset"] == USDC_BASE
            assert accepts["payTo"] == PAY_TO

    def test_every_resource_declares_valid_bazaar(self):
        validate = _vendored_validator()
        doc = discovery_document(PAY_TO)
        assert doc["resources"], "catalog must not be empty"
        for res in doc["resources"]:
            assert validate(res["extensions"]) == [], res["id"]
            info_input = res["extensions"]["bazaar"]["info"]["input"]
            assert info_input["method"] == res["method"]

    def test_unbacked_report_not_discoverable(self):
        doc = discovery_document(PAY_TO)
        ids = {r["id"] for r in doc["resources"]}
        assert "contract-security-report" not in ids

    def test_well_known_serves_same_document(self, client):
        a = client.get("/api/x402").get_json()
        b = client.get("/.well-known/x402")
        assert b.status_code == 200
        assert b.get_json() == a


# ---------------------------------------------------------------------------
# Challenges and paid flow
# ---------------------------------------------------------------------------

class TestChallenges:
    def test_v2_challenge_has_payment_required_header(
            self, client, fresh_snapshot):
        resp = client.get(f"/api/x402/sanctions-screen?address={CLEAN}")
        assert resp.status_code == 402
        header = resp.headers.get("PAYMENT-REQUIRED")
        assert header
        decoded = json.loads(base64.b64decode(header))
        assert decoded["x402Version"] == 2
        assert decoded["resource"]["url"] == "/api/x402/sanctions-screen"
        assert "bazaar" in decoded["extensions"]

    def test_v2_payment_settles(self, client, facilitator, fresh_snapshot):
        resp = client.get(
            f"/api/x402/sanctions-screen?address={CLEAN}",
            headers={"PAYMENT-SIGNATURE": _v2_header(10000)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["settlement"]["transaction"] == MOCK_TX
        assert resp.headers.get("PAYMENT-RESPONSE")
        assert resp.headers.get("X-PAYMENT-RESPONSE")
        assert facilitator.verify_calls == 1
        assert facilitator.settle_calls == 1

    def test_v2_payment_wrong_amount_refused(
            self, client, facilitator, fresh_snapshot):
        resp = client.get(
            f"/api/x402/sanctions-screen?address={CLEAN}",
            headers={"PAYMENT-SIGNATURE": _v2_header(5000, nonce=9)})
        assert resp.status_code == 402
        assert facilitator.settle_calls == 0


# ---------------------------------------------------------------------------
# CDP facilitator wiring (mocked network)
# ---------------------------------------------------------------------------

class TestCdpWiring:
    @pytest.fixture()
    def cdp_client(self):
        return CapturingCdpClient()

    @pytest.fixture()
    def cdp_app_client(self, cdp_client):
        app = Flask(__name__)
        attach_x402_trust_api(app, facilitator=cdp_client, pay_to=PAY_TO)
        return app.test_client()

    def test_v1_payment_translated_to_v2_facilitator_payload(
            self, cdp_app_client, cdp_client, fresh_snapshot):
        # A v1 client pays; CDP still receives a v2 payload carrying
        # resource + extensions (injected server-side).
        auth = _auth(10000, nonce=11)
        v1 = {
            "x402Version": 1, "scheme": "exact", "network": "base",
            "payload": {"signature": "0x" + "ab" * 65,
                        "authorization": auth},
        }
        header = base64.b64encode(json.dumps(v1).encode()).decode()
        resp = cdp_app_client.get(
            f"/api/x402/sanctions-screen?address={CLEAN}",
            headers={"X-PAYMENT": header})
        assert resp.status_code == 200
        assert [b["path"] for b in cdp_client.bodies] == [
            "/verify", "/settle"]
        for body in cdp_client.bodies:
            assert body["x402Version"] == 2
            pp = body["paymentPayload"]
            assert pp["resource"]["url"] == "/api/x402/sanctions-screen"
            assert "bazaar" in pp["extensions"]
            assert body["paymentRequirements"]["network"] == "eip155:8453"
            assert body["paymentRequirements"]["amount"] == "10000"

    def test_facilitator_selection(self, monkeypatch):
        for var in ("CDP_API_KEY_ID", "CDP_API_KEY_SECRET", "CDP_API_KEY",
                    "SINCOR_X402_FACILITATOR_URL",
                    "SINCOR_X402_FACILITATOR_API_KEY"):
            monkeypatch.delenv(var, raising=False)
        plain = facilitator_from_env()
        assert isinstance(plain, HttpFacilitatorClient)
        assert not isinstance(plain, CdpFacilitatorClient)

        monkeypatch.setenv("CDP_API_KEY", "test-bearer-token")
        cdp = facilitator_from_env()
        assert isinstance(cdp, CdpFacilitatorClient)

    def test_cdp_auth_only_for_allowlisted_host(self, monkeypatch):
        monkeypatch.setenv("CDP_API_KEY", "test-bearer-token")
        client = CdpFacilitatorClient()
        good = client._auth_headers(
            "https://api.cdp.coinbase.com/platform/v2/x402/verify")
        assert good == {"Authorization": "Bearer test-bearer-token"}
        evil = client._auth_headers("https://evil.example/verify")
        assert evil == {}
        plain_http = client._auth_headers(
            "http://api.cdp.coinbase.com/platform/v2/x402/verify")
        assert plain_http == {}


# ---------------------------------------------------------------------------
# No SINC anywhere on the payment surface
# ---------------------------------------------------------------------------

class TestNoSinc:
    def test_config_defaults_usdc_and_no_amount_sinc(self):
        assert CONFIG["defaults"]["token"] == "USDC"
        for entry in (CONFIG.get("resources") or {}).values():
            assert "amount_sinc" not in entry

    def test_discovery_document_has_no_sinc_token(self):
        blob = json.dumps(discovery_document(PAY_TO))
        assert not re.search(r"\bSINC\b", blob)
        assert not re.search(r"\bSINC\b", blob.replace("SINCOR", ""))

    def test_agent_card_usdc_first_no_sinc(self):
        from sincor2.a2a_integration import build_agent_card
        card = build_agent_card()
        assert "USDC" in card.description
        assert "pay in AXIOM (AXM) on Base" not in card.description
        for skill in card.skills:
            assert "SINC" not in skill.tags
            assert "AXM/SINC" not in skill.description
        x402_method = card.payment_methods[0]
        assert x402_method["scheme"] == "x402"
        assert x402_method["acceptedTokens"] == ["USDC"]

    def test_store_x402_section_resources(self):
        from sincor2.blueprints.store import _x402_store_resources
        resources = _x402_store_resources()
        cfg = CONFIG["trust_api"]["resources"]
        assert {r["id"] for r in resources} == set(cfg)
        for r in resources:
            expected = f"{float(cfg[r['id']]['amount_usdc']):.2f}"
            assert r["price_usdc"] == expected
