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
   enforced client-side against the durable spent-proof store.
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

    One record per payment attempt that reached the facilitator. Only
    ``settled_verified`` records count toward the daily spend total —
    an unverified settlement is recorded for reconciliation but never
    treated as paid.
    """

    def __init__(self, path: Path | str) -> None:
        self._store = LockedJsonStore(
            path, default={"proofs": []}, fail_closed=True
        )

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
        return sum(
            float(p.get("amount_usd") or 0)
            for p in self.all()
            if p.get("status") == "settled_verified" and p.get("day") == day
        )

    def spent_today_usd(self) -> float:
        return self.spent_on_usd(_utc_day())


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
            return self._post_fn(url, body)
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
        verify = self._post(self._base + "/verify", body)
        if not verify.get("isValid"):
            raise SettlementNotVerified(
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

        signed = self._buyer.sign_authorization(req)
        payment_id = hashlib.sha256(
            f"{req.nonce}|{req.pay_to}|{req.amount_atomic}|{url}".encode()
        ).hexdigest()[:32]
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

        settle = self._facilitator.settle(payment_payload, req)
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
            "nonce": req.nonce,
            "tx_hash": tx_hash or None,
            "facilitator_status": str(settle.get("status") or ""),
            "status": "settled_verified" if (settled and verified) else (
                "settlement_unverified"
            ),
            "carry": {
                "gross_expected_usd": decision.gross_expected_usd,
                "total_cost_usd": decision.total_cost_usd,
                "fee_usd": decision.fee_usd,
            },
        }
        self._proofs.record(proof)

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
        return {
            "ok": True,
            "paid": True,
            "data": json.loads(raw2 or b"{}"),
            "tx_hash": tx_hash,
            "payment_id": payment_id,
            "amount_usd": req.amount_usd,
        }


def spend_configured(environ: Optional[dict] = None) -> dict[str, Any]:
    """Readiness snapshot (names/presence only — never values)."""
    env = os.environ if environ is None else environ
    return {
        "facilitator_url_set": bool((env.get(ENV_FACILITATOR_URL) or "").strip()),
        "live_enabled": (env.get(ENV_SPEND_ENABLED) or "").strip() == "1",
        "cdp_key_id_set": bool((env.get(ENV_CDP_KEY_ID) or "").strip()),
        "cdp_key_secret_set": bool((env.get(ENV_CDP_KEY_SECRET) or "").strip()),
    }
