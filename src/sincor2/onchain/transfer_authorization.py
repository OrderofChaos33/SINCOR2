"""Transfer-shaped authorization records: one record, one exact payment.

The fee-conversion interface (``sincor2.onchain.fee_authorization``)
authorizes a SCOPE: a ceiling, allowlists, a time window.  That shape is
right for an operator envelope, but a counterparty whose systems read
run manifests (AgentPay, per Shawn Lippert's 2026-12-09 ask) needs the
other shape: a record that pins ONE specific transfer — the exact
amount, the token, the payee, and the resource being paid for — signed
by an accountable approver quorum, with the record hash bound into the
run manifest so manifest and record verify together.

This module is that second profile.  It deliberately mirrors the v1
fee-authorization conventions byte for byte where they overlap:

* Canonical JSON (keys sorted, no whitespace, addresses lowercased).
* Hash = keccak256 of a domain separator + newline + canonical bytes.
* Signature = EIP-191 personal_sign of the HEX STRING of the hash.
* Verification is pure: record + signatures + a clock, yes/no.
* Single use: the record nonce is journaled by the verifier's caller;
  replaying the same record authorizes nothing further.

The domain separator is DIFFERENT from v1 (``SINCOR-TRANSFER-AUTH/V1``
vs ``SINCOR-FEE-AUTH/V1``): a signature minted for a fee-conversion
envelope can never verify as a transfer authorization, and vice versa.

What this module does NOT do (hard rules, same as v1):
* It never reads private keys, never broadcasts, never moves funds.
* ``sign_transfer_record`` / ``demo_transfer_record`` exist for tests
  and samples only, with synthetic keys.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Set

from eth_hash.auto import keccak

from sincor2.onchain.fee_authorization import (
    AuthorizationError,
    _norm_addr,
    _recover_signer,
)

logger = logging.getLogger("sincor.treasury.transfer_authorization")

# --- constants ---------------------------------------------------------------

#: The only capability this interface can authorize.
TRANSFER_CAPABILITY = "sincor.transfer.v1"

#: Domain separation for the transfer authorization hash.  Distinct from
#: the fee-authorization domain on purpose: signatures never cross-replay
#: between the envelope profile and the transfer profile.
TRANSFER_AUTH_DOMAIN = b"SINCOR-TRANSFER-AUTH/V1"

#: Manifest kind emitted by build_run_manifest.
RUN_MANIFEST_KIND = "sincor-transfer-run-manifest"


# --- the record --------------------------------------------------------------

@dataclass(frozen=True)
class TransferRecord:
    """One owner decision authorizing ONE specific transfer.

    Unlike the fee-conversion envelope, nothing here is a range or a
    list of acceptable targets: ``amount_wei`` is the exact amount,
    ``token`` / ``payee`` / ``chain_id`` name the exact payment, and
    ``resource`` names what is being paid for.  ``treasury`` is the
    account the payment leaves from.  All addresses are normalized to
    lowercase hex on construction.  ``nonce`` must be unique per record
    (replay protection).  ``receipt_owner`` labels whose books the
    receipt belongs to; it does not move funds.
    """

    capability: str
    amount_wei: int
    token: str
    payee: str
    resource: str
    chain_id: int
    treasury: str
    nonce: str
    not_before: int
    expires_at: int
    approvers: tuple
    quorum: int
    receipt_owner: str

    def __post_init__(self) -> None:
        # Normalize addresses; keep everything else byte-identical so the
        # canonical hash is stable regardless of input casing.
        object.__setattr__(self, "token", _norm_addr(self.token))
        object.__setattr__(self, "payee", _norm_addr(self.payee))
        object.__setattr__(self, "treasury", _norm_addr(self.treasury))
        object.__setattr__(self, "receipt_owner", _norm_addr(self.receipt_owner))
        object.__setattr__(
            self, "approvers", tuple(_norm_addr(a) for a in self.approvers))
        if self.amount_wei <= 0:
            raise AuthorizationError("amount_wei must be positive")
        if not self.resource or not self.resource.strip():
            raise AuthorizationError("resource is required")
        if self.chain_id <= 0:
            raise AuthorizationError("chain_id must be positive")
        if self.quorum < 1:
            raise AuthorizationError("quorum must be >= 1")
        if self.quorum > len(self.approvers):
            raise AuthorizationError("quorum exceeds approver count")
        if self.expires_at <= self.not_before:
            raise AuthorizationError("expires_at must be after not_before")
        if not self.nonce:
            raise AuthorizationError("nonce is required")

    def canonical_dict(self) -> Dict[str, Any]:
        return {
            "amount_wei": self.amount_wei,
            "approvers": list(self.approvers),
            "capability": self.capability,
            "chain_id": self.chain_id,
            "expires_at": self.expires_at,
            "nonce": self.nonce,
            "not_before": self.not_before,
            "payee": self.payee,
            "quorum": self.quorum,
            "receipt_owner": self.receipt_owner,
            "resource": self.resource,
            "token": self.token,
            "treasury": self.treasury,
        }

    def canonical_bytes(self) -> bytes:
        return json.dumps(
            self.canonical_dict(), sort_keys=True,
            separators=(",", ":")).encode("utf-8")

    def auth_hash(self) -> bytes:
        """Domain-separated hash that approvers sign."""
        return keccak(TRANSFER_AUTH_DOMAIN + b"\n" + self.canonical_bytes())

    def auth_hash_hex(self) -> str:
        return "0x" + self.auth_hash().hex()

    @classmethod
    def from_canonical_dict(cls, data: Dict[str, Any]) -> "TransferRecord":
        return cls(
            capability=data["capability"],
            amount_wei=int(data["amount_wei"]),
            token=data["token"],
            payee=data["payee"],
            resource=data["resource"],
            chain_id=int(data["chain_id"]),
            treasury=data["treasury"],
            nonce=data["nonce"],
            not_before=int(data["not_before"]),
            expires_at=int(data["expires_at"]),
            approvers=tuple(data["approvers"]),
            quorum=int(data["quorum"]),
            receipt_owner=data["receipt_owner"],
        )


# --- verification (pure) -----------------------------------------------------

def verify_transfer(record: TransferRecord,
                    signatures: Sequence[str],
                    now: Optional[int] = None) -> TransferRecord:
    """Verify a transfer record + approver signatures.  Pure.

    Checks, in order: capability, time window, quorum of DISTINCT
    approver signatures over the domain-separated record hash.  Raises
    AuthorizationError on the first failure.  No network, no keys.
    """
    now = int(now if now is not None else time.time())

    if record.capability != TRANSFER_CAPABILITY:
        raise AuthorizationError(
            f"capability {record.capability!r} != {TRANSFER_CAPABILITY!r}")
    if now < record.not_before:
        raise AuthorizationError(
            f"transfer authorization not yet valid "
            f"(not_before={record.not_before})")
    if now >= record.expires_at:
        raise AuthorizationError(
            f"transfer authorization expired (expires_at={record.expires_at})")

    auth_hash = record.auth_hash()
    seen: Set[str] = set()
    for sig in signatures:
        signer = _recover_signer(auth_hash, sig)
        if signer in record.approvers:
            seen.add(signer)
    if len(seen) < record.quorum:
        raise AuthorizationError(
            f"quorum not met: {len(seen)} distinct approver signatures, "
            f"need {record.quorum}")

    logger.info("transfer authorization %s verified: %d/%d approvers",
                record.auth_hash_hex()[:18], len(seen), record.quorum)
    return record


def check_transfer_binding(record: TransferRecord, *,
                           chain_id: int,
                           token: str,
                           payee: str,
                           treasury: str,
                           amount_wei: int,
                           resource: str) -> None:
    """Enforce that a concrete transfer IS the authorized transfer.

    Every field must match the record EXACTLY — the amount is not a
    ceiling, so one wei under fails just as one wei over does.  Pure.
    Raises AuthorizationError on any mismatch.
    """
    if chain_id != record.chain_id:
        raise AuthorizationError(
            f"chain {chain_id} != authorized {record.chain_id}")
    if _norm_addr(token) != record.token:
        raise AuthorizationError(
            f"token {token} != authorized {record.token}")
    if _norm_addr(payee) != record.payee:
        raise AuthorizationError(
            f"payee {payee} != authorized {record.payee}")
    if _norm_addr(treasury) != record.treasury:
        raise AuthorizationError(
            f"treasury {treasury} != authorized {record.treasury}")
    if amount_wei != record.amount_wei:
        raise AuthorizationError(
            f"amount {amount_wei} != authorized exact amount "
            f"{record.amount_wei}")
    if resource != record.resource:
        raise AuthorizationError(
            f"resource {resource!r} != authorized {record.resource!r}")
    logger.info("transfer binding OK: chain=%d amount=%d resource=%r",
                chain_id, amount_wei, resource)


# --- run-manifest binding ------------------------------------------------------

def build_run_manifest(record: TransferRecord,
                       signatures: Sequence[str],
                       *,
                       run_id: str,
                       now: Optional[int] = None) -> Dict[str, Any]:
    """Bind a signed transfer record into a run manifest.

    The manifest carries the record's canonical form, its hash, the
    approver signatures, and a flat ``transfer`` block restating the
    pinned payment.  ``verify_run_manifest`` re-derives the record from
    the manifest and re-checks every restated field, so editing any of
    them after the fact breaks verification.  This function does NOT
    verify the signatures — that is ``verify_run_manifest``'s job, so a
    manifest can be assembled by an untrusted runner and still fail
    closed at read time.
    """
    now = int(now if now is not None else time.time())
    return {
        "kind": RUN_MANIFEST_KIND,
        "version": 1,
        "run_id": run_id,
        "authorization_hash": record.auth_hash_hex(),
        "authorization": record.canonical_dict(),
        "signatures": list(signatures),
        "transfer": {
            "amount_wei": record.amount_wei,
            "token": record.token,
            "payee": record.payee,
            "resource": record.resource,
            "chain_id": record.chain_id,
            "treasury": record.treasury,
        },
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
    }


def verify_run_manifest(manifest: Dict[str, Any],
                        *,
                        used_nonces: Set[str],
                        now: Optional[int] = None) -> TransferRecord:
    """Verify a run manifest end to end.  Returns the record.  Pure.

    Steps: the manifest kind must be ours; the embedded record is
    rebuilt and its hash must equal the manifest's stated hash; the
    manifest's flat transfer block must match the record exactly; the
    approver signatures must verify; and the record nonce must be
    unused — it is journaled into ``used_nonces`` on success, so the
    same manifest can never authorize a second run.

    ``used_nonces`` is REQUIRED: replay protection is mandatory, not
    opt-in (same rule as v1's authorized_dry_run).

    ``now`` defaults to the wall clock for tests/samples only.
    Production callers MUST pass a trusted clock value.
    """
    now = int(now if now is not None else time.time())

    if manifest.get("kind") != RUN_MANIFEST_KIND:
        raise AuthorizationError(
            f"manifest kind {manifest.get('kind')!r} != {RUN_MANIFEST_KIND!r}")
    try:
        record = TransferRecord.from_canonical_dict(manifest["authorization"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AuthorizationError(f"manifest record unreadable: {exc}")

    if manifest.get("authorization_hash") != record.auth_hash_hex():
        raise AuthorizationError(
            "manifest authorization_hash does not match the embedded record")

    transfer = manifest.get("transfer") or {}
    try:
        check_transfer_binding(
            record,
            chain_id=int(transfer.get("chain_id", -1)),
            token=str(transfer.get("token", "")),
            payee=str(transfer.get("payee", "")),
            treasury=str(transfer.get("treasury", "")),
            amount_wei=int(transfer.get("amount_wei", -1)),
            resource=str(transfer.get("resource", "")),
        )
    except (TypeError, ValueError) as exc:
        # A malformed transfer block must fail closed as an
        # AuthorizationError, never leak a bare conversion error.
        raise AuthorizationError(f"manifest transfer block unreadable: {exc}")

    verify_transfer(record, manifest.get("signatures") or [], now=now)

    if record.nonce in used_nonces:
        raise AuthorizationError(
            f"transfer nonce {record.nonce!r} already used")
    used_nonces.add(record.nonce)

    logger.info("run manifest %s verified: transfer %s",
                manifest.get("run_id"), record.auth_hash_hex()[:18])
    return record


# --- synthetic fixtures (tests / samples only) -------------------------------

def sign_transfer_record(record: TransferRecord, account: Any) -> str:
    """EIP-191 personal_sign of the transfer record hash.  Tests only."""
    from eth_account.messages import encode_defunct

    msg = encode_defunct(hexstr="0x" + record.auth_hash().hex())
    return "0x" + account.sign_message(msg).signature.hex()


def demo_transfer_record(*,
                         chain_id: int,
                         token: str,
                         payee: str,
                         resource: str,
                         treasury: str,
                         amount_wei: int,
                         approvers: Sequence[Any],
                         quorum: int = 2,
                         ttl_secs: int = 3600,
                         nonce: str = "demo-transfer-nonce-1",
                         receipt_owner: Optional[str] = None,
                         now: Optional[int] = None) -> TransferRecord:
    """Build a synthetic transfer record.  Tests/samples only."""
    now = int(now if now is not None else time.time())
    addrs = [a.address for a in approvers]
    return TransferRecord(
        capability=TRANSFER_CAPABILITY,
        amount_wei=amount_wei,
        token=_norm_addr(token),
        payee=_norm_addr(payee),
        resource=resource,
        chain_id=chain_id,
        treasury=_norm_addr(treasury),
        nonce=nonce,
        not_before=now - 60,
        expires_at=now + ttl_secs,
        approvers=tuple(addrs),
        quorum=quorum,
        receipt_owner=_norm_addr(receipt_owner or addrs[0]),
    )
