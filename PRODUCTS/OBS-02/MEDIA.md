# OBS-02 — Media

## Core message

- Name: Agent Audit Trail
- Price anchor: $199/mo per deployment
- Status to disclose: Sellable today

## Approved positioning

- Speak to the implementation that exists today.
- Keep copy aligned with `/products/skus/OBS-02.json`.
- Use “hash-chained”, “signed”, and “tamper-evident” accurately: the
  trail is a predecessor-linked Keccak-256 hash chain, and entries are
  Ed25519-signed over their entry hash when a signing key is
  configured. Entries appended without a key are unsigned; do not
  describe an unsigned chain as signed.

## Proof points

- Source path: `src/sincor2/obs_skus/audit_trail.py`
- Readiness fact: Sellable today; no blocker in the canonical SKU.

## Avoid

- Claiming features not mapped in the current repository implementation.
- Rephrasing roadmap items as shipped product behavior.
