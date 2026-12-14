"""The healing log: append-only receipts for every Layer 3 escalation.

One JSON object per line at the log path (production:
~/workspace/org/healing-log.jsonl). A receipt is the closing record of an
escalation: fault ID, component, the trigger rule that fired, evidence,
every action taken, the verification method and result, before/after state
hashes where state changed, and the closing state (healed / parked /
still_stuck).

"Healed" means verified against the live source, never the fixer's
say-so: the VERIFIER seat signs the receipt, not the fixer. Money- and
security-path receipts additionally require the second reviewer's
signature (the Loop's two-reviewer rule), made — when the dispatcher is
configured with a separate reviewer key — under a different key than the
verifier's.

Signatures are HMAC-SHA256 over the canonical receipt body PLUS the
signer name and role, so the signer's identity is inside the signed
payload: renaming a signer after the fact breaks verification. An
unsigned, fixer-signed, tampered, or never-touch-action-bearing receipt
is rejected at append time and fails verification thereafter.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path

from .bounds import NeverTouchViolation, check_action
from .faults import MONEY_SECURITY_PATHS

CLOSING_STATES = frozenset({"healed", "parked", "still_stuck"})

REQUIRED_FIELDS = (
    "fault_id", "component", "trigger", "evidence", "actions",
    "verification", "before_hash", "after_hash", "closing_state",
    "path", "swarm_id", "started_at", "closed_at",
)

_SIGNATURE_FIELDS = ("signature", "reviewer_signature")


class ReceiptError(Exception):
    """A receipt is malformed, unsigned, or signed by the wrong seat."""


def _canonical_body(receipt):
    body = {k: v for k, v in receipt.items() if k not in _SIGNATURE_FIELDS}
    return json.dumps(body, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _signing_payload(receipt, signer, signer_role):
    return (_canonical_body(receipt) + b"|"
            + str(signer).encode("utf-8") + b"|"
            + str(signer_role).encode("utf-8"))


def sign_receipt(receipt, key, signer, signer_role):
    """Produce a signature block for `receipt`. The signer name and role
    are part of the signed payload."""
    if isinstance(key, str):
        key = key.encode("utf-8")
    sig = hmac.new(key, _signing_payload(receipt, signer, signer_role),
                   hashlib.sha256).hexdigest()
    return {"signer": signer, "signer_role": signer_role, "sig": sig}


def _signature_valid(receipt, key, block):
    if not isinstance(block, dict) or not block.get("sig"):
        return False
    if not isinstance(block.get("signer"), str) or not block["signer"]:
        return False
    expected = sign_receipt(receipt, key, block.get("signer"),
                            block.get("signer_role"))["sig"]
    return hmac.compare_digest(expected, str(block["sig"]))


def validate_receipt(receipt, key, reviewer_key=None):
    """Raise ReceiptError unless the receipt is complete and verifier-signed.

    `reviewer_key`: when the second reviewer signs under its own key,
    pass it here; otherwise the reviewer signature is checked against
    the verifier key.
    """
    for field in REQUIRED_FIELDS:
        if field not in receipt:
            raise ReceiptError(f"receipt missing field: {field}")
    if receipt["closing_state"] not in CLOSING_STATES:
        raise ReceiptError(f"bad closing_state: {receipt['closing_state']!r}")
    if not isinstance(receipt["actions"], list):
        raise ReceiptError("receipt actions must be a list")
    for action in receipt["actions"]:
        try:
            check_action(action)
        except NeverTouchViolation as exc:
            raise ReceiptError(f"receipt records a forbidden action: {exc}")
    verification = receipt["verification"]
    if not isinstance(verification, dict) or "method" not in verification \
            or "result" not in verification:
        raise ReceiptError("receipt verification needs method and result")
    if receipt["closing_state"] == "healed" and verification["result"] != "pass":
        raise ReceiptError("a healed receipt requires a passing verification")
    signature = receipt.get("signature")
    if not isinstance(signature, dict):
        raise ReceiptError("receipt is unsigned")
    if signature.get("signer_role") != "verifier":
        raise ReceiptError(
            f"receipt must be signed by the verifier seat, not "
            f"{signature.get('signer_role')!r}")
    if not verification.get("verifier") \
            or verification["verifier"] != signature.get("signer"):
        raise ReceiptError(
            "verification must name the verifier, and it must be the signer")
    if not _signature_valid(receipt, key, signature):
        raise ReceiptError("verifier signature does not verify")
    if receipt["path"] in MONEY_SECURITY_PATHS:
        reviewer = receipt.get("reviewer_signature")
        if not isinstance(reviewer, dict):
            raise ReceiptError(
                "money/security-path receipt requires a second reviewer signature")
        if reviewer.get("signer_role") != "second_reviewer":
            raise ReceiptError("reviewer signature has the wrong signer role")
        if reviewer.get("signer") == signature.get("signer"):
            raise ReceiptError("second reviewer must be independent of the verifier")
        named_reviewer = (receipt.get("reviewer_verification") or {}).get("reviewer")
        if named_reviewer is not None and named_reviewer != reviewer.get("signer"):
            raise ReceiptError(
                "reviewer_verification names a different reviewer than the signer")
        if receipt["closing_state"] == "healed":
            reviewer_verification = receipt.get("reviewer_verification")
            if not isinstance(reviewer_verification, dict) \
                    or reviewer_verification.get("result") != "pass":
                raise ReceiptError(
                    "a healed money/security receipt requires the second "
                    "reviewer's passing verification, not only its signature")
        if not _signature_valid(receipt,
                                reviewer_key if reviewer_key is not None else key,
                                reviewer):
            raise ReceiptError("second reviewer signature does not verify")
    return receipt


def verify_receipt(receipt, key, reviewer_key=None):
    """True iff the receipt is complete and its signature(s) verify."""
    try:
        validate_receipt(receipt, key, reviewer_key=reviewer_key)
    except ReceiptError:
        return False
    return True


def append_receipt(log_path, receipt, key, reviewer_key=None):
    """Validate, then append one receipt line (flock + fsync)."""
    validate_receipt(receipt, key, reviewer_key=reviewer_key)
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(receipt, sort_keys=True) + "\n"
    with open(log_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return receipt


def read_receipts(log_path):
    """All receipts in append order. Missing log means none yet.

    A torn final line (crash mid-append) is skipped rather than wedging
    every later reader; receipts are validated at append time, so a line
    that parses here was complete when written.
    """
    log_path = Path(log_path)
    if not log_path.exists():
        return []
    receipts = []
    with open(log_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                receipts.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return receipts


def state_hash(data):
    """SHA-256 hex of a state snapshot (bytes or str)."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data or b"").hexdigest()
