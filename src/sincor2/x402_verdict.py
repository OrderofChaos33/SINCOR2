"""Payment Verdict — single-decision x402 paid resource.

One proposed payment in (payer, payee, amount), one pre-payment
verdict out — ``allow`` / ``hold`` / ``block`` — priced as the
``payment-verdict`` resource in ``sincor2.x402_trust_api``
($0.05 USDC on Base). Rule-based v1: no numeric risk scores, only
checks over data this service actually has:

1. Sanctions — BOTH payer and payee screened with the REAL
   ``sincor2.sanctions_screen.serve_sanctions_screen`` (vendored OFAC
   SDN snapshot). A hit on either party is a ``block``. A stale
   snapshot (the screen's own 503) makes the whole verdict a 503:
   the verdict cannot be computed honestly, so it is never charged.
2. Payer KYA standing — resolved through the REAL
   ``sincor2.kya_trust_score.load_kya_record`` (the SINCOR KYA
   registry). No record is NOT a block: standing is unknown, so the
   verdict is at best ``hold``. A revoked KYA identity is a
   ``block``.
3. Authorization record (only when supplied) — verified with the
   REAL ``sincor2.onchain.fee_authorization`` machinery
   (``AuthorizationRecord`` + ``verify_authorization`` for signature
   quorum and the time window, ``check_plan_scope`` when the caller
   supplies the plan fields it needs).

Honesty contract:

- Every check reports its real status in ``checks``; a check that
  did not run says so (``not_checked`` / ``unknown`` /
  ``unverifiable``) and the reason is spelled out in ``reasons``.
- Single-use status of a supplied authorization record is NEVER
  claimed: no server-side consumed-record store is reachable from
  this code path, so a supplied record is at best UNVERIFIABLE and
  the verdict is at best ``hold`` — even when its signatures,
  expiry and scope all verify.
- ``verdict_id`` is a sha256 hash stamp over the canonical JSON of
  the input + ``issued_at``. It is an id, NOT a cryptographic
  signature: no server response-signing key exists in this flow.

Payment is NOT handled here: the serve path sits behind the
standard x402 flow in ``sincor2.x402_trust_api`` (402 challenge ->
facilitator verify/settle -> answer), which charges only when this
function returns a 200 with an answer.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
from typing import Any, Dict, Optional, Tuple

from sincor2 import kya_trust_score, sanctions_screen

RESOURCE_ID = "payment-verdict"

# Structured reason codes, highest precedence first. The response's
# ``reason_code`` is the first of these the checks produced (null on
# allow). UNREGISTERED_ENTITY is a cold-start unknown — the entity
# is not in the KYA registry, there is no data — and is NEVER a risk
# finding; ACTIVE_RISK_FLAG and SANCTIONS_HIT are real check hits.
_REASON_CODE_PRECEDENCE = (
    "SANCTIONS_HIT",        # block: OFAC SDN match on payer or payee
    "ACTIVE_RISK_FLAG",     # real hit: revoked payer identity, or a
                            # supplied record that is invalid or
                            # out of scope for this payment
    "RECORD_EXPIRED",       # supplied record past its expires_at
    "RECORD_NOT_YET_VALID",  # supplied record before its not_before
    "UNREGISTERED_ENTITY",  # payer unknown to KYA: no data (hold)
    "PAYER_UNSCREENED",     # no payer wallet known to screen (hold)
    "RECORD_UNVERIFIABLE",  # record cannot be fully verified
                            # server-side (e.g. single-use unchecked)
)

_EVM_RE = re.compile(r"^0[xX][a-fA-F0-9]{40}$")

# KYA statuses that count as a registered, non-revoked standing.
_KNOWN_STATUSES = {"listed", "bound", "staked", "verified"}


def _is_evm_address(value: Any) -> bool:
    return isinstance(value, str) and bool(_EVM_RE.match(value.strip()))


def _parse_amount(value: Any) -> Optional[float]:
    """A positive finite number, or None. Booleans are not numbers
    here; numeric strings are accepted (JSON clients vary)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        amount = float(value)
    elif isinstance(value, str):
        try:
            amount = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(amount) or amount <= 0:
        return None
    return amount


def _screen(address: str) -> Tuple[int, Dict[str, Any]]:
    return sanctions_screen.serve_sanctions_screen({"address": address})


def _check_authorization(
    auth: Any,
    *,
    payee_wallet: str,
) -> Tuple[str, list]:
    """Verify a supplied authorization record as far as server-side
    data allows. Returns (status, reasons).

    Statuses: ``expired`` / ``not_yet_valid`` (window, checked
    against the server clock), ``invalid`` (construction or
    verification failed), ``out_of_scope`` (verified record,
    payment outside its scope), ``unverifiable`` (signatures/expiry/scope checked as far as the
    supplied fields allow, but single-use status cannot be checked —
    no server-side record store is reachable from this code path).
    Every non-``not_supplied`` outcome caps the verdict at ``hold``.
    """
    from sincor2.onchain.fee_authorization import (
        AuthorizationError,
        AuthorizationRecord,
        check_plan_scope,
        verify_authorization,
    )

    reasons: list = []
    if not isinstance(auth, dict):
        return "unverifiable", [
            "authorization_record is not an object: "
            "could not be verified"]
    fields = auth.get("record") if isinstance(
        auth.get("record"), dict) else auth
    signatures = auth.get("signatures") or fields.get("signatures")
    if signatures is None and isinstance(auth.get("signature"), str):
        signatures = [auth["signature"]]
    if isinstance(signatures, str):
        signatures = [signatures]

    try:
        record = AuthorizationRecord(
            capability=str(fields["capability"]),
            chain_ids=tuple(int(c) for c in fields["chain_ids"]),
            token_in_allowlist=tuple(fields["token_in_allowlist"]),
            token_out_allowlist=tuple(fields["token_out_allowlist"]),
            treasury=str(fields["treasury"]),
            max_wei_per_run=int(fields["max_wei_per_run"]),
            max_slippage_bps=int(fields["max_slippage_bps"]),
            not_before=int(fields["not_before"]),
            expires_at=int(fields["expires_at"]),
            nonce=str(fields["nonce"]),
            approvers=tuple(fields["approvers"]),
            quorum=int(fields["quorum"]),
            receipt_owner=str(fields["receipt_owner"]),
        )
    except (KeyError, TypeError, ValueError, AuthorizationError) as exc:
        return "unverifiable", [
            f"authorization record could not be constructed from "
            f"the supplied fields: {exc}"]

    # Window pre-check against the server clock, so an expired (or
    # not-yet-valid) record reports its own precise status instead of
    # folding into the verifier's generic failure.
    now_ts = int(datetime.datetime.now(
        datetime.timezone.utc).timestamp())
    if now_ts >= record.expires_at:
        return "expired", [
            f"authorization record has expired "
            f"(expires_at={record.expires_at})"]
    if now_ts < record.not_before:
        return "not_yet_valid", [
            f"authorization record is not yet valid "
            f"(not_before={record.not_before})"]

    if not signatures:
        return "unverifiable", [
            "authorization record carries no signatures: signature "
            "validity not verified"]

    try:
        # Signature quorum, capability and the not_before/expires_at
        # window — the module's own verifier, nothing reimplemented.
        verify_authorization(record, list(signatures))
    except AuthorizationError as exc:
        return "invalid", [
            f"authorization record verification failed: {exc}"]

    # Scope against THIS payment, as far as the record's own fields
    # reach: the record's treasury is its authorized destination, so
    # a payment to any other payee is outside the authorized scope.
    if payee_wallet.lower() != record.treasury:
        return "out_of_scope", [
            "authorization record treasury does not match "
            "payee_wallet: payment destination is outside the "
            "record's authorized scope"]

    # Full plan scope (chain / token allowlists / amount cap) via the
    # module's own checker — only when the caller supplied the plan
    # fields that checker needs; otherwise that part is not checked
    # and is reported as such below.
    plan_fields = ("chain_id", "token_in", "token_out", "amount_wei")
    if all(fields.get(name) is not None for name in plan_fields):
        try:
            check_plan_scope(
                record,
                chain_id=int(fields["chain_id"]),
                token_in=str(fields["token_in"]),
                token_out=str(fields["token_out"]),
                treasury=payee_wallet,
                amount_wei=int(fields["amount_wei"]),
                slippage_bps=int(fields.get("slippage_bps") or 0),
            )
        except (AuthorizationError, TypeError, ValueError) as exc:
            return "out_of_scope", [
                f"authorization plan scope check failed: {exc}"]
    else:
        reasons.append(
            "authorization plan scope (chain/token allowlists, wei "
            "amount cap) not checked: the payment carries no "
            "chain/token plan fields for check_plan_scope")

    # The hard honesty cap: verify_authorization proves the record
    # is genuine and in-window, but NOT that it is unused. The only
    # nonce journal in-repo is the caller-supplied ``used_nonces``
    # set of authorized_dry_run — no server-side store is reachable
    # from this serve path, so single-use is NOT checked and the
    # record counts as unverifiable overall.
    reasons.append(
        "single-use status not checked: no server-side record store "
        "is reachable from this code path, so the authorization "
        "record counts as unverifiable")
    return "unverifiable", reasons


def serve_verdict(
    payload: Optional[Dict[str, Any]],
) -> Tuple[int, Dict[str, Any]]:
    """Serve-path handler for the paid verdict resource.

    Returns (status, body). A 200 body is a computed verdict (the
    x402 layer may charge for it); 400/503 outcomes carry no answer
    and are never charged.
    """
    payload = payload if isinstance(payload, dict) else {}

    payer_wallet = payload.get("payer_wallet") or ""
    payer_agent_id = payload.get("payer_agent_id") or ""
    payer_wallet = str(payer_wallet).strip()
    payer_agent_id = str(payer_agent_id).strip()
    payee_wallet = payload.get("payee_wallet") or ""
    payee_wallet = str(payee_wallet).strip() if isinstance(
        payee_wallet, str) else ""

    # --- Validation (400, uncharged) -----------------------------------
    if not _is_evm_address(payee_wallet):
        return 400, {
            "ok": False, "resource": RESOURCE_ID,
            "error": "invalid_payee_wallet",
            "detail": "payee_wallet is required and must be an EVM "
                      "address",
        }
    if payer_wallet and not _is_evm_address(payer_wallet):
        return 400, {
            "ok": False, "resource": RESOURCE_ID,
            "error": "invalid_payer_wallet",
            "detail": "payer_wallet must be an EVM address when "
                      "supplied",
        }
    if not payer_wallet and not payer_agent_id:
        return 400, {
            "ok": False, "resource": RESOURCE_ID,
            "error": "payer_identifier_required",
            "detail": "payer_wallet or payer_agent_id is required",
        }
    amount = _parse_amount(payload.get("amount"))
    if amount is None:
        return 400, {
            "ok": False, "resource": RESOURCE_ID,
            "error": "invalid_amount",
            "detail": "amount is required and must be a positive "
                      "number",
        }

    reasons: list = []
    codes: list = []
    checks: Dict[str, str] = {}
    blocked = False
    held = False

    # --- Payer KYA standing (also resolves a wallet for screening) -----
    kya_record: Optional[Dict[str, Any]] = None
    try:
        kya_record = kya_trust_score.load_kya_record(
            agent_id=payer_agent_id or None,
            wallet=payer_wallet or None)
    except Exception:
        kya_record = None
        checks["payer_kya"] = "lookup_failed"
        reasons.append(
            "payer KYA lookup failed: standing unknown")
        codes.append("UNREGISTERED_ENTITY")
        held = True
    if kya_record is None and checks.get("payer_kya") != "lookup_failed":
        checks["payer_kya"] = "unknown"
        reasons.append("payer not KYA-registered: standing unknown")
        codes.append("UNREGISTERED_ENTITY")
        held = True
    elif kya_record is not None:
        status = str(kya_record.get("status") or "")
        revoked = bool(kya_record.get("revoked")) or status == "revoked"
        if revoked:
            checks["payer_kya"] = "revoked"
            reasons.append("payer KYA identity is revoked")
            codes.append("ACTIVE_RISK_FLAG")
            blocked = True
        elif status in _KNOWN_STATUSES:
            checks["payer_kya"] = status
        else:
            checks["payer_kya"] = status or "registered"

    # The payer wallet actually screened: the supplied one, else the
    # wallet on the payer's KYA record, else none exists to screen.
    screen_wallet = payer_wallet
    if not screen_wallet and kya_record:
        screen_wallet = str(
            kya_record.get("wallet") or kya_record.get("principal")
            or "").strip()

    # --- Sanctions: payee, then payer (503 = uncharged refusal) --------
    status_code, payee_screen = _screen(payee_wallet)
    if status_code == 503:
        return 503, {
            "ok": False, "resource": RESOURCE_ID,
            "error": "snapshot_stale",
            "detail": "OFAC snapshot is stale; the verdict cannot "
                      "be computed honestly and is not charged",
        }
    if status_code != 200:
        return 400, {
            "ok": False, "resource": RESOURCE_ID,
            "error": "payee_screen_failed",
            "detail": "payee_wallet could not be screened",
        }
    if payee_screen.get("verdict") == "flagged":
        checks["sanctions_payee"] = "flagged"
        reasons.append("payee_wallet is on the OFAC SDN list")
        codes.append("SANCTIONS_HIT")
        blocked = True
    else:
        checks["sanctions_payee"] = "clean"

    if screen_wallet and _is_evm_address(screen_wallet):
        status_code, payer_screen = _screen(screen_wallet)
        if status_code == 503:
            return 503, {
                "ok": False, "resource": RESOURCE_ID,
                "error": "snapshot_stale",
                "detail": "OFAC snapshot is stale; the verdict "
                          "cannot be computed honestly and is not "
                          "charged",
            }
        if status_code == 200 and payer_screen.get("verdict") == "flagged":
            checks["sanctions_payer"] = "flagged"
            reasons.append("payer wallet is on the OFAC SDN list")
            codes.append("SANCTIONS_HIT")
            blocked = True
        elif status_code == 200:
            checks["sanctions_payer"] = "clean"
        else:
            checks["sanctions_payer"] = "not_checked"
            reasons.append(
                "payer wallet could not be screened: sanctions "
                "screen returned no verdict for it")
            codes.append("PAYER_UNSCREENED")
            held = True
    else:
        checks["sanctions_payer"] = "not_checked"
        reasons.append(
            "payer sanctions screen not run: no payer wallet known "
            "(payer identified by agent id with no wallet on record)")
        codes.append("PAYER_UNSCREENED")
        held = True

    # --- Authorization record (only if supplied) ------------------------
    auth = payload.get("authorization_record")
    if auth is None:
        checks["authorization_record"] = "not_supplied"
    else:
        auth_status, auth_reasons = _check_authorization(
            auth, payee_wallet=payee_wallet)
        checks["authorization_record"] = auth_status
        reasons.extend(auth_reasons)
        _AUTH_CODE = {
            "expired": "RECORD_EXPIRED",
            "not_yet_valid": "RECORD_NOT_YET_VALID",
            "invalid": "ACTIVE_RISK_FLAG",
            "out_of_scope": "ACTIVE_RISK_FLAG",
            "unverifiable": "RECORD_UNVERIFIABLE",
        }
        if auth_status in _AUTH_CODE:
            codes.append(_AUTH_CODE[auth_status])
        # An authorization record never blocks on its own in v1 and
        # never clears a hold: anything short of a fully verifiable
        # record (impossible today — see single-use) caps at hold.
        held = True

    verdict = "block" if blocked else "hold" if held else "allow"
    # Structured reason code: the single highest-precedence code the
    # checks produced. It distinguishes cold-start unknowns
    # (UNREGISTERED_ENTITY — no data, NOT a risk finding) from real
    # check hits (SANCTIONS_HIT, ACTIVE_RISK_FLAG). Null on allow.
    reason_code = next(
        (c for c in _REASON_CODE_PRECEDENCE if c in codes), None)
    if verdict == "allow":
        reasons.append(
            "all checks passed: both parties sanctions-clean, payer "
            "KYA-registered, no authorization record supplied")

    issued_at = datetime.datetime.now(
        datetime.timezone.utc).isoformat()
    canonical = json.dumps(
        {"input": payload, "issued_at": issued_at},
        sort_keys=True, separators=(",", ":"), default=str)
    verdict_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    return 200, {
        "ok": True,
        "resource": RESOURCE_ID,
        "verdict": verdict,
        "reason_code": reason_code,
        "reasons": reasons,
        "checks": checks,
        "payer_wallet": payer_wallet or None,
        "payer_agent_id": payer_agent_id or None,
        "payee_wallet": payee_wallet,
        "amount": amount,
        "purpose": payload.get("purpose"),
        "verdict_id": verdict_id,
        "verdict_id_note": (
            "sha256 hash stamp over the canonical input + issued_at; "
            "an id, not a cryptographic signature — no server "
            "response-signing key exists in this flow"),
        "issued_at": issued_at,
    }
