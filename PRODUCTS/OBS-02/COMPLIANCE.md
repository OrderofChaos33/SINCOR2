# OBS-02 — Compliance

## Claim standard

All external claims for this SKU must be supportable by the canonical files in `/products` and the implementation paths mapped there.

## Allowed claims

- Status: Sellable today
- Price: $199/mo per deployment
- Source implementation: `src/sincor2/obs_skus/audit_trail.py`
- Mechanism: predecessor-linked Keccak-256 hash chain (entry_hash over
  the raw previous hash concatenated with the canonical JSON entry
  body), Ed25519 signature over each entry_hash when a signing key is
  configured, and `deployment_id` inside the hashed and signed body
  when a deployment is stamped. Per-event SHA-512 hashing describes
  the separate legacy logger at
  `enterprise_infrastructure/comprehensive_audit_logging.py`, which is
  not the OBS-02 implementation; do not use it for OBS-02 claims.

## Prohibited claims

- Any feature listed under "What it is not" in `SPEC.md`.
- Any statement that upgrades roadmap or blocked work into current sellable functionality.
- Any pricing or readiness statement that conflicts with `/products/skus/OBS-02.json`.

## Evidence checklist

- Confirm `/products/skus/OBS-02.json` matches the outbound claim.
- Confirm mapped source path still exists and supports the claim.
- Disclose blockers when status is not sellable today.
