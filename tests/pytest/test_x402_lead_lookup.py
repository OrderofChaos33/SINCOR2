"""x402 paid lead lookup — tests for GET /api/x402/leads/lookup.

Reuses the harness pattern of tests/pytest/test_x402_trust_api.py:
a Flask app with ``attach_x402_trust_api`` and a counting mock
facilitator; payments are base64 x402 v1 payloads with an EIP-3009
authorization. The lead index under test is a fictional fixture
written to a tmp file and pointed at through ``LEAD_INDEX_PATH``
(the committed default fixture is exercised directly in one test).

Also covers scripts/export_lead_index.py (loaded by path, the repo's
script-test convention): personal-domain records never appear in the
output, incomplete records are dropped, dedupe is by case-insensitive
email, and the output is deterministic with exactly the index fields.
"""
from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path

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
MOCK_TX = "0x" + "34" * 32
PRICE = 500000  # $0.50 in USDC atomic units

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPORT_SCRIPT = REPO_ROOT / "scripts" / "export_lead_index.py"


class MockFacilitator:
    """Same double as test_x402_trust_api: verifies amount + payTo
    against the SERVER's requirements, settles with a fixed tx hash,
    counts every call."""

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
            is_valid=ok,
            payer=str(auth.get("from", "")),
            invalid_reason="" if ok else "invalid_amount_or_payto",
        )

    def settle(self, payment_payload, payment_requirements):
        self.settle_calls += 1
        auth = (payment_payload.get("payload") or {}).get("authorization") or {}
        return SettleResult(
            success=True, transaction=MOCK_TX,
            payer=str(auth.get("from", "")))


def _payment_header(*, amount: int = PRICE, nonce: int = 1) -> str:
    auth = {
        "from": PAYER,
        "to": PAY_TO,
        "value": str(amount),
        "validAfter": "0",
        "validBefore": "9999999999",
        "nonce": "0x" + f"{nonce:064x}",
    }
    payload = {
        "x402Version": 1,
        "scheme": "exact",
        "network": "base",
        "payload": {
            "signature": "0x" + "cd" * 65,
            "authorization": auth,
        },
        "accepted": {
            "scheme": "exact",
            "network": "base",
            "maxAmountRequired": str(amount),
            "asset": USDC_BASE,
            "payTo": PAY_TO,
            "maxTimeoutSeconds": 120,
        },
    }
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _lead(name, org, email, hook="h", source_url="https://x.example/"):
    return {"name": name, "org": org, "email": email,
            "hook": hook, "source_url": source_url}


FIXTURE_LEADS = [
    _lead("Mara Voss", "Meridian Example Labs",
          "mara.voss@meridian.example"),
    _lead("Tomas Rhee", "Halcyon Example Systems",
          "tomas.rhee@halcyon.example"),
    _lead("June Okafor", "Cobalt Example Works",
          "june.okafor@cobalt.example"),
]


@pytest.fixture()
def facilitator():
    return MockFacilitator()


@pytest.fixture()
def index_path(tmp_path, monkeypatch):
    path = tmp_path / "lead-index.json"
    path.write_text(json.dumps(FIXTURE_LEADS), encoding="utf-8")
    monkeypatch.setenv("LEAD_INDEX_PATH", str(path))
    return path


@pytest.fixture()
def client(facilitator, index_path):
    app = Flask(__name__)
    attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
    return app.test_client()


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

class TestDiscovery:
    def test_discovery_lists_lead_lookup_at_50_cents(self, client):
        doc = client.get("/api/x402").get_json()
        by_id = {r["id"]: r for r in doc["resources"]}
        lead = by_id["lead-lookup"]
        assert lead["available"] is True
        assert lead["method"] == "GET"
        assert lead["path"] == "/api/x402/leads/lookup"
        assert lead["amount_atomic"] == "500000"
        assert lead["price_usdc"] == "0.50"
        assert lead["asset"] == USDC_BASE
        assert lead["payTo"] == PAY_TO


# ---------------------------------------------------------------------------
# Lead lookup endpoint
# ---------------------------------------------------------------------------

class TestLeadLookup:
    def test_unpaid_returns_402_shape(self, client, facilitator):
        resp = client.get("/api/x402/leads/lookup?q=meridian")
        assert resp.status_code == 402
        body = resp.get_json()
        assert body["x402Version"] == 1
        (accepts,) = body["accepts"]
        assert accepts["scheme"] == "exact"
        assert accepts["network"] == "base"
        assert accepts["maxAmountRequired"] == "500000"
        assert accepts["asset"] == USDC_BASE
        assert accepts["payTo"] == PAY_TO
        assert accepts["resource"] == "/api/x402/leads/lookup"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_paid_lookup_by_q_returns_fixture_lead(self, client,
                                                   facilitator):
        resp = client.get(
            "/api/x402/leads/lookup?q=MERIDIAN",
            headers={"X-PAYMENT": _payment_header(nonce=11)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["count"] == 1
        (lead,) = body["results"]
        assert lead["name"] == "Mara Voss"
        assert lead["org"] == "Meridian Example Labs"
        assert lead["email"] == "mara.voss@meridian.example"
        assert set(lead) == {"name", "org", "email", "hook", "source_url"}
        assert body["settlement"]["transaction"] == MOCK_TX
        assert facilitator.settle_calls == 1

    def test_paid_lookup_by_domain_exact_match(self, client, facilitator):
        resp = client.get(
            "/api/x402/leads/lookup?domain=HALCYON.example",
            headers={"X-PAYMENT": _payment_header(nonce=12)})
        assert resp.status_code == 200
        names = [r["name"] for r in resp.get_json()["results"]]
        assert names == ["Tomas Rhee"]
        # A partial domain is NOT an exact match.
        miss = client.get(
            "/api/x402/leads/lookup?domain=halcyon",
            headers={"X-PAYMENT": _payment_header(nonce=13)})
        assert miss.status_code == 404
        assert facilitator.settle_calls == 1

    def test_paid_lookup_by_org_substring(self, client, facilitator):
        resp = client.get(
            "/api/x402/leads/lookup?org=example%20works",
            headers={"X-PAYMENT": _payment_header(nonce=14)})
        assert resp.status_code == 200
        names = [r["name"] for r in resp.get_json()["results"]]
        assert names == ["June Okafor"]

    def test_no_match_404_never_charged(self, client, facilitator):
        resp = client.get(
            "/api/x402/leads/lookup?q=no-such-thing",
            headers={"X-PAYMENT": _payment_header(nonce=15)})
        assert resp.status_code == 404
        assert resp.get_json()["error"] == "no_matches"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_missing_params_400_never_charged(self, client, facilitator):
        resp = client.get(
            "/api/x402/leads/lookup",
            headers={"X-PAYMENT": _payment_header(nonce=16)})
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "missing_query"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_index_missing_file_503_never_charged(
            self, client, facilitator, tmp_path, monkeypatch):
        # Index path points at a file that does not exist: the index
        # is unreadable, so the answer is 503 BEFORE payment and the
        # facilitator is never touched — never charged.
        missing = tmp_path / "no-such-lead-index.json"
        assert not missing.exists()
        monkeypatch.setenv("LEAD_INDEX_PATH", str(missing))
        resp = client.get(
            "/api/x402/leads/lookup?q=meridian",
            headers={"X-PAYMENT": _payment_header(nonce=20)})
        assert resp.status_code == 503
        assert resp.get_json()["error"] == "lead_index_unavailable"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_index_malformed_json_503_never_charged(
            self, client, facilitator, tmp_path, monkeypatch):
        # Index file exists but is not parseable JSON: same 503,
        # never charged.
        bad = tmp_path / "malformed-lead-index.json"
        bad.write_text("{ this is not json", encoding="utf-8")
        monkeypatch.setenv("LEAD_INDEX_PATH", str(bad))
        resp = client.get(
            "/api/x402/leads/lookup?q=meridian",
            headers={"X-PAYMENT": _payment_header(nonce=21)})
        assert resp.status_code == 503
        assert resp.get_json()["error"] == "lead_index_unavailable"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_index_not_a_list_503_never_charged(
            self, client, facilitator, tmp_path, monkeypatch):
        # Index file is valid JSON but not a list of records: the
        # index is unusable, so 503, never charged.
        not_list = tmp_path / "not-a-list-lead-index.json"
        not_list.write_text(json.dumps({"leads": FIXTURE_LEADS}),
                            encoding="utf-8")
        monkeypatch.setenv("LEAD_INDEX_PATH", str(not_list))
        resp = client.get(
            "/api/x402/leads/lookup?q=meridian",
            headers={"X-PAYMENT": _payment_header(nonce=22)})
        assert resp.status_code == 503
        assert resp.get_json()["error"] == "lead_index_unavailable"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_full_loop_unpaid_paid_replay(self, client, facilitator):
        url = "/api/x402/leads/lookup?domain=cobalt.example"
        unpaid = client.get(url)
        assert unpaid.status_code == 402
        header = _payment_header(nonce=17)
        paid = client.get(url, headers={"X-PAYMENT": header})
        assert paid.status_code == 200
        assert paid.get_json()["count"] == 1
        replay = client.get(url, headers={"X-PAYMENT": header})
        assert replay.status_code == 409
        assert replay.get_json()["error"] == "payment_already_consumed"
        assert facilitator.settle_calls == 1

    def test_result_cap_of_10_enforced(self, facilitator, tmp_path,
                                       monkeypatch):
        many = [
            _lead(f"Person {i:02d}", "Cap Example Holdings",
                  f"person{i:02d}@cap.example")
            for i in range(15)
        ]
        path = tmp_path / "big-index.json"
        path.write_text(json.dumps(many), encoding="utf-8")
        monkeypatch.setenv("LEAD_INDEX_PATH", str(path))
        app = Flask(__name__)
        attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
        resp = app.test_client().get(
            "/api/x402/leads/lookup?org=cap",
            headers={"X-PAYMENT": _payment_header(nonce=18)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["total_matches"] == 15
        assert body["count"] == 10
        assert len(body["results"]) == 10

    def test_default_fixture_index_is_committed_fiction(
            self, facilitator, monkeypatch):
        # No LEAD_INDEX_PATH: the endpoint falls back to the committed
        # fictional fixture (exactly 3 invented leads).
        monkeypatch.delenv("LEAD_INDEX_PATH", raising=False)
        app = Flask(__name__)
        attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
        resp = app.test_client().get(
            "/api/x402/leads/lookup?q=example",
            headers={"X-PAYMENT": _payment_header(nonce=19)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["total_matches"] == 3
        for lead in body["results"]:
            assert lead["email"].endswith(".example")


# ---------------------------------------------------------------------------
# Export script
# ---------------------------------------------------------------------------

def _load_export_module():
    spec = importlib.util.spec_from_file_location(
        "export_lead_index", EXPORT_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MIXED_BANK = [
    _lead("Zed Alpha", "Zulu Biz", "zed@zulu-biz.example",
          hook="hz", source_url="https://zulu.example/"),
    _lead("Amy Beta", "Alpha Biz", "amy@alpha-biz.example"),
    # Personal domains: never in the output.
    _lead("Gina Mail", "Gmail Org", "gina@gmail.com"),
    _lead("Yusuf Mail", "Yahoo Org", "yusuf@yahoo.com"),
    _lead("Pam Proton", "Proton Org", "pam@proton.me"),
    # Regional / TLD variants of blocklisted providers: also personal,
    # never in the output (exact-domain matching used to miss these).
    _lead("Invented Hotmail", "Hotmail IT Org",
          "invented-person@hotmail.it"),
    _lead("Invented Live", "Live UK Org", "invented-person@live.co.uk"),
    _lead("Invented Gmx", "Gmx DE Org", "invented-person@gmx.de"),
    _lead("Invented Yahoo", "Yahoo BR Org",
          "invented-person@yahoo.com.br"),
    # Business domain with a provider-like substring: the stem is
    # "livewiretech", not "live", so this record must survive.
    _lead("Liv Wire", "Livewire Tech", "invented@livewiretech.com"),
    # Incomplete records: dropped.
    {"name": "", "org": "No Name Co", "email": "x@noname.example"},
    {"name": "No Org", "org": "", "email": "x@noorg.example"},
    {"name": "No Email", "org": "No Email Co", "email": ""},
    {"name": "Bad Email", "org": "Bad Email Co", "email": "not-an-email"},
    # Duplicate of the first record, differing only by email case.
    _lead("Zed Duplicate", "Zulu Biz", "ZED@zulu-biz.example"),
]


class TestExportScript:
    def test_build_index_filters_dedupes_and_sorts(self):
        module = _load_export_module()
        index, counts = module.build_index(MIXED_BANK)
        assert counts == {
            "records_in": 15,
            "personal_domain_excluded": 7,
            "dropped_incomplete": 4,
            "duplicates_removed": 1,
            "final_index_size": 3,
        }
        emails = [r["email"] for r in index]
        assert emails == ["amy@alpha-biz.example",
                          "invented@livewiretech.com",
                          "zed@zulu-biz.example"]
        for record in index:
            assert set(record) == {"name", "org", "email", "hook",
                                   "source_url"}
            domain = record["email"].rsplit("@", 1)[-1].lower()
            assert domain not in module.PERSONAL_DOMAINS
        # Sorted by org (Alpha Biz before Zulu Biz); deterministic.
        again, _ = module.build_index(MIXED_BANK)
        assert again == index

    def test_cli_writes_index_and_prints_counts(self, tmp_path, capsys):
        module = _load_export_module()
        bank = tmp_path / "bank.json"
        bank.write_text(json.dumps(MIXED_BANK), encoding="utf-8")
        out = tmp_path / "index.json"
        assert module.main([str(bank), "--out", str(out)]) == 0
        printed = capsys.readouterr().out
        assert "records in: 15" in printed
        assert "personal-domain excluded: 7" in printed
        assert "dropped-incomplete: 4" in printed
        assert "duplicates removed: 1" in printed
        assert "final index size: 3" in printed
        written = json.loads(out.read_text(encoding="utf-8"))
        assert [r["org"] for r in written] == [
            "Alpha Biz", "Livewire Tech", "Zulu Biz"]

    def test_business_and_institutional_mail_subdomains_survive(self):
        module = _load_export_module()
        bank = [
            # Business mail subdomain: the full domain's first label
            # is "mail" (a provider stem), but the registrable domain
            # is acmebots.com, whose stem is not — must survive.
            _lead("Invented Biz", "Acme Bots Example",
                  "invented@mail.acmebots.com"),
            # Institutional mail subdomain: same reasoning for a
            # university-style .it address — must survive.
            _lead("Invented Scholar", "Polytechnic Example",
                  "invented@mail.polytechnic-example.it"),
            # Regional variants of blocklisted providers: the
            # registrable domain IS the provider domain (co.uk is a
            # two-part suffix, so live.co.uk is registrable whole) —
            # must remain excluded.
            _lead("Invented Live UK", "Live UK Org",
                  "invented-person@live.co.uk"),
            _lead("Invented Hotmail IT", "Hotmail IT Org",
                  "invented-person@hotmail.it"),
            # Two-part suffix com.br: yahoo.com.br is registrable
            # whole, stem "yahoo" — must remain excluded.
            _lead("Invented Yahoo BR", "Yahoo BR Org",
                  "invented-person@yahoo.com.br"),
        ]
        index, counts = module.build_index(bank)
        assert counts == {
            "records_in": 5,
            "personal_domain_excluded": 3,
            "dropped_incomplete": 0,
            "duplicates_removed": 0,
            "final_index_size": 2,
        }
        emails = {r["email"] for r in index}
        assert emails == {"invented@mail.acmebots.com",
                          "invented@mail.polytechnic-example.it"}
        for regional in ("invented-person@live.co.uk",
                         "invented-person@hotmail.it",
                         "invented-person@yahoo.com.br"):
            assert regional not in emails

    def test_regional_variants_excluded_business_substring_survives(self):
        module = _load_export_module()
        index, _ = module.build_index(MIXED_BANK)
        emails = {r["email"] for r in index}
        # No regional / TLD variant of a blocklisted provider appears.
        for regional in ("invented-person@hotmail.it",
                         "invented-person@live.co.uk",
                         "invented-person@gmx.de",
                         "invented-person@yahoo.com.br"):
            assert regional not in emails
        # A business domain whose stem merely contains a provider name
        # ("livewiretech" contains "live") is NOT excluded.
        assert "invented@livewiretech.com" in emails
