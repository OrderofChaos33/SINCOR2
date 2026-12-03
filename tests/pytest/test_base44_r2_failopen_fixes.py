"""Base44 audit ROUND 2 — fail-open fixes (2026-12-02).

Fix 1 (P0): ``treasury_execution_agent.EXECUTE_LIVE`` defaulted to ON
(``os.getenv("EXECUTE_LIVE", "1")``), contradicting HOLD.md ("Default in
source stays false so a clone cannot spend"). The source default must be
OFF: live broadcast requires an explicit EXECUTE_LIVE=1 in the
environment. EXECUTE_LIVE is read at import time, so these tests probe
the module in a subprocess with a controlled environment.

Fix 2 (P1): the treasury agent's ``_resolve_key()`` accepted
``POLYCLAW_PRIVATE_KEY`` — the Polymarket trading key — so one key armed
both trading and treasury. The treasury agent must no longer accept it
(the Polyclaw execution adapter keeps its own resolution, untouched).

Fix 3 (P1): the legacy A2A fallback in ``_bind_paid_send`` accepted a
payment via ``is_verified`` + ``_reconcile_axm_paid`` WITHOUT claiming
the tx in the shared consumed-tx registry — the same hash could then
fulfill a second entitlement elsewhere. The legacy branch must claim
the tx through ``a2a_payment_binding.reserve_payment`` (the binding
path's mechanism) and refuse when the claim fails.
"""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

import sincor2.a2a_integration as ai
from sincor2 import a2a_payment_binding as binding
from sincor2 import platform_payments

ROOT = Path(__file__).resolve().parents[2]
CHAIN_ID = ai.CHAIN_ID

KEY_A = "0x" + "11" * 32
KEY_B = "0x" + "22" * 32


# ---------------------------------------------------------------------------
# Fixes 1 + 2 — treasury execution agent (subprocess: import-time env read)
# ---------------------------------------------------------------------------

_PROBE = (
    "import json;"
    "from sincor2.agents.treasury_execution_agent import "
    "TreasuryExecutionAgent, EXECUTE_LIVE;"
    "a = TreasuryExecutionAgent();"
    "print(json.dumps({'execute_live': EXECUTE_LIVE,"
    " 'key': a._resolve_key(), 'live': a.is_live_capable()}))"
)

_KEY_ENV_NAMES = (
    "EXECUTE_LIVE",
    "ONCHAIN_EXECUTOR_PRIVATE_KEY",
    "TREASURY_EXEC_PRIVATE_KEY",
    "POLYCLAW_PRIVATE_KEY",
)


def _probe_agent(tmp_path, **env):
    clean = {k: v for k, v in os.environ.items() if k not in _KEY_ENV_NAMES}
    clean.update({
        "PYTHONPATH": str(ROOT / "src") + os.pathsep + str(ROOT),
        "TREASURY_EXEC_HALT_FILE": str(tmp_path / "HALT"),
        "TREASURY_EXEC_HALT_ARMED": str(tmp_path / "HALT.armed"),
        "TREASURY_EXEC_INTENT_QUEUE": str(tmp_path / "intents.jsonl"),
        "TREASURY_EXEC_AUDIT": str(tmp_path / "audit.jsonl"),
    })
    clean.update(env)
    out = subprocess.run(
        [sys.executable, "-c", _PROBE],
        capture_output=True, text=True, env=clean, cwd=str(ROOT),
        timeout=180,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_execute_live_unset_is_not_live_even_with_key(tmp_path):
    """Fix 1: no EXECUTE_LIVE in env -> not live-capable, key or not."""
    res = _probe_agent(tmp_path, ONCHAIN_EXECUTOR_PRIVATE_KEY=KEY_A)
    assert res["key"] == KEY_A  # the key resolves; the GATE is what closes
    assert res["execute_live"] is False
    assert res["live"] is False


def test_execute_live_explicit_1_with_key_is_live(tmp_path):
    """Fix 1: explicit opt-in still arms the agent (kill switch clear)."""
    res = _probe_agent(
        tmp_path, EXECUTE_LIVE="1", ONCHAIN_EXECUTOR_PRIVATE_KEY=KEY_A)
    assert res["execute_live"] is True
    assert res["live"] is True


def test_polyclaw_key_alone_does_not_arm_treasury(tmp_path):
    """Fix 2: the Polymarket trading key must not resolve for treasury."""
    res = _probe_agent(
        tmp_path, EXECUTE_LIVE="1", POLYCLAW_PRIVATE_KEY=KEY_A)
    assert res["key"] is None
    assert res["live"] is False


def test_treasury_specific_aliases_still_resolve(tmp_path):
    """Fix 2 guard: the two treasury-specific names keep working."""
    res = _probe_agent(
        tmp_path, EXECUTE_LIVE="1", TREASURY_EXEC_PRIVATE_KEY=KEY_B)
    assert res["key"] == KEY_B
    assert res["live"] is True


# ---------------------------------------------------------------------------
# Fix 3 — legacy A2A fallback must claim the tx or refuse
# ---------------------------------------------------------------------------

@pytest.fixture
def legacy_store(monkeypatch, tmp_path):
    """One isolated store file for BOTH the binding ledger and the
    shared consumed-tx registry (mirrors production, where both default
    to the same orders DB)."""
    db = str(tmp_path / "orders.db")
    monkeypatch.setenv("SINCOR_A2A_BINDING_DB_PATH", db)
    monkeypatch.setenv("ORDERS_DB_PATH", db)
    return db


def _stub_legacy_verifier(monkeypatch):
    """Force the legacy branch: no binding-grade chain data readable,
    the boolean legacy verifier accepts, the amount reader has nothing
    (reconcile keeps the caller's claim)."""
    monkeypatch.setattr(
        ai.PaymentVerifier, "verified_transfer_details",
        classmethod(
            lambda cls, tx, expected_to=ai.TREASURY_WALLET: None))
    monkeypatch.setattr(
        ai.PaymentVerifier, "is_verified",
        classmethod(
            lambda cls, tx, amt, expected_to=ai.TREASURY_WALLET: True))
    monkeypatch.setattr(
        ai.PaymentVerifier, "verified_amount_wei",
        classmethod(
            lambda cls, tx, expected_to=ai.TREASURY_WALLET: None))


def _tx() -> str:
    return "0x" + uuid.uuid4().hex + uuid.uuid4().hex


def _bind(tx, **over):
    kw = dict(
        tx_hash=tx, skill_id="skill-x", skill_price=100,
        owner_wallet="0x" + "aa" * 20, quote_id="", idem_key="",
        input_text="Run the job", claimed_wei=100, rpc_id=1,
    )
    kw.update(over)
    return ai._bind_paid_send(**kw)


def test_legacy_path_refuses_tx_already_claimed_elsewhere(
        legacy_store, monkeypatch):
    """Fix 3a: a tx already consumed by ANOTHER entitlement (registry
    claim only, no A2A payment record) must be refused by the legacy
    path — before the fix it was accepted and reconciled unclaimed."""
    _stub_legacy_verifier(monkeypatch)
    tx = _tx()
    claim = platform_payments.claim_consumed_onchain_tx(
        tx, claim_system="x402", claim_ref="challenge-elsewhere",
        payer_wallet="0x" + "aa" * 20)
    assert claim["ok"] is True

    res = _bind(tx)
    assert "error" in res
    # And no A2A payment record was created for the refused spend.
    assert binding.get_payment(tx, CHAIN_ID) is None


def test_legacy_path_claims_fresh_tx_and_replay_is_refused(
        legacy_store, monkeypatch):
    """Fix 3b: a fresh tx is accepted AND claimed — the payment record
    exists, the shared registry names claim_system "a2a", and a second
    spend of the same hash for a different payload is refused."""
    _stub_legacy_verifier(monkeypatch)
    tx = _tx()

    res = _bind(tx)
    assert "error" not in res
    assert res["payment"] is not None

    record = binding.get_payment(tx, CHAIN_ID)
    assert record is not None
    assert record["caller_wallet"] == "0x" + "aa" * 20

    registry_row = platform_payments.get_consumed_onchain_tx(tx)
    assert registry_row is not None
    assert registry_row["claim_system"] == "a2a"

    replay = _bind(tx, input_text="A different job")
    assert "error" in replay
