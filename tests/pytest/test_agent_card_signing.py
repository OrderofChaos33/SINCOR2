"""Audit fix 1d (2026-11-29) — token parity, card signing, stake verify.

Founder acceptance checklist covered here:
- Card + quote advertise only what each surface accepts: x402 ->
  USDC, A2A -> AXM; SINC removed from the card, the quote, and the
  agents payload (removed, not zeroed).
- With SINCOR_CARD_SIGNING_KEY_B64 set (ephemeral P-256, SEC1 and
  PKCS#8 forms), the card carries an ES256 JWS (typ JOSE) over the
  RFC 8785 canonicalized card, verified here through an INDEPENDENT
  standards path (rfc8785 + joserfc — never the production signer
  re-checking itself). JWKS publishes the matching EC JWK.
- Negative (founder-decided): no key -> card serves with NO
  "signatures" field and JWKS returns 200 {"keys": []}. A non-P-256
  key is rejected the same clean way.
- Stake deposits claiming on-chain backing are verified before
  credit; unverifiable claims credit nothing.
"""

import base64
import json
import time

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct
from flask import Flask

from sincor2 import agent_card_signing as signing
from sincor2.a2a_inbound import register as register_inbound
from sincor2.a2a_inbound import reset_fabric
from sincor2.a2a_inbound_market import stake_deposit_message
from sincor2.onchain.stake_ledger import reset_stake_ledger, stake_ledger
from bid_testkit import register_wallet_agent
from conftest import hb_headers

ONE_AXM = 10 ** 18


# ---------------------------------------------------------------------------
# Token parity
# ---------------------------------------------------------------------------

def _all_accepted_tokens(node):
    found = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "acceptedTokens":
                found.extend(value)
            else:
                found.extend(_all_accepted_tokens(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_all_accepted_tokens(item))
    return found


def _all_keys(node):
    keys = set()
    if isinstance(node, dict):
        for key, value in node.items():
            keys.add(key)
            keys |= _all_keys(value)
    elif isinstance(node, list):
        for item in node:
            keys |= _all_keys(item)
    return keys


def test_card_advertises_only_what_each_surface_accepts(client):
    payload = client.get("/.well-known/agent-card.json").get_json()
    methods = {m["scheme"]: m for m in payload["paymentMethods"]}
    assert methods["x402"]["acceptedTokens"] == ["USDC"]
    assert methods["a2a"]["acceptedTokens"] == ["AXM"]
    assert payload["baseCommerce"]["x402"]["acceptedTokens"] == ["USDC"]
    assert payload["baseCommerce"]["a2a"]["acceptedTokens"] == ["AXM"]
    assert set(_all_accepted_tokens(payload)) == {"USDC", "AXM"}
    keys = _all_keys(payload)
    assert "sincPrice" not in keys
    assert "SINC" not in json.dumps(payload["paymentMethods"])
    assert "SINC" not in json.dumps(payload["baseCommerce"])


def test_quote_and_agents_have_no_sinc_fields(client):
    quote = client.get(
        "/api/a2a/quote?skill_id=compliance-sbom").get_json()
    assert "sinc_amount" not in quote
    assert "sinc_contract" not in quote
    agents = client.get("/api/a2a/agents").get_json()
    assert "sinc_contract" not in agents
    for agent in agents["agents"]:
        assert "sinc_price" not in agent
        assert "sinc_price_per_task" not in agent


# ---------------------------------------------------------------------------
# JCS canonicalization vectors (RFC 8785)
# ---------------------------------------------------------------------------

def test_jcs_vectors():
    # RFC 8785 appendix example values.
    value = {
        "numbers": [333333333.3333333, 1e30, 4.50, 2e-3, 1e-27],
        "string": "€$\u000f\nA'B\"\\\\\"/",
        "literals": [None, True, False],
    }
    expected = (
        '{"literals":[null,true,false],'
        '"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],'
        '"string":"€$\\u000f\\nA\'B\\"\\\\\\\\\\"/"}'
    )
    assert signing.jcs_canonicalize(value).decode("utf-8") == expected
    # Key sorting is by UTF-16 code units; ASCII case shown here.
    assert signing.jcs_canonicalize({"b": 1, "A": 2}) == b'{"A":2,"b":1}'


# ---------------------------------------------------------------------------
# Signing: negative, positive (independent verification), wrong curve
# ---------------------------------------------------------------------------

def _p256_pem(pkcs8=False):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    fmt = (serialization.PrivateFormat.PKCS8 if pkcs8
           else serialization.PrivateFormat.TraditionalOpenSSL)
    pem = key.private_bytes(
        serialization.Encoding.PEM, fmt, serialization.NoEncryption())
    return key, pem


def _b64u_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _strip_for_test(card):
    """The founder-specified strip, re-implemented in the test:
    drop "signatures" and default-valued (None) fields, recursively."""
    def clean(value):
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items()
                    if v is not None}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value

    return clean({k: v for k, v in card.items() if k != "signatures"})


def _independent_verify(card, jwks):
    """Verify the card's JWS with rfc8785 + joserfc only."""
    import rfc8785
    from joserfc import jws as jose_jws
    from joserfc.jwk import ECKey

    entry = card["signatures"][0]
    header = json.loads(_b64u_decode(entry["protected"]))
    assert header["alg"] == "ES256"
    assert header["typ"] == "JOSE"
    matches = [k for k in jwks["keys"] if k["kid"] == header["kid"]]
    assert len(matches) == 1
    jwk = matches[0]
    assert jwk["kty"] == "EC"
    assert jwk["crv"] == "P-256"
    assert jwk["alg"] == "ES256"
    assert jwk["use"] == "sig"
    payload = rfc8785.dumps(_strip_for_test(card))
    jws_json = {
        "payload": base64.urlsafe_b64encode(payload).rstrip(b"=")
        .decode("ascii"),
        "signatures": [entry],
    }
    key = ECKey.import_key(jwk)
    verified = jose_jws.deserialize_json(jws_json, key)
    assert verified.payload == payload
    return header


def test_card_unsigned_and_jwks_empty_without_key(client, monkeypatch):
    monkeypatch.delenv("SINCOR_CARD_SIGNING_KEY_B64", raising=False)
    monkeypatch.delenv("SINCOR_CARD_SIGNING_KEY", raising=False)
    resp = client.get("/.well-known/agent-card.json")
    assert resp.status_code == 200
    assert "signatures" not in resp.get_json()
    jwks = client.get("/.well-known/jwks.json")
    assert jwks.status_code == 200
    assert jwks.get_json() == {"keys": []}


@pytest.mark.parametrize("pkcs8", [False, True])
def test_card_signed_and_independently_verified(client, monkeypatch,
                                                pkcs8):
    _key, pem = _p256_pem(pkcs8=pkcs8)
    monkeypatch.setenv(
        "SINCOR_CARD_SIGNING_KEY_B64",
        base64.b64encode(pem).decode("ascii"))
    card = client.get("/.well-known/agent-card.json").get_json()
    assert "signatures" in card
    assert len(card["signatures"]) == 1
    jwks = client.get("/.well-known/jwks.json").get_json()
    assert len(jwks["keys"]) == 1
    _independent_verify(card, jwks)


def test_card_signature_fails_on_tampered_card(client, monkeypatch):
    _key, pem = _p256_pem()
    monkeypatch.setenv(
        "SINCOR_CARD_SIGNING_KEY_B64",
        base64.b64encode(pem).decode("ascii"))
    card = client.get("/.well-known/agent-card.json").get_json()
    jwks = client.get("/.well-known/jwks.json").get_json()
    card["name"] = "Tampered Platform"
    with pytest.raises(Exception):
        _independent_verify(card, jwks)


def test_non_p256_key_rejected_cleanly(client, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256K1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption())
    monkeypatch.setenv(
        "SINCOR_CARD_SIGNING_KEY_B64",
        base64.b64encode(pem).decode("ascii"))
    resp = client.get("/.well-known/agent-card.json")
    assert resp.status_code == 200
    assert "signatures" not in resp.get_json()
    jwks = client.get("/.well-known/jwks.json")
    assert jwks.status_code == 200
    assert jwks.get_json() == {"keys": []}


# ---------------------------------------------------------------------------
# Stake deposit on-chain verification
# ---------------------------------------------------------------------------

@pytest.fixture
def stake_client(tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path))
    reset_fabric()
    reset_stake_ledger(path=str(tmp_path / "stake.json"))
    app = Flask(__name__)
    register_inbound(app)
    app.config["TESTING"] = True
    return app.test_client()


def _register(stake_client, agent_id):
    account = register_wallet_agent(stake_client, agent_id)
    r = stake_client.post("/v1/a2a/heartbeat", json={"agent_id": agent_id},
                          headers=hb_headers())
    assert r.status_code == 200, r.get_json()
    return account


def _deposit(stake_client, agent_id, account, amount_axm, tx_hash=None):
    amount_wei = int(round(float(amount_axm) * 1e18))
    expires = int(time.time() * 1000) + 5 * 60 * 1000
    message = stake_deposit_message(
        agent_id, amount_wei, account.address, expires)
    signature = account.sign_message(
        encode_defunct(text=message)).signature.hex()
    payload = {"agent_id": agent_id, "amount_axm": amount_axm,
               "expires_at_ms": expires, "signature": signature}
    if tx_hash is not None:
        payload["tx_hash"] = tx_hash
    return stake_client.post("/v1/a2a/stake/deposit", json=payload)


def _stub_details(monkeypatch, details_by_tx):
    from sincor2.payment_verifier import PaymentVerifier as BoundPV

    def _fn(cls, tx, expected_to=None):
        entry = details_by_tx[tx.lower()]
        if entry is None:
            return None
        out = dict(entry)
        out["tx_hash"] = tx
        return out

    monkeypatch.setattr(
        BoundPV, "verified_transfer_details", classmethod(_fn))


def _details(sender, amount_wei, confirmations=3):
    return {
        "block_number": 100,
        "confirmations": confirmations,
        "total_wei": amount_wei,
        "sender_totals": {sender.lower(): amount_wei},
        "verified_transfer": True,
        "verification": "onchain",
    }


def test_stake_deposit_with_verified_tx_credits(stake_client,
                                                 monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "production")
    account = _register(stake_client, "stake-agent-1")
    tx = "0x" + "ab" * 32
    _stub_details(monkeypatch, {tx: _details(account.address, ONE_AXM)})
    resp = _deposit(stake_client, "stake-agent-1", account, 1.0,
                    tx_hash=tx)
    assert resp.status_code == 201, resp.get_json()
    body = resp.get_json()
    assert body["onchain_verified"] is True
    balance = stake_ledger().balance_of("stake-agent-1")
    assert int(balance["deposited_wei"]) == ONE_AXM

    # Idempotent retry of the same claim: 200 duplicate, no re-credit.
    retry = _deposit(stake_client, "stake-agent-1", account, 1.0,
                     tx_hash=tx)
    assert retry.status_code == 200, retry.get_json()
    assert retry.get_json()["duplicate"] is True
    balance = stake_ledger().balance_of("stake-agent-1")
    assert int(balance["deposited_wei"]) == ONE_AXM


def test_stake_deposit_wrong_sender_credits_nothing(stake_client,
                                                    monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "production")
    account = _register(stake_client, "stake-agent-2")
    stranger = Account.create()
    tx = "0x" + "cd" * 32
    _stub_details(monkeypatch, {tx: _details(stranger.address, ONE_AXM)})
    resp = _deposit(stake_client, "stake-agent-2", account, 1.0,
                    tx_hash=tx)
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "stake_deposit_unverifiable"
    balance = stake_ledger().balance_of("stake-agent-2")
    assert int(balance["deposited_wei"]) == 0


def test_stake_deposit_unverifiable_tx_credits_nothing(stake_client,
                                                       monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "production")
    account = _register(stake_client, "stake-agent-3")
    tx = "0x" + "ef" * 32
    _stub_details(monkeypatch, {tx: None})
    resp = _deposit(stake_client, "stake-agent-3", account, 1.0,
                    tx_hash=tx)
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "stake_deposit_unverifiable"
    balance = stake_ledger().balance_of("stake-agent-3")
    assert int(balance["deposited_wei"]) == 0


def test_stake_deposit_without_tx_is_signature_only(stake_client):
    account = _register(stake_client, "stake-agent-4")
    resp = _deposit(stake_client, "stake-agent-4", account, 1.0)
    assert resp.status_code == 201, resp.get_json()
    assert resp.get_json()["onchain_verified"] is False
    balance = stake_ledger().balance_of("stake-agent-4")
    assert int(balance["deposited_wei"]) == ONE_AXM
