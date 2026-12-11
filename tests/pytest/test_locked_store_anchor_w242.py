"""W-242 (CONFIRMED, money path) — LockedJsonStore deletion blindness.

Red-team PoC (red-team-log W-242): record a settled proof ($10) and a
settlement_unreconciled proof ($5, nonce ``nonce-ambiguous``) in a
SpentProofStore; control reads spent_today = 15.0 and
find_unreconciled returns the proof. Then delete the store file and
re-open: pre-fix, ``LockedJsonStore._read_unlocked`` returned the
default on FileNotFoundError with no fail_closed check, so
spent_today read 0.0 (daily cap silently reset) and
find_unreconciled returned None (the re-pay guard erased).

Fix direction (per the log): anchor store existence outside the store
file; when an anchor exists but the store file is missing, a
fail-closed store raises instead of returning the default. A
genuinely fresh install (no anchor, no store) still initializes
cleanly.
"""
from __future__ import annotations

import pytest

from sincor2.locked_store import LockedJsonStore, LockedStoreError
from sincor2.x402_spend import SpentProofStore


def _seed_store(path):
    store = SpentProofStore(path)
    store.record({
        "status": "settled_verified", "amount_usd": 10.0,
        "nonce": "nonce-settled", "tx_hash": "0x" + "ab" * 32,
    })
    store.record({
        "status": "settlement_unreconciled", "amount_usd": 5.0,
        "nonce": "nonce-ambiguous",
    })
    return store


class TestW242SpentProofStore:
    def test_control_reads_before_deletion(self, tmp_path):
        store = _seed_store(tmp_path / "x402_spent_proofs.json")
        assert store.spent_today_usd() == 15.0
        assert store.find_unreconciled(nonce="nonce-ambiguous") is not None

    def test_deleted_store_file_fails_closed_not_zero(self, tmp_path):
        path = tmp_path / "x402_spent_proofs.json"
        _seed_store(path)
        path.unlink()
        reopened = SpentProofStore(path)
        # Must NOT read as a fresh $0 day (cap reset) ...
        with pytest.raises(LockedStoreError):
            reopened.spent_today_usd()
        # ... and must NOT silently lose the re-pay guard.
        with pytest.raises(LockedStoreError):
            reopened.find_unreconciled(nonce="nonce-ambiguous")

    def test_fresh_install_initializes_cleanly(self, tmp_path):
        store = SpentProofStore(tmp_path / "x402_spent_proofs.json")
        assert store.spent_today_usd() == 0.0
        assert store.find_unreconciled(nonce="nonce-ambiguous") is None
        store.record({
            "status": "settled_verified", "amount_usd": 1.0,
            "nonce": "nonce-fresh",
        })
        assert store.spent_today_usd() == 1.0


class TestW242LockedJsonStoreClassLevel:
    def test_anchor_written_and_missing_store_raises_fail_closed(
            self, tmp_path):
        path = tmp_path / "s.json"
        store = LockedJsonStore(path, default={}, fail_closed=True)
        store.write({"n": 1})
        anchor = tmp_path / "s.json.anchor"
        assert anchor.exists(), "write must record an existence anchor"
        path.unlink()
        with pytest.raises(LockedStoreError):
            store.read()
        with pytest.raises(LockedStoreError):
            store.mutate(lambda s: s)

    def test_fresh_fail_closed_store_returns_default(self, tmp_path):
        store = LockedJsonStore(
            tmp_path / "fresh.json", default={"x": 1}, fail_closed=True)
        assert store.read() == {"x": 1}

    def test_non_fail_closed_store_still_degrades_to_default(
            self, tmp_path):
        path = tmp_path / "obs.json"
        store = LockedJsonStore(path, default={"d": 1}, fail_closed=False)
        store.write({"d": 2})
        path.unlink()
        # Observability stores keep their degrade-to-default contract;
        # fail-closed raising is for fail_closed=True stores.
        assert store.read() == {"d": 1}
