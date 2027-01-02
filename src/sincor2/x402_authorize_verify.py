"""Authorization-record verification — single-read x402 paid resource.

One signed fee-conversion authorization record in (the canonical
``AuthorizationRecord.canonical_dict()`` shape from
``sincor2.onchain.fee_authorization``, plus the approver ``signatures``
that claim to authorize it), one verification verdict out: signature,
expiry and — when the caller supplies expectations — plan scope,
each reported individually.

Checks are computed with the REAL primitives of
``sincor2.onchain.fee_authorization`` (``attribute_signatures`` for
the signature check, ``check_plan_scope`` for scope); nothing is
reimplemented here.

Signature scheme — EIP-712 canonical, EIP-191 fenced:

- Signatures are attributed under the canonical EIP-712 typed-data
  scheme (the SEAL domain; see fee_authorization).  Smart-account
  approvers are supported through EIP-1271 when an RPC endpoint is
  configured (``SEAL_RPC_URL``); the response's ``signature_scheme``
  field names the scheme that actually verified.
- The legacy EIP-191 scheme is attempted ONLY when EIP-712
  attribution falls short AND ``SEAL_ALLOW_LEGACY_EIP191`` explicitly
  opens the fence; a legacy verification is reported as
  ``"eip191-legacy"`` in the response, never silently.

Single-use / revocation — checked against the server-side registry:

- ``sincor2.onchain.seal_registry`` is the server-side consumed-nonce
  and revocation store.  When a registry is configured (the default:
  ``SEAL_REGISTRY_PATH``, else ``~/.sincor/seal-registry.json``),
  ``single_use`` reports ``"unused"`` / ``"consumed"`` and
  ``revocation`` reports ``"not_revoked"`` / ``"revoked"`` from the
  store, ``store_status`` is ``"checked"``, and a consumed or revoked
  record is NOT valid however good its signatures are.
- A plain verification does not burn the record.  A caller presenting
  the record to SPEND it passes ``"consume": true``: when every other
  check passes, the record is consumed atomically in the registry
  (``consumed_now`` in the response), and any later presentation —
  consume or not — reports it consumed and invalid.
- ``not_checked`` survives only as the honest degraded mode: when the
  store is explicitly disabled (``SEAL_REGISTRY_PATH=off``, or a
  caller injecting ``registry=None``), the endpoint says so and
  states the reason, exactly as it did before the store existed.
- A registry that exists but cannot be trusted (corrupt file) fails
  closed: 503, uncharged, no verdict.

Charge semantics are the caller's (the x402 ``_paid`` helper): a
malformed record is a 400 and is never charged; a well-formed record
whose checks fail is a COMPUTED ANSWER — 200, charged — because the
verdict is the product.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from sincor2.onchain.fee_authorization import (
    FEE_CONVERSION_CAPABILITY,
    SCHEME_EIP191_LEGACY,
    SCHEME_EIP712,
    AuthorizationError,
    AuthorizationRecord,
    _parse_signature,
    attribute_signatures,
    check_plan_scope,
    legacy_eip191_allowed,
)
from sincor2.onchain.seal_eip1271 import checker_from_env
from sincor2.onchain.seal_registry import (
    USE_DEFAULT_REGISTRY,
    SealRegistryError,
    resolve_registry,
)

logger = logging.getLogger("sincor.x402.authorize_verify")

RESOURCE_ID = "authorization-verify"

STORE_STATUS = "not_checked"
STORE_REASON = (
    "single-use/revocation status was not checked: the server-side "
    "SEAL registry is disabled for this process "
    "(SEAL_REGISTRY_PATH=off), so no consumed-nonce or revocation "
    "store was consulted"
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
    field, bad type, bad address, or non-hex signature is a
    malformed record (400, uncharged) — never a verdict.

    Signatures are NOT required to be 65-byte ECDSA at this layer:
    an EIP-1271 contract signature is arbitrary bytes whose validity
    only the approver contract can judge. The serve path restores
    the 65-byte malformed line when no EIP-1271 checker is
    configured (nothing shorter could ever attribute there). A
    well-formed hex signature that attributes to no approver is the
    "invalid" verdict below.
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

    for sig in signatures:
        try:
            _parse_signature(sig)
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


def _attribute(record: AuthorizationRecord,
               signatures: List[str],
               checker) -> Tuple[set, str]:
    """Attribute signatures to approvers under the endpoint's scheme
    policy. Returns (approver_signers, scheme_that_verified).

    EIP-712 first. The legacy EIP-191 attribution is computed ONLY
    when EIP-712 falls short of quorum AND the legacy fence is open,
    and it is used only when it attributes strictly more approvers —
    a legacy success is always reported as "eip191-legacy"."""
    approvers = set(record.approvers)
    eip_signers = attribute_signatures(
        record, signatures, scheme=SCHEME_EIP712,
        is_valid_signature=checker) & approvers
    if len(eip_signers) >= record.quorum:
        return eip_signers, SCHEME_EIP712
    if legacy_eip191_allowed():
        try:
            legacy_signers = attribute_signatures(
                record, signatures, scheme=SCHEME_EIP191_LEGACY) & approvers
        except AuthorizationError:
            legacy_signers = set()
        if len(legacy_signers) > len(eip_signers):
            logger.warning(
                "authorization %s attributed under LEGACY EIP-191 "
                "policy", record.auth_hash_hex()[:18])
            return legacy_signers, SCHEME_EIP191_LEGACY
    return eip_signers, SCHEME_EIP712


def serve_authorize_verify(
    payload: Optional[Dict[str, Any]],
    *,
    now: Optional[int] = None,
    registry: Any = USE_DEFAULT_REGISTRY,
    is_valid_signature=None,
) -> Tuple[int, Dict[str, Any]]:
    """Serve-path handler for the paid authorization-verify resource.

    Malformed input -> (400, ...) and the caller never charges.
    A well-formed record -> (200, verdict) even when the verdict is
    invalid/expired/scope-mismatched: the verdict is the answer.
    A registry that cannot be trusted -> (503, ...), uncharged.

    ``registry``: a SealRegistry, a path, None (store disabled — the
    honest not_checked mode), or the default sentinel (resolve from
    SEAL_REGISTRY_PATH / the default path). ``is_valid_signature``
    injects an EIP-1271 checker; by default one is built from
    SEAL_RPC_URL when that is configured.
    """
    record, signatures, error = _parse_record(payload or {})
    if error is not None:
        return error
    assert record is not None and signatures is not None
    now = int(now if now is not None else time.time())
    reasons: List[str] = []

    # 1. Signature: attribute each signature to an approver under the
    # scheme policy (EIP-712 canonical; EIP-1271 for smart accounts;
    # legacy EIP-191 only behind its fence). Valid iff at least
    # `quorum` DISTINCT approvers are attributed.
    checker = (is_valid_signature if is_valid_signature is not None
               else checker_from_env())
    if checker is None:
        # With no EIP-1271 checker configured, nothing but a 65-byte
        # ECDSA signature can ever attribute — anything shorter is
        # malformed, not a verdict (the pre-1271 line, preserved).
        for sig in signatures:
            if len(_parse_signature(sig)) != 65:
                return _malformed(
                    "signature must be 65 bytes when no EIP-1271 "
                    "checker is configured to judge a contract "
                    "signature")
    approver_signers, scheme_used = _attribute(record, signatures, checker)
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

    base_valid = bool(
        signature_ok
        and record.capability == FEE_CONVERSION_CAPABILITY
        and expiry == "valid"
        and scope in ("match", "not_requested")
    )

    # 4. Single-use / revocation: checked against the server-side
    # registry when one is configured. A record the registry shows
    # consumed or revoked is not valid. Consumption happens only on
    # an explicit "consume": true presentation AND only when every
    # other check passed — a failed verification never burns a record.
    reg = resolve_registry(registry)
    consumed_now = False
    if reg is None:
        single_use = STORE_STATUS
        revocation = STORE_STATUS
        store_status = STORE_STATUS
        store_reason = STORE_REASON
        reasons.append(STORE_REASON)
        store_ok = True  # unknown, as before: never a claimed pass
        valid = base_valid
    else:
        try:
            st = reg.status(record)
        except SealRegistryError as exc:
            return 503, {
                "ok": False,
                "error": "registry_unavailable",
                "detail": (f"the SEAL registry could not be trusted, "
                           f"so no verdict was computed: {exc}"),
                "resource": RESOURCE_ID,
            }
        store_status = "checked"
        store_reason = (
            "single-use/revocation checked against the server-side "
            f"SEAL registry ({reg.path})")
        single_use = st["single_use"]
        revocation = st["revocation"]
        store_ok = single_use == "unused" and revocation != "revoked"
        if revocation == "revoked":
            reasons.append(
                "authorization revoked"
                + (f": {st['revoke_reason']}" if st["revoke_reason"]
                   else ""))
        if single_use == "consumed":
            reasons.append(
                "authorization already consumed: a single-use record "
                "cannot be presented twice")
        if (payload or {}).get("consume") and base_valid and store_ok:
            try:
                reg.consume(record, actor="authorization-verify")
                consumed_now = True
                single_use = "consumed"
            except AuthorizationError as exc:
                store_ok = False
                reasons.append(f"consumption refused: {exc}")
        valid = base_valid and store_ok

    return 200, {
        "ok": True,
        "resource": RESOURCE_ID,
        "valid": valid,
        "checks": {
            "signature": "valid" if signature_ok else "invalid",
            "expiry": expiry,
            "scope": scope,
            "single_use": single_use,
            "revocation": revocation,
        },
        "signature_scheme": (
            "eip191-legacy" if scheme_used == SCHEME_EIP191_LEGACY
            else SCHEME_EIP712),
        "consumed_now": consumed_now,
        "store_status": store_status,
        "store_reason": store_reason,
        "authorization_hash": record.auth_hash_hex(),
        "record_id": record.record_id(),
        "reasons": reasons,
    }
