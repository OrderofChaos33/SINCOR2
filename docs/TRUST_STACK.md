# SINCOR Trust Stack — one canonical surface

Last reviewed: 2026-12-06

Three identity/reputation systems shipped in parallel. This page is the
decision record. The Agent Card discovery page points at this stack only.

| Concern | Canonical system | Where | Do not use as primary |
|---|---|---|---|
| Agent registration | **KYA registry** | `src/sincor2/kya/registry.py`, `/v1` inbound fabric | Agent Passport NFT as the only registrar |
| Reputation scoring | **Agent underwriting score engine** | `docs/UNDERWRITING.md`, underwriting runtime `#234` | Ad-hoc homepage metrics, raw NFT traits |
| Credential verification | **KYA + ERC-8004 operator kit** | `docs/KYA.md`, `docs/ERC8004_REGISTER.md` | Self-attested Agent Card fields with no KYA bind |
| Payment settlement | **AXM on Base + x402 escrow** | `TOKEN_CANON.json` `axiom.address`, `SincorEscrow` when deployed | Live SINC as A2A gas; Stripe is USDC fallback for humans only |
| Human-readable identity card | Agent Passport / Genesis NFT | `#229` | Must *display* KYA id + underwriting score, not replace them |

## Routing rule

1. An agent registers in KYA (wallet + card + heartbeat).
2. Underwriting scores the mandate and emits a spend envelope.
3. Settlement moves AXM (or USDC fallback) through the escrow/x402 rail.
4. Agent Passport is the public badge that *points at* (1) and (2).

If a UI surface shows a second “trust score”, mark it `legacy` or delete it.

## Enforcement in code (2026-12-06)

This page was a prose-only decision record until 2026-12-06. The
canonical routing is now enforced in the code itself:

- `src/sincor2/kya_registry.py` (the parallel top-level registry) is
  marked LEGACY at module level: a `LEGACY` header in its docstring,
  the module constants `LEGACY = True` and
  `CANONICAL_REGISTRY_MODULE = "sincor2.kya.registry"`, and a standing
  rule against new features or new callers there. It stays live only
  because existing callers (a2a inbound hooks, credentials, recovery,
  sybil defense, obs vitals) depend on functions the canonical package
  does not expose yet (`list_from_inbound`, `get_by_agent`, `revoke`,
  `flag_ghost`, `hook_listed`, `hook_heartbeat`,
  `tombstones_snapshot`); those callers migrate to
  `sincor2.kya.registry` as it grows equivalents.
- One price book: both registries derive `VERIFY_FEE_WEI` /
  `MIN_STAKE_WEI` from `src/sincor2/kya/pricing.py` `PRICE_BOOK`
  (2 AXM verify / 10 AXM min stake) via the pricing helpers. The
  hardcoded literals that used to contradict the book are gone, and
  TOA decision 2026-12-10 repriced the book itself to these live
  values rather than raising the registries to the book's old 25/50;
  `tests/pytest/test_kya_single_price_book.py` fails if a
  hardcoded price ever returns. See docs/KYA_SPEC.md, "Prices / fee
  constants".
