"""Base44 fix #5 — SQLite hardening on the payment stores.

platform_payments._conn and x402_payments._conn used plain
sqlite3.connect (rollback journal, 5s default timeout) while
payment_ledger._connect used WAL-grade settings. Under the 16-thread
single process, lock contention surfaced to already-paid customers as
{"ok": False, "error": "store_busy"} from verify_challenge. Now both
connections carry WAL + busy_timeout=30000, and verify_challenge retries
a transient store_busy a bounded number of times before failing.
"""

import pytest

import sincor2.platform_payments as pp
import sincor2.x402_payments as x402


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("ORDERS_DB_PATH", str(tmp_path / "orders.db"))
    return tmp_path


def test_platform_conn_uses_wal_and_busy_timeout(tmp_db):
    conn = pp._conn()
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        busy = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        conn.close()
    assert str(mode).lower() == "wal"
    assert busy == 30000


def test_x402_conn_uses_wal_and_busy_timeout(tmp_db):
    conn = x402._conn()
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        busy = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        conn.close()
    assert str(mode).lower() == "wal"
    assert busy == 30000


def _make_challenge(monkeypatch):
    ch = x402.create_challenge("agent_task")
    assert ch.get("challenge_id"), ch
    monkeypatch.setattr(
        x402, "verify_treasury_transfer",
        lambda *a, **k: {"ok": True, "payer_wallet": "0x" + "12" * 20})
    return ch["challenge_id"]


def test_verify_challenge_retries_transient_store_busy(tmp_db, monkeypatch):
    monkeypatch.setattr(x402, "_FULFILL_RETRY_BACKOFF_SECONDS", 0.0)
    challenge_id = _make_challenge(monkeypatch)
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] < 3:
            return {"ok": False, "error": "store_busy"}
        return {"ok": True, "status": "fulfilled",
                "challenge_id": challenge_id}

    monkeypatch.setattr(x402, "_attempt_fulfill_claim", flaky)
    result = x402.verify_challenge(challenge_id, "0x" + "ab" * 32)
    assert result["ok"] is True
    assert result["status"] == "fulfilled"
    assert calls["n"] == 3


def test_verify_challenge_store_busy_is_bounded(tmp_db, monkeypatch):
    monkeypatch.setattr(x402, "_FULFILL_RETRY_BACKOFF_SECONDS", 0.0)
    challenge_id = _make_challenge(monkeypatch)
    calls = {"n": 0}

    def always_busy(*a, **k):
        calls["n"] += 1
        return {"ok": False, "error": "store_busy"}

    monkeypatch.setattr(x402, "_attempt_fulfill_claim", always_busy)
    result = x402.verify_challenge(challenge_id, "0x" + "cd" * 32)
    assert result == {"ok": False, "error": "store_busy"}
    assert calls["n"] == x402._FULFILL_MAX_ATTEMPTS


def test_verify_challenge_does_not_retry_real_errors(tmp_db, monkeypatch):
    monkeypatch.setattr(x402, "_FULFILL_RETRY_BACKOFF_SECONDS", 0.0)
    challenge_id = _make_challenge(monkeypatch)
    calls = {"n": 0}

    def real_error(*a, **k):
        calls["n"] += 1
        return {"ok": False, "error": "tx_hash_already_used"}

    monkeypatch.setattr(x402, "_attempt_fulfill_claim", real_error)
    result = x402.verify_challenge(challenge_id, "0x" + "ef" * 32)
    assert result["error"] == "tx_hash_already_used"
    assert calls["n"] == 1
