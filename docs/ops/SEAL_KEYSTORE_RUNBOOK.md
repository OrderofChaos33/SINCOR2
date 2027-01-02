# SEAL Keystore and Registry — Operations Runbook

Scope: how SEAL signing keys are held and used
(`src/sincor2/onchain/seal_keystore.py`), how the consumed-nonce /
revocation store is operated (`src/sincor2/onchain/seal_registry.py`),
and the production cutover steps. Code references are to branch
`feat/seal-eip712-keystore-20270101`.

## 1. Keystore: creation and storage rules

- The keystore is a single JSON file of encrypted (keystore v3) key
  entries. Default location: `~/.sincor/seal-keystore.json` on the
  machine that signs. Override with `SEAL_KEYSTORE_PATH`.
- The keystore MUST live outside any repository working tree. The CLI
  refuses a relative path for this reason; never copy a keystore into
  a repo, a backup bundle that syncs to a repo, or a ticket/chat.
- File permissions are part of the security model: the file is
  written `0600` and the parent directory `0700`. The module refuses
  to open a keystore whose mode grants group/other access
  (`mode & 0o077`). If a copy or restore loosens permissions, fix
  with `chmod 600` before use — do not bypass the check.
- Passphrase: supplied per operation via the `SEAL_KEYSTORE_PASSPHRASE`
  environment variable or an interactive `getpass` prompt, never as a
  command-line argument (argv is world-readable in `ps`). Use a
  unique, high-entropy passphrase held in the operator's password
  manager. A wrong passphrase fails closed; there is no recovery path
  — losing the passphrase means the keys in that file are gone.
- Key material never leaves the module: application code asks the
  keystore to sign a record, a typed-data envelope, or a 32-byte
  digest, and receives only a signature back. Never log, print, or
  paste a decrypted key; the module's own logs record labels and
  addresses only (addresses are public).

Create and populate (on the target machine, as the service user):

```sh
export SEAL_KEYSTORE_PASSPHRASE='...'   # from the password manager
PYTHONPATH=src:. python -m sincor2.onchain.seal_keystore init
PYTHONPATH=src:. python -m sincor2.onchain.seal_keystore add-generated seal-ops-1
PYTHONPATH=src:. python -m sincor2.onchain.seal_keystore list
```

Prefer `add-generated`: the key is generated on the target machine
and stored encrypted in the same step, so it never transits any other
system. `add_private_key` exists for migrations and tests only.

## 2. The narrow signing interface

Production code signs records through exactly one entry point:

```python
from sincor2.onchain.seal_keystore import SealKeystore
ks = SealKeystore.open(path)                    # permission-audited
sig = ks.sign_record(label, passphrase, record) # EIP-712 signature
```

`sign_typed_data` (arbitrary EIP-712 envelopes) and `sign_digest`
(raw 32-byte digests) are the only other signing surfaces. Nothing
else in the codebase should hold an `eth_account` object for a SEAL
production key; `sign_record` in `fee_authorization.py` takes a raw
account and is for tests and dry-runs only.

## 3. Rotation procedure

1. Generate the successor in the same keystore under a new label
   (`add-generated seal-ops-2`). Record its address.
2. Overlap window: publish the successor address as an approver on
   new records alongside the predecessor, so records signed during
   the transition verify under either key. Keep the window short and
   scheduled; both keys are live authority during it.
3. When the window closes, revoke every outstanding record that
   names the predecessor as a required approver in the SEAL registry
   (`SealRegistry.revoke(record, reason=..., actor=...)`), so a
   late-presented old record authorizes nothing.
4. Remove the predecessor entry (`remove seal-ops-1`). Removal is
   irreversible: anything only that key could sign becomes
   unsignable. Confirm step 3 is complete first.
5. Re-run the drift check (section 6) and note the rotation in the
   ops log with label, addresses, and dates — never key material.

Emergency compromise: skip the overlap. Revoke first (step 3), then
generate the successor, then remove the compromised entry.

## 4. Registry operations

- Path resolution: explicit argument, else `SEAL_REGISTRY_PATH`,
  else `~/.sincor/seal-registry.json`. `SEAL_REGISTRY_PATH=off`
  disables the store; the endpoints then report single-use and
  revocation as `not_checked` (the honest degraded mode) and the
  payment-verdict path caps supplied records at hold.
- The store is a JSON document written atomically (temp file, fsync,
  rename, directory fsync) under an flock, so concurrent consumers
  cannot double-spend a record. A malformed store file raises rather
  than being treated as empty: the authorization-verify endpoint
  answers 503 uncharged in that state. If that happens, stop, preserve
  the file for forensics, and restore from backup — never delete it
  and start fresh, which would resurrect spent records.
- Production durability: the registry must sit on a persistent
  volume. Railway's container filesystem is ephemeral — point
  `SEAL_REGISTRY_PATH` at the mounted volume path, or consumed and
  revoked state is lost on redeploy and single-use enforcement
  silently resets.
- Backups: copy the registry file (it contains record IDs, nonces,
  timestamps, and reasons — no key material) with the same cadence as
  other service state. Restores must go to the same path the service
  resolves.

## 5. Optional endpoint configuration

- `SEAL_RPC_URL`: an EVM RPC endpoint enables EIP-1271 attribution at
  the verification endpoints (smart-account approvers). Without it,
  contract signatures attribute to nobody and records requiring them
  fail quorum — the endpoints report that honestly rather than
  guessing.
- `SEAL_EIP712_VERIFYING_CONTRACT`: set only if an on-chain SEAL
  verifier contract is deployed and records must bind to it. Default
  is the zero address (offchain-local verification posture).
- `SEAL_ALLOW_LEGACY_EIP191`: the migration fence. Leave unset.
  Setting it to `1`/`true`/`yes` lets the endpoints fall back to
  legacy EIP-191 verification when EIP-712 attribution falls short of
  quorum; every legacy verification is logged at WARNING and reported
  to the caller as `signature_scheme: "eip191-legacy"`.

## 6. Legacy fence sunset

The legacy EIP-191 path exists only so records signed before the
EIP-712 cutover keep verifying during migration. There is no stored
corpus of live records that depends on it (records are minted per
run; the fee executor has never broadcast). Sunset plan: once the
owner confirms the cutover is complete, remove
`sign_record_eip191_legacy`, the `scheme="eip191"` branch, and
`verify_with_policy`'s fallback in one change, with the drift check
confirming the live endpoints report `eip712` first.

## 7. Production cutover — founder taps (not done by the build)

1. Merge branch `feat/seal-eip712-keystore-20270101`.
2. Deploy. Until then production still runs the pre-migration code
   (EIP-191 verification, single-use `not_checked`).
3. On the production machine, create the keystore and generate the
   server-side SEAL key into it (section 1). No production key was
   moved, imported, or rotated by the migration build; tests used
   test keys only.
4. Set `SEAL_REGISTRY_PATH` to a path on a persistent volume
   (section 4) before enabling consumption in production traffic.
5. Optionally set `SEAL_RPC_URL` (EIP-1271) and
   `SEAL_EIP712_VERIFYING_CONTRACT` (section 5).
6. After cutover, run `scripts/seal_drift_check.py` against
   production and confirm the SEAL items read NO-DRIFT.
7. Decide the legacy-fence sunset (section 6) once no pre-cutover
   records remain in flight.

## Production cutover record

- 2027-01-01 (Court's order, "Complete fix the right way"): main was
  restored to the cb59c9aa lineage with this SEAL fix and Lane K2
  merged; production variables set: SEAL_REGISTRY_PATH and
  SEAL_KEYSTORE_PATH on the persistent volume (/data),
  SEAL_KEYSTORE_PASSPHRASE (Railway variable only), SEAL_KEYSTORE_INIT
  =generate (first boot creates the keystore and the seal-server key
  on the volume), SEAL_RPC_URL copied from the existing Alchemy
  endpoint variable. LIVENESS_COHORT_WALLETS corrected to the runner's
  six cohort addresses in the same pass.
