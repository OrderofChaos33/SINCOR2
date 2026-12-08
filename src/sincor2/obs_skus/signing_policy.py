"""OBS-02 G2 — mandatory-signing policy for metering (billing operators: read this).

Plain-language policy
---------------------
OBS-02 is billed per deployment per month off that deployment's audit
chain. A chain only proves *who* acted (identity / non-repudiation) when
its entries are Ed25519-signed. So:

* A fully signed chain may be metered. That is the default and the only
  normal path.
* An UNSIGNED chain (no signatures at all) may be metered ONLY when a
  stated exception is on record for that exact deployment and customer
  (a :class:`SigningException`). When it is metered that way, the meter
  record must carry the flag ``UNSIGNED_CHAIN_EXCEPTION`` so the invoice
  never silently rests on an unsigned chain.
* A MIXED chain (some entries signed, some not) may NOT be metered —
  not even with an exception. A mixed chain means signing was on and
  then stopped (or entries were injected unsigned); that needs human
  investigation, not a billing exception.
* An empty chain may NOT be metered. No entries, no deployment, no bill.
  This fails closed even if an exception exists.
* A chain with a bad (non-verifying) signature may NOT be metered.

Key-rotation definition (the one judgment call in this module)
--------------------------------------------------------------
Signing keys rotate legitimately (see OBS-02 Metering Spec, KEY_ROTATED:
rotation is recorded, never a new deployment). Classification therefore
distinguishes rotation from chaos by the *shape* of key changes in seq
order:

* ``signed`` — every entry signed, exactly one verify key.
* ``multi_key`` — every entry signed, more than one verify key, and the
  keys form contiguous blocks: once the chain leaves a key it never
  comes back (A A B B C). This is the clean-rotation shape and it IS
  billable. The ordered fingerprint list is reported so the meter
  registry can confirm the rotation is the registered one.
* ``inconsistent_key`` — every entry signed, more than one verify key,
  but a key REAPPEARS after a different key intervened (A B A). That is
  not rotation; two writers are interleaving or a key was resurrected.
  NOT billable without investigation.
* ``unsigned`` — no entry carries a valid signature.
* ``mixed`` — some entries validly signed, some unsigned (bad-signature
  entries are counted separately and always block the gate).
* ``empty`` — no entries at all.

A fingerprint is the first 16 hex chars of an entry's ``verify_key``,
matching Part 1's deployment-identity definition.

This module is pure: functions take entry dicts (the audit_trail entry
shape) and an exception list, and return dataclasses. No file I/O, no
environment reads, no state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Union

from sincor2.obs_skus.audit_trail import verify_entry_signature

__all__ = [
    "UNSIGNED_CHAIN_EXCEPTION",
    "SigningClassification",
    "SigningException",
    "SigningGateDecision",
    "classify_chain_signing",
    "metering_signing_gate",
]

#: Flag placed on the meter record when an unsigned chain is billed
#: under a stated exception (Metering Spec Part 2: flags live on the
#: meter record).
UNSIGNED_CHAIN_EXCEPTION = "UNSIGNED_CHAIN_EXCEPTION"


def _fingerprint(verify_key_hex: Optional[str]) -> Optional[str]:
    if not verify_key_hex:
        return None
    return str(verify_key_hex)[:16]


@dataclass(frozen=True)
class SigningClassification:
    """Result of :func:`classify_chain_signing` (a dataclass, documented
    choice over a plain dict; :meth:`to_dict` gives the dict form)."""

    status: str  # signed | unsigned | mixed | multi_key | inconsistent_key | empty
    total_count: int
    signed_count: int
    unsigned_count: int
    bad_signature_count: int
    verify_key_fingerprints: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "total_count": self.total_count,
            "signed_count": self.signed_count,
            "unsigned_count": self.unsigned_count,
            "bad_signature_count": self.bad_signature_count,
            "verify_key_fingerprints": list(self.verify_key_fingerprints),
        }


@dataclass(frozen=True)
class SigningException:
    """The stated exception that — and only that — allows metering an
    unsigned chain. One record per deployment; it must name the exact
    ``deployment_id`` and ``customer_id`` it covers, why signing is
    absent, and who approved it."""

    deployment_id: str
    customer_id: str
    reason: str
    approved_by: str
    recorded_at_ms: int


@dataclass(frozen=True)
class SigningGateDecision:
    """Result of :func:`metering_signing_gate`."""

    billable_ok: bool
    reason: str
    flags: List[str] = field(default_factory=list)
    classification: Optional[SigningClassification] = None
    matched_exception: Optional[SigningException] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "billable_ok": self.billable_ok,
            "reason": self.reason,
            "flags": list(self.flags),
            "classification": (
                self.classification.to_dict() if self.classification else None
            ),
            "matched_exception": (
                vars(self.matched_exception) if self.matched_exception else None
            ),
        }


def classify_chain_signing(
    entries: Iterable[Dict[str, Any]],
) -> SigningClassification:
    """Classify the signing state of one chain's entries.

    An entry counts as signed only when
    ``audit_trail.verify_entry_signature`` returns ``"signed"`` for it —
    a present-but-invalid signature counts as ``bad_signature``, never
    as signed. See the module docstring for the status definitions,
    including the rotation (``multi_key``) vs. chaos
    (``inconsistent_key``) distinction.
    """
    entries = list(entries)
    signed = 0
    unsigned = 0
    bad = 0
    # Ordered distinct fingerprints (first-appearance order) and the
    # per-signed-entry fingerprint sequence, for the rotation check.
    fingerprints: List[str] = []
    fp_sequence: List[str] = []
    for entry in entries:
        status = verify_entry_signature(entry)
        if status == "signed":
            signed += 1
            fp = _fingerprint(entry.get("verify_key"))
            if fp is not None:
                fp_sequence.append(fp)
                if fp not in fingerprints:
                    fingerprints.append(fp)
        elif status == "bad_signature":
            bad += 1
        else:
            unsigned += 1

    total = len(entries)
    if total == 0:
        status_str = "empty"
    elif signed == 0 and bad == 0:
        status_str = "unsigned"
    elif unsigned > 0 or bad > 0:
        # Some entries are not validly signed. (If nothing is validly
        # signed but some are bad, that is also "mixed" shape:
        # signatures were attempted and failed — never plain unsigned,
        # so an unsigned-chain exception cannot launder it.)
        status_str = "mixed"
    elif len(fingerprints) <= 1:
        status_str = "signed"
    else:
        # Multi-key, all signed: rotation iff no key reappears after a
        # different key intervened (contiguous blocks).
        seen_closed = set()
        prev_fp: Optional[str] = None
        rotation_clean = True
        for fp in fp_sequence:
            if fp != prev_fp:
                if fp in seen_closed:
                    rotation_clean = False
                    break
                if prev_fp is not None:
                    seen_closed.add(prev_fp)
                prev_fp = fp
        status_str = "multi_key" if rotation_clean else "inconsistent_key"

    return SigningClassification(
        status=status_str,
        total_count=total,
        signed_count=signed,
        unsigned_count=unsigned,
        bad_signature_count=bad,
        verify_key_fingerprints=fingerprints,
    )


def _coerce_exception(
    exc: Union[SigningException, Dict[str, Any], Any],
) -> Optional[SigningException]:
    if isinstance(exc, SigningException):
        return exc
    if isinstance(exc, dict):
        try:
            return SigningException(
                deployment_id=str(exc["deployment_id"]),
                customer_id=str(exc["customer_id"]),
                reason=str(exc.get("reason", "")),
                approved_by=str(exc.get("approved_by", "")),
                recorded_at_ms=int(exc.get("recorded_at_ms", 0)),
            )
        except (KeyError, TypeError, ValueError):
            return None
    # Duck-typed record with the same attributes.
    try:
        return SigningException(
            deployment_id=str(exc.deployment_id),
            customer_id=str(exc.customer_id),
            reason=str(exc.reason),
            approved_by=str(exc.approved_by),
            recorded_at_ms=int(exc.recorded_at_ms),
        )
    except (AttributeError, TypeError, ValueError):
        return None


def _find_exception(
    exceptions: Iterable[Union[SigningException, Dict[str, Any]]],
    deployment_id: str,
    customer_id: str,
) -> Optional[SigningException]:
    for raw in exceptions or []:
        exc = _coerce_exception(raw)
        if exc is None:
            continue
        if exc.deployment_id == deployment_id and exc.customer_id == customer_id:
            return exc
    return None


def metering_signing_gate(
    entries: Iterable[Dict[str, Any]],
    deployment_id: str,
    customer_id: str,
    exceptions: Iterable[Union[SigningException, Dict[str, Any]]],
) -> SigningGateDecision:
    """Decide whether a chain may be metered under the G2 signing policy.

    Billable (``billable_ok=True``) only when:

    * the chain is fully signed under one key (``signed``), or fully
      signed with clean forward key rotation (``multi_key``); or
    * the chain is fully unsigned AND a :class:`SigningException`
      matching BOTH ``deployment_id`` and ``customer_id`` exists — in
      which case the decision carries the ``UNSIGNED_CHAIN_EXCEPTION``
      flag for the meter record.

    Everything else — empty, mixed, inconsistent_key, any bad
    signature, unsigned without a matching exception — is not billable,
    with the reason stated on the decision.
    """
    classification = classify_chain_signing(entries)
    status = classification.status

    if status == "empty":
        return SigningGateDecision(
            billable_ok=False,
            reason="empty chain: no entries, nothing to meter (fails closed)",
            classification=classification,
        )
    if classification.bad_signature_count > 0:
        return SigningGateDecision(
            billable_ok=False,
            reason=(
                f"{classification.bad_signature_count} entr(y/ies) carry a "
                "signature that does not verify; chain is not meterable "
                "until investigated"
            ),
            classification=classification,
        )
    if status == "signed":
        return SigningGateDecision(
            billable_ok=True,
            reason="fully signed chain under a single verify key",
            classification=classification,
        )
    if status == "multi_key":
        return SigningGateDecision(
            billable_ok=True,
            reason=(
                "fully signed chain with clean forward key rotation "
                f"({len(classification.verify_key_fingerprints)} keys, "
                "contiguous blocks); registry should confirm the "
                "fingerprints are the registered rotation"
            ),
            classification=classification,
        )
    if status == "inconsistent_key":
        return SigningGateDecision(
            billable_ok=False,
            reason=(
                "inconsistent_key: a verify key reappears after a "
                "different key intervened — not clean rotation; "
                "investigate before metering"
            ),
            classification=classification,
        )
    if status == "mixed":
        return SigningGateDecision(
            billable_ok=False,
            reason=(
                "mixed chain: some entries signed, some unsigned; "
                "not meterable (an unsigned-chain exception does not "
                "cover a mixed chain) — investigate"
            ),
            classification=classification,
        )
    # status == "unsigned"
    exc = _find_exception(exceptions, deployment_id, customer_id)
    if exc is not None:
        return SigningGateDecision(
            billable_ok=True,
            reason=(
                "unsigned chain metered under a stated SigningException "
                f"for deployment {deployment_id} (approved_by="
                f"{exc.approved_by}); meter record must carry the "
                "UNSIGNED_CHAIN_EXCEPTION flag"
            ),
            flags=[UNSIGNED_CHAIN_EXCEPTION],
            classification=classification,
            matched_exception=exc,
        )
    return SigningGateDecision(
        billable_ok=False,
        reason=(
            "unsigned chain and no SigningException on record for this "
            "deployment/customer; metering an unsigned chain requires a "
            "stated exception, it is not the default"
        ),
        classification=classification,
    )
