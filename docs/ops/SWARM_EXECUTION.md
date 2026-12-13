# Swarm execution — the work queue

**Status:** live. `src/sincor2/swarm/` · tests: `tests/pytest/test_swarm_execution.py`

## The problem this replaces

For months the build had a plan and no execution layer. `liveness/defi_catalog/`
holds **1,000 fully specified tasks** across 26 products — dependency-ordered,
with bounties, acceptance criteria and effort estimates. Every one of them sat at
`status: None`. Meanwhile `scripts/defi_swarm_checkin_scheduler.py` logged a
status line every five minutes and recorded *projected* revenue, which read like
progress and wasn't.

The failure was never the plan. It was that nothing recorded what had been done,
so every session re-derived the plan from hand-written status docs that claimed
work was "active," concluded it should continue, and re-initialized the starter.
That is the rewriting.

## The three pieces

| Piece | File | Mutability |
| --- | --- | --- |
| The plan | `liveness/defi_catalog/*.json` | read-only — 1,000 tasks, 0 cycles, 0 missing deps |
| The record | `state/swarm/events.jsonl` | append-only — never edited, never reordered |
| The worker | `src/sincor2/swarm/runner.py` | stateless — one task per invocation |

State is a **fold over the log**, so "what is done" is a fact about a file rather
than an opinion in a status document. Nothing writes `stage: product` by hand.

## Daily use

```bash
export PYTHONPATH=src

python -m sincor2.swarm status      # derived state, all 26 products
python -m sincor2.swarm next        # the one task to do now, with its full spec
python -m sincor2.swarm run         # run its acceptance command, record the result
python -m sincor2.swarm close KEY --evidence "what was built, where, how checked"
python -m sincor2.swarm block KEY --reason "needs a price decision"
```

An agent loop is `next` → do the work → `close`/`run`. A cron job is `run`
alone. Both are safe to kill at any point: the lock is an `flock` released by
the kernel, and a claim older than 30 minutes is reclaimable, so a crashed run
cannot wedge the queue.

## Why a task never closes by itself

`run` only closes a task when its `accepts` command exits 0. Catalog tasks carry
acceptance criteria in prose, not as commands — so today the default path is
`next` → work → `close --evidence`. **Attestation without evidence is refused**,
because a closed task nobody can verify is exactly the failure this system
exists to prevent.

Adding an executable `accepts` command to a catalog task upgrades it to
machine-verified closure. That is the highest-leverage edit available: each one
converts a task from "trust me" to "run it."

## Marketplace bridge

```bash
python -m sincor2.swarm publish --limit 10            # dry run, composes only
python -m sincor2.swarm publish --limit 10 --live     # opens sealed auctions
```

Only tasks whose dependencies are all closed get published — an unbuilt
prerequisite is a trap for whoever bids. `seed_key` is the task key, so the
platform dedupes and re-running converges instead of flooding the board.
Bounties come from the catalog: **1,628.5 AXM across all 1,000 tasks**, against a
20,000 AXM pool.

Each listing carries the deliverable, the acceptance criteria, and the proof
requirement (PR + test command + output). Settlement is released against that
evidence.

## Canary

`p01-vault-architecture-spec` → `tsk_9d523faabf`, 2.0 AXM, sealed, open.
`p02-clmm-architecture-spec` → `tsk_81a862d7df`, 2.0 AXM, sealed, open.

Note what happened when P01 was published: its remaining tasks became
**ineligible**, because everything else in P01 depends on the architecture
spec. The graph is doing its job — exactly one startable task per product,
which is the critical path, not a backlog you can parallelize.

## Delisting

`DELETE /v1/a2a/tasks/<task_id>` with the `X-Admin-Key` header (`ADMIN_PASSWORD`)
releases the pool allocation and removes the row. Tasks that already carry bids
must be closed through the auction lifecycle instead.
