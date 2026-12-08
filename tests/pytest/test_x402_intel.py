"""x402 threat-intel resource — tests.

Serve tests run against a FICTIONAL fixture snapshot (invented
items about invented widgets) substituted at the loader seam — the
real dev-watch content is never a test fixture. Separately: the
export script is run against a synthetic log, and the SHIPPED
snapshot is sanity-checked as an artifact (curated-starter mode,
exactly items 580-582, no internal markers).

Covered: discovery at $0.10; unpaid → 402; paid latest (newest
first); keyword match; zero matches → 404 uncharged; non-numeric
limit → 400 uncharged; empty snapshot → 503 uncharged; replay →
409 with a single settle.
"""
from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path

import pytest
from flask import Flask

import sincor2.x402_intel as intel
from sincor2.x402_trust_api import (
    USDC_BASE,
    SettleResult,
    VerifyResult,
    attach_x402_trust_api,
)

PAY_TO = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
PAYER = "0x1111111111111111111111111111111111111111"
MOCK_TX = "0x" + "12" * 32
PRICE = 100000  # $0.10

FIXTURE_SNAPSHOT = {
    "mode": "fixture",
    "stats": {"total_numbered_items_in_log": 3, "included": 3,
              "excluded": 0},
    "items": [
        {"id": 1, "title": "Widget protocol advisory: frobnicate "
                           "overflow",
         "severity": "high", "source_date": "2026-01-01",
         "summary": "A fictional overflow in the widget frobnicator.",
         "hedge": "Upgrade the widget to 2.0.",
         "sources": ["https://example.invalid/widget-advisory"]},
        {"id": 2, "title": "Fake gizmo servers spreading on GitHub",
         "severity": "unspecified", "source_date": "2026-01-02",
         "summary": "Fictional trojanized gizmo servers run code at "
                    "startup.",
         "hedge": "Install gizmos only from an allowlist.",
         "sources": ["https://example.invalid/gizmo-campaign"]},
        {"id": 3, "title": "CVE-0000-0000 gizmo schema issue",
         "severity": "medium", "source_date": "2026-01-03",
         "summary": "A fictional schema resolution flaw in gizmo "
                    "clients.",
         "hedge": "Disable external schema references.",
         "sources": ["https://example.invalid/cve-0000-0000"]},
    ],
}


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
        "payload": {"signature": "0x" + "ab" * 65,
                    "authorization": auth},
        "accepted": {
            "scheme": "exact", "network": "base",
            "maxAmountRequired": str(amount), "asset": USDC_BASE,
            "payTo": PAY_TO, "maxTimeoutSeconds": 120,
        },
    }
    return base64.b64encode(json.dumps(payload).encode()).decode()


@pytest.fixture()
def facilitator():
    return MockFacilitator()


@pytest.fixture()
def client(facilitator):
    app = Flask(__name__)
    attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
    return app.test_client()


@pytest.fixture()
def fixture_snapshot(monkeypatch):
    monkeypatch.setattr(
        intel, "load_intel_snapshot", lambda: FIXTURE_SNAPSHOT)


class TestDiscovery:
    def test_discovery_lists_threat_intel(self, client):
        doc = client.get("/api/x402").get_json()
        by_id = {r["id"]: r for r in doc["resources"]}
        entry = by_id["threat-intel"]
        assert entry["available"] is True
        assert entry["path"] == "/api/x402/intel"
        assert entry["amount_atomic"] == "100000"
        assert entry["price_usdc"] == "0.10"


class TestIntel:
    def test_unpaid_is_402_facilitator_untouched(
            self, client, facilitator, fixture_snapshot):
        resp = client.get("/api/x402/intel")
        assert resp.status_code == 402
        assert resp.get_json()["accepts"][0]["maxAmountRequired"] == "100000"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_paid_latest_newest_first(
            self, client, facilitator, fixture_snapshot):
        resp = client.get(
            "/api/x402/intel",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["mode"] == "fixture"
        assert [it["id"] for it in body["items"]] == [3, 2, 1]
        assert body["items"][0]["severity"] == "medium"
        assert facilitator.settle_calls == 1

    def test_paid_keyword_match(
            self, client, facilitator, fixture_snapshot):
        resp = client.get(
            "/api/x402/intel?q=GIZMO",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert [it["id"] for it in body["items"]] == [3, 2]
        assert facilitator.settle_calls == 1

    def test_paid_limit_clamps(
            self, client, facilitator, fixture_snapshot):
        resp = client.get(
            "/api/x402/intel?limit=2",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        assert resp.get_json()["count"] == 2

    def test_no_match_404_uncharged(
            self, client, facilitator, fixture_snapshot):
        resp = client.get(
            "/api/x402/intel?q=nonexistent-topic",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 404
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_bad_limit_400_uncharged(
            self, client, facilitator, fixture_snapshot):
        resp = client.get(
            "/api/x402/intel?limit=abc",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 400
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_empty_snapshot_503_uncharged(
            self, client, facilitator, monkeypatch):
        monkeypatch.setattr(
            intel, "load_intel_snapshot",
            lambda: {"mode": "fixture", "items": []})
        resp = client.get(
            "/api/x402/intel",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 503
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_replay_409_single_settle(
            self, client, facilitator, fixture_snapshot):
        header = _payment_header(amount=PRICE, nonce=31)
        first = client.get("/api/x402/intel",
                           headers={"X-PAYMENT": header})
        assert first.status_code == 200
        second = client.get("/api/x402/intel",
                            headers={"X-PAYMENT": header})
        assert second.status_code == 409
        assert facilitator.settle_calls == 1


class TestExportScript:
    def test_export_counts_and_curated_sources(self, tmp_path):
        log = tmp_path / "log.md"
        sections = []
        for n in (579, 580, 581, 582, 583):
            sections.append(f"### {n}. Synthetic item {n}\n")
            if n == 580:
                sections.append(
                    "- **Sources:** https://llm4agents.com/blog/"
                    "x402-auth-capture-arc-usdc-gas-token-balance-"
                    "delta-audit ; https://github.com/x402-foundation/"
                    "x402/issues/4554\n")
            elif n == 581:
                sections.append(
                    "- **Sources:** https://dailyaibrief.com/news/"
                    "miou-trojanized-mcp-servers-still-spreading-"
                    "github-lSvcTq4Z\n")
            elif n == 582:
                sections.append(
                    "- **Sources:** https://cvefeed.io/vuln/detail/"
                    "CVE-2026-144453 ; https://www.vulncheck.com/"
                    "advisories/agentcrew-before-0.25.1-ssrf-and-"
                    "local-file-read-via-mcp-ref-resolution\n")
        log.write_text("\n".join(sections), encoding="utf-8")
        out = tmp_path / "snapshot.json"
        repo_root = Path(__file__).resolve().parents[2]
        proc = subprocess.run(
            [sys.executable,
             str(repo_root / "scripts" / "export_x402_intel.py"),
             "--log", str(log), "--out", str(out)],
            capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr
        snap = json.loads(out.read_text(encoding="utf-8"))
        assert snap["mode"] == "curated-starter"
        assert snap["stats"]["total_numbered_items_in_log"] == 5
        assert snap["stats"]["included"] == 3
        assert snap["stats"]["excluded"] == 2
        assert [it["id"] for it in snap["items"]] == [580, 581, 582]


class TestShippedSnapshot:
    def test_shipped_snapshot_is_the_curated_starter_set(self):
        snap = intel.load_intel_snapshot()
        assert snap["mode"] == "curated-starter"
        assert [it["id"] for it in snap["items"]] == [580, 581, 582]
        text = json.dumps(snap)
        # Content rule: no internal markers may ship.
        assert "Touches our stack" not in text
        assert "SINCOR2" not in text
        for it in snap["items"]:
            assert it["sources"], it["id"]
            assert all(s.startswith("https://")
                       for s in it["sources"])
