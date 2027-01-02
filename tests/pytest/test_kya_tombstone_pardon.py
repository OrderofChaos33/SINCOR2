"""KYA tombstone pardon tests: the operator-only removal path.

Tombstones are sticky against the registration path by design (a dead
identity must not rebirth itself). pardon_tombstones is the single,
operator-invoked lift: it exists for first-party recovery (the liveness
cohort was ghost-tombstoned during the outage cascade its own wallet
mismatch caused, and the tombstone then refused the corrected wallet).
Every lift must land in the persisted pardon log, and a lifted tombstone
must never resurrect through save()'s sticky union merge.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from eth_account import Account

from sincor2 import kya_registry as kya


def _agent(agent_id: str, wallet: str) -> dict:
    return {
        "agent_id": agent_id,
        "name": agent_id,
        "description": "pardon test agent",
        "version": "1.0.0",
        "capability_tags": ["defi"],
        "skills": [{"id": "defi", "name": "Defi"}],
        "rpc_callback": "https://getsincor.com/api/a2a",
        "wallet": wallet,
        "chain_id": 8453,
    }


class TombstonePardonTests(unittest.TestCase):
    def setUp(self):
        self._prior = os.environ.get("KYA_STORE_PATH")
        self._prior_pardons = os.environ.get("KYA_TOMBSTONE_PARDON_WALLETS")
        fd, self._store_path = tempfile.mkstemp(
            prefix="kya_pardon_test_", suffix=".json")
        os.close(fd)
        os.environ["KYA_STORE_PATH"] = self._store_path
        os.environ.pop("KYA_TOMBSTONE_PARDON_WALLETS", None)
        kya.reset()
        if os.path.exists(self._store_path):
            os.unlink(self._store_path)

    def tearDown(self):
        if os.path.exists(self._store_path):
            os.unlink(self._store_path)
        if self._prior is None:
            os.environ.pop("KYA_STORE_PATH", None)
        else:
            os.environ["KYA_STORE_PATH"] = self._prior
        if self._prior_pardons is None:
            os.environ.pop("KYA_TOMBSTONE_PARDON_WALLETS", None)
        else:
            os.environ["KYA_TOMBSTONE_PARDON_WALLETS"] = self._prior_pardons
        kya.reset()

    def _ghost(self, agent_id: str, acct) -> dict:
        rec = kya.list_from_inbound(_agent(agent_id, acct.address))
        tomb = kya.flag_ghost(agent_id)
        self.assertIsNotNone(tomb)
        self.assertTrue(kya.is_wallet_tombstoned(acct.address))
        return rec

    def test_pardon_lifts_ghost_tombstone(self):
        acct = Account.create()
        self._ghost("cohort-1", acct)
        risk = kya.check_identity_risk("cohort-1", acct.address, "0xhash")
        self.assertIn("tombstoned_wallet", risk)
        lifted = kya.pardon_tombstones([acct.address], reason="test pardon")
        self.assertEqual(len(lifted), 1)
        self.assertEqual(lifted[0]["wallet"], acct.address.lower())
        self.assertEqual(lifted[0]["reason"], "ghosting")
        self.assertEqual(lifted[0]["pardon_reason"], "test pardon")
        self.assertIn("pardoned_at", lifted[0])
        self.assertFalse(kya.is_wallet_tombstoned(acct.address))
        risk = kya.check_identity_risk("cohort-1", acct.address, "0xhash")
        self.assertNotIn("tombstoned_wallet", risk)
        self.assertEqual(kya.tombstones_snapshot()["count"], 0)
        self.assertEqual(kya.pardons_snapshot()["count"], 1)

    def test_pardon_survives_save_load_cycle(self):
        acct = Account.create()
        self._ghost("cohort-2", acct)
        kya.pardon_tombstones([acct.address])
        kya.save()  # the sticky union merge must not resurrect it
        self.assertFalse(kya.is_wallet_tombstoned(acct.address))
        kya.reset()
        kya.load()
        self.assertFalse(kya.is_wallet_tombstoned(acct.address))
        self.assertEqual(kya.tombstones_snapshot()["count"], 0)
        self.assertEqual(kya.pardons_snapshot()["count"], 1)

    def test_pardon_is_scoped_to_named_wallets(self):
        a1, a2 = Account.create(), Account.create()
        self._ghost("cohort-3", a1)
        self._ghost("cohort-4", a2)
        lifted = kya.pardon_tombstones([a1.address])
        self.assertEqual(len(lifted), 1)
        self.assertFalse(kya.is_wallet_tombstoned(a1.address))
        self.assertTrue(kya.is_wallet_tombstoned(a2.address))
        self.assertEqual(kya.tombstones_snapshot()["count"], 1)

    def test_pardon_noop_when_nothing_tombstoned(self):
        acct = Account.create()
        self.assertEqual(kya.pardon_tombstones([acct.address]), [])
        self.assertEqual(kya.pardons_snapshot()["count"], 0)

    def test_pardon_log_persisted_in_blob(self):
        acct = Account.create()
        self._ghost("cohort-5", acct)
        kya.pardon_tombstones([acct.address], reason="blob check")
        # Read through the registry's own backend chain (sqlite kv ->
        # redis -> file), whichever is authoritative in this environment.
        blob = json.loads(kya._read_persisted_raw())
        self.assertEqual(blob["tombstones"], [])
        self.assertEqual(len(blob["pardons"]), 1)
        self.assertEqual(blob["pardons"][0]["wallet"], acct.address.lower())
        self.assertEqual(blob["pardons"][0]["pardon_reason"], "blob check")

    def test_env_hook_applies_pardons(self):
        acct = Account.create()
        self._ghost("cohort-6", acct)
        os.environ["KYA_TOMBSTONE_PARDON_WALLETS"] = json.dumps([acct.address])
        lifted = kya.apply_env_tombstone_pardons()
        self.assertEqual(len(lifted), 1)
        self.assertFalse(kya.is_wallet_tombstoned(acct.address))

    def test_env_hook_unset_or_malformed_is_noop(self):
        acct = Account.create()
        self._ghost("cohort-7", acct)
        self.assertEqual(kya.apply_env_tombstone_pardons(), [])
        os.environ["KYA_TOMBSTONE_PARDON_WALLETS"] = "not json"
        self.assertEqual(kya.apply_env_tombstone_pardons(), [])
        os.environ["KYA_TOMBSTONE_PARDON_WALLETS"] = json.dumps({"a": 1})
        self.assertEqual(kya.apply_env_tombstone_pardons(), [])
        self.assertTrue(kya.is_wallet_tombstoned(acct.address))


if __name__ == "__main__":
    unittest.main()
