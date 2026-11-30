"""Regression tests for red-team findings W-224, W-225, W-226 (hunts 74/75).

W-224 — buyback executor approval weaknesses: the scope check was a
substring match, one approval authorized repeated executions of any size,
slippage_bps was never applied to amount_out_min, and future-dated
approvals were accepted.

W-225 — epoch commitment pipeline: the node signature was forgeable with
the default key shipped in source ("sincor-node-key") and used a plain
SHA-256 keyed hash instead of HMAC.

W-226 — XChainEnvelope FileNonceLedger: two processes validating the same
envelope concurrently could both succeed — the freshness check and the
record were not held under one flock (check-then-record race).

Each test here fails against the pre-fix code (the PoC) and passes after.
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing as mp
import os
import time

import pytest

from sincor2.onchain import buyback_executor as be

# ---------------------------------------------------------------------------
# W-224 — buyback executor
# ---------------------------------------------------------------------------

PIN = be.PoolPin(token_a="0xAAA", token_b="0xBBB", fee=3000, tick_spacing=60)

EPOCH_ENV = "SINCOR_EPOCH_NODE_SIGNING_KEY"
LEGACY_DEFAULT_KEY = "sincor-node-key"


def _approval(**overrides):
    record = {
        "approver": "founder",
        "scope": "axm-buyback",
        "issued_at": "2026-10-12T00:00:00+00:00",
        "expires_at": "2999-01-01T00:00:00+00:00",
        "amount_wei": 1000,
        "nonce": "w224-nonce-1",
    }
    record.update(overrides)
    return record


def _cfg(approval, *, max_buy_wei=10 ** 18, slippage_bps=100):
    return be.BuybackConfig(
        pool=PIN,
        max_buy_wei=max_buy_wei,
        slippage_bps=slippage_bps,
        approval=approval,
    )


@pytest.fixture(autouse=True)
def _armed(monkeypatch):
    monkeypatch.setenv(be.ENV_ARMED, "true")
    monkeypatch.delenv("BUYBACK_NONCE_LEDGER_PATH", raising=False)
    monkeypatch.delenv(be.ENV_APPROVAL_PATH, raising=False)
    yield


def test_w224_scope_must_match_exactly_not_substring():
    """Pre-fix: REQUIRED_SCOPE in approval.scope (substring) let a scope of
    'axm-buyback-extended' — or 'x-axm-buyback' — pass gate (c)."""
    for scope in ("axm-buyback-extended", "x-axm-buyback",
                  "axm-buyback,treasury-drain"):
        cfg = _cfg(_approval(scope=scope))
        result = be.check_gates(cfg)
        assert result["gates"]["founder_approval"] is False, scope
        assert result["pass"] is False, scope
        with pytest.raises(be.BuybackRefused):
            be.BuybackExecutor(cfg).execute_buyback(
                1000, be.FakeBuybackAdapter())


def test_w224_approval_is_bound_to_a_specific_amount():
    """Pre-fix: the approval carried no amount, so one approval authorized
    a buy of ANY size up to max_buy_wei."""
    cfg = _cfg(_approval(amount_wei=1000))
    ex = be.BuybackExecutor(cfg)
    fake = be.FakeBuybackAdapter()
    with pytest.raises(be.BuybackRefused):
        ex.execute_buyback(999, fake)
    with pytest.raises(be.BuybackRefused):
        ex.execute_buyback(1001, fake)
    assert fake.calls == []
    out = ex.execute_buyback(1000, fake)
    assert out["status"] == "executed"
    assert len(fake.calls) == 1


def test_w224_approval_nonce_is_single_use_same_executor():
    """Pre-fix PoC: one approval executed THREE consecutive max approvals —
    execute_buyback(1000) succeeded every time.  After the fix the nonce
    is consumed on the first execution and any replay is refused."""
    cfg = _cfg(_approval(amount_wei=1000))
    ex = be.BuybackExecutor(cfg)
    fake = be.FakeBuybackAdapter()
    assert ex.execute_buyback(1000, fake)["status"] == "executed"
    with pytest.raises(be.BuybackRefused):
        ex.execute_buyback(1000, fake)
    with pytest.raises(be.BuybackRefused):
        ex.execute_buyback(1000, fake)
    assert len(fake.calls) == 1  # exactly one execution, ever


def test_w224_approval_nonce_is_single_use_across_executors_via_file(
        monkeypatch, tmp_path):
    """File-backed approvals: the consumed nonce is durable next to the
    approval file, so a fresh executor process cannot replay it."""
    approval_path = tmp_path / "approval.json"
    approval_path.write_text(json.dumps(_approval(amount_wei=1000)),
                             encoding="utf-8")
    monkeypatch.setenv(be.ENV_APPROVAL_PATH, str(approval_path))
    monkeypatch.setenv(be.ENV_POOL_TOKEN_A, PIN.token_a)
    monkeypatch.setenv(be.ENV_POOL_TOKEN_B, PIN.token_b)
    monkeypatch.setenv(be.ENV_POOL_FEE, str(PIN.fee))
    monkeypatch.setenv(be.ENV_POOL_TICK_SPACING, str(PIN.tick_spacing))
    monkeypatch.setenv(be.ENV_MAX_BUY_WEI, str(10 ** 18))

    fake1 = be.FakeBuybackAdapter()
    out = be.BuybackExecutor(be.BuybackConfig.from_env()).execute_buyback(
        1000, fake1)
    assert out["status"] == "executed"

    fake2 = be.FakeBuybackAdapter()
    with pytest.raises(be.BuybackRefused):
        be.BuybackExecutor(be.BuybackConfig.from_env()).execute_buyback(
            1000, fake2)
    assert fake2.calls == []


def test_w224_future_dated_approval_is_refused():
    """Pre-fix: is_live() checked only expiry, so an approval issued in
    the future was accepted."""
    cfg = _cfg(_approval(issued_at="2999-01-01T00:00:00+00:00",
                         expires_at="2999-06-01T00:00:00+00:00"))
    result = be.check_gates(cfg)
    assert result["gates"]["founder_approval"] is False
    assert any("future" in r for r in result["reasons"])
    with pytest.raises(be.BuybackRefused):
        be.BuybackExecutor(cfg).execute_buyback(1000, be.FakeBuybackAdapter())


def test_w224_slippage_bps_applied_to_amount_out_min():
    """Pre-fix: amount_out_min_wei was hard-coded 0 — slippage_bps was
    recorded but never applied."""
    cfg = _cfg(_approval(amount_wei=1000), slippage_bps=250)
    ex = be.BuybackExecutor(cfg)
    plan = ex.plan(1000, quoted_out_wei=2000)
    assert plan.amount_out_min_wei == 2000 * (10000 - 250) // 10000  # 1950

    fake = be.FakeBuybackAdapter()
    out = ex.execute_buyback(1000, fake, quoted_out_wei=2000)
    assert out["status"] == "executed"
    assert fake.calls[0]["amount_out_min_wei"] == 1950
    assert fake.calls[0]["slippage_bps"] == 250


def test_w224_approval_without_amount_or_nonce_is_unreadable():
    """An old-format approval (no amount binding, no nonce) must fail
    closed: load_approval returns None and gate (c) fails."""
    legacy = _approval()
    del legacy["amount_wei"]
    del legacy["nonce"]
    cfg = _cfg(legacy)
    assert be.load_approval(cfg) is None
    assert be.check_gates(cfg)["gates"]["founder_approval"] is False


# ---------------------------------------------------------------------------
# W-225 — epoch commitment pipeline
# ---------------------------------------------------------------------------

def _epoch_engine():
    import numpy as np

    from sincor2.sinax.vector_retrieval_engine import (
        ThreeTierVectorEngine,
        VectorRecord,
    )

    engine = ThreeTierVectorEngine(model_version="v1", decay_lambda=0.0,
                                   epsilon=0.0)
    vec = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float64)
    engine.write(VectorRecord(
        node_id="n1", vector=vec, text="cap",
        attributes={"entity": "agent", "schema": "default"},
        capabilities={"cap"}, created_at=time.time()))
    engine.compact_warm()
    engine.stage_epoch_from_warm()
    engine.cutover()
    return engine


def test_w225_missing_secret_fails_closed(monkeypatch):
    """Pre-fix: the pipeline silently signed with the shipped default key
    'sincor-node-key' — anyone with the source could forge envelopes."""
    from sincor2.onchain.epoch_commitment_pipeline import (
        EpochStateCommitmentPipeline,
    )

    monkeypatch.delenv(EPOCH_ENV, raising=False)
    with pytest.raises(ValueError):
        EpochStateCommitmentPipeline(_epoch_engine())


def test_w225_shipped_default_secret_is_rejected(monkeypatch):
    from sincor2.onchain.epoch_commitment_pipeline import (
        EpochStateCommitmentPipeline,
    )

    with pytest.raises(ValueError):
        EpochStateCommitmentPipeline(_epoch_engine(),
                                     signing_key=LEGACY_DEFAULT_KEY)
    monkeypatch.setenv(EPOCH_ENV, LEGACY_DEFAULT_KEY)
    with pytest.raises(ValueError):
        EpochStateCommitmentPipeline(_epoch_engine())


def test_w225_env_secret_roundtrip(monkeypatch):
    from sincor2.onchain.epoch_commitment_pipeline import (
        EpochStateCommitmentPipeline,
    )

    monkeypatch.setenv(EPOCH_ENV, "unit-test-secret-not-the-default")
    pipeline = EpochStateCommitmentPipeline(_epoch_engine())
    env = pipeline.build_envelope({"task": "settle", "amount": 1})
    assert env.node_signature.startswith("0x")
    assert pipeline.verify_envelope(env)


def test_w225_old_keyed_hash_forgery_does_not_verify(monkeypatch):
    """Forge with full knowledge of the secret using the OLD algorithm
    (plain SHA-256 of msg|key, and the shipped default key): both must
    fail against the HMAC pipeline."""
    from sincor2.onchain.epoch_commitment_pipeline import (
        EpochCommitmentEnvelope,
        EpochStateCommitmentPipeline,
    )

    secret = "unit-test-secret-not-the-default"
    monkeypatch.delenv(EPOCH_ENV, raising=False)
    pipeline = EpochStateCommitmentPipeline(_epoch_engine(),
                                            signing_key=secret)
    env = pipeline.build_envelope({"task": "settle", "amount": 1})
    assert pipeline.verify_envelope(env)

    for forged_key in (secret, LEGACY_DEFAULT_KEY):
        msg = (f"{env.node_id}|{env.epoch_id}|{env.epoch_merkle_root}|"
               f"{env.state_commitment}|{forged_key}")
        forged_sig = "0x" + hashlib.sha256(msg.encode("utf-8")).hexdigest()
        forged = EpochCommitmentEnvelope(
            payload=env.payload, epoch_id=env.epoch_id,
            epoch_merkle_root=env.epoch_merkle_root,
            state_commitment=env.state_commitment, node_id=env.node_id,
            node_signature=forged_sig)
        assert pipeline.verify_envelope(forged) is False


def test_w225_wrong_key_cannot_verify(monkeypatch):
    from sincor2.onchain.epoch_commitment_pipeline import (
        EpochStateCommitmentPipeline,
    )

    monkeypatch.delenv(EPOCH_ENV, raising=False)
    engine = _epoch_engine()
    p1 = EpochStateCommitmentPipeline(engine, signing_key="secret-one-aaaa")
    p2 = EpochStateCommitmentPipeline(engine, signing_key="secret-two-bbbb")
    env = p1.build_envelope({"task": "settle", "amount": 1})
    assert p1.verify_envelope(env)
    assert p2.verify_envelope(env) is False


# ---------------------------------------------------------------------------
# W-226 — cross-process nonce replay race
# ---------------------------------------------------------------------------

try:
    from eth_account import Account

    HAVE_ETH_ACCOUNT = True
except Exception:  # pragma: no cover
    HAVE_ETH_ACCOUNT = False

_w226 = pytest.mark.skipif(not HAVE_ETH_ACCOUNT,
                           reason="eth-account required")

BASE = 8453
SEPOLIA = 11155111
FAR_FUTURE = 4_000_000_000
_PRIVKEY = "0x" + "42" * 32
SIGNER = Account.from_key(_PRIVKEY).address if HAVE_ETH_ACCOUNT else ""


def _race_child(ledger_path, barrier, queue):
    """Child process: validate the shared envelope against the shared
    ledger, released simultaneously with its sibling by the barrier."""
    from sincor2.xchain_envelope import (
        EnvelopeValidator,
        NonceReuseError,
        XChainEnvelope,
        sign_envelope,
    )

    try:
        validator = EnvelopeValidator(BASE, ledger_path=ledger_path)
        env = XChainEnvelope(
            payload={"task": "pay 100", "amount": 100},
            origin_chain_id=SEPOLIA, dest_chain_id=BASE,
            signer=SIGNER, nonce=42, deadline=FAR_FUTURE)
        sig = sign_envelope(env, _PRIVKEY)
        barrier.wait(timeout=60)
        validator.validate(env, sig)
        queue.put("ok")
    except NonceReuseError:
        queue.put("reuse")
    except Exception as exc:  # noqa: BLE001 - report anything unexpected
        queue.put(f"error:{type(exc).__name__}:{exc}")


@_w226
def test_w226_concurrent_cross_process_replay_exactly_one_wins(tmp_path):
    """Pre-fix PoC: both processes refreshed the ledger, both saw the
    nonce free, and both recorded it — validate() returned success twice
    for the same (signer, nonce).  The check and the record must happen
    inside ONE flock hold so exactly one process wins, every round."""
    ctx = mp.get_context("fork")
    rounds = 15
    for round_no in range(rounds):
        ledger = str(tmp_path / f"nonces-{round_no}.json")
        barrier = ctx.Barrier(2)
        queue = ctx.Queue()
        procs = [
            ctx.Process(target=_race_child, args=(ledger, barrier, queue))
            for _ in range(2)
        ]
        for p in procs:
            p.start()
        results = sorted(queue.get(timeout=120) for _ in procs)
        for p in procs:
            p.join(timeout=30)
        assert results == ["ok", "reuse"], (
            f"round {round_no}: expected exactly one winner, got {results}")
