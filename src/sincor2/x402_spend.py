"""Outbound sincor-x402 machine-spend middleware (Captain Directive Phase 2).

Wraps the buyer side of x402: when an agent's HTTP call receives a 402,
this middleware decides — fail-closed — whether the swarm may pay, pays
through the facilitator flow, and only then treats the resource as paid.

Pipeline (every step fail-closed; any failure = NO payment, logged):

1. Parse the 402 challenge with :class:`sincor2.x402_buyer.X402Buyer`
   (malformed / unsupported asset or network -> refuse, no signature).
2. TOA positive-carry gate: pay only when

       Expected_Value * P(Success)
           > Inference_Cost + Base_Gas + 500_bps_Fee

   where the fee is 500 bps (5%) of the payment amount. The comparison
   is STRICT: an exact break-even does not clear.
3. SEAL-style spending envelope: per-transaction cap and daily cap,
   enforced client-side against the durable spent-proof store. The
   daily cap is enforced by an ATOMIC RESERVATION taken inside the
   store's lock before signing (hunt 77, W-229): the reservation
   counts toward the daily total from the moment it is taken, so two
   concurrent payments cannot both pass the check; settlement
   converts it into the final proof. A reservation carries an expiry
   (the authorization's validBefore, else a bounded TTL — hunt 78,
   W-231) and is reaped lazily: past validBefore it is provably
   unsettled and dropped; expired with validity unknown it ages into
   the unreconciled state below. A settle failure releases the
   reservation ONLY when it is provably pre-broadcast (the
   facilitator's verify phase, which moves nothing); every other
   settle exception is ambiguous — the broadcast may already have
   happened — and converts the reservation into an unreconciled
   proof instead of freeing the cap (hunt 78, W-230).
4. Live-spend flag: the facilitator credential is NOT yet wired in
   production (the founder is creating the CDP key), so the live path
   is behind ``SINCOR_X402_SPEND_ENABLED`` (default OFF). With the flag
   off, no signature is produced and no payment is attempted.
5. Sign via the injected buyer signer (keys never enter this module;
   custody stays with the caller, exactly as in x402_buyer).
6. Facilitator settle (``POST {facilitator}/verify`` then
   ``POST {facilitator}/settle``). ``pending`` is NOT paid: settle must
   report success AND carry a transaction hash.
7. Settlement verification: the settlement is verified (receipt /
   on-chain confirmation via the injected ``settlement_verifier``)
   BEFORE the resource call is treated as paid and re-requested.
8. A durable spent-proof record is written for every payment attempt
   that reached the facilitator (status ``settled_verified`` or
   ``settlement_unverified``), in a LockedJsonStore — the same
   flock + reload-under-lock discipline as the W-192..W-215 family.
   An ambiguously failed settle (W-230) instead leaves a
   ``settlement_unreconciled`` proof: it counts toward the cap,
   blocks re-payment of its nonce, and waits for an operator to
   resolve it against chain state via
   :meth:`SpentProofStore.reconcile_unreconciled`.
   flock + reload-under-lock discipline as the W-192..W-215 family.
   Cap accounting (hunt 77, W-228): a payment the facilitator SETTLED
   counts toward the daily cap whether or not the settlement verifier
   confirmed it — unverified means spent-but-unreconciled, never
   free. Live spend therefore REQUIRES a settlement verifier at
   construction: without one, no settlement could ever be verified
   and the middleware would run fail-open, so it refuses to build.

Env names read (VALUES ARE NEVER LOGGED OR RETURNED):
- ``SINCOR_X402_FACILITATOR_URL`` — facilitator base URL.
- ``SINCOR_X402_SPEND_ENABLED`` — "1" enables the live path.
- ``SINCOR_X402_SPEND_PER_TX_CAP_USD`` / ``SINCOR_X402_SPEND_DAILY_CAP_USD``
  — envelope caps (conservative defaults: $0.10 per tx, $1.00 per day).
- ``CDP_API_KEY_ID`` / ``CDP_API_KEY_SECRET`` — read ONLY by the HTTP
  facilitator client's auth-header builder, ONLY to mint a per-request
  CDP JWT for an allowlisted HTTPS facilitator host (the lane3 rule).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from sincor2.locked_store import LockedJsonStore
from sincor2.x402_buyer import PaymentRequirements, X402Buyer

logger = logging.getLogger("sincor.x402_spend")

#: Platform fee: 500 bps (5%), charged on the payment amount.
PLATFORM_FEE_BPS = 500

ENV_FACILITATOR_URL = "SINCOR_X402_FACILITATOR_URL"
ENV_SPEND_ENABLED = "SINCOR_X402_SPEND_ENABLED"
ENV_PER_TX_CAP = "SINCOR_X402_SPEND_PER_TX_CAP_USD"
ENV_DAILY_CAP = "SINCOR_X402_SPEND_DAILY_CAP_USD"
ENV_CDP_KEY_ID = "CDP_API_KEY_ID"
ENV_CDP_KEY_SECRET = "CDP_API_KEY_SECRET"

DEFAULT_PER_TX_CAP_USD = 0.10
DEFAULT_DAILY_CAP_USD = 1.00

#: Bounded lifetime of a daily-cap reservation whose authorization
#: expiry is unknown (hunt 78, W-231). Comfortably longer than any
#: in-flight facilitator settle (the HTTP client's timeout is 15s);
#: when the challenge's validBefore is known, it governs instead.
RESERVATION_TTL_SECONDS = 900


# ---------------------------------------------------------------------------
# Errors (all fail-closed)
# ---------------------------------------------------------------------------


class SpendError(Exception):
    """Base for all spend-middleware refusals."""


class SpendRefused(SpendError):
    """The positive-carry gate did not clear. No payment attempted."""


class PerTxCapExceeded(SpendError):
    """Payment exceeds the envelope per-transaction cap."""


class DailyCapExceeded(SpendError):
    """Payment would exceed the envelope daily cap."""


class LiveSpendDisabled(SpendError):
    """Live spend flag is off; no signature produced, no payment attempted."""


class SettlementNotVerified(SpendError):
    """Facilitator settle did not produce a verified settlement.

    Covers: settle reported failure/pending, no transaction hash, or
    the settlement verifier did not confirm. ``pending`` is never
    treated as paid.
    """


class SettlementRejected(SettlementNotVerified):
    """Facilitator definitively reported NO settlement, pre-broadcast.

    Raised only by the HTTP facilitator client's verify phase:
    ``/verify`` moves nothing and ``/settle`` is never called, so no
    settlement can have occurred. This is the one settle-path failure
    where releasing the W-229 reservation is safe (hunt 78, W-230).
    Every other settle exception is ambiguous — the broadcast may
    already have happened — and must NOT be read as "no settlement".
    """


# ---------------------------------------------------------------------------
# Positive-carry gate
# ---------------------------------------------------------------------------


def platform_fee_usd(amount_usd: float) -> float:
    """500 bps (5%) platform fee on the payment amount."""
    return amount_usd * PLATFORM_FEE_BPS / 10000.0


@dataclass(frozen=True)
class CarryInputs:
    """TOA positive-carry inputs for one prospective payment."""

    expected_value_usd: float
    p_success: float
    inference_cost_usd: float
    base_gas_usd: float


@dataclass(frozen=True)
class CarryDecision:
    clears: bool
    gross_expected_usd: float
    fee_usd: float
    total_cost_usd: float
    margin_usd: float


def evaluate_carry(amount_usd: float, carry: CarryInputs) -> CarryDecision:
    """Evaluate the positive-carry gate for a payment of ``amount_usd``.

    Clears iff ``EV * P(success) > inference + gas + 500bps fee``
    (strict). Raises ValueError on out-of-range inputs.
    """
    if amount_usd <= 0:
        raise ValueError("amount_usd must be positive")
    if not 0.0 <= carry.p_success <= 1.0:
        raise ValueError("p_success must be within [0, 1]")
    for name, value in (
        ("expected_value_usd", carry.expected_value_usd),
        ("inference_cost_usd", carry.inference_cost_usd),
        ("base_gas_usd", carry.base_gas_usd),
    ):
        if value < 0:
            raise ValueError(f"{name} must be non-negative")
    gross = carry.expected_value_usd * carry.p_success
    fee = platform_fee_usd(amount_usd)
    total_cost = carry.inference_cost_usd + carry.base_gas_usd + fee
    return CarryDecision(
        clears=gross > total_cost,
        gross_expected_usd=gross,
        fee_usd=fee,
        total_cost_usd=total_cost,
        margin_usd=gross - total_cost,
    )


# ---------------------------------------------------------------------------
# SEAL-style spending envelope
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpendingEnvelope:
    """Hard client-side caps for outbound machine spend."""

    per_tx_cap_usd: float
    daily_cap_usd: float

    def __post_init__(self) -> None:
        if self.per_tx_cap_usd <= 0 or self.daily_cap_usd <= 0:
            raise ValueError("envelope caps must be positive")
        # Note: per-tx may exceed daily — the daily cap then binds first.
        # Both are enforced independently in check().

    @classmethod
    def from_env(cls, environ: Optional[dict] = None) -> "SpendingEnvelope":
        env = os.environ if environ is None else environ

        def _float(name: str, default: float) -> float:
            raw = (env.get(name) or "").strip()
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError:
                return default

        return cls(
            per_tx_cap_usd=_float(ENV_PER_TX_CAP, DEFAULT_PER_TX_CAP_USD),
            daily_cap_usd=_float(ENV_DAILY_CAP, DEFAULT_DAILY_CAP_USD),
        )

    def check(self, amount_usd: float, *, spent_today_usd: float) -> None:
        """Raise on any cap breach. Called BEFORE signing."""
        if amount_usd > self.per_tx_cap_usd:
            raise PerTxCapExceeded(
                f"payment ${amount_usd:.4f} > per-tx cap "
                f"${self.per_tx_cap_usd:.4f}; no payment attempted"
            )
        if spent_today_usd + amount_usd > self.daily_cap_usd:
            raise DailyCapExceeded(
                f"payment ${amount_usd:.4f} on top of today's "
                f"${spent_today_usd:.4f} exceeds daily cap "
                f"${self.daily_cap_usd:.4f}; no payment attempted"
            )


# ---------------------------------------------------------------------------
# Durable spent-proof store
# ---------------------------------------------------------------------------


def _utc_day(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(
        time.time() if ts is None else ts, tz=timezone.utc
    ).strftime("%Y-%m-%d")


class SpentProofStore:
    """Durable per-payment spent-proof records (LockedJsonStore-backed).

    One record per payment attempt that reached the facilitator, plus
    one transient ``reserved`` record per in-flight payment (W-229).

    Daily-cap accounting (hunt 77, W-228): a record counts toward the
    daily total when the money has moved or is committed to move —
    status ``settled_verified``, status ``reserved`` (an in-flight
    reservation), status ``settlement_unreconciled`` (a settle that
    failed ambiguously and may have broadcast — hunt 78, W-230), or
    status ``settlement_unverified`` with ``settle_success`` set (the
    facilitator settled; the verifier did not confirm —
    spent-but-unreconciled, never free). An unverified settlement is
    still never treated as PAID by the caller; it is only counted so
    the cap cannot be bypassed by re-paying.
    """

    def __init__(self, path: Path | str) -> None:
        self._store = LockedJsonStore(
            path, default={"proofs": []}, fail_closed=True
        )

    @staticmethod
    def _counts_toward_cap(proof: dict[str, Any]) -> bool:
        status = proof.get("status")
        if status in (
            "settled_verified",
            "reserved",
            "settlement_unreconciled",
        ):
            return True
        if status == "settlement_unverified":
            return bool(proof.get("settle_success"))
        return False

    def record(self, proof: dict[str, Any]) -> dict[str, Any]:
        entry = dict(proof)
        entry.setdefault("recorded_at", datetime.now(timezone.utc).isoformat())
        entry.setdefault("day", _utc_day())

        def _add(state: dict) -> None:
            state.setdefault("proofs", []).append(entry)

        self._store.mutate(_add)
        return entry

    def all(self) -> list[dict[str, Any]]:
        state = self._store.read() or {}
        return list(state.get("proofs") or [])

    def spent_on_usd(self, day: str) -> float:
        # W-231: cap reads reap stale reservations first, so a dead
        # process's abandoned hold never poisons a later total.
        self._maybe_reap()
        return sum(
            float(p.get("amount_usd") or 0)
            for p in self.all()
            if p.get("day") == day and self._counts_toward_cap(p)
        )

    def spent_today_usd(self) -> float:
        return self.spent_on_usd(_utc_day())

    # -- W-229 atomic reservation ---------------------------------------
    # The daily-cap check and the encumbrance must be one atomic step:
    # envelope.check() reads the spent total, but a second payment can
    # pass the same check before the first one's proof is recorded
    # (the proof lands only after facilitator settle). reserve() does
    # check-and-record inside a single LockedJsonStore mutation, so
    # concurrent payments serialize on the store lock and at most one
    # of them can take the last of the daily cap.

    def reserve(
        self, proof: dict[str, Any], *, daily_cap_usd: float
    ) -> dict[str, Any]:
        """Atomically check the daily cap and record a reservation.

        Raises :class:`DailyCapExceeded` (recording nothing) when
        today's counted total plus this payment would exceed
        ``daily_cap_usd``. On success the returned entry has status
        ``reserved`` and a ``reservation_id``; convert it with
        :meth:`settle_reservation` once the facilitator answers, or
        release it with :meth:`release_reservation` on failure.

        The entry is stamped with an expiry (hunt 78, W-231): the
        authorization's ``valid_before`` when the caller supplies it,
        else ``RESERVATION_TTL_SECONDS`` from now. Stale reservations
        left by dead processes are reaped lazily before the cap check
        (see :meth:`reap_expired_reservations`) — the reap runs as its
        own mutation so a cap refusal below cannot roll it back.
        """
        self._maybe_reap()
        entry = dict(proof)
        entry.setdefault("recorded_at", datetime.now(timezone.utc).isoformat())
        entry.setdefault("day", _utc_day())
        entry["status"] = "reserved"
        entry["settle_success"] = False
        entry["reservation_id"] = secrets.token_hex(16)
        now = time.time()
        entry["reserved_at_ts"] = now
        valid_before = entry.get("valid_before")
        entry["expires_at_ts"] = (
            float(valid_before)
            if valid_before
            else now + RESERVATION_TTL_SECONDS
        )
        amount = float(entry.get("amount_usd") or 0)
        day = entry["day"]

        def _reserve(state: dict) -> None:
            proofs = state.setdefault("proofs", [])
            total = sum(
                float(p.get("amount_usd") or 0)
                for p in proofs
                if p.get("day") == day and self._counts_toward_cap(p)
            )
            if total + amount > daily_cap_usd:
                raise DailyCapExceeded(
                    f"payment ${amount:.4f} on top of today's counted "
                    f"${total:.4f} (incl. in-flight reservations) "
                    f"exceeds daily cap ${daily_cap_usd:.4f}; "
                    "no payment attempted"
                )
            proofs.append(entry)

        self._store.mutate(_reserve)
        return entry

    def settle_reservation(
        self, reservation_id: str, final_fields: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """Convert a reservation into its final proof record in place.

        Merges ``final_fields`` (status, tx hash, settle_success, ...)
        into the reserved record. Also matches the record's reaped
        ``settlement_unreconciled`` successor (same ``reservation_id``)
        so a settle that was merely slow — reaped mid-flight by the
        W-231 reaper — still lands its final proof. Returns the
        converted record, or None when no live reservation carries
        that id.
        """
        converted: list[dict[str, Any]] = []

        def _convert(state: dict) -> None:
            for p in state.get("proofs") or []:
                if p.get("reservation_id") == reservation_id and p.get(
                    "status"
                ) in ("reserved", "settlement_unreconciled"):
                    p.update(final_fields)
                    converted.append(dict(p))
                    return

        self._store.mutate(_convert)
        return converted[0] if converted else None

    def release_reservation(self, reservation_id: str) -> None:
        """Drop a live reservation, freeing its cap encumbrance.

        Only records still in ``reserved`` status are removed; a
        converted proof is never touched. Callers may use this ONLY
        on paths where no settlement can have occurred (signing
        failure, provably pre-broadcast facilitator rejection) — an
        ambiguous settle failure must convert the reservation via
        :meth:`settle_reservation` into an unreconciled proof instead
        (hunt 78, W-230).
        """

        def _release(state: dict) -> None:
            state["proofs"] = [
                p
                for p in state.get("proofs") or []
                if not (
                    p.get("reservation_id") == reservation_id
                    and p.get("status") == "reserved"
                )
            ]

        self._store.mutate(_release)

    # -- W-231 reservation expiry / reaping ---------------------------
    # A reservation abandoned mid-payment (process killed between
    # reserve() and settle/release) must not encumber the daily cap
    # forever. Reaping is deliberately conservative: a reservation
    # past its authorization's validBefore is PROVABLY unsettled (the
    # authorization can never settle) and is dropped; one whose
    # validity is unknown (TTL-expired only) may still settle, so it
    # ages into the W-230 unreconciled state — still counted, still
    # blocking, awaiting reconciliation — rather than vanishing.

    @staticmethod
    def _reservation_expiry(
        entry: dict[str, Any],
    ) -> "tuple[float, Optional[float]]":
        """(expires_at, valid_before) epoch seconds for a reservation."""
        reserved_at = entry.get("reserved_at_ts")
        if reserved_at is None:
            # Pre-W-231 record: derive from the ISO recorded_at stamp.
            try:
                reserved_at = datetime.fromisoformat(
                    str(entry.get("recorded_at"))
                ).timestamp()
            except (TypeError, ValueError):
                reserved_at = 0.0
        valid_before = entry.get("valid_before")
        valid_before = float(valid_before) if valid_before else None
        expires_at = entry.get("expires_at_ts")
        if expires_at is None:
            expires_at = (
                valid_before
                if valid_before is not None
                else float(reserved_at) + RESERVATION_TTL_SECONDS
            )
        return float(expires_at), valid_before

    @classmethod
    def _reap_in_place(
        cls, proofs: list[dict[str, Any]], now: float
    ) -> "tuple[list[dict[str, Any]], int, int]":
        """Reap stale ``reserved`` records; return (kept, dropped, converted)."""
        kept: list[dict[str, Any]] = []
        dropped = converted = 0
        for p in proofs:
            if p.get("status") != "reserved":
                kept.append(p)
                continue
            expires_at, valid_before = cls._reservation_expiry(p)
            if now < expires_at:
                kept.append(p)
                continue
            if valid_before is not None and now >= valid_before:
                dropped += 1  # provably unsettled: can never settle
                continue
            p["status"] = "settlement_unreconciled"
            p["settle_success"] = False
            p["reconciled"] = False
            p["unreconciled_at"] = datetime.now(timezone.utc).isoformat()
            p["unreconciled_reason"] = "reservation_expired"
            converted += 1
            kept.append(p)
        return kept, dropped, converted

    def reap_expired_reservations(
        self, now: Optional[float] = None
    ) -> dict[str, int]:
        """Reap stale reservations (W-231); return {dropped, converted}."""
        now = time.time() if now is None else now
        counts = {"dropped": 0, "converted": 0}

        def _reap(state: dict) -> None:
            kept, dropped, converted = self._reap_in_place(
                list(state.get("proofs") or []), now
            )
            state["proofs"] = kept
            counts["dropped"] = dropped
            counts["converted"] = converted

        self._store.mutate(_reap)
        return counts

    def _maybe_reap(self) -> None:
        """Lazy reaping: write only when a stale reservation exists,
        so hot read paths pay one read, not a mutation."""
        now = time.time()
        state = self._store.read() or {}
        for p in state.get("proofs") or []:
            if p.get("status") == "reserved":
                expires_at, _ = self._reservation_expiry(p)
                if now >= expires_at:
                    self.reap_expired_reservations(now=now)
                    return

    # -- W-230 unreconciled proofs: lookup + reconciliation ------------

    def unreconciled_proofs(self) -> list[dict[str, Any]]:
        """All records in the W-230 unreconciled state, oldest first."""
        return [
            p for p in self.all() if p.get("status") == "settlement_unreconciled"
        ]

    def find_unreconciled(
        self,
        *,
        nonce: Optional[str] = None,
        reservation_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Find an unreconciled proof by authorization nonce or by
        reservation id. ``fetch_paid`` consults this before settle so
        a possibly-settled nonce is never re-paid (W-230)."""
        for p in self.all():
            if p.get("status") != "settlement_unreconciled":
                continue
            if nonce is not None and p.get("nonce") == nonce:
                return p
            if (
                reservation_id is not None
                and p.get("reservation_id") == reservation_id
            ):
                return p
        return None

    def reconcile_unreconciled(
        self,
        *,
        nonce: Optional[str] = None,
        reservation_id: Optional[str] = None,
        settled: bool,
        tx_hash: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Resolve an unreconciled proof against chain state (W-230).

        The reconciliation hook: an operator (or a future automated
        reconciler) looks the authorization nonce up onchain — was it
        consumed, and in which transaction? — and records the verdict:

        - ``settled=True``: the nonce WAS consumed. The record becomes
          ``settlement_unverified`` with ``settle_success`` set and the
          settlement ``tx_hash`` attached: money moved, so the amount
          stays counted toward its day's cap permanently.
        - ``settled=False``: DEFINITIVE evidence the authorization can
          never settle (e.g. nonce unconsumed after its validBefore
          expired). The record is removed, freeing the cap. Never pass
          this on a guess — it is the only path that un-counts an
          ambiguous payment.

        Returns the resolved record, or None when nothing matches.
        """
        if nonce is None and reservation_id is None:
            raise ValueError("reconcile requires a nonce or reservation_id")
        resolved: list[dict[str, Any]] = []

        def _reconcile(state: dict) -> None:
            proofs = state.get("proofs") or []
            for i, p in enumerate(proofs):
                if p.get("status") != "settlement_unreconciled":
                    continue
                if nonce is not None and p.get("nonce") != nonce:
                    continue
                if (
                    reservation_id is not None
                    and p.get("reservation_id") != reservation_id
                ):
                    continue
                if settled:
                    p["status"] = "settlement_unverified"
                    p["settle_success"] = True
                    if tx_hash:
                        p["tx_hash"] = tx_hash
                    p["reconciled"] = True
                    p["reconciled_at"] = datetime.now(
                        timezone.utc
                    ).isoformat()
                    resolved.append(dict(p))
                else:
                    resolved.append(dict(p))
                    del proofs[i]
                return

        self._store.mutate(_reconcile)
        return resolved[0] if resolved else None


# ---------------------------------------------------------------------------
# Facilitator client (interface + HTTP implementation)
# ---------------------------------------------------------------------------


class FacilitatorClient:
    """Interface: settle a signed payment; return the settle result dict.

    Implementations must return a dict shaped like the standard x402
    facilitator settle response: ``{"success": bool, "transaction":
    "0x...", "status": str, ...}``. Tests inject a mock; production
    uses :class:`HttpFacilitatorClient`.
    """

    def settle(
        self, payment_payload: dict[str, Any], requirements: PaymentRequirements
    ) -> dict[str, Any]:  # pragma: no cover - interface
        raise NotImplementedError


def _cdp_auth_headers(url: str) -> dict[str, str]:
    """CDP JWT auth for an allowlisted HTTPS facilitator host (lane3 rule).

    Reads the env NAMES CDP_API_KEY_ID / CDP_API_KEY_SECRET. Values are
    used only to mint the per-request JWT and are never logged or
    returned. Any other host / scheme gets NO Authorization header.
    """
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != (
        "api.cdp.coinbase.com"
    ):
        return {}
    key_id = (os.environ.get(ENV_CDP_KEY_ID) or "").strip()
    secret = (os.environ.get(ENV_CDP_KEY_SECRET) or "").strip()
    if not key_id or not secret or "PRIVATE KEY" not in secret:
        return {}
    try:
        import jwt as pyjwt
    except Exception:
        return {}
    now = int(time.time())
    import secrets as _secrets

    token = pyjwt.encode(
        {
            "iss": "cdp",
            "nbf": now,
            "exp": now + 120,
            "sub": key_id,
            "uris": [f"POST {parsed.netloc}{parsed.path}"],
        },
        secret,
        algorithm="ES256",
        headers={"kid": key_id, "nonce": _secrets.token_hex(16)},
    )
    return {"Authorization": f"Bearer {token}"}


class HttpFacilitatorClient(FacilitatorClient):
    """Standard x402 facilitator API client (verify then settle).

    ``/verify`` alone moves nothing; only a successful ``/settle``
    consumes the authorization. Any transport error, invalid verify,
    or failed settle raises :class:`SettlementNotVerified` — never a
    success.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: int = 15,
        post_fn: Optional[Callable[[str, dict], dict]] = None,
    ) -> None:
        if not base_url:
            raise ValueError("facilitator base_url is required")
        self._base = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._post_fn = post_fn

    def _post(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        if self._post_fn is not None:
            # The injected seam obeys the same contract as the real
            # transport: a transport error raises SettlementNotVerified,
            # never a raw exception and never a success.
            try:
                return self._post_fn(url, body)
            except SettlementNotVerified:
                raise
            except Exception as exc:
                raise SettlementNotVerified(
                    f"facilitator call to {urlparse(url).path} failed: "
                    f"{type(exc).__name__}"
                ) from exc
        headers = {"Content-Type": "application/json"}
        headers.update(_cdp_auth_headers(url))
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            raise SettlementNotVerified(
                f"facilitator call to {urlparse(url).path} failed: "
                f"{type(exc).__name__}"
            ) from exc

    def settle(
        self, payment_payload: dict[str, Any], requirements: PaymentRequirements
    ) -> dict[str, Any]:
        body = {
            "paymentPayload": payment_payload,
            "paymentRequirements": {
                "scheme": "exact",
                "network": requirements.network,
                "asset": requirements.asset,
                "payTo": requirements.pay_to,
                "maxAmountRequired": str(requirements.amount_atomic),
            },
        }
        # Verify phase: /verify moves nothing and /settle has not been
        # called, so ANY failure here is provably pre-broadcast — the
        # one definitive no-settlement report (hunt 78, W-230), raised
        # as SettlementRejected so fetch_paid may release the cap
        # reservation. Failures of the /settle call itself stay plain
        # SettlementNotVerified: the broadcast may already have
        # happened, which is ambiguous and must fail closed.
        try:
            verify = self._post(self._base + "/verify", body)
        except SettlementNotVerified as exc:
            raise SettlementRejected(
                f"facilitator verify did not complete: {exc}"
            ) from exc
        if not verify.get("isValid"):
            raise SettlementRejected(
                f"facilitator verify rejected: "
                f"{verify.get('invalidReason') or 'unknown'}"
            )
        return self._post(self._base + "/settle", body)


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------

#: Injected transport: (url, method, body, headers) -> (status, headers, raw)
TransportFn = Callable[
    [str, str, Optional[dict], dict], "tuple[int, dict, bytes]"
]
#: Injected settlement verifier: (tx_hash, requirements) -> bool.
SettlementVerifier = Callable[[str, PaymentRequirements], bool]


def _default_proof_path() -> Path:
    from sincor2.data_paths import data_dir

    return Path(data_dir()) / "x402_spent_proofs.json"


class X402SpendMiddleware:
    """Gate + pay + verify pipeline for outbound x402 machine spend."""

    def __init__(
        self,
        buyer: X402Buyer,
        *,
        facilitator: FacilitatorClient,
        proof_store: Optional[SpentProofStore] = None,
        envelope: Optional[SpendingEnvelope] = None,
        settlement_verifier: Optional[SettlementVerifier] = None,
        transport: Optional[TransportFn] = None,
        live_enabled: Optional[bool] = None,
    ) -> None:
        self._buyer = buyer
        self._facilitator = facilitator
        self._proofs = proof_store or SpentProofStore(_default_proof_path())
        self._envelope = envelope or SpendingEnvelope.from_env()
        self._verifier = settlement_verifier
        self._transport = transport or buyer._do_request
        if live_enabled is None:
            live_enabled = (
                os.environ.get(ENV_SPEND_ENABLED) or ""
            ).strip() == "1"
        self._live = bool(live_enabled)
        if self._live and settlement_verifier is None:
            # W-228: with no verifier injected, every settlement would
            # be recorded unverified — the exact fail-open shape that
            # let settled payments count $0 toward the cap. Refuse to
            # construct a live middleware that cannot verify.
            raise ValueError(
                "live x402 spend requires a settlement_verifier: "
                "without one no settlement can be verified and settled "
                "payments would be recorded unverified (W-228); inject "
                "a verifier or disable live spend"
            )

    # -- public API -----------------------------------------------------

    def fetch_paid(
        self,
        url: str,
        *,
        carry: CarryInputs,
        method: str = "GET",
        body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Fetch a resource, paying its 402 challenge iff every gate clears.

        Returns the buyer's unpaid-200 shape for free resources, or
        ``{"ok": True, "paid": True, "data": ..., "tx_hash": ...,
        "payment_id": ..., "amount_usd": ...}`` after a VERIFIED
        settlement. Raises (fail-closed, no payment) on any gate
        failure, cap breach, malformed challenge, disabled live flag,
        or unverified settlement.
        """
        status, headers, raw = self._transport(url, method, body, {})
        if status == 200:
            return {"ok": True, "paid": False, "data": json.loads(raw or b"{}")}
        if status != 402:
            raise SpendError(f"unexpected status {status} on unpaid request")

        challenge: dict[str, Any] = {}
        try:
            challenge = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            challenge = {}
        # Malformed / unsupported challenges raise here (buyer parser),
        # before any gate math or signing.
        req = X402Buyer.parse_402(challenge)

        decision = evaluate_carry(req.amount_usd, carry)
        if not decision.clears:
            logger.info(
                "x402-spend refused (carry gate): url=%s amount=%.4f "
                "gross=%.4f cost=%.4f",
                url, req.amount_usd, decision.gross_expected_usd,
                decision.total_cost_usd,
            )
            raise SpendRefused(
                f"positive-carry gate failed for {url}: EV*p "
                f"${decision.gross_expected_usd:.4f} <= cost "
                f"${decision.total_cost_usd:.4f} (incl. 500bps fee "
                f"${decision.fee_usd:.4f}); no payment attempted"
            )

        self._envelope.check(
            req.amount_usd, spent_today_usd=self._proofs.spent_today_usd()
        )

        if not self._live:
            logger.info(
                "x402-spend refused (live disabled): url=%s amount=%.4f",
                url, req.amount_usd,
            )
            raise LiveSpendDisabled(
                "live x402 spend is disabled "
                f"({ENV_SPEND_ENABLED} != 1); no signature produced, "
                "no payment attempted"
            )

        # W-229: atomically reserve the daily-cap headroom BEFORE
        # signing. The envelope.check above is a sequential pre-check;
        # this reservation is the authoritative one — it counts toward
        # the daily total from here on, so a concurrent fetch_paid for
        # the same cap cannot also pass. Settlement converts the
        # reservation into the final proof; failure releases it.
        reservation = self._proofs.reserve(
            {
                "url": url,
                "amount_usd": req.amount_usd,
                "amount_atomic": req.amount_atomic,
                "asset": req.asset,
                "network": req.network,
                "pay_to": req.pay_to,
                # W-231: the reservation's expiry aligns with the
                # authorization's own lifetime.
                "valid_before": req.valid_before,
            },
            daily_cap_usd=self._envelope.daily_cap_usd,
        )
        reservation_id = reservation["reservation_id"]
        try:
            # W-228: route signing through the buyer's W-75 in-flight
            # journal. A retry of the same logical purchase reuses the
            # journaled signed authorization instead of minting a fresh
            # nonce (parse_402 generates a random one per parse when
            # the challenge carries none) — the on-chain nonce can be
            # spent only once, so reuse can never double-pay.
            signed = self._buyer._reuse_inflight(url, req)
            if signed is None:
                signed = self._buyer.sign_authorization(req)
                self._buyer._record_inflight(url, req, signed)
        except BaseException:
            self._proofs.release_reservation(reservation_id)
            raise

        # The authorization actually signed is the payment's identity:
        # on a journal reuse its nonce is the journaled one, not the
        # freshly parsed challenge's.
        auth_nonce = str(signed.authorization.get("nonce") or req.nonce)
        payment_id = hashlib.sha256(
            f"{auth_nonce}|{req.pay_to}|{req.amount_atomic}|{url}".encode()
        ).hexdigest()[:32]

        # W-230: an unreconciled proof for this exact nonce means a
        # previous attempt may already have settled this authorization
        # (its settle raised ambiguously). Refuse BEFORE settle is
        # re-attempted — no second broadcast, no wedge-and-repay — and
        # release only the fresh reservation taken above; the
        # unreconciled record itself stays until an operator resolves
        # it against chain state (reconcile_unreconciled).
        if self._proofs.find_unreconciled(nonce=auth_nonce) is not None:
            self._proofs.release_reservation(reservation_id)
            raise SettlementNotVerified(
                f"payment {payment_id} reuses authorization nonce "
                f"{auth_nonce}, which has an unreconciled settlement: "
                "a prior settle attempt may have broadcast — reconcile "
                "the unreconciled proof against chain state before "
                "re-paying"
            )

        payment_payload = {
            "x402Version": 2,
            "payload": {
                "signature": signed.signature,
                "authorization": signed.authorization,
            },
            "accepted": {
                "scheme": "exact",
                "network": req.network,
                "asset": req.asset,
                "payTo": req.pay_to,
                "maxAmountRequired": str(req.amount_atomic),
            },
        }

        try:
            settle = self._facilitator.settle(payment_payload, req)
        except SettlementRejected:
            # Provably pre-broadcast (the facilitator's verify phase
            # definitively reported no settlement): releasing the
            # reservation cannot free money that never moved.
            self._proofs.release_reservation(reservation_id)
            raise
        except BaseException as exc:
            # W-230: AMBIGUOUS. "settle raised" is not "no settlement"
            # — the facilitator may have broadcast before the failure
            # (the response-loss-after-broadcast case is client-side
            # indistinguishable from a pre-broadcast failure). Convert
            # the reservation into an unreconciled proof: it counts
            # toward the daily cap (fail-closed), blocks re-payment of
            # this nonce (checked above), and persists until an
            # operator reconciles it against chain state. The original
            # exception still propagates — the caller must know the
            # payment outcome is unknown, never silently OK.
            self._proofs.settle_reservation(
                reservation_id,
                {
                    "payment_id": payment_id,
                    "nonce": auth_nonce,
                    "tx_hash": None,
                    "facilitator_status": "settle_exception",
                    "settle_error": type(exc).__name__,
                    "settle_success": False,
                    "status": "settlement_unreconciled",
                    "reconciled": False,
                    "carry": {
                        "gross_expected_usd": decision.gross_expected_usd,
                        "total_cost_usd": decision.total_cost_usd,
                        "fee_usd": decision.fee_usd,
                    },
                },
            )
            raise
        tx_hash = str(
            settle.get("transaction") or settle.get("txHash") or ""
        ).strip()
        settled = bool(settle.get("success")) and bool(tx_hash)
        verified = False
        if settled and self._verifier is not None:
            try:
                verified = bool(self._verifier(tx_hash, req))
            except Exception:
                verified = False

        proof = {
            "payment_id": payment_id,
            "url": url,
            "amount_usd": req.amount_usd,
            "amount_atomic": req.amount_atomic,
            "asset": req.asset,
            "network": req.network,
            "pay_to": req.pay_to,
            "nonce": auth_nonce,
            "tx_hash": tx_hash or None,
            "facilitator_status": str(settle.get("status") or ""),
            # W-228 cap accounting: settle_success records that the
            # facilitator settled (money moved) independently of
            # verification — SpentProofStore counts it toward the
            # daily cap as spent-but-unreconciled.
            "settle_success": settled,
            "status": "settled_verified" if (settled and verified) else (
                "settlement_unverified"
            ),
            "carry": {
                "gross_expected_usd": decision.gross_expected_usd,
                "total_cost_usd": decision.total_cost_usd,
                "fee_usd": decision.fee_usd,
            },
        }
        self._proofs.settle_reservation(reservation_id, proof)

        if not (settled and verified):
            logger.info(
                "x402-spend settlement NOT verified: url=%s payment_id=%s "
                "settled=%s verified=%s",
                url, payment_id, settled, verified,
            )
            raise SettlementNotVerified(
                f"settlement for payment {payment_id} is not verified "
                f"(facilitator success={bool(settle.get('success'))}, "
                f"tx={'present' if tx_hash else 'absent'}, "
                f"verifier={'confirmed' if verified else 'unconfirmed'}); "
                "pending is not paid — resource not re-requested"
            )

        status2, _headers2, raw2 = self._transport(
            url, method, body, {"X-PAYMENT": json.dumps(payment_payload)}
        )
        if status2 != 200:
            raise SpendError(
                f"paid retry for {url} returned status {status2} after "
                f"verified settlement (payment_id {payment_id}, tx "
                f"{tx_hash}); proof recorded — reconcile, do not re-pay"
            )
        # The logical payment is complete: drop the W-75 journal entry
        # so a later, genuinely new purchase of this URL signs fresh
        # (mirrors X402Buyer.fetch clearing on paid-leg success). On
        # every non-success exit above the entry survives, so a retry
        # reuses the same authorization instead of re-paying.
        self._buyer._clear_inflight(url)
        return {
            "ok": True,
            "paid": True,
            "data": json.loads(raw2 or b"{}"),
            "tx_hash": tx_hash,
            "payment_id": payment_id,
            "amount_usd": req.amount_usd,
        }

    def reconcile_unreconciled(
        self,
        nonce: str,
        *,
        settled: bool,
        tx_hash: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Operator reconciliation hook for W-230 unreconciled proofs.

        The operator looks the authorization ``nonce`` up against
        chain state (was it consumed? in which transaction?) and
        records the verdict via the proof store. On a definitive NOT
        settled verdict the W-75 in-flight journal entry for the
        record's URL is also cleared, so the next fetch of that URL
        signs a fresh authorization instead of wedging on the dead
        one. On a settled verdict the journal is left untouched: the
        spent authorization must never be replayed, and what to do
        about the undelivered resource is the operator's call.
        Returns the resolved record, or None when no unreconciled
        proof carries that nonce.
        """
        record = self._proofs.reconcile_unreconciled(
            nonce=nonce, settled=settled, tx_hash=tx_hash
        )
        if record is not None and not settled:
            self._buyer._clear_inflight(str(record.get("url") or ""))
        return record


def spend_configured(environ: Optional[dict] = None) -> dict[str, Any]:
    """Readiness snapshot (names/presence only — never values)."""
    env = os.environ if environ is None else environ
    return {
        "facilitator_url_set": bool((env.get(ENV_FACILITATOR_URL) or "").strip()),
        "live_enabled": (env.get(ENV_SPEND_ENABLED) or "").strip() == "1",
        "cdp_key_id_set": bool((env.get(ENV_CDP_KEY_ID) or "").strip()),
        "cdp_key_secret_set": bool((env.get(ENV_CDP_KEY_SECRET) or "").strip()),
    }
