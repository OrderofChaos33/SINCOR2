"""Free public scan tests (/scan, founder directive 2026-12-03).

The scan is a real secrets-exposure instrument (engine ported from
the validated VENOM Auditor): upload code/config, get a deterministic
rating and a deliberately short findings list (one line per finding —
the long-form manual is the paid Pilot), and the VENOM Pilot upsell.
These tests pin the route, the grading, the short output form, the
upload-safety contract (static only, size caps, binary rejected,
values never echoed), and the upsell wiring.
"""
from __future__ import annotations

import io

import pytest

PILOT_LINK = "https://www.paypal.com/ncp/payment/KDEQPUQKQH46W"
PLANTED_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
PLANTED_MNEMONIC = (
    "legal winner thank year wave sausage worth useful legal winner thank year"
)


@pytest.fixture(scope="module")
def client():
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


def _post(client, files):
    return client.post(
        "/scan",
        data={"files": [(io.BytesIO(content), name) for name, content in files]},
        content_type="multipart/form-data",
    )


def test_scan_page_renders(client):
    resp = client.get("/scan")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Run the free scan" in body
    assert "What this scan checks" in body
    assert "What it does not check" in body
    # Free means free: no price on the scan, no account or email gate.
    assert 'type="email"' not in body
    assert "33,000" not in body and "33000" not in body


def test_scan_flags_planted_private_key_as_critical_f(client):
    body = _post(
        client,
        [("wallet.env", f"DEPLOYER_PRIVATE_KEY={PLANTED_KEY}\n".encode())],
    ).get_data(as_text=True)
    assert "CRITICAL" in body
    assert "Wallet private key" in body
    assert ">F<" in body  # the rating letter, downgraded to the floor
    # The planted value itself is never echoed back.
    assert PLANTED_KEY not in body
    assert PLANTED_KEY[2:20] not in body


def test_scan_flags_planted_mnemonic_as_critical(client):
    body = _post(
        client,
        [("seed.txt", f'MNEMONIC="{PLANTED_MNEMONIC}"\n'.encode())],
    ).get_data(as_text=True)
    assert "CRITICAL" in body
    assert "Seed phrase" in body
    assert "legal winner thank" not in body  # value never echoed


def test_scan_clean_fixture_gets_top_rating_zero_findings(client):
    clean = (
        "import os\n"
        'PRIVATE_KEY = os.environ["DEPLOYER_PRIVATE_KEY"]\n'
        'API_KEY = "example-api-key"\n'
        'RPC_URL = "https://mainnet.base.org"\n'
        'CHAIN_ID = "8453"\n'
    )
    body = _post(client, [("app.py", clean.encode())]).get_data(as_text=True)
    assert ">A<" in body
    assert "Findings — none" in body


def test_scan_results_carry_pilot_upsell(client):
    body = _post(
        client,
        [("wallet.env", f"DEPLOYER_PRIVATE_KEY={PLANTED_KEY}\n".encode())],
    ).get_data(as_text=True)
    assert "VENOM Pilot" in body
    assert "$3,500" in body
    assert PILOT_LINK in body
    assert "fully credited toward the Flagship BITE within 30 days of Pilot delivery" in body
    # The upsell sells the paid product: the complete technical manual,
    # everything spelled out in long form (founder directive 2026-12-03).
    assert "complete technical manual" in body
    assert "everything spelled out" in body
    assert "completeness guarantee*" in body
    assert "*See terms." in body
    assert "Setup is included" in body


def test_scan_results_are_short_form(client):
    # Founder directive 2026-12-03: the free output is simple and
    # short — the letter rating, counts by severity, and ONE line per
    # finding (severity + class + file:line + a few-words fix
    # direction). The long per-finding fix prose is the paid manual.
    body = _post(
        client,
        [("wallet.env", f"DEPLOYER_PRIVATE_KEY={PLANTED_KEY}\n".encode())],
    ).get_data(as_text=True)
    assert ">F<" in body  # the rating letter
    assert "1 critical" in body  # counts by severity
    # The one line: class + location + short direction.
    assert "Wallet private key in code" in body
    assert "wallet.env · line 1" in body
    assert "Move to a secrets manager; rotate now" in body
    # The long fix prose and the old per-finding format are gone.
    assert "Recommended fix:" not in body
    assert "Move this key material out of the code entirely" not in body
    assert "keep it in a secrets manager or an offline signer" not in body


def test_scan_rejects_oversize_upload(client):
    big = b"x" * (300 * 1024)  # over the 256 KB per-file cap
    resp = _post(client, [("big.py", big)])
    assert resp.status_code in (400, 413)
    # And a single file over the 1 MB total ceiling is refused outright.
    huge = b"y" * (1024 * 1024 + 16)
    resp = _post(client, [("huge.py", huge)])
    assert resp.status_code in (400, 413)


def test_scan_rejects_binary_upload(client):
    payload = b"\x7fELF\x00\x01\x02\x03" + bytes(range(256))
    resp = _post(client, [("blob.py", payload)])
    assert resp.status_code == 400
    assert "binary" in resp.get_data(as_text=True).lower()


def test_scan_rejects_disallowed_extension(client):
    resp = _post(client, [("archive.zip", b"PK\x03\x04 not really a zip")])
    assert resp.status_code == 400


def test_scan_requires_a_file(client):
    resp = client.post("/scan", data={}, content_type="multipart/form-data")
    assert resp.status_code == 400


def test_scan_rate_limit_refuses_excess_from_one_ip(client, monkeypatch):
    # Panel fix (Security seat, 2026-12-03): POST /scan is throttled
    # per client IP — excess requests get a 429, other IPs unaffected.
    from sincor2.blueprints import scan as scan_module

    monkeypatch.setattr(scan_module, "RATE_LIMIT", 3)
    scan_module._rate_buckets.clear()
    files = [("clean.py", b"x = 1\n")]

    def post_from(ip):
        return client.post(
            "/scan",
            data={"files": [(io.BytesIO(c), n) for n, c in files]},
            content_type="multipart/form-data",
            environ_base={"REMOTE_ADDR": ip},
        )

    try:
        for _ in range(3):
            assert post_from("203.0.113.71").status_code == 200
        refused = post_from("203.0.113.71")
        assert refused.status_code == 429
        assert int(refused.headers["Retry-After"]) >= 1
        # A different IP still scans normally.
        assert post_from("203.0.113.72").status_code == 200
    finally:
        scan_module._rate_buckets.clear()


def test_scan_engine_rating_mapping_is_deterministic():
    from sincor2 import scan_engine

    assert scan_engine.rating_for([]) == "A"
    assert scan_engine.rating_for([{"severity": "LOW"}]) == "B"
    assert scan_engine.rating_for([{"severity": "MEDIUM"}]) == "C"
    assert scan_engine.rating_for([{"severity": "HIGH"}]) == "D"
    assert scan_engine.rating_for([{"severity": "CRITICAL"}]) == "F"
    assert scan_engine.rating_for(
        [{"severity": "LOW"}, {"severity": "HIGH"}]
    ) == "D"
