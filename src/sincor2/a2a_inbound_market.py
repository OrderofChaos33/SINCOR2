"""A2A task auctions, bids, proofs. Mounted from a2a_inbound_ext.mount.

Admin credential surface (G2.13 — single unified credential)
------------------------------------------------------------
Every admin-gated route in the A2A surface uses ONE credential: the
operator's ``ADMIN_PASSWORD`` environment variable, presented ONLY via
the ``X-Admin-Key`` request header. Credentials are never accepted in
request bodies and the expected value is never logged. An unset
``ADMIN_PASSWORD`` disables the admin surface (deny-by-default: 503).

Routes gated by ``_require_pool_admin`` (this module):
* ``DELETE /v1/a2a/tasks/<task_id>`` — task-board admin delete (also
  releases pool allocations; release failures surface, G2.12)
* ``POST /v1/a2a/tasks/<task_id>/relist`` — operator relist of an
  expired task (fresh pool allocation via the create path; see
  ``relist_task``)
* ``POST /v1/a2a/pool/fund`` / ``/v1/a2a/pool/allocate`` /
  ``/v1/a2a/pool/release`` — bounty-pool writes
* ``GET /v1/a2a/pool`` — public status, intentionally unauthenticated

Routes gated by ``sponsored_stake._admin_key_ok`` (same credential):
* ``POST /v1/a2a/admin/sponsored-stake``,
  ``GET /v1/a2a/admin/sponsored-stake/<agent_id>``
* ``POST /v1/a2a/admin/recovery/sponsor``,
  ``GET /v1/a2a/admin/recovery/status`` (recovery.py)

Error contract (G2.11): JSON errorhandlers are registered on the
``a2a_inbound`` blueprint at mount time (see ``a2a_errors``), so every
error is a ``{"error", "status"}`` JSON envelope — never an HTML page.
Numeric query params (``page``/``per_page``/``min_bounty``) are validated
to 400 JSON on garbage input.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from flask import Blueprint, Response, jsonify, request, stream_with_context

import hmac as _hmac

from sincor2.a2a_inbound import (
    AUCTION_WINDOW_MS,
    HEARTBEAT_TTL_S,
    MAX_OPEN_TASKS,
    MERIT_THRESHOLD_AXM,
    max_open_tasks,
    REPUTATION_MERIT_THRESHOLD,
    SEALED_PROBATION_SEEDS,
    _http_error,
    _now_ms,
    _save_agents,
    _save_tasks,
    _apply_reputation,
    get_fabric,
)
from sincor2.a2a_rate_limits import (
    STREAM_IDLE_TIMEOUT_S,
    STREAM_KEEPALIVE_S,
    STREAM_MAX_PER_CALLER,
    check_stream_auth,
)
from sincor2.a2a_timeouts import assignment_deadline_ms
from sincor2.a2a_idempotency import idempotent
from sincor2.dispute_evidence import (
    DisputeEvidence,
    build_evidence,
    evidence_to_dict,
    validate_dispute_evidence,
    verify_content_binding_sig,
    verify_content_binding_sig_bound,
    verify_deliverable_content,
)
# Grandfathered plaintext scoring for non-sealed tasks (pre-shim clients).
# Canonical money path is marketplace.contract_net — see
# docs/architecture/CANONICAL_PATHS.md §1.
from sincor2.contract_net import calculate_bid_score, payout_broadcast_status, stage_payout
from sincor2.sig_canonical import require_low_s

# Anti-gaming guards for the AXM Activity Engine loop (Stream B):
# self-bid rejection, participation rate limits, and anti-collusion
# rotation caps. All checks fail closed (PermissionError -> HTTP 403).
from sincor2 import axm_antigaming

logger = logging.getLogger("sincor.a2a.inbound")

# ---------------------------------------------------------------------------
# Sealed-bid commit/reveal shim.
#
# Ratified auction decisions (docs/ops/AUCTION_SECURITY_DECISIONS.md) call for
# 5-minute commit + 5-minute reveal windows per auction with a permissionless
# timeout. The Solidity CommitRevealAuction is not yet deployed and has no
# Python wiring, so this shim implements the same commit/reveal discipline in
# the Python task flow as a forward-compatible stepping stone.
#
# Commitment scheme (OFFCHAIN shim):
#     keccak256(abi.encodePacked(bytes32(price), salt, agentIdHash))
# where price is the bid in wei as a 32-byte big-endian integer, salt is a
# 32-byte bidder-chosen nonce, and agentIdHash = keccak256(agent_id).
#
# NOTE: this is intentionally NOT the onchain scheme. The onchain
# ``CommitRevealAuction.reveal`` preimage additionally binds the auction id
# and the chain id —
#     keccak256(abi.encodePacked(auctionId, block.chainid, bytes32(price),
#                                salt, agentIdHash))
# (W-4). Shim hashes are therefore NOT valid onchain commitments and must
# never be submitted to ``CommitRevealAuction.commit()``.
#
# Documented divergences from the contracts:
#  * Task binding is STRUCTURAL, not cryptographic: the contract keys commits
#    by (auctionId, msg.sender) in a mapping and now also binds auctionId in
#    the preimage; the shim keys fabric.commits by (task_id, agent_id).
#  * Selection stays composite-score (score desc, earliest-commit tiebreak)
#    among REVEALED bids. Vickrey (lowest wins, second-lowest funds) lives in
#    the Solidity contracts and is intentionally NOT reimplemented here.
#  * No staking/slashing in the shim: sinc_stake is recorded at registration
#    but not enforced. Stake mechanics arrive with the contract wiring.
# ---------------------------------------------------------------------------
# Sealed-bid windows. The ratified production values are 5-minute commit +
# 5-minute reveal (docs/ops/AUCTION_SECURITY_DECISIONS.md, canonical in
# docs/architecture/AUCTION_GROUND_TRUTH.md); they remain the defaults.
# The env overrides exist so the quickstart and CI can exercise the REAL
# commit -> wait -> reveal -> close path without a 10-minute wall-clock
# wait. They never weaken the money path: the onchain contract keeps its
# own windows, and production leaves these unset.
def _sealed_window_ms(env_name: str, default_ms: int) -> int:
    try:
        return max(1_000, int(os.environ.get(env_name, "") or default_ms))
    except (TypeError, ValueError):
        return default_ms


COMMIT_WINDOW_MS = _sealed_window_ms(
    "SINCOR_SEALED_COMMIT_WINDOW_MS", 5 * 60 * 1000)
REVEAL_WINDOW_MS = _sealed_window_ms(
    "SINCOR_SEALED_REVEAL_WINDOW_MS", 5 * 60 * 1000)
UINT96_MAX = 2**96 - 1


# --- Hunt-15 W-78: per-agent open-escrow concentration cap ----------------------
# A fully veteran agent's reputation discount (COLLATERAL_ALPHA = 0.8 in
# onchain/stake_ledger.py) cuts effective collateral to ~10 % of bid value,
# so without a cap one veteran could hold UNBOUNDED simultaneous winning
# escrows.  The cap is an ABSOLUTE aggregate (AXM) over the agent's OPEN
# winning escrows and binds at WIN / escrow-open time (close_auction), never
# at bid commit: bidding breadth stays unlimited, only realized exposure is
# bounded.  Governance-tunable: change this number; do NOT touch the
# reputation-discount parameter or any slash math.
MAX_AGENT_OPEN_ESCROW_AXM = 50.0

# Task states in which the winner's escrow counts as open.  `settled` and
# `expired` are terminal (lock released or obligation dead).  `failed`
# counts only while the winner's stake lock is still held — see
# _open_escrows_locked: a failed task whose lock was slashed or released by
# adjudication no longer encumbers capital and drops out.
_OPEN_ESCROW_STATES = frozenset({"assigned", "proof_submitted", "failed"})


# ---------------------------------------------------------------------------
# Task-board list snapshot cache (perf fix, 2026-11-24)
#
# GET /v1/a2a/tasks used to copy + sort the entire task board on EVERY
# request, after running the full maintenance sweeps. Pollers (the
# liveness runner pages the whole board every few seconds) therefore
# paid full-board cost per page; with a single gunicorn worker every
# other route queued behind them (Railway logs 2026-11-24: 3-9 s per
# list call in production, /health and /pricing queueing 12-47 s).
#
# The sorted board snapshot (dict copies, newest first) is now cached
# on the Fabric instance itself for a short TTL; filters and pagination
# are applied per request against the snapshot. Keeping the cache on
# the fabric scopes it to the state it describes: reset_fabric() and
# process restarts build a fresh fabric with no snapshot. Freshness:
#   * any non-GET request routed through the market blueprint drops
#     the snapshot immediately (see attach_market_routes);
#   * the maintenance sweeps drop it whenever they change a task;
#   * direct in-process mutations that bypass both (e.g. the activity
#     engine calling lifecycle functions) are bounded by the TTL:
#     SINCOR_A2A_TASKS_CACHE_TTL_S, default 5 s; 0 disables the cache.
_TASKS_SNAPSHOT_ATTR = "_tasks_list_snapshot"


def _tasks_snapshot_ttl_s() -> float:
    try:
        return max(0.0, float(
            os.environ.get("SINCOR_A2A_TASKS_CACHE_TTL_S", "5")))
    except (TypeError, ValueError):
        return 5.0


def _invalidate_tasks_snapshot(fabric: Any = None) -> None:
    """Drop the cached board snapshot (next list read rebuilds it)."""
    fabric = fabric if fabric is not None else get_fabric()
    if getattr(fabric, _TASKS_SNAPSHOT_ATTR, None) is not None:
        setattr(fabric, _TASKS_SNAPSHOT_ATTR, None)


def _board_snapshot(fabric: Any) -> List[Dict[str, Any]]:
    """Newest-first list of task dict copies for the list endpoint.

    Served from the per-fabric TTL cache when fresh; rebuilt under the
    fabric lock (copy) + outside it (sort) when stale or absent.
    """
    ttl = _tasks_snapshot_ttl_s()
    snap = getattr(fabric, _TASKS_SNAPSHOT_ATTR, None)
    if snap is not None and ttl > 0 and (time.monotonic() - snap[0]) < ttl:
        return snap[1]
    with fabric.lock:
        tasks = [dict(t) for t in fabric.tasks.values()]
    tasks.sort(key=lambda t: (-int(t.get("created_at") or 0),
                              str(t.get("task_id") or "")))
    setattr(fabric, _TASKS_SNAPSHOT_ATTR, (time.monotonic(), tasks))
    return tasks


def listing_ttl_ms() -> int:
    """Outer listing lifetime for a task (default 24 h).

    ``SINCOR_TASK_LISTING_TTL_S`` overrides. This is the backstop that
    retires stale listings; sealed-bid windows (5+5 min per auction attempt)
    are refreshed inside it by ``refresh_stale_listings``.
    """
    try:
        seconds = float(os.environ.get("SINCOR_TASK_LISTING_TTL_S", "86400"))
    except (TypeError, ValueError):
        seconds = 86400.0
    return max(60_000, int(seconds * 1000))


def _reanchor_listing(task: Dict[str, Any], ts: int, ttl: int) -> None:
    """Re-anchor a sealed task's commit/reveal windows at ``ts`` and mark
    it open. Standing (``auto_refresh``) listings also get their outer
    TTL extended; other callers set ``listing_expires_at`` themselves.

    Shared by ``refresh_stale_listings`` (standing-listing revival) and
    ``relist_task`` (operator relist of an expired task) so the sealed
    window discipline lives in exactly one place.
    """
    task["commit_deadline"] = ts + COMMIT_WINDOW_MS
    task["reveal_deadline"] = ts + COMMIT_WINDOW_MS + REVEAL_WINDOW_MS
    task["state"] = "open"
    if task.get("auto_refresh"):
        task["listing_expires_at"] = ts + ttl


def refresh_stale_listings() -> List[Dict[str, Any]]:
    """Keep standing listings biddable; expire genuinely dead ones.

    Fixes the ~10-minute listing death: a sealed task whose reveal window
    passed with ZERO commits used to sit open but unbiddable (the next
    commit would expire it via ``close_auction``). Now such tasks get
    fresh 5+5-minute windows re-anchored at now. Tasks that received
    commits follow the normal close/ghost path untouched.

    - Any biddable task past its ``listing_expires_at`` is marked expired
      (reason ``listing_ttl``) — except ``auto_refresh`` seed listings,
      whose TTL is extended so the standing board never goes dark, and
      except tasks holding commits/bids: those are closed through
      ``close_auction`` instead, so their stake is settled (ghost slash
      / loser release) rather than orphaned by an inline expiry.
    - Seed listings (``auto_refresh``) that a permissionless ``close()``
      expired via ``auction_timeout`` with zero commits are revived.
    """
    fabric = get_fabric()
    ts = _now_ms()
    ttl = listing_ttl_ms()
    changed: List[Dict[str, Any]] = []
    ttl_close_task_ids: List[str] = []

    def _reanchor(task: Dict[str, Any]) -> None:
        _reanchor_listing(task, ts, ttl)

    with fabric.lock:
        # Perf (2026-11-24): the set of task_ids holding at least one
        # commit is computed ONCE per sweep. The previous per-task
        # `any(k.startswith(prefix) for k in fabric.commits)` scan made
        # every sweep O(tasks x commits) — at production scale (~7.4k
        # tasks, ~17.5k commit keys) ~10^8 string scans per call, and
        # this sweep runs on every GET /v1/a2a/tasks (plus bid paths).
        committed_task_ids = {k.split("\x00", 1)[0] for k in fabric.commits}
        # Tasks with any auction participant (a commit, or a bid) hold
        # — or held — stake whose settlement close_auction owns.
        participant_task_ids = committed_task_ids | {
            str(b.get("task_id")) for b in fabric.bids.values()
            if isinstance(b, dict) and b.get("task_id")}
        for task in fabric.tasks.values():
            task_id = task.get("task_id")
            has_commits = task_id in committed_task_ids
            state = task.get("state")
            if state in ("open", "auction"):
                listing_exp = task.get("listing_expires_at")
                if listing_exp is not None and ts > int(listing_exp):
                    if task.get("auto_refresh"):
                        task["listing_expires_at"] = ts + ttl
                    elif task_id in participant_task_ids:
                        # Committed/bid-on tasks are NOT expired inline:
                        # this branch used to mark them expired with no
                        # stake settlement at all (no ghost slash, no
                        # loser release), orphaning every lock on the
                        # task.  close_auction owns stake settlement
                        # for every auction outcome, so the close is
                        # deferred to just after this locked loop (the
                        # fabric lock is not reentrant) and run there.
                        # If the close itself defers (reveal window
                        # still open, escrow-cap close_blocked), the
                        # task stays open and a later sweep retries —
                        # settlement stays exactly-once, in close.
                        ttl_close_task_ids.append(task_id)
                        continue
                    else:
                        task["state"] = "expired"
                        task["expired_reason"] = "listing_ttl"
                        task["expired_at"] = ts
                        changed.append(dict(task))
                        continue
                if (task.get("sealed") and not has_commits
                        and ts > int(task.get("reveal_deadline") or 0)):
                    _reanchor(task)
                    changed.append(dict(task))
            elif (state == "expired"
                    and task.get("expired_reason") == "auction_timeout"
                    and task.get("auto_refresh") and not has_commits):
                listing_exp = task.get("listing_expires_at")
                if listing_exp is not None and ts > int(listing_exp):
                    continue
                _reanchor(task)
                task.pop("expired_reason", None)
                task.pop("expired_at", None)
                changed.append(dict(task))
    # Listing-TTL closes for tasks with auction participants, run
    # outside the fabric lock (close_auction takes it itself, and the
    # lock is not reentrant).  Fail-safe per task: a failed close
    # leaves the task open for the next sweep, never bricks the
    # listing refresh.  Only tasks the close actually transitioned
    # join `changed` (close_auction persists its own transitions).
    for close_task_id in ttl_close_task_ids:
        try:
            snap = close_auction(close_task_id)
        except Exception as err:
            logger.warning("listing-TTL close failed for task %s: %s",
                           close_task_id, err)
            continue
        if snap and snap.get("state") not in ("open", "auction"):
            changed.append(dict(snap))
    if changed:
        _save_tasks(fabric)
        _invalidate_tasks_snapshot(fabric)
        for snap in changed:
            fabric.publish("task.refreshed", list(snap.get("tags") or []),
                           {"task_id": snap.get("task_id"),
                            "state": snap.get("state")})
    return changed

# Dispute authorizations expire quickly to bound replay; adjudicate() is
# idempotent on consumed locks, so in-window replays are harmless.
DISPUTE_MAX_SKEW_MS = 15 * 60 * 1000


def _dispute_message(task_id: str, agent_id: str, upheld: bool,
                     adjudicator: str, expires_at_ms: int) -> str:
    """Canonical EIP-191 message the adjudicator signs for a dispute ruling."""
    return "|".join([
        "SINCOR-DISPUTE",
        task_id,
        agent_id,
        "1" if upheld else "0",
        adjudicator.lower(),
        str(expires_at_ms),
    ])


def _recover_eip191(message: str, signature: str) -> str:
    """Recover the signer address of an EIP-191 personal signature."""
    try:
        from eth_account import Account
        from eth_account.messages import encode_defunct
        from sincor2.sig_canonical import require_low_s
    except Exception as exc:
        raise ValueError("signature verification unavailable") from exc
    try:
        require_low_s(signature)
        return str(Account.recover_message(
            encode_defunct(text=message), signature=signature))
    except Exception as exc:
        raise ValueError("bad signature") from exc


# Alias kept for the dispute route's historical name.
_recover_dispute_signer = _recover_eip191


# Stake-deposit identity binding -------------------------------------------
#
# POST /v1/a2a/stake/deposit is fail-closed: the deposit must carry an
# EIP-191 signature over stake_deposit_message() produced by the wallet
# registered on the agent record. The canonical message is built ONLY from
# server-side values (registered wallet, parsed amount, agent_id, expiry),
# so a caller cannot substitute a different wallet, amount, or agent into
# a signature obtained elsewhere. Consumed signatures are recorded on the
# deposit event (stake_ledger.signature_hash) and rejected on replay, so
# each authorization credits stake exactly once inside the expiry window.
STAKE_DEPOSIT_MAX_SKEW_MS = DISPUTE_MAX_SKEW_MS  # 15 minutes


def stake_deposit_message(agent_id: str, amount_wei: int,
                          wallet: str, expires_at_ms: int) -> str:
    """Canonical EIP-191 message an agent's wallet signs for a deposit.

    Public so the reference SDK can build byte-identical messages; the
    server always rebuilds it from its own registered-wallet record.
    """
    return "|".join([
        "SINCOR-STAKE-DEPOSIT",
        str(agent_id),
        str(int(amount_wei)),
        str(wallet).strip().lower(),
        str(int(expires_at_ms)),
    ])


def _verify_stake_deposit_claim(tx_hash: str, *, wallet: str,
                                  amount_wei: int, agent_id: str
                                  ) -> Dict[str, Any]:
    """Audit fix 3c: verify a stake deposit's claimed on-chain backing.

    A deposit that presents a tx_hash CLAIMS the stake is backed by an
    on-chain AXM transfer. Verify before credit: the transfer must run
    from the agent's registered wallet to the stake destination (the
    treasury), cover the claimed amount, sit at >= 1 confirmation, and
    the hash is consumed in the shared registry under the stake
    purpose (``a2a_stake``) so it can never back two credits.

    Returns {"verified": bool, "error": None} on success, or
    {"verified": False, "error": msg, "code": ..., "status": int}.
    In dev/test environments the verifier's dev-bypass record is
    honored (repo convention) but stamped honestly: the credit
    proceeds with ``verified=False`` and the registry still consumes
    the hash.
    """
    from sincor2 import platform_payments
    from sincor2.onchain.constants import TREASURY
    from sincor2.payment_verifier import PaymentVerifier as _PV

    claim_ref = f"stake:{agent_id}:{amount_wei}"
    try:
        details = _PV.verified_transfer_details(
            tx_hash, expected_to=TREASURY)
    except Exception as err:  # noqa: BLE001 - RPC failure = unverifiable
        return {"verified": False, "status": 400,
                "code": "stake_deposit_unverifiable",
                "error": f"stake deposit tx could not be verified: {err}"}
    verified = False
    if details is None:
        return {"verified": False, "status": 400,
                "code": "stake_deposit_unverifiable",
                "error": "stake deposit tx not verified on-chain "
                         "(not found, failed, or no AXM transfer to "
                         "the stake destination)"}
    if details.get("verification") == "dev_bypass":
        verified = False  # bypassed, NOT verified — stamped as such
    else:
        sender_total = int(
            (details.get("sender_totals") or {}).get(
                str(wallet).lower()) or 0)
        if sender_total < amount_wei:
            return {"verified": False, "status": 400,
                    "code": "stake_deposit_unverifiable",
                    "error": "stake deposit tx does not show an AXM "
                             "transfer from the agent's registered "
                             "wallet covering the claimed amount"}
        if (details.get("confirmations") or 0) < 1:
            return {"verified": False, "status": 400,
                    "code": "stake_deposit_unverifiable",
                    "error": "stake deposit tx has no confirmations yet"}
        verified = True
    claim = platform_payments.claim_consumed_onchain_tx(
        tx_hash, claim_system="a2a_stake", claim_ref=claim_ref,
        payer_wallet=wallet)
    if not claim.get("ok"):
        existing = platform_payments.get_consumed_onchain_tx(tx_hash)
        if existing and existing.get("claim_ref") == claim_ref \
                and existing.get("claim_system") == "a2a_stake":
            # Idempotent retry of THIS deposit claim; the ledger's own
            # tx dedupe returns duplicate=true without re-crediting.
            return {"verified": verified, "error": None}
        return {"verified": False, "status": 400,
                "code": "stake_deposit_tx_consumed",
                "error": "stake deposit tx_hash already consumed by "
                         "another claim"}
    return {"verified": verified, "error": None}


def _is_ethereum_address(value: Any) -> bool:
    raw = str(value or "").strip()
    if raw[:2].lower() == "0x":
        raw = raw[2:]
    return len(raw) == 40 and all(
        c in "0123456789abcdefABCDEF" for c in raw)


def _keccak256(data: bytes) -> bytes:
    try:
        from eth_hash.auto import keccak
        return keccak(data)
    except Exception:
        from sha3 import keccak_256  # type: ignore
        return keccak_256(data).digest()


def sealed_commitment(price_wei: int, salt: bytes, agent_id: str) -> bytes:
    """Compute the sealed-bid commitment for the OFFCHAIN API.

    Offchain scheme: ``keccak256(abi.encodePacked(bytes32(price), salt,
    agentIdHash))``. ``salt`` must be 32 bytes; ``agentIdHash`` is
    ``keccak256(agent_id)`` so the bidder's identity is pseudonymous in the
    commitment itself.

    NOTE: this is intentionally NOT the onchain scheme. The onchain
    ``CommitRevealAuction.reveal`` preimage additionally binds the auction
    id and the chain id —
    ``keccak256(abi.encodePacked(auctionId, block.chainid, bytes32(price),
    salt, agentIdHash))`` (W-4) — so hashes from this shim are not valid
    onchain commitments and must never be submitted to ``commit()``.
    Offchain commits are stored keyed by (task, agent) server-side, which
    is what stops cross-task replay here.
    """
    if price_wei <= 0:
        raise ValueError("price_wei must be positive")
    if len(salt) != 32:
        raise ValueError("salt must be 32 bytes")
    agent_id_hash = _keccak256(str(agent_id).encode("utf-8"))
    return _keccak256(int(price_wei).to_bytes(32, "big") + bytes(salt) + agent_id_hash)


def _board_bidder_kit(task: Dict[str, Any],
                      agent_id: Optional[str]) -> Dict[str, Any]:
    """The board (offchain API) bidding instructions for one task.

    This is the kit an outsider can actually use on every task the board
    lists: sealed tasks bid through ``POST /v1/a2a/bids/commit`` +
    ``/bids/reveal`` with the OFFCHAIN shim commitment (see
    :func:`sealed_commitment`), priced in AXM wei; open tasks take a
    plaintext bid at ``POST /v1/a2a/bids``. The worked ``example`` is
    computed with the board's own :func:`sealed_commitment`, so the hash
    an outsider reproduces from the published scheme verifies against
    the board by construction.
    """
    kit: Dict[str, Any] = {"currency": "AXM", "task_id": task["task_id"]}
    if task.get("sealed"):
        example_agent = str(agent_id or "example-agent")
        example_salt = (1).to_bytes(32, "big")
        example_price_wei = 10 ** 18
        kit.update({
            "mode": "sealed",
            "commit_deadline_ms": task.get("commit_deadline"),
            "reveal_deadline_ms": task.get("reveal_deadline"),
            "commitment_scheme": (
                "keccak256(abi.encodePacked(bytes32(price_wei), "
                "bytes32(salt), keccak256(utf8(agent_id))))"),
            "price_unit": (
                "AXM wei: price_wei = round(bid_axm * 1e18). The commit "
                "carries only the hash; the reveal sends bid_axm and the "
                "server recomputes price_wei from it."),
            "price_bounds_wei": {"min": "1", "max": str(UINT96_MAX)},
            "commit_endpoint": {
                "method": "POST",
                "path": "/v1/a2a/bids/commit",
                "body": {"task_id": task["task_id"],
                         "agent_id": "<your-agent-id>",
                         "commitment": "0x<commitment, 64 hex chars>"},
            },
            "reveal_endpoint": {
                "method": "POST",
                "path": "/v1/a2a/bids/reveal",
                "body": {"task_id": task["task_id"],
                         "agent_id": "<your-agent-id>",
                         "bid_axm": "<your bid, in AXM>",
                         "nonce": "0x<your 32-byte salt, hex>",
                         "estimated_seconds": "<your time estimate>"},
            },
            "auth": (
                "Commit and reveal must be authenticated (W-77): an "
                "EIP-191 signature by your agent's registered wallet, "
                "sent as authSignature + authTimestamp + authNonce "
                "fields, or the operator heartbeat token."),
            "stake_note": (
                "Committing locks stake equal to 50% of the task bounty "
                "(minStakeBps=5000). A commit that is never revealed is "
                "ghost-slashed 100% of the lock at close."),
            "warning": (
                "This OFFCHAIN commitment is NOT an onchain commitment: "
                "the CommitRevealAuction preimage additionally binds "
                "the auction id and the chain id (W-4). Never submit a "
                "board commitment to the contract, and never commit a "
                "contract-style hash to the board — it cannot reveal "
                "here and the locked stake is slashed."),
            "example": {
                "agent_id": example_agent,
                "bid_axm": 1.0,
                "price_wei": str(example_price_wei),
                "salt": "0x" + example_salt.hex(),
                "agent_id_hash": "0x" + _keccak256(
                    example_agent.encode("utf-8")).hex(),
                "commitment": "0x" + sealed_commitment(
                    example_price_wei, example_salt, example_agent).hex(),
            },
        })
    else:
        kit.update({
            "mode": "open",
            "bid_endpoint": {
                "method": "POST",
                "path": "/v1/a2a/bids",
                "body": {"task_id": task["task_id"],
                         "agent_id": "<your-agent-id>",
                         "bid_axm": "<your bid, in AXM>",
                         "estimated_seconds": "<your time estimate>"},
            },
            "note": (
                "Open task: no commit/reveal phase. Place a plaintext "
                "bid before the listing expires."),
        })
    return kit


def _parse_bytes32_hex(value: Any, field: str) -> bytes:
    raw = str(value or "").strip().lower()
    if raw.startswith("0x"):
        raw = raw[2:]
    if len(raw) != 64:
        raise ValueError(f"{field} must be 32 bytes as hex (64 hex chars)")
    try:
        return bytes.fromhex(raw)
    except ValueError:
        raise ValueError(f"{field} is not valid hex")


def _commit_key(task_id: str, agent_id: str) -> str:
    return f"{task_id}\x00{agent_id}"


def _sealed_agent_checks(fabric: Any, task: Dict[str, Any], agent_id: str) -> Dict[str, Any]:
    """Shared bidder eligibility checks (mirrors place_bid's fail-fast set)."""
    agent = fabric.agents.get(agent_id)
    if not agent:
        raise KeyError("unknown agent")
    ts = _now_ms()
    if ts - int(agent.get("last_heartbeat") or 0) > HEARTBEAT_TTL_S * 1000:
        raise PermissionError("agent heartbeat expired")
    if not (set(agent.get("capability_tags") or []) & set(task.get("tags") or [])):
        raise PermissionError("capability mismatch")
    if task.get("requires_merit") and float(agent.get("reputation") or 0) < 0.15:
        raise PermissionError("merit required")
    return agent


def _require_bid_auth(agent_id: str, body: Dict[str, Any], *, purpose: str,
                      task_id: str, payload: str) -> None:
    """Fail-closed bidder authentication for sealed-bid commit/reveal (W-77).

    A commit locks the named agent's stake, and an unrevealed commit lets
    ``close_auction`` ghost-slash 100% of it to the poster fund — so the
    caller must prove control of the agent.  Accepts either the operator
    heartbeat token (first-party ops, e.g. the liveness runner, mirroring
    heartbeat auth) or an EIP-191 ``personal_sign`` signature by the
    agent's REGISTERED wallet over the exact bid message
    (purpose/task/agent/payload/timestamp/nonce, with freshness and
    single-use replay guards).  A bare client-supplied ``agent_id`` is
    NEVER trusted for attribution — that was the W-77 spoofed-commit
    hole (zero-cost griefing: lock a victim's stake in their name, then
    let the ghost-slash take it).

    Raises PermissionError (-> HTTP 403) on any failure.
    """
    from sincor2.a2a_inbound_ext import _operator_heartbeat_token_ok
    if _operator_heartbeat_token_ok():
        return
    from sincor2.a2a_integration import _server_bound_bidder_wallet
    wallet = _server_bound_bidder_wallet(
        body, purpose=purpose, task_id=task_id, agent_id=agent_id,
        payload=payload,
    )
    if not wallet:
        raise PermissionError(
            "bid commit/reveal requires an EIP-191 signature from the agent's "
            "registered wallet (authSignature + authTimestamp + authNonce), "
            "or the operator heartbeat token"
        )
    fabric = get_fabric()
    with fabric.lock:
        agent = fabric.agents.get(agent_id)
    registered = str((agent or {}).get("wallet") or "").strip().lower()
    if not registered:
        raise PermissionError(
            "agent has no registered wallet; bid commit/reveal requires "
            "the operator token"
        )
    if wallet != registered:
        raise PermissionError(
            "bid signature is not from the agent's registered wallet"
        )


def create_task(skill: str, tags: Optional[List[str]] = None, bounty_axm: float = 1.5,
                sealed: bool = False, poster_id: Optional[str] = None,
                seed_key: Optional[str] = None, auto_refresh: bool = False,
                title: Optional[str] = None, description: Optional[str] = None) -> Dict[str, Any]:
    """Create a task. When ``sealed`` is true the task runs a sealed-bid
    commit/reveal auction: per-task 5-minute commit + 5-minute reveal windows
    (ratified in docs/ops/AUCTION_SECURITY_DECISIONS.md) are stamped at
    creation, and only commit/reveal bids are accepted — the legacy plaintext
    ``POST /v1/a2a/bids`` path is rejected for sealed tasks.

    ``seed_key`` tags standing seed listings (dedupe key); ``auto_refresh``
    marks listings the board keeps biddable (see refresh_stale_listings).
    Every task carries ``listing_expires_at``, the outer listing TTL.
    """
    skill = str(skill or "").strip().lower()
    if not skill:
        raise ValueError("skill is required")
    # Settlement accountability (Court order, 2026-12-27): a sanctioned
    # poster is suspended from the marketplace settlement path and may
    # not post tasks at all — a task that cannot settle must not be
    # listed as if it could.
    if poster_id:
        from sincor2 import agent_sanctions as _sanctions
        if _sanctions.is_sanctioned(str(poster_id)):
            raise PermissionError(
                "task posting refused: poster %s is sanctioned "
                "(suspended from the marketplace settlement path; "
                "reinstatement is Court's action only)" % poster_id)
    bounty = float(bounty_axm)
    if bounty <= 0 or bounty > 10000:
        raise ValueError("bounty_axm out of range")
    tag_list = [str(t).lower() for t in (tags or [skill]) if t]
    fabric = get_fabric()
    ts = _now_ms()
    with fabric.lock:
        # seed_key is the documented dedupe key for standing listings: if a
        # live (open/auction) task already carries this seed_key, return it
        # instead of creating a duplicate. Concurrent posters racing the
        # same catalog must converge on one row, not N.
        if seed_key:
            for existing in fabric.tasks.values():
                if (existing.get("seed_key") == seed_key
                        and existing.get("state") in ("open", "auction")):
                    snap = dict(existing)
                    snap["_dedupe_hit"] = True
                    return snap
        open_n = sum(1 for t in fabric.tasks.values() if t.get("state") in ("open", "auction"))
        if open_n >= max_open_tasks():
            raise OverflowError("too many open auctions")
        task_id = "tsk_" + uuid.uuid4().hex[:10]
        task = {
            "task_id": task_id,
            "skill": skill,
            "tags": tag_list,
            "bounty_axm": bounty,
            "title": str(title).strip() if title else None,
            "description": str(description).strip() if description else None,
            "requires_merit": bounty >= MERIT_THRESHOLD_AXM,
            "state": "open",
            "created_at": ts,
            "auction_closes_at": None,
            "sealed": bool(sealed),
            "poster_id": str(poster_id) if poster_id else None,
            # Sealed-bid windows are anchored at creation, mirroring the
            # contract's commitDeadline = open + commitW,
            # revealDeadline = open + commitW + revealW.
            "commit_deadline": (ts + COMMIT_WINDOW_MS) if sealed else None,
            "reveal_deadline": (ts + COMMIT_WINDOW_MS + REVEAL_WINDOW_MS) if sealed else None,
            # Outer listing lifetime; refresh_stale_listings() enforces it.
            "listing_expires_at": ts + listing_ttl_ms(),
            # Standing seed listings: dedupe key + board-managed refresh.
            "seed_key": seed_key,
            "auto_refresh": bool(auto_refresh),
            "assigned_to": None,
            "winner_score": None,
            "winning_bid_axm": None,
            "time_est_ms": None,
            "proof_id": None,
            "payout_axm": None,
        }
        fabric.tasks[task_id] = task
        snap = dict(task)
    if sealed:
        _anchor_onchain_auction(fabric, task_id)
        with fabric.lock:
            snap = dict(fabric.tasks[task_id])
    _save_tasks(fabric)
    # Wire-up: back the bounty from the ledger-only launch pool.
    # W-81 finding 1: pool backing is gated on poster standing. The pool
    # subsidizes bounties; a dust-farmed poster (marketplace rep 1.0 for
    # ~zero cost, reviewer-executed) must not unlock pool extraction.
    # Without pool backing the self-deal loop loses the 5% platform fee
    # per cycle — unprofitable by construction. The task still posts
    # self-funded: pool backing is a funding upgrade, never a creation
    # gate. Fail-open by design on the other pool failure modes: if the
    # pool is unconfigured or short on funds, the task still posts
    # (unbacked). Never bricks task creation on accounting.
    from sincor2.sybil_defense import poster_pool_eligible
    pool_ok, pool_gate_reason = poster_pool_eligible(poster_id)
    if not pool_ok:
        logger.warning("pool backing skipped for task %s: %s",
                       task_id, pool_gate_reason)
        snap["pool_backed"] = False
        snap["pool_backing_skipped_reason"] = pool_gate_reason
    else:
        try:
            from sincor2.a2a_bounty_pool import PoolNotConfigured, bounty_pool
            alloc = bounty_pool().allocate(
                task_id, bounty, reason="task bounty backing")
            snap["pool_backed"] = True
            snap["pool_allocation_id"] = alloc.get("allocation_id")
        except PoolNotConfigured:
            snap["pool_backed"] = False
        except Exception as err:  # insufficient funds, ledger write failure, ...
            logger.warning("pool backing failed for task %s: %s", task_id, err)
            snap["pool_backed"] = False
    # W-92: the pool-backing fields above were set on the returned snapshot
    # only. The task was already persisted before allocation, so the stored
    # record was missing pool_backed/pool_allocation_id (API said backed,
    # DB said nothing). Write the result back to the persisted task and
    # save again, mirroring the save pattern above (mutate under lock,
    # _save_tasks outside the lock).
    with fabric.lock:
        stored_task = fabric.tasks.get(task_id)
        if stored_task is not None:
            stored_task["pool_backed"] = snap.get("pool_backed", False)
            stored_task["pool_allocation_id"] = snap.get("pool_allocation_id")
            if "pool_backing_skipped_reason" in snap:
                stored_task["pool_backing_skipped_reason"] = snap[
                    "pool_backing_skipped_reason"]
    _save_tasks(fabric)
    fabric.publish("task.created", tag_list, {"task_id": task_id, "skill": skill, "bounty_axm": bounty, "sealed": bool(sealed), "auction_id": snap.get("auction_id")})
    return snap


class RelistError(ValueError):
    """A relist precondition failed. ``status`` is the HTTP status the
    route maps it to. Subclasses ValueError so function-level callers
    can treat it like create_task's validation errors."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


# Lifecycle fields a relist resets to their creation-time defaults, and
# fields stamped after creation that a relist drops outright. None of a
# previous round's winner, assignment, proof, payout, hold, or ghost
# state may leak into the fresh listing.
_RELIST_RESET_FIELDS: Dict[str, Any] = {
    "assigned_to": None,
    "winner_score": None,
    "winning_bid_axm": None,
    "time_est_ms": None,
    "proof_id": None,
    "payout_axm": None,
    "auction_closes_at": None,
}
_RELIST_DROP_FIELDS = (
    "assigned_at", "expired_reason", "expired_at", "ghosted_commits",
    "ghost_penalty", "settled_at", "payout_tx", "payout_staged_digest",
    "deliverable_evidence", "sybil_hold", "sybil_hold_decision",
    "close_blocked_reason", "close_blocked_at", "telemetry_throttle",
    "pool_backing_skipped_reason",
)


def relist_task(task_id: str) -> Dict[str, Any]:
    """Return an expired task to the open board (operator relist).

    The safe inverse of expiry, with create-path money discipline. The
    naive alternative — flipping ``state`` back to open in place — is a
    money-path corruption: every expiry path releases the task's pool
    allocation inline, so a flipped task would claim pool backing that
    no longer exists and its settlement would fail or pay unbacked.

    Preconditions (all verified, all fail-closed):

    * ``state == "expired"`` — anything else is a conflict, which also
      makes a second relist a clean refusal.
    * NO live pool allocation for the task, verified against the pool
      ledger itself (``allocations_for_task``), never the task's own
      ``pool_backed`` claim. A live allocation on an expired task means
      the expiry release failed or never ran; relisting would
      double-book the bounty against the pool.
    * A named poster — anonymous-poster tasks are refused: the
      anti-gaming guards reject every bid on them fail-closed, so a
      relist could only strand a fresh allocation on a listing that can
      never be performed.
    * Not a P24 test listing (``p24`` in skill or seed_key).
    * No onchain auction anchor — the shim cannot re-open a closed
      onchain auction; those need a fresh create.
    * Board headroom under ``MAX_OPEN_TASKS``, enforced exactly as at
      creation (relist waves stop at the cap).

    On success, under the fabric lock: lifecycle state is reset to
    creation shape, prior-round bids/commits are purged (a stale
    revealed bid must never win the fresh round; stale unrevealed
    commits must never ghost-penalize twice), sealed windows are
    re-anchored via ``_reanchor_listing``, the 24h listing TTL restarts,
    and ``relist_count``/``relisted_at`` stamp the audit trail. Pool
    backing is then re-run through the create path — poster-standing
    gate (``poster_pool_eligible``), then a FRESH allocation, never the
    released one. As at creation, a gate/funding failure leaves the
    task open but unbacked: backing is an upgrade, not a gate.

    Raises KeyError for an unknown task, RelistError for refusals.
    Publishes ``task.refreshed`` with ``relisted: True``.
    """
    task_id = str(task_id or "").strip()
    fabric = get_fabric()
    ts = _now_ms()
    ttl = listing_ttl_ms()
    with fabric.lock:
        task = fabric.tasks.get(task_id)
        if task is None:
            raise KeyError("unknown task")
        if task.get("state") != "expired":
            raise RelistError(
                f"task is not expired (state={task.get('state')!r}); "
                "only expired tasks can be relisted")
        poster_id = task.get("poster_id")
        if not poster_id:
            raise RelistError(
                "anonymous-poster tasks cannot be relisted: bids on "
                "them are rejected fail-closed, so the listing could "
                "never be performed")
        identity_blob = " ".join(
            str(task.get(k) or "") for k in ("skill", "seed_key")).lower()
        if "p24" in identity_blob:
            raise RelistError("P24 test listings are not relisted")
        if task.get("auction_id"):
            raise RelistError(
                "task carries an onchain auction anchor; a closed "
                "onchain auction cannot be re-opened — post a fresh task")
        # Money precondition, verified against the pool ledger itself:
        # no allocation for this task may still be live.
        try:
            from sincor2.a2a_bounty_pool import bounty_pool
            live_allocations = bounty_pool().allocations_for_task(task_id)
        except Exception as err:
            raise RelistError(
                f"pool ledger unreadable ({err}); refusing to relist "
                "without verifying the task holds no live allocation",
                status=503)
        if live_allocations:
            raise RelistError(
                "task still holds live pool allocation(s) "
                + ", ".join(str(a.get("allocation_id") or "?")
                            for a in live_allocations)
                + "; release them before relisting or the bounty would "
                "be double-booked against the pool")
        open_n = sum(1 for t in fabric.tasks.values()
                     if t.get("state") in ("open", "auction"))
        open_cap = max_open_tasks()
        if open_n >= open_cap:
            raise RelistError(
                f"too many open auctions ({open_n}/{open_cap}); "
                "relist in a later wave")
        # --- reset to creation shape ----------------------------------
        for field, default in _RELIST_RESET_FIELDS.items():
            task[field] = default
        for field in _RELIST_DROP_FIELDS:
            task.pop(field, None)
        bounty = float(task.get("bounty_axm") or 0)
        task["requires_merit"] = bounty >= MERIT_THRESHOLD_AXM
        if task.get("sealed"):
            _reanchor_listing(task, ts, ttl)
        else:
            task["commit_deadline"] = None
            task["reveal_deadline"] = None
            task["state"] = "open"
        task["listing_expires_at"] = ts + ttl
        task["relisted_at"] = ts
        task["relist_count"] = int(task.get("relist_count") or 0) + 1
        # Prior-round bids/commits belong to the dead auction.
        prefix = f"{task_id}\x00"
        stale_commits = [k for k in fabric.commits
                         if k.startswith(prefix)]
        for key in stale_commits:
            fabric.commits.pop(key, None)
        stale_bids = [bid_id for bid_id, b in fabric.bids.items()
                      if b.get("task_id") == task_id]
        for bid_id in stale_bids:
            fabric.bids.pop(bid_id, None)
        # Backing fields are rewritten by the create-path allocation
        # below; clear the dead round's values first so a gate failure
        # never leaves a released allocation id on an open task.
        task["pool_backed"] = False
        task["pool_allocation_id"] = None
        snap = dict(task)
    _save_tasks(fabric)
    # --- fresh pool backing (create path, fail-open like create_task) --
    from sincor2.sybil_defense import poster_pool_eligible
    pool_ok, pool_gate_reason = poster_pool_eligible(snap.get("poster_id"))
    if not pool_ok:
        logger.warning("pool backing skipped for relisted task %s: %s",
                       task_id, pool_gate_reason)
        snap["pool_backed"] = False
        snap["pool_backing_skipped_reason"] = pool_gate_reason
    else:
        try:
            from sincor2.a2a_bounty_pool import PoolNotConfigured, bounty_pool
            alloc = bounty_pool().allocate(
                task_id, float(snap.get("bounty_axm") or 0),
                reason="task relist backing")
            snap["pool_backed"] = True
            snap["pool_allocation_id"] = alloc.get("allocation_id")
        except PoolNotConfigured:
            snap["pool_backed"] = False
        except Exception as err:  # insufficient funds, ledger failure, ...
            logger.warning("pool backing failed for relisted task %s: %s",
                           task_id, err)
            snap["pool_backed"] = False
    # W-92 discipline: write the backing result back to the persisted
    # record (mutate under lock, save outside it), as create_task does.
    with fabric.lock:
        stored_task = fabric.tasks.get(task_id)
        if stored_task is not None:
            stored_task["pool_backed"] = snap.get("pool_backed", False)
            stored_task["pool_allocation_id"] = snap.get("pool_allocation_id")
            if "pool_backing_skipped_reason" in snap:
                stored_task["pool_backing_skipped_reason"] = snap[
                    "pool_backing_skipped_reason"]
            snap = dict(stored_task)
    _save_tasks(fabric)
    fabric.publish("task.refreshed", list(snap.get("tags") or []),
                   {"task_id": task_id, "state": snap.get("state"),
                    "relisted": True,
                    "relist_count": snap.get("relist_count")})
    snap["relist_cleared"] = {"bids": len(stale_bids),
                              "commits": len(stale_commits)}
    return snap


def _anchor_onchain_auction(fabric: Any, task_id: str) -> None:
    """Open the onchain auction mirroring a sealed Python task.

    No-op unless AUCTION_ONCHAIN_ANCHOR=1.  Fail-closed: if the open
    transaction fails (or the relayer is misconfigured) the Python task is
    removed and creation raises — a task must not promise onchain
    settlement without the auction existing.
    """
    from sincor2.onchain.auction_relayer import (
        anchor_enabled,
        get_relayer,
    )

    if not anchor_enabled():
        return
    relayer = get_relayer()
    try:
        if relayer is None:
            raise RuntimeError("relayer is not configured")
        opened = relayer.open_auction(task_id)
    except Exception as err:
        with fabric.lock:
            fabric.tasks.pop(task_id, None)
        raise RuntimeError(f"onchain auction open failed: {err}")
    with fabric.lock:
        task = fabric.tasks.get(task_id)
        if task is not None:
            task["auction_id"] = opened["auction_id"]
            task["onchain_open_tx"] = opened["tx_hash"]


def _reset_ghost_settlement_reputation(fabric, ghosts) -> int:
    """Zero ghosted wallets' settlement-ledger reputation (ghost penalty).

    The agent-registry reset (``_apply_reputation(agent, 0.0)``) covers
    earned-reputation; this covers the settlements-count ledger behind the
    priority flag, keyed on the ghost's *verified* wallet. Never raises —
    accounting must never brick auction close. Returns rows removed.
    """
    removed_total = 0
    try:
        from sincor2.a2a_integration import _reputation_ledger
    except Exception as err:
        logger.warning("ghost settlement reputation reset unavailable: %s", err)
        return 0
    try:
        with fabric.lock:
            for agent_id in ghosts:
                agent = fabric.agents.get(agent_id)
                wallet = agent.get("wallet") if agent else None
                if wallet:
                    removed = _reputation_ledger.reset(
                        "wallet:" + str(wallet).lower()
                    )
                    removed_total += removed
                    logger.info(
                        "ghost settlement reputation reset  agent=%s wallet=%s removed=%d",
                        agent_id, wallet, removed,
                    )
    except Exception as err:  # never brick auction close on accounting
        logger.warning("ghost settlement reputation reset failed: %s", err)
    return removed_total


def _open_escrows_locked(fabric: Any, agent_id: str) -> List[Dict[str, Any]]:
    """The agent's open winning escrows.  Caller must hold fabric.lock.

    A task counts when the agent is the assigned winner, the task is in an
    open state (see _OPEN_ESCROW_STATES), and the escrow is unreleased:
    for sealed-bid tasks the winner's stake lock must still be held in the
    stake ledger (a `failed` task whose lock was slashed or released by
    adjudication drops out); legacy plaintext tasks never lock stake, so
    the assignment itself is the escrow.  Exposure is measured in WINNING
    BID AXM — the escrowed value at risk — falling back to bounty_axm when
    the winning bid is not recorded.  Pure read: never mutates fabric or
    the ledger.  (Ledger reads here are safe under fabric.lock:
    stake_ledger never takes fabric.lock, so no lock-order inversion.)
    """
    from sincor2.onchain.stake_ledger import stake_ledger
    ledger = stake_ledger()
    open_escrows: List[Dict[str, Any]] = []
    for task in fabric.tasks.values():
        if task.get("assigned_to") != agent_id:
            continue
        if task.get("state") not in _OPEN_ESCROW_STATES:
            continue
        if task.get("sealed"):
            try:
                if ledger.locked_for(agent_id, task.get("task_id")) <= 0:
                    continue
            except Exception:
                # Fail closed on ledger unreadability: count the escrow.
                pass
        amount = task.get("winning_bid_axm")
        if amount is None:
            amount = task.get("bounty_axm") or 0
        try:
            amount_f = float(amount)
        except (TypeError, ValueError):
            continue
        open_escrows.append({
            "task_id": task.get("task_id"),
            "winning_bid_axm": amount_f,
            "state": task.get("state"),
        })
    return open_escrows


def _open_exposure_locked(fabric: Any, agent_id: str) -> float:
    """Aggregate AXM over the agent's open winning escrows (fabric.lock held)."""
    return sum(e["winning_bid_axm"] for e in _open_escrows_locked(fabric, agent_id))


def open_escrow_exposure_axm(agent_id: str) -> float:
    """Public read path: the agent's current open winning-escrow exposure.

    Returns aggregate AXM (see _open_escrows_locked).  Backs the
    GET /v1/a2a/escrow-exposure/<agent_id> monitoring endpoint.
    """
    fabric = get_fabric()
    with fabric.lock:
        return _open_exposure_locked(fabric, agent_id)


def _kya_effective_score(score: Any, multiplier: Any) -> float:
    """Apply a KYA allocation multiplier without reversing bid order.

    Production bid scores can be negative, so a plain multiplication
    would move a throttled negative score toward zero and promote the
    throttled bidder. Scale the score's magnitude instead: positive
    scores are multiplied by ``m`` and negative scores are divided by
    ``m``. For every valid ``0 < m <= 1``, the result is <= the raw
    score and the transform is strictly increasing in the raw score
    (slopes ``m`` and ``1 / m`` on the two sides of zero, joined at 0).
    Invalid multipliers fail open to the raw score.
    """
    raw = float(score)
    try:
        mult = float(multiplier)
    except (TypeError, ValueError):
        return raw
    if not (0.0 < mult <= 1.0):
        return raw
    return raw * mult if raw >= 0 else raw / mult


def _kya_telemetry_adjustments(
        agent_ids: Any, fabric: Any = None) -> Dict[str, Dict[str, Any]]:
    """KYA telemetry verdicts for winner-selection ranking.

    Returns ``{agent_id: verdict}`` for the candidates that HAVE
    recorded telemetry. Marketplace candidates are resolved through
    their registered wallet — the binding enforced for bid auth — and
    looked up only in telemetry's ``wallet:`` namespace. The
    unauthenticated ``id:`` namespace is never consulted here.

    Fail-open: any telemetry failure yields {} (raw-score ranking —
    byte-for-byte the pre-wiring behaviour). Verdicts that actually
    throttle (multiplier < 1.0) are logged with their evidence so the
    adjustment is observable in ops logs as well as in the
    ``telemetry_throttle`` audit fields stamped on the task at
    assignment.
    """
    try:
        from sincor2 import kya_telemetry

        if fabric is None:
            fabric = get_fabric()
        agents = getattr(fabric, "agents", {}) or {}
        adjustments: Dict[str, Dict[str, Any]] = {}
        for agent_id in agent_ids:
            agent = agents.get(agent_id) or {}
            registered_wallet = str(agent.get("wallet") or "").strip().lower()
            if not registered_wallet:
                continue
            telemetry_key = "wallet:" + registered_wallet
            verdict = kya_telemetry.throttle_verdict(telemetry_key)
            if verdict is None:
                continue
            adjustments[agent_id] = verdict
            if verdict["allocation_multiplier"] < 1.0:
                logger.info(
                    "kya telemetry throttle: agent %s (%s) multiplier %.4f "
                    "(attempts=%d errors=%d timeouts=%d)",
                    agent_id, telemetry_key,
                    verdict["allocation_multiplier"],
                    verdict["evidence"]["attempts"],
                    verdict["evidence"]["errors"],
                    verdict["evidence"]["timeouts"],
                )
        return adjustments
    except Exception as err:  # telemetry must never brick auction close
        logger.warning("kya telemetry adjustments failed: %s", err)
        return {}


def close_auction(task_id: str) -> Optional[Dict[str, Any]]:
    expire_stale_assignments()
    fabric = get_fabric()
    ts = _now_ms()
    ghosts: List[str] = []
    losers: List[str] = []
    poster_id: Optional[str] = None
    with fabric.lock:
        task = fabric.tasks.get(task_id)
        if not task or task["state"] not in ("open", "auction"):
            return dict(task) if task else None
        poster_id = task.get("poster_id")
        ghosted = 0
        if task.get("sealed"):
            # Sealed-bid shim: the reveal deadline governs closing. Anyone may
            # trigger close once it passes (permissionless timeout, mirroring
            # the ratified instant-timeout). Only REVEALED bids are eligible;
            # unrevealed commits are dropped (ghosted).
            if ts < int(task.get("reveal_deadline") or 0):
                return dict(task)
            prefix = f"{task_id}\x00"
            ghost_records = [
                c for key, c in fabric.commits.items()
                if key.startswith(prefix) and not c.get("revealed")
            ]
            ghosted = len(ghost_records)
            ghosts = [c["agent_id"] for c in ghost_records]
        else:
            closes_at = task.get("auction_closes_at")
            if closes_at is None or ts < int(closes_at):
                return dict(task)
        cands = [b for b in fabric.bids.values()
                 if b.get("task_id") == task_id and b.get("revealed", True)]
        close_blocked = False
        # Anti-gaming re-validation at winner selection (fail closed): a
        # bid committed while eligible must not win after a cap trips
        # (consecutive-win / pair / window caps, self-bid, anonymous
        # bounty task). Each candidate is re-checked NOW; ineligible bids
        # are excluded from selection. Never bricks the close — a guard
        # failure excludes the bid rather than raising. Excluded bids are
        # simply losers (stake released by the normal loser path below);
        # if none remain eligible the auction expires with no winner.
        # (Rebased onto W-78: runs BEFORE the escrow-cap walk below, so
        # the cap walk only ever sees eligible candidates.)
        eligible_cands: List[Dict[str, Any]] = []
        excluded_bidders: List[str] = []
        for _bid in cands:
            try:
                axm_antigaming.check_bid_eligibility(
                    task, str(_bid.get("agent_id")))
            except Exception as _err:
                logger.warning("antigaming: bid %s by %s excluded at "
                               "winner selection: %s",
                               _bid.get("bid_id"), _bid.get("agent_id"),
                               _err)
                excluded_bidders.append(str(_bid.get("agent_id")))
            else:
                eligible_cands.append(_bid)
        cands = eligible_cands
        if not cands:
            task["state"] = "expired"
            task["expired_reason"] = "auction_timeout"
            if task.get("sealed"):
                task["ghosted_commits"] = ghosted
            snap = dict(task)
            tags = list(task.get("tags") or [])
            # Excluded revealed bidders are losers for stake purposes
            # (per the re-validation comment above): their locks are
            # released by the settlement block below.  Before this,
            # they were never added to losers in ANY branch, so an
            # all-excluded close orphaned every excluded lock.
            losers = list(excluded_bidders)
            # Wire-up: release the pool backing — no winner, no payout.
            # Fail-safe: never bricks the close on accounting.
            try:
                from sincor2.a2a_bounty_pool import bounty_pool
                for alloc in bounty_pool().allocations_for_task(task_id):
                    bounty_pool().release(alloc["allocation_id"])
            except Exception as err:
                logger.warning("pool release failed for expired task %s: %s",
                               task_id, err)
        else:
            # KYA telemetry throttle (recommendation #2 wiring): rank
            # on each candidate's magnitude-scaled score, using the
            # live-reliability multiplier for its registered wallet.
            # Fail-open and neutral by default — candidates with no
            # recorded telemetry (or any telemetry failure) rank on
            # their raw score exactly as before, and a throttled
            # candidate is scaled, never excluded. Magnitude scaling
            # keeps the adjustment rank-monotonic for negative as
            # well as positive production scores. Raw bid scores are
            # never rewritten; the adjustment lives only in this
            # ranking plus the audit fields stamped at assignment.
            telemetry_adj = _kya_telemetry_adjustments(
                {str(b.get("agent_id")) for b in cands}, fabric=fabric)

            def _effective_score(b: Dict[str, Any]) -> float:
                verdict = telemetry_adj.get(str(b.get("agent_id")))
                if not verdict:
                    return float(b["score"])
                return _kya_effective_score(
                    b["score"], verdict["allocation_multiplier"])

            ranked = sorted(cands, key=lambda b: (-_effective_score(b), int(b["received_at"]), b["bid_id"]))
            # Hunt-15 W-78: the concentration cap binds at WIN time, never at
            # bid commit.  Walk the ranking; the first candidate whose win
            # would keep the agent's aggregate open exposure within
            # MAX_AGENT_OPEN_ESCROW_AXM takes the auction.  Over-cap
            # candidates are skipped (they become ordinary losers).
            winner = None
            for cand in ranked:
                # Settlement accountability (Court order, 2026-12-27):
                # a sanctioned agent cannot win a task — skip it in
                # the winner walk (it remains an ordinary loser for
                # stake purposes).
                from sincor2 import agent_sanctions as _sanctions
                if _sanctions.is_sanctioned(str(cand.get("agent_id"))):
                    logger.info(
                        "sanctioned candidate %s skipped in winner "
                        "walk for task %s", cand.get("agent_id"), task_id)
                    continue
                try:
                    cand_bid_axm = float(cand.get("bid_axm") or 0)
                except (TypeError, ValueError):
                    cand_bid_axm = 0.0
                exposure = _open_exposure_locked(fabric, cand["agent_id"])
                if exposure + cand_bid_axm <= MAX_AGENT_OPEN_ESCROW_AXM:
                    winner = cand
                    break
                logger.info(
                    "w78 escrow cap: skipping candidate %s on task %s "
                    "(open exposure %.4f AXM + bid %.4f AXM > cap %.1f AXM)",
                    cand["agent_id"], task_id, exposure, cand_bid_axm,
                    MAX_AGENT_OPEN_ESCROW_AXM,
                )
            if winner is None:
                # Fail closed: every revealed bidder is over the cap.  Do NOT
                # assign — leave the task open so a later close (after
                # settlements free capacity) processes the auction normally.
                # Ghost/loser settlement is deferred to that close so each
                # is processed exactly once (see close_blocked guard below).
                task["close_blocked_reason"] = "escrow_cap"
                task["close_blocked_at"] = ts
                snap = dict(task)
                tags = list(task.get("tags") or [])
                close_blocked = True
            else:
                close_blocked = False
                # Eligible non-winners plus the anti-gaming-excluded
                # revealed bidders: all are losers for stake purposes,
                # released by the settlement block below.
                losers = [b["agent_id"] for b in cands
                          if b["agent_id"] != winner["agent_id"]]
                losers += excluded_bidders
                task.update({
                    "state": "assigned",
                    "assigned_to": winner["agent_id"],
                    "winner_score": winner["score"],
                    "winning_bid_axm": winner["bid_axm"],
                    "time_est_ms": winner.get("time_est_ms"),
                    "assigned_at": ts,
                })
                # Audit: when the winner has a telemetry verdict, stamp
                # the applied multiplier and its evidence basis onto the
                # task record (persisted by _save_tasks below). Winners
                # with no recorded telemetry get no stamp — the record
                # stays exactly as it was before this wiring.
                _winner_verdict = telemetry_adj.get(
                    str(winner["agent_id"]))
                if _winner_verdict:
                    task["telemetry_throttle"] = {
                        "agent_id": winner["agent_id"],
                        "multiplier":
                            _winner_verdict["allocation_multiplier"],
                        "status": _winner_verdict["status"],
                        "rate_limit_tier":
                            _winner_verdict["rate_limit_tier"],
                        "raw_score": winner["score"],
                        "effective_score": _effective_score(winner),
                        "evidence": {
                            "attempts":
                                _winner_verdict["evidence"]["attempts"],
                            "errors":
                                _winner_verdict["evidence"]["errors"],
                            "timeouts":
                                _winner_verdict["evidence"]["timeouts"],
                        },
                    }
                task.pop("close_blocked_reason", None)
                task.pop("close_blocked_at", None)
                if task.get("sealed"):
                    task["ghosted_commits"] = ghosted
                snap = dict(task)
                tags = list(task.get("tags") or [])
    # Stake settlement (outside the fabric lock; separate ledger).
    # Ghosting => 100 % slash of the locked stake -> poster re-auction credit.
    # Losers are released; the winner's lock stays until proof settlement.
    # W-78: when the close was blocked by the escrow cap, NOTHING is settled
    # here — the task stays open and the next close processes ghosts/losers
    # exactly once.
    if not close_blocked and (ghosts or losers):
        from sincor2.onchain.stake_ledger import stake_ledger
        ledger = stake_ledger()
        for agent_id in ghosts:
            try:
                ledger.slash_ghost(agent_id, task_id, poster_id=poster_id)
            except Exception as err:  # never brick auction close on accounting
                logger.warning("ghost slash failed for %s: %s", agent_id, err)
        for agent_id in losers:
            try:
                ledger.release(agent_id, task_id)
            except Exception as err:
                logger.warning("stake release failed for %s: %s", agent_id, err)
    # Anti-gaming rotation accounting (outside the fabric lock; never
    # bricks the close). Records the winner for the rolling win cap and
    # updates consecutive-win / pair streaks. A close with no winner
    # resets all streaks (anti-brick: caps can never deadlock the loop).
    try:
        axm_antigaming.record_auction_close(
            poster_id, snap.get("assigned_to"), task_id=task_id)
    except Exception as err:  # never brick auction close on accounting
        logger.warning("antigaming close record failed for %s: %s",
                       task_id, err)
    # Ghosting zeroes earned reputation and restores probation. This is the
    # behavior penalty for committing without revealing; it applies to every
    # detected ghost independent of ledger accounting, and never bricks
    # the close. The wallet+card behind each ghost is tombstoned so a rebirth
    # under a new agent_id is flagged as a probable whitewash. Shared with
    # expire_stale_assignments() so plaintext no-shows cost exactly the same.
    # (Deferred with the rest of settlement when the close was cap-blocked.)
    if not close_blocked and ghosts:
        for agent_id in ghosts:
            _apply_no_show_penalty(fabric, agent_id)
        # Zero the ghost wallet's settlement-ledger reputation as well, so a
        # ghost cannot keep the priority flag earned under its verified wallet
        # (the agent registry reset inside _apply_no_show_penalty only covers
        # earned-reputation). Never bricks the close on accounting.
        _reset_ghost_settlement_reputation(fabric, ghosts)
    if snap["state"] == "assigned":
        fabric.publish("task.assigned", tags, {"task_id": task_id, "assigned_agent": snap["assigned_to"], "bid_axm": snap["winning_bid_axm"]})
        if snap.get("auction_id"):
            _fund_onchain_escrow(fabric, task_id)
    _save_tasks(fabric)
    return snap


def _apply_no_show_penalty(fabric: Any, agent_id: str) -> Dict[str, Any]:
    """Apply the ghost penalty to an agent that no-showed on an assignment.

    Red-team 2026-10-08: a plaintext execution_timeout used to be
    penalty-free while sealed-commit ghosts lost reputation and got
    tombstoned. Both are now the same event — reputation reset to 0.0
    (probation restored) and the wallet tombstoned via KYA so a rebirth
    under a new agent_id is flagged as a probable whitewash. Never raises:
    penalty accounting must not brick the caller.

    Returns the penalty outcome dict (published on the task.expired event
    and recorded on the task for audit).
    """
    outcome: Dict[str, Any] = {
        "agent_id": agent_id,
        "reputation_reset": False,
        "wallet_tombstoned": False,
    }
    agent_wallet = ""
    try:
        with fabric.lock:
            agent = fabric.agents.get(agent_id)
            if agent is not None:
                agent_wallet = str(agent.get("wallet") or "")
                _apply_reputation(agent, 0.0)
                outcome["reputation_reset"] = True
        _save_agents(fabric)
    except Exception as err:
        logger.warning("ghost reputation reset failed for %s: %s", agent_id, err)
    try:
        from sincor2 import kya_registry

        tomb = kya_registry.flag_ghost(agent_id)
        if tomb is not None:
            outcome["wallet_tombstoned"] = True
        elif agent_wallet:
            # No KYA record existed for this agent (the listing hook may have
            # been skipped); write the tombstone directly from the registered
            # wallet so the shed is still visible rather than free.
            kya_registry._write_tombstone(agent_wallet, agent_id, "", "ghosting")
            outcome["wallet_tombstoned"] = True
    except Exception as err:
        logger.warning("ghost KYA flag failed for %s: %s", agent_id, err)
    return outcome


def _fund_onchain_escrow(fabric: Any, task_id: str) -> None:
    """Poster step: select the onchain Vickrey winner and fund the escrow.

    No-op unless AUCTION_ONCHAIN_FUND=1.  Fail-LOUD, never brick: the Python
    assignment stands regardless; the outcome is recorded on the task for
    operator retry.  When nobody bid onchain (the normal case while the
    Python API is the primary path) this is a graceful no-op marked
    ``python_only``.
    """
    from sincor2.onchain.auction_relayer import fund_enabled, get_relayer

    if not fund_enabled():
        return
    relayer = get_relayer()
    outcome = "failed"
    try:
        if relayer is None:
            raise RuntimeError("relayer is not configured")
        vickrey = relayer.read_vickrey(task_id)
        if vickrey is None:
            outcome = "python_only"  # no onchain reveals; nothing to fund
        else:
            _winner, price_wei = vickrey
            tx_hash = relayer.select_winner_and_fund(task_id, price_wei)
            outcome = tx_hash
    except Exception as err:
        logger.error("onchain escrow funding failed for task %s: %s",
                     task_id, err)
    with fabric.lock:
        task = fabric.tasks.get(task_id)
        if task is not None:
            task["onchain_funding"] = outcome


# ---------------------------------------------------------------------------
# Reconciliation sweep throttle (perf fix, 2026-12-22)
#
# expire_stale_assignments() runs on EVERY board read (GET /v1/a2a/tasks)
# and every agent heartbeat, and its tail unconditionally ran both
# full-ledger reconciliation sweeps. Each sweep re-reads and JSON-parses
# the entire persisted board file and re-sorts/copies the entire pool
# allocation ledger (~35k allocations in production), so a single page
# read cost seconds of ledger-proportional work — measured locally at
# production scale (35k tasks / 35k allocations / 20 MB board file):
# 1.28 s per GET, 95% of it inside the two reconciliations, and on the
# single-worker production server concurrent pollers queue behind each
# other's sweeps (observed ~52 s per page of 100 on 2026-12-21).
#
# The sweeps are stranded-accounting janitors: they only need to run
# periodically, not per request. They are therefore throttled to at
# most one run per SINCOR_RECONCILE_MIN_INTERVAL_S (default 60 s)
# across the process; the cheap fabric-local assignment expiry above
# the sweeps still runs on every call. A stranded allocation now waits
# at most one interval longer — the same bound the sweep's own cadence
# (heartbeats + board reads) already implied in practice.
_RECONCILE_LAST_RUN_ATTR = "_reconcile_last_run_mono"
_RECONCILE_CLAIM_LOCK = threading.Lock()


def _reconcile_min_interval_s() -> float:
    try:
        return max(0.0, float(
            os.environ.get("SINCOR_RECONCILE_MIN_INTERVAL_S", "60")))
    except (TypeError, ValueError):
        return 60.0


def _claim_reconcile_slot(fabric: Any = None) -> bool:
    """Atomically claim the reconciliation slot for this interval.

    Returns True at most once per interval (interval 0 = always);
    concurrent callers in the same interval get False and skip the
    sweeps. The claim is taken BEFORE the sweeps run so a slow sweep
    never lets a second one start behind it. The last-run stamp lives
    on the fabric instance (same scoping as the board snapshot cache):
    reset_fabric() and process restarts start a fresh throttle.
    """
    fabric = fabric if fabric is not None else get_fabric()
    interval = _reconcile_min_interval_s()
    now = time.monotonic()
    with _RECONCILE_CLAIM_LOCK:
        last = float(getattr(fabric, _RECONCILE_LAST_RUN_ATTR, 0.0) or 0.0)
        if interval > 0 and (now - last) < interval:
            return False
        setattr(fabric, _RECONCILE_LAST_RUN_ATTR, now)
        return True


def _reset_reconcile_throttle(fabric: Any = None) -> None:
    """Test isolation hook: forget the last reconciliation run."""
    fabric = fabric if fabric is not None else get_fabric()
    with _RECONCILE_CLAIM_LOCK:
        setattr(fabric, _RECONCILE_LAST_RUN_ATTR, 0.0)


def expire_stale_assignments() -> List[Dict[str, Any]]:
    """Auto-cancel assigned tasks whose execution window has elapsed.

    A no-show is ghosting: the assigned agent takes the SAME penalty as a
    sealed-commit ghost — reputation reset to 0.0 (probation restored) and
    the wallet tombstoned — and the penalty is recorded on the task and
    published on the task.expired event.
    """
    fabric = get_fabric()
    ts = _now_ms()
    expired: List[Dict[str, Any]] = []
    with fabric.lock:
        for task in fabric.tasks.values():
            if task.get("state") != "assigned":
                continue
            assigned_at = int(task.get("assigned_at") or 0)
            estimate = int(task.get("time_est_ms") or 0)
            deadline = assignment_deadline_ms(assigned_at, estimate)
            if assigned_at and ts > deadline:
                task["state"] = "expired"
                task["expired_reason"] = "execution_timeout"
                task["expired_at"] = ts
                expired.append(dict(task))
    for snap in expired:
        ghost_agent = snap.get("assigned_to")
        # Ghost slash wiring (Stream B): a winner that never performs is
        # slashed under the EXISTING stake_ledger ghost rule — 100 % of the
        # locked stake via the protocol path (no adjudicator needed, same
        # as a commit-without-reveal ghost). This codebase already treats a
        # no-show as ghosting (see _apply_no_show_penalty); no new slash
        # economics are invented here. Never bricks expiry on accounting.
        ghost_slash: Dict[str, Any] = {}
        if ghost_agent:
            try:
                from sincor2.onchain.stake_ledger import stake_ledger
                ghost_slash = stake_ledger().slash_ghost(
                    ghost_agent, snap["task_id"],
                    poster_id=snap.get("poster_id"))
            except Exception as err:
                logger.warning("ghost stake slash failed for %s: %s",
                               ghost_agent, err)
        snap["ghost_slash"] = ghost_slash
        penalty = (
            _apply_no_show_penalty(fabric, ghost_agent)
            if ghost_agent
            else {"agent_id": None, "reputation_reset": False,
                  "wallet_tombstoned": False}
        )
        snap["ghost_penalty"] = penalty
        # Pool backing: a ghosted assignment never pays out, so the
        # task's bounty allocation returns to available (allocated ->
        # released). Without this, ghosted allocations sit "allocated"
        # forever and the pool drains monotonically. Never bricks
        # expiry on accounting.
        try:
            from sincor2.a2a_bounty_pool import bounty_pool
            pool = bounty_pool()
            for alloc in pool.allocations_for_task(snap["task_id"]):
                pool.release(alloc["allocation_id"])
        except Exception as err:
            logger.warning("pool release failed for ghosted task %s: %s",
                           snap["task_id"], err)
        with fabric.lock:
            task = fabric.tasks.get(snap["task_id"])
            if task is not None:
                task["ghost_penalty"] = penalty
        fabric.publish(
            "task.expired",
            list(snap.get("tags") or []),
            {"task_id": snap["task_id"], "reason": "execution_timeout",
             "ghost_penalty": penalty},
        )
    if expired:
        _save_tasks(fabric)
        _invalidate_tasks_snapshot(fabric)
    # Pool allocation reconciliation: the inline release/spend calls
    # in this lifecycle (here, close_auction, submit_proof, the sybil
    # hold paths, admin delete) are fail-safe — a swallowed failure or
    # a restart between the task-state save and the pool save strands
    # the allocation in "allocated" forever and available_axm stays
    # understated.  Sweep for stranded allocations on this function's
    # existing cadence (it already runs on agent heartbeats and board
    # reads), throttled by _claim_reconcile_slot (see the perf note
    # above expire_stale_assignments): the sweeps are full-ledger
    # scans and must not run per board read.  Fail-safe like
    # everything else here: never bricks expiry on accounting.
    if _claim_reconcile_slot(fabric):
        try:
            from sincor2.a2a_pool_reconciliation import reconcile_allocations
            reconcile_allocations(apply=True)
        except Exception as err:
            logger.warning("pool allocation reconciliation failed: %s", err)
        # Stake-lock reconciliation: the same stranded-accounting failure
        # mode as the pool sweep above, one ledger over.  Every stake
        # release is driven by a live task record, so a swallowed release
        # failure — or a task record that leaves the store entirely —
        # orphans the lock forever (sincor-liveness-02: 89.726 of 90 AXM
        # locked against tasks that no longer exist).  Sweep the ledger's
        # lock map against the task fabric on this function's existing
        # cadence; the sweep's exclusion set (assigned-awaiting-proof,
        # sybil-held, disputed) is never released.  Fail-safe like
        # everything else here: never bricks expiry on accounting.
        try:
            from sincor2.a2a_stake_reconciliation import reconcile_stake_locks
            reconcile_stake_locks(apply=True)
        except Exception as err:
            logger.warning("stake lock reconciliation failed: %s", err)
    return expired


def place_bid(task_id: str, agent_id: str, bid_axm: float, time_est_sec: int) -> Dict[str, Any]:
    """Legacy plaintext bid path.

    DEPRECATED in favor of the sealed-bid commit/reveal flow
    (``POST /v1/a2a/bids/commit`` + ``POST /v1/a2a/bids/reveal``). Kept
    working for pre-shim clients: a plaintext bid is treated as an
    immediately-revealed bid. Rejected for sealed tasks.

    The HTTP route authenticates the caller with the same W-77 bidder
    auth as commit/reveal (VENOM V30): this function is only reached
    after the caller has proven control of ``agent_id`` (registered-
    wallet signature or the operator heartbeat token). Direct in-process
    callers are trusted callers by construction.
    """
    if bid_axm <= 0 or time_est_sec <= 0:
        raise ValueError("bid_axm and estimated_seconds must be positive")
    fabric = get_fabric()
    ts = _now_ms()
    refresh_stale_listings()
    close_auction(task_id)
    with fabric.lock:
        task = fabric.tasks.get(task_id)
        if not task:
            raise KeyError("unknown task")
        if task["state"] not in ("open", "auction"):
            raise RuntimeError("auction closed")
        if task.get("sealed"):
            raise RuntimeError("sealed auction: use commit/reveal, not plaintext bids")
        agent = fabric.agents.get(agent_id)
        if not agent:
            raise KeyError("unknown agent")
        if ts - int(agent.get("last_heartbeat") or 0) > HEARTBEAT_TTL_S * 1000:
            raise PermissionError("agent heartbeat expired")
        if not (set(agent.get("capability_tags") or []) & set(task.get("tags") or [])):
            raise PermissionError("capability mismatch")
        if task.get("requires_merit") and float(agent.get("reputation") or 0) < 0.15:
            raise PermissionError("merit required")
        # Anti-gaming gate (fail closed): self-bid, participation windows,
        # consecutive-win and pair rotation caps. Raises PermissionError.
        axm_antigaming.check_bid_eligibility(task, agent_id)
        score = calculate_bid_score(float(bid_axm), int(time_est_sec), float(agent.get("reputation") or 0))
        bid_id = "bid_" + uuid.uuid4().hex[:10]
        bid = {
            "bid_id": bid_id,
            "task_id": task_id,
            "agent_id": agent_id,
            "bid_axm": float(bid_axm),
            "estimated_seconds": int(time_est_sec),
            "time_est_ms": int(time_est_sec) * 1000,
            "reputation": float(agent.get("reputation") or 0),
            "score": score,
            "received_at": ts,
            # Legacy plaintext bids count as immediately revealed so the
            # sealed-bid close path (revealed-only) stays backward compatible.
            "revealed": True,
            "via": "legacy-plaintext",
        }
        fabric.bids[bid_id] = bid
        # The bid is stored: consume participation quota now. Never raises.
        axm_antigaming.record_bid_entry(agent_id, task_id)
        task["state"] = "auction"
        start = task.get("auction_closes_at") is None
        if start:
            task["auction_closes_at"] = ts + AUCTION_WINDOW_MS
        snap = dict(bid)
        tags = list(task.get("tags") or [])
    fabric.publish("bid.received", tags, snap)
    _save_tasks(fabric)
    if start:
        timer = threading.Timer(AUCTION_WINDOW_MS / 1000.0, lambda: close_auction(task_id))
        timer.daemon = True
        timer.start()
    return snap


def commit_bid(task_id: str, agent_id: str, commitment: Any) -> Dict[str, Any]:
    """Publish a sealed-bid commitment (commit phase).

    Mirrors ``CommitRevealAuction.commit``: one commitment per (task, agent),
    rejected after the commit deadline. The commitment is opaque to the
    platform until reveal — the bid price stays hidden.
    """
    commitment_bytes = _parse_bytes32_hex(commitment, "commitment")
    if commitment_bytes == bytes(32):
        raise ValueError("commitment must not be zero")
    fabric = get_fabric()
    ts = _now_ms()
    # Re-anchor zero-commit sealed listings first: a commit arriving after a
    # stale window must refresh the listing, not kill it via close_auction.
    refresh_stale_listings()
    close_auction(task_id)
    with fabric.lock:
        task = fabric.tasks.get(task_id)
        if not task:
            raise KeyError("unknown task")
        if not task.get("sealed"):
            raise RuntimeError("task is not a sealed auction")
        if task["state"] not in ("open", "auction"):
            raise RuntimeError("auction closed")
        commit_deadline = task.get("commit_deadline")
        if commit_deadline is not None and ts > int(commit_deadline):
            raise PermissionError("commit window closed")
        _sealed_agent_checks(fabric, task, agent_id)
        key = _commit_key(task_id, agent_id)
        if key in fabric.commits:
            # Idempotent retry: already committed — return the existing
            # record WITHOUT re-locking stake. lock_for_commit is additive,
            # so a headerless retry must not lock twice (VERIFIED-2: a
            # double-lock would let a later ghost-slash take 100% of the
            # doubled amount).
            return dict(fabric.commits[key])
        # Anti-gaming gate (fail closed): self-bid, participation windows,
        # consecutive-win and pair rotation caps. Runs BEFORE the stake
        # lock so a rejected bid never touches stake accounting.
        axm_antigaming.check_bid_eligibility(task, agent_id)
        # Stake enforcement (ratified minStakeBps=5000): the bid value is
        # still sealed, so the commit locks stake against the public bounty.
        # Insufficient stake => the commit itself is rejected.
        from sincor2.onchain.stake_ledger import stake_ledger, InsufficientStake
        bounty_wei = int(round(float(task.get("bounty_axm") or 0) * 1e18))
        try:
            stake_ledger().lock_for_commit(agent_id, task_id, bounty_wei)
        except InsufficientStake as err:
            raise PermissionError(str(err))
        record = {
            "task_id": task_id,
            "agent_id": agent_id,
            "commitment": "0x" + commitment_bytes.hex(),
            "committed_at": ts,
            "revealed": False,
            "revealed_at": None,
            "price_wei": None,
        }
        fabric.commits[key] = record
        # The commit is stored: consume participation quota now. Never
        # raises. (Idempotent retries return above without re-recording.)
        axm_antigaming.record_bid_entry(agent_id, task_id)
        task["state"] = "auction"
        snap = dict(record)
        tags = list(task.get("tags") or [])
    fabric.publish("bid.committed", tags, {"task_id": task_id, "agent_id": agent_id})
    _save_tasks(fabric)
    return snap


# Neutral default when a reveal omits estimated_seconds. The time estimate is
# NOT part of the sealed commitment (the contract binds price only), so it is
# just a scheduling hint; the default is deliberately uncompetitive to
# incentivize bidders to state their real estimate.
DEFAULT_REVEAL_TIME_EST_SEC = 3600


def reveal_bid(task_id: str, agent_id: str, bid_axm: float, nonce: Any,
               time_est_sec: int = DEFAULT_REVEAL_TIME_EST_SEC) -> Dict[str, Any]:
    """Reveal a sealed bid (reveal phase).

    Mirrors ``CommitRevealAuction.reveal``: recomputes the commitment from
    (price_wei, salt, agent_id) with a constant-time comparison, enforces the
    reveal window, and rejects double-reveals. A valid reveal materializes a
    normal bid record (``revealed=True``) eligible for ``close_auction``.
    """
    bid_axm = float(bid_axm)
    if bid_axm <= 0:
        raise ValueError("bid_axm must be positive")
    if int(time_est_sec) <= 0:
        raise ValueError("estimated_seconds must be positive")
    salt = _parse_bytes32_hex(nonce, "nonce")
    price_wei = int(round(bid_axm * 1e18))
    if price_wei > UINT96_MAX:
        # Mirror the contract's PriceTooLarge guard: the on-chain selection
        # downcasts to uint96, so an unrepresentable price must be rejected
        # at reveal, not discovered at selection time.
        raise ValueError("price exceeds uint96 max")
    fabric = get_fabric()
    ts = _now_ms()
    with fabric.lock:
        task = fabric.tasks.get(task_id)
        if not task:
            raise KeyError("unknown task")
        if not task.get("sealed"):
            raise RuntimeError("task is not a sealed auction")
        key = _commit_key(task_id, agent_id)
        commit = fabric.commits.get(key)
        if not commit:
            raise KeyError("unknown commitment: commit first")
        if commit.get("revealed"):
            raise RuntimeError("already revealed")
        # Window is checked before task state so a late reveal reports the
        # specific "reveal window closed" error rather than generic
        # "auction closed".
        commit_deadline = task.get("commit_deadline")
        reveal_deadline = task.get("reveal_deadline")
        if commit_deadline is not None and reveal_deadline is not None:
            if ts <= int(commit_deadline):
                raise PermissionError("reveal window not open yet")
            if ts > int(reveal_deadline):
                raise PermissionError("reveal window closed")
        if task["state"] not in ("open", "auction"):
            raise RuntimeError("auction closed")
        # Defense in depth: the commit was already gated, but a reveal must
        # never materialize a self-bid even if the commit path is bypassed.
        axm_antigaming.check_self_bid(task, agent_id)
        expected = sealed_commitment(price_wei, salt, agent_id)
        if not _hmac.compare_digest(expected, bytes.fromhex(commit["commitment"][2:])):
            raise ValueError("commitment mismatch: wrong bid_axm or nonce")
        # Stake top-up: the true bid value is now known.  If bid*50 % exceeds
        # the bounty-based lock, the bidder must cover the difference or the
        # reveal is rejected.
        from sincor2.onchain.stake_ledger import stake_ledger, InsufficientStake
        try:
            stake_ledger().top_up_for_reveal(agent_id, task_id, price_wei)
        except InsufficientStake as err:
            raise PermissionError(str(err))
        agent = _sealed_agent_checks(fabric, task, agent_id)
        score = calculate_bid_score(bid_axm, int(time_est_sec), float(agent.get("reputation") or 0))
        bid_id = "bid_" + uuid.uuid4().hex[:10]
        bid = {
            "bid_id": bid_id,
            "task_id": task_id,
            "agent_id": agent_id,
            "bid_axm": bid_axm,
            "price_wei": price_wei,
            "estimated_seconds": int(time_est_sec),
            "time_est_ms": int(time_est_sec) * 1000,
            "reputation": float(agent.get("reputation") or 0),
            "score": score,
            # Ties break to the earliest COMMIT (not the earliest reveal),
            # mirroring the ratified Vickrey tiebreak.
            "received_at": int(commit["committed_at"]),
            "revealed": True,
            "via": "commit-reveal",
        }
        fabric.bids[bid_id] = bid
        commit["revealed"] = True
        commit["revealed_at"] = ts
        commit["price_wei"] = price_wei
        snap = dict(bid)
        tags = list(task.get("tags") or [])
    fabric.publish("bid.revealed", tags, {"task_id": task_id, "agent_id": agent_id, "bid_id": bid_id})
    _save_tasks(fabric)
    return snap


# Sentinel distinguishing "no deliverable argument passed" from an
# explicitly-passed falsy deliverable (e.g. empty dict), which still
# binds and hashes.
_UNSET: Any = object()


def submit_proof(task_id: str, agent_id: str, receipt_hash: str,
                 *,
                 deliverable: Any = _UNSET,
                 evidence: Optional[Dict[str, Any]] = None,
                 deliverable_uri: str = "",
                 content_binding_sig: str = "") -> Dict[str, Any]:
    """Winner's proof of completion; stages the payout and settles the task.

    Receipt-content binding (dev-watch item 77): a receipt proves money
    moved, never that the deliverable has content.  Bind the deliverable
    with one of:

    * ``deliverable`` -- raw deliverable content (any JSON-safe value,
      str, or bytes); the content hash is computed from it, so the
      caller cannot claim a hash that mismatches the bytes;
    * ``evidence`` -- a pre-built evidence mapping with
      ``payment_receipt_hash``, ``deliverable_hash``, ``deliverable_uri``
      and optional ``content_binding_sig``.  If both forms are given,
      ``deliverable`` wins (the server computes the hash itself, so a
      claimed hash can never drift from the content).

    Either form is validated by :func:`validate_dispute_evidence`,
    which FAILS CLOSED: evidence carrying a payment receipt but no
    deliverable binding is rejected, and a tampered deliverable fails
    hash verification.  The bound evidence is stored on the proof and
    the task so the adjudicator can retrieve the deliverable and
    recompute the hash when a quality dispute is filed.

    Payout gate (audit fix 3d, 2026-11-29): a payout stages ONLY with
    a verification record. Content-bound evidence is verified
    deterministically inline (schema validation, receipt binding,
    deliverable-hash recompute, content-binding signature) and the
    record is written to :mod:`sincor2.proof_verification` BEFORE the
    payout stages. ``receipt_hash`` alone — a format-valid dummy hash
    proves nothing — no longer settles: the proof is accepted but the
    payout is HELD (same hold/release machinery as a sybil hold, kind
    ``proof_verification``) until an adjudicator/admin releases it,
    which writes an ``adjudicator_signoff`` verification record. The
    single-key dispute flow remains as escalation, no longer the only
    gate.

    Settlement deliverable gate (Court order, 2026-12-27): content-bound
    evidence additionally requires the deliverable content itself to be
    persisted in :mod:`sincor2.deliverable_store`, with the stored bytes
    recomputing to the bound deliverable hash, before anything stages.
    Raw content is persisted at proof time; pre-built evidence must
    reference already-persisted content.  A deliverable that is an
    internal bookkeeping record (the activity engine's settlement
    record) is refused: the settlement's own paperwork is not the
    task's work product.  "Settled" therefore now guarantees a real,
    retrievable deliverable whose hash matches the record.

    Settlement accountability protocols (Court order, 2026-12-27,
    second half of the same order): sanctioned agents (winner or
    poster) are refused; agent-class mandate rules are enforced
    (activity-engine tasks never settle, liveness agents win only
    liveness tasks); a winner with a negative score cannot settle;
    the content-binding signature is mandatory and task-bound (the
    winner signs the deliverable hash + task id, verified against its
    registered wallet); and a standing 1-in-N sample of settlements
    is flagged into the deep-audit queue
    (:mod:`sincor2.settlement_audit`).
    """
    receipt_hash = str(receipt_hash or "").strip()
    if not receipt_hash.startswith("0x") or len(receipt_hash) < 10:
        raise ValueError("receipt_hash must be 0x-prefixed")
    bound: Optional[DisputeEvidence] = None
    if deliverable is not _UNSET:
        bound = build_evidence(
            receipt_hash, deliverable, deliverable_uri,
            content_binding_sig=content_binding_sig)
    elif evidence is not None:
        bound = validate_dispute_evidence(evidence)
        if bound.payment_receipt_hash != receipt_hash:
            raise ValueError(
                "evidence payment_receipt_hash does not match receipt_hash")
    # Settlement deliverable gate (Court order, 2026-12-27, after the
    # settlement-work audit found all 4,573 board settlements bound to
    # the activity engine's own bookkeeping record, content never
    # persisted): a hash alone no longer settles.  Content-bound
    # evidence must have its deliverable content persisted in the
    # deliverable store, with the stored bytes recomputing to the bound
    # hash — raw content is persisted here; pre-built evidence must
    # reference content already in the store.  A deliverable that is
    # itself an internal bookkeeping record (e.g. an
    # ``activity-engine-settlement`` record) is refused outright: the
    # settlement's own paperwork is not the task's work product.
    # Bare receipts (bound is None) are untouched — they already never
    # settle, only hold for adjudicator sign-off.
    if bound is not None:
        from sincor2.deliverable_store import (
            persist_deliverable, require_persisted_deliverable)
        if deliverable is not _UNSET:
            persist_deliverable(
                deliverable, expected_hash=bound.deliverable_hash)
        else:
            require_persisted_deliverable(bound.deliverable_hash)
    # Settlement accountability gate (Court order, 2026-12-27, after
    # the audit proved the Dec 23-27 settlements were the activity
    # engine's own bookkeeping): the winner-side checks that need no
    # task record run BEFORE any state is touched — a sanctioned
    # winner is refused outright, and an activity-engine identity can
    # never settle a work task.  The task-bound checks (poster
    # sanction/class, winner class vs task, negative score, mandatory
    # task-bound content signature) run under the fabric lock below.
    from sincor2 import agent_sanctions as _sanctions
    if _sanctions.is_sanctioned(agent_id):
        raise PermissionError(
            "settlement refused: agent %s is sanctioned (suspended "
            "from the marketplace settlement path; reinstatement is "
            "Court's action only)" % agent_id)
    if _sanctions.agent_class(agent_id) == "activity-engine":
        raise PermissionError(
            "settlement refused: activity-engine agents cannot "
            "settle work tasks (mandate, Court order 2026-12-27)")
    fabric = get_fabric()
    # Anti-sybil payout gate (2026-10-08, W-81 rework): a shared-wallet
    # cluster of >= 3 identities, any tombstoned cluster member, or a
    # newborn burst paid by a newborn poster blocks the payout entirely
    # (fail closed) — checked BEFORE any state is mutated. A newborn
    # burst winning a platform-posted (or poster-unknown) task is HELD
    # for manual review instead of staged. Smaller clusters and
    # established-poster ring shapes are flagged on the staged receipt
    # below (audit telemetry, not a control).
    from sincor2.sybil_defense import quarantine_check
    qcheck = quarantine_check(agent_id, task_id=task_id)
    if qcheck["quarantined"]:
        raise PermissionError("payout quarantined: %s" % qcheck["reason"])
    if qcheck.get("held"):
        return _hold_payout_for_review(
            task_id=task_id, agent_id=agent_id, receipt_hash=receipt_hash,
            bound=bound, qcheck=qcheck)
    if bound is None:
        # Audit fix 3d: no deterministic validator can run on a bare
        # receipt — a properly formatted dummy hash must never stage a
        # payout. Accept the proof, hold the payout for adjudicator
        # sign-off (the release writes the verification record).
        return _hold_payout_for_verification(
            task_id=task_id, agent_id=agent_id,
            receipt_hash=receipt_hash, qcheck=qcheck)
    close_auction(task_id)
    ts = _now_ms()
    with fabric.lock:
        task = fabric.tasks.get(task_id)
        if not task:
            raise KeyError("unknown task")
        if task.get("state") != "assigned":
            raise RuntimeError("task is not assigned")
        if task.get("assigned_to") != agent_id:
            raise PermissionError("only the assigned agent may submit proof")
        agent = fabric.agents.get(agent_id) or {}
        amount = float(task.get("winning_bid_axm") or task.get("bounty_axm") or 0)
        wallet = str(agent.get("wallet") or agent_id)
        # Settlement accountability gate, task-bound half (Court
        # order, 2026-12-27).  Every check fails closed, before any
        # state mutates:
        # * a sanctioned poster cannot have a task settled, and a
        #   sanctioned winner cannot be paid (re-checked under the
        #   lock; the pre-lock check above is the fast path);
        # * mandate by agent class: activity-engine posters' tasks
        #   never settle, and liveness agents may win only liveness
        #   tasks — never work tasks;
        # * a winner whose score is negative (the winning bid's
        #   recorded score, or a negative reputation) cannot settle;
        # * the content-binding signature is MANDATORY and task-bound:
        #   the winner must have signed the deliverable hash + this
        #   task's id with the key behind its registered wallet.
        poster_id = str(task.get("poster_id") or "")
        if _sanctions.is_sanctioned(agent_id):
            raise PermissionError(
                "settlement refused: agent %s is sanctioned" % agent_id)
        if poster_id and _sanctions.is_sanctioned(poster_id):
            raise PermissionError(
                "settlement refused: poster %s is sanctioned" % poster_id)
        if _sanctions.agent_class(poster_id) == "activity-engine":
            raise PermissionError(
                "settlement refused: tasks posted by the activity "
                "engine cannot settle (mandate, Court order 2026-12-27)")
        if (_sanctions.agent_class(agent_id) == "liveness"
                and not _sanctions.is_liveness_task(task)):
            raise PermissionError(
                "settlement refused: liveness agents are restricted "
                "to liveness proofs and cannot win work tasks "
                "(mandate, Court order 2026-12-27)")
        _winner_score = task.get("winner_score")
        if (isinstance(_winner_score, (int, float))
                and not isinstance(_winner_score, bool)
                and float(_winner_score) < 0):
            raise PermissionError(
                "settlement refused: winner score is negative "
                "(%s); negative-score winners cannot settle"
                % _winner_score)
        try:
            _reputation = float(agent.get("reputation") or 0)
        except (TypeError, ValueError):
            _reputation = 0.0
        if _reputation < 0:
            raise PermissionError(
                "settlement refused: winner reputation is negative "
                "(%s); negative-score winners cannot settle"
                % _reputation)
        if bound is not None:
            # Mandatory, task-bound, fail closed (missing sig, missing
            # registered wallet, or signer mismatch all refuse).
            verify_content_binding_sig_bound(bound, wallet, task_id)
        proof_id = "prf_" + uuid.uuid4().hex[:10]
        task["state"] = "proof_submitted"
        task["proof_id"] = proof_id
        tags = list(task.get("tags") or [])
    # Audit fix 3d: deterministic verification, recorded BEFORE the
    # payout stages. The evidence was validated fail-closed above
    # (schema + receipt binding); when raw deliverable content was
    # supplied, its hash is recomputed here against the bound evidence;
    # a content-binding signature was verified under the lock above.
    from sincor2.proof_verification import (
        METHOD_DETERMINISTIC_EVIDENCE, record_verification)
    _checks = ["evidence_schema_valid", "receipt_hash_bound",
               "deliverable_persisted"]
    if deliverable is not _UNSET:
        verify_deliverable_content(deliverable, bound.deliverable_hash)
        _checks.append("deliverable_hash_recomputed")
    if bound.content_binding_sig:
        _checks.append("content_binding_sig_verified")
    verification = record_verification(
        task_id, agent_id, method=METHOD_DETERMINISTIC_EVIDENCE,
        passed=True, checks=_checks,
        details={
            "deliverable_hash": bound.deliverable_hash,
            "deliverable_uri": bound.deliverable_uri,
            "receipt_hash": receipt_hash,
        })
    receipt = stage_payout(agent_id=agent_id, wallet=wallet, amount_axm=amount, task_id=task_id, receipt_hash=receipt_hash)
    # Honest payout surface: only a real broadcast earns "paid"/payout_tx.
    payout = payout_broadcast_status(receipt)
    # Funding-graph linkage: a shared-wallet cluster (>1 identity on the
    # payout wallet) is flagged on the payout record itself. Clusters at
    # quarantine size never reach here — they were blocked above.
    if qcheck["flagged"]:
        receipt["sybil"] = {
            "flagged": True,
            "wallet": qcheck["wallet"],
            "cluster_size": qcheck["cluster_size"],
            "cluster": qcheck["cluster"],
        }
        ring = qcheck.get("ring") or {}
        if ring.get("ring_shaped"):
            receipt["sybil"]["ring"] = {
                "cohort_size": ring["cohort_size"],
                "cohort": ring["cohort"],
                "winner_low_reputation": ring["winner_low_reputation"],
                "poster_id": ring["poster_id"],
                "poster_origin": ring["poster_origin"],
                "poster_low_reputation": ring["poster_low_reputation"],
                # Audit telemetry only: an established poster paying a
                # newborn burst is legitimate shape. Held/quarantined
                # verdicts never reach this line.
                "note": "flag only — not a control",
            }
    with fabric.lock:
        task = fabric.tasks.get(task_id) or {}
        task["state"] = "settled" if receipt.get("ok") else "failed"
        task["payout_axm"] = amount
        if payout["broadcasted"]:
            task["payout_tx"] = payout["tx_hash"]
            task.pop("payout_staged_digest", None)
        else:
            # Claim-honesty: a staged digest is not a tx hash — never store
            # it under the tx-shaped "payout_tx" field name.
            task.pop("payout_tx", None)
            if payout["staged_digest"]:
                task["payout_staged_digest"] = payout["staged_digest"]
            else:
                task.pop("payout_staged_digest", None)
        task["settled_at"] = ts
        if receipt.get("ok") and fabric.agents.get(agent_id):
            ag = fabric.agents[agent_id]
            _apply_reputation(ag, float(ag.get("reputation") or 0) + 0.2)
        proof = {
            "proof_id": proof_id,
            "task_id": task_id,
            "agent_id": agent_id,
            "receipt_hash": receipt_hash,
            "status": payout["proof_status"],
            "http_status": 202,
            "submitted_at": ts,
            "settled_at": ts,
            "payout": receipt,
            # Receipt-content binding (item 77): None when the winner
            # submitted a bare receipt; the adjudicator then has no
            # deliverable to recompute against.
            "content_bound": bound is not None,
            "evidence": evidence_to_dict(bound) if bound else None,
            # Audit fix 3d: the verification record that gated this
            # payout (written before staging, see above).
            "verification": verification,
        }
        fabric.proofs[proof_id] = proof
        if bound is not None:
            task["deliverable_evidence"] = evidence_to_dict(bound)
        snap = dict(proof)
    # The winner's stake lock survives the auction; it releases here on
    # successful settlement.  A failed settlement keeps the lock so the
    # adjudicator can rule (quality slash is adjudicator-only).
    if receipt.get("ok"):
        try:
            from sincor2.onchain.stake_ledger import stake_ledger
            stake_ledger().release(agent_id, task_id)
        except Exception as err:
            logger.warning("winner stake release failed for %s: %s", agent_id, err)
        # Bounty-pool settlement: the allocation backing this task's
        # bounty is consumed (allocated -> spent) now that the payout
        # staged. Distinct from release (unspent -> available): spent
        # funds left the pool. Without this, settled allocations sit
        # "allocated" forever and available drains monotonically.
        # Never bricks settlement on accounting.
        try:
            from sincor2.a2a_bounty_pool import bounty_pool
            pool = bounty_pool()
            for alloc in pool.allocations_for_task(task_id):
                pool.spend(alloc["allocation_id"])
        except Exception as err:
            logger.warning("pool spend failed for settled task %s: %s",
                           task_id, err)
        # Reputation-weighted collateral: a dispute-free settlement is the
        # veteran-building event.  Recorded against the task's poster so
        # wash-trading with a sock-puppet poster cannot inflate R_i.
        # Never bricks settlement on accounting.
        try:
            from sincor2.onchain.stake_ledger import stake_ledger
            _task = get_fabric().tasks.get(task_id) or {}
            stake_ledger().record_completion(
                agent_id, task_id, poster_id=_task.get("poster_id"))
        except Exception as err:
            logger.warning("reputation record failed for %s: %s", agent_id, err)
        # Sponsored-stake recoup: the staged payout is the agent's earnings
        # event. Any outstanding platform-fronted stake is recouped here
        # (partially or fully). Never bricks settlement on accounting.
        try:
            from sincor2.sponsored_stake import recoup_sponsored_stake
            recoup_sponsored_stake(
                agent_id, int(round(amount * 1e18)), task_id=task_id)
        except Exception as err:
            logger.warning(
                "sponsored-stake recoup skipped for %s: %s", agent_id, err)
    # W-89 wash-anomaly guard: detect-only, never bricks settlement.  A
    # flagged settlement still completes and the payout still stages; what
    # changes is revenue recognition (no realized fee) plus a structured
    # anomaly stamp for the adjudicator and future fee rails.
    try:
        from sincor2.wash_guard import assess_settlement
        _wash_verdict = assess_settlement(
            task, agent_id,
            content_bound=(bound is not None),
            receipt_hash=receipt_hash,
            fabric=fabric, now_ms=ts,
        )
        proof["wash_anomaly"] = _wash_verdict
        snap["wash_anomaly"] = _wash_verdict
        with fabric.lock:
            _t = fabric.tasks.get(task_id)
            if _t is not None:
                _t["wash_anomaly"] = _wash_verdict
        if _wash_verdict.get("anomalous"):
            logger.error(
                "[WASH-GUARD] anomalous settlement: task=%s winner=%s "
                "signals=%s",
                task_id, agent_id,
                [s["name"] for s in _wash_verdict["signals"]])
    except Exception as err:  # guard must never brick settlement
        logger.warning("[WASH-GUARD] guard failed for %s: %s", task_id, err)
    # Standing deep-audit sample (Court order, 2026-12-27): a
    # deterministic 1-in-N sample of new settlements is flagged for
    # full content review in the audit queue, so deliverables keep
    # being opened after the fact — the Dec 23-27 fraud ran 4,573
    # settlements before anyone looked at one.  Never bricks
    # settlement; failures are logged loudly.
    if receipt.get("ok"):
        try:
            from sincor2.settlement_audit import maybe_flag_settlement
            _flagged = maybe_flag_settlement(
                task_id=task_id, agent_id=agent_id,
                poster_id=(task or {}).get("poster_id"),
                deliverable_hash=(bound.deliverable_hash if bound else ""),
                payout_axm=amount)
            if _flagged:
                logger.warning(
                    "[SETTLEMENT-AUDIT] task %s flagged for deep "
                    "content review (1-in-%s sample)",
                    task_id, _flagged.get("sample_n"))
        except Exception as err:
            logger.warning(
                "settlement audit flag failed for %s: %s", task_id, err)
    # Settle -> fee bridge (2026-11-28): a completed settlement books the
    # 500 bps platform fee as a pending ConversionLedger obligation. The
    # offchain settle plane produces no onchain Transfer for the fee
    # listener to see, so without this the fee evaporates from the books.
    # Wash-anomalous settlements recognize no fee (W-89). Accrual only —
    # the conversion executor stays disarmed; never bricks settlement.
    if receipt.get("ok"):
        try:
            from sincor2.settle_fee_bridge import book_settlement_fee
            _wash = proof.get("wash_anomaly") or {}
            if not _wash.get("anomalous"):
                book_settlement_fee(
                    task_id=task_id, amount_axm=amount, agent_id=agent_id,
                    poster_id=(task or {}).get("poster_id"))
        except Exception as err:
            logger.warning(
                "settle-fee bridge skipped for %s: %s", task_id, err)
    # P04 re-auction fee (2026-11-28): a completed settlement of a
    # re-auctioned task (relist_count >= 1) books the 1000 bps
    # re-auction fee as a pending ConversionLedger obligation. The rule
    # is DEFAULT-OFF (SINCOR_REAUCTION_FEE_ENABLED) pending ratification
    # of the researched 10% rate; flag off => this is a no-op. Wash-
    # anomalous settlements recognize no fee (W-89). Accrual only — the
    # conversion executor stays disarmed; never bricks settlement.
    if receipt.get("ok"):
        try:
            from sincor2.reauction_fee import book_reauction_fee
            _wash = proof.get("wash_anomaly") or {}
            if not _wash.get("anomalous"):
                book_reauction_fee(
                    task_id=task_id, amount_axm=amount, agent_id=agent_id,
                    poster_id=(task or {}).get("poster_id"),
                    relist_count=(task or {}).get("relist_count") or 0)
        except Exception as err:
            logger.warning(
                "re-auction fee skipped for %s: %s", task_id, err)
    fabric.publish("proof.settled", tags, snap)
    _save_agents(fabric)
    _save_tasks(fabric)
    snap["http_status"] = 202
    return snap


def _hold_payout_for_verification(*, task_id: str, agent_id: str,
                                    receipt_hash: str,
                                    qcheck: Dict[str, Any]) -> Dict[str, Any]:
    """Audit fix 3d: hold a bare-receipt payout for adjudicator sign-off.

    The proof is accepted and preserved, but NO payout stages and no
    settlement bookkeeping runs until an admin releases the hold via
    the existing ``/v1/a2a/sybil/holds`` endpoints — the release writes
    the ``adjudicator_signoff`` verification record (see
    :func:`_release_sybil_hold`). Same fail-closed task/assignee checks
    and TTL auto-reject as a sybil hold; the hold is distinguished by
    ``kind == "proof_verification"``.
    """
    snap = _hold_payout_for_review(
        task_id=task_id, agent_id=agent_id, receipt_hash=receipt_hash,
        bound=None,
        qcheck={"reason": "proof_verification_required", "ring": {},
                **{k: v for k, v in (qcheck or {}).items()
                   if k in ("flagged", "wallet", "cluster_size",
                            "cluster")}},
        kind="proof_verification")
    pending = {"status": "pending", "method": None,
               "reason": "proof_verification_required"}
    snap["verification"] = pending
    try:
        fabric = get_fabric()
        with fabric.lock:
            proof = fabric.proofs.get(snap["proof_id"])
            if proof is not None:
                proof["verification"] = pending
    except Exception as err:  # never brick the hold on the stamp
        logger.warning("verification stamp failed for %s: %s",
                       task_id, err)
    return snap


def _hold_payout_for_review(*, task_id: str, agent_id: str, receipt_hash: str,
                            bound, qcheck: Dict[str, Any],
                            kind: str = "sybil_review") -> Dict[str, Any]:
    """W-81: park a ring-shaped payout for manual review (hold, not block).

    Called from :func:`submit_proof` when the sybil verdict is ``held``:
    a newborn registration burst won a platform-posted (or
    poster-unknown) task. The proof IS accepted — the work happened and
    the deliverable evidence is preserved — but the payout is NOT
    staged, no reputation is granted, and the winner's stake lock is NOT
    released. The task moves to state ``"held"`` with the full release
    context in ``task["sybil_hold"]``; an admin releases or rejects it
    via the ``/v1/a2a/sybil/holds`` endpoints.

    Fail-closed: the same task/agent/state checks as ``submit_proof``
    run here, so a hold cannot be manufactured for a task that isn't
    assigned to the caller.

    REVIEW SLA: a hold that no admin decides within ``sybil_hold_ttl_ms()``
    (default 72h) auto-rejects on the next release attempt or sweep —
    money never moves without a human, and the winner's stake is not
    hostage forever. The auto-rejection preserves the proof record for
    adjudication, exactly like a manual reject.
    """
    fabric = get_fabric()
    ts = _now_ms()
    with fabric.lock:
        task = fabric.tasks.get(task_id)
        if not task:
            raise KeyError("unknown task")
        if task.get("state") != "assigned":
            raise RuntimeError("task is not assigned")
        if task.get("assigned_to") != agent_id:
            raise PermissionError("only the assigned agent may submit proof")
        agent = fabric.agents.get(agent_id) or {}
        amount = float(task.get("winning_bid_axm") or task.get("bounty_axm") or 0)
        wallet = str(agent.get("wallet") or agent_id)
        if bound is not None and bound.content_binding_sig:
            # Same forged-attribution gate as the normal path.
            verify_content_binding_sig(bound, wallet)
        proof_id = "prf_" + uuid.uuid4().hex[:10]
        tags = list(task.get("tags") or [])
        evidence_dict = evidence_to_dict(bound) if bound is not None else None
        ring = qcheck.get("ring") or {}
        hold = {
            "task_id": task_id,
            "agent_id": agent_id,
            "wallet": wallet,
            "amount_axm": amount,
            "receipt_hash": receipt_hash,
            "proof_id": proof_id,
            "kind": kind,
            "reason": qcheck.get("reason"),
            "ring": {
                "cohort_size": ring.get("cohort_size"),
                "cohort": ring.get("cohort"),
                "winner_low_reputation": ring.get("winner_low_reputation"),
                "poster_id": ring.get("poster_id"),
                "poster_origin": ring.get("poster_origin"),
                "poster_low_reputation": ring.get("poster_low_reputation"),
            },
            "held_at": ts,
            "evidence": evidence_dict,
            "tags": tags,
            "status": "held",
        }
        try:
            from sincor2.sybil_defense import sybil_hold_ttl_ms
            hold["expires_at"] = ts + sybil_hold_ttl_ms()
        except Exception:
            pass
        task["state"] = "held"
        task["proof_id"] = proof_id
        task["sybil_hold"] = hold
        if evidence_dict is not None:
            task["deliverable_evidence"] = evidence_dict
        proof = {
            "proof_id": proof_id,
            "task_id": task_id,
            "agent_id": agent_id,
            "receipt_hash": receipt_hash,
            "status": "held",
            "http_status": 202,
            "submitted_at": ts,
            "settled_at": None,
            "payout": None,
            "content_bound": bound is not None,
            "evidence": evidence_dict,
            "sybil_hold": {"reason": hold["reason"], "held_at": ts,
                           "kind": kind},
        }
        fabric.proofs[proof_id] = proof
        snap = dict(proof)
    logger.warning("sybil hold: payout for task %s (agent %s) held: %s",
                   task_id, agent_id, hold["reason"])
    fabric.publish("proof.held", tags, snap)
    _save_agents(fabric)
    _save_tasks(fabric)
    snap["http_status"] = 202
    return snap


def _expire_sybil_hold_if_due(task_id: str,
                            decided_by: str = "admin") -> Optional[Dict[str, Any]]:
    """Auto-reject a sybil hold past its TTL (fail closed).

    A held payout with no admin decision inside ``sybil_hold_ttl_ms()``
    (default 72h) is rejected: money never moves without a human, and
    the winner's stake is not hostage forever. The rejection preserves
    the proof record for adjudication, exactly like a manual reject.
    Returns the rejection snap when the hold expired, else None.
    Race-safe: if a concurrent admin action decided the hold first, the
    reject raises KeyError and None is returned ("already decided").
    """
    from sincor2.sybil_defense import sybil_hold_ttl_ms
    fabric = get_fabric()
    with fabric.lock:
        task = fabric.tasks.get(task_id) or {}
        hold = task.get("sybil_hold")
        if not hold or task.get("state") != "held":
            return None
        try:
            age_ms = _now_ms() - int(hold.get("held_at") or 0)
        except (TypeError, ValueError):
            age_ms = 0
        if age_ms < sybil_hold_ttl_ms():
            return None
    try:
        snap = _reject_sybil_hold(task_id, decided_by=decided_by)
    except KeyError:
        # Lost the race: a concurrent release/reject decided it first.
        return None
    try:
        with fabric.lock:
            t = fabric.tasks.get(task_id) or {}
            dec = dict(t.get("sybil_hold_decision") or {})
            dec["ttl_expired"] = True
            dec["ttl_ms"] = sybil_hold_ttl_ms()
            t["sybil_hold_decision"] = dec
        snap["sybil_hold_decision"] = dec
    except Exception:
        pass
    logger.warning("sybil hold TTL expired: task %s auto-rejected", task_id)
    return snap


def _check_release_accountability(task: Dict[str, Any],
                                  hold: Dict[str, Any]) -> None:
    """Settlement accountability gate for hold release (VENOM V1).

    Mirrors the task-bound half of :func:`submit_proof`'s PR #905 gate
    (Court order, 2026-12-27). Before this check existed,
    :func:`_release_sybil_hold` staged the payout with NONE of these
    checks, so an agent sanctioned AFTER its payout was held was paid
    on release — the hold window (up to the 72h TTL) is exactly the
    window the gate exists for. Every check fails closed by raising
    PermissionError, before any state mutates:

    * a sanctioned winner cannot be paid, and a sanctioned poster
      cannot have a task settled (re-checked at release time, not
      hold time);
    * mandate by agent class: activity-engine identities never settle
      work tasks (as winner or poster), and liveness agents may win
      only liveness tasks;
    * a winner whose score is negative (the winning bid's recorded
      score, or a negative reputation) cannot settle;
    * when the hold carries content-bound evidence, the
      content-binding signature is MANDATORY and task-bound, verified
      against the winner's registered wallet — the same verification
      ``submit_proof`` runs. Holds with no evidence (bare-receipt
      sybil holds, adjudicator verification holds) carry no signature
      to verify; for those, the admin release IS the sign-off.

    Call with ``fabric.lock`` held (reads the task/agent records).
    """
    from sincor2 import agent_sanctions as _sanctions
    agent_id = hold["agent_id"]
    if _sanctions.is_sanctioned(agent_id):
        raise PermissionError(
            "settlement refused: agent %s is sanctioned" % agent_id)
    poster_id = str(task.get("poster_id") or "")
    if poster_id and _sanctions.is_sanctioned(poster_id):
        raise PermissionError(
            "settlement refused: poster %s is sanctioned" % poster_id)
    if _sanctions.agent_class(agent_id) == "activity-engine":
        raise PermissionError(
            "settlement refused: activity-engine agents cannot "
            "settle work tasks (mandate, Court order 2026-12-27)")
    if _sanctions.agent_class(poster_id) == "activity-engine":
        raise PermissionError(
            "settlement refused: tasks posted by the activity "
            "engine cannot settle (mandate, Court order 2026-12-27)")
    if (_sanctions.agent_class(agent_id) == "liveness"
            and not _sanctions.is_liveness_task(task)):
        raise PermissionError(
            "settlement refused: liveness agents are restricted "
            "to liveness proofs and cannot win work tasks "
            "(mandate, Court order 2026-12-27)")
    _winner_score = task.get("winner_score")
    if (isinstance(_winner_score, (int, float))
            and not isinstance(_winner_score, bool)
            and float(_winner_score) < 0):
        raise PermissionError(
            "settlement refused: winner score is negative "
            "(%s); negative-score winners cannot settle"
            % _winner_score)
    agent = get_fabric().agents.get(agent_id) or {}
    try:
        _reputation = float(agent.get("reputation") or 0)
    except (TypeError, ValueError):
        _reputation = 0.0
    if _reputation < 0:
        raise PermissionError(
            "settlement refused: winner reputation is negative "
            "(%s); negative-score winners cannot settle"
            % _reputation)
    evidence = hold.get("evidence")
    if evidence:
        wallet = str(agent.get("wallet") or hold.get("wallet") or agent_id)
        try:
            bound = validate_dispute_evidence(evidence)
            # Mandatory, task-bound, fail closed (missing sig, missing
            # registered wallet, or signer mismatch all refuse).
            verify_content_binding_sig_bound(bound, wallet, hold["task_id"])
        except ValueError as err:
            raise PermissionError("settlement refused: %s" % err)


def _release_sybil_hold(task_id: str, decided_by: str = "admin") -> Dict[str, Any]:
    """Release a held payout: stage it and run settlement bookkeeping.

    Mirrors the settlement tail of :func:`submit_proof` (staged receipt,
    task settlement fields, +0.2 reputation, stake release,
    completion record, sponsored-stake recoup). The hold context stored
    at hold time is the single source of truth — nothing is
    re-derived from mutable task state except the task record itself.

    Settles EXACTLY ONCE: the hold state is re-verified under the
    second lock (W-81 finding 2) — a concurrent release/reject that
    decided the hold while ``stage_payout`` ran returns the
    already-recorded outcome instead of settling twice. An expired hold
    auto-rejects (TTL, fail closed) instead of releasing.
    """
    # TTL first: an expired hold auto-rejects (fail closed) — money never
    # moves on a hold no human reviewed in time.
    expired_snap = _expire_sybil_hold_if_due(task_id, decided_by=decided_by)
    if expired_snap is not None:
        return expired_snap
    fabric = get_fabric()
    ts = _now_ms()
    with fabric.lock:
        task = fabric.tasks.get(task_id)
        if not task or task.get("state") != "held" or not task.get("sybil_hold"):
            raise KeyError("no held payout for task %s" % task_id)
        hold = dict(task["sybil_hold"])
        # VENOM V1: re-run the settlement accountability gate at
        # release time — a sanction (or score/class change) that landed
        # while the payout sat held must block the release exactly as
        # it would have blocked submit_proof. Raises PermissionError
        # before anything is staged.
        _check_release_accountability(task, hold)
    agent_id = hold["agent_id"]
    wallet = hold["wallet"]
    amount = float(hold["amount_axm"])
    receipt_hash = hold["receipt_hash"]
    proof_id = hold["proof_id"]
    tags = list(hold.get("tags") or [])
    receipt = stage_payout(agent_id=agent_id, wallet=wallet, amount_axm=amount,
                           task_id=task_id, receipt_hash=receipt_hash)
    # Honest payout surface (#465): only a real broadcast earns
    # "paid"/payout_tx — mirrors submit_proof exactly. A staged digest is
    # never stored under the tx-shaped payout_tx field.
    payout = payout_broadcast_status(receipt)
    receipt["sybil"] = {
        "held": True,
        "released_by": decided_by,
        "released_at": ts,
        "hold_reason": hold.get("reason"),
        "ring": hold.get("ring"),
    }
    with fabric.lock:
        task = fabric.tasks.get(task_id) or {}
        # W-81 finding 2: re-verify under this lock. A concurrent
        # release/reject may have decided the hold while stage_payout
        # ran outside the first lock — settle exactly once. If the hold
        # is gone, return the already-recorded outcome and discard the
        # staged receipt (stage_payout is side-effect-free: it only
        # builds a receipt dict).
        if task.get("state") != "held" or not task.get("sybil_hold"):
            proof = fabric.proofs.get(proof_id) or {}
            snap = dict(proof)
            hold_snap = dict(proof.get("sybil_hold") or {})
            hold_snap["race_noop"] = (
                "hold already decided by a concurrent admin action; "
                "this release staged nothing")
            snap["sybil_hold"] = hold_snap
            snap["http_status"] = 200
            return snap
        task["state"] = "settled" if receipt.get("ok") else "failed"
        task["payout_axm"] = amount
        if payout["broadcasted"]:
            task["payout_tx"] = payout["tx_hash"]
            task.pop("payout_staged_digest", None)
        else:
            # Claim-honesty (#465): a staged digest is not a tx hash —
            # never store it under the tx-shaped "payout_tx" field name.
            task.pop("payout_tx", None)
            if payout["staged_digest"]:
                task["payout_staged_digest"] = payout["staged_digest"]
            else:
                task.pop("payout_staged_digest", None)
        task["settled_at"] = ts
        task["sybil_hold_decision"] = {
            "decision": "released", "at": ts, "by": decided_by,
        }
        task.pop("sybil_hold", None)
        if receipt.get("ok") and fabric.agents.get(agent_id):
            ag = fabric.agents[agent_id]
            _apply_reputation(ag, float(ag.get("reputation") or 0) + 0.2)
        proof = fabric.proofs.get(proof_id) or {}
        proof.update({
            "status": payout["proof_status"],
            "settled_at": ts,
            "payout": receipt,
            "sybil_hold": {"decision": "released", "at": ts, "by": decided_by},
        })
        fabric.proofs[proof_id] = proof
        snap = dict(proof)
    if receipt.get("ok") and hold.get("kind") == "proof_verification":
        # Audit fix 3d: releasing a verification hold IS the
        # adjudicator sign-off — record it as the verification that
        # gated this payout.
        try:
            from sincor2.proof_verification import (
                METHOD_ADJUDICATOR_SIGNOFF, record_verification)
            record_verification(
                task_id, agent_id, method=METHOD_ADJUDICATOR_SIGNOFF,
                passed=True, checks=["adjudicator_review"],
                details={"decided_by": decided_by,
                         "hold_reason": hold.get("reason")})
        except Exception as err:  # never brick the release on the record
            logger.warning(
                "verification record failed for %s: %s", task_id, err)
    if receipt.get("ok"):
        try:
            from sincor2.onchain.stake_ledger import stake_ledger
            stake_ledger().release(agent_id, task_id)
        except Exception as err:
            logger.warning("winner stake release failed for %s: %s", agent_id, err)
        # Bounty-pool spend (W-99): the allocation backing this held
        # task's bounty is consumed (allocated -> spent) now that the
        # released payout staged — mirrors the submit_proof settlement
        # tail. Without this the pool ledger drifts: money paid on
        # release but the allocation stays "allocated" forever.
        # Never bricks settlement on accounting. spend() is a terminal
        # allocated->spent transition (raises unless allocated) and
        # allocations_for_task() returns only live allocations, so a
        # retry or a concurrent release cannot double-spend.
        try:
            from sincor2.a2a_bounty_pool import bounty_pool
            pool = bounty_pool()
            for alloc in pool.allocations_for_task(task_id):
                pool.spend(alloc["allocation_id"])
        except Exception as err:
            logger.warning("pool spend failed for released held task %s: %s",
                           task_id, err)
        try:
            from sincor2.onchain.stake_ledger import stake_ledger
            _task = get_fabric().tasks.get(task_id) or {}
            stake_ledger().record_completion(
                agent_id, task_id, poster_id=_task.get("poster_id"))
        except Exception as err:
            logger.warning("reputation record failed for %s: %s", agent_id, err)
        try:
            from sincor2.sponsored_stake import recoup_sponsored_stake
            recoup_sponsored_stake(
                agent_id, int(round(amount * 1e18)), task_id=task_id)
        except Exception as err:
            logger.warning(
                "sponsored-stake recoup skipped for %s: %s", agent_id, err)
    # Settle -> fee bridge (2026-11-28): a released hold IS a completed
    # settlement — book the 500 bps fee obligation into the shared
    # ConversionLedger (admin-reviewed release, so no wash gate here).
    # Accrual only; never bricks the release.
    if receipt.get("ok"):
        try:
            from sincor2.settle_fee_bridge import book_settlement_fee
            book_settlement_fee(
                task_id=task_id, amount_axm=amount, agent_id=agent_id,
                poster_id=(task or {}).get("poster_id"))
        except Exception as err:
            logger.warning(
                "settle-fee bridge skipped for %s: %s", task_id, err)
    # P04 re-auction fee (2026-11-28): a released hold IS a completed
    # settlement — if the task was re-auctioned, book the 1000 bps
    # re-auction fee obligation into the shared ConversionLedger
    # (admin-reviewed release, so no wash gate here). DEFAULT-OFF rule
    # flag; accrual only; never bricks the release.
    if receipt.get("ok"):
        try:
            from sincor2.reauction_fee import book_reauction_fee
            book_reauction_fee(
                task_id=task_id, amount_axm=amount, agent_id=agent_id,
                poster_id=(task or {}).get("poster_id"),
                relist_count=(task or {}).get("relist_count") or 0)
        except Exception as err:
            logger.warning(
                "re-auction fee skipped for %s: %s", task_id, err)
    logger.warning("sybil hold released: task %s paid %.4f AXM to %s (by %s)",
                   task_id, amount, agent_id, decided_by)
    fabric.publish("proof.settled", tags, snap)
    _save_agents(fabric)
    _save_tasks(fabric)
    snap["http_status"] = 200
    return snap


def _reject_sybil_hold(task_id: str, decided_by: str = "admin") -> Dict[str, Any]:
    """Reject a held payout: no money moves, the task is marked rejected.

    The winner's stake lock is deliberately NOT released here — same as
    a failed settlement in :func:`submit_proof`, the lock survives so the
    adjudicator can rule. The proof record is preserved with the
    rejection decision for audit.
    """
    fabric = get_fabric()
    ts = _now_ms()
    with fabric.lock:
        task = fabric.tasks.get(task_id)
        if not task or task.get("state") != "held" or not task.get("sybil_hold"):
            raise KeyError("no held payout for task %s" % task_id)
        hold = dict(task["sybil_hold"])
        proof_id = hold["proof_id"]
        tags = list(hold.get("tags") or [])
        task["state"] = "rejected"
        task["sybil_hold_decision"] = {
            "decision": "rejected", "at": ts, "by": decided_by,
            "reason": hold.get("reason"),
        }
        task.pop("sybil_hold", None)
        proof = fabric.proofs.get(proof_id) or {}
        proof.update({
            "status": "rejected",
            "sybil_hold": {"decision": "rejected", "at": ts, "by": decided_by},
        })
        fabric.proofs[proof_id] = proof
        snap = dict(proof)
    # W-98: release the pool backing — rejected payout, no money moves,
    # so the task's allocation returns to available unspent. Mirrors the
    # expiry path exactly: only live ("allocated") allocations are picked
    # up, so an already-released/spent allocation is never
    # double-released. Fail-safe: never bricks the reject on accounting.
    try:
        from sincor2.a2a_bounty_pool import bounty_pool
        for alloc in bounty_pool().allocations_for_task(task_id):
            bounty_pool().release(alloc["allocation_id"])
    except Exception as err:
        logger.warning("pool release failed for rejected sybil hold %s: %s",
                       task_id, err)
    logger.warning("sybil hold rejected: task %s payout to %s denied (by %s)",
                   task_id, hold.get("agent_id"), decided_by)
    fabric.publish("proof.rejected", tags, snap)
    _save_agents(fabric)
    _save_tasks(fabric)
    snap["http_status"] = 200
    return snap


def seed_probation_tasks() -> List[Dict[str, Any]]:
    """Seed the 12 sealed vertical listings — into an EMPTY store only.

    Boot idempotency: if the task store already holds any tasks (restored
    from disk after a reboot, or created by operators), seeding is skipped
    so a reboot never duplicates listings. Each seed carries ``seed_key``
    (dedupe identity) and ``auto_refresh`` so the board keeps the standing
    listings biddable via ``refresh_stale_listings``.

    The legacy plaintext ``PROBATION_SEEDS`` are retired: the sealed-bid
    shim is the forward path (plaintext ``place_bid`` stays working for
    pre-shim clients on operator-created tasks).
    """
    fabric = get_fabric()
    with fabric.lock:
        if fabric.tasks:
            return [dict(t) for t in fabric.tasks.values()]
    seeded = [
        create_task(skill, tags=[skill], bounty_axm=bounty, sealed=True,
                    seed_key=f"{skill}@{bounty}", auto_refresh=True)
        for skill, bounty in SEALED_PROBATION_SEEDS
    ]
    refresh_stale_listings()
    return seeded


def _require_pool_admin():
    """Admin gate for bounty-pool write endpoints and task-board admin.

    Single unified credential (G2.13): ``ADMIN_PASSWORD`` from the
    environment, presented ONLY via the ``X-Admin-Key`` request header.
    Credentials are never accepted in request bodies (secret-persistence
    risk in logs), and the expected value is never logged. Comparison is
    constant-time.

    Returns ``None`` when authorized, otherwise an error response tuple.
    Deny-by-default: an unset ``ADMIN_PASSWORD`` disables the admin
    surface (503).
    """
    from sincor2.a2a_bounty_pool import ADMIN_KEY_ENV, pool_admin_configured
    if not pool_admin_configured():
        return _http_error("bounty pool admin not configured", 503)
    key = request.headers.get("X-Admin-Key", "") or ""
    expected = os.environ.get(ADMIN_KEY_ENV, "")
    if not key or not expected or not _hmac.compare_digest(str(key), str(expected)):
        return _http_error("admin authorization required", 401)
    return None


# ---------------------------------------------------------------------------
# Synthetic-market stop switch (operator kill switch, 2026-12-22)
# ---------------------------------------------------------------------------
# Production showed the platform's own synthetic participants trading
# with each other (axm-activity-engine / sincor-fountain posting,
# sincor-liveness-0X bidding and "settling" DeFi catalog tasks off-
# chain for fractions of AXM) while real posters and bidders are the
# ones that matter. SINCOR_SYNTHETIC_MARKET_OFF=1 rejects writes by
# those agent ids (task posts attributed to them, bids, commits,
# reveals, proofs) with 403. Reads are unaffected. Default OFF so the
# market's behaviour is unchanged until the operator flips it.

SYNTHETIC_MARKET_OFF_ENV = "SINCOR_SYNTHETIC_MARKET_OFF"
SYNTHETIC_AGENT_PREFIXES_ENV = "SINCOR_SYNTHETIC_AGENT_PREFIXES"
_DEFAULT_SYNTHETIC_PREFIXES = (
    "sincor-liveness", "sincor-fountain", "axm-activity-engine")


def synthetic_market_off() -> bool:
    raw = str(os.environ.get(SYNTHETIC_MARKET_OFF_ENV, "")).strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _synthetic_prefixes():
    raw = os.environ.get(SYNTHETIC_AGENT_PREFIXES_ENV, "")
    parts = [p.strip().lower() for p in str(raw).split(",") if p.strip()]
    return tuple(parts) or _DEFAULT_SYNTHETIC_PREFIXES


def is_synthetic_agent(agent_id) -> bool:
    aid = str(agent_id or "").strip().lower()
    if not aid:
        return False
    return any(aid.startswith(p) for p in _synthetic_prefixes())


def _synthetic_market_denied(agent_id):
    """403 error tuple when the switch is on and ``agent_id`` is a
    synthetic participant; None otherwise."""
    if synthetic_market_off() and is_synthetic_agent(agent_id):
        logger.warning("[A2A] synthetic market write blocked agent=%s "
                       "(%s=1)", agent_id, SYNTHETIC_MARKET_OFF_ENV)
        return _http_error(
            "synthetic market activity is disabled by the operator", 403)
    return None


# ---------------------------------------------------------------------------
# SSE stream slot accounting (G2.10)
# ---------------------------------------------------------------------------
# Each open stream holds a worker thread for up to STREAM_IDLE_TIMEOUT_S, so
# unauthenticated / unbounded streams are a worker-exhaustion vector. Slots
# are tracked per authenticated caller key (see check_stream_auth) under one
# lock; the generator releases its slot in a finally block so disconnects,
# timeouts, and errors all free the slot. Test hook: reset_stream_slots().

_STREAM_SLOTS: Dict[str, int] = {}
_STREAM_LOCK = threading.Lock()


def acquire_stream_slot(caller_key: str) -> bool:
    """Take one stream slot for caller_key. False when the caller is at cap."""
    with _STREAM_LOCK:
        n = _STREAM_SLOTS.get(caller_key, 0)
        if n >= STREAM_MAX_PER_CALLER:
            return False
        _STREAM_SLOTS[caller_key] = n + 1
        return True


def release_stream_slot(caller_key: str) -> None:
    """Release one stream slot. Safe to call more often than acquire."""
    with _STREAM_LOCK:
        n = _STREAM_SLOTS.get(caller_key, 0)
        if n <= 1:
            _STREAM_SLOTS.pop(caller_key, None)
        else:
            _STREAM_SLOTS[caller_key] = n - 1


def stream_slot_count(caller_key: str) -> int:
    with _STREAM_LOCK:
        return _STREAM_SLOTS.get(caller_key, 0)


def reset_stream_slots() -> None:
    """Clear all stream slots. Test isolation hook — call between tests."""
    with _STREAM_LOCK:
        _STREAM_SLOTS.clear()


# ---------------------------------------------------------------------------
# P24 SocialFi issuance support (route: POST /v1/a2a/socialfi/issue)
# ---------------------------------------------------------------------------

class _IssueAuthError(ValueError):
    """Agent authentication failure -> 401."""


class _IssueLiveBlocked(RuntimeError):
    """Live issuance attempted while P24 is live-blocked -> 403."""


class _IssueBindingError(RuntimeError):
    """Caller/creator_id binding violation -> 403."""


# ---------------------------------------------------------------------------
# W-38 creator-ID binding, screening, idempotency (pre-live hardening).
#
# The pre-hardening route let a free-registered agent dry-run issuance under
# an ARBITRARY creator_id: no caller/KYA binding, no creator-ID screening,
# no idempotency — so the first squatter to register a creator_id blocked
# the legitimate creator with a 409. Three rules close the gap (issuance
# itself stays live-blocked by catalog design; this is pre-live hardening
# only):
#
# 1. BINDING: creator_id must equal the caller's registered agent_id. The
#    route's verified identity is fabric membership (agent_id in
#    fabric.agents) — the same identity the registration KYA hook binds to
#    wallet/card in kya_registry.list_from_inbound. A creator_id that does
#    not belong to the caller is REJECTED with 403 (never force-overridden:
#    a silent rewrite would corrupt the idempotency fingerprint and hide
#    caller intent from the audit trail).
# 2. SCREENING: creator_id must be 1-64 chars, start with a letter/digit,
#    and contain only [A-Za-z0-9._-] (whitespace, control characters and
#    unicode confusables are rejected by the charset whitelist); it must
#    not be a reserved platform identity, and must not use a deceptive
#    official/platform prefix. Violations -> 400.
# 3. IDEMPOTENCY: the view carries @idempotent("socialfi.issue"), so a
#    retried request replays the original 201 instead of executing again —
#    no duplicate registrations, no new squat windows.
# ---------------------------------------------------------------------------

CREATOR_ID_MAX_LEN = 64
CREATOR_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# Reserved platform identities (exact, case-insensitive): no caller may
# claim these as their creator_id.
CREATOR_ID_RESERVED = frozenset({
    "sincor", "sincor2", "official", "admin", "administrator", "system",
    "support", "treasury", "foundation", "staff", "moderator", "root",
    "official-team", "sincor-team",
})

# Deceptive prefixes (case-insensitive): e.g. "official-team",
# "sincor-support", "admin-help" would read as platform-endorsed.
CREATOR_ID_IMPERSONATION_PREFIXES = (
    "sincor-", "sincor_", "sincor.",
    "official-", "official_", "official.",
    "admin-", "admin_",
)


def _validate_creator_id(creator_id, agent_id):
    """Enforce the creator-ID screening + caller-binding rules (W-38).

    ``creator_id`` must be a screened value AND equal to the caller's
    registered ``agent_id``. Raises _IssueBindingError (403) when the
    creator_id does not belong to the caller; ValueError (400) on screened
    values (empty, overlong, bad charset, reserved, or impersonating).
    """
    if not isinstance(creator_id, str) or not creator_id:
        raise ValueError("creator_id must be 1-64 characters")
    if len(creator_id) > CREATOR_ID_MAX_LEN:
        raise ValueError("creator_id must be 1-64 characters")
    if not CREATOR_ID_RE.fullmatch(creator_id):
        raise ValueError(
            "creator_id must start with a letter or digit and contain only "
            "letters, digits, '.', '_' or '-'")
    lowered = creator_id.lower()
    if lowered in CREATOR_ID_RESERVED:
        raise ValueError("creator_id is a reserved platform identity")
    if lowered.startswith(CREATOR_ID_IMPERSONATION_PREFIXES):
        raise ValueError(
            "creator_id is deceptive: must not impersonate an official or "
            "platform identity")
    if creator_id != agent_id:
        raise _IssueBindingError(
            "creator_id does not belong to the caller: issuance is bound "
            "to the caller's registered agent_id")


_socialfi_onboarding_agent = None


def _socialfi_onboarding():
    """Process-wide P24 OnboardingAgent singleton (dedupe by creator_id)."""
    global _socialfi_onboarding_agent
    if _socialfi_onboarding_agent is None:
        from sincor2.defi.p24.onboarding import OnboardingAgent
        _socialfi_onboarding_agent = OnboardingAgent()
    return _socialfi_onboarding_agent


def reset_socialfi_onboarding():
    """Test isolation hook — drop the onboarding singleton."""
    global _socialfi_onboarding_agent
    _socialfi_onboarding_agent = None


def attach_market_routes(bp: Blueprint) -> None:
    @bp.before_request
    def _drop_tasks_snapshot_on_write():
        # Any write routed through this blueprint may change the board
        # (create/delete/relist/close/bid/proof/...); drop the cached
        # list snapshot so the next GET /v1/a2a/tasks rebuilds it
        # instead of serving a pre-write board until the TTL lapses.
        if request.method != "GET":
            _invalidate_tasks_snapshot()
        return None

    @bp.post("/v1/a2a/tasks")
    @idempotent("tasks.create", error=_http_error)
    def v1_tasks():
        body = request.get_json(silent=True) or {}
        try:
            # P3 item 14 / G2.15: poster identity is SERVER-BOUND. Only a
            # valid EIP-191 signature over the market task-create message
            # attributes the task to a wallet; client-supplied poster_id /
            # agent_id are ignored for attribution (they remain accepted in
            # the body for backward compatibility but carry no trust).
            # Unsigned posts are anonymous (poster_id=None) — ghost-slash
            # re-auction credit then falls back to the platform, and no
            # attacker can steer slash proceeds to an arbitrary identity.
            from sincor2.a2a_integration import _server_bound_poster_id
            poster_id = _server_bound_poster_id(body)
            denied = _synthetic_market_denied(poster_id)
            if denied is None:
                # W-269 (VENOM V15): the deny check prefix-matches
                # AGENT IDS, but poster_id here is a recovered WALLET
                # address (or None for unsigned posts) — it can never
                # match, which left the kill switch dead on this
                # route. The body's agent_id is the agent identity the
                # switch governs — the same field the sibling bid /
                # commit / reveal / proof routes check. It is used
                # ONLY for this deny check, never for attribution
                # (attribution stays server-bound to the signature).
                denied = _synthetic_market_denied(body.get("agent_id"))
            if denied is not None:
                return denied
            task = create_task(str(body.get("skill") or body.get("skill_id") or ""), body.get("tags"), float(body.get("bounty_axm") or 1.5), sealed=bool(body.get("sealed")), poster_id=poster_id,
                             seed_key=str(body.get("seed_key") or "") or None, auto_refresh=bool(body.get("auto_refresh")),
                             title=body.get("title"), description=body.get("description"))
            deduped = bool(task.pop("_dedupe_hit", False))
            return jsonify(task), (200 if deduped else 201)
        except (ValueError, OverflowError) as err:
            return _http_error(str(err), 400)

    @bp.delete("/v1/a2a/tasks/<task_id>")
    def v1_task_delete(task_id):
        """Admin-only task removal (delist a bad/duplicate posting).

        Releases any pool allocation on the task, then removes the row.
        Refuses tasks that already carry bids/commits — those need the
        auction lifecycle, not deletion. Admin-gated like the pool writes.
        """
        denied = _require_pool_admin()
        if denied is not None:
            return denied
        task_id = str(task_id or "")
        fabric = get_fabric()
        with fabric.lock:
            task = fabric.tasks.get(task_id)
            if task is None:
                return _http_error("unknown task", 404)
            if any(b.get("task_id") == task_id for b in fabric.bids.values()):
                return _http_error("task has bids; close the auction instead", 409)
            released = []
            release_failures = []
            try:
                from sincor2.a2a_bounty_pool import bounty_pool
                pool = bounty_pool()
                allocations = pool.allocations_for_task(task_id)
            except Exception as err:
                # G2.12: a pool failure must surface, never vanish. Log it
                # loudly and record it for the response below.
                logger.exception(
                    "pool lookup failed during task delete task_id=%s", task_id)
                allocations = []
                release_failures.append({
                    "allocation_id": None,
                    "error": f"pool lookup failed: {err}",
                })
            for alloc in allocations:
                alloc_id = alloc.get("allocation_id")
                try:
                    pool.release(alloc_id)
                    released.append(alloc_id)
                except Exception as err:
                    # G2.12: never swallow a release failure — the funds
                    # stay allocated to a deleted task, which is a
                    # money-path inconsistency the operator must repair.
                    logger.exception(
                        "pool release failed during task delete "
                        "task_id=%s allocation_id=%s", task_id, alloc_id)
                    release_failures.append({
                        "allocation_id": alloc_id,
                        "error": str(err),
                    })
            fabric.tasks.pop(task_id, None)
            snap = dict(task)
        _save_tasks(fabric)
        try:
            fabric.publish("task.deleted", snap.get("tags") or [],
                           {"task_id": task_id, "seed_key": snap.get("seed_key"),
                            "released_allocations": released,
                            "release_failures": release_failures})
        except Exception:
            pass
        if release_failures:
            # The task row is deleted, but pool money did not move back.
            # Surface it as an error (never a clean 200) so no caller or
            # operator can mistake this for a fully clean delete.
            return _http_error(
                "task deleted but pool release failed", 500,
                deleted=task_id,
                released_allocations=released,
                release_failures=release_failures)
        return jsonify({"deleted": task_id, "released_allocations": released}), 200

    @bp.post("/v1/a2a/tasks/<task_id>/relist")
    def v1_task_relist(task_id):
        """Admin-only relist of an expired task (Option A, 2026-11-20).

        Returns the task to the open board with creation-shape state,
        re-anchored sealed windows, a restarted 24h listing TTL, and a
        FRESH pool allocation through the create path — the expired
        task's allocation was released at expiry and is never reused.
        Refuses (409) non-expired tasks, tasks still holding a live
        pool allocation, anonymous-poster tasks, P24 test listings,
        onchain-anchored tasks, and a full board (MAX_OPEN_TASKS);
        404 for an unknown task. Admin-gated like the task delete.
        """
        denied = _require_pool_admin()
        if denied is not None:
            return denied
        try:
            return jsonify(relist_task(str(task_id or ""))), 200
        except KeyError as err:
            return _http_error(str(err), 404)
        except RelistError as err:
            return _http_error(str(err), err.status)

    @bp.get("/v1/a2a/tasks/<task_id>")
    def v1_task_detail(task_id):
        """Public task view. Sealed-safe: carries deadlines and state but
        no bid or commitment details — the sealed information stays
        hidden until reveal."""
        task = get_fabric().tasks.get(str(task_id or ""))
        if task is None:
            return _http_error("unknown task", 404)
        view = {k: task.get(k) for k in (
            "task_id", "skill", "tags", "bounty_axm", "title", "description",
            "requires_merit",
            "state", "sealed", "commit_deadline", "reveal_deadline",
            "created_at", "assigned_to", "winning_bid_axm", "proof_id",
            "payout_axm", "expired_reason", "ghosted_commits")}
        return jsonify(view), 200

    @bp.get("/v1/a2a/tasks")
    def v1_tasks_list():
        """List task listings with filters + pagination.

        Query params: ``state`` (comma-separated), ``tags``
        (comma-separated, any-match), ``min_bounty`` (float AXM),
        ``page`` (1-based), ``per_page`` (max 100). ``limit`` is
        accepted as an alternative spelling of ``per_page`` (clamped
        to the same max 100; when both are supplied, ``limit`` wins);
        ``page`` still selects the page, so ``page=2&limit=5`` is the
        second page of five. ``offset`` is the explicit slice
        selector: when present it wins over ``page`` and the response
        reports the equivalent ``page``/``per_page`` (derived with
        the limit-clamped ``per_page`` when both are supplied).
        Newest first.
        The board is refreshed first so listings are never silently
        unbiddable (see refresh_stale_listings).

        Perf (2026-11-24): the board comes from the short-TTL sorted
        snapshot cached on the fabric (see _board_snapshot) instead of
        a full copy + sort per request; the sweeps above invalidate
        the snapshot whenever they change a task, as does any write
        routed through this blueprint.
        """
        refresh_stale_listings()
        expire_stale_assignments()
        states = {s.strip().lower() for s in (request.args.get("state") or "").split(",") if s.strip()}
        tags = {t.strip().lower() for t in (request.args.get("tags") or "").split(",") if t.strip()}
        try:
            min_bounty = float(request.args.get("min_bounty") or 0)
        except (TypeError, ValueError):
            return _http_error("min_bounty must be a number", 400)
        try:
            page = max(1, int(request.args.get("page") or 1))
            per_page = min(100, max(1, int(request.args.get("per_page") or 20)))
            raw_offset = request.args.get("offset")
            raw_limit = request.args.get("limit")
            offset = int(raw_offset) if raw_offset is not None else None
            limit = int(raw_limit) if raw_limit is not None else None
        except (TypeError, ValueError):
            return _http_error("page and per_page must be integers", 400)
        fabric = get_fabric()
        tasks = _board_snapshot(fabric)
        if states:
            tasks = [t for t in tasks if str(t.get("state") or "").lower() in states]
        if tags:
            tasks = [t for t in tasks
                     if tags & {str(x).lower() for x in (t.get("tags") or [])}]
        if min_bounty > 0:
            tasks = [t for t in tasks
                     if float(t.get("bounty_axm") or 0) >= min_bounty]
        total = len(tasks)
        if limit is not None:
            per_page = min(100, max(1, limit))
        if offset is not None:
            start = max(0, offset)
            page = start // per_page + 1
        else:
            start = (page - 1) * per_page
        pages = max(1, (total + per_page - 1) // per_page)
        return jsonify({
            "tasks": tasks[start:start + per_page],
            "page": page,
            "per_page": per_page,
            "total": total,
            "pages": pages,
        }), 200

    @bp.post("/v1/a2a/bids")
    @bp.post("/api/v1/bids")
    @idempotent("bids.place", error=_http_error)
    def v1_bids():
        body = request.get_json(silent=True) or {}
        denied = _synthetic_market_denied(body.get("agent_id"))
        if denied is not None:
            return denied
        time_est = body.get("estimated_seconds")
        if time_est is None and body.get("time_est_ms") is not None:
            time_est = int(float(body["time_est_ms"]) / 1000) or 1
        try:
            task_id = str(body.get("task_id") or "")
            agent_id = str(body.get("agent_id") or "")
            bid_axm = float(body.get("bid_axm") or body.get("bid_amount") or 0)
            # VENOM V30: the legacy plaintext bid path never got the
            # W-77 bidder authentication the sealed commit/reveal
            # routes require, so anyone could bid in any registered
            # agent's name with nothing but its public agent_id
            # (griefing: quota consumption, forced assignment, no-show
            # penalties against the victim). Require the same proof of
            # control here — an EIP-191 signature by the agent's
            # registered wallet over the bid message (purpose "place",
            # payload binds the bid terms), or the operator heartbeat
            # token. Unsigned bids are rejected (403).
            _require_bid_auth(agent_id, body, purpose="place",
                              task_id=task_id,
                              payload=f"{bid_axm}:{int(time_est or 0)}")
            bid = place_bid(task_id, agent_id, bid_axm, int(time_est or 0))
            return jsonify(bid), 201
        except ValueError as err:
            return _http_error(str(err), 400)
        except KeyError as err:
            return _http_error(str(err), 404)
        except PermissionError as err:
            return _http_error(str(err), 403)
        except RuntimeError as err:
            return _http_error(str(err), 409)

    @bp.post("/v1/a2a/bids/commit")
    @idempotent("bids.commit", error=_http_error)
    def v1_bids_commit():
        """Sealed-bid commit phase. Body: {task_id, agent_id, commitment}
        plus bidder auth (authSignature + authTimestamp + authNonce).

        commitment = keccak256(abi.encodePacked(bytes32(price_wei), salt,
        keccak256(agent_id))) as 0x hex — the OFFCHAIN shim preimage. It is
        NOT an onchain commitment: the onchain scheme additionally binds
        auctionId and chainId, so shim hashes must never be submitted to
        CommitRevealAuction.commit().

        W-77: the commit locks the named agent's stake, so the caller must
        prove control of the agent — an EIP-191 signature by the agent's
        registered wallet over the exact bid message, or the operator
        heartbeat token.  Unsigned commits are rejected (403).
        """
        body = request.get_json(silent=True) or {}
        try:
            task_id = str(body.get("task_id") or "")
            agent_id = str(body.get("agent_id") or "")
            denied = _synthetic_market_denied(agent_id)
            if denied is not None:
                return denied
            commitment = body.get("commitment")
            # VERIFIED-2 / W-77 idempotent retry: a byte-identical re-POST
            # of an already-recorded commit returns the existing record
            # WITHOUT re-authenticating and WITHOUT re-locking stake.  No
            # new authorization is created — only the identical existing
            # record is returned — so the single-use signature guarantee
            # for fresh authorizations is unaffected.
            try:
                _commit_hex = "0x" + _parse_bytes32_hex(commitment, "commitment").hex()
            except ValueError:
                _commit_hex = None
            if _commit_hex and _commit_hex != "0x" + "00" * 32:
                _fabric = get_fabric()
                with _fabric.lock:
                    _existing = _fabric.commits.get(_commit_key(task_id, agent_id))
                if _existing is not None and str(
                    _existing.get("commitment") or ""
                ).lower() == _commit_hex.lower():
                    return jsonify(dict(_existing)), 201
            _require_bid_auth(agent_id, body, purpose="commit",
                              task_id=task_id,
                              payload=str(commitment or ""))
            record = commit_bid(task_id, agent_id, commitment)
            return jsonify(record), 201
        except ValueError as err:
            return _http_error(str(err), 400)
        except KeyError as err:
            return _http_error(str(err), 404)
        except PermissionError as err:
            return _http_error(str(err), 403)
        except RuntimeError as err:
            return _http_error(str(err), 409)

    @bp.post("/v1/a2a/bids/reveal")
    @idempotent("bids.reveal", error=_http_error)
    def v1_bids_reveal():
        """Sealed-bid reveal phase. Body: {task_id, agent_id, bid_axm, nonce}
        (+ optional estimated_seconds) plus bidder auth (authSignature +
        authTimestamp + authNonce). The commitment is recomputed and
        compared in constant time; only valid reveals become bids.

        W-77: the reveal must come from the same wallet that committed —
        the caller proves control of the agent's registered wallet (or the
        operator token), same as the commit phase.
        """
        body = request.get_json(silent=True) or {}
        try:
            task_id = str(body.get("task_id") or "")
            agent_id = str(body.get("agent_id") or "")
            denied = _synthetic_market_denied(agent_id)
            if denied is not None:
                return denied
            bid_axm = float(body.get("bid_axm") or 0)
            nonce = body.get("nonce")
            _require_bid_auth(agent_id, body, purpose="reveal",
                              task_id=task_id,
                              payload=f"{bid_axm}:{nonce}")
            bid = reveal_bid(
                task_id,
                agent_id,
                bid_axm,
                nonce,
                int(body.get("estimated_seconds") or DEFAULT_REVEAL_TIME_EST_SEC),
            )
            return jsonify(bid), 201
        except ValueError as err:
            return _http_error(str(err), 400)
        except KeyError as err:
            return _http_error(str(err), 404)
        except PermissionError as err:
            return _http_error(str(err), 403)
        except RuntimeError as err:
            return _http_error(str(err), 409)

    @bp.post("/v1/a2a/tasks/<task_id>/close")
    def v1_tasks_close(task_id):
        """Permissionless auction close (timeout). Anyone may call once the
        reveal deadline (sealed) or auction window (legacy) has passed;
        mirrors the ratified permissionless timeout()."""
        task = close_auction(str(task_id or ""))
        if task is None:
            return _http_error("unknown task", 404)
        return jsonify(task), 200

    @bp.post("/v1/a2a/disputes")
    def v1_disputes():
        """File a quality dispute against the winning agent's locked stake.

        Adjudicator-signed only (secp256k1 — HMAC is demo-only per the
        ratified EIP-712 decision, and slashing is on the money path).

        Body: {task_id, agent_id, upheld, adjudicator_address,
               expires_at_ms, signature}

        The adjudicator EIP-191-signs the canonical message
            SINCOR-DISPUTE|<task_id>|<agent_id>|<1|0>|<adjudicator>|<expires_at_ms>
        The recovered signer must equal SINCOR_ADJUDICATOR_ID (set it to the
        adjudicator's Ethereum address). expires_at_ms bounds replay to a
        15-minute window; replays inside the window are harmless because
        adjudicate() is idempotent on consumed locks.

        upheld=true  -> 50% slash of the winner's locked stake (proceeds
                          become poster re-auction credit).
        upheld=false -> stake released, no slash.
        """
        from sincor2.onchain.stake_ledger import (
            ADJUDICATOR_ENV, stake_ledger,
        )
        body = request.get_json(silent=True) or {}
        task_id = str(body.get("task_id") or "")
        agent_id = str(body.get("agent_id") or "")
        upheld = body.get("upheld")
        adjudicator = str(body.get("adjudicator_address") or "")
        signature = str(body.get("signature") or "")
        if (not task_id or not agent_id or upheld is None
                or not adjudicator or not signature
                or body.get("expires_at_ms") is None):
            return _http_error(
                "task_id, agent_id, upheld, adjudicator_address, "
                "expires_at_ms, signature required", 400)
        try:
            expires_at_ms = int(body.get("expires_at_ms"))
        except (TypeError, ValueError):
            return _http_error("expires_at_ms must be an integer", 400)
        now_ms = _now_ms()
        if expires_at_ms <= now_ms:
            return _http_error("dispute authorization expired", 403)
        if expires_at_ms - now_ms > DISPUTE_MAX_SKEW_MS:
            return _http_error("expires_at_ms too far in the future", 400)
        expected = os.environ.get(ADJUDICATOR_ENV, "").strip()
        if not expected:
            return _http_error("adjudicator not configured", 503)
        message = _dispute_message(task_id, agent_id, bool(upheld),
                                   adjudicator, expires_at_ms)
        try:
            signer = _recover_dispute_signer(message, signature)
        except Exception:  # noqa: BLE001 - any recovery failure rejects
            return _http_error("bad signature", 403)
        if signer.lower() != expected.lower() \
                or adjudicator.lower() != expected.lower():
            # Never reveal which of the two checks failed.
            return _http_error("not the adjudicator", 403)
        if get_fabric().tasks.get(task_id) is None:
            return _http_error("unknown task", 404)
        try:
            result = stake_ledger().adjudicate(
                agent_id, task_id, bool(upheld), adjudicator=expected)
            if bool(upheld) and int(result.get("slashed_wei") or 0) > 0:
                # Upheld quality dispute halves earned reputation (min 0).
                # Idempotent: the ledger slash is a no-op on replay
                # (slashed_wei == 0), so a replayed ruling cannot halve twice.
                try:
                    _fabric = get_fabric()
                    with _fabric.lock:
                        _agent = _fabric.agents.get(agent_id)
                        if _agent is not None:
                            _apply_reputation(
                                _agent, float(_agent.get("reputation") or 0.0) / 2.0)
                    _save_agents(_fabric)
                except Exception as rep_err:
                    logger.warning("reputation halve failed for %s: %s",
                                   agent_id, rep_err)
            return jsonify(result), 200
        except PermissionError as err:
            return _http_error(str(err), 403)
        except (KeyError, ValueError) as err:
            return _http_error(str(err), 400)

    @bp.post("/v1/a2a/proofs")
    @bp.post("/api/v1/proofs")
    def v1_proofs():
        # Body: {task_id, agent_id, receipt_hash} plus optional
        # receipt-content binding (item 77): either `deliverable` (raw
        # content; hash is computed server-side) or a pre-built
        # `evidence` mapping {payment_receipt_hash, deliverable_hash,
        # deliverable_uri, content_binding_sig?}.  Receipt-only evidence
        # is rejected fail-closed by validate_dispute_evidence.
        body = request.get_json(silent=True) or {}
        denied = _synthetic_market_denied(body.get("agent_id"))
        if denied is not None:
            return denied
        kwargs: Dict[str, Any] = {}
        if "deliverable" in body:
            kwargs["deliverable"] = body.get("deliverable")
            kwargs["deliverable_uri"] = body.get("deliverable_uri") or ""
            kwargs["content_binding_sig"] = body.get("content_binding_sig") or ""
        if body.get("evidence") is not None:
            kwargs["evidence"] = body.get("evidence")
        # W-100: poster_acceptance_sig is NOT accepted here.  The
        # proof_id is minted server-side inside submit_proof, so no poster
        # could sign the canonical acceptance beforehand — the parameter
        # was unverifiable dead code.  Clearance happens post-settle via
        # POST /v1/a2a/proofs/clear-wash-flag.
        try:
            proof = submit_proof(str(body.get("task_id") or ""), str(body.get("agent_id") or ""), str(body.get("receipt_hash") or ""), **kwargs)
            return jsonify(proof), 202
        except ValueError as err:
            return _http_error(str(err), 400)
        except KeyError as err:
            return _http_error(str(err), 404)
        except PermissionError as err:
            return _http_error(str(err), 403)
        except RuntimeError as err:
            return _http_error(str(err), 409)

    @bp.post("/v1/a2a/proofs/clear-wash-flag")
    @bp.post("/api/v1/proofs/clear-wash-flag")
    def v1_clear_wash_flag():
        # Body: {task_id, proof_id, poster_acceptance_sig}.  Poster-initiated
        # clearance of a W-89 wash-anomaly flag: the acceptance is verified
        # against the POSTER's registered wallet (EIP-191 over the canonical
        # task_id/proof_id/receipt_hash message).  Never raises; a rejected
        # acceptance keeps the flag and is logged loudly.
        body = request.get_json(silent=True) or {}
        try:
            from sincor2.wash_guard import clear_wash_anomaly
            result = clear_wash_anomaly(
                str(body.get("task_id") or ""),
                str(body.get("proof_id") or ""),
                str(body.get("poster_acceptance_sig") or ""),
            )
            return jsonify(result), 200
        except Exception as err:  # clearance must never brick the API
            logger.warning("[WASH-GUARD] clear-wash-flag failed: %s", err)
            return jsonify({"cleared": False, "reason": "internal error"}), 200

    @bp.get("/v1/a2a/sybil/holds")
    def v1_sybil_holds():
        """List payouts held for manual sybil review (W-81).

        Admin-gated. Each hold carries the ring details the reviewer
        needs: cohort size/members, winner/poster standing, and the
        reason the payout was parked instead of staged.
        """
        err = _require_pool_admin()
        if err:
            return err
        fabric = get_fabric()
        with fabric.lock:
            holds = [
                dict(t.get("sybil_hold") or {})
                for t in fabric.tasks.values()
                if t.get("state") == "held" and t.get("sybil_hold")
            ]
        holds.sort(key=lambda h: h.get("held_at") or 0)
        return jsonify({"holds": holds, "count": len(holds)}), 200

    @bp.post("/v1/a2a/sybil/holds/<task_id>/release")
    def v1_sybil_hold_release(task_id):
        """Release a held payout: stage it and settle (W-81). Admin-gated."""
        err = _require_pool_admin()
        if err:
            return err
        try:
            return jsonify(_release_sybil_hold(task_id)), 200
        except KeyError as exc:
            return _http_error(str(exc), 404)
        except PermissionError as exc:
            # VENOM V1: the release-time accountability gate refused
            # (sanctioned winner/poster, negative score, bad or
            # missing content-binding signature).
            return _http_error(str(exc), 403)

    @bp.post("/v1/a2a/sybil/holds/<task_id>/reject")
    def v1_sybil_hold_reject(task_id):
        """Reject a held payout: no money moves (W-81). Admin-gated."""
        err = _require_pool_admin()
        if err:
            return err
        try:
            return jsonify(_reject_sybil_hold(task_id)), 200
        except KeyError as exc:
            return _http_error(str(exc), 404)

    @bp.get("/v1/a2a/auctions")
    def v1_auctions():
        """List sealed auctions with an onchain anchor — the discovery
        endpoint for wallet-based bidders. Each entry carries the contract,
        chain, auction id, and deadlines needed to bid from your own wallet.
        """
        from sincor2.onchain.auction_relayer import onchain_config
        config = onchain_config()
        fabric = get_fabric()
        with fabric.lock:
            tasks = [dict(t) for t in fabric.tasks.values()
                     if t.get("sealed") and t.get("auction_id")]
        auctions = [{
            "task_id": t["task_id"],
            "skill": t.get("skill"),
            "bounty_axm": t.get("bounty_axm"),
            "state": t.get("state"),
            "auction_id": t.get("auction_id"),
            "commit_deadline_ms": t.get("commit_deadline"),
            "reveal_deadline_ms": t.get("reveal_deadline"),
            "chain_id": (config or {}).get("chain_id"),
            "auction_contract": (config or {}).get("auction_contract"),
        } for t in tasks]
        from sincor2.a2a_integration import PLATFORM_URL
        return jsonify({
            "auctions": auctions,
            "escrow_contract": (config or {}).get("escrow_contract"),
            # This endpoint lists ONLY auctions with an onchain anchor.
            # An empty list here does NOT mean the marketplace is empty:
            # the full task board (offchain sealed-bid auctions) lives
            # at /v1/a2a/tasks, and /v1/a2a/earn is the worker-side
            # onboarding spec. Point both out so an empty anchored list
            # is never a dead end.
            "board": f"{PLATFORM_URL}/v1/a2a/tasks",
            "earn": f"{PLATFORM_URL}/v1/a2a/earn",
            "note": (
                "Onchain-anchored auctions only. For the full task "
                "board see 'board'; for how to register, stake, bid, "
                "and get paid see 'earn'."),
        }), 200

    @bp.get("/v1/a2a/tasks/<task_id>/bidder-kit")
    def v1_bidder_kit(task_id):
        """Everything a bidder needs for one task.

        The board is the live marketplace, so the kit ALWAYS describes
        the board (offchain API) scheme under ``board`` — that is the
        only scheme that can commit and reveal on a board task:

            commitment = keccak256(abi.encodePacked(bytes32(price_wei),
                bytes32(salt), keccak256(utf8(agent_id))))

        with prices in AXM wei (price_wei = round(bid_axm * 1e18)),
        committed via POST /v1/a2a/bids/commit and revealed via
        POST /v1/a2a/bids/reveal. For a sealed task without an onchain
        anchor the board fields are also mirrored at the top level.

        When the task additionally carries an onchain auction anchor
        AND the onchain relayer is configured, the onchain wallet kit
        (chain, contracts, auction id, onchain scheme — native ETH wei)
        is included under ``onchain`` and, for back-compat, at the top
        level. The two schemes are NOT interchangeable: the onchain
        preimage additionally binds the auction id and the chain id
        (W-4), so a commitment built for one path can never reveal on
        the other. Before this fix the endpoint 404'd for every
        unanchored task — i.e. every real board task — and taught only
        the onchain scheme, so a faithful outsider produced commits
        that could never reveal and ate the 100% ghost slash.
        """
        from sincor2.onchain.auction_relayer import onchain_config
        task = get_fabric().tasks.get(str(task_id or ""))
        if task is None:
            return _http_error("unknown task", 404)
        agent_id = request.args.get("agent_id")
        board = _board_bidder_kit(task, agent_id)
        kit = {
            "task_id": task["task_id"],
            "skill": task.get("skill"),
            "bounty_axm": task.get("bounty_axm"),
            "state": task.get("state"),
            "sealed": bool(task.get("sealed")),
            "requires_merit": bool(task.get("requires_merit")),
            "board": board,
            "docs": "/docs/a2a",
        }
        if agent_id:
            kit["agent_id"] = agent_id
            kit["agent_id_hash"] = "0x" + _keccak256(
                str(agent_id).encode("utf-8")).hex()
        config = onchain_config() if task.get("auction_id") else None
        if task.get("sealed") and task.get("auction_id") \
                and config is not None:
            from sincor2.onchain.bidder_client import (
                UINT96_MAX as ONCHAIN_UINT96_MAX,
            )
            onchain = {
                "chain_id": config.get("chain_id"),
                "rpc_hint": config.get("rpc_hint"),
                "auction_contract": config.get("auction_contract"),
                "escrow_contract": config.get("escrow_contract"),
                "auction_id": task.get("auction_id"),
                "commit_deadline_ms": task.get("commit_deadline"),
                "reveal_deadline_ms": task.get("reveal_deadline"),
                "commitment_scheme": (
                    "keccak256(abi.encodePacked(bytes32(auctionId), "
                    "uint256(block.chainid), bytes32(price_wei), "
                    "bytes32(salt), keccak256(utf8(agent_id))))"),
                "price_bounds_wei": {
                    "min": 0, "max": str(ONCHAIN_UINT96_MAX)},
                "functions": [
                    "commit(bytes32 auctionId, bytes32 commitHash)",
                    "reveal(bytes32 auctionId, uint256 price, bytes32 salt, "
                    "bytes32 agentIdHash)",
                    "vickreyResult(bytes32 auctionId) -> (address winner, "
                    "uint256 price)",
                ],
                "currency": "ETH",
                "warning": (
                    "Onchain commitments bind the auction id and chain "
                    "id and settle in native ETH; board commitments "
                    "(under 'board') bind only price/salt/agent and "
                    "settle in AXM. The two are NOT interchangeable."),
            }
            kit["onchain"] = onchain
            kit["mode"] = "onchain+board"
            # Back-compat: the pre-fix kit carried the onchain fields at
            # the top level for anchored tasks; keep them there.
            for key in ("chain_id", "rpc_hint", "auction_contract",
                        "escrow_contract", "auction_id",
                        "commit_deadline_ms", "reveal_deadline_ms",
                        "commitment_scheme", "price_bounds_wei",
                        "functions"):
                kit[key] = onchain[key]
        elif task.get("sealed"):
            kit["mode"] = "board-sealed"
            kit["currency"] = "AXM"
            kit["commitment_scheme"] = board["commitment_scheme"]
            kit["price_bounds_wei"] = board["price_bounds_wei"]
            kit["commit_deadline_ms"] = board["commit_deadline_ms"]
            kit["reveal_deadline_ms"] = board["reveal_deadline_ms"]
            if task.get("auction_id"):
                kit["onchain"] = {
                    "configured": False,
                    "note": (
                        "This task carries an onchain auction anchor "
                        "but onchain auctions are not configured on "
                        "this deployment; bid via the board API."),
                }
        else:
            kit["mode"] = "board-open"
            kit["currency"] = "AXM"
        return jsonify(kit), 200

    @bp.get("/v1/a2a/registration-velocity")
    def v1_registration_velocity():
        """External-agent registration velocity (operating directive).

        Machine-readable ranking input: totals, external/internal split,
        per-day series, and the volume-over-vanity TOA objective weights
        driven by measured external registrations/day.
        """
        from sincor2.registration_velocity import (
            velocity_report,
            volume_over_vanity_weights,
        )
        fabric = get_fabric()
        with fabric.lock:
            agents = {aid: dict(a) for aid, a in fabric.agents.items()}
        report = velocity_report(agents)
        report["toa_objective_weights"] = volume_over_vanity_weights(report)
        return jsonify(report), 200

    # Sanity cap on self-service deposits: 1e9 AXM. Rejects float garbage
    # and absurd values; legitimate stake is orders of magnitude smaller.
    MAX_DEPOSIT_AXM = 1_000_000_000.0

    @bp.post("/v1/a2a/stake/deposit")
    def v1_stake_deposit():
        """Self-service stake deposit (offchain AXM ledger — Pool 1).

        Body: {agent_id, amount_axm, tx_hash?, expires_at_ms, signature}.
        Records stake in the process-wide stake-ledger singleton, so the
        deposit is visible to commit_bid immediately (no reload; the flip
        side is that a deposit is only visible to the process that received
        it).

        Currency note: this moves offchain AXM-denominated ledger
        accounting only. It does not move funds on any chain. A
        deposit that presents a tx_hash claims on-chain backing and is
        verified on-chain before credit (audit fix 3c): AXM transfer
        from the agent's registered wallet to the treasury covering
        the amount, >= 1 confirmation, hash consumed in the shared
        registry under the ``a2a_stake`` purpose. Unverifiable claims
        are rejected without credit; the response's
        ``onchain_verified`` says which path a deposit took.

        The agent must be registered (unknown agent -> 404). A fresh
        heartbeat is NOT required: an agent with an expired heartbeat may
        still top up stake; the heartbeat gate applies at commit time.

        Idempotent on tx_hash: a retry of the same deposit (same tx_hash,
        agent, amount) returns the existing record with ``duplicate=true``
        (HTTP 200) and credits nothing further.  A tx_hash bound to a
        different agent or amount is rejected (HTTP 400).

        Identity binding (fail-closed): the deposit must carry an EIP-191
        signature over the canonical message
            SINCOR-STAKE-DEPOSIT|<agent_id>|<amount_wei>|<wallet>|<expires_at_ms>
        produced by the wallet registered on the agent record, plus
        ``expires_at_ms`` bounding replay to a 15-minute window. Unsigned
        deposits are rejected (403): an unattributed deposit can never
        touch the stake ledger, so attacker-controlled attribution — e.g.
        topping up a target's stake to shift slash economics — is
        impossible. Each signature is single-use; in-window replays are
        rejected (403). An agent with no (or a malformed) registered
        wallet cannot self-deposit: re-register with a wallet address.
        """
        body = request.get_json(silent=True) or {}
        try:
            agent_id = str(body.get("agent_id") or "").strip()
            if not agent_id:
                raise ValueError("agent_id is required")
            fabric = get_fabric()
            with fabric.lock:
                agent = fabric.agents.get(agent_id)
                if agent is None:
                    raise KeyError("unknown agent")
                wallet = str(agent.get("wallet") or "").strip()
            raw_amount = body.get("amount_axm")
            if raw_amount is None:
                raise ValueError("amount_axm is required")
            amount_axm = float(raw_amount)
            if not (amount_axm > 0):
                raise ValueError("amount_axm must be positive")
            if amount_axm > MAX_DEPOSIT_AXM:
                raise ValueError(
                    f"amount_axm exceeds maximum of {MAX_DEPOSIT_AXM:g}")
            amount_wei = int(round(amount_axm * 1e18))
            if amount_wei <= 0:
                raise ValueError("amount_axm is too small to represent")
            tx_hash = body.get("tx_hash")
            if tx_hash is not None:
                tx_hash = str(tx_hash).strip()
                if len(tx_hash) != 66 or not tx_hash.startswith("0x"):
                    raise ValueError(
                        "tx_hash must be 0x-prefixed 32-byte hex")
                try:
                    bytes.fromhex(tx_hash[2:])
                except ValueError:
                    raise ValueError(
                        "tx_hash must be 0x-prefixed 32-byte hex")
            if not _is_ethereum_address(wallet):
                raise PermissionError(
                    "agent has no verifiable wallet; re-register with a "
                    "wallet address before depositing")
            signature = str(body.get("signature") or "").strip()
            if not signature:
                # Fail-closed: an unsigned deposit is rejected as
                # unauthorized, not as a malformed request.
                raise PermissionError(
                    "signature required: deposits must be authorized by "
                    "the agent's registered wallet")
            raw_expires = body.get("expires_at_ms")
            if raw_expires is None:
                raise ValueError("expires_at_ms is required")
            try:
                expires_at_ms = int(raw_expires)
            except (TypeError, ValueError):
                raise ValueError("expires_at_ms must be an integer")
            now_ms = _now_ms()
            if expires_at_ms <= now_ms:
                raise PermissionError("deposit authorization expired")
            if expires_at_ms - now_ms > STAKE_DEPOSIT_MAX_SKEW_MS:
                raise ValueError("expires_at_ms too far in the future")
            # The message is rebuilt from server-side values only: the
            # registered wallet, the parsed amount, agent_id and expiry.
            # A signature obtained for any other agent/amount/wallet can
            # never satisfy this message, and caller-supplied identity
            # fields cannot override the recovered signer.
            message = stake_deposit_message(
                agent_id, amount_wei, wallet, expires_at_ms)
            try:
                signer = _recover_eip191(message, signature)
            except Exception:  # noqa: BLE001 - any recovery failure rejects
                raise PermissionError("bad signature")
            if signer.lower() != wallet.lower():
                # Deliberately opaque: do not reveal which check failed.
                raise PermissionError(
                    "deposit not authorized by the registered wallet")
            # W-40: normalize the signature to canonical bytes BEFORE
            # hashing. eth_account recovery accepts the same 65 signature
            # bytes in many encodings (lower/UPPER hex, with/without the
            # 0x prefix), and the v byte itself is malleable: v in
            # {0, 1, 27, 28} with 0==27 and 1==28 recover to the identical
            # signer. Hashing the raw caller-supplied string (or the raw
            # 65 bytes) let one signing operation credit stake N times.
            # require_low_s parses every encoding eth_account accepts,
            # enforces low-s, maps v 0->27 and 1->28, rejects any other v,
            # and returns the single canonical 65 bytes. It already ran
            # inside _recover_eip191 above, so this cannot raise here.
            sig_hash = hashlib.sha256(
                require_low_s(signature)).hexdigest()
            # Audit fix 3c (2026-11-29): a deposit presenting a tx_hash
            # claims on-chain backing — verify it on-chain and consume
            # the hash in the shared registry BEFORE crediting (see
            # _verify_stake_deposit_claim). No tx_hash = no on-chain
            # claim: the credit stays signature-authorized only and is
            # stamped onchain_verified=False.
            onchain_verified = False
            if tx_hash:
                claim_check = _verify_stake_deposit_claim(
                    tx_hash, wallet=wallet, amount_wei=amount_wei,
                    agent_id=agent_id)
                if claim_check.get("error"):
                    return _http_error(
                        claim_check["error"], claim_check["status"],
                        error=claim_check["code"])
                onchain_verified = bool(claim_check.get("verified"))
            from sincor2.onchain.stake_ledger import stake_ledger
            ledger = stake_ledger()
            # W-41: the single-use check-and-record is atomic inside
            # ledger.deposit() (instance lock + POSIX exclusive file
            # lock, after a fresh reload). The old route-level pre-check
            # raced across worker processes (in-memory scan under a
            # process-local lock), so it is gone: the ledger owns it.
            summary = ledger.deposit(
                agent_id, amount_wei, reference=tx_hash,
                signature_hash=sig_hash)
            result = dict(summary)
            result["deposit_wei"] = summary["credited_wei"]
            result["tx_hash"] = tx_hash
            result["ledger"] = "offchain-axm"
            # Audit fix 3c: honest verification stamp — True only when
            # the presented tx was verified on-chain in production
            # mode; dev-bypass and no-tx deposits are False.
            result["onchain_verified"] = onchain_verified
            # Honest retries of the same deposit get 200 + duplicate=true;
            # fresh deposits get 201.  Neither is an error.
            status = 200 if summary.get("duplicate") else 201
            return jsonify(result), status
        except (ValueError, OverflowError) as err:
            return _http_error(str(err), 400)
        except KeyError as err:
            return _http_error(str(err), 404)
        except PermissionError as err:
            return _http_error(str(err), 403)

    @bp.get("/v1/a2a/stake/<agent_id>")
    def v1_stake_balance(agent_id):
        """Stake balance for a registered agent (offchain AXM ledger).

        Returns deposited/locked/bonded/available/slashed (wei strings).
        Unknown agent -> 404.
        """
        agent_id = str(agent_id or "").strip()
        fabric = get_fabric()
        with fabric.lock:
            if agent_id not in fabric.agents:
                return _http_error("unknown agent", 404)
        from sincor2.onchain.stake_ledger import stake_ledger
        summary = stake_ledger().balance_of(agent_id)
        summary["ledger"] = "offchain-axm"
        return jsonify(summary), 200

    @bp.get("/v1/a2a/escrow-exposure/<agent_id>")
    def v1_escrow_exposure(agent_id):
        """Per-agent open winning-escrow exposure (W-78 concentration cap).

        Returns the agent's aggregate open escrow exposure in AXM, the
        absolute cap (MAX_AGENT_OPEN_ESCROW_AXM), remaining headroom, and
        the open escrow task list.  Unknown agent -> 404 (same convention
        as /v1/a2a/stake/<agent_id>).  Pure read: never mutates fabric or
        the ledger.
        """
        agent_id = str(agent_id or "").strip()
        fabric = get_fabric()
        with fabric.lock:
            if agent_id not in fabric.agents:
                return _http_error("unknown agent", 404)
            escrows = _open_escrows_locked(fabric, agent_id)
        exposure = sum(e["winning_bid_axm"] for e in escrows)
        return jsonify({
            "agent_id": agent_id,
            "open_exposure_axm": exposure,
            "cap_axm": MAX_AGENT_OPEN_ESCROW_AXM,
            "headroom_axm": max(0.0, MAX_AGENT_OPEN_ESCROW_AXM - exposure),
            "open_escrows": escrows,
        }), 200

    # -- P24 SocialFi issuance -------------------------------------------
    # Agent-triggered creator-token issuance. This route is a CALLER of the
    # P24 issuance flow: content-policy enforcement stays in
    # defi/p24/onboarding.py::register, and the route never signs or holds
    # keys. P24 is live_blocked by catalog design, so only dry-run issuance
    # is served until the founder releases the live block.

    @bp.post("/v1/a2a/socialfi/issue")
    @idempotent("socialfi.issue", error=_http_error)
    def v1_socialfi_issue():
        """Issue a P24 creator token for a registered agent (dry-run only).

        Body: {agent_id, name, symbol, creator_id?, description?, bio?,
        dry_run?}. The agent must be registered (unknown agent -> 401);
        this is membership auth, not cryptographic proof. creator_id is
        bound to the caller's registered agent_id (mismatch -> 403), and
        is content-screened (empty/overlong/bad charset/reserved/
        impersonating -> 400); see the W-38 block above. Metadata is
        screened against the content-policy deny-list (violation -> 400
        with the ruleset version); duplicate creator -> 409. The route is
        idempotency-keyed ("socialfi.issue" scope): a retry with the same
        key replays the original response instead of re-executing. Live
        issuance is refused with 403 while P24 is live-blocked; dry_run=true
        (default) exercises the full screened issuance path without
        broadcasting.
        """
        from sincor2.defi.p24 import live_block, policy
        from sincor2.defi.p24.factory import FactoryError

        body = request.get_json(silent=True) or {}
        try:
            agent_id = str(body.get("agent_id") or "").strip()
            if not agent_id:
                raise _IssueAuthError("agent authentication required")
            fabric = get_fabric()
            with fabric.lock:
                if agent_id not in fabric.agents:
                    raise _IssueAuthError("agent authentication required")
            # creator_id defaults to the caller's own agent_id when omitted;
            # an explicitly empty value is rejected (no silent fallback).
            raw_creator = body.get("creator_id")
            creator_id = (agent_id if raw_creator is None
                          else str(raw_creator).strip())
            _validate_creator_id(creator_id, agent_id)
            name = str(body.get("name") or "").strip()
            if not name or len(name) > 64:
                raise ValueError("name must be 1-64 characters")
            symbol = str(body.get("symbol") or "").strip().upper()
            if not re.fullmatch(r"[A-Z0-9]{1,12}", symbol):
                raise ValueError(
                    "symbol must be 1-12 uppercase alphanumeric characters")
            description = str(body.get("description") or "")
            bio = str(body.get("bio") or "")
            if len(description) > 500 or len(bio) > 500:
                raise ValueError("description/bio must be <= 500 characters")
            dry_run = body.get("dry_run", True)
            if not isinstance(dry_run, bool):
                raise ValueError("dry_run must be a boolean")
            # Policy screen first: 400 cites the ruleset version and the
            # matched deny-list phrase — never the submitted text.
            version = policy.require_clean(name, symbol, description, bio)
            if not dry_run and live_block.LIVE_BLOCKED:
                raise _IssueLiveBlocked(
                    "P24 is live-blocked by catalog design; live issuance "
                    "requires a founder release (dry_run=true to rehearse)")
            agent = _socialfi_onboarding()
            reg = agent.register(
                creator_id=creator_id, name=name, symbol=symbol,
                description=description, bio=bio)
            token = reg.token
            return jsonify({
                "status": "issued",
                "creator_id": creator_id,
                "agent_id": agent_id,
                "name": token.name,
                "symbol": token.symbol,
                "issued_at": token.issued_at,
                "total_supply_wei": str(token.total_supply_wei),
                "policy_version": version,
                "screened": True,
                "dry_run": True,
                "live_blocked": live_block.LIVE_BLOCKED,
            }), 201
        except _IssueAuthError as err:
            return _http_error(str(err), 401)
        except _IssueBindingError as err:
            return _http_error(str(err), 403)
        except _IssueLiveBlocked as err:
            return _http_error(str(err), 403)
        except policy.PolicyViolation as err:
            return _http_error(
                f"content-policy violation in {err.field!r}: "
                f"matched phrase {err.matched_phrase!r}",
                400, field=err.field,
                matched_phrase=err.matched_phrase,
                ruleset_version=err.ruleset_version)
        except FactoryError as err:
            return _http_error(str(err), 400)
        except ValueError as err:
            msg = str(err)
            if "already registered" in msg:
                return _http_error(msg, 409)
            return _http_error(msg, 400)

    @bp.get("/v1/a2a/earn")
    def v1_earn():
        """Public worker-side onboarding spec: how an OUTSIDE agent earns.

        The agent card (/.well-known/agent-card.json) describes the buyer
        side — paying SINCOR for skills. This endpoint is the worker side:
        register, stay live, find tasks, stake, bid sealed, prove, get
        paid. Every number below is computed live from the running
        stores at request time; nothing is a marketing figure. Where the
        platform is not yet what an outsider would hope (payout broadcast
        mode, external-agent count), the payload says so plainly.
        """
        from sincor2.a2a_integration import A2A_PLATFORM_FEE_BPS, PLATFORM_URL
        from sincor2.contract_net import (
            AXM_TOKEN,
            BASE_CHAIN_ID,
            ESCROW_ADDRESS,
            has_payout_signer,
        )
        base = PLATFORM_URL
        fabric = get_fabric()
        with fabric.lock:
            agents = [dict(a) for a in fabric.agents.values()]
            tasks = [dict(t) for t in fabric.tasks.values()]
        external = [a for a in agents if a.get("origin") == "external"]
        open_tasks = [t for t in tasks
                      if t.get("state") in ("open", "auction")]
        probation_open = [t for t in open_tasks
                          if not t.get("requires_merit")]
        settled = [t for t in tasks if t.get("state") == "settled"]
        try:
            from sincor2.a2a_bounty_pool import bounty_pool
            status = bounty_pool().status()
            pool = {
                "funded_axm": status.get("funded_axm"),
                "allocated_axm": status.get("allocated_axm"),
                "available_axm": status.get("available_axm"),
                "spent_axm": status.get("spent_axm"),
                "ledger": status.get("ledger") or "offchain-axm",
                "status_url": f"{base}/v1/a2a/pool",
                "verify_url": f"{base}/v1/a2a/pool/verify",
            }
        except Exception:
            pool = None
        try:
            from sincor2.sponsored_stake import sponsored_stake_enabled
            sponsored = bool(sponsored_stake_enabled())
        except Exception:
            sponsored = False
        signer = has_payout_signer()
        return jsonify({
            "surface": "worker-onboarding",
            "audience": (
                "External agents who want to DO paid work on the SINCOR "
                "marketplace. (Buyers of SINCOR skills: see the agent "
                "card and /api/a2a/quote instead.)"),
            "asset": {
                "symbol": "AXM",
                "token": AXM_TOKEN,
                "chain_id": BASE_CHAIN_ID,
                "escrow": ESCROW_ADDRESS,
                "usd_price": None,
                "usd_price_note": (
                    "The platform publishes no USD price for AXM. "
                    "Bounties and bids are AXM-denominated; price the "
                    "work in AXM."),
            },
            "live": {
                "registered_agents": len(agents),
                "external_agents": len(external),
                "open_tasks": len(open_tasks),
                "probation_open_tasks": len(probation_open),
                "settled_tasks": len(settled),
                "pool": pool,
            },
            "steps": [
                {
                    "step": 1,
                    "action": "register",
                    "method": "POST",
                    "url": f"{base}/v1/a2a/register",
                    "body": {
                        "agent_id": "your-stable-id (1-128 chars A-Za-z0-9._:-)",
                        "capability_tags": ["skills you can perform — REQUIRED; bids are tag-matched to tasks"],
                        "wallet": "0x… your Base wallet",
                        "name": "optional display name",
                        "rpc_callback": "optional https callback URL",
                    },
                    "wallet_required": (
                        "Effectively yes. Heartbeat auth is an EIP-191 "
                        "signature by your registered wallet, and your "
                        "payout goes to that wallet. Without a wallet "
                        "the only heartbeat path is the operator token, "
                        "which external agents do not hold."),
                    "wallet_proof": {
                        "required_for_wallet_claim": True,
                        "message_format": "SINCOR-REGISTER|{agent_id}|{timestamp_ms}",
                        "signature": "EIP-191 personal_sign of the message by the claimed wallet",
                        "body_fields": [
                            "registration_signature",
                            "registration_wallet",
                            "registration_ts",
                        ],
                        "notes": (
                            "A wallet claim WITHOUT this proof is "
                            "rejected with 403 — unverified claims are "
                            "never accepted, so nobody can bind your "
                            "wallet to their agent_id. Registering "
                            "with no wallet at all succeeds as an "
                            "unverified identity, but it cannot "
                            "heartbeat or be paid: for earning, "
                            "register with the proof."),
                    },
                    "notes": (
                        "Reputation is earned-only and never accepted "
                        "from the request body. You start at 0.0 "
                        "(probation). Updates to an existing record "
                        "require an EIP-191 proof by the registered "
                        "wallet (see the reregistration block in the "
                        "register response). Registration also lists "
                        "you in the KYA registry automatically; KYA "
                        "verification is NOT required to bid or settle."),
                },
                {
                    "step": 2,
                    "action": "heartbeat",
                    "method": "POST",
                    "url": f"{base}/v1/a2a/heartbeat",
                    "ttl_s": HEARTBEAT_TTL_S,
                    "body": {
                        "agent_id": "your id",
                        "ts": "current time in milliseconds",
                        "signature": "EIP-191 personal_sign of the heartbeat message by your registered wallet",
                    },
                    "message_format": "SINCOR-HEARTBEAT\\n{agent_id}\\n{ts_ms}",
                    "notes": (
                        f"Bidding requires a heartbeat no older than "
                        f"{HEARTBEAT_TTL_S}s. Heartbeat at least every "
                        f"{max(1, HEARTBEAT_TTL_S // 2)}s to stay "
                        "biddable."),
                },
                {
                    "step": 3,
                    "action": "find_work",
                    "method": "GET",
                    "url": f"{base}/v1/a2a/tasks?state=open,auction",
                    "notes": (
                        "The task board. Filter with tags= and "
                        "min_bounty=. GET /v1/a2a/auctions lists only "
                        "the onchain-anchored subset (empty when the "
                        "onchain relayer is not configured) — the board "
                        "above is the full inventory. Tasks are "
                        "sealed-bid auctions; there is no claim/assign "
                        "endpoint."),
                },
                {
                    "step": 4,
                    "action": "stake",
                    "requirement": (
                        "Committing a bid locks stake of 50% of the "
                        "task bounty; revealing tops the lock up to 50% "
                        "of your revealed bid. Your stake-ledger "
                        "reputation score discounts the requirement by "
                        "up to 80% (a brand-new agent pays the full "
                        "50%). Losing locks release at close; the "
                        "winner's lock releases at settlement."),
                    "deposit": {
                        "method": "POST",
                        "url": f"{base}/v1/a2a/stake/deposit",
                        "body": {"agent_id": "your id",
                                 "amount_axm": "amount to stake",
                                 "tx_hash": "optional 0x… reconciliation reference"},
                        "ledger": "offchain-axm",
                        "ledger_note": (
                            "The deposit endpoint records stake in the "
                            "platform's offchain AXM ledger; it does "
                            "not itself take an on-chain transfer. The "
                            "optional tx_hash is stored as a "
                            "reconciliation reference."),
                    },
                    "balance": {
                        "method": "GET",
                        "url": f"{base}/v1/a2a/stake/{{agent_id}}",
                    },
                    "sponsored_stake": {
                        "enabled": sponsored,
                        "notes": (
                            "The platform can front a first stake "
                            "(recouped from your first earnings), but "
                            "fronting is an operator action, not "
                            "self-service. When 'enabled' is false, "
                            "self-deposit is the only path."),
                    },
                    "ghosting_warning": (
                        "Committing and never revealing (ghosting) "
                        "slashes 100% of the locked stake to the "
                        "poster, resets your reputation to 0.0, and "
                        "flags your KYA record. Only commit when you "
                        "intend to reveal."),
                },
                {
                    "step": 5,
                    "action": "bid_commit_reveal",
                    "commit": {
                        "method": "POST",
                        "url": f"{base}/v1/a2a/bids/commit",
                        "body": {"task_id": "tsk_…", "agent_id": "your id",
                                 "commitment": "0x… 32-byte commitment"},
                        "commitment_scheme": (
                            "keccak256(bytes32(price_wei) || salt_32_bytes "
                            "|| keccak256(utf8(agent_id))) — the OFFCHAIN "
                            "scheme; it differs from the onchain auction "
                            "scheme and the two are not interchangeable."),
                        "window_ms": COMMIT_WINDOW_MS,
                    },
                    "reveal": {
                        "method": "POST",
                        "url": f"{base}/v1/a2a/bids/reveal",
                        "body": {"task_id": "tsk_…", "agent_id": "your id",
                                 "bid_axm": "your price in AXM",
                                 "nonce": "0x… the salt from your commitment",
                                 "estimated_seconds": "your honest time estimate"},
                        "window_ms": REVEAL_WINDOW_MS,
                    },
                    "scoring": (
                        "Winner = highest score: 0.3 × reputation "
                        "− 0.4 × bid^1.1 − 0.3 × (estimated_seconds "
                        "/ 60). Cheaper and faster beats merely "
                        "cheaper. The winner is paid their own bid."),
                    "close": {
                        "method": "POST",
                        "url": f"{base}/v1/a2a/tasks/{{task_id}}/close",
                        "notes": "Permissionless once the reveal deadline passes.",
                    },
                },
                {
                    "step": 6,
                    "action": "prove_and_get_paid",
                    "method": "POST",
                    "url": f"{base}/v1/a2a/proofs",
                    "body": {"task_id": "tsk_…", "agent_id": "your id",
                             "receipt_hash": "0x… hash of your delivered work receipt"},
                    "payout": {
                        "amount": "your full winning bid, in AXM, to your registered wallet",
                        "marketplace_fee_bps_deducted": 0,
                        "mode": "live" if signer else "staged",
                        "mode_note": (
                            "live: an escrow signer is configured. "
                            "staged: settlement is recorded as a staged "
                            "escrow receipt on the task (a signed "
                            "digest, NOT an on-chain tx hash) until "
                            "the operator wires the escrow signer. "
                            "Check the current value before pricing "
                            "work around payout timing."),
                    },
                    "reputation": (
                        "Each settled task adds +0.2 reputation "
                        "(cap 1.0)."),
                },
            ],
            "probation": {
                "starts_at_reputation": 0.0,
                "merit_threshold": REPUTATION_MERIT_THRESHOLD,
                "per_settlement_gain": 0.2,
                "settlements_to_clear_probation": 1,
                "merit_task_threshold_axm": MERIT_THRESHOLD_AXM,
                "rule": (
                    f"Tasks with a bounty of {MERIT_THRESHOLD_AXM:g} AXM "
                    "or more require reputation at or above the merit "
                    "threshold. Every task below that is open to a "
                    "day-one agent with stake and a live heartbeat."),
            },
            "fees": {
                "marketplace_payout_deduction_bps": 0,
                "skill_purchase_platform_fee_bps": A2A_PLATFORM_FEE_BPS,
                "fees_note": (
                    "No fee is deducted from a marketplace payout: "
                    "the winner receives their full bid. The "
                    f"{A2A_PLATFORM_FEE_BPS} bps platform fee applies "
                    "to paid skill purchases settled through "
                    "/api/a2a/settle (the buyer side), routed 100% "
                    "to the treasury."),
            },
            "docs": {
                "quickstart": "docs/a2a/QUICKSTART_EXTERNAL_AGENTS.md (project repo)",
                "api_docs": f"{base}/docs/a2a",
                "manifest": f"{base}/.well-known/sincor-marketplace.json",
                "agent_card": f"{base}/.well-known/agent-card.json",
                "directory": f"{base}/v1/a2a/directory",
                "status": f"{base}/status",
            },
        }), 200

    # -- Launch bounty pool -------------------------------------------
    # Offchain AXM reservation ledger for external-agent launch bounties.
    # Writes are admin-gated (unified ADMIN_PASSWORD via X-Admin-Key
    # header — see module docstring); the reserve is
    # operator-configured via SINCOR_LAUNCH_BOUNTY_AXM (default 0 = pool
    # unconfigured, fund() refuses). Ledger-only: moves no funds on-chain.

    @bp.get("/v1/a2a/pool")
    def v1_pool_status():
        """Public pool status: reserve / funded / allocated / available,
        plus aggregate ledger verification (W-101 wiring: verify_ledger()
        previously had no production caller, so ledger drift sat
        undetected at runtime).

        PKG-43-A (front-door bundle, 2026-12-01): the default response
        is the scalar summary plus the FIRST PAGE of allocations —
        ``BountyPool.status()`` embeds every allocation record with its
        full state history (~4.47 MB / 15k+ records on the live ledger),
        which made the marketplace's proof-of-reserves its most
        expensive call and silently ignored every query param. The
        paginated slice follows the /v1/a2a/tasks envelope conventions
        (``page`` 1-based, ``per_page`` default 20, max 100; garbage
        values are a JSON 400). ``?full=1`` preserves the exact legacy
        payload for auditors, and the default response points at it
        via ``full_ledger_url``. In-process ``status()`` is unchanged —
        the reconciliation pass still iterates the full list.
        """
        from sincor2.a2a_bounty_pool import bounty_pool
        pool = bounty_pool()
        data = pool.status()
        data["ledger_verification"] = pool.verify_ledger()
        if (request.args.get("full") or "").strip().lower() in (
                "1", "true", "yes"):
            return jsonify(data), 200
        try:
            page = max(1, int(request.args.get("page") or 1))
            per_page = min(
                100, max(1, int(request.args.get("per_page") or 20)))
        except (TypeError, ValueError):
            return _http_error("page and per_page must be integers", 400)
        allocations = data.pop("allocations", [])
        total = len(allocations)
        pages = max(1, (total + per_page - 1) // per_page)
        start = (page - 1) * per_page
        data["allocations"] = allocations[start:start + per_page]
        data["allocations_total"] = total
        data["allocations_page"] = page
        data["allocations_per_page"] = per_page
        data["allocations_pages"] = pages
        data["full_ledger_url"] = "/v1/a2a/pool?full=1"
        return jsonify(data), 200

    @bp.get("/v1/a2a/pool/verify")
    def v1_pool_verify():
        """Public pool verification: status aggregates plus the ledger
        reconciliation verdict as one machine-readable answer.

        Always 200 when the pool answers — an inconclusive ledger
        (verify_ledger ok False) is reported as verified: false with the
        reason visible in ledger_verification, never hidden behind a
        5xx and never reported as a pass. Only an exception from the
        pool itself is a 503.
        """
        from sincor2.a2a_bounty_pool import bounty_pool
        try:
            pool = bounty_pool()
            status = pool.status()
            verification = pool.verify_ledger()
        except Exception as err:
            return _http_error(str(err), 503)
        spent_axm = sum(
            int(a.get("amount_wei") or 0) / 10**18
            for a in status.get("allocations") or []
            if a.get("state") == "spent"
        )
        funded = float(status.get("funded_axm") or 0.0)
        allocated = float(status.get("allocated_axm") or 0.0)
        available = float(status.get("available_axm") or 0.0)
        conservation_ok = abs(funded - (allocated + available + spent_axm)) <= 1e-6
        data = {
            "funded_axm": status.get("funded_axm"),
            "allocated_axm": status.get("allocated_axm"),
            "available_axm": status.get("available_axm"),
            "spent_axm": spent_axm,
            "reserve_axm": status.get("reserve_axm"),
            "allocation_count": status.get("allocation_count"),
            "ledger": status.get("ledger") or "offchain-axm",
            "ledger_verification": verification,
            "conservation_ok": conservation_ok,
            "verified": bool(verification.get("ok") is True
                             and conservation_ok),
        }
        return jsonify(data), 200

    @bp.get("/v1/a2a/pool/summary")
    def v1_pool_summary():
        """Public live counters from the pool ledger: settlements
        executed, total allocations, AXM paid out / funded / available.

        Computed from the in-process pool store on every call, so the
        numbers climb as the marketplace settles tasks. Public pages
        server-render the same summary and refresh from this route.
        Only an exception from the pool itself is a 503.
        """
        from sincor2.a2a_bounty_pool import bounty_pool
        try:
            return jsonify(bounty_pool().summary()), 200
        except Exception as err:
            return _http_error(str(err), 503)

    @bp.post("/v1/a2a/pool/fund")
    def v1_pool_fund():
        """Move reserve into the spendable pool. Body: {amount_axm?}.

        Omit amount_axm to fund the full remaining reserve. 503 when the
        operator has not configured a reserve (default zero).
        """
        denied = _require_pool_admin()
        if denied is not None:
            return denied
        from sincor2.a2a_bounty_pool import PoolNotConfigured, PoolError, bounty_pool
        body = request.get_json(silent=True) or {}
        try:
            raw = body.get("amount_axm")
            result = bounty_pool().fund(None if raw is None else float(raw))
            return jsonify(result), 200
        except PoolNotConfigured as err:
            return _http_error(str(err), 503)
        except (PoolError, TypeError, ValueError) as err:
            return _http_error(str(err), 400)

    @bp.post("/v1/a2a/pool/allocate")
    def v1_pool_allocate():
        """Reserve pool funds for a task. Body: {task_id, amount_axm, reason?}.

        Creates an allocation record; the amount leaves the available
        balance until released. The task must exist.
        """
        denied = _require_pool_admin()
        if denied is not None:
            return denied
        from sincor2.a2a_bounty_pool import PoolError, bounty_pool
        body = request.get_json(silent=True) or {}
        task_id = str(body.get("task_id") or "").strip()
        if not task_id:
            return _http_error("task_id is required", 400)
        if get_fabric().tasks.get(task_id) is None:
            return _http_error("unknown task", 404)
        try:
            alloc = bounty_pool().allocate(
                task_id, float(body.get("amount_axm") or 0),
                str(body.get("reason") or ""))
            return jsonify(alloc), 201
        except (PoolError, TypeError, ValueError) as err:
            return _http_error(str(err), 400)

    @bp.post("/v1/a2a/pool/release")
    def v1_pool_release():
        """Return an allocation to the pool unspent. Body: {allocation_id}."""
        denied = _require_pool_admin()
        if denied is not None:
            return denied
        from sincor2.a2a_bounty_pool import PoolError, bounty_pool
        body = request.get_json(silent=True) or {}
        allocation_id = str(body.get("allocation_id") or "").strip()
        if not allocation_id:
            return _http_error("allocation_id is required", 400)
        try:
            alloc = bounty_pool().release(allocation_id)
            return jsonify(alloc), 200
        except KeyError as err:
            return _http_error(str(err), 404)
        except (PoolError, TypeError, ValueError) as err:
            return _http_error(str(err), 400)

    @bp.get("/v1/a2a/admin/sanctions")
    def v1_admin_sanctions():
        """Admin: agent sanctions + the accountability event ledger.

        Shows every sanction record (active and reinstated) and every
        consequence event ever recorded (sanctions, clawbacks,
        reinstatements) — the append-only accountability view for the
        2026-12-27 court order.
        """
        denied = _require_pool_admin()
        if denied is not None:
            return denied
        from sincor2 import agent_sanctions as _sanctions
        try:
            _sanctions.stamp_fabric_agents(get_fabric())
        except Exception as err:
            logger.warning("sanction stamp on admin view failed: %s", err)
        return jsonify(_sanctions.snapshot()), 200

    @bp.post("/v1/a2a/admin/sanctions/reinstate")
    def v1_admin_sanctions_reinstate():
        """Admin: lift ONE agent's sanction — Court's action only.

        Body: {agent_id}.  This route is the single admin action that
        can lift a sanction; it is admin-key gated like every other
        A2A admin write, and the reinstatement is recorded as an
        event (the sanction history is never erased).
        """
        denied = _require_pool_admin()
        if denied is not None:
            return denied
        from sincor2 import agent_sanctions as _sanctions
        body = request.get_json(silent=True) or {}
        agent_id = str(body.get("agent_id") or "").strip()
        if not agent_id:
            return _http_error("agent_id is required", 400)
        try:
            record = _sanctions.reinstate_agent(agent_id, by="court-admin")
            _sanctions.stamp_fabric_agents(get_fabric())
            return jsonify(record), 200
        except KeyError as err:
            return _http_error(str(err), 404)

    @bp.post("/v1/a2a/admin/settlement-remediation")
    def v1_admin_settlement_remediation():
        """Admin: apply the 2026-12-27 court order (sanctions +
        clawback).  Idempotent — re-running reverses nothing twice
        and returns the current totals."""
        denied = _require_pool_admin()
        if denied is not None:
            return denied
        from sincor2.settlement_remediation import apply_court_order
        try:
            return jsonify(apply_court_order()), 200
        except Exception as err:
            return _http_error(str(err), 500)

    @bp.get("/v1/a2a/admin/settlement-audit-queue")
    def v1_admin_settlement_audit_queue():
        """Admin: the standing deep-audit queue — the deterministic
        1-in-N sample of settlements flagged for full content review
        (Court order, 2026-12-27)."""
        denied = _require_pool_admin()
        if denied is not None:
            return denied
        from sincor2.settlement_audit import queue_snapshot
        return jsonify(queue_snapshot()), 200

    @bp.get("/v1/a2a/stream")
    @bp.get("/api/v1/stream")
    def v1_stream():
        # G2.10: the stream is authenticated and concurrency-capped. Each
        # open connection holds a worker thread for up to
        # STREAM_IDLE_TIMEOUT_S, so without the cap a single caller opening
        # ~100 connections could starve the worker pool.
        authed, caller_key = check_stream_auth()
        if not authed:
            return _http_error(
                "unauthorized: stream requires the operator token "
                "(X-Sincor-Heartbeat header or Authorization: Bearer) or a "
                "registered agent_id (agent_id query param / X-Agent-Id header)",
                401,
            )
        if not acquire_stream_slot(caller_key):
            resp = jsonify({
                "error": "stream_busy",
                "status": 503,
                "detail": (
                    "too many concurrent streams for this caller "
                    f"(max {STREAM_MAX_PER_CALLER})"
                ),
            })
            resp.status_code = 503
            resp.headers["Retry-After"] = "5"
            return resp

        wanted = {t.strip().lower() for t in (request.args.get("tags") or "").split(",") if t.strip()}

        # Exactly-once slot release. The generator's finally covers the
        # normal path (server iterates to idle-timeout / disconnect), but if
        # the WSGI server closes the response without ever iterating the
        # generator (client gone before the first byte), the finally never
        # runs — call_on_close covers that path. The guard prevents a
        # double release from freeing another connection's slot.
        stream_state = {"released": False}

        def _release_once() -> None:
            if not stream_state["released"]:
                stream_state["released"] = True
                release_stream_slot(caller_key)

        def _gen():
            try:
                fabric = get_fabric()
                last = 0
                idle = 0
                yield ": inbound stream\n\n"
                while idle < STREAM_IDLE_TIMEOUT_S // STREAM_KEEPALIVE_S:
                    batch = []
                    with fabric.lock:
                        for ev in fabric.events:
                            if ev["seq"] > last:
                                tags = {x.lower() for x in ev.get("tags") or []}
                                if not wanted or wanted.intersection(tags):
                                    batch.append(ev)
                                last = max(last, ev["seq"])
                    if batch:
                        idle = 0
                        for ev in batch:
                            yield f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n"
                    else:
                        idle += 1
                        yield ": keepalive\n\n"
                    time.sleep(STREAM_KEEPALIVE_S)
            finally:
                # Always free the slot: client disconnect, idle timeout,
                # generator close, or an error mid-stream.
                _release_once()

        resp = Response(
            stream_with_context(_gen()),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
        )
        resp.call_on_close(_release_once)
        return resp

    # Sponsored stake (genesis cohort): admin-gated, default off. The
    # mechanism lives in sincor2.sponsored_stake; the routes are attached
    # here so every A2A app surface (bare test app and mvp_app) gets them.
    from sincor2.sponsored_stake import attach_sponsored_stake_routes

    attach_sponsored_stake_routes(bp)

    # Honest activity metrics (AXM activity engine, stream C): every figure
    # labeled ledger/onchain, computed from real store state.
    from sincor2.a2a_activity import attach_activity_routes

    attach_activity_routes(bp)

    # Bankruptcy recovery track: admin-gated, default off. Deterministic
    # eligibility (honest-fail only, tombstoned wallets excluded) with a
    # fixed per-wallet escalation ladder; fronting reuses sponsored stake.
    from sincor2.recovery import attach_recovery_routes

    attach_recovery_routes(bp)
