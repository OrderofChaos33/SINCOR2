# OBS-02 — Agent Audit Trail

**$199/mo per deployment** · Margin · Sellable today

> Every action attributable. Signed. Tamper-evident.

Ed25519-signed, hash-chained execution logs: each entry's `entry_hash`
is Keccak-256 over the raw previous hash concatenated with the
canonical JSON bytes of the entry body, the Ed25519 signature covers
the `entry_hash`, and a stamped `deployment_id` sits inside the hashed
and signed body. Includes attribution fields and a signed forensic
archive. The product is `src/sincor2/obs_skus/audit_trail.py`.

## Features

- Predecessor-linked Keccak-256 hash chain
- Ed25519 signing over each entry hash (when a signing key is configured)
- Attributable actions
- Tamper evidence
- Forensic archive
- Compliance-report foundation

## Source

`src/sincor2/obs_skus/audit_trail.py`

## Converts from / to

From OBS-01, AUD-01 → to AUD-02, OBS-ENT

Feeds the underwriting engine.
