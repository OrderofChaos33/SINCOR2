"""Authorization-record verification — single-read x402 paid resource.

One signed fee-conversion authorization record in (the canonical
``AuthorizationRecord.canonical_dict()`` shape from
``sincor2.onchain.fee_authorization``, plus the approver ``signatures``
that claim to authorize it), one verification verdict out: signature,
expiry and — when the caller supplies expectations — plan scope,
each reported individually.

Checks are computed with the REAL primitives of
``sincor2.onchain.fee_authorization`` (``_recover_signer`` for the
signature check, ``check_plan_scope`` for scope); nothing is
reimplemented here.

Honesty contract — single-use / revocation:

- ``fee_authorization`` has NO server-side consumed-nonce or
  revocation store reachable from this code path. Its only replay
  protection is the caller-supplied ``used_nonces`` set that
  ``authorized_dry_run`` requires its caller to pass in and persist
  itself (fee_authorization.py: ``used_nonces: Set[str]`` parameter,
  journaled in-memory by that call). There is no revocation list,
  registry, or query function anywhere in the module.
- Therefore this endpoint NEVER reports a single-use or revocation
  pass it did not perform: ``single_use`` and ``revocation`` are
  ``"not_checked"``, ``store_status`` is ``"not_checked"``, and the
  reason is stated in the response. A record can verify as
  cryptographically valid while its single-use/revocation status is
  simply unknown to this server.

Charge semantics are the caller's (the x402 ``_paid`` helper): a
malformed record is a 400 and is never charged; a well-formed record
whose checks fail is a COMPUTED ANSWER — 200, charged — because the
verdict is the product.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from sincor2.onchain.fee_authorization import (
    FEE_CONVERSION_CAPABILITY,
    AuthorizationError,
    AuthorizationRecord,
    _recover_signer,
    check_plan_scope,
)

RESOURCE_ID = "authorization-verify"

STORE_STATUS = "not_checked"
STORE_REASON = (
    "single-use/revocation status was not checked: no server-side "
    "consumed-nonce or revocation store is accessible from this code "
    "path (fee_authorization's only replay protection is the "
    "caller-supplied used_nonces set passed to authorized_dry_run; "
    "there is no revocation store in the module)"
)

_RECORD_FIELDS = (
    "capability", "chain_ids", "token_in_allowlist",
    "token_out_allowlist", "treasury", "max_wei_per_run",
    "max_slippage_bps", "not_before", "expires_at", "nonce",
    "approvers", "quorum", "receipt_owner",
)


def _malformed(detail: str) -> Tuple[int, Dict[str, Any]]:
    return 400, {
        "ok": False,
        "error": "malformed_record",
        "detail": detail,
        "resource": RESOURCE_ID,
    }


def _parse_record(payload: Dict[str, Any]):
    """Build the real AuthorizationRecord from plain JSON fields.

    Returns (record, signatures, error_response). Exactly the
    canonical_dict() shape is accepted, plus a ``signatures`` list
    (inside the record object, or top-level beside it). Any missing
    field, bad type, bad address, or unparseable signature is a
    malformed record (400, uncharged) — never a verdict.
    """
    if not isinstance(payload, dict):
        return None, None, _malformed("payload must be a JSON object")
    raw = payload.get("record")
    if not isinstance(raw, dict):
        return None, None, _malformed("record must be a JSON object")
    missing = [f for f in _RECORD_FIELDS if f not in raw]
    if missing:
        return None, None, _malformed(
            f"record missing fields: {', '.join(missing)}")

    signatures = raw.get("signatures", payload.get("signatures"))
    if (not isinstance(signatures, list) or not signatures
            or not all(isinstance(s, str) for s in signatures)):
        return None, None, _malformed(
            "signatures must be a non-empty list of hex strings")

    try:
        record = AuthorizationRecord(
            capability=raw["capability"],
            chain_ids=tuple(raw["chain_ids"]),
            token_in_allowlist=tuple(raw["token_in_allowlist"]),
            token_out_allowlist=tuple(raw["token_out_allowlist"]),
            treasury=raw["treasury"],
            max_wei_per_run=raw["max_wei_per_run"],
            max_slippage_bps=raw["max_slippage_bps"],
            not_before=raw["not_before"],
            expires_at=raw["expires_at"],
            nonce=raw["nonce"],
            approvers=tuple(raw["approvers"]),
            quorum=raw["quorum"],
            receipt_owner=raw["receipt_owner"],
        )
    except (AuthorizationError, TypeError, ValueError, AttributeError) as exc:
        return None, None, _malformed(f"record rejected: {exc}")

    # Unparseable signatures are malformed, not a verdict: every
    # signature must at least recover SOME signer over this record's
    # hash. (A recoverable signature from a non-approver, or one made
    # over a different record, is the "invalid" verdict below.)
    for sig in signatures:
        try:
            _recover_signer(record.auth_hash(), sig)
        except AuthorizationError as exc:
            return None, None, _malformed(f"unparseable signature: {exc}")
    return record, signatures, None


def _scope_check(record: AuthorizationRecord,
                 expected: Any,
                 reasons: List[str]) -> str:
    """Scope verdict: "not_requested" | "match" | "mismatch".

    ``expected`` aliases: payee -> treasury, amount -> amount_wei,
    purpose -> capability; the native check_plan_scope field names
    (chain_id, token_in, token_out, treasury, amount_wei,
    slippage_bps) are accepted too. When any plan field is present,
    the concrete plan (expectations overriding record-consistent
    defaults) is run through the module's real check_plan_scope.
    A malformed expectation value is a mismatch with a reason, not a
    crash — the record itself was well-formed, so this is an answer.
    """
    if expected is None:
        return "not_requested"
    if not isinstance(expected, dict):
        reasons.append("expected must be an object; scope not evaluated")
        return "mismatch"
    if not expected:
        return "not_requested"

    mismatch = False

    purpose = expected.get("purpose", expected.get("capability"))
    if purpose is not None and purpose != record.capability:
        mismatch = True
        reasons.append(
            f"purpose {purpose!r} != record capability "
            f"{record.capability!r}")

    plan_keys = ("chain_id", "token_in", "token_out", "treasury",
                 "payee", "amount", "amount_wei", "slippage_bps")
    if any(k in expected for k in plan_keys):
        try:
            payee = expected.get("payee", expected.get("treasury"))
            amount = expected.get("amount", expected.get("amount_wei"))
            check_plan_scope(
                record,
                chain_id=(expected["chain_id"] if "chain_id" in expected
                          else record.chain_ids[0]),
                token_in=(expected["token_in"] if "token_in" in expected
                          else record.token_in_allowlist[0]),
                token_out=(expected["token_out"]
                           if "token_out" in expected
                           else record.token_out_allowlist[0]),
                treasury=payee if payee is not None else record.treasury,
                amount_wei=(int(amount) if amount is not None
                            else record.max_wei_per_run),
                slippage_bps=(expected["slippage_bps"]
                              if "slippage_bps" in expected
                              else record.max_slippage_bps),
            )
        except (AuthorizationError, TypeError, ValueError) as exc:
            mismatch = True
            reasons.append(f"scope: {exc}")
    return "mismatch" if mismatch else "match"


def serve_authorize_verify(
    payload: Optional[Dict[str, Any]],
    *,
    now: Optional[int] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Serve-path handler for the paid authorization-verify resource.

    Malformed input -> (400, ...) and the caller never charges.
    A well-formed record -> (200, verdict) even when the verdict is
    invalid/expired/scope-mismatched: the verdict is the answer.
    """
    record, signatures, error = _parse_record(payload or {})
    if error is not None:
        return error
    assert record is not None and signatures is not None
    now = int(now if now is not None else time.time())
    reasons: List[str] = []

    # 1. Signature: recover each signer over the record hash with the
    # module's own primitive; valid iff at least `quorum` DISTINCT
    # approvers signed (verify_authorization's quorum rule).
    signers = {_recover_signer(record.auth_hash(), s) for s in signatures}
    approver_signers = signers & set(record.approvers)
    signature_ok = len(approver_signers) >= record.quorum
    if not signature_ok:
        reasons.append(
            f"quorum not met: {len(approver_signers)} distinct approver "
            f"signatures, need {record.quorum}")
    if record.capability != FEE_CONVERSION_CAPABILITY:
        reasons.append(
            f"capability {record.capability!r} != "
            f"{FEE_CONVERSION_CAPABILITY!r}")

    # 2. Expiry: the record's time window vs now.
    if now >= record.expires_at:
        expiry = "expired"
        reasons.append(
            f"authorization expired (expires_at={record.expires_at})")
    elif now < record.not_before:
        expiry = "not_yet_valid"
        reasons.append(
            f"authorization not yet valid (not_before={record.not_before})")
    else:
        expiry = "valid"

    # 3. Scope: only when the caller supplied expectations.
    scope = _scope_check(record, (payload or {}).get("expected"), reasons)

    # 4. Single-use / revocation: NOT CHECKED — no server-side store
    # exists to check against (see module docstring). Never a pass.
    reasons.append(STORE_REASON)

    valid = bool(
        signature_ok
        and record.capability == FEE_CONVERSION_CAPABILITY
        and expiry == "valid"
        and scope in ("match", "not_requested")
    )
    return 200, {
        "ok": True,
        "resource": RESOURCE_ID,
        "valid": valid,
        "checks": {
            "signature": "valid" if signature_ok else "invalid",
            "expiry": expiry,
            "scope": scope,
            "single_use": STORE_STATUS,
            "revocation": STORE_STATUS,
        },
        "store_status": STORE_STATUS,
        "store_reason": STORE_REASON,
        "authorization_hash": record.auth_hash_hex(),
        "reasons": reasons,
    }
