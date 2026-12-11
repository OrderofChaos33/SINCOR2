# OBS-02 — Agent Audit Trail

- Status: Sellable today
- Price: $199/mo per deployment
- Source implementation: `src/sincor2/obs_skus/audit_trail.py`
- Readiness: Sellable today; no blocker in the canonical SKU.

## What it is

- A predecessor-linked hash chain of audit entries: each entry's
  `entry_hash` is Keccak-256 over the raw previous hash concatenated
  with the canonical JSON bytes of the entry body, and each entry
  carries an Ed25519 signature over its `entry_hash` when a signing
  key is configured. See `audit_trail.py` (`build_entry`, `_hash`,
  `_canonical`) for the exact construction.
- When a deployment is stamped, `deployment_id` sits inside the hashed
  and signed body, so the deployment identity is hash-bound and
  signature-bound.
- A tamper-evident audit evidence layer for agent actions, with
  attribution fields, durable JSONL storage, and a signed forensic
  archive export (`export_archive` / `verify_archive`).
- A recurring observability product grounded in implemented code.
  Metering for the per-deployment price runs through
  `src/sincor2/obs_skus/metering.py` over chains verified by
  `audit_trail.py`.

## What it is not

- Not per-event SHA-512 hashing. The separate legacy logger at
  `enterprise_infrastructure/comprehensive_audit_logging.py` computes
  per-event SHA-512 hashes; that logger is not the OBS-02
  implementation and no OBS-02 code path imports it.
- Not a dashboard-centric product.
- Entries appended with no signing key configured are stored unsigned
  (`"sig": null`); an unsigned chain carries hash-chain tamper
  evidence only. See the mechanism exhibit for the exact limits.

## Canonical source

- `/products/catalog.json`
- `/products/skus/OBS-02.json`
- `/products/skus/OBS-02.md`
