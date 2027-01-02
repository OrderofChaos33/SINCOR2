"""x402 trust-data API — the standard facilitator flow (InovTrust shape).

    GET /api/x402                            free discovery document
    GET /api/x402/sanctions-screen?address=  paid, $0.01 USDC on Base
    GET /api/x402/kya-trust-score?agent_id=|wallet=
                                             paid, $0.02 USDC on Base
    GET /api/x402/leads/lookup?q=|domain=|org=
                                             paid, $0.50 USDC on Base
    GET /api/x402/contract-report?address=   stub: 404, never charged

    GET /api/x402/agents/standing?agent_id=|wallet=
                                             paid, $0.02 USDC on Base

Flow (scheme ``exact``, EIP-3009 USDC on Base; x402 **v2 primary,
v1 accepted**): the agent calls the endpoint; without a payment
header it gets ``402`` with the server's own v2 ``accepts[]`` terms,
a v2 ``resource`` object and an ``extensions.bazaar`` discovery
declaration (the Coinbase Bazaar / agentic.market indexing shape),
plus the same document in the ``PAYMENT-REQUIRED`` header. A v1
challenge shape is served when the client asks (``X-X402-Version: 1``
header or ``?x402Version=1``). The agent signs a USDC authorization
and retries with the ``PAYMENT-SIGNATURE`` header (v2) or the
``X-PAYMENT`` header (v1) — both are accepted and validated against
the same server-side requirement; the server verifies and settles
through a facilitator (the facilitator broadcasts and pays gas);
the answer returns in the same response with the settlement
transaction hash in the ``PAYMENT-RESPONSE`` and
``X-PAYMENT-RESPONSE`` headers (base64 JSON). No account, no API
key — the signed payment is the credential.

Charge-only-when-ready contract (the InovTrust rule, enforced here):

- Malformed input is a 400 BEFORE any payment processing — the
  facilitator is never called.
- No data is a 404 BEFORE payment (unknown KYA agent; the contract
  report, for which no automated analyzer exists yet — see the stub).
- An unusable data source is a 503 BEFORE payment (stale OFAC
  snapshot — the sanctions screen's own fail-closed rule).
- The answer is fully computed BEFORE settlement; settlement happens
  only when the answer is in hand, and the answer is released only
  after settlement succeeds.
- A replayed authorization is a 409: the canonical payment reference
  (the vendored sincor-x402 W-146 derivation over the normalized
  EIP-3009 authorization + signature) is consumed exactly once,
  process-locally, under a lock spanning verify -> settle -> consume,
  so one authorization can never buy two answers in this process.
  (On-chain, the EIP-3009 nonce itself is single-use, so a cross-
  process replay fails at the facilitator's settle regardless.)
- The reference is RESERVED before the answer is computed (dev-watch
  hedge 547): response-gating alone would still let 20 concurrent
  copies of one authorization execute the handler 20 times — one
  settlement, twenty handler runs, and any metered upstream behind
  the handler would be drained 20-for-1. The atomic reservation
  (check-and-claim in one lock) makes copies 2..N fail with 409
  BEFORE the handler runs. A reservation is released — never
  consumed — whenever the call is not charged (400/404/503 answer,
  failed verification, failed settlement), so an authorization is
  only ever burned by an answer actually served.

Relationship to the existing x402 surfaces: this module is ADDITIVE.
The billing blueprint's bound-challenge/token flow (``/api/x402/*``
challenge routes, ``mvp_blueprints/billing.py``) and the escrowed
``/x402-live/*`` endpoints (``lane3.py``) are untouched; the same two
data resources are also priced there in the legacy flow
(``config/x402_pricing.yaml``: wallet-sanctions-screen $0.005,
kya-trust-score $0.015). This surface prices the standard
facilitator-settled flow at $0.01 / $0.02 — see BUILD-REPORT.md for
the justification. The data itself is served by the SAME real serve
functions (``sanctions_screen.serve_sanctions_screen``,
``kya_trust_score.serve_kya_trust_score``), never reimplemented here.

Facilitator: any object implementing the ``FacilitatorClient``
protocol below (verify / settle against the standard facilitator HTTP
API — POST {base}/verify, POST {base}/settle with
``{x402Version, paymentPayload, paymentRequirements}``, the contract
spoken by PayAI, Coinbase CDP and the x402.org testnet facilitator).
``HttpFacilitatorClient`` is the production client; the base URL comes
from ``SINCOR_X402_FACILITATOR_URL`` (the same env var lane3 reads)
and defaults to the recommended keyless route,
``https://facilitator.payai.network``. An optional bearer key from
``SINCOR_X402_FACILITATOR_API_KEY`` is attached when set (PayAI
merchant-portal keys; needed only past the free-credit tier) and is
never logged or returned.

CDP Facilitator (Bazaar indexing path): when CDP API credentials are
present in the environment (``CDP_API_KEY_ID`` + ``CDP_API_KEY_SECRET``,
an EC key PEM minted into per-request ES256 JWTs exactly as
``sincor2.onramp`` and lane3 do, or a raw ``CDP_API_KEY`` bearer),
``facilitator_from_env`` returns a ``CdpFacilitatorClient`` pointed at
``https://api.cdp.coinbase.com/platform/v2/x402`` speaking x402 v2 —
settlement through CDP is what catalogs these routes in the Bazaar.
Credentials are attached ONLY to that host over HTTPS and credentialed
requests refuse redirects (the lane3/PR #691 rule). When the keys are
absent the existing keyless facilitator path keeps working unchanged
— the CDP wiring is configured-off, never a hard dependency. For v2
payments the facilitator payload always carries ``resource`` and
``extensions`` (injected server-side when the client omitted them):
the Bazaar indexer reads discovery data from exactly those fields at
settle time.

Pricing: the catalog's prices come from ``config/x402_pricing.yaml``
(the ``trust_api.resources`` section) — the single source the
discovery document, the challenges and the Bazaar declarations all
read. The in-code price constants below are fallbacks for a missing
or unreadable config only.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Protocol, Tuple
from urllib.parse import urlparse

from sincor2 import kya_trust_score, sanctions_screen, x402_agent_standing, x402_contract_screen, x402_intel, x402_settlement_proof, x402_verdict

from sincor2 import x402_authorize_verify as x402_authorize_verify_module
_log = logging.getLogger(__name__)

# --- Constants --------------------------------------------------------------

USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
NETWORK = "base"
NETWORK_CAIP2 = "eip155:8453"
CHAIN_ID = 8453

#: SINCOR treasury — the pricing config's defaults.treasury
#: (config/x402_pricing.yaml) and lane3's TREASURY_WALLET.
DEFAULT_PAY_TO = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"

FACILITATOR_URL_ENV = "SINCOR_X402_FACILITATOR_URL"
FACILITATOR_KEY_ENV = "SINCOR_X402_FACILITATOR_API_KEY"
PAY_TO_ENV = "SINCOR_X402_PAYTO"
DEFAULT_FACILITATOR_URL = "https://facilitator.payai.network"

#: Coinbase CDP Facilitator (x402 v2; settlement through CDP is what
#: catalogs a route in the Bazaar). Credential env names follow the
#: repo's existing CDP convention (sincor2.onramp, lane3,
#: base_agentkit): CDP_API_KEY_ID + CDP_API_KEY_SECRET (EC PEM ->
#: ES256 JWT), or CDP_API_KEY as a raw bearer fallback.
CDP_FACILITATOR_URL = "https://api.cdp.coinbase.com/platform/v2/x402"
CDP_KEY_ID_ENV = "CDP_API_KEY_ID"
CDP_KEY_SECRET_ENV = "CDP_API_KEY_SECRET"
CDP_KEY_ENV = "CDP_API_KEY"
CDP_HOSTS_ENV = "SINCOR_X402_CDP_HOSTS"
DEFAULT_CDP_HOSTS = ("api.cdp.coinbase.com",)

MAX_TIMEOUT_SECONDS = 120

# Prices (USDC, 6 decimals). Justified in BUILD-REPORT.md. These
# constants are FALLBACKS only: the governing prices are read from
# config/x402_pricing.yaml (trust_api.resources) by _load_config_prices
# below, so the catalog can never drift from the pricing config again.
SANCTIONS_PRICE_ATOMIC = "10000"   # $0.01
KYA_PRICE_ATOMIC = "20000"         # $0.02
VERDICT_PRICE_ATOMIC = "50000"     # $0.05
LEAD_PRICE_ATOMIC = "500000"       # $0.50

PRICING_CONFIG_PATH = (Path(__file__).resolve().parents[2]
                       / "config" / "x402_pricing.yaml")


def _load_config_prices() -> Dict[str, str]:
    """Trust-API prices from config/x402_pricing.yaml
    (``trust_api.resources.<id>.amount_usdc`` -> atomic string).

    Fail-soft by design: a missing or malformed config returns {}
    and the in-code fallback constants govern, so a config accident
    can never take the paid surface down or silently reprice it.
    """
    try:
        import yaml
        data = yaml.safe_load(
            PRICING_CONFIG_PATH.read_text(encoding="utf-8")) or {}
        section = (data.get("trust_api") or {}).get("resources") or {}
        prices: Dict[str, str] = {}
        for resource_id, entry in section.items():
            if isinstance(entry, dict) \
                    and entry.get("amount_usdc") is not None:
                prices[str(resource_id)] = str(int(round(
                    float(entry["amount_usdc"]) * 1_000_000)))
        return prices
    except Exception:
        return {}


_CONFIG_PRICES = _load_config_prices()


def _price(resource_id: str, fallback_atomic: str) -> str:
    return _CONFIG_PRICES.get(resource_id, fallback_atomic)

#: Lead-lookup index location: the ``LEAD_INDEX_PATH`` env var when
#: set (production points it at the real, gitignored index built by
#: ``scripts/export_lead_index.py``), otherwise the tiny fictional
#: fixture index committed at ``fixtures/lead-index.json``.
LEAD_INDEX_PATH_ENV = "LEAD_INDEX_PATH"
DEFAULT_LEAD_INDEX_PATH = (Path(__file__).resolve().parents[2]
                           / "fixtures" / "lead-index.json")
LEAD_LOOKUP_CAP = 10


AUTHORIZE_VERIFY_PRICE_ATOMIC = "20000"  # $0.02
SETTLEMENT_PROOF_PRICE_ATOMIC = "20000"  # $0.02
AGENT_STANDING_PRICE_ATOMIC = "20000"  # $0.02
CONTRACT_SCREEN_PRICE_ATOMIC = "250000"  # $0.25
INTEL_PRICE_ATOMIC = "100000"      # $0.10
# --- Facilitator client interface ------------------------------------------

@dataclass
class VerifyResult:
    is_valid: bool
    payer: str = ""
    invalid_reason: str = ""


@dataclass
class SettleResult:
    success: bool
    transaction: str = ""
    payer: str = ""
    error_reason: str = ""


class FacilitatorClient(Protocol):
    """The standard x402 facilitator contract, split in two calls.

    ``verify`` moves nothing. ``settle`` broadcasts the EIP-3009
    transferWithAuthorization (facilitator pays gas) and returns the
    on-chain transaction hash. Implementations must fail closed:
    transport errors and malformed responses are invalid / failed
    results, never exceptions leaking into the serve path.
    """

    def verify(self, payment_payload: Dict[str, Any],
               payment_requirements: Dict[str, Any]) -> VerifyResult:
        ...

    def settle(self, payment_payload: Dict[str, Any],
               payment_requirements: Dict[str, Any]) -> SettleResult:
        ...


class HttpFacilitatorClient:
    """Production facilitator client (standard facilitator HTTP API)."""

    def __init__(self, base_url: str, *, api_key: str = "",
                 timeout: float = 15.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout

    def _post(self, path: str, payment_payload: Dict[str, Any],
              payment_requirements: Dict[str, Any]) -> Dict[str, Any]:
        body = {
            "x402Version": int(payment_payload.get("x402Version") or 1),
            "paymentPayload": payment_payload,
            "paymentRequirements": payment_requirements,
        }
        headers = {"Content-Type": "application/json"}
        headers.update(self._auth_headers(self._base_url + path))
        req = urllib.request.Request(
            self._base_url + path,
            data=json.dumps(body).encode("utf-8"),
            headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _auth_headers(self, url: str) -> Dict[str, str]:
        if self._api_key:
            return {"Authorization": f"Bearer {self._api_key}"}
        return {}

    def verify(self, payment_payload, payment_requirements):
        try:
            data = self._post("/verify", payment_payload,
                              payment_requirements)
        except Exception as exc:  # transport/HTTP error: fail closed
            return VerifyResult(
                False, invalid_reason=f"facilitator_unreachable: {exc}")
        if not isinstance(data, dict):
            return VerifyResult(False, invalid_reason="facilitator_malformed_response")
        return VerifyResult(
            is_valid=bool(data.get("isValid")),
            payer=str(data.get("payer") or ""),
            invalid_reason=str(data.get("invalidReason") or ""),
        )

    def settle(self, payment_payload, payment_requirements):
        try:
            data = self._post("/settle", payment_payload,
                              payment_requirements)
        except Exception as exc:  # transport/HTTP error: fail closed
            return SettleResult(
                False, error_reason=f"facilitator_unreachable: {exc}")
        if not isinstance(data, dict):
            return SettleResult(False, error_reason="facilitator_malformed_response")
        return SettleResult(
            success=bool(data.get("success")),
            transaction=str(data.get("transaction") or ""),
            payer=str(data.get("payer") or ""),
            error_reason=str(data.get("errorReason") or ""),
        )


def _cdp_hosts() -> Tuple[str, ...]:
    raw = (os.environ.get(CDP_HOSTS_ENV) or "").strip()
    if raw:
        return tuple(h.strip().lower() for h in raw.split(",") if h.strip())
    return DEFAULT_CDP_HOSTS


def _cdp_credentials() -> Optional[Tuple[str, str, str]]:
    """(kind, key_id_or_token, secret_pem) for the CDP facilitator, or
    None when no CDP credential form is present. Same convention as
    sincor2.onramp._credentials: PEM pair -> ES256 JWT; raw key ->
    bearer. Env values are never logged or returned."""
    key_id = (os.environ.get(CDP_KEY_ID_ENV) or "").strip()
    secret = (os.environ.get(CDP_KEY_SECRET_ENV) or "").strip()
    raw = (os.environ.get(CDP_KEY_ENV) or "").strip()
    if key_id and secret and "BEGIN" in secret and "PRIVATE KEY" in secret:
        return ("jwt", key_id, secret)
    if raw:
        return ("bearer", raw, "")
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects on credentialed requests (lane3/PR #691 rule):
    urllib would otherwise re-send the Authorization header to the
    redirect target, leaking the CDP credential to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


class CdpFacilitatorClient(HttpFacilitatorClient):
    """Coinbase CDP Facilitator client (x402 v2).

    Same verify/settle contract as the standard client, with CDP API
    authentication: a per-request ES256 JWT minted from
    CDP_API_KEY_ID + CDP_API_KEY_SECRET, scoped by the ``uris`` claim
    to the exact method+host+path (the scheme sincor2.onramp and
    lane3 already use), or a raw CDP_API_KEY bearer fallback.
    Credentials are attached ONLY when the request URL is HTTPS and
    its host is on the CDP allowlist, and credentialed requests
    refuse redirects. With no credentials the client still speaks
    the v2 contract and fails closed on the facilitator's answer —
    it never fabricates a verification or a settlement.
    """

    def __init__(self, base_url: str = CDP_FACILITATOR_URL, *,
                 timeout: float = 15.0) -> None:
        super().__init__(base_url, api_key="", timeout=timeout)

    def _auth_headers(self, url: str) -> Dict[str, str]:
        parsed = urlparse(url)
        if parsed.scheme != "https" or \
                (parsed.hostname or "").lower() not in _cdp_hosts():
            return {}
        creds = _cdp_credentials()
        if creds is None:
            return {}
        kind, key_id, secret = creds
        if kind == "bearer":
            return {"Authorization": f"Bearer {key_id}"}
        try:
            import jwt as pyjwt
        except Exception:
            return {}
        now = int(time.time())
        token = pyjwt.encode(
            {"iss": "cdp", "nbf": now, "exp": now + 120,
             "sub": key_id,
             "uris": [f"POST {parsed.netloc}{parsed.path}"]},
            secret, algorithm="ES256",
            headers={"kid": key_id, "nonce": secrets.token_hex(16)})
        return {"Authorization": f"Bearer {token}"}

    def _post(self, path: str, payment_payload: Dict[str, Any],
              payment_requirements: Dict[str, Any]) -> Dict[str, Any]:
        body = {
            "x402Version": 2,
            "paymentPayload": payment_payload,
            "paymentRequirements": payment_requirements,
        }
        url = self._base_url + path
        headers = {"Content-Type": "application/json"}
        headers.update(self._auth_headers(url))
        req = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"),
            headers=headers, method="POST")
        if "Authorization" in headers:
            opener = urllib.request.build_opener(_NoRedirectHandler())
        else:
            opener = urllib.request.build_opener()
        with opener.open(req, timeout=self._timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))


def facilitator_from_env() -> HttpFacilitatorClient:
    """Build the production facilitator client from the environment.

    CDP wiring: when CDP API credentials are present, or the
    facilitator URL is explicitly pointed at the CDP host, the CDP
    client (v2, Bazaar-indexing) is used. Otherwise the keyless
    standard client keeps working exactly as before.
    """
    base_url = ((os.environ.get(FACILITATOR_URL_ENV) or "").strip()
                or DEFAULT_FACILITATOR_URL)
    host = (urlparse(base_url).hostname or "").lower()
    if host in _cdp_hosts() or _cdp_credentials() is not None:
        if host not in _cdp_hosts():
            base_url = CDP_FACILITATOR_URL
        return CdpFacilitatorClient(base_url)
    return HttpFacilitatorClient(
        base_url,
        api_key=(os.environ.get(FACILITATOR_KEY_ENV) or "").strip(),
    )


# --- Payment requirement / discovery ----------------------------------------

def _requirement(resource_path: str, amount_atomic: str,
                 description: str, pay_to: str) -> Dict[str, Any]:
    return {
        "scheme": "exact",
        "network": NETWORK,
        "maxAmountRequired": str(amount_atomic),
        "asset": USDC_BASE,
        "payTo": pay_to,
        "maxTimeoutSeconds": MAX_TIMEOUT_SECONDS,
        "resource": resource_path,
        "description": description,
        "mimeType": "application/json",
        "extra": {"name": "USD Coin", "version": "2"},
    }


def _requirement_v2(resource_path: str, amount_atomic: str,
                    description: str, pay_to: str) -> Dict[str, Any]:
    """The x402 v2 PaymentRequirements shape: CAIP-2 network and
    ``amount`` (v1's ``maxAmountRequired``), no ``resource`` field —
    in v2 the resource travels as its own object beside ``accepts``."""
    return {
        "scheme": "exact",
        "network": NETWORK_CAIP2,
        "amount": str(amount_atomic),
        "asset": USDC_BASE,
        "payTo": pay_to,
        "maxTimeoutSeconds": MAX_TIMEOUT_SECONDS,
        "extra": {"name": "USD Coin", "version": "2"},
    }


def _resource_info(res: Dict[str, Any]) -> Dict[str, Any]:
    """The v2 resource object for one catalog resource."""
    return {
        "url": res["path"],
        "description": res["description"],
        "mimeType": "application/json",
    }


def _load_bazaar_builder():
    """The vendored sincor-x402 Bazaar extension builder + validator
    (the package's ONE generator, method-aware: GET resources declare
    queryParams, body methods declare a JSON body). Loaded exactly
    like the other vendored helpers in this module."""
    vendored = (Path(__file__).resolve().parents[2]
                / "packages" / "sincor-x402" / "src")
    import sys
    if vendored.is_dir() and str(vendored) not in sys.path:
        sys.path.insert(0, str(vendored))
    from sincor_x402.discovery import (
        build_bazaar_extension,
        validate_bazaar_extension,
    )
    return build_bazaar_extension, validate_bazaar_extension


def _example_value(name: str, prop: Dict[str, Any]) -> Any:
    """Type-valid example value for one input-schema property."""
    if name in ("address", "wallet", "wallet_address", "payee_wallet",
                "payer_wallet"):
        return "0x0000000000000000000000000000000000000000"
    ptype = prop.get("type")
    if ptype == "integer":
        return 0
    if ptype == "number":
        return 0
    if ptype == "boolean":
        return False
    if ptype == "array":
        return []
    if ptype == "object":
        return {}
    return ""


def bazaar_extension_for(res: Dict[str, Any]) -> Dict[str, Any]:
    """The ``extensions`` block declaring one resource to the Bazaar:
    ``{"bazaar": {"info": ..., "schema": ...}}`` built from the
    resource's own method and input schema, with a type-valid
    example. Validated locally with the vendored validator before
    it is ever served — a malformed declaration raises here, at
    build time, never silently ships."""
    build, validate = _load_bazaar_builder()
    example = {
        name: _example_value(name, prop)
        for name, prop in (res["input"].get("properties") or {}).items()
        if isinstance(prop, dict)
    }
    extension = build(
        method=res["method"],
        body_schema=res["input"],
        example_body=example,
        output_example={"ok": True, "resource": res["id"]},
    )
    problems = validate(extension)
    if problems:
        raise ValueError(
            f"bazaar declaration invalid for {res['id']}: {problems}")
    return extension


def _usd(atomic: str) -> str:
    return f"{int(atomic) / 1_000_000:.2f}"


_RESOURCES: Tuple[Dict[str, Any], ...] = (
    {
        "id": "sanctions-screen",
        "method": "GET",
        "path": "/api/x402/sanctions-screen",
        "amount_atomic": _price("sanctions-screen", SANCTIONS_PRICE_ATOMIC),
        "available": True,
        "input": {
            "type": "object",
            "properties": {
                "address": {
                    "type": "string",
                    "description": "EVM wallet address to screen "
                                   "(query parameter)",
                },
            },
            "required": ["address"],
        },
        "description": (
            "Pre-transaction OFAC SDN sanctions check for one wallet "
            "address: flagged with the matching SDN entry metadata, "
            "or clean — with the snapshot provenance on every answer."),
        "backed_by": (
            "SINCOR's vendored OFAC SDN snapshot (19,600 entries, "
            "publication-dated, refreshed daily; the same snapshot "
            "the production compliance screen enforces, fail-closed "
            "past 48h — a stale snapshot answers 503 and is never "
            "charged)."),
    },
    {
        "id": "kya-trust-score",
        "method": "GET",
        "path": "/api/x402/kya-trust-score",
        "amount_atomic": _price("kya-trust-score", KYA_PRICE_ATOMIC),
        "available": True,
        "input": {
            "type": "object",
            "properties": {
                "agent_id": {
                    "type": "string",
                    "description": "KYA agent id (query parameter)",
                },
                "wallet": {
                    "type": "string",
                    "description": "Agent wallet address (query "
                                   "parameter; agent_id or wallet)",
                },
            },
        },
        "description": (
            "Know-Your-Agent trust score (0-100) with the full "
            "auditable component breakdown, computed from records "
            "that actually exist — an agent with no record answers "
            "404 and is never charged."),
        "backed_by": (
            "The SINCOR KYA registry, the on-chain stake ledger's "
            "own reputation score, and the A2A settlement ledger — "
            "three real stores, every component recomputable by "
            "hand from the response."),
    },
    {
        "id": "payment-verdict",
        "method": "POST",
        "path": "/api/x402/verdict",
        "amount_atomic": _price("payment-verdict", VERDICT_PRICE_ATOMIC),
        "available": True,
        "input": {
            "type": "object",
            "properties": {
                "payer_wallet": {
                    "type": "string",
                    "description": "Payer EVM wallet address (JSON "
                                   "body; or payer_agent_id)",
                },
                "payer_agent_id": {
                    "type": "string",
                    "description": "Payer KYA agent id (JSON body; "
                                   "or payer_wallet)",
                },
                "payee_wallet": {
                    "type": "string",
                    "description": "Payee EVM wallet address "
                                   "(JSON body)",
                },
                "amount": {
                    "type": "number",
                    "description": "Proposed payment amount "
                                   "(JSON body, positive number)",
                },
                "purpose": {
                    "type": "string",
                    "description": "Optional payment purpose "
                                   "(JSON body)",
                },
                "authorization_record": {
                    "type": "object",
                    "description": "Optional fee-authorization "
                                   "record + signatures (JSON body)",
                },
            },
            "required": ["payee_wallet", "amount"],
        },
        "description": (
            "Pre-payment verdict (allow / hold / block) for one "
            "proposed payment: both parties sanctions-screened, "
            "payer KYA standing checked, and a supplied "
            "authorization record verified as far as server-side "
            "data allows — rule-based, no numeric risk score."),
        "backed_by": (
            "The same vendored OFAC SDN snapshot as the sanctions "
            "screen (fail-closed past 48h — a stale snapshot "
            "answers 503 and is never charged), the SINCOR KYA "
            "registry, and the fee-authorization verifier "
            "(sincor2.onchain.fee_authorization). Single-use and "
            "revocation status of a supplied authorization record "
            "is checked against the server-side SEAL registry "
            "(sincor2.onchain.seal_registry) whenever one is "
            "configured; only with no registry configured does a "
            "supplied record cap the verdict at hold, reported as "
            "not_checked in the response."),
    },
    {
        "id": "lead-lookup",
        "method": "GET",
        "path": "/api/x402/leads/lookup",
        "amount_atomic": _price("lead-lookup", LEAD_PRICE_ATOMIC),
        "available": True,
        "input": {
            "type": "object",
            "properties": {
                "q": {
                    "type": "string",
                    "description": "Free text, case-insensitive "
                                   "substring match against org and "
                                   "name (query parameter)",
                },
                "domain": {
                    "type": "string",
                    "description": "Exact email-domain match "
                                   "(query parameter)",
                },
                "org": {
                    "type": "string",
                    "description": "Org match, case-insensitive "
                                   "substring (query parameter)",
                },
            },
        },
        "description": (
            "Business-lead lookup over SINCOR's curated lead index: "
            "matching contacts (name, org, business email, outreach "
            "hook, source URL), capped at 10 per call. At least one "
            "of q, domain or org is required (400 otherwise, never "
            "charged); no match answers 404 and is never charged."),
        "backed_by": (
            "The SINCOR lead index built by "
            "scripts/export_lead_index.py from the curated lead "
            "bank — business domains only (personal-mail domains "
            "are excluded at export), deduped by email."),
    },
    {
        "id": "authorization-verify",
        "method": "POST",
        "path": "/api/x402/authorize/verify",
        "amount_atomic": _price("authorization-verify", AUTHORIZE_VERIFY_PRICE_ATOMIC),
        "available": True,
        "input": {
            "type": "object",
            "properties": {
                "record": {
                    "type": "object",
                    "description": "Authorization record in the "
                                   "canonical fee_authorization shape "
                                   "(canonical_dict fields) plus a "
                                   "signatures list of approver "
                                   "EIP-712 signatures (JSON body)",
                },
                "expected": {
                    "type": "object",
                    "description": "Optional scope expectations: "
                                   "payee, amount, purpose (aliases "
                                   "for treasury / amount_wei / "
                                   "capability) or the native "
                                   "check_plan_scope fields",
                },
            },
            "required": ["record"],
        },
        "description": (
            "Verification of one signed fee-conversion "
            "authorization record: signature quorum, expiry and "
            "(when expectations are supplied) plan scope, each "
            "reported individually. A well-formed record with a "
            "failing check is a computed answer and is charged; "
            "a malformed record is a 400 and is never charged."),
        "backed_by": (
            "The canonical sincor2.onchain.fee_authorization "
            "verification primitives (EIP-712 typed-data signer "
            "recovery and EIP-1271 smart-account validation, "
            "check_plan_scope). Single-use/revocation status is "
            "checked against the server-side SEAL registry "
            "(sincor2.onchain.seal_registry: consumed-nonce and "
            "revocation store) whenever one is configured; it is "
            "reported as not_checked only when the registry is "
            "disabled, and this endpoint never fabricates that pass."),
    },
    {
        "id": "settlement-proof",
        "method": "GET",
        "path": "/api/x402/settlements/proof",
        "amount_atomic": _price("settlement-proof", SETTLEMENT_PROOF_PRICE_ATOMIC),
        "available": True,
        "input": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Marketplace task id (query "
                                   "parameter)",
                },
                "settlement_id": {
                    "type": "string",
                    "description": "Settlement record id — the "
                                   "task's proof_id (query "
                                   "parameter; task_id or "
                                   "settlement_id)",
                },
            },
        },
        "description": (
            "Proof of settlement for one marketplace task: poster, "
            "winning agent, winning bid, payout and settlement "
            "timestamp from the marketplace's own task record — an "
            "unknown id answers 404 and is never charged; a task "
            "that has not settled answers with its real state and "
            "no settlement fields."),
        "backed_by": (
            "The marketplace's in-process Fabric task store (the "
            "same store behind the A2A pool/task endpoints), whose "
            "records the settlement path writes."),
    },
    {
        "id": "agent-standing",
        "method": "GET",
        "path": "/api/x402/agents/standing",
        "amount_atomic": _price("agent-standing", AGENT_STANDING_PRICE_ATOMIC),
        "available": True,
        "input": {
            "type": "object",
            "properties": {
                "agent_id": {
                    "type": "string",
                    "description": "KYA agent id (query parameter)",
                },
                "wallet": {
                    "type": "string",
                    "description": "Agent wallet address (query "
                                   "parameter; agent_id or wallet)",
                },
            },
        },
        "description": (
            "Know-Your-Agent standing for one agent: KYA "
            "registration status (the registry's own status, "
            "verbatim), verified flag, stake/bond standing, "
            "settlement count and trust score — an agent with no "
            "record in any store answers 404 and is never charged."),
        "backed_by": (
            "The same three real stores as the KYA trust score: "
            "the SINCOR KYA registry record, the stake ledger's "
            "agent view, and the A2A settlement ledger count."),
    },
    {
        "id": "contract-screen",
        "method": "GET",
        "path": "/api/x402/contracts/screen",
        "amount_atomic": _price("contract-screen", CONTRACT_SCREEN_PRICE_ATOMIC),
        "available": True,
        "input": {
            "type": "object",
            "properties": {
                "address": {
                    "type": "string",
                    "description": "Contract address to screen "
                                   "(query parameter)",
                },
            },
            "required": ["address"],
        },
        "description": (
            "Quick contract SCREEN — not an audit: OFAC sanctions "
            "screen of the address plus a live contract-code check "
            "on Base, graded clear / caution / flagged with reasons. "
            "The deployer is NOT checked (no deployer-resolution "
            "utility exists server-side) and the payload says so."),
        "backed_by": (
            "The vendored OFAC SDN snapshot (same screen as the "
            "sanctions resource) and eth_getCode over the repo's "
            "Base JSON-RPC helper; when RPC is unavailable the "
            "screen degrades to caution with chain checks marked "
            "unavailable, never a fabricated grade."),
    },
    {
        "id": "threat-intel",
        "method": "GET",
        "path": "/api/x402/intel",
        "amount_atomic": _price("threat-intel", INTEL_PRICE_ATOMIC),
        "available": True,
        "input": {
            "type": "object",
            "properties": {
                "q": {
                    "type": "string",
                    "description": "Keyword matched case-insensitively "
                                   "over title and summary (query "
                                   "parameter)",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max items, default 10, clamped "
                                   "1..50 (query parameter)",
                },
            },
        },
        "description": (
            "Threat-intel items: public CVEs, publicly reported "
            "campaigns and public protocol advisories ONLY — never "
            "undisclosed findings. Ships a hand-curated starter set "
            "(the response's mode field says so); query by keyword "
            "or take the latest items newest-first."),
        "backed_by": (
            "A packaged data snapshot "
            "(src/sincor2/data/x402_intel_items.json) exported by "
            "scripts/export_x402_intel.py from the dev-watch log "
            "under the public-only content rule; the snapshot "
            "carries its included/excluded counts."),
    },
    {
        "id": "contract-security-report",
        "method": "GET",
        "path": "/api/x402/contract-report",
        "amount_atomic": None,
        "available": False,
        "input": {
            "type": "object",
            "properties": {
                "address": {
                    "type": "string",
                    "description": "Contract address (query parameter)",
                },
            },
            "required": ["address"],
        },
        "description": (
            "Automated smart-contract security report — NOT YET "
            "AVAILABLE. SINCOR has no automated contract analyzer "
            "today (its security work is the human red-team program "
            "behind VENOM/BITE), so this call answers 404 and is "
            "never charged rather than selling a fabricated report."),
        "backed_by": (
            "Nothing yet — deliberately unbacked and uncharged "
            "until a real analyzer exists."),
    },
)


def discovery_document(pay_to: str) -> Dict[str, Any]:
    """The free discovery document (``GET /api/x402`` and
    ``GET /.well-known/x402``): every available call with its v2
    ``accepts`` terms and its Bazaar discovery declaration, its
    price, asset, network and payTo, and one honest line about its
    backing. Prices come from config/x402_pricing.yaml via
    ``_load_config_prices`` — this document and the served
    challenges cannot drift from the config.

    Unavailable resources are NOT listed: a discoverable set that
    advertises an unbacked call would fail Bazaar schema validation
    and mislead buyers. contract-security-report stays unlisted
    until a real automated analyzer backs it (its route still
    answers an honest, never-charged 404)."""
    resources = []
    for res in _RESOURCES:
        if not res["available"]:
            continue
        entry = {
            "id": res["id"],
            "method": res["method"],
            "path": res["path"],
            "available": True,
            "description": res["description"],
            "backed_by": res["backed_by"],
            "input": res["input"],
            "price_usdc": _usd(res["amount_atomic"]),
            "amount_atomic": res["amount_atomic"],
            "asset": USDC_BASE,
            "network": NETWORK,
            "network_caip2": NETWORK_CAIP2,
            "payTo": pay_to,
            "scheme": "exact",
            "resource": _resource_info(res),
            "accepts": [_requirement_v2(
                res["path"], res["amount_atomic"], res["description"],
                pay_to)],
            "extensions": bazaar_extension_for(res),
        }
        resources.append(entry)
    return {
        "x402Version": 2,
        "name": "SINCOR trust-data API",
        "network": NETWORK,
        "network_caip2": NETWORK_CAIP2,
        "chain_id": CHAIN_ID,
        "asset": USDC_BASE,
        "asset_symbol": "USDC",
        "payTo": pay_to,
        "payment": {
            "headers": ["PAYMENT-SIGNATURE", "X-PAYMENT"],
            "format": "base64-encoded x402 payment payload "
                      "(EIP-3009 authorization); v2 primary, "
                      "v1 payloads accepted",
            "charge_policy": "charged only when the answer is ready: "
                             "400/404/503 answers are never settled",
        },
        "resources": resources,
    }


# --- Payment plumbing ---------------------------------------------------------

def _load_payment_ref_fn() -> Callable[..., str]:
    """The vendored sincor-x402 canonical payment-ref derivation
    (W-146), preferring the in-repo source exactly as lane3 does."""
    vendored = (Path(__file__).resolve().parents[2]
                / "packages" / "sincor-x402" / "src")
    import sys
    if vendored.is_dir() and str(vendored) not in sys.path:
        sys.path.insert(0, str(vendored))
    from sincor_x402.facilitator import _stable_payment_ref
    return _stable_payment_ref


def _load_normalize_authorization_fn() -> Callable[..., Dict[str, Any]]:
    """The vendored sincor-x402 EIP-3009 authorization normalizer.

    Reused (not reinvented) for the W-246 local validation: it parses
    exactly the six EIP-3009 fields into canonical typed values
    (addresses lowercased, amounts as ints, nonce as 32-byte hex) and
    fails closed on anything missing or malformed.
    """
    vendored = (Path(__file__).resolve().parents[2]
                / "packages" / "sincor-x402" / "src")
    import sys
    if vendored.is_dir() and str(vendored) not in sys.path:
        sys.path.insert(0, str(vendored))
    from sincor_x402.facilitator import _normalize_authorization
    return _normalize_authorization


def _local_authorization_error(
        payload: Dict[str, Any], requirement: Dict[str, Any],
        normalize_authorization: Callable[..., Dict[str, Any]],
        *, now: Optional[int] = None) -> Optional[str]:
    """W-246: validate the payment authorization LOCALLY against the
    server's own requirement, before the facilitator is consulted.

    The facilitator is a third party (its URL is env-overridable); a
    compromised, misconfigured or redirected facilitator must not be
    the only validation layer. Returns a refusal reason, or None when
    the authorization covers the requirement: value >= the resource
    price, ``to`` == the configured payTo, network matches, ``now``
    inside [validAfter, validBefore], and a present, well-formed
    nonce (the normalizer requires all six EIP-3009 fields, the nonce
    as exactly 32 bytes).
    """
    network = payload.get("network")
    if network is not None and str(network) != str(requirement["network"]):
        return "network_mismatch"
    inner = payload.get("payload")
    if not isinstance(inner, dict):
        return "malformed_authorization"
    try:
        normalized = normalize_authorization(inner.get("authorization"))
    except Exception as exc:
        return f"malformed_authorization: {exc}"
    if normalized["value"] < int(requirement["maxAmountRequired"]):
        return "insufficient_value"
    if normalized["to"] != str(requirement["payTo"]).lower():
        return "payto_mismatch"
    current = int(time.time()) if now is None else now
    if current < normalized["validAfter"]:
        return "authorization_not_yet_valid"
    if current > normalized["validBefore"]:
        return "authorization_expired"
    return None


def _decode_payment_header(raw: str) -> Dict[str, Any]:
    """X-PAYMENT header: raw JSON or base64(JSON) (x402 uses both)."""
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("empty payment header")
    try:
        decoded = json.loads(raw)
    except ValueError:
        decoded = json.loads(base64.b64decode(raw).decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("payment payload is not an object")
    return decoded


def _claimed_matches_v2(payload: Dict[str, Any],
                        requirement: Dict[str, Any]) -> bool:
    """The v2 form of the accepts hedge: a v2 ``accepted`` entry
    names ``amount`` (not ``maxAmountRequired``) and a CAIP-2
    network. It must match the server's own requirement on the same
    six fields, with the network compared across both spellings
    (``eip155:8453`` == ``base``). A payload carrying no claim is
    tolerated — the facilitator still receives the server's own
    requirement, never client terms."""
    claimed = payload.get("accepted")
    if claimed is None:
        return True
    if not isinstance(claimed, dict):
        return False
    try:
        if int(claimed.get("amount")) != int(
                requirement["maxAmountRequired"]):
            return False
    except (TypeError, ValueError):
        return False
    if str(claimed.get("scheme") or "") != requirement["scheme"]:
        return False
    if str(claimed.get("network") or "") not in (
            NETWORK_CAIP2, requirement["network"]):
        return False
    if str(claimed.get("asset") or "").lower() != \
            str(requirement["asset"]).lower():
        return False
    if str(claimed.get("payTo") or "").lower() != \
            str(requirement["payTo"]).lower():
        return False
    if claimed.get("maxTimeoutSeconds") is not None:
        try:
            if int(claimed["maxTimeoutSeconds"]) != int(
                    requirement["maxTimeoutSeconds"]):
                return False
        except (TypeError, ValueError):
            return False
    return True


def _claimed_matches(payload: Dict[str, Any],
                     requirement: Dict[str, Any]) -> bool:
    """Accepts hedge: a client-claimed ``accepted`` entry must match
    the server's own requirement on the six hedge fields (amounts as
    integers, addresses case-insensitively). A payload carrying no
    claim is tolerated — the facilitator still receives the server's
    own requirement, never client terms."""
    claimed = payload.get("accepted")
    if claimed is None:
        return True
    if not isinstance(claimed, dict):
        return False
    for field in ("scheme", "network", "maxAmountRequired", "asset",
                  "payTo", "maxTimeoutSeconds"):
        if field not in claimed:
            return False
        own, theirs = requirement[field], claimed[field]
        if field in ("maxAmountRequired", "maxTimeoutSeconds"):
            try:
                if int(own) != int(theirs):
                    return False
            except (TypeError, ValueError):
                return False
        elif field in ("asset", "payTo"):
            if str(own).lower() != str(theirs).lower():
                return False
        elif str(own) != str(theirs):
            return False
    return True


class _ConsumedPayments:
    """Process-local single-use registry of payment references.

    Mirrors the platform's other process-local stores (see lane3's
    endpoint-cache note): within this process one authorization buys
    exactly one answer; across processes the EIP-3009 nonce is the
    on-chain backstop (a second settle of the same authorization
    reverts at the token contract).

    Two sets: ``_refs`` (consumed — settled and served) and
    ``_reserved`` (claimed by an in-flight request, hedge 547). The
    reservation is taken atomically BEFORE the handler computes the
    answer, so concurrent copies of one authorization cannot all
    execute the handler behind a single settlement. ``lock`` is an
    RLock so the serve path can hold it across verify -> settle ->
    consume while the registry methods re-acquire it.
    """

    def __init__(self) -> None:
        self._refs: set = set()
        self._reserved: set = set()
        self.lock = threading.RLock()

    def __contains__(self, ref: str) -> bool:
        return ref in self._refs

    def add(self, ref: str) -> None:
        self._refs.add(ref)

    def try_reserve(self, ref: str) -> bool:
        """Atomically claim ``ref`` for an in-flight request.

        False when the reference is already consumed or reserved —
        the caller must refuse (409) without running the handler.
        """
        with self.lock:
            if ref in self._refs or ref in self._reserved:
                return False
            self._reserved.add(ref)
            return True

    def consume(self, ref: str) -> None:
        """Move a reservation to consumed (settlement succeeded)."""
        with self.lock:
            self._reserved.discard(ref)
            self._refs.add(ref)

    def release(self, ref: str) -> None:
        """Drop a reservation without consuming (call not charged).

        No-op for a consumed reference, so it is safe to call from a
        finally block on every non-success exit.
        """
        with self.lock:
            self._reserved.discard(ref)


# --- Lead lookup --------------------------------------------------------------

def load_lead_index() -> Optional[list]:
    """Load the lead-lookup index (a JSON list of records carrying
    name / org / email / hook / source_url).

    The path comes from the ``LEAD_INDEX_PATH`` env var, resolved per
    call so deployments (and tests) can point it at the real index;
    the default is the committed fictional fixture. Returns None when
    the index is missing or malformed — the caller answers 503 and
    never charges.
    """
    raw = (os.environ.get(LEAD_INDEX_PATH_ENV) or "").strip()
    path = Path(raw) if raw else DEFAULT_LEAD_INDEX_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        _log.warning("lead index unreadable at %s", path)
        return None
    if not isinstance(data, list):
        return None
    records = []
    for rec in data:
        if not isinstance(rec, dict):
            continue
        records.append({
            "name": str(rec.get("name") or ""),
            "org": str(rec.get("org") or ""),
            "email": str(rec.get("email") or ""),
            "hook": str(rec.get("hook") or ""),
            "source_url": str(rec.get("source_url") or ""),
        })
    return records


def match_leads(records: list, *, q: str = "", domain: str = "",
                org: str = "") -> list:
    """Filter lead records by the lookup parameters (AND semantics
    when several are given):

    - ``q``: case-insensitive substring match against org and name.
    - ``domain``: exact match on the email domain (case-insensitive;
      a leading ``@`` is tolerated).
    - ``org``: case-insensitive substring match against the org —
      this is the documented org semantics (not exact equality), so
      ``org=acme`` matches "Acme Robotics" and "ACME Labs".
    """
    q = q.strip().lower()
    domain = domain.strip().lower().lstrip("@")
    org = org.strip().lower()
    matches = []
    for rec in records:
        if q and q not in rec["org"].lower() \
                and q not in rec["name"].lower():
            continue
        if domain:
            email_domain = rec["email"].rsplit("@", 1)[-1].lower() \
                if "@" in rec["email"] else ""
            if email_domain != domain:
                continue
        if org and org not in rec["org"].lower():
            continue
        matches.append(rec)
    return matches


# --- Serve path ---------------------------------------------------------------

def attach_x402_trust_api(app: Any, *,
                          facilitator: Optional[FacilitatorClient] = None,
                          pay_to: Optional[str] = None) -> None:
    """Register the x402 trust-data routes on a Flask app.

    Additive: routes under /api/x402*. ``facilitator`` and
    ``pay_to`` are injectable for tests; production defaults come from
    the environment (see the module docstring).
    """
    from flask import jsonify, request

    pay_to = (pay_to or os.environ.get(PAY_TO_ENV)
              or DEFAULT_PAY_TO).strip()
    facilitator = facilitator or facilitator_from_env()
    consumed = _ConsumedPayments()
    payment_ref_fn = _load_payment_ref_fn()
    normalize_authorization = _load_normalize_authorization_fn()

    requirements = {
        res["id"]: _requirement(
            res["path"], res["amount_atomic"], res["description"],
            pay_to)
        for res in _RESOURCES if res["available"]
    }
    requirements_v2 = {
        res["id"]: _requirement_v2(
            res["path"], res["amount_atomic"], res["description"],
            pay_to)
        for res in _RESOURCES if res["available"]
    }
    resources_by_id = {res["id"]: res for res in _RESOURCES}

    def _wants_v1() -> bool:
        return (request.headers.get("X-X402-Version") or "").strip() \
            == "1" or (request.args.get("x402Version") or "").strip() \
            == "1"

    def _challenge(requirement: Dict[str, Any],
                   res: Dict[str, Any]):
        """The unpaid 402. v2 by default (Bazaar's shape: resource
        object, v2 accepts, extensions.bazaar, and the same document
        in the PAYMENT-REQUIRED header); the v1 body when a legacy
        client asks for it explicitly."""
        if _wants_v1():
            return jsonify({
                "x402Version": 1,
                "error": "payment_required",
                "accepts": [requirement],
            }), 402
        body = {
            "x402Version": 2,
            "error": "payment_required",
            "resource": _resource_info(res),
            "accepts": [requirements_v2[res["id"]]],
            "extensions": bazaar_extension_for(res),
        }
        response = jsonify(body)
        response.status_code = 402
        response.headers["PAYMENT-REQUIRED"] = base64.b64encode(
            json.dumps(body).encode("utf-8")).decode("ascii")
        return response

    def _accepts_for(version: int, requirement: Dict[str, Any],
                     res: Dict[str, Any]):
        if version == 2:
            return [requirements_v2[res["id"]]]
        return [requirement]

    def _paid(resource_id: str,
              prepare: Callable[[], Tuple[int, Dict[str, Any],
                                          Optional[Dict[str, Any]]]]):
        """Shared paid-call flow. ``prepare`` returns (status, body,
        answer): a non-None answer means the answer is READY and the
        call may be charged for; otherwise (status, body) is the
        uncharged outcome (400/404/503) and the facilitator is never
        touched — even when a payment header is present.

        Hedge 547 ordering: when a payment header is present, its
        reference is RESERVED (atomic check-and-claim) before
        ``prepare`` runs, so concurrent copies of one authorization
        are refused 409 before the handler executes — not merely
        denied the response afterwards. The reservation is released
        on every uncharged exit; only a served answer consumes it.
        """
        requirement = requirements[resource_id]
        res = resources_by_id[resource_id]
        raw = (request.headers.get("X-PAYMENT")
               or request.headers.get("PAYMENT-SIGNATURE") or "")
        payload: Optional[Dict[str, Any]] = None
        payload_version = 1
        ref: Optional[str] = None
        if raw:
            try:
                payload = _decode_payment_header(raw)
            except Exception:
                return jsonify({
                    "ok": False, "error": "malformed_payment_header"}), 400
            try:
                payload_version = int(payload.get("x402Version") or 1)
            except (TypeError, ValueError):
                payload_version = 1
            claimed_ok = (
                _claimed_matches_v2(payload, requirement)
                if payload_version == 2
                else _claimed_matches(payload, requirement))
            if not claimed_ok:
                return jsonify({
                    "ok": False,
                    "error": "accepts_mismatch",
                    "accepts": _accepts_for(
                        payload_version, requirement, res),
                }), 402
            # W-246: local validation BEFORE the facilitator — a
            # locally-invalid authorization is refused here and the
            # facilitator is never consulted (see
            # _local_authorization_error).
            local_error = _local_authorization_error(
                payload, requirement, normalize_authorization)
            if local_error is not None:
                return jsonify({
                    "ok": False,
                    "error": "payment_validation_failed",
                    "detail": local_error,
                    "accepts": _accepts_for(
                        payload_version, requirement, res),
                }), 402
            inner = payload.get("payload") or {}
            try:
                ref = payment_ref_fn(
                    inner.get("authorization") or {},
                    inner.get("signature") or "")
            except Exception:
                return jsonify({
                    "ok": False, "error": "malformed_authorization"}), 400
            if not consumed.try_reserve(ref):
                return jsonify({
                    "ok": False,
                    "error": "payment_already_consumed",
                    "detail": "this authorization already bought an "
                              "answer; sign a fresh authorization",
                }), 409
        try:
            status, body, answer = prepare()
            if answer is None:
                return jsonify(body), status
            if ref is None or payload is None:
                return _challenge(requirement, res)

            # Facilitator translation: the facilitator receives the
            # payment in ITS version, built server-side from the
            # validated authorization — never the client's raw
            # terms. For CDP (v2) the payload always carries
            # ``resource`` and ``extensions``: the Bazaar indexer
            # reads discovery data from exactly those fields at
            # settle time, and a client that omitted them must not
            # silently lose its indexing.
            if isinstance(facilitator, CdpFacilitatorClient):
                f_requirement = requirements_v2[resource_id]
                f_payload = {
                    "x402Version": 2,
                    "resource": payload.get("resource")
                                or _resource_info(res),
                    "accepted": f_requirement,
                    "payload": payload.get("payload") or {},
                    "extensions": payload.get("extensions")
                                  or bazaar_extension_for(res),
                }
            else:
                f_requirement = requirement
                f_payload = payload

            with consumed.lock:
                verify = facilitator.verify(f_payload, f_requirement)
                if not verify.is_valid:
                    return jsonify({
                        "ok": False,
                        "error": "payment_verification_failed",
                        "detail": verify.invalid_reason,
                        "accepts": _accepts_for(
                            payload_version, requirement, res),
                    }), 402
                settle = facilitator.settle(f_payload, f_requirement)
                if not settle.success:
                    return jsonify({
                        "ok": False,
                        "error": "settlement_failed",
                        "detail": settle.error_reason,
                    }), 502
                consumed.consume(ref)

            payer = settle.payer or verify.payer
            receipt = {
                "success": True,
                "transaction": settle.transaction,
                "network": NETWORK,
                "payer": payer,
            }
            response = jsonify({**answer, "settlement": receipt})
            receipt_b64 = base64.b64encode(
                json.dumps(receipt).encode("utf-8")).decode("ascii")
            response.headers["X-PAYMENT-RESPONSE"] = receipt_b64
            response.headers["PAYMENT-RESPONSE"] = receipt_b64
            return response
        finally:
            if ref is not None:
                # No-op once the reference is consumed; frees the
                # claim on every uncharged exit (no answer, failed
                # verification, failed settlement, handler error).
                consumed.release(ref)

    @app.get("/api/x402")
    def x402_discovery():  # type: ignore[no-redef]
        return jsonify(discovery_document(pay_to)), 200

    @app.get("/.well-known/x402")
    def x402_well_known():  # type: ignore[no-redef]
        # The conventional self-describing discovery location an
        # arriving agent probes first; same document as /api/x402.
        return jsonify(discovery_document(pay_to)), 200

    @app.get("/api/x402/sanctions-screen")
    def x402_sanctions_screen():  # type: ignore[no-redef]
        def prepare():
            status, body = sanctions_screen.serve_sanctions_screen(
                {"address": request.args.get("address", "")})
            if status == 200:
                return 200, body, body
            return status, body, None
        return _paid("sanctions-screen", prepare)

    @app.get("/api/x402/kya-trust-score")
    def x402_kya_trust_score():  # type: ignore[no-redef]
        def prepare():
            status, body = kya_trust_score.serve_kya_trust_score({
                "agent_id": request.args.get("agent_id", ""),
                "wallet": request.args.get("wallet", ""),
            })
            if status != 200:
                return status, body, None
            if body.get("status") == "unknown":
                # No record in any store = no data = never charged.
                return 404, {
                    "ok": False,
                    "error": "agent_unknown",
                    "detail": "no KYA record, stake record, or "
                              "settlement history for this agent; "
                              "nothing to sell, nothing charged",
                    "resource": "kya-trust-score",
                }, None
            return 200, body, body
        return _paid("kya-trust-score", prepare)

    @app.post("/api/x402/verdict")
    def x402_verdict_route():  # type: ignore[no-redef]
        def prepare():
            # Non-JSON body -> {} -> the serve function's own 400
            # validation (uncharged), never a framework error.
            payload = request.get_json(silent=True)
            status, body = x402_verdict.serve_verdict(
                payload if isinstance(payload, dict) else {})
            if status == 200:
                return 200, body, body
            return status, body, None
        return _paid("payment-verdict", prepare)

    @app.get("/api/x402/leads/lookup")
    def x402_lead_lookup():  # type: ignore[no-redef]
        def prepare():
            q = request.args.get("q", "")
            domain = request.args.get("domain", "")
            org = request.args.get("org", "")
            if not (q.strip() or domain.strip() or org.strip()):
                # No query at all: malformed for this resource —
                # 400 BEFORE any payment processing, never charged.
                return 400, {
                    "ok": False,
                    "error": "missing_query",
                    "detail": "provide at least one of q, domain "
                              "or org",
                    "resource": "lead-lookup",
                }, None
            records = load_lead_index()
            if records is None:
                return 503, {
                    "ok": False,
                    "error": "lead_index_unavailable",
                    "detail": "the lead index is not loaded on this "
                              "deployment; nothing charged",
                    "resource": "lead-lookup",
                }, None
            matches = match_leads(records, q=q, domain=domain, org=org)
            if not matches:
                return 404, {
                    "ok": False,
                    "error": "no_matches",
                    "detail": "no leads match this lookup; "
                              "nothing charged",
                    "resource": "lead-lookup",
                }, None
            answer = {
                "ok": True,
                "resource": "lead-lookup",
                "total_matches": len(matches),
                "count": min(len(matches), LEAD_LOOKUP_CAP),
                "results": matches[:LEAD_LOOKUP_CAP],
            }
            return 200, answer, answer
        return _paid("lead-lookup", prepare)

    @app.post("/api/x402/authorize/verify")
    def x402_authorize_verify():  # type: ignore[no-redef]
        def prepare():
            status, body = (
                x402_authorize_verify_module.serve_authorize_verify(
                    request.get_json(silent=True) or {}))
            if status == 200:
                return 200, body, body
            return status, body, None
        return _paid("authorization-verify", prepare)

    @app.get("/api/x402/settlements/proof")
    def x402_settlements_proof():  # type: ignore[no-redef]
        def prepare():
            status, body = (
                x402_settlement_proof.serve_settlement_proof({
                    "task_id": request.args.get("task_id", ""),
                    "settlement_id": request.args.get(
                        "settlement_id", ""),
                }))
            if status != 200:
                return status, body, None
            return 200, body, body
        return _paid("settlement-proof", prepare)

    @app.get("/api/x402/agents/standing")
    def x402_agents_standing():  # type: ignore[no-redef]
        def prepare():
            status, body = x402_agent_standing.serve_agent_standing({
                "agent_id": request.args.get("agent_id", ""),
                "wallet": request.args.get("wallet", ""),
            })
            if status != 200:
                return status, body, None
            return 200, body, body
        return _paid("agent-standing", prepare)

    @app.get("/api/x402/contracts/screen")
    def x402_contracts_screen():  # type: ignore[no-redef]
        def prepare():
            status, body = x402_contract_screen.serve_contract_screen({
                "address": request.args.get("address", ""),
            })
            if status != 200:
                return status, body, None
            return 200, body, body
        return _paid("contract-screen", prepare)

    @app.get("/api/x402/intel")
    def x402_intel_feed():  # type: ignore[no-redef]
        def prepare():
            status, body = x402_intel.serve_intel({
                "q": request.args.get("q", ""),
                "limit": request.args.get("limit"),
            })
            if status != 200:
                return status, body, None
            return 200, body, body
        return _paid("threat-intel", prepare)

    @app.get("/api/x402/contract-report")
    def x402_contract_report():  # type: ignore[no-redef]
        # Honest stub: no automated contract analyzer exists in-repo
        # (claim_scan.py scans marketing claims, not contracts; the
        # Audit Express endpoint is a human-fulfilled intake). Never
        # charged, payment header or not — the facilitator is never
        # touched on this route.
        return jsonify({
            "ok": False,
            "error": "not_available",
            "resource": "contract-security-report",
            "detail": "SINCOR has no automated smart-contract "
                      "analyzer yet; this call is listed for "
                      "discovery honesty and is never charged",
        }), 404
