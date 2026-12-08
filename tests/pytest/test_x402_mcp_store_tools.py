"""x402 store tools over MCP — END-TO-END settlement tests.

These are not unit fixtures of the proxy: the MCP dispatcher's
tools/call is wired, through the module's documented transport seam
(``mcp_server._store_request``), onto a REAL Flask test client
running the actual trust-data API with a mock facilitator. Every
test below is the full round trip a paying agent performs:

    tools/call (no payment)  -> HTTP 402 challenge, verbatim
    tools/call (x402_payment) -> facilitator verify + settle
                              -> the endpoint's computed result
    tools/call (same payment) -> HTTP 409 replay, never settled twice

Covered: tools/list carries the live store tools with prices and
NOT the pending-merge ones; the registry holds all nine entries
(lead_lookup live since PR #792; flipped when its branch landed);
sanctions, KYA and verdict round trips; MCP result == HTTP result
for the same paid call; unknown KYA agent -> 404 surfaced, no
charge; pending tool -> unknown-tool error.
"""
from __future__ import annotations

import base64
import datetime
import json
import time

import pytest
from eth_account import Account
from flask import Flask

import sincor2.kya_trust_score as kts
import sincor2.mcp_server as ms
import sincor2.sanctions_screen as ss
from sincor2.kya.registry import KYARegistry, MIN_STAKE_WEI
from sincor2.onchain.stake_ledger import StakeLedger
from sincor2.a2a_integration import ReputationLedger
from sincor2.x402_trust_api import (
    USDC_BASE,
    SettleResult,
    VerifyResult,
    attach_x402_trust_api,
)

PAY_TO = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
PAYER = "0x1111111111111111111111111111111111111111"
MOCK_TX = "0x" + "12" * 32

FLAGGED = "0x252a8bd2319d8a555b872990601221b3a2053bce"
CLEAN = "0x000000000000000000000000000000000000dEaD"
AGENT = "agent-veteran"
WALLET = "0x2222222222222222222222222222222222222222"
ONE_AXM = 10 ** 18
DAY = 86400


class MockFacilitator:
    def __init__(self) -> None:
        self.verify_calls = 0
        self.settle_calls = 0

    def verify(self, payment_payload, payment_requirements):
        self.verify_calls += 1
        auth = (payment_payload.get("payload") or {}).get("authorization") or {}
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
        auth = (payment_payload.get("payload") or {}).get("authorization") or {}
        return SettleResult(
            success=True, transaction=MOCK_TX,
            payer=str(auth.get("from", "")))


def _payment_header(*, amount: int, nonce: int = 1) -> str:
    auth = {
        "from": PAYER, "to": PAY_TO, "value": str(amount),
        "validAfter": "0", "validBefore": "9999999999",
        "nonce": "0x" + f"{nonce:064x}",
    }
    payload = {
        "x402Version": 1, "scheme": "exact", "network": "base",
        "payload": {"signature": "0x" + "ab" * 65, "authorization": auth},
        "accepted": {
            "scheme": "exact", "network": "base",
            "maxAmountRequired": str(amount), "asset": USDC_BASE,
            "payTo": PAY_TO, "maxTimeoutSeconds": 120,
        },
    }
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _snapshot() -> dict:
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return {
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


@pytest.fixture()
def facilitator():
    return MockFacilitator()


@pytest.fixture()
def http_client(facilitator):
    app = Flask(__name__)
    attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
    return app.test_client()


@pytest.fixture()
def stack(http_client, facilitator, monkeypatch):
    """Wire the MCP transport seam onto the real Flask stack."""
    monkeypatch.setattr(ss, "load_screen_snapshot", _snapshot)

    def transport(method, path, *, query=None, json_body=None,
                  payment=None):
        headers = {}
        if payment:
            headers["X-PAYMENT"] = payment
        if method == "GET":
            resp = http_client.get(path, query_string=query or {},
                                   headers=headers)
        else:
            resp = http_client.post(path, json=json_body or {},
                                    headers=headers)
        return {"ok": resp.status_code < 300, "status": resp.status_code,
                "data": resp.get_json(silent=True)}

    monkeypatch.setattr(ms, "_store_request", transport)
    return http_client


@pytest.fixture()
def kya_stores(tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path / "kya-data"))
    reg = KYARegistry()
    rec = reg.list_agent({"agent_id": AGENT, "wallet": WALLET})
    reg.bind(AGENT, WALLET)
    reg.apply_stake(rec["kya_id"], str(MIN_STAKE_WEI), "0xstake")
    reg.verify(rec["kya_id"])

    ledger = StakeLedger(path=str(tmp_path / "stake.json"))
    ledger.deposit(AGENT, 20 * ONE_AXM)
    t0 = int(time.time()) - 90 * DAY
    posters = ["poster-1", "poster-2", "poster-3"]
    ledger.record_completion(AGENT, "task-0", poster_id=posters[0], at=t0)
    for i in range(1, 25):
        ledger.record_completion(
            AGENT, f"task-{i}", poster_id=posters[i % 3], at=t0 + 89 * DAY)

    rep = ReputationLedger(db_path=str(tmp_path / "rep.db"))
    for i in range(5):
        rep.record("wallet:" + WALLET, "skill-x", f"settle-{i}", ONE_AXM)

    monkeypatch.setattr(
        kts, "load_kya_record",
        lambda agent_id=None, wallet=None: reg.lookup(
            agent_id=agent_id, wallet=wallet))
    monkeypatch.setattr(
        kts, "load_stake_view",
        lambda agent_id, now=None: kts.stake_view_from_ledger(
            ledger, agent_id, now=now))
    monkeypatch.setattr(
        kts, "load_settlement_count",
        lambda agent_id=None, wallet=None: sum(
            rep.score(k) for k in kts.settlement_keys(agent_id, wallet)))
    return {"reg": reg, "ledger": ledger, "rep": rep}


def _call(name, arguments, rpc_id=1):
    resp = ms.handle_message({
        "jsonrpc": "2.0", "id": rpc_id, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    assert resp is not None and "result" in resp, resp
    result = resp["result"]
    text = result["content"][0]["text"]
    return result.get("isError", False), json.loads(text)


class TestToolListing:
    def test_list_has_live_store_tools_with_prices(self, stack):
        resp = ms.handle_message({"jsonrpc": "2.0", "id": 1,
                                  "method": "tools/list", "params": {}})
        tools = {t["name"]: t for t in resp["result"]["tools"]}
        for name, price in (("sanctions_screen", "0.01"),
                            ("kya_trust_score", "0.02"),
                            ("payment_verdict", "0.05"),
                            ("authorization_verify", "0.02"),
                            ("settlement_proof", "0.02"),
                            ("agent_standing", "0.02"),
                            ("contract_screen", "0.25"),
                            ("threat_intel", "0.10"),
                            ("lead_lookup", "0.50")):
            assert name in tools
            ann = tools[name]["annotations"]
            assert ann["x402_price_usd"] == price
            assert ann["x402_network"] == "base"
            assert price in tools[name]["description"]

    def test_pending_tools_not_listed(self, stack):
        resp = ms.handle_message({"jsonrpc": "2.0", "id": 1,
                                  "method": "tools/list", "params": {}})
        names = [t["name"] for t in resp["result"]["tools"]]
        for pending in ():
            assert pending not in names
        # All nine store tools are live now: none may be pending.
        assert not [n for n, e in ms.STORE_TOOLS.items()
                    if e["pending_merge"]]

    def test_registry_holds_all_nine_with_pending_flags(self):
        assert set(ms.STORE_TOOLS) == {
            "sanctions_screen", "kya_trust_score", "payment_verdict",
            "authorization_verify", "settlement_proof", "agent_standing",
            "contract_screen", "threat_intel", "lead_lookup"}
        assert ms.STORE_TOOLS["lead_lookup"]["pending_merge"] is False
        assert ms.STORE_TOOLS["lead_lookup"]["price"] == "0.50"
        assert ms.STORE_TOOLS["lead_lookup"]["branch"] == "main"

    def test_pending_tool_call_is_unknown_tool(self, stack):
        # Every store tool is live now, so the unknown-tool path is
        # exercised with a name that is not in the registry at all.
        resp = ms.handle_message({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "no_such_store_tool",
                       "arguments": {"q": "Acme"}}})
        assert resp["error"]["code"] == -32601


class TestSanctionsRoundTrip:
    def test_unpaid_challenge_then_paid_result_then_replay_409(
            self, stack, facilitator):
        # 1. Unpaid: the HTTP 402 body verbatim, facilitator untouched.
        is_err, challenge = _call("sanctions_screen", {"address": CLEAN})
        assert is_err is True
        assert challenge["x402Version"] == 1
        assert challenge["accepts"][0]["maxAmountRequired"] == "10000"
        assert challenge["accepts"][0]["resource"] == \
            "/api/x402/sanctions-screen"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

        # 2. Paid: settled once, the endpoint's own answer returned.
        header = _payment_header(amount=10000, nonce=1)
        is_err, body = _call(
            "sanctions_screen",
            {"address": CLEAN, "x402_payment": header}, rpc_id=2)
        assert is_err is False
        assert body["verdict"] == "clean"
        assert body["address"] == CLEAN
        assert facilitator.settle_calls == 1

        # 3. Replay of the same payment: 409 surfaced, no second settle.
        is_err, body = _call(
            "sanctions_screen",
            {"address": CLEAN, "x402_payment": header}, rpc_id=3)
        assert is_err is True
        assert body["http_status"] == 409
        assert facilitator.settle_calls == 1

    def test_mcp_result_matches_http_result(self, stack, http_client):
        http_body = http_client.get(
            f"/api/x402/sanctions-screen?address={FLAGGED}",
            headers={"X-PAYMENT": _payment_header(amount=10000,
                                                  nonce=7)}).get_json()
        is_err, mcp_body = _call(
            "sanctions_screen",
            {"address": FLAGGED,
             "x402_payment": _payment_header(amount=10000, nonce=8)},
            rpc_id=2)
        assert is_err is False
        # The MCP result is the HTTP endpoint's answer, field for
        # field on everything the endpoint computes.
        for key in ("verdict", "status", "address", "detail"):
            assert mcp_body[key] == http_body[key]


class TestKyaRoundTrip:
    def test_paid_scored_result(self, stack, facilitator, kya_stores):
        is_err, body = _call(
            "kya_trust_score",
            {"agent_id": AGENT,
             "x402_payment": _payment_header(amount=20000, nonce=3)})
        assert is_err is False
        assert body["status"] == "scored"
        assert body["agent_id"] == AGENT
        assert facilitator.settle_calls == 1

    def test_unknown_agent_404_no_charge(
            self, stack, facilitator, kya_stores):
        is_err, body = _call(
            "kya_trust_score",
            {"agent_id": "ghost-agent",
             "x402_payment": _payment_header(amount=20000, nonce=4)})
        assert is_err is True
        assert body["http_status"] == 404
        assert facilitator.settle_calls == 0


class TestVerdictRoundTrip:
    def test_unpaid_challenge_is_005(self, stack, facilitator, kya_stores):
        is_err, challenge = _call(
            "payment_verdict",
            {"payer_wallet": WALLET, "payee_wallet": CLEAN,
             "amount": 125.0})
        assert is_err is True
        assert challenge["accepts"][0]["maxAmountRequired"] == "50000"
        assert facilitator.settle_calls == 0

    def test_paid_allow_for_registered_clean_payer(
            self, stack, facilitator, kya_stores):
        is_err, body = _call(
            "payment_verdict",
            {"payer_wallet": WALLET, "payee_wallet": CLEAN,
             "amount": 125.0,
             "x402_payment": _payment_header(amount=50000, nonce=5)},
            rpc_id=2)
        assert is_err is False
        assert body["verdict"] == "allow"
        assert body["reason_code"] is None
        assert facilitator.settle_calls == 1

    def test_paid_unregistered_payer_hold_reason_code(
            self, stack, facilitator, kya_stores):
        is_err, body = _call(
            "payment_verdict",
            {"payer_agent_id": "ghost-agent", "payee_wallet": CLEAN,
             "amount": 10.0,
             "x402_payment": _payment_header(amount=50000, nonce=6)},
            rpc_id=3)
        assert is_err is False
        assert body["verdict"] == "hold"
        assert body["reason_code"] == "UNREGISTERED_ENTITY"
        assert facilitator.settle_calls == 1


class TestStoreRequestTransport:
    """The REAL _store_request (urllib) — the e2e tests above
    substitute the transport seam, so this test pins the production
    implementation itself: payment header forwarded, query encoded,
    JSON parsed. urlopen is substituted; no socket is touched."""

    def test_forwards_payment_header_and_query(self, monkeypatch):
        captured = {}

        class _Resp:
            status = 200

            def read(self):
                return b'{"ok": true, "verdict": "clean"}'

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["headers"] = {
                k.lower(): v for k, v in req.headers.items()}
            return _Resp()

        import urllib.request
        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        # Deliberately NOT the stack fixture: the real implementation.
        resp = ms._store_request(
            "GET", "/api/x402/sanctions-screen",
            query={"address": CLEAN}, payment="PAYLOAD-B64")
        assert resp["ok"] is True
        assert resp["data"]["verdict"] == "clean"
        assert captured["method"] == "GET"
        assert "address=" in captured["url"]
        assert captured["headers"].get("x-payment") == "PAYLOAD-B64"
