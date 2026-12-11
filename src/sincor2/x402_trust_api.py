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

Flow (x402 v1, scheme ``exact``, EIP-3009 USDC on Base): the agent
calls the endpoint; without a payment header it gets ``402`` with the
server's own ``accepts[]`` terms; it signs a USDC authorization and
retries with the ``X-PAYMENT`` header; the server verifies and settles
through a facilitator (the facilitator broadcasts and pays gas); the
answer returns in the same response with the settlement transaction
hash in the ``X-PAYMENT-RESPONSE`` header (base64 JSON, x402 v1
shape). No account, no API key — the signed payment is the credential.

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
"""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Protocol, Tuple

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

MAX_TIMEOUT_SECONDS = 120

# Prices (USDC, 6 decimals). Justified in BUILD-REPORT.md.
SANCTIONS_PRICE_ATOMIC = "10000"   # $0.01
KYA_PRICE_ATOMIC = "20000"         # $0.02
VERDICT_PRICE_ATOMIC = "50000"     # $0.05
LEAD_PRICE_ATOMIC = "500000"       # $0.50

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
            "x402Version": 1,
            "paymentPayload": payment_payload,
            "paymentRequirements": payment_requirements,
        }
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        req = urllib.request.Request(
            self._base_url + path,
            data=json.dumps(body).encode("utf-8"),
            headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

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


def facilitator_from_env() -> HttpFacilitatorClient:
    """Build the production facilitator client from the environment."""
    return HttpFacilitatorClient(
        (os.environ.get(FACILITATOR_URL_ENV) or "").strip()
        or DEFAULT_FACILITATOR_URL,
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


def _usd(atomic: str) -> str:
    return f"{int(atomic) / 1_000_000:.2f}"


_RESOURCES: Tuple[Dict[str, Any], ...] = (
    {
        "id": "sanctions-screen",
        "method": "GET",
        "path": "/api/x402/sanctions-screen",
        "amount_atomic": SANCTIONS_PRICE_ATOMIC,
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
        "amount_atomic": KYA_PRICE_ATOMIC,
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
        "amount_atomic": VERDICT_PRICE_ATOMIC,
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
            "(sincor2.onchain.fee_authorization). Single-use status "
            "of a supplied authorization record is NOT checked — "
            "no server-side record store exists — so a supplied "
            "record caps the verdict at hold and the response "
            "says so."),
    },
    {
        "id": "lead-lookup",
        "method": "GET",
        "path": "/api/x402/leads/lookup",
        "amount_atomic": LEAD_PRICE_ATOMIC,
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
        "amount_atomic": AUTHORIZE_VERIFY_PRICE_ATOMIC,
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
                                   "EIP-191 signatures (JSON body)",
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
            "verification primitives (signer recovery over the "
            "domain-separated record hash, check_plan_scope). "
            "Single-use/revocation status is reported as "
            "not_checked: fee_authorization has no server-side "
            "consumed-nonce or revocation store (its only replay "
            "protection is the caller-supplied used_nonces set), "
            "and this endpoint never fabricates that pass."),
    },
    {
        "id": "settlement-proof",
        "method": "GET",
        "path": "/api/x402/settlements/proof",
        "amount_atomic": SETTLEMENT_PROOF_PRICE_ATOMIC,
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
        "amount_atomic": AGENT_STANDING_PRICE_ATOMIC,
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
        "amount_atomic": CONTRACT_SCREEN_PRICE_ATOMIC,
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
        "amount_atomic": INTEL_PRICE_ATOMIC,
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
    """The free ``GET /api/x402`` document: every call, its price,
    asset, network and payTo, and one honest line about its backing."""
    resources = []
    for res in _RESOURCES:
        entry = {
            "id": res["id"],
            "method": res["method"],
            "path": res["path"],
            "available": res["available"],
            "description": res["description"],
            "backed_by": res["backed_by"],
            "input": res["input"],
        }
        if res["available"]:
            entry.update({
                "price_usdc": _usd(res["amount_atomic"]),
                "amount_atomic": res["amount_atomic"],
                "asset": USDC_BASE,
                "network": NETWORK,
                "network_caip2": NETWORK_CAIP2,
                "payTo": pay_to,
                "scheme": "exact",
            })
        resources.append(entry)
    return {
        "x402Version": 1,
        "name": "SINCOR trust-data API",
        "network": NETWORK,
        "network_caip2": NETWORK_CAIP2,
        "chain_id": CHAIN_ID,
        "asset": USDC_BASE,
        "asset_symbol": "USDC",
        "payTo": pay_to,
        "payment": {
            "header": "X-PAYMENT",
            "format": "base64-encoded x402 v1 payment payload "
                      "(EIP-3009 authorization)",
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

    def _challenge(requirement: Dict[str, Any]):
        return jsonify({
            "x402Version": 1,
            "error": "payment_required",
            "accepts": [requirement],
        }), 402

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
        raw = (request.headers.get("X-PAYMENT")
               or request.headers.get("PAYMENT-SIGNATURE") or "")
        payload: Optional[Dict[str, Any]] = None
        ref: Optional[str] = None
        if raw:
            try:
                payload = _decode_payment_header(raw)
            except Exception:
                return jsonify({
                    "ok": False, "error": "malformed_payment_header"}), 400
            if not _claimed_matches(payload, requirement):
                return jsonify({
                    "ok": False,
                    "error": "accepts_mismatch",
                    "accepts": [requirement],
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
                    "accepts": [requirement],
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
                return _challenge(requirement)

            with consumed.lock:
                verify = facilitator.verify(payload, requirement)
                if not verify.is_valid:
                    return jsonify({
                        "ok": False,
                        "error": "payment_verification_failed",
                        "detail": verify.invalid_reason,
                        "accepts": [requirement],
                    }), 402
                settle = facilitator.settle(payload, requirement)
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
            response.headers["X-PAYMENT-RESPONSE"] = base64.b64encode(
                json.dumps(receipt).encode("utf-8")).decode("ascii")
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
