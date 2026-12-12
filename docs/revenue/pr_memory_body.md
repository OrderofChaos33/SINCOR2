## Why

Memory that is one document gets rewritten on every pass: each rewrite is a new version with no provenance, two passes can silently clobber each other, and cross-checking means comparing two prose files that disagree. Rewriting is the bug. This PR makes memory append-only by construction.

## What

`src/sincor2/memory_ledger.py` — one JSONL file, every record immutable:

- Each fact gets an id, a timestamp, a source, a confidence, and a SHA-256 hash chained to the previous record. `verify()` recomputes the chain and reports the first broken link, so tampering or a partial write is detected, not trusted.
- A correction is a **new record** with `supersedes: <id>`. The old claim stays readable forever; `active()` resolves the chain. There is no edit operation.
- Two sources that disagree show up in `conflicts()` as competing claims with their sources — the mismatch becomes visible data instead of a silent rewrite. Resolution is a new correction citing the evidence.
- `freeze()` writes a sentinel file; every append raises `LedgerFrozen` until a human runs `unfreeze()`. That is the hard stop for "stop rewriting memory every pass."
- Writes take an exclusive `flock`, so two processes cannot interleave records.
- CLI: `append`, `verify`, `conflicts`, `freeze`, `unfreeze` (`python -m sincor2.memory_ledger ...`).

This is deliberately separate from the agent runtime's 4-tier `memory_system` (episodic log, semantic facts, routines, narrative). The ledger is for durable, citable operational facts — addresses, payment state, deployment state, legal decisions — where an audit needs to see what was believed, when, by whom, and on what evidence.

## Tests

9 hermetic tests in `tests/pytest/test_memory_ledger.py`: chain integrity, tamper detection, supersede history, conflict reporting (and agreement not being a conflict), freeze enforcement, invalid supersede targets, corrupt-line detection, CLI append/verify/conflicts, CLI refusal while frozen. All pass.

## Rollout

Nothing mounts this automatically. Adopt it by pointing durable memory writes at `MemoryLedger.append(...)` and the assistant's private memory at the generated `active()`/`conflicts()` views. The ledger is the source of truth; the assistant's memory becomes a cache that can be rebuilt, not a document that gets rewritten.

No deployment, no runtime dependency, no data migration.
