"""x402 contract SCREEN — paid resource for the trust-data API.

    GET /api/x402/contracts/screen?address=   $0.25 USDC on Base

A quick SCREEN of one Base address — explicitly NOT an audit and
never presented as one (every response carries ``screen: true`` and
``not_an_audit: true``). SINCOR's real audit work is the human
red-team program; this endpoint sells only the checks that can
actually run server-side:

1. Sanctions — the address screened with the REAL
   ``sincor2.sanctions_screen.serve_sanctions_screen`` (vendored
   OFAC SDN snapshot). A stale snapshot (503) makes the whole screen
   a 503: uncharged, no grade issued on unscreened data.
2. Contract-ness — ``eth_getCode`` via the repo's existing Base
   JSON-RPC helper (``sincor2.lane3._base_rpc``, the seam lane3's own
   tests substitute; RPC URL from ``BASE_RPC_URL`` per that module).
   Any RPC failure degrades honestly: ``chain_checks:
   "unavailable"``, ``is_contract: null``, grade capped at caution.

NOT checked, stated in every response: the deployer. Plain JSON-RPC
cannot resolve an arbitrary contract's deployer without an indexer,
and no deployer-resolution utility exists in this repo — so
``deployer`` is null and ``checks.deployer`` is ``"not_checked"``.
The grade reflects ONLY the checks that ran:

- ``flagged`` — sanctions hit on the address.
- ``caution`` — chain checks unavailable, sanctions verdict
  inconclusive, no contract code at the address (EOA), or any other
  performed check could not reach a clean result.
- ``clear`` — sanctions clean AND contract code present. "Clear"
  means exactly those two checks passed, with the deployer
  explicitly not checked — the payload says so.

Payment is NOT handled here: the route in
``sincor2.x402_trust_api`` wraps this serve function in the standard
facilitator flow (charge only when the answer is ready).
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional, Tuple

from sincor2 import sanctions_screen

RESOURCE_ID = "contract-screen"

_EVM_RE = re.compile(r"^0[xX][a-fA-F0-9]{40}$")


def _eth_get_code(address: str) -> Optional[str]:
    """Contract code at ``address`` via the repo's Base RPC helper.

    Returns the hex code string, or None when the RPC layer failed
    (the caller degrades to chain_checks "unavailable"). This is the
    seam tests substitute.
    """
    try:
        from sincor2.lane3 import _base_rpc

        code = _base_rpc("eth_getCode", [address, "latest"])
    except Exception:
        return None
    return code if isinstance(code, str) else None


def serve_contract_screen(
    payload: Optional[Dict[str, Any]],
) -> Tuple[int, Dict[str, Any]]:
    """Serve-path handler for the paid contract-screen resource."""
    payload = payload or {}
    address = payload.get("address") or ""
    address = address.strip() if isinstance(address, str) else ""
    if not _EVM_RE.match(address):
        return 400, {
            "ok": False,
            "error": "invalid_address",
            "detail": "address is required and must be an EVM address",
            "resource": RESOURCE_ID,
        }

    status, screen = sanctions_screen.serve_sanctions_screen(
        {"address": address})
    if status == 503:
        return 503, {
            "ok": False,
            "error": "snapshot_stale",
            "detail": "OFAC snapshot is stale; the screen cannot be "
                      "computed honestly and is not charged",
            "resource": RESOURCE_ID,
        }
    if status != 200:
        return 400, {
            "ok": False,
            "error": "address_could_not_be_screened",
            "resource": RESOURCE_ID,
        }

    reasons = []
    sanctions_verdict = screen.get("verdict")
    if sanctions_verdict == "flagged":
        reasons.append("address is on the OFAC SDN list")
    elif sanctions_verdict == "clean":
        reasons.append("address is clean on the OFAC SDN snapshot")
    else:
        reasons.append(
            f"sanctions verdict inconclusive ({sanctions_verdict!r})")

    code = _eth_get_code(address)
    if code is None:
        chain_checks = "unavailable"
        is_contract = None
        reasons.append(
            "chain checks unavailable: Base RPC did not answer "
            "eth_getCode; contract-ness not determined")
    else:
        chain_checks = "ok"
        is_contract = code not in ("0x", "0x0", "")
        reasons.append(
            "contract code present at address" if is_contract
            else "no contract code at address (externally owned "
                 "account)")

    reasons.append(
        "deployer not checked: no deployer-resolution utility is "
        "available server-side (plain JSON-RPC cannot resolve an "
        "arbitrary contract's deployer without an indexer)")

    if sanctions_verdict == "flagged":
        grade = "flagged"
    elif chain_checks == "unavailable" or not is_contract \
            or sanctions_verdict != "clean":
        grade = "caution"
    else:
        grade = "clear"

    return 200, {
        "ok": True,
        "resource": RESOURCE_ID,
        "screen": True,
        "not_an_audit": True,
        "address": address,
        "grade": grade,
        "reasons": reasons,
        "checks": {
            "sanctions": sanctions_verdict,
            "chain": chain_checks,
            "deployer": "not_checked",
        },
        "is_contract": is_contract,
        "chain_checks": chain_checks,
        "sanctions": {
            "verdict": sanctions_verdict,
            "status": screen.get("status"),
            "match": screen.get("match"),
            "detail": screen.get("detail"),
            "snapshot": screen.get("snapshot"),
        },
        "deployer": None,
    }
