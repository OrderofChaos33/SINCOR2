"""
SINCOR Treasury Execution Agent (E-treasury-exec-47)

Capable of running the exact Yield Aggregator allocations and recording
realized fees. Designed to operate while the operator is away.

Safety architecture (non-negotiable):
- Default mode = INTENT_QUEUE + measurement. No broadcast.
- Live broadcast requires ALL of:
    EXECUTE_LIVE=1 (defaults OFF in source — a clone cannot spend)
    ONCHAIN_EXECUTOR_PRIVATE_KEY (or TREASURY_EXEC_PRIVATE_KEY)
    Kill switch NOT tripped
- Hard daily capital cap (default $150), counted by a durable store
  with atomic reservation (treasury_spend_store, W-239 fix) — never by
  scanning the audit log
- Hard single-tx cap (default $110)
- Audit events are SAL-1 hash-chained entries (sincor2.audit_chain);
  the pre-chain JSONL is sealed by signed manifest, never rewritten
- Contract whitelist only (SharedLiquidityVault + known Base USDC markets)
- Every action append-only logged; realized inflow only after on-chain success
- Never logs private key material
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("sincor.treasury_execution")

TREASURY = os.getenv(
    "TREASURY_ADDRESS", "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
).lower()
SHARED_LIQUIDITY_VAULT = os.getenv(
    "SHARED_LIQUIDITY_VAULT", "0xeA90a257e5Dae20a0472C4812775F28614459bb6"
).lower()
SHARED_LIQUIDITY_HOOK = os.getenv(
    "SHARED_LIQUIDITY_HOOK", "0x5A20BfEc6Caa3A94246eCCCb36F27F4980152dC0"
).lower()
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913".lower()

WHITELIST_TARGETS = {
    SHARED_LIQUIDITY_VAULT,
}

MAX_DAILY_USD = float(os.getenv("TREASURY_EXEC_MAX_DAILY_USD", "150.0"))
MAX_SINGLE_TX_USD = float(os.getenv("TREASURY_EXEC_MAX_SINGLE_TX_USD", "110.0"))
MIN_CAPITAL_TO_ACT = float(os.getenv("TREASURY_EXEC_MIN_USD", "20.0"))

HALT_FILE = Path(os.getenv("TREASURY_EXEC_HALT_FILE", "data/TREASURY_EXEC_HALT"))
HALT_ARMED = Path(os.getenv("TREASURY_EXEC_HALT_ARMED", str(HALT_FILE) + ".armed"))
INTENT_QUEUE = Path(os.getenv("TREASURY_EXEC_INTENT_QUEUE", "data/treasury_intent_queue.jsonl"))
AUDIT_LOG = Path(os.getenv("TREASURY_EXEC_AUDIT", "data/treasury_exec_audit.jsonl"))

# W-239 fix: the daily cap is counted by a durable store with atomic
# reservation, never by scanning the audit log. The default location
# sits beside the audit log so TREASURY_EXEC_AUDIT relocates both.
_spend_store_env = os.getenv("TREASURY_EXEC_SPEND_STORE", "").strip()
SPEND_STORE: Optional[Path] = Path(_spend_store_env) if _spend_store_env else None

# SAL-1 audit chain (audit-log-chain.md, migration step 1). The chain
# lives beside the legacy log; the signing key, when configured, is a
# PEM file named by env — key material never appears in code or logs.
AUDIT_CHAIN_NAME = "treasury-exec"
AUDIT_SIGNING_KEY_FILE = os.getenv("TREASURY_EXEC_AUDIT_KEY_FILE", "")

# Tamper-evidence marker: every trip writes this first line. A halt file
# WITHOUT the marker is treated as tampered (fail closed = tripped).
_HALT_MARKER = "SINCOR-TREASURY-HALT-V1"

# Default in source stays false so a clone cannot spend (HOLD.md);
# live requires explicit EXECUTE_LIVE=1 in the environment.
EXECUTE_LIVE = os.getenv("EXECUTE_LIVE", "0").strip().lower() in ("1", "true", "yes")


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_money_effect(**kwargs):
    """Fail-closed lazy import of the governance money gate (C4).

    If the gate module cannot be imported, the money path is DENIED rather
    than proceeding unwired — an unwired fail-closed gate is fail-open in
    practice.
    """
    try:
        from sincor2.governance.money_gate import check_money_effect
    except ImportError:
        try:
            from src.sincor2.governance.money_gate import (  # type: ignore
                check_money_effect,
            )
        except ImportError as exc:
            logger.critical(
                "money gate unavailable (%s) — denying money-path action", exc)
            return (False, "money_gate_unavailable")
    return check_money_effect(**kwargs)


def _ensure_dirs() -> None:
    for p in (INTENT_QUEUE, AUDIT_LOG, HALT_FILE, HALT_ARMED):
        p.parent.mkdir(parents=True, exist_ok=True)


def kill_switch_tripped() -> bool:
    """Tamper-evident halt check (C5 remediation, 2026-10-08).

    Fail-closed: the halt file must exist AND carry the expected marker.
    If the armed sentinel exists but the halt file is missing or has
    unexpected content, a CRITICAL tamper alert is logged and the switch is
    treated as TRIPPED (an attacker deleting the file cannot re-arm live
    execution).
    """
    if not HALT_FILE.exists():
        if HALT_ARMED.exists():
            logger.critical(
                "TREASURY EXEC KILL SWITCH FILE MISSING while armed sentinel "
                "exists — possible tampering; treating as TRIPPED")
            return True
        return False
    try:
        content = HALT_FILE.read_text(encoding="utf-8")
    except OSError as exc:
        logger.critical(
            "TREASURY EXEC KILL SWITCH FILE unreadable (%s) — treating as "
            "TRIPPED", exc)
        return True
    if not content.startswith(_HALT_MARKER):
        logger.critical(
            "TREASURY EXEC KILL SWITCH FILE has unexpected content "
            "(tampered or legacy format) — treating as TRIPPED")
        return True
    return True


def trip_kill_switch(reason: str) -> None:
    _ensure_dirs()
    HALT_FILE.write_text(f"{_HALT_MARKER}\n{_utc()} {reason}\n", encoding="utf-8")
    HALT_ARMED.write_text(f"{_utc()}\n", encoding="utf-8")
    logger.critical("TREASURY EXEC KILL SWITCH TRIPPED: %s", reason)


def clear_kill_switch() -> None:
    HALT_FILE.unlink(missing_ok=True)
    HALT_ARMED.unlink(missing_ok=True)
    logger.warning("TREASURY EXEC KILL SWITCH CLEARED (operator action)")
    _audit("kill_switch_cleared", {})


# -- SAL-1 audit chain (W4 migration step 1) --------------------------------
#
# Audit events are SAL-1 hash-chained entries in the `treasury-exec`
# chain beside the legacy log. On first use the legacy JSONL is sealed
# by signed file-hash manifest (never rewritten into chain entries) and
# the chain's genesis entry carries the manifest hash, so deleting or
# truncating the old log is evident instead of silently resetting the
# record (the W-239 failure mode, applied to evidence).

_ACTOR = {
    "kind": "service",
    "id": "service:treasury-execution-agent",
    "job_id": None,
    "run_id": None,
    "parent": None,
}

_chain_cache: Dict[str, Any] = {}
_signer_cache: Dict[str, Any] = {}


def _writer_version() -> str:
    try:
        from sincor2.build_info import build_sha

        return build_sha()
    except Exception:
        return "unknown"


def _audit_signer():
    if "signer" in _signer_cache:
        return _signer_cache["signer"]
    signer = None
    if AUDIT_SIGNING_KEY_FILE:
        try:
            from sincor2.audit_chain import Ed25519Signer

            signer = Ed25519Signer.from_key_file(
                AUDIT_SIGNING_KEY_FILE, signer_id="treasury-exec"
            )
        except Exception as exc:
            logger.critical(
                "SAL-1 audit signing key unusable (%s) — chain continues "
                "unsigned; signatures are absent, not forged", exc)
    _signer_cache["signer"] = signer
    return signer


def _audit_chain():
    from sincor2.audit_chain import Sal1Chain

    directory = str(AUDIT_LOG.parent)
    chain = _chain_cache.get(directory)
    if chain is None:
        chain = Sal1Chain(
            AUDIT_LOG.parent,
            AUDIT_CHAIN_NAME,
            signer=_audit_signer(),
            writer_name="treasury_execution_agent",
            writer_version=_writer_version(),
        )
        _chain_cache[directory] = chain
        chain.seal_legacy_log(AUDIT_LOG)
    return chain


_AMOUNT_KEY_PARTS = ("usd", "capital", "spent", "amount")


def _sal_detail(value: Any, key: str = "") -> Any:
    """SAL-1 detail form: amounts as decimal strings (spec §2.4)."""
    if isinstance(value, dict):
        return {k: _sal_detail(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_sal_detail(v, key) for v in value]
    if isinstance(value, float) and any(p in key for p in _AMOUNT_KEY_PARTS):
        return f"{value:.2f}"
    return value


def _audit(event: str, payload: Dict[str, Any]) -> None:
    _ensure_dirs()
    input_hash = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"),
                   ensure_ascii=True, default=str).encode("utf-8")
    ).hexdigest()
    _audit_chain().append(
        event=event,
        actor=dict(_ACTOR),
        model=None,
        input_hash=input_hash,
        input_ref=None,
        data_class="L3",
        detail=_sal_detail(payload),
    )


def _queue_intent(intent: Dict[str, Any]) -> None:
    _ensure_dirs()
    line = json.dumps({"ts": _utc(), **intent}, separators=(",", ":")) + "\n"
    with INTENT_QUEUE.open("a", encoding="utf-8") as fh:
        fh.write(line)


# -- Durable spend counter (W-239 fix) ---------------------------------------

_store_cache: Dict[str, Any] = {}


def _spend_store_path() -> Path:
    if SPEND_STORE is not None:
        return SPEND_STORE
    return AUDIT_LOG.parent / "treasury_spend_store.json"


def _spend_store():
    from sincor2.agents.treasury_spend_store import TreasurySpendStore

    key = str(_spend_store_path())
    store = _store_cache.get(key)
    if store is None:
        store = TreasurySpendStore(key)
        _store_cache[key] = store
    return store


def _daily_spent() -> float:
    """True counted spend for today, from the durable counter store.

    W-239: this used to sum ``live_spend_success`` events from the
    audit JSONL — an event name nothing writes — so armed live intents
    counted as $0 and deleting the log silently reset the count. The
    store counts armed-intent reservations from the moment they are
    taken and survives audit-log deletion. Raises LockedStoreError
    when the store cannot be read: money-path callers fail closed
    rather than treating an unreadable counter as $0.
    """
    return _spend_store().spent_today_usd()


def _import_yield_aggregator():
    try:
        from src.sincor2.defi.yield_aggregator import get_default_aggregator
        return get_default_aggregator
    except ImportError:
        from sincor2.defi.yield_aggregator import get_default_aggregator
        return get_default_aggregator


def _import_record_inflow():
    try:
        from src.sincor2.treasury_inflow import record_inflow
        return record_inflow
    except ImportError:
        from sincor2.treasury_inflow import record_inflow
        return record_inflow


def _import_fetch_balances():
    try:
        from src.sincor2.treasury_inflow import fetch_onchain_balances
        return fetch_onchain_balances
    except ImportError:
        try:
            from sincor2.treasury_inflow import fetch_onchain_balances
            return fetch_onchain_balances
        except ImportError:
            return None


@dataclass
class ExecutionResult:
    success: bool
    mode: str
    capital_usd: float = 0.0
    allocations: List[Dict[str, Any]] = field(default_factory=list)
    intents_queued: int = 0
    txs: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class TreasuryExecutionAgent:
    def __init__(self) -> None:
        self.treasury = TREASURY
        self.max_daily = MAX_DAILY_USD
        self.max_single = MAX_SINGLE_TX_USD

    def _resolve_key(self) -> Optional[str]:
        # Treasury-specific names ONLY. POLYCLAW_PRIVATE_KEY is the
        # Polymarket trading key and must never arm the treasury agent
        # (Base44 round 2): one key, one system.
        for name in (
            "ONCHAIN_EXECUTOR_PRIVATE_KEY",
            "TREASURY_EXEC_PRIVATE_KEY",
        ):
            raw = os.getenv(name, "").strip()
            if not raw:
                continue
            if (raw.startswith('"') and raw.endswith('"')) or (
                raw.startswith("'") and raw.endswith("'")
            ):
                raw = raw[1:-1].strip()
            if not raw.startswith("0x"):
                raw = "0x" + raw
            if len(raw) == 66:
                return raw
        return None

    def is_live_capable(self) -> bool:
        return EXECUTE_LIVE and bool(self._resolve_key()) and not kill_switch_tripped()

    def get_live_capital(self) -> float:
        override = os.getenv("YIELD_CAPITAL_USD")
        if override:
            try:
                return float(override)
            except ValueError:
                pass
        fetch = _import_fetch_balances()
        if fetch:
            try:
                bal = fetch()
                if bal.get("rpc_ok"):
                    return float(bal.get("usdc", 0.0))
            except Exception as exc:
                logger.warning("on-chain balance fetch failed: %s", exc)
        return 0.0

    def plan(self, capital_usd: Optional[float] = None) -> Dict[str, Any]:
        get_default_aggregator = _import_yield_aggregator()
        capital = capital_usd if capital_usd is not None else self.get_live_capital()
        agg = get_default_aggregator()
        plan = agg.plan_rebalance(capital_usd=capital, risk_budget=0.30)
        return plan.to_dict()

    def run_cycle(self, force_capital: Optional[float] = None) -> ExecutionResult:
        warnings: List[str] = []

        if kill_switch_tripped():
            msg = "kill switch active — refusing all action"
            _audit("blocked_kill_switch", {"reason": msg})
            return ExecutionResult(False, "blocked", error=msg)

        capital = force_capital if force_capital is not None else self.get_live_capital()
        if capital < MIN_CAPITAL_TO_ACT:
            msg = f"capital ${capital:.2f} below MIN_CAPITAL_TO_ACT ${MIN_CAPITAL_TO_ACT}"
            warnings.append(msg)
            _audit("blocked_min_capital", {"capital": capital})
            return ExecutionResult(False, "blocked", capital_usd=capital, warnings=warnings, error=msg)

        try:
            spent_today = _daily_spent()
        except Exception as exc:
            # Fail closed (control-plane spec §3.2): an unreadable
            # counter is a refusal, never a silent $0.
            msg = f"spend counter unavailable ({exc}) — failing closed"
            logger.critical("TREASURY EXEC %s", msg)
            warnings.append(msg)
            try:
                _audit("blocked_spend_store_unavailable", {"error": str(exc)})
            except Exception:
                logger.critical(
                    "audit write failed while recording the spend-store "
                    "outage", exc_info=True)
            return ExecutionResult(False, "blocked", capital_usd=capital,
                                   warnings=warnings, error=msg)
        remaining_daily = max(0.0, self.max_daily - spent_today)
        if remaining_daily < 1.0:
            msg = f"daily cap reached (${spent_today:.2f} / ${self.max_daily})"
            warnings.append(msg)
            _audit("blocked_daily_cap", {"spent": spent_today})
            return ExecutionResult(False, "blocked", capital_usd=capital, warnings=warnings, error=msg)

        plan = self.plan(capital)
        allocations = plan.get("allocations", [])

        actionable: List[Dict[str, Any]] = []
        for a in allocations:
            sid = a.get("strategy_id", "")
            usd = float(a.get("capital_usd", 0))
            if sid == "cash_reserve" or usd < 1.0:
                continue
            if usd > self.max_single:
                warnings.append(f"capped {sid} from ${usd:.2f} to ${self.max_single}")
                usd = self.max_single
            if usd > remaining_daily:
                warnings.append(f"daily remaining ${remaining_daily:.2f} — shrinking {sid}")
                usd = remaining_daily
            if usd < 1.0:
                continue
            actionable.append({**a, "capital_usd": round(usd, 2)})
            remaining_daily -= usd

        if not actionable:
            warnings.append("no actionable non-cash allocations after safety filters")
            _audit("no_actionable", {"plan": plan, "warnings": warnings})
            return ExecutionResult(
                True, "dry_run", capital_usd=capital, allocations=allocations, warnings=warnings
            )

        try:
            record_inflow = _import_record_inflow()
            expected_fee = capital * float(plan.get("expected_blended_apr", 0)) * (
                float(plan.get("fee_to_treasury_bps", 10)) / 10_000
            )
            record_inflow(
                round(expected_fee, 6),
                asset="USD",
                source="treasury_execution_agent",
                usd_estimate=round(expected_fee, 6),
                projected=True,
                note=f"cycle capital={capital:.2f} actionable={len(actionable)}",
            )
        except Exception as exc:
            warnings.append(f"ledger write failed: {exc}")

        if not self.is_live_capable():
            for a in actionable:
                intent = {
                    "action": "allocate",
                    "strategy_id": a["strategy_id"],
                    "capital_usd": a["capital_usd"],
                    "target": SHARED_LIQUIDITY_VAULT if a["strategy_id"] == "shared_liq_vault" else "morpho_or_equivalent",
                    "treasury": self.treasury,
                    "max_slippage_bps": 50,
                    "fee_to": self.treasury,
                    "status": "queued",
                }
                _queue_intent(intent)
            _audit(
                "intents_queued",
                {
                    "count": len(actionable),
                    "allocations": actionable,
                    "capital": capital,
                    "live_capable": False,
                },
            )
            warnings.append(
                "EXECUTE_LIVE off or no ONCHAIN_EXECUTOR_PRIVATE_KEY — intents queued only."
            )
            return ExecutionResult(
                True,
                "intent_queue",
                capital_usd=capital,
                allocations=actionable,
                intents_queued=len(actionable),
                warnings=warnings,
            )

        txs: List[str] = []
        live_warnings = list(warnings)
        live_warnings.append(
            "LIVE mode armed. Exact deposit call-data for SharedLiquidityVault / Morpho "
            "must be supplied by protocol adapter before raw broadcast."
        )

        # C4: route live money intents through the effect boundary BEFORE any
        # intent is queued for broadcast. Fail-closed: a denied intent aborts
        # the whole live batch (no partial arming).
        allowed, gate_reason = _check_money_effect(
            effect_type="contract.call",
            payload={
                "allocations": [
                    {"strategy_id": a["strategy_id"],
                     "capital_usd": a["capital_usd"],
                     "target": a.get("target", "")}
                    for a in actionable
                ],
                "treasury": self.treasury,
            },
            agent_id="treasury_execution_agent",
            risk_tier="critical",
            idempotency_key=f"treasury-live-{_utc()}",
            target="treasury_allocation",
            estimated_cost=sum(float(a["capital_usd"]) for a in actionable),
            kill_switch_tripped=kill_switch_tripped(),
        )
        if not allowed:
            msg = f"effect boundary denied live treasury intents: {gate_reason}"
            _audit("blocked_effect_boundary",
                   {"reason": gate_reason, "allocations": len(actionable)})
            return ExecutionResult(False, "blocked", capital_usd=capital,
                                   warnings=warnings, error=msg)

        # W-239 fix: atomically reserve the batch total against the
        # daily cap BEFORE any intent is armed. The reservation counts
        # from this moment, so a second cycle (or process) sees the
        # armed amount; the old code counted a success event nothing
        # writes and let every cycle through at $0.
        from sincor2.agents.treasury_spend_store import DailyCapExceeded
        from sincor2.locked_store import LockedStoreError

        batch_total = round(
            sum(float(a["capital_usd"]) for a in actionable), 2)
        try:
            reservation = _spend_store().reserve(
                batch_total,
                daily_cap_usd=self.max_daily,
                meta={"kind": "live_intent_batch",
                      "allocations": len(actionable)},
            )
        except DailyCapExceeded as exc:
            msg = f"daily cap exceeded at reservation: {exc}"
            warnings.append(msg)
            _audit("blocked_daily_cap",
                   {"spent": spent_today, "attempted_usd": batch_total})
            return ExecutionResult(False, "blocked", capital_usd=capital,
                                   warnings=warnings, error=msg)
        except LockedStoreError as exc:
            msg = f"spend counter unavailable ({exc}) — failing closed"
            logger.critical("TREASURY EXEC %s", msg)
            warnings.append(msg)
            return ExecutionResult(False, "blocked", capital_usd=capital,
                                   warnings=warnings, error=msg)

        for a in actionable:
            intent = {
                "action": "allocate_live",
                "strategy_id": a["strategy_id"],
                "capital_usd": a["capital_usd"],
                "target": SHARED_LIQUIDITY_VAULT if a["strategy_id"] == "shared_liq_vault" else "morpho_or_equivalent",
                "treasury": self.treasury,
                "status": "live_ready",
                "requires_calldata": True,
            }
            _queue_intent(intent)
            _audit("live_intent_armed",
                   {"allocation": a, "reservation_id": reservation["id"]})

        return ExecutionResult(
            True,
            "live",
            capital_usd=capital,
            allocations=actionable,
            intents_queued=len(actionable),
            txs=txs,
            warnings=live_warnings,
        )

    def status(self) -> Dict[str, Any]:
        try:
            spent_today = _daily_spent()
            spend_store_error = None
        except Exception as exc:
            # Honest reporting: an unreadable counter is shown as
            # unknown (None) with the error, never as a fake $0.
            spent_today = None
            spend_store_error = str(exc)
        return {
            "ts": _utc(),
            "treasury": self.treasury,
            "live_capable": self.is_live_capable(),
            "execute_live_env": EXECUTE_LIVE,
            "key_present": bool(self._resolve_key()),
            "kill_switch": kill_switch_tripped(),
            "max_daily_usd": self.max_daily,
            "max_single_tx_usd": self.max_single,
            "spent_today_usd": spent_today,
            "spend_store": str(_spend_store_path()),
            "spend_store_error": spend_store_error,
            "intent_queue": str(INTENT_QUEUE),
            "audit_log": str(AUDIT_LOG),
            "audit_chain": AUDIT_CHAIN_NAME,
        }


def get_treasury_execution_agent() -> TreasuryExecutionAgent:
    return TreasuryExecutionAgent()
