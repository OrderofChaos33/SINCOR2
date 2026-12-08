"""x402 agent-standing read — paid resource for the trust-data API.

    GET /api/x402/agents/standing?agent_id=|wallet=   $0.02 USDC on Base

One agent in, its Know-Your-Agent standing out: KYA registration
status, verified flag, stake/bond standing, settlement count and the
trust score — every value read from the SAME three real stores the
KYA trust score uses (``sincor2.kya_trust_score`` loaders):

1. KYA registry record (``load_kya_record``) — status, verified flag,
   ``stake_axm_wei`` against the registry's ``MIN_STAKE_WEI``.
2. Stake ledger view (``load_stake_view``) — deposited / locked /
   slashed wei and the ledger's own reputation inputs.
3. A2A settlement ledger count (``load_settlement_count``).

Honesty contract:

- An agent with NO record in any store is ``unknown``: this serve
  returns 404 and the caller is never charged (mirrors the
  kya-trust-score route's unknown handling).
- Status vocabulary: the KYA registry's own record status is returned
  verbatim as ``registry_status`` (its real values are listed / bound
  / staked / verified / revoked — see ``sincor2.kya.registry``). The
  coarse ``status`` field is derived ONLY from the revocation
  condition the registry actually records: ``revoked`` when the record
  is revoked, otherwise ``active``. This registry has NO suspended or
  tombstoned states; none are claimed here.
- The trust score is whatever ``compute_trust_score`` computes from
  the same records — never recomputed or adjusted here.

Payment is NOT handled here: the route in
``sincor2.x402_trust_api`` wraps this serve function in the standard
facilitator flow (charge only when the answer is ready).
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from sincor2 import kya_trust_score as _kts

RESOURCE_ID = "agent-standing"


def serve_agent_standing(
    payload: Optional[Dict[str, Any]],
) -> Tuple[int, Dict[str, Any]]:
    """Serve-path handler for the paid agent-standing resource.

    ``payload`` carries ``agent_id`` and/or ``wallet`` (aliases:
    ``agentId``, ``wallet_address``, ``agent_wallet``). Missing both
    is a 400; no record in any store is a 404; a store failure is a
    503 — all three are uncharged outcomes under the trust API's
    charge-only-when-ready contract.
    """
    payload = payload or {}
    agent_id = (
        payload.get("agent_id") or payload.get("agentId") or "")
    wallet = (
        payload.get("wallet") or payload.get("wallet_address")
        or payload.get("agent_wallet") or "")
    agent_id = str(agent_id).strip() or None
    wallet = str(wallet).strip() or None
    if not agent_id and not wallet:
        return 400, {
            "ok": False,
            "error": "agent_id_or_wallet_required",
            "resource": RESOURCE_ID,
        }
    try:
        kya_record = _kts.load_kya_record(agent_id=agent_id, wallet=wallet)
        eff_agent = agent_id or (kya_record or {}).get("agent_id")
        eff_wallet = wallet or (kya_record or {}).get("wallet") or (
            kya_record or {}).get("principal")
        stake_view = _kts.load_stake_view(eff_agent)
        settlements = _kts.load_settlement_count(
            agent_id=eff_agent, wallet=eff_wallet)
        full = _kts.compute_trust_score(
            agent_id=eff_agent, wallet=eff_wallet,
            kya_record=kya_record, stake_view=stake_view,
            settlements=settlements)
    except Exception:
        return 503, {
            "ok": False,
            "error": "trust_stores_unavailable",
            "resource": RESOURCE_ID,
        }

    if full.get("status") == "unknown":
        return 404, {
            "ok": False,
            "error": "agent_unknown",
            "detail": "no KYA record, stake record, or settlement "
                      "history for this agent; nothing to sell, "
                      "nothing charged",
            "resource": RESOURCE_ID,
        }

    from sincor2.kya.registry import MIN_STAKE_WEI

    revoked = bool(kya_record and (
        kya_record.get("revoked")
        or kya_record.get("status") == "revoked"))
    body = {
        "ok": True,
        "resource": RESOURCE_ID,
        "agent_id": full.get("agent_id"),
        "wallet": full.get("wallet"),
        "registered": kya_record is not None,
        "kya_id": (kya_record or {}).get("kya_id"),
        "registry_status": (kya_record or {}).get("status"),
        "status": "revoked" if revoked else "active",
        "verified": bool((kya_record or {}).get("verified")),
        "stake": {
            "stake_axm_wei": str(
                (kya_record or {}).get("stake_axm_wei") or "0"),
            "min_stake_wei": str(MIN_STAKE_WEI),
            "ledger_view": stake_view,
        },
        "settlements_count": settlements,
        "trust_score": full.get("score"),
        "trust_tier": full.get("tier"),
        "trust_status": full.get("status"),
        "scope": _kts.SCOPE_LABEL,
        "standard_note": _kts.STANDARD_NOTE,
    }
    return 200, body
