"""Contract-Net auction helpers + sync evaluator.

Score = (0.3 * Reputation) - (0.4 * bid^1.1) - (0.3 * minutes)
Higher score wins. Cheaper + faster + more reputable.

This module serves two consumer groups with different trust levels:

- Live A2A inbound task-auction path (``a2a_inbound.py``,
  ``a2a_inbound_ext.py``, ``a2a_inbound_market.py``): uses the
  module-level helpers only — ``calculate_bid_score`` (bid ranking in
  ``a2a_inbound_market.py``), ``stage_payout`` (payout staging), and
  ``probe_base_chain`` / ``BASE_CHAIN_ID`` / ``ESCROW_ADDRESS``
  (chain registration and probe). Reputation fed into
  ``calculate_bid_score`` on this path comes from the agent record.
- ``ContractNetEvaluator`` (the sync evaluator class) is LEGACY /
  internal: retained for the TOA self-improvement loop
  (``wardrobe/self_improve.py``) and tests. It reads bids and reputation
  from the store with no signature verification, so it is only safe with
  the in-process ``MemoryHashStore``. Passing any other store requires
  explicit ``allow_external_store=True`` opt-in (see
  ``ContractNetEvaluator.__init__``).

Money-path canonical implementation:
- ``marketplace.contract_net`` — sealed-bid Vickrey (the money path).
- ``sincor2.bidding_engine`` has no production callers.

Redis keys (when a Redis-like store is attached)
------------------------------------------------
task:{id}:meta     hash  status, assigned_agent, winning_bid_axm, ...
task:{id}:bids     hash  agent_id -> JSON {bid_amount, estimated_seconds}
agent:{id}:stats   hash  reputation
Pub/Sub            tasks:broadcast
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger("ContractNetEvaluator")

AUCTION_EVENTS_CHANNEL = "auction:events"
TASK_BROADCAST_CHANNEL = "tasks:broadcast"
BASE_CHAIN_ID = 8453
ESCROW_ADDRESS = os.environ.get(
    "ESCROW_ADDRESS", "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
)
AXM_TOKEN = os.environ.get("AXM_TOKEN", "0x4c3fb66f14fbaa2088c9ae91017ba770da53715a")
DEFAULT_BASE_RPC = "https://base-rpc.publicnode.com"
_SIGNER_ENV = ("ESCROW_SIGNER_KEY", "PAYOUT_PRIVATE_KEY", "BASE_SIGNER_KEY")


def resolve_base_rpc() -> str:
    return (os.environ.get("BASE_RPC") or os.environ.get("BASE_RPC_URL") or DEFAULT_BASE_RPC).strip()


def has_payout_signer() -> bool:
    return any((os.environ.get(name) or "").strip() for name in _SIGNER_ENV)


_PROBE_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}


def probe_base_chain(timeout: int = 4) -> Dict[str, Any]:
    """JSON-RPC read against Base. No web3 extra required."""
    from urllib import error as urllib_error
    from urllib import request as urllib_request

    env = (os.environ.get("ENVIRONMENT") or os.environ.get("FLASK_ENV") or "").lower()
    if env in ("test", "ci"):
        return {
            "ok": False,
            "rpc": "skipped",
            "chain_id": None,
            "axm_code": False,
            "token": AXM_TOKEN,
            "escrow": ESCROW_ADDRESS,
        }

    now = time.time()
    cached = _PROBE_CACHE.get("data")
    if cached and now - float(_PROBE_CACHE.get("ts") or 0) < 30:
        return cached

    url = resolve_base_rpc()
    result: Dict[str, Any] = {
        "ok": False,
        "rpc": DEFAULT_BASE_RPC if url == DEFAULT_BASE_RPC else "custom",
        "chain_id": None,
        "axm_code": False,
        "token": AXM_TOKEN,
        "escrow": ESCROW_ADDRESS,
    }

    def _call(method: str, params: list) -> Any:
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib_request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "SINCOR2-contract-net/1.0",
            },
        )
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode())
        return body.get("result")

    try:
        chain_id = _call("eth_chainId", [])
        result["chain_id"] = chain_id
        code = _call("eth_getCode", [AXM_TOKEN, "latest"]) or "0x"
        result["axm_code"] = isinstance(code, str) and len(code) > 4
        result["ok"] = str(chain_id).lower() in ("0x2105", "8453") and result["axm_code"]
    except (urllib_error.URLError, TimeoutError, ValueError, OSError) as err:
        result["error"] = str(err)
    _PROBE_CACHE["ts"] = now
    _PROBE_CACHE["data"] = result
    return result


def calculate_bid_score(bid_axm: float, time_est_sec: int, reputation: float) -> float:
    """Higher score wins. Cheaper + faster + more reputable."""
    cost_penalty = 0.4 * (float(bid_axm) ** 1.1)
    time_penalty = 0.3 * (float(time_est_sec) / 60.0)
    reputation_bonus = 0.3 * float(reputation)
    return reputation_bonus - cost_penalty - time_penalty


def stage_payout(
    *,
    agent_id: str,
    wallet: str,
    amount_axm: float,
    task_id: str,
    receipt_hash: str,
) -> Dict[str, Any]:
    """AXM escrow receipt.

    Reads Base via the public RPC by default. Broadcast stays staged until a
    signer key is present — we will not send a live tx from a hashed fake.
    """
    live_signer = has_payout_signer()
    chain = probe_base_chain()
    staged: Dict[str, Any] = {
        "ok": True,
        "chain_id": BASE_CHAIN_ID,
        "token": AXM_TOKEN,
        "escrow": ESCROW_ADDRESS,
        "agent_id": agent_id,
        "wallet": wallet,
        "amount_axm": amount_axm,
        "task_id": task_id,
        "receipt_hash": receipt_hash,
        "mode": "live" if live_signer else "staged",
        "rpc_ok": bool(chain.get("ok")),
        "rpc_chain_id": chain.get("chain_id"),
        "ts": int(time.time()),
        # Broadcast contract: a real broadcast path sets receipt["tx_hash"]
        # to the on-chain transaction hash. Until then this stays None, and
        # every payout surface must present "payout_staged" — never "paid".
        "tx_hash": None,
    }
    digest = hashlib.sha256(
        f"{task_id}:{wallet}:{amount_axm}:{receipt_hash}".encode()
    ).hexdigest()
    # NOTE: this is a staged digest, not a real on-chain transaction hash.
    # It must never be presented as one.
    staged["staged_tx_digest"] = "0x" + digest
    if live_signer:
        staged["note"] = "signer present — broadcast still requires Railway ESCROW_SIGNER_KEY wiring"
    return staged


def payout_broadcast_status(receipt: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Honest payout surface derived from a stage_payout receipt.

    A staged digest is NOT an on-chain transaction hash and must never be
    presented as one (it is 0x + 64 hex — shape-identical to a real tx
    hash). Only an actual broadcast — a real ``tx_hash`` on the receipt —
    earns ``"paid"`` / ``payout_tx``. Every other outcome is staged.

    Fail-closed on the hash shape: ``tx_hash`` must be exactly ``0x`` +
    64 hex characters. Garbage, truncated, whitespace-padded, or
    non-string values never earn ``"paid"``.
    """
    receipt = receipt or {}
    raw_hash = receipt.get("tx_hash")
    tx_hash = raw_hash if isinstance(raw_hash, str) else ""
    broadcasted = bool(re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash))
    if receipt.get("ok") and broadcasted:
        proof_status = "paid"
    elif receipt.get("ok"):
        proof_status = "payout_staged"
    else:
        proof_status = "rejected"
    return {
        "broadcasted": broadcasted,
        # Never echo an invalid hash back out as if it were one.
        "tx_hash": tx_hash if broadcasted else None,
        "staged_digest": receipt.get("staged_tx_digest"),
        "proof_status": proof_status,
    }


class MemoryHashStore:
    """Minimal Redis-hash + pubsub stand-in. Thread-safe, no extra deps."""

    def __init__(self) -> None:
        self._hashes: Dict[str, Dict[str, str]] = {}
        self._lock = threading.Lock()
        self.published: list[tuple[str, str]] = []

    def hgetall(self, key: str) -> Dict[str, str]:
        with self._lock:
            return dict(self._hashes.get(key, {}))

    def hget(self, key: str, field: str) -> Optional[str]:
        with self._lock:
            bucket = self._hashes.get(key) or {}
            return bucket.get(field)

    def hset(self, key: str, mapping: Optional[Dict[str, Any]] = None, **kwargs: Any) -> int:
        payload: Dict[str, Any] = {}
        if mapping:
            payload.update(mapping)
        payload.update(kwargs)
        with self._lock:
            bucket = self._hashes.setdefault(key, {})
            for field, value in payload.items():
                bucket[str(field)] = str(value)
            return len(payload)

    def publish(self, channel: str, payload: str) -> int:
        with self._lock:
            self.published.append((channel, payload))
        return 1


class ContractNetEvaluator:
    def __init__(
        self,
        store: Optional[Any] = None,
        *,
        allow_external_store: bool = False,
    ) -> None:
        # Bids and reputation are read from the store with no signature
        # verification, so this evaluator is only safe with the in-process
        # MemoryHashStore. A shared/external store (e.g. Redis) requires
        # explicit opt-in because anyone with write access could forge bids
        # or inflate reputation.
        if (
            store is not None
            and not isinstance(store, MemoryHashStore)
            and not allow_external_store
        ):
            raise ValueError(
                "ContractNetEvaluator bids are unauthenticated: external store "
                f"(got {type(store).__name__}) requires explicit opt-in via "
                "allow_external_store=True. For production auctions use "
                "marketplace.contract_net (sealed-bid Vickrey) or "
                "bidding_engine.BiddingEngine instead."
            )
        self.store = store or MemoryHashStore()

    def evaluate_task_bids(self, task_id: str) -> Optional[Dict[str, Any]]:
        bids_key = f"task:{task_id}:bids"
        meta_key = f"task:{task_id}:meta"
        meta = self.store.hgetall(meta_key)
        raw_bids = self.store.hgetall(bids_key)

        if not meta or meta.get("status") != "open":
            logger.warning("Task %s is not in open status for evaluation.", task_id)
            return None

        if not raw_bids:
            logger.info("No bids submitted for Task %s. Transitioning to expired.", task_id)
            self.store.hset(meta_key, status="expired")
            return None

        best_bidder: Optional[str] = None
        highest_score = float("-inf")
        winning_bid_data: Optional[Dict[str, Any]] = None

        for agent_id, raw_payload in raw_bids.items():
            try:
                bid = json.loads(raw_payload)
                rep_raw = self.store.hget(f"agent:{agent_id}:stats", "reputation")
                score = calculate_bid_score(
                    bid_axm=float(bid["bid_amount"]),
                    time_est_sec=int(bid["estimated_seconds"]),
                    reputation=float(rep_raw or 0.0),
                )
                if score > highest_score:
                    highest_score = score
                    best_bidder = agent_id
                    winning_bid_data = bid
            except Exception as err:
                logger.error(
                    "Error parsing bid from agent %s on task %s: %s",
                    agent_id,
                    task_id,
                    err,
                )

        if not best_bidder or not winning_bid_data:
            self.store.hset(meta_key, status="expired")
            return None

        mapping = {
            "status": "assigned",
            "assigned_agent": best_bidder,
            "winning_bid_axm": str(winning_bid_data["bid_amount"]),
            "assigned_at": str(int(time.time())),
        }
        event_payload = json.dumps(
            {
                "event": "task_assigned",
                "data": {
                    "task_id": task_id,
                    "assigned_agent": best_bidder,
                    "bid_axm": winning_bid_data["bid_amount"],
                    "estimated_seconds": winning_bid_data["estimated_seconds"],
                },
            }
        )
        self.store.hset(meta_key, mapping=mapping)
        self.store.publish(TASK_BROADCAST_CHANNEL, event_payload)
        logger.info("Task %s assigned to %s (score %.4f)", task_id, best_bidder, highest_score)
        return winning_bid_data

    def complete_task(
        self,
        task_id: str,
        receipt_hash: str,
        agent_wallet: Optional[str] = None,
    ) -> Dict[str, Any]:
        meta_key = f"task:{task_id}:meta"
        meta = self.store.hgetall(meta_key)
        if not meta or meta.get("status") != "assigned":
            return {"ok": False, "error": "not_assigned"}
        amount = float(meta.get("winning_bid_axm") or 0)
        agent = meta.get("assigned_agent") or ""
        # Audit fix 3d (2026-11-29): this legacy path stages payouts
        # directly, bypassing submit_proof — per the founder's
        # production-safety rule it first emits a deterministic
        # verification record from its own settlement state (task meta
        # present + assigned + winning bid recorded + receipt format +
        # artifact hash of the canonical meta), so no payout stages
        # anywhere without a verification record.
        if not (str(receipt_hash or "").startswith("0x")
                and len(str(receipt_hash)) >= 10):
            return {"ok": False, "error": "bad_receipt_hash"}
        if not meta.get("winning_bid_axm"):
            return {"ok": False, "error": "no_winning_bid"}
        artifact_hash = "0x" + hashlib.sha256(
            json.dumps(meta, sort_keys=True).encode()).hexdigest()
        from sincor2.proof_verification import (
            METHOD_LEGACY_STATE_CHECK, record_verification)
        verification = record_verification(
            task_id, agent, method=METHOD_LEGACY_STATE_CHECK,
            passed=True,
            checks=["task_meta_present", "status_assigned",
                    "winning_bid_recorded", "receipt_hash_format",
                    "artifact_hash_computed"],
            details={"artifact_hash": artifact_hash,
                     "receipt_hash": receipt_hash})
        receipt = stage_payout(
            agent_id=agent,
            wallet=agent_wallet or agent,
            amount_axm=amount,
            task_id=task_id,
            receipt_hash=receipt_hash,
        )
        receipt["verification"] = verification
        payout = payout_broadcast_status(receipt)
        payout_fields = {
            "status": "settled",
            "settled_at": str(int(time.time())),
        }
        if payout["broadcasted"]:
            payout_fields["payout_tx"] = payout["tx_hash"]
        else:
            # Claim-honesty: never store a staged digest under the
            # tx-shaped "payout_tx" field name.
            if payout["staged_digest"]:
                payout_fields["payout_staged_digest"] = payout["staged_digest"]
        self.store.hset(meta_key, mapping=payout_fields)
        self.store.publish(
            TASK_BROADCAST_CHANNEL,
            json.dumps(
                {
                    "event": "task_settled",
                    "data": {
                        "task_id": task_id,
                        "assigned_agent": agent,
                        "payout_axm": amount,
                        "staged_tx_digest": receipt.get("staged_tx_digest"),
                    },
                }
            ),
        )
        return receipt
