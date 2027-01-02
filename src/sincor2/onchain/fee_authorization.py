"""Canonical authorization interface for the fee-conversion executor.

This module separates AUTHORIZATION (an owner decision, verified
cryptographically) from EXECUTION (broadcasting, which remains a
founder-gated ceremony that does not exist in this repository).

What this module does NOT do (hard rules):
* It never reads private keys, never signs, never broadcasts.
* It never moves funds, never touches a signer callback.
* Verification is pure: given a record + signatures + a clock, it answers
  yes/no.  Tests use synthetic keys; no real owner key material exists here.

The runbook (docs/ops/FEE_EXECUTOR_RUNBOOK.md) requires "a separately
reviewed canonical authorization interface and explicit owner decisions for
capability, chain/token/target allowlists, limits, approvers/quorum, and
canonical receipt ownership" before live conversion can be reconsidered.
This module IS that interface.  A valid authorization flips a plan from
"denied by design" to "authorized for the exact scope in the record" — the
broadcast itself stays a separate, founder-gated step.

Signature scheme: EIP-712 typed data (canon, ruled 2027-01-01).  The
record's thirteen fields form the ``FeeAuthorization`` typed struct,
signed under the ``SINCOR SEAL`` EIP-712 domain (name ``SINCOR SEAL``,
version ``1``, per-chain ``chainId``, configurable
``verifyingContract``).  Verification recovers each approver's signature
over the typed-data digest for a chain inside the record's own
``chain_ids`` scope, so a signature minted under one chain's domain
never verifies under another's.  Approvers that are smart contracts
(Safe, ERC-4337 wallets, session-key setups) are supported through
EIP-1271: when the caller injects an ``is_valid_signature`` checker,
a signature that does not ECDSA-recover to an approver is offered to
each approver's ``isValidSignature(digest, signature)`` and counts for
that approver only when the contract answers with the EIP-1271 magic
value.  This module stays pure — the checker is a caller-supplied
callable; ``sincor2.onchain.seal_eip1271`` builds one from an RPC URL.

LEGACY EIP-191 — fenced, not default.  The pre-migration scheme
(EIP-191 personal_sign over a domain-separated keccak256 of the
canonical record JSON) survives ONLY as the explicit
``scheme="eip191"`` opt-in on ``verify_authorization`` and, at the
HTTP endpoints, behind the ``SEAL_ALLOW_LEGACY_EIP191`` environment
flag (see ``verify_with_policy``).  It is never tried by default, a
legacy verification is logged at WARNING and reported to the caller,
and it exists for one reason: owner tooling minted records under
EIP-191 before the migration, and a record presented during the
cutover window must not fail closed purely for its scheme.  No stored
corpus of live records depends on it — records are minted per run —
so the fence is a cutover courtesy, not a load-bearing path, and it
is removed once Court confirms the cutover (see
docs/ops/SEAL_KEYSTORE_RUNBOOK.md).

Dev-watch 311 constraints (ZeroDev Bastion session-wallet audit,
2026-10-30): this interface is SINCOR2's nearest session-key analog — a
signed approval creating bounded spend authority — and it is built
against Bastion's three failure shapes.  (a) Single use: a record is
spent exactly once; the nonce inside the signed canonical record is
journaled by ``authorized_dry_run``, so replaying the same approval
(same digest) authorizes nothing further, and re-minting under a fresh
nonce is a different digest the original signatures do not cover.
(b) No re-init refill: one record authorizes one run; authorizing the
same obligation again requires a fresh quorum-signed record and
supersedes the earlier manifest — budget never stacks.  The grant-row
analog, ``sincor2.sponsored_stake``, enforces the same rule per agent
row: one ACTIVE sponsorship at a time, a second front while active is
refused, and a settled row's claim is unreachable (recoup/clawback move
zero against it).  (c) Binding: chain ids, token/target allowlists,
treasury, and the per-run budget cap are fields of the signed canonical
record, and ``check_plan_scope`` re-verifies the concrete plan against
them — an approval minted for one chain or target is invalid for any
other; there is no wildcard chain id.  No ERC-7579/4337 session-key
spend system exists in this repository (the sinax
``ERC7579EpochSessionValidator`` is attestation-only).  Proof tests:
``tests/pytest/test_devwatch311_session_constraints.py``.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from eth_hash.auto import keccak

logger = logging.getLogger("sincor.treasury.fee_authorization")

# --- constants ---------------------------------------------------------------

#: The only capability this interface can authorize.
FEE_CONVERSION_CAPABILITY = "sincor.fee-conversion.v1"

#: Domain separation for the authorization hash.  Bumped on any incompatible
#: change to the canonical record layout.
AUTH_DOMAIN = b"SINCOR-FEE-AUTH/V1"

#: Ledger status used when an obligation's plan is authorized but nothing has
#: been broadcast.  Mirrors the ConversionLedger status vocabulary.
STATUS_AUTHORIZED = "authorized"

#: Signature schemes understood by verify_authorization.  EIP-712 is the
#: canonical scheme (ruled 2027-01-01); EIP-191 is the fenced legacy
#: scheme, reachable only by explicit opt-in (see module docstring).
SCHEME_EIP712 = "eip712"
SCHEME_EIP191_LEGACY = "eip191"

#: EIP-712 domain for SEAL authorization records.
SEAL_EIP712_DOMAIN_NAME = "SINCOR SEAL"
SEAL_EIP712_DOMAIN_VERSION = "1"

#: Default EIP-712 verifyingContract: the zero address (offchain-local
#: verification, the same posture as sincor2.eas_reputation).  Deployments
#: with an on-chain SEAL verifier set SEAL_EIP712_VERIFYING_CONTRACT.
ZERO_ADDRESS = "0x" + "00" * 20

#: Environment flag that fences the legacy EIP-191 endpoint fallback.
#: Unset (or anything but 1/true/yes) = legacy path closed.
ENV_ALLOW_LEGACY_EIP191 = "SEAL_ALLOW_LEGACY_EIP191"

#: Environment variable naming the EIP-712 verifyingContract override.
ENV_EIP712_VERIFYING_CONTRACT = "SEAL_EIP712_VERIFYING_CONTRACT"


class AuthorizationError(RuntimeError):
    """Raised for any authorization failure.  Fail closed, always."""


# --- address hygiene ---------------------------------------------------------

def _norm_addr(addr: str) -> str:
    """Lowercase hex with 0x prefix; rejects malformed input."""
    a = addr.strip().lower()
    if not (a.startswith("0x") and len(a) == 42):
        raise AuthorizationError(f"malformed address: {addr!r}")
    try:
        int(a[2:], 16)
    except ValueError:
        raise AuthorizationError(f"malformed address: {addr!r}")
    return a


# --- the record --------------------------------------------------------------

#: EIP-712 type tables for the SEAL authorization record.  The struct
#: mirrors the record's thirteen canonical fields one-for-one, so the
#: typed data a wallet displays is exactly the record being authorized.
_EIP712_DOMAIN_TYPES = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]

FEE_AUTHORIZATION_PRIMARY_TYPE = "FeeAuthorization"

_FEE_AUTHORIZATION_TYPES = [
    {"name": "capability", "type": "string"},
    {"name": "chainIds", "type": "uint256[]"},
    {"name": "tokenInAllowlist", "type": "address[]"},
    {"name": "tokenOutAllowlist", "type": "address[]"},
    {"name": "treasury", "type": "address"},
    {"name": "maxWeiPerRun", "type": "uint256"},
    {"name": "maxSlippageBps", "type": "uint256"},
    {"name": "notBefore", "type": "uint256"},
    {"name": "expiresAt", "type": "uint256"},
    {"name": "nonce", "type": "string"},
    {"name": "approvers", "type": "address[]"},
    {"name": "quorum", "type": "uint256"},
    {"name": "receiptOwner", "type": "address"},
]


def resolve_verifying_contract(value: Optional[str] = None) -> str:
    """The EIP-712 verifyingContract in force: explicit value, else the
    SEAL_EIP712_VERIFYING_CONTRACT environment override, else the zero
    address (offchain-local verification)."""
    raw = value or os.environ.get(ENV_EIP712_VERIFYING_CONTRACT, "").strip()
    if not raw:
        return ZERO_ADDRESS
    return _norm_addr(raw)


@dataclass(frozen=True)
class AuthorizationRecord:
    """One owner decision authorizing fee-conversion runs within a scope.

    All addresses are normalized to lowercase hex on construction.
    ``nonce`` must be unique per record (replay protection across runs).
    ``receipt_owner`` names the canonical owner of conversion receipts
    (the entity whose books the receipts belong to, e.g. the treasury
    operator) — it does not move funds, it labels accountability.
    """

    capability: str
    chain_ids: Tuple[int, ...]
    token_in_allowlist: Tuple[str, ...]
    token_out_allowlist: Tuple[str, ...]
    treasury: str
    max_wei_per_run: int
    max_slippage_bps: int
    not_before: int
    expires_at: int
    nonce: str
    approvers: Tuple[str, ...]
    quorum: int
    receipt_owner: str

    def __post_init__(self) -> None:
        # Normalize addresses; keep everything else byte-identical so the
        # canonical hash is stable regardless of input casing.
        object.__setattr__(self, "treasury", _norm_addr(self.treasury))
        object.__setattr__(self, "receipt_owner", _norm_addr(self.receipt_owner))
        object.__setattr__(
            self, "token_in_allowlist",
            tuple(_norm_addr(a) for a in self.token_in_allowlist))
        object.__setattr__(
            self, "token_out_allowlist",
            tuple(_norm_addr(a) for a in self.token_out_allowlist))
        object.__setattr__(
            self, "approvers", tuple(_norm_addr(a) for a in self.approvers))
        if self.quorum < 1:
            raise AuthorizationError("quorum must be >= 1")
        if self.quorum > len(self.approvers):
            raise AuthorizationError("quorum exceeds approver count")
        if self.expires_at <= self.not_before:
            raise AuthorizationError("expires_at must be after not_before")
        if self.max_wei_per_run <= 0:
            raise AuthorizationError("max_wei_per_run must be positive")
        if not (0 <= self.max_slippage_bps <= 10_000):
            raise AuthorizationError("max_slippage_bps out of range")
        if not self.nonce:
            raise AuthorizationError("nonce is required")

    def canonical_dict(self) -> Dict[str, Any]:
        return {
            "approvers": list(self.approvers),
            "capability": self.capability,
            "chain_ids": list(self.chain_ids),
            "expires_at": self.expires_at,
            "max_slippage_bps": self.max_slippage_bps,
            "max_wei_per_run": self.max_wei_per_run,
            "nonce": self.nonce,
            "not_before": self.not_before,
            "quorum": self.quorum,
            "receipt_owner": self.receipt_owner,
            "token_in_allowlist": list(self.token_in_allowlist),
            "token_out_allowlist": list(self.token_out_allowlist),
            "treasury": self.treasury,
        }

    def canonical_bytes(self) -> bytes:
        return json.dumps(
            self.canonical_dict(), sort_keys=True,
            separators=(",", ":")).encode("utf-8")

    def auth_hash(self) -> bytes:
        """Domain-separated hash that approvers sign."""
        return keccak(AUTH_DOMAIN + b"\n" + self.canonical_bytes())

    def auth_hash_hex(self) -> str:
        return "0x" + self.auth_hash().hex()

    def record_id(self) -> str:
        """Scheme-independent identity of this record: keccak256 of the
        canonical record bytes.  The consumed-nonce / revocation
        registry (sincor2.onchain.seal_registry) keys on this, so a
        record keeps one identity across signature schemes."""
        return "0x" + keccak(self.canonical_bytes()).hex()

    def eip712_typed_data(self, chain_id: int,
                          verifying_contract: Optional[str] = None
                          ) -> Dict[str, Any]:
        """The full EIP-712 typed-data envelope for this record under
        the SEAL domain for ``chain_id``.  This is the document a
        wallet renders for the approver to sign."""
        from eth_utils import to_checksum_address

        vc = resolve_verifying_contract(verifying_contract)
        return {
            "types": {
                "EIP712Domain": list(_EIP712_DOMAIN_TYPES),
                FEE_AUTHORIZATION_PRIMARY_TYPE: list(
                    _FEE_AUTHORIZATION_TYPES),
            },
            "primaryType": FEE_AUTHORIZATION_PRIMARY_TYPE,
            "domain": {
                "name": SEAL_EIP712_DOMAIN_NAME,
                "version": SEAL_EIP712_DOMAIN_VERSION,
                "chainId": int(chain_id),
                "verifyingContract": to_checksum_address(vc),
            },
            "message": {
                "capability": self.capability,
                "chainIds": [int(c) for c in self.chain_ids],
                "tokenInAllowlist": [
                    to_checksum_address(a) for a in self.token_in_allowlist],
                "tokenOutAllowlist": [
                    to_checksum_address(a) for a in self.token_out_allowlist],
                "treasury": to_checksum_address(self.treasury),
                "maxWeiPerRun": int(self.max_wei_per_run),
                "maxSlippageBps": int(self.max_slippage_bps),
                "notBefore": int(self.not_before),
                "expiresAt": int(self.expires_at),
                "nonce": self.nonce,
                "approvers": [
                    to_checksum_address(a) for a in self.approvers],
                "quorum": int(self.quorum),
                "receiptOwner": to_checksum_address(self.receipt_owner),
            },
        }

    def eip712_digest(self, chain_id: int,
                      verifying_contract: Optional[str] = None) -> bytes:
        """The EIP-712 signing digest: keccak256(0x1901 || domain
        separator || struct hash) for ``chain_id``'s domain."""
        from eth_account.messages import encode_typed_data

        envelope = self.eip712_typed_data(chain_id, verifying_contract)
        msg = encode_typed_data(full_message=envelope)
        return keccak(b"\x19" + bytes(msg.version) + bytes(msg.header)
                      + bytes(msg.body))

    def eip712_digest_hex(self, chain_id: int,
                          verifying_contract: Optional[str] = None) -> str:
        return "0x" + self.eip712_digest(chain_id, verifying_contract).hex()


# --- verification (pure) -----------------------------------------------------

#: EIP-1271 checker protocol: (approver_address, eip712_digest,
#: signature_bytes) -> True iff the approver contract's
#: isValidSignature(digest, signature) returned the magic value.
#: Injected by callers that have chain access; see
#: sincor2.onchain.seal_eip1271 for the RPC-backed implementation.
IsValidSignatureChecker = Any  # Callable[[str, bytes, bytes], bool]


def _parse_signature(signature: str) -> bytes:
    """Hex-decode a signature string.  Any non-empty byte length is
    syntactically acceptable at this layer: ECDSA signatures are 65
    bytes, but an EIP-1271 contract signature is arbitrary bytes whose
    validity only the approver contract can judge."""
    if not isinstance(signature, str):
        raise AuthorizationError("signature must be a hex string")
    sig = signature.strip()
    if sig.startswith("0x"):
        sig = sig[2:]
    try:
        sig_bytes = bytes.fromhex(sig)
    except ValueError:
        raise AuthorizationError("signature is not hex")
    if not sig_bytes:
        raise AuthorizationError("signature is empty")
    return sig_bytes


def _recover_signer(auth_hash: bytes, signature: str) -> str:
    """Recover the EIP-191 personal_sign signer of auth_hash.

    LEGACY scheme primitive — used only by the fenced EIP-191 path.
    """
    from eth_account import Account
    from eth_account.messages import encode_defunct

    sig_bytes = _parse_signature(signature)
    if len(sig_bytes) != 65:
        raise AuthorizationError(
            f"signature must be 65 bytes, got {len(sig_bytes)}")
    try:
        msg = encode_defunct(hexstr="0x" + auth_hash.hex())
        signer = Account.recover_message(msg, signature=sig_bytes)
    except Exception as exc:
        raise AuthorizationError(f"signature recovery failed: {exc}")
    return signer.lower()


def _recover_signer_eip712(record: AuthorizationRecord, chain_id: int,
                           verifying_contract: Optional[str],
                           sig_bytes: bytes) -> Optional[str]:
    """ECDSA-recover the signer of the record's EIP-712 typed data
    under ``chain_id``'s domain.  Returns None (never raises) when the
    signature does not recover — a non-recovering signature may still
    be a valid EIP-1271 contract signature."""
    from eth_account import Account
    from eth_account.messages import encode_typed_data

    if len(sig_bytes) != 65:
        return None
    try:
        envelope = record.eip712_typed_data(chain_id, verifying_contract)
        signer = Account.recover_message(
            encode_typed_data(full_message=envelope), signature=sig_bytes)
    except Exception:
        return None
    return signer.lower()


def _candidate_chains(record: AuthorizationRecord,
                      eip712_chain_id: Optional[int]) -> Tuple[int, ...]:
    """Chains whose EIP-712 domains a signature may be attributed
    under: the explicitly named chain (which must sit inside the
    record's own scope), else every chain in the record's scope."""
    if eip712_chain_id is not None:
        if int(eip712_chain_id) not in record.chain_ids:
            raise AuthorizationError(
                f"signature domain chain {eip712_chain_id} is outside "
                f"the record's chain scope {list(record.chain_ids)}")
        return (int(eip712_chain_id),)
    return tuple(int(c) for c in record.chain_ids)


def attribute_signatures(record: AuthorizationRecord,
                         signatures: Sequence[str],
                         *,
                         scheme: str = SCHEME_EIP712,
                         eip712_chain_id: Optional[int] = None,
                         eip712_verifying_contract: Optional[str] = None,
                         is_valid_signature: IsValidSignatureChecker = None
                         ) -> Set[str]:
    """Attribute each signature to the approver it proves, under one
    scheme.  Returns the set of DISTINCT approver addresses proven.

    EIP-712 (canonical): ECDSA recovery over the typed-data digest,
    tried under every candidate chain's domain; signatures that do not
    recover to an approver are offered to the injected EIP-1271
    checker (when one is supplied) against each unattributed approver.
    EIP-191 (legacy): personal_sign recovery over the record hash;
    malformed signatures raise, exactly as the pre-migration verifier
    behaved.  Pure: no network, no keys — the EIP-1271 checker is the
    caller's injected effect.
    """
    if scheme == SCHEME_EIP191_LEGACY:
        auth_hash = record.auth_hash()
        seen: Set[str] = set()
        for sig in signatures:
            signer = _recover_signer(auth_hash, sig)
            if signer in record.approvers:
                seen.add(signer)
        return seen
    if scheme != SCHEME_EIP712:
        raise AuthorizationError(f"unknown signature scheme {scheme!r}")

    chains = _candidate_chains(record, eip712_chain_id)
    vc = resolve_verifying_contract(eip712_verifying_contract)
    seen = set()
    unattributed: List[bytes] = []
    for sig in signatures:
        sig_bytes = _parse_signature(sig)
        signer = None
        for chain_id in chains:
            signer = _recover_signer_eip712(record, chain_id, vc, sig_bytes)
            if signer is not None and signer in record.approvers:
                break
            signer = None
        if signer is not None:
            seen.add(signer)
        else:
            unattributed.append(sig_bytes)

    if is_valid_signature is not None:
        for sig_bytes in unattributed:
            for approver in record.approvers:
                if approver in seen:
                    continue
                attributed = False
                for chain_id in chains:
                    digest = record.eip712_digest(chain_id, vc)
                    try:
                        ok = bool(is_valid_signature(
                            approver, digest, sig_bytes))
                    except Exception:
                        ok = False  # a failing checker attributes nobody
                    if ok:
                        seen.add(approver)
                        attributed = True
                        break
                if attributed:
                    break
    return seen


def verify_authorization(record: AuthorizationRecord,
                         signatures: Sequence[str],
                         now: Optional[int] = None,
                         *,
                         scheme: str = SCHEME_EIP712,
                         eip712_chain_id: Optional[int] = None,
                         eip712_verifying_contract: Optional[str] = None,
                         is_valid_signature: IsValidSignatureChecker = None
                         ) -> AuthorizationRecord:
    """Verify a record + approver signatures.  Returns the record on success.

    Checks, in order: capability, time window, quorum of DISTINCT approver
    signatures.  Raises AuthorizationError on the first failure.  Pure:
    no network, no keys (an EIP-1271 checker, when supplied, is the
    caller's own injected effect).

    ``scheme`` defaults to the canonical EIP-712 typed-data scheme.
    ``scheme="eip191"`` selects the LEGACY pre-migration scheme and is
    an explicit opt-in only — see the module docstring for the fence.
    """
    now = int(now if now is not None else time.time())

    if record.capability != FEE_CONVERSION_CAPABILITY:
        raise AuthorizationError(
            f"capability {record.capability!r} != {FEE_CONVERSION_CAPABILITY!r}")
    if now < record.not_before:
        raise AuthorizationError(
            f"authorization not yet valid (not_before={record.not_before})")
    if now >= record.expires_at:
        raise AuthorizationError(
            f"authorization expired (expires_at={record.expires_at})")

    seen = attribute_signatures(
        record, signatures, scheme=scheme,
        eip712_chain_id=eip712_chain_id,
        eip712_verifying_contract=eip712_verifying_contract,
        is_valid_signature=is_valid_signature)
    if len(seen) < record.quorum:
        raise AuthorizationError(
            f"quorum not met: {len(seen)} distinct approver signatures, "
            f"need {record.quorum}")

    if scheme == SCHEME_EIP191_LEGACY:
        logger.warning(
            "authorization %s verified under LEGACY EIP-191 scheme",
            record.auth_hash_hex()[:18])
    logger.info("authorization %s verified: %d/%d approvers (scheme=%s)",
                record.auth_hash_hex()[:18], len(seen), record.quorum,
                scheme)
    return record


def legacy_eip191_allowed() -> bool:
    """True iff the environment explicitly opens the legacy EIP-191
    endpoint fallback (SEAL_ALLOW_LEGACY_EIP191=1/true/yes)."""
    return os.environ.get(ENV_ALLOW_LEGACY_EIP191, "").strip().lower() in (
        "1", "true", "yes")


def verify_with_policy(record: AuthorizationRecord,
                       signatures: Sequence[str],
                       now: Optional[int] = None,
                       *,
                       eip712_chain_id: Optional[int] = None,
                       eip712_verifying_contract: Optional[str] = None,
                       is_valid_signature: IsValidSignatureChecker = None
                       ) -> Tuple[AuthorizationRecord, str]:
    """Endpoint verification policy.  Returns (record, scheme_used).

    EIP-712 is tried first and is the only scheme in the default
    configuration.  The legacy EIP-191 path is attempted ONLY when
    EIP-712 verification fails AND the SEAL_ALLOW_LEGACY_EIP191
    environment flag explicitly opens it; a legacy success is logged
    at WARNING and the caller is told the scheme that actually
    verified, so the fenced path can never pass silently.
    """
    try:
        verify_authorization(
            record, signatures, now=now, scheme=SCHEME_EIP712,
            eip712_chain_id=eip712_chain_id,
            eip712_verifying_contract=eip712_verifying_contract,
            is_valid_signature=is_valid_signature)
        return record, SCHEME_EIP712
    except AuthorizationError:
        if not legacy_eip191_allowed():
            raise
    verify_authorization(record, signatures, now=now,
                         scheme=SCHEME_EIP191_LEGACY)
    logger.warning(
        "authorization %s verified via LEGACY EIP-191 policy fallback "
        "(SEAL_ALLOW_LEGACY_EIP191 is set)", record.auth_hash_hex()[:18])
    return record, SCHEME_EIP191_LEGACY


def check_plan_scope(record: AuthorizationRecord, *,
                     chain_id: int,
                     token_in: str,
                     token_out: str,
                     treasury: str,
                     amount_wei: int,
                     slippage_bps: int) -> None:
    """Enforce that a concrete plan sits inside the authorized scope.

    Raises AuthorizationError on any violation.  Pure.
    """
    if chain_id not in record.chain_ids:
        raise AuthorizationError(
            f"chain {chain_id} not in authorized {list(record.chain_ids)}")
    if _norm_addr(token_in) not in record.token_in_allowlist:
        raise AuthorizationError(f"token_in {token_in} not allowlisted")
    if _norm_addr(token_out) not in record.token_out_allowlist:
        raise AuthorizationError(f"token_out {token_out} not allowlisted")
    if _norm_addr(treasury) != record.treasury:
        raise AuthorizationError(
            f"treasury {treasury} != authorized {record.treasury}")
    if amount_wei <= 0:
        raise AuthorizationError(
            f"amount {amount_wei} must be > 0")
    if amount_wei > record.max_wei_per_run:
        raise AuthorizationError(
            f"amount {amount_wei} exceeds max_wei_per_run "
            f"{record.max_wei_per_run}")
    if slippage_bps > record.max_slippage_bps:
        raise AuthorizationError(
            f"slippage {slippage_bps} bps exceeds max {record.max_slippage_bps}")
    logger.info("plan scope OK: chain=%d %s->%s amount=%d",
                chain_id, token_in, token_out, amount_wei)


# --- authorized dry-run (the full loop, no broadcast) -------------------------

def authorized_dry_run(executor: Any,
                       obligation_id: str,
                       record: AuthorizationRecord,
                       signatures: Sequence[str],
                       *,
                       target: Optional[str] = None,
                       manifest_dir: Optional[str] = None,
                       used_nonces: Set[str],
                       now: Optional[int] = None,
                       scheme: str = SCHEME_EIP712,
                       eip712_chain_id: Optional[int] = None,
                       eip712_verifying_contract: Optional[str] = None,
                       is_valid_signature: IsValidSignatureChecker = None,
                       registry: Any = None) -> Dict[str, Any]:
    """Run the full conversion loop under authorization — without broadcast.

    Steps: verify authorization -> plan (quote + unsigned txs) ->
    scope-check the concrete plan -> dry-run simulation of every step ->
    ledger marks the obligation AUTHORIZED -> manifest written.

    There is deliberately NO sign/broadcast parameter: this function cannot
    broadcast even if called wrong.  The returned manifest is the artifact a
    future founder-gated broadcast ceremony would consume.

    ``used_nonces`` is REQUIRED: nonce replay protection is mandatory, not
    opt-in.  Pass a durable journal (a set the caller persists across runs);
    reuse of a nonce raises AuthorizationError and the run is recorded as
    AUTHORIZED only after the nonce is journaled.

    ``registry`` (a sincor2.onchain.seal_registry.SealRegistry) is the
    durable server-side enforcement of the same rule: when supplied,
    the record is consumed atomically in the registry after the plan
    simulates clean and before the obligation is marked AUTHORIZED —
    a record the registry shows consumed or revoked authorizes
    nothing, however good its signatures are, and the consumption
    survives process restarts (the in-memory ``used_nonces`` set does
    not).  ``scheme`` selects the signature scheme verified (default
    the canonical EIP-712; "eip191" is the fenced legacy opt-in).

    ``now`` defaults to the wall clock for tests/dry-runs only.  Production
    callers MUST pass a trusted clock value for ``now``: the authorization
    time window (not_before / expires_at) is enforced against it, and a
    skewed or attacker-controlled clock would widen or bypass the window.

    Raises AuthorizationError (auth/scope/nonce) or ExecutorError
    (planning/simulation) — both fail closed, nothing is broadcast.
    """
    now = int(now if now is not None else time.time())

    # 1. Authorization first: nothing else happens without it.
    verify_authorization(
        record, signatures, now=now, scheme=scheme,
        eip712_chain_id=eip712_chain_id,
        eip712_verifying_contract=eip712_verifying_contract,
        is_valid_signature=is_valid_signature)

    # 2. Replay protection across runs: the record's own contract requires
    #    the nonce to be unique per record; reuse fails closed.
    if record.nonce in used_nonces:
        raise AuthorizationError(
            f"authorization nonce {record.nonce!r} already used")
    # 3. Plan: quote (read-only) + unsigned txs.  No broadcast.
    plan = executor.plan(obligation_id, target=target)
    quote = plan["quote"]

    # 4. Scope-check the CONCRETE plan values, not the request.
    #    Token symbols from the quote resolve through config.token_address(),
    #    which falls back to TOKEN_ADDRESSES when token_addresses is None
    #    (the Base-mainnet default).  A raw dict lookup here would leak the
    #    bare symbol ("WETH") into _norm_addr and fail closed incorrectly.
    check_plan_scope(
        record,
        chain_id=executor.config.chain_id,
        token_in=executor.config.token_address(quote["token_in"]),
        token_out=executor.config.token_address(quote["token_out"]),
        treasury=executor.config.treasury,
        amount_wei=int(quote["amount_in_wei"]),
        slippage_bps=int(quote["slippage_bps"]),
    )

    # 5. Dry-run simulation of every step (eth_call from the forwarder).
    #    execute_plan(dry_run=True) never touches a signer and never marks
    #    the obligation executed — it only simulates.
    sim = executor.execute_plan(plan, _no_signer, _no_receipt, dry_run=True)

    # 5b. Durable single-use consumption: with a registry wired, the
    #     record is spent HERE — atomically, under the registry's lock,
    #     after every check and the simulation have passed and before
    #     anything is marked authorized.  A consumed or revoked record
    #     raises and the run authorizes nothing.
    registry_entry = None
    if registry is not None:
        registry_entry = registry.consume(
            record, actor=f"authorized_dry_run:{obligation_id}")

    # 6. Ledger: authorized, not executed.  The manifest is the receipt.
    manifest = {
        "kind": "fee-conversion-authorized-manifest",
        "version": 1,
        "authorization_hash": record.auth_hash_hex(),
        "record_id": record.record_id(),
        "signature_scheme": scheme,
        "registry_consumption": registry_entry,
        "authorization": record.canonical_dict(),
        "obligation_id": obligation_id,
        "chain_id": executor.config.chain_id,
        "quote": quote,
        "unsigned_txs": plan["txs"],
        "simulation": sim,
        "forwarder": plan["forwarder"],
        "treasury": plan["treasury"],
        "broadcast": False,
        "broadcast_note": ("authorized but NOT broadcast: broadcasting is a "
                           "separate founder-gated ceremony"),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
    }
    manifest_path = None
    if manifest_dir:
        os.makedirs(manifest_dir, exist_ok=True)
        manifest_path = os.path.join(
            manifest_dir, f"authorized-{obligation_id}.json")
        tmp = manifest_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)
        os.replace(tmp, manifest_path)
        manifest["manifest_path"] = manifest_path

    executor.ledger.transition(
        obligation_id, STATUS_AUTHORIZED,
        {"authorization_hash": record.auth_hash_hex(),
         "manifest_path": manifest_path})

    used_nonces.add(record.nonce)

    logger.info("obligation %s authorized (not broadcast); manifest=%s",
                obligation_id, manifest_path)
    return manifest


def _no_signer(unsigned: Mapping[str, Any], kind: str) -> str:
    raise AuthorizationError(
        "authorized_dry_run never signs: no broadcast path exists here")


def _no_receipt(tx_hash: str) -> Mapping[str, Any]:
    raise AuthorizationError(
        "authorized_dry_run never waits on receipts: nothing was broadcast")


# --- synthetic fixtures (tests / dry-runs only) ------------------------------
# NOTE: synthetic_approvers lives in tests/pytest/fee_auth_test_helpers.py,
# not here: deterministic key generation does not belong in a production
# security module.  sign_record/demo_record stay: they are the record-signing
# machinery exercised by tests and dry-runs.

def sign_record(record: AuthorizationRecord, account: Any,
                *,
                chain_id: Optional[int] = None,
                verifying_contract: Optional[str] = None) -> str:
    """EIP-712 typed-data signature of the record.  Tests/dry-runs only.

    Signs the record's typed data under the SEAL domain for
    ``chain_id`` (default: the first chain in the record's scope —
    verification attributes a signature under any in-scope chain's
    domain).  Production signing goes through the seal keystore
    (sincor2.onchain.seal_keystore), never through a raw account
    handled by application code.
    """
    from eth_account.messages import encode_typed_data

    envelope = record.eip712_typed_data(
        int(chain_id) if chain_id is not None else int(record.chain_ids[0]),
        verifying_contract)
    signed = account.sign_message(encode_typed_data(full_message=envelope))
    return "0x" + signed.signature.hex()


def sign_record_eip191_legacy(record: AuthorizationRecord,
                              account: Any) -> str:
    """LEGACY EIP-191 personal_sign of the record hash.

    Pre-migration signing, kept only so the fenced legacy verification
    path (scheme="eip191") can be exercised and audited.  New records
    are signed with sign_record (EIP-712).  Tests/dry-runs only.
    """
    from eth_account.messages import encode_defunct

    msg = encode_defunct(hexstr="0x" + record.auth_hash().hex())
    return "0x" + account.sign_message(msg).signature.hex()


def demo_record(*,
                chain_id: int,
                token_in: str,
                token_out: str,
                treasury: str,
                approvers: Sequence[Any],
                quorum: int = 2,
                max_wei_per_run: int = 10**21,
                max_slippage_bps: int = 200,
                ttl_secs: int = 3600,
                nonce: str = "demo-nonce-1",
                receipt_owner: Optional[str] = None,
                now: Optional[int] = None) -> AuthorizationRecord:
    """Build a synthetic authorization record.  Tests/dry-runs only."""
    now = int(now if now is not None else time.time())
    addrs = [a.address for a in approvers]
    return AuthorizationRecord(
        capability=FEE_CONVERSION_CAPABILITY,
        chain_ids=(chain_id,),
        token_in_allowlist=(_norm_addr(token_in),),
        token_out_allowlist=(_norm_addr(token_out),),
        treasury=_norm_addr(treasury),
        max_wei_per_run=max_wei_per_run,
        max_slippage_bps=max_slippage_bps,
        not_before=now - 60,
        expires_at=now + ttl_secs,
        nonce=nonce,
        approvers=tuple(addrs),
        quorum=quorum,
        receipt_owner=_norm_addr(receipt_owner or addrs[0]),
    )
