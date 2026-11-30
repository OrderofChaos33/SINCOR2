"""AXM buyback executor — DISARMED-BY-DEFAULT skeleton for the AXM Activity Engine.

Purpose
-------
One day the founder may seed an AXM liquidity pool and authorize the treasury
to buy back AXM.  This module is the skeleton that makes that SAFE.  It is not
the execution: it plans and (only when fully armed) drives an *injected*
adapter.  This repository ships NO real broadcast adapter — the only
implementation that exists is the ``FakeBuybackAdapter`` used by tests.

Consistent with ``onchain/fee_conversion_executor.py`` (live conversion held
per 2026-10-11 safety work), this module:

* NEVER reads private keys and NEVER signs anything.  There is no signer
  callback, no key-custody integration, no ``Web3``/``eth_account``/``requests``
  import anywhere in this file.  A "dry-run that signs" is impossible here —
  there is no signing code to reach.
* NEVER touches the network.  All inputs are operator config + a founder
  approval record; all outputs are plans, refusals, or adapter calls.
* Holds no hardcoded addresses.  Pool/token addresses come from operator config
  only (``BUYBACK_POOL_*`` env vars), and are recorded verbatim in logs/plans.

Triple gate
-----------
``execute_buyback`` refuses cleanly unless ALL three hold:

  (a) Seeded pool detected: the operator has pinned an AXM pool in config
      (``BUYBACK_POOL_TOKEN_A``, ``BUYBACK_POOL_TOKEN_B``, ``BUYBACK_POOL_FEE``,
      ``BUYBACK_POOL_TICK_SPACING``), which the runbook only sets after a
      seeded pool is verified.  Gate A checks config presence, not chain state —
      the pinning IS the detection.
  (b) Explicit armed flag: env ``BUYBACK_ARMED=true`` (case-insensitive).
      Absent or anything else = refused.
  (c) Founder approval record: a JSON approval entry loaded from
      ``BUYBACK_APPROVAL_PATH`` (or an in-memory dict in tests).  It must
      carry an ``approver``, a ``scope`` EXACTLY equal to ``"axm-buyback"``
      (W-224: exact equality, never a substring match), an ``issued_at``
      that is not in the future (future-dated approvals are refused), an
      ``expires_at`` strictly in the future, the exact ``amount_wei`` the
      founder approved, and a single-use ``nonce``.  The nonce is consumed
      by the first execution (durably, when a nonce ledger is resolvable),
      so one approval authorizes exactly one buy of exactly the approved
      amount — never repeated executions.

Any missing gate -> ``BuybackRefused`` with a logged, machine-readable reason.
No partial execution.  Refusals happen BEFORE the adapter is touched.

Even when all three gates pass, execution happens only through the injected
adapter interface (``BuybackAdapter``).  There is no default adapter and no
fallback broadcast path.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

logger = logging.getLogger("sincor.treasury.buyback")

# --- env names --------------------------------------------------------------
ENV_ARMED = "BUYBACK_ARMED"
ENV_APPROVAL_PATH = "BUYBACK_APPROVAL_PATH"
ENV_POOL_TOKEN_A = "BUYBACK_POOL_TOKEN_A"
ENV_POOL_TOKEN_B = "BUYBACK_POOL_TOKEN_B"
ENV_POOL_FEE = "BUYBACK_POOL_FEE"
ENV_POOL_TICK_SPACING = "BUYBACK_POOL_TICK_SPACING"
ENV_MAX_BUY_WEI = "BUYBACK_MAX_BUY_WEI"
ENV_SLIPPAGE_BPS = "BUYBACK_SLIPPAGE_BPS"
ENV_NONCE_LEDGER_PATH = "BUYBACK_NONCE_LEDGER_PATH"

REQUIRED_SCOPE = "axm-buyback"


# --- refusal ---------------------------------------------------------------

class BuybackRefused(RuntimeError):
    """Clean refusal: the executor declined to execute a buyback.

    ``gates`` maps gate name -> bool.  ``reasons`` lists the human-readable
    failed checks in evaluation order.  Raising this is the ONLY refusal path;
    callers can rely on it instead of inspecting return values.
    """

    def __init__(self, gates: Mapping[str, bool], reasons: List[str]):
        self.gates = dict(gates)
        self.reasons = list(reasons)
        super().__init__(
            "buyback refused: " + "; ".join(reasons))


# --- config ------------------------------------------------------------------

@dataclass(frozen=True)
class PoolPin:
    """Operator-pinned AXM pool.  Addresses come from config only — the
    runbook records them when the seeded pool is verified and pinned."""

    token_a: str
    token_b: str
    fee: int
    tick_spacing: int

    def as_dict(self) -> Dict[str, Any]:
        return {"token_a": self.token_a, "token_b": self.token_b,
                "fee": self.fee, "tick_spacing": self.tick_spacing}


@dataclass
class BuybackConfig:
    """Operator config for one executor instance."""

    pool: Optional[PoolPin] = None          # None = no seeded pool detected
    max_buy_wei: int = 0                   # 0 = no buybacks allowed by size
    slippage_bps: int = 100                # 1 % default
    approval: Optional[Mapping[str, Any]] = None  # in-memory approval (tests)
    # Durable consumed-nonce ledger (W-224 single-use approvals).  When
    # unset, the executor derives one next to a file-backed approval, or
    # falls back to ``BUYBACK_NONCE_LEDGER_PATH``.
    nonce_ledger_path: Optional[str] = None

    @staticmethod
    def from_env() -> "BuybackConfig":
        """Build config from env.  Refuses to guess anything: unset values
        leave the gates failed."""
        token_a = os.environ.get(ENV_POOL_TOKEN_A, "").strip()
        token_b = os.environ.get(ENV_POOL_TOKEN_B, "").strip()
        fee = os.environ.get(ENV_POOL_FEE, "").strip()
        spacing = os.environ.get(ENV_POOL_TICK_SPACING, "").strip()
        pool = None
        if token_a and token_b and fee and spacing:
            try:
                pool = PoolPin(token_a=token_a, token_b=token_b,
                               fee=int(fee), tick_spacing=int(spacing))
            except ValueError:
                logger.warning("buyback: ignoring malformed pool pin in env")
        max_buy = 0
        try:
            max_buy = int(os.environ.get(ENV_MAX_BUY_WEI, "0").strip() or "0")
        except ValueError:
            pass
        slippage = 100
        try:
            slippage = int(os.environ.get(ENV_SLIPPAGE_BPS, "100").strip()
                           or "100")
        except ValueError:
            pass
        return BuybackConfig(pool=pool, max_buy_wei=max_buy,
                             slippage_bps=slippage)


# --- founder approval ---------------------------------------------------------

@dataclass(frozen=True)
class FounderApproval:
    """A founder approval entry.  Explicit scope + expiry — never a bare bool.

    W-224: the approval is bound to ONE execution of ONE amount.  It must
    carry ``amount_wei`` (the exact buy size the founder approved) and a
    ``nonce`` that the executor consumes on first use.  Records without
    either field are unreadable (fail closed) — an unbound approval is
    exactly the vulnerability being fixed.
    """

    approver: str
    scope: str
    issued_at: str
    expires_at: str
    amount_wei: int
    nonce: str
    note: str = ""

    def _issued_dt(self) -> Optional[datetime]:
        try:
            issued = datetime.fromisoformat(self.issued_at)
        except ValueError:
            return None
        if issued.tzinfo is None:
            issued = issued.replace(tzinfo=timezone.utc)
        return issued

    def is_future_dated(self, now: Optional[datetime] = None) -> bool:
        """True when the approval claims to be issued in the future (or its
        issued_at cannot be parsed — fail closed)."""
        now = now or datetime.now(timezone.utc)
        issued = self._issued_dt()
        if issued is None:
            return True
        return issued > now

    def is_live(self, now: Optional[datetime] = None) -> bool:
        now = now or datetime.now(timezone.utc)
        try:
            expiry = datetime.fromisoformat(self.expires_at)
        except ValueError:
            return False
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return expiry > now

    @staticmethod
    def from_mapping(data: Mapping[str, Any]) -> "FounderApproval":
        for key in ("approver", "scope", "issued_at", "expires_at",
                    "amount_wei", "nonce"):
            if data.get(key) in (None, ""):
                raise ValueError(f"approval record missing {key!r}")
        try:
            amount_wei = int(data["amount_wei"])
        except (TypeError, ValueError):
            raise ValueError("approval amount_wei is not an integer")
        if amount_wei <= 0:
            raise ValueError("approval amount_wei must be positive")
        nonce = str(data["nonce"]).strip()
        if not nonce:
            raise ValueError("approval nonce must be a non-empty string")
        return FounderApproval(
            approver=str(data["approver"]),
            scope=str(data["scope"]),
            issued_at=str(data["issued_at"]),
            expires_at=str(data["expires_at"]),
            amount_wei=amount_wei,
            nonce=nonce,
            note=str(data.get("note", "")),
        )


def load_approval(config: BuybackConfig) -> Optional[FounderApproval]:
    """Load the founder approval: in-memory mapping first (tests), else the
    JSON file at ``BUYBACK_APPROVAL_PATH``.  Malformed records -> None."""
    if config.approval is not None:
        try:
            return FounderApproval.from_mapping(config.approval)
        except (ValueError, AttributeError, TypeError) as exc:
            logger.warning("buyback: malformed in-memory approval (%s)", exc)
            return None
    path = os.environ.get(ENV_APPROVAL_PATH, "").strip()
    if not path:
        return None
    try:
        with open(os.path.expanduser(path), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return FounderApproval.from_mapping(data)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("buyback: cannot load approval from %s (%s)", path, exc)
        return None


# --- consumed-nonce ledger (W-224 single-use approvals) ----------------------

def resolve_nonce_ledger_path(config: BuybackConfig) -> Optional[str]:
    """Where consumed approval nonces are persisted, most specific first:
    explicit config, ``BUYBACK_NONCE_LEDGER_PATH``, then a sidecar next to
    a file-backed approval.  None = in-memory only (executor lifetime)."""
    if config.nonce_ledger_path:
        return os.path.expanduser(config.nonce_ledger_path)
    env_path = os.environ.get(ENV_NONCE_LEDGER_PATH, "").strip()
    if env_path:
        return os.path.expanduser(env_path)
    if config.approval is None:
        approval_path = os.environ.get(ENV_APPROVAL_PATH, "").strip()
        if approval_path:
            return os.path.expanduser(approval_path) + ".consumed_nonces.json"
    return None


def load_consumed_nonces(path: str) -> set:
    """Read the consumed-nonce set from ``path``.  Missing file = empty.
    A present-but-malformed file raises ValueError — fail closed, never
    silently treat spent nonces as unspent."""
    if not os.path.exists(path):
        return set()
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict) or raw.get("version") != 1 \
            or not isinstance(raw.get("consumed_nonces"), list):
        raise ValueError(f"nonce ledger {path} has unexpected shape")
    return {str(n) for n in raw["consumed_nonces"]}


def persist_consumed_nonces(path: str, nonces: set) -> None:
    """Persist the consumed-nonce set under an flock on a sidecar lock
    file, merging whatever a peer process recorded first, via temp file +
    fsync + atomic replace (the repo's durable-store idiom)."""
    import fcntl

    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    lock_fd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        merged = set(nonces)
        try:
            merged |= load_consumed_nonces(path)
        except (OSError, ValueError):
            pass  # our in-memory set is authoritative for this write
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 1,
                       "consumed_nonces": sorted(merged)}, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


# --- gates -------------------------------------------------------------------

def _armed_flag() -> bool:
    return os.environ.get(ENV_ARMED, "").strip().lower() == "true"


def check_gates(config: BuybackConfig,
                now: Optional[datetime] = None) -> Dict[str, Any]:
    """Evaluate the triple gate.  Pure: no adapter touch, no side effects.

    Returns {"pass": bool, "gates": {name: bool}, "reasons": [...]}.
    """
    gates: Dict[str, bool] = {}
    reasons: List[str] = []

    # Gate (a): seeded pool pinned in config.
    if config.pool is not None:
        gates["pool_seeded"] = True
    else:
        gates["pool_seeded"] = False
        reasons.append(
            "gate(pool_seeded): no AXM pool pinned in config — "
            "seed and pin a pool per the runbook first")

    # Gate (b): explicit armed flag.
    if _armed_flag():
        gates["armed_flag"] = True
    else:
        gates["armed_flag"] = False
        reasons.append(
            f"gate(armed_flag): {ENV_ARMED} is not 'true' — "
            "executor stays disarmed")

    # Gate (c): live founder approval with buyback scope.
    approval = load_approval(config)
    if approval is None:
        gates["founder_approval"] = False
        reasons.append(
            "gate(founder_approval): no readable approval record "
            f"({ENV_APPROVAL_PATH} unset/unreadable/malformed)")
    elif approval.scope != REQUIRED_SCOPE:
        # W-224: exact scope equality.  The old substring check let scopes
        # like "axm-buyback-extended" or "x-axm-buyback" pass this gate.
        gates["founder_approval"] = False
        reasons.append(
            f"gate(founder_approval): approval scope {approval.scope!r} is "
            f"not exactly {REQUIRED_SCOPE!r}")
    elif approval.is_future_dated(now):
        gates["founder_approval"] = False
        reasons.append(
            f"gate(founder_approval): approval is future-dated "
            f"(issued_at {approval.issued_at})")
    elif not approval.is_live(now):
        gates["founder_approval"] = False
        reasons.append(
            f"gate(founder_approval): approval expired at "
            f"{approval.expires_at}")
    else:
        gates["founder_approval"] = True

    return {"pass": all(gates.values()) and len(gates) == 3,
            "gates": gates, "reasons": reasons}


# --- adapter interface --------------------------------------------------------

class BuybackAdapter:
    """Swap adapter interface.  The executor never broadcasts itself; it only
    calls the adapter the operator injected.

    This repository ships NO real implementation.  Production wiring would
    implement this against the pool key, but that adapter lives outside this
    skeleton (founder-gated, separately reviewed).
    """

    def swap_exact_input_for_axm(self, *, pool: PoolPin, amount_in_wei: int,
                                 amount_out_min_wei: int,
                                 slippage_bps: int) -> Mapping[str, Any]:
        """Request an exact-input swap into AXM.  Returns a receipt-ish mapping.

        Must NOT sign or broadcast unless it is a production adapter built for
        the armed pipeline — which does not exist in this repository.
        """
        raise NotImplementedError


class FakeBuybackAdapter(BuybackAdapter):
    """Test adapter.  Records calls, broadcasts nothing, signs nothing."""

    def __init__(self):
        self.calls: List[Dict[str, Any]] = []

    def swap_exact_input_for_axm(self, *, pool: PoolPin, amount_in_wei: int,
                                 amount_out_min_wei: int,
                                 slippage_bps: int) -> Mapping[str, Any]:
        self.calls.append({
            "pool": pool.as_dict(),
            "amount_in_wei": amount_in_wei,
            "amount_out_min_wei": amount_out_min_wei,
            "slippage_bps": slippage_bps,
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        return {"status": "fake", "adapter": "FakeBuybackAdapter",
                "calls": len(self.calls)}


# --- executor -----------------------------------------------------------------

@dataclass
class BuybackPlan:
    """An approved plan.  Plans are unsigned intent, not transactions —
    there is no tx-building code in this skeleton."""

    amount_in_wei: int
    amount_out_min_wei: int
    pool: PoolPin
    slippage_bps: int
    approval_approver: str
    approval_expires_at: str
    approval_nonce: str = ""
    quoted_out_wei: Optional[int] = None

    def as_dict(self) -> Dict[str, Any]:
        return {"amount_in_wei": self.amount_in_wei,
                "amount_out_min_wei": self.amount_out_min_wei,
                "pool": self.pool.as_dict(),
                "slippage_bps": self.slippage_bps,
                "approval_approver": self.approval_approver,
                "approval_expires_at": self.approval_expires_at,
                "approval_nonce": self.approval_nonce,
                "quoted_out_wei": self.quoted_out_wei,
                "signing": "none — this skeleton contains no signing code",
                "broadcast": "adapter-injected only"}


class BuybackExecutor:
    """Triple-gated buyback executor skeleton.  Disarmed by default."""

    def __init__(self, config: BuybackConfig):
        self.config = config
        self._nonce_ledger_path = resolve_nonce_ledger_path(config)
        self._consumed_nonces: set = set()
        self._nonce_ledger_error: Optional[str] = None
        self._refresh_consumed_nonces()

    # -- single-use nonce bookkeeping (W-224) ------------------------------
    def _refresh_consumed_nonces(self) -> None:
        """Union the durable ledger into memory.  A malformed ledger is
        remembered and makes planning refuse — fail closed."""
        if self._nonce_ledger_path is None:
            return
        try:
            self._consumed_nonces |= load_consumed_nonces(
                self._nonce_ledger_path)
            self._nonce_ledger_error = None
        except (OSError, ValueError) as exc:
            self._nonce_ledger_error = (
                f"consumed-nonce ledger {self._nonce_ledger_path} is "
                f"unreadable ({exc}); failing closed")

    def _consume_nonce(self, nonce: str,
                       gates: Mapping[str, bool]) -> None:
        """Consume ``nonce`` durably BEFORE the adapter is touched, so a
        crash or a second executor can never replay the approval.  Raises
        BuybackRefused if the nonce is already spent or cannot be
        persisted."""
        self._refresh_consumed_nonces()
        if self._nonce_ledger_error is not None:
            raise BuybackRefused(gates, [self._nonce_ledger_error])
        if nonce in self._consumed_nonces:
            raise BuybackRefused(
                gates,
                [f"approval nonce {nonce!r} already consumed — approvals "
                 "are single-use"])
        self._consumed_nonces.add(nonce)
        if self._nonce_ledger_path is not None:
            try:
                persist_consumed_nonces(self._nonce_ledger_path,
                                        self._consumed_nonces)
            except (OSError, ValueError) as exc:
                self._consumed_nonces.discard(nonce)
                raise BuybackRefused(
                    gates,
                    [f"could not persist consumed nonce ({exc}); "
                     "failing closed"])

    # -- planning ---------------------------------------------------------
    def plan(self, amount_in_wei: int,
             quoted_out_wei: Optional[int] = None) -> BuybackPlan:
        """Build an unsigned buyback plan.  Refuses before planning if any
        gate fails; refuses oversized buys against max_buy_wei; refuses
        any amount other than the one the founder approval is bound to;
        refuses an approval whose nonce has already been consumed.

        ``quoted_out_wei`` is the caller's expected output for the swap;
        when given, ``slippage_bps`` is applied to it to produce
        ``amount_out_min_wei`` (W-224: slippage was previously recorded
        but never applied, leaving amount_out_min_wei hard-coded to 0).
        Planning does NOT consume the nonce — execution does."""
        result = check_gates(self.config)
        if not result["pass"]:
            logger.warning("buyback plan refused: %s",
                           "; ".join(result["reasons"]))
            raise BuybackRefused(result["gates"], result["reasons"])
        if amount_in_wei <= 0:
            raise BuybackRefused(result["gates"],
                                 ["amount_in_wei must be positive"])
        if self.config.max_buy_wei <= 0 or amount_in_wei > self.config.max_buy_wei:
            raise BuybackRefused(
                result["gates"],
                [f"buy of {amount_in_wei} wei exceeds max_buy_wei "
                 f"{self.config.max_buy_wei}"])
        approval = load_approval(self.config)
        assert approval is not None  # gate (c) passed
        # W-224: the approval authorizes exactly one amount.
        if amount_in_wei != approval.amount_wei:
            raise BuybackRefused(
                result["gates"],
                [f"buy of {amount_in_wei} wei does not match the approved "
                 f"amount {approval.amount_wei} wei — the approval is "
                 "bound to a specific amount"])
        # W-224: the approval's nonce must still be unspent.
        self._refresh_consumed_nonces()
        if self._nonce_ledger_error is not None:
            raise BuybackRefused(result["gates"],
                                 [self._nonce_ledger_error])
        if approval.nonce in self._consumed_nonces:
            raise BuybackRefused(
                result["gates"],
                [f"approval nonce {approval.nonce!r} already consumed — "
                 "approvals are single-use"])
        if not 0 <= self.config.slippage_bps <= 10000:
            raise BuybackRefused(
                result["gates"],
                [f"slippage_bps {self.config.slippage_bps} is outside "
                 "0..10000"])
        amount_out_min_wei = 0
        if quoted_out_wei is not None:
            if quoted_out_wei < 0:
                raise BuybackRefused(result["gates"],
                                     ["quoted_out_wei must be >= 0"])
            amount_out_min_wei = (
                quoted_out_wei * (10000 - self.config.slippage_bps) // 10000)
        return BuybackPlan(
            amount_in_wei=amount_in_wei,
            amount_out_min_wei=amount_out_min_wei,
            pool=self.config.pool,  # type: ignore[arg-type]
            slippage_bps=self.config.slippage_bps,
            approval_approver=approval.approver,
            approval_expires_at=approval.expires_at,
            approval_nonce=approval.nonce,
            quoted_out_wei=quoted_out_wei,
        )

    # -- execution --------------------------------------------------------
    def execute_buyback(self, amount_in_wei: int,
                        adapter: BuybackAdapter,
                        quoted_out_wei: Optional[int] = None) -> Dict[str, Any]:
        """Execute a buyback through the injected adapter.

        Refuses (``BuybackRefused``) unless the triple gate passes.  The
        approval nonce is consumed (durably, when a ledger is resolvable)
        BEFORE the adapter is touched, so one approval can never drive
        two executions.  The adapter is never touched on refusal — no
        partial execution.
        """
        if not isinstance(adapter, BuybackAdapter):
            raise TypeError("adapter must implement BuybackAdapter")
        plan = self.plan(amount_in_wei, quoted_out_wei=quoted_out_wei)
        gates = check_gates(self.config)["gates"]
        self._consume_nonce(plan.approval_nonce, gates)
        logger.info("buyback executing via %s: %s",
                    type(adapter).__name__, plan.as_dict())
        receipt = adapter.swap_exact_input_for_axm(
            pool=plan.pool,
            amount_in_wei=plan.amount_in_wei,
            amount_out_min_wei=plan.amount_out_min_wei,
            slippage_bps=plan.slippage_bps,
        )
        return {"status": "executed",
                "plan": plan.as_dict(),
                "adapter": type(adapter).__name__,
                "receipt": dict(receipt)}
