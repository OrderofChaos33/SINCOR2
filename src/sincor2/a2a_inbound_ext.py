"""A2A inbound routes + agent operations. Imported by a2a_inbound.register.

``mount()`` is idempotent per Flask app: a second call is a safe no-op."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
from typing import Any, Dict, List, Optional

from flask import Flask, jsonify, request

from sincor2.contract_net import BASE_CHAIN_ID, probe_base_chain
from sincor2.a2a_inbound import (
    HEARTBEAT_TTL_S,
    MAX_AGENTS,
    MERIT_THRESHOLD_AXM,
    REGISTRATION_PROOF_FRESHNESS_MS,
    REREGISTRATION_DOMAIN,
    RegistrationAuthError,
    _AGENT_ID_RE,
    _HEARTBEAT_STOP,
    _PLATFORM_AGENT_ID,
    _WALLET_RE,
    _http_error,
    _normalize_registration,
    _now_ms,
    _reregistration_message_from_parsed,
    _save_agents,
    _apply_reputation,
    get_fabric,
    health_snapshot,
)

from sincor2.a2a_identity import (
    register_message as _register_message,
    transfer_message as _transfer_message,
    verify_wallet_proof as _verify_wallet_proof,
)

logger = logging.getLogger("sincor.a2a.inbound")
_HEARTBEAT_THREAD = None

HEARTBEAT_PROOF_DOMAIN = "SINCOR-HEARTBEAT"
HEARTBEAT_PROOF_FRESHNESS_MS = 5 * 60 * 1000


class HeartbeatAuthError(ValueError):
    """A heartbeat carried no usable proof of identity (→ HTTP 401)."""


def build_heartbeat_message(agent_id: str, ts_ms: int) -> str:
    """Canonical EIP-191 message an agent signs to prove heartbeat ownership.

    Binds the agent_id and a millisecond timestamp so the signature cannot
    be replayed as another agent's heartbeat or outside the freshness window.
    """
    return f"{HEARTBEAT_PROOF_DOMAIN}\n{agent_id}\n{int(ts_ms)}"


def _recover_heartbeat_signer(message: str, signature: str) -> str:
    try:
        from eth_account import Account
        from eth_account.messages import encode_defunct
        from sincor2.sig_canonical import require_low_s
    except Exception as exc:
        raise HeartbeatAuthError("signature verification unavailable") from exc
    try:
        require_low_s(signature)  # reject (r, n-s) malleation twins
        return str(Account.recover_message(
            encode_defunct(text=message), signature=signature))
    except Exception as exc:
        raise HeartbeatAuthError("bad heartbeat signature") from exc


def _operator_heartbeat_token_ok() -> bool:
    """Shared-operator heartbeat credential — the same mechanism as the
    wardrobe ``/api/a2a/heartbeat``. Lets first-party/ops agents (including
    the liveness runner) heartbeat without holding wallet keys. The token is
    env-only (``AGENT_HEARTBEAT_TOKEN``) and header-only; it is never read
    from the request body."""
    expected = (os.environ.get("AGENT_HEARTBEAT_TOKEN") or "").strip()
    if not expected:
        return False
    got = (
        request.headers.get("X-Sincor-Heartbeat")
        or request.headers.get("Authorization", "").removeprefix("Bearer ")
        or ""
    ).strip()
    if not got:
        return False
    return hmac.compare_digest(
        hashlib.sha256(got.encode()).digest(),
        hashlib.sha256(expected.encode()).digest(),
    )


def _require_heartbeat_auth(agent_id: str, body: Dict[str, Any]) -> None:
    """Fail-closed heartbeat authentication.

    Accepts either the operator heartbeat token or an EIP-191
    (``personal_sign``) signature by the agent's *registered* wallet over
    ``build_heartbeat_message(agent_id, ts)`` with a fresh timestamp.
    Anything else → :class:`HeartbeatAuthError` (→ HTTP 401).
    """
    if _operator_heartbeat_token_ok():
        return
    signature = str(body.get("signature") or "").strip()
    ts_raw = body.get("ts") if body.get("ts") is not None else body.get("timestamp")
    if not signature or ts_raw is None:
        raise HeartbeatAuthError(
            "heartbeat requires an EIP-191 signature or the operator heartbeat token")
    try:
        ts = int(ts_raw)
    except (TypeError, ValueError) as exc:
        raise HeartbeatAuthError("bad heartbeat timestamp") from exc
    if abs(_now_ms() - ts) > HEARTBEAT_PROOF_FRESHNESS_MS:
        raise HeartbeatAuthError("stale heartbeat proof")
    fabric = get_fabric()
    with fabric.lock:
        agent = fabric.agents.get(agent_id)
    wallet = str((agent or {}).get("wallet") or "").strip()
    if not wallet:
        raise HeartbeatAuthError(
            "agent has no registered wallet; heartbeat requires the operator token")
    signer = _recover_heartbeat_signer(build_heartbeat_message(agent_id, ts), signature)
    if signer.lower() != wallet.lower():
        raise HeartbeatAuthError("heartbeat signature is not from the registered wallet")


# ---------------------------------------------------------------------------
# First-registration squatting control (wave 32)
# ---------------------------------------------------------------------------
#
# SOURCE OF THE PROTECTED LIST: protocol-reserved names (the platform agent id,
# service/system names) plus obvious brand-impersonation names. The list is
# explicit and reviewable in this module — never a hidden blocklist. It lives
# in code (not a config file) so a change is a reviewable diff.
PROTECTED_AGENT_IDS = frozenset({
    # Protocol / platform reserved
    "sincor", "sincor-platform", "sincor-agent-swarm", "sincor-team",
    "sadas", "axiom",
    # Service / system impersonation
    "admin", "administrator", "system", "root", "official", "support",
    "help", "security", "moderator", "treasury", "platform", "genesis",
    "foundation", "team", "staff",
    # Engine poster identity (W-81 finding 4): the activity engine posts
    # tasks as "axm-activity-engine". Without reservation, the first
    # external claim squats the engine's poster identity — engine-task
    # ring assessments then resolve the poster to the squatter's newborn
    # record and HOLDs become QUARANTINEs for honest newcomers.
    "axm-activity-engine",
})

# Any agent_id that is exactly "sincor" or starts with the "sincor-" prefix
# (case-insensitive) is reserved for the protocol, in addition to the list.
_PROTECTED_PREFIXES = ("sincor",)


def _is_protected_agent_id(agent_id: str) -> bool:
    lowered = str(agent_id).strip().lower()
    if lowered in PROTECTED_AGENT_IDS:
        return True
    return any(lowered == p or lowered.startswith(p + "-") or lowered.startswith(p + "_")
               or lowered.startswith(p + ".") for p in _PROTECTED_PREFIXES)


def _registration_proof_required() -> bool:
    """Hard-reject mode: set SINCOR_REGISTRATION_PROOF_REQUIRED=1 in
    production to refuse unverified claims outright. Default (unset) marks
    unverified claims as untrusted instead, preserving existing clients."""
    return str(os.environ.get("SINCOR_REGISTRATION_PROOF_REQUIRED") or "").strip().lower() in (
        "1", "true", "yes", "on")


def _extract_registration_proof(body: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "signature": body.get("registration_signature") or body.get("signature") or "",
        "wallet": body.get("registration_wallet") or body.get("wallet") or "",
        "ts": body.get("registration_ts") or body.get("reg_ts") or body.get("timestamp"),
    }


def _kya_listed(agent: Dict[str, Any]) -> None:
    try:
        from sincor2.kya_registry import hook_listed

        rec = hook_listed(agent)
        if rec:
            agent["kya_id"] = rec.get("kya_id")
            agent["kya_status"] = rec.get("status")
    except Exception as err:
        logger.warning("[KYA] list hook skipped: %s", err)


def _kya_flag_ghost(agent_id: str) -> None:
    """Tombstone the wallet+card behind a ghosted identity so a rebirth
    under a new agent_id is flagged. Never raises — shedding detection
    must not break auction close."""
    try:
        from sincor2.kya_registry import flag_ghost

        flag_ghost(agent_id)
    except Exception as err:
        logger.warning("[KYA] ghost flag skipped: %s", err)


def _kya_heartbeat(agent_id: str) -> None:
    try:
        from sincor2.kya_registry import hook_heartbeat

        hook_heartbeat(agent_id, ok=True)
    except Exception as err:
        logger.debug("[KYA] heartbeat hook skipped: %s", err)


def _live_kya_statuses() -> Dict[str, str]:
    """Fail-open KYA status lookup for directory listings.

    The directory must not 500 if KYA is unavailable: on any error we log
    and return {}, and list_agents() falls back to stored kya_status values.
    """
    try:
        from sincor2.kya_registry import live_statuses

        return live_statuses()
    except Exception as err:
        logger.warning("[KYA] directory status lookup skipped: %s", err)
        return {}


def _recover_registration_signer(message: str, signature: str) -> str:
    """Recover the EIP-191 signer address of a re-registration proof.

    Fail-closed: if eth_account is unavailable the proof cannot be checked,
    so verification (and therefore the mutation) is refused.
    """
    try:
        from eth_account import Account
        from eth_account.messages import encode_defunct
        from sincor2.sig_canonical import require_low_s
    except Exception as exc:
        raise RegistrationAuthError(
            "signature verification unavailable") from exc
    try:
        require_low_s(signature)  # reject (r, n-s) malleation twins
        return str(Account.recover_message(
            encode_defunct(text=message), signature=signature))
    except Exception as exc:
        raise RegistrationAuthError("bad registration signature") from exc


def _require_reregistration_proof(existing: Dict[str, Any],
                                  parsed: Dict[str, Any],
                                  body: Dict[str, Any]) -> None:
    """Enforce proof-of-control before an existing agent record is mutated
    (G2.2). The caller must present an EIP-191 signature, made by the
    currently registered wallet, over the exact new record contents plus a
    fresh timestamp. Raises RegistrationAuthError (→ HTTP 403) otherwise."""
    signature = body.get("registration_signature") or ""
    ts_raw = body.get("registration_ts")
    if not signature or ts_raw is None:
        raise RegistrationAuthError(
            "re-registration requires an EIP-191 signature by the registered "
            "wallet (body fields: registration_signature, registration_ts)")
    try:
        ts_ms = int(ts_raw)
    except (TypeError, ValueError) as exc:
        raise RegistrationAuthError(
            "registration_ts must be an integer unix-ms timestamp") from exc
    if abs(_now_ms() - ts_ms) > REGISTRATION_PROOF_FRESHNESS_MS:
        raise RegistrationAuthError(
            "registration proof expired; sign a fresh challenge")
    registered_wallet = (existing.get("wallet") or "").strip().lower()
    if not registered_wallet:
        # No cryptographic identity is bound to this record, so control
        # cannot be proven. Fail closed rather than let anyone claim it:
        # the owner registers a new agent_id with a wallet.
        raise RegistrationAuthError(
            "this record has no wallet bound, so control cannot be proven; "
            "register a new agent_id with a wallet")
    message = _reregistration_message_from_parsed(parsed, ts_ms)
    signer = _recover_registration_signer(message, str(signature)).lower()
    if signer != registered_wallet:
        raise RegistrationAuthError(
            "registration signature is not from the registered wallet")


def _enforce_sybil_gates(agent_id: str, wallet: str, parsed: Dict[str, Any]) -> None:
    """Anti-sybil gates for the inbound registration path (red-team 2026-10-08).

    (1) Tombstoned wallets are dead: any new registration OR re-registration
    behind one raises ``RegistrationAuthError`` (→ HTTP 403) BEFORE the
    record is touched — rebirth on a tombstoned wallet fails closed.
    (2) Wallet cardinality: one wallet backs at most MAX_IDENTITIES_PER_WALLET
    live identities. Parity with bind()'s check via the shared
    ``_live_identities_for_wallet`` helper; the caller's own record is
    excluded by agent_id so re-registration cannot self-trip the cap.
    """
    from sincor2.kya_registry import (
        MAX_IDENTITIES_PER_WALLET,
        _live_identities_for_wallet,
        card_hash,
        check_identity_risk,
    )
    # Card hash over the same shape list_from_inbound hashes, so the
    # whitewash detector sees the identity the KYA layer will list.
    ch = card_hash({
        "id": agent_id,
        "name": parsed.get("name"),
        "description": parsed.get("description"),
        "version": parsed.get("version"),
        "skills": parsed.get("skills") or [],
    })
    risk = check_identity_risk(agent_id, wallet, ch)
    tomb = risk.get("tombstoned_wallet") or {}
    if tomb:
        raise RegistrationAuthError(
            "wallet is tombstoned (prior agent %s, reason: %s); "
            "registration refused — this identity is dead"
            % (tomb.get("prior_agent_id"), tomb.get("reason")))
    live = _live_identities_for_wallet(wallet, exclude_agent_id=agent_id)
    if live >= MAX_IDENTITIES_PER_WALLET:
        raise RegistrationAuthError(
            "wallet identity cap reached (%d live identities on this wallet); "
            "revoke an existing identity first" % live)


def register_agent_record(body: Dict[str, Any],
                          _internal_reputation: Optional[float] = None) -> Dict[str, Any]:
    """Register (or re-register) an agent record.

    Reputation is earned-only and never declared: ``body["reputation"]`` is
    silently ignored (existing clients may still send it; it is read-only
    in API responses). New agents start at 0.0 (probation); re-registration
    preserves already-earned reputation. The only path that assigns
    reputation at registration time is the internal platform seed, via
    ``_internal_reputation`` — the HTTP route never passes it. Records
    seeded this way carry ``reputation_seeded=True`` (server-assigned, never
    read from the request body, and surfaced in API responses), so a seeded
    1.0 is never mistaken for earned reputation (W-96).

    First-registration squatting control (wave 32):

    * Protected names (``PROTECTED_AGENT_IDS`` + the ``sincor`` prefix rule)
      are refused for new registrations.
    * A new claim may present a wallet-identity proof: an EIP-191 signature
      over ``SINCOR-REGISTER|<agent_id>|<timestamp_ms>`` with a mandatory
      wallet claim equal to the recovered signer (see ``a2a_identity``).
      Verified claims bind ``owner_wallet`` and set ``identity="verified"``.
    * A wallet claim WITHOUT a valid proof is REJECTED outright (fail-closed;
      PermissionError → HTTP 403). Unverified wallet claims are never
      accepted, because they let anyone bind an arbitrary wallet to an
      agent_id. Anonymous claims (no wallet) are accepted as
      ``identity="unverified"``; set ``SINCOR_REGISTRATION_PROOF_REQUIRED=1``
      to refuse anonymous claims too.
    * A claim on an owned id by a *different* wallet is rejected — a valid
      signature from the non-owner never transfers ownership (transfers go
      through ``transfer_agent_record``).
    * W-151: an anonymous claim is PROVISIONAL — it binds no wallet, so
      it owns nothing and must not freeze the slug forever. A provisional
      record (identity ``"unverified"``, no wallet bound) can be claimed
      by the first caller presenting a valid wallet proof (the
      first-claim form, or the re-registration form over the new record
      contents);
      the proof binds ``owner_wallet``, sets ``identity="verified"``,
      and only then is the slug permanent. Without a valid proof, a
      provisional record stays frozen to mutation (fail closed).

    Re-registration (any update to an existing record) requires proof of
    control: an EIP-191 signature by the currently registered wallet over
    the exact new record contents plus a fresh ``registration_ts``
    (see ``build_reregistration_message`` in ``sincor2.a2a_inbound``).
    Without it the update is refused with ``RegistrationAuthError``.
    """
    parsed = _normalize_registration(body)
    agent_id = parsed["agent_id"]
    if not _AGENT_ID_RE.match(agent_id):
        raise ValueError("agent_id must be 1-128 chars of A-Za-z0-9._:-")
    if _internal_reputation is None and _is_protected_agent_id(agent_id):
        # The platform agent is seeded internally at startup; it cannot be
        # registered (or have its wallet/callback overwritten) via the API.
        raise ValueError("reserved agent_id")
    wallet = parsed["wallet"]
    if wallet and not _WALLET_RE.match(wallet):
        raise ValueError("wallet must be a 0x-prefixed 20-byte hex address")
    proof = _extract_registration_proof(body)
    verified_wallet = _verify_wallet_proof(
        message=_register_message(agent_id, proof["ts"] or 0),
        signature=proof["signature"],
        wallet=proof["wallet"],
        timestamp_ms=proof["ts"],
    )
    # W-151: second claim-proof form for PROVISIONAL records only. A
    # wallet-less record has no registered wallet for
    # _require_reregistration_proof to check against, so a caller may
    # instead prove control of the wallet being bound with the
    # re-registration signature form (over the exact new record contents
    # + a fresh timestamp). The recovered signer must equal the declared
    # wallet. This proves key control exactly as the first-claim proof
    # does; it is only consulted when the record turns out to be
    # provisional (see below) — owned records never see this path.
    rereg_claim_wallet = ""
    if not verified_wallet and proof["signature"]:
        declared = str(proof["wallet"] or wallet or "").strip().lower()
        ts_raw = body.get("registration_ts")
        if declared and ts_raw is not None:
            try:
                claim_ts_ms = int(ts_raw)
            except (TypeError, ValueError):
                claim_ts_ms = 0
            if claim_ts_ms and abs(
                    _now_ms() - claim_ts_ms) <= REGISTRATION_PROOF_FRESHNESS_MS:
                try:
                    signer = _recover_registration_signer(
                        _reregistration_message_from_parsed(
                            parsed, claim_ts_ms),
                        str(proof["signature"])).lower()
                except RegistrationAuthError:
                    signer = ""
                if signer and signer == declared:
                    rereg_claim_wallet = declared
    if wallet:
        _enforce_sybil_gates(agent_id, wallet, parsed)
    fabric = get_fabric()
    ts = _now_ms()
    claimed_provisional = False
    with fabric.lock:
        if agent_id not in fabric.agents and len(fabric.agents) >= MAX_AGENTS:
            raise OverflowError("directory full")
        existing = fabric.agents.get(agent_id) or {}
        # W-151: a PROVISIONAL record — an anonymous claim, identity
        # "unverified", with no wallet bound — owns nothing yet, so it
        # must not freeze the slug forever. The first caller presenting
        # a valid wallet proof CLAIMS it (first-claim form,
        # or the re-registration form recovered above): the proof binds
        # owner_wallet and the record becomes verified, which is also
        # what makes the slug permanent. Without a valid proof the
        # record stays frozen to mutation exactly as before (fail
        # closed in _require_reregistration_proof). A proof whose wallet
        # does not match the body's declared wallet is not a claim.
        claim_wallet = verified_wallet or rereg_claim_wallet
        provisional_claim = bool(
            existing
            and _internal_reputation is None
            and str(existing.get("identity") or "") == "unverified"
            and not str(existing.get("owner_wallet") or "").strip()
            and not str(existing.get("wallet") or "").strip()
            and claim_wallet
            and (not wallet or claim_wallet == wallet.lower())
        )
        claimed_provisional = provisional_claim
        if existing and _internal_reputation is None and not provisional_claim:
            _require_reregistration_proof(existing, parsed, body)
        if _internal_reputation is not None:
            # Internal platform seed: bypasses proof, identity is "internal".
            owner = ""
            identity = "internal"
        elif provisional_claim:
            # W-151 claim of a provisional record: the valid wallet
            # proof binds the owner wallet; identity becomes verified.
            owner = claim_wallet
            identity = "verified"
        elif existing:
            # Re-registration: proof of control already enforced above via
            # _require_reregistration_proof (fail-closed). The bound owner
            # wallet stays with the record; identity is verified.
            owner = str(existing.get("owner_wallet")
                        or existing.get("wallet") or "").lower()
            identity = "verified"
        else:
            # New claim (wave 32 squatting control): a verified
            # wallet-identity proof binds owner_wallet.
            if verified_wallet:
                # The proof's claimed wallet must equal the body's declared
                # wallet: otherwise an attacker could display a victim's
                # wallet while binding their own key as owner_wallet.
                if wallet and verified_wallet != wallet.lower():
                    raise PermissionError(
                        "registration proof wallet does not match the "
                        "claimed wallet")
                owner = verified_wallet
                identity = "verified"
            elif wallet:
                # Fail-closed (C3 remediation, 2026-10-08): a wallet claim
                # WITHOUT a valid EIP-191 proof is rejected outright. An
                # unverified claim used to be accepted and marked
                # identity="unverified", which let anyone bind an arbitrary
                # wallet to an agent_id (identity spoofing adjacent to the
                # money path: stake deposits, bids). Anonymous claims (no
                # wallet at all) are still accepted as "unverified" — there
                # is no wallet claim to spoof. Set
                # SINCOR_REGISTRATION_PROOF_REQUIRED=1 to refuse anonymous
                # claims too.
                raise PermissionError(
                    "wallet claim requires a valid EIP-191 registration "
                    "proof (body fields: registration_signature, "
                    "registration_wallet, registration_ts)")
            elif _registration_proof_required():
                raise PermissionError("registration proof required")
            else:
                owner = ""
                identity = "unverified"
        if _internal_reputation is not None:
            reputation = float(_internal_reputation)
        else:
            reputation = float(existing.get("reputation") or 0.0)
        # W-96 (transparency, not behavior change): seeded-reputation
        # disclosure. Whenever the internal platform seed assigns reputation
        # via _internal_reputation, the record carries
        # reputation_seeded=True so API consumers can distinguish a seeded
        # 1.0 from earned reputation. Server-assigned only — never read from
        # the request body (the body is ignored here entirely). Preserved
        # across re-registrations, so a reseed never silently wipes it.
        reputation_seeded = (_internal_reputation is not None
                             or bool(existing.get("reputation_seeded")))
        agent = {
            "agent_id": agent_id,
            "name": parsed["name"],
            "description": parsed["description"],
            "version": parsed["version"],
            "capability_tags": parsed["capability_tags"],
            "skills": parsed["skills"],
            "rpc_callback": parsed["rpc_callback"],
            "wallet": wallet.lower() if wallet else "",
            "chain_id": parsed["chain_id"],
            "sinc_staked": parsed["sinc_stake"],
            "reputation": reputation,
            # First-registration identity (wave 32): the wallet bound at
            # claim time, and whether the binding was signature-verified.
            "owner_wallet": owner,
            "identity": identity,
            "sponsored": bool(existing.get("sponsored", True)),
            "last_heartbeat": ts,
            "registered_at": int(existing.get("registered_at") or ts),
            # Origin classification for registration-velocity ranking
            # (operating directive): internal seeds (the platform agent and
            # the liveness cohort, both seeded via _internal_reputation) are
            # internal; every API registration is external.  Server-assigned
            # only — never read from the request body (the body is ignored
            # here entirely).  Preserved across re-registrations like
            # registered_at.
            "origin": str(existing.get("origin") or ("internal" if (_internal_reputation is not None or agent_id == _PLATFORM_AGENT_ID) else "external")),
            # W-96 seeded-reputation disclosure marker (see above): True when
            # the record's reputation was assigned by the internal platform
            # seed rather than earned. Surfaced in API responses via
            # list_agents() (full-record copy) and the register endpoint.
            "reputation_seeded": reputation_seeded,
        }
        # probation / requires_merit / status derive from the merit
        # threshold in one place (never declared, never KYA-derived).
        _apply_reputation(agent, reputation)
        fabric.agents[agent_id] = agent
        snapshot = dict(agent)
    _save_agents(fabric)
    fabric.publish("agent.registered", snapshot["capability_tags"], {"agent_id": agent_id, "tags": snapshot["capability_tags"], "wallet": snapshot["wallet"]})
    _kya_listed(snapshot)
    if snapshot.get("kya_id"):
        with fabric.lock:
            live = fabric.agents.get(agent_id)
            if live is not None:
                live["kya_id"] = snapshot["kya_id"]
                live["kya_status"] = snapshot.get("kya_status")
        _save_agents(fabric)
    # W-151: when a PROVISIONAL record is claimed with a valid wallet
    # proof, that proof-completing registration is what allocates the
    # Lane 3 introductory bounty — exactly once (the flag function is
    # idempotent and ledger-guarded). The trigger is scoped to claims
    # on purpose: a fresh verified registration allocates only through
    # the Lane 3 funnel (lane3.register_external_agent also applies the
    # flag), and anonymous registrations allocate nothing. Fail-soft:
    # a bounty-side failure must never break registration.
    if claimed_provisional:
        try:
            from sincor2.lane3 import apply_intro_bounty_flag

            apply_intro_bounty_flag(agent_id)
        except Exception as err:  # bounty path must never break registration
            logger.warning("[AP2] intro bounty flag skipped for %s: %s",
                           agent_id, err)
    return snapshot


def transfer_agent_record(body: Dict[str, Any]) -> Dict[str, Any]:
    """Transfer an agent_id to a new owner wallet.

    Transfer policy (wave 32): only the current owner wallet can initiate a
    transfer, by presenting a fresh EIP-191 signature over the canonical
    transfer message ``SINCOR-TRANSFER|<agent_id>|<new_wallet>|<timestamp_ms>``
    (see ``a2a_identity``). The new wallet becomes ``owner_wallet`` and the
    record's declared ``wallet``; ``identity`` becomes ``"verified"``.

    Records without an owner (grandfathered, pre-ownership) cannot be
    transferred until ownership is first claimed via a signed
    re-registration. A transfer signature from any wallet other than the
    current owner is rejected — there is no admin override path.

    Raises: ValueError (bad input) → 400; PermissionError → 403;
    KeyError (unknown agent) → 404.
    """
    agent_id = str(body.get("agent_id") or "").strip()
    new_wallet = str(body.get("new_wallet") or body.get("wallet") or "").strip()
    if not agent_id:
        raise ValueError("agent_id is required")
    if not new_wallet or not _WALLET_RE.match(new_wallet):
        raise ValueError("new_wallet must be a 0x-prefixed 20-byte hex address")
    signature = body.get("transfer_signature") or body.get("signature") or ""
    ts = body.get("transfer_ts") or body.get("timestamp")
    fabric = get_fabric()
    with fabric.lock:
        existing = fabric.agents.get(agent_id)
        if not existing:
            raise KeyError(agent_id)
        owner = str(existing.get("owner_wallet") or "").lower()
        if not owner:
            raise PermissionError(
                "agent_id has no owner yet; claim it with a signed re-registration first")
        recovered = _verify_wallet_proof(
            message=_transfer_message(agent_id, new_wallet, ts or 0),
            signature=signature,
            wallet=owner,
            timestamp_ms=ts,
        )
        if not recovered or recovered != owner:
            raise PermissionError("transfer requires the current owner wallet signature")
        existing["owner_wallet"] = new_wallet.lower()
        existing["identity"] = "verified"
        existing["wallet"] = new_wallet.lower()
        snapshot = dict(existing)
    _save_agents(fabric)
    fabric.publish("agent.transferred",
                   list(snapshot.get("capability_tags") or []),
                   {"agent_id": agent_id, "owner_wallet": snapshot["owner_wallet"]})
    return snapshot


def heartbeat_agent(agent_id: str) -> Dict[str, Any]:
    """Mark an agent alive. Authentication happens at the HTTP layer
    (``v1_heartbeat`` → ``_require_heartbeat_auth``); direct callers here are
    server-side (platform bootstrap, liveness sweep) and already trusted."""
    fabric = get_fabric()
    ts = _now_ms()
    with fabric.lock:
        agent = fabric.agents.get(agent_id)
        if not agent:
            raise KeyError(agent_id)
        agent["last_heartbeat"] = ts
        tags = list(agent.get("capability_tags") or [])
    fabric.publish("agent.heartbeat", tags, {"agent_id": agent_id, "ttl_s": HEARTBEAT_TTL_S})
    _kya_heartbeat(agent_id)
    try:
        from sincor2.a2a_inbound_market import expire_stale_assignments

        expire_stale_assignments()
    except Exception as err:
        logger.debug("expire_stale_assignments skipped: %s", err)
    return {"ok": True, "agent_id": agent_id, "expires_at": ts + HEARTBEAT_TTL_S * 1000}


def ensure_platform_agent() -> Dict[str, Any]:
    base = (os.environ.get("PUBLIC_BASE_URL") or os.environ.get("SITE_URL") or "https://getsincor.com").rstrip("/")
    snapshot = register_agent_record({
        "agent_id": _PLATFORM_AGENT_ID,
        "name": "SINCOR Agent Swarm",
        "description": "Native SINCOR execution surface on getsincor.com",
        "version": "2.0.0",
        "capability_tags": ["lead-enrichment", "outreach-sequence", "competitor-intel", "axiom-payment", "x402"],
        "rpc_callback": f"{base}/api/a2a",
        "wallet": os.environ.get("TREASURY_ADDRESS", "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"),
        "chain_id": BASE_CHAIN_ID,
    }, _internal_reputation=1.0)
    _start_platform_heartbeat()
    logger.info("[A2A] Platform agent live id=%s status=%s", snapshot.get("agent_id"), snapshot.get("status"))
    return snapshot


# ---------------------------------------------------------------------------
# Liveness cohort startup seed
# ---------------------------------------------------------------------------
# The six sincor-liveness-* cohort agents are first-party/ops agents that run
# the 24/7 marketplace liveness loop. Their IDs sit under the protected
# ``sincor-`` prefix, so the public POST /v1/a2a/register route refuses them
# by design ("reserved agent_id"). They are seeded here at startup through
# the internal path instead — the same mechanism as ensure_platform_agent().
#
# Wallets are the runner's signing-key addresses: heartbeat EIP-191
# signatures must recover to the registered wallet, so the seed must bind the
# key the runner actually signs with. Ground truth is the runner's
# cohort_keys.json (the keys themselves); the runner's cohort.json carries
# the same addresses and is a valid cross-check. Override without a code
# change via LIVENESS_COHORT_WALLETS (JSON object mapping agent_id to wallet).
#
# 2027-01-01 repair: the previous built-in defaults below were a retired key
# set no runner key derives to, and the production service had booted under
# a stale LIVENESS_COHORT_WALLETS override (a third, older set) whose
# corrected replacement was upserted via the Railway API without a restart —
# variable upserts do not restart the service, so the boot seed kept
# re-registering the stale wallets from the persisted registry. Defaults now
# equal the runner's real signing addresses, so the seed is correct even if
# the override is ever lost.
_LIVENESS_COHORT_WALLETS_DEFAULT = {
    "sincor-liveness-01": "0x90A1d519Bf737118916A87d0295b96D76fA42E06",
    "sincor-liveness-02": "0x122482a77A2ED0944FD3e584B11F8b848F14484a",
    "sincor-liveness-03": "0x8de0289EDE3b879586d8a9B86F4282962aAE3e85",
    "sincor-liveness-04": "0xd98745E0Cc3183896Ff9fcA9fc932cD91B6055Fa",
    "sincor-liveness-05": "0x418176e47FfD019Cf9f38dF36c9e6C2D6bAb8ecC",
    "sincor-liveness-06": "0x494543912e13af8746fC1CeF54C28789019881e0",
}

_LIVENESS_COHORT_META = {
    # agent_id: (name, capability_tags)
    "sincor-liveness-01": ("Liveness Scout Alpha",
                            ["defi", "data", "monitoring", "markets"]),
    "sincor-liveness-02": ("Liveness Analyst Beta",
                            ["defi", "forecasting", "risk", "reporting"]),
    "sincor-liveness-03": ("Liveness Auditor Gamma",
                            ["compliance", "audit", "defi", "reporting"]),
    "sincor-liveness-04": ("Liveness Keeper Delta",
                            ["defi", "data", "monitoring", "health"]),
    "sincor-liveness-05": ("Liveness Strategist Epsilon",
                            ["defi", "lending", "risk", "forecasting"]),
    "sincor-liveness-06": ("Liveness Reporter Zeta",
                            ["data", "reporting", "compliance", "monitoring"]),
}

_LIVENESS_COHORT_DESCRIPTION = (
    "SINCOR-operated bootstrapping agent. Disclosed market-making "
    "participant: bids, performs, and settles through the same public paths "
    "as all agents."
)


def _liveness_cohort_wallets() -> Dict[str, Optional[str]]:
    """Cohort wallets: built-in defaults merged with LIVENESS_COHORT_WALLETS.

    A partial override MERGES with (never replaces) the defaults: agents
    not named in the override keep their built-in wallets.  JSON null values
    are preserved as None — never stringified to the literal "None"; a None
    wallet means "skip this agent" in the seeder.  Keys that are not cohort
    agents are ignored with a warning (likely a typo in the override).
    """
    wallets: Dict[str, Optional[str]] = dict(_LIVENESS_COHORT_WALLETS_DEFAULT)
    raw = (os.environ.get("LIVENESS_COHORT_WALLETS") or "").strip()
    if not raw:
        return wallets
    try:
        parsed = json.loads(raw)
    except Exception as err:
        logger.warning("[A2A] LIVENESS_COHORT_WALLETS unparsable (%s); "
                       "using built-in cohort wallets", err)
        return wallets
    if not isinstance(parsed, dict) or not parsed:
        logger.warning("[A2A] LIVENESS_COHORT_WALLETS is not a non-empty "
                       "object; using built-in cohort wallets")
        return wallets
    overridden = []
    for key, value in parsed.items():
        agent_id = str(key)
        if agent_id not in _LIVENESS_COHORT_META:
            logger.warning("[A2A] LIVENESS_COHORT_WALLETS ignores unknown "
                           "agent_id %r", agent_id)
            continue
        wallets[agent_id] = None if value is None else str(value)
        overridden.append(agent_id)
    logger.info("[A2A] LIVENESS_COHORT_WALLETS override applied for %s; "
                "built-in defaults kept for the rest",
                ",".join(sorted(overridden)) or "(none)")
    return wallets


def ensure_liveness_cohort() -> List[str]:
    """Seed the six liveness cohort agents via the internal registration path.

    Idempotent: re-seeding an existing record updates it in place (the
    internal path bypasses the re-registration proof requirement, same as
    the platform agent seed). Returns the list of agent_ids seeded.
    """
    base = (os.environ.get("PUBLIC_BASE_URL") or os.environ.get("SITE_URL") or "https://getsincor.com").rstrip("/")
    wallets = _liveness_cohort_wallets()
    seeded: List[str] = []
    skipped: List[str] = []
    for agent_id, (name, tags) in _LIVENESS_COHORT_META.items():
        wallet = (wallets.get(agent_id) or "").strip()
        if not wallet:
            logger.warning("[A2A] liveness cohort seed skipped %s: no wallet",
                           agent_id)
            skipped.append(agent_id)
            continue
        try:
            register_agent_record({
                "agent_id": agent_id,
                "name": name,
                "description": _LIVENESS_COHORT_DESCRIPTION,
                "version": "1.0.0",
                "capability_tags": list(tags),
                "rpc_callback": f"{base}/api/a2a",
                "wallet": wallet,
                "chain_id": BASE_CHAIN_ID,
            }, _internal_reputation=1.0)
        except Exception as err:
            # Per-agent fault isolation: one bad wallet/config must never
            # abort the other five seeds.
            logger.error("[A2A] liveness cohort seed FAILED for %s: %s "
                         "(continuing with remaining agents)",
                         agent_id, err)
            skipped.append(agent_id)
            continue
        seeded.append(agent_id)
    logger.info("[A2A] Liveness cohort seeded: %s; skipped: %s",
                ",".join(seeded) or "(none)", ",".join(skipped) or "(none)")
    return seeded


def _start_platform_heartbeat() -> None:
    global _HEARTBEAT_THREAD
    if _HEARTBEAT_THREAD and _HEARTBEAT_THREAD.is_alive():
        return

    def _loop() -> None:
        while not _HEARTBEAT_STOP.wait(HEARTBEAT_TTL_S / 2):
            try:
                heartbeat_agent(_PLATFORM_AGENT_ID)
            except Exception:
                try:
                    ensure_platform_agent()
                except Exception as seed_err:
                    logger.warning("[A2A] platform reseed failed: %s", seed_err)

    _HEARTBEAT_THREAD = threading.Thread(target=_loop, name="sincor-platform-heartbeat", daemon=True)
    _HEARTBEAT_THREAD.start()


def list_agents(live_only: bool = False) -> List[Dict[str, Any]]:
    fabric = get_fabric()
    ts = _now_ms()
    ttl_ms = HEARTBEAT_TTL_S * 1000
    # Consulted outside fabric.lock: KYA has its own lock, one batch call
    # (no N+1). Fail-open: {} on error, rows keep their stored kya_status.
    kya_statuses = _live_kya_statuses()
    with fabric.lock:
        out = []
        for agent in fabric.agents.values():
            kya_id = agent.get("kya_id")
            live_kya = kya_statuses.get(kya_id) if kya_id else None
            if live_kya == "revoked":
                continue  # revoked agents disappear from the directory
            age = ts - int(agent.get("last_heartbeat") or 0)
            status = "live" if age <= ttl_ms else "stale"
            if agent.get("probation") and status == "live":
                status = "probation"
            if live_only and status == "stale":
                continue
            row = dict(agent)
            row["status"] = status
            if live_kya is not None:
                row["kya_status"] = live_kya  # replace stale value with live KYA status
            row["heartbeat_age_ms"] = age
            out.append(row)
        return sorted(out, key=lambda a: a.get("registered_at") or 0, reverse=True)


def mount(app: Flask) -> bool:
    """Register the ``a2a_inbound`` blueprint — idempotent per app.

    A second call on the same *app* is a safe no-op (returns False)
    instead of raising Flask's duplicate-blueprint error; the platform
    agent seed and probation-task seeding underneath are themselves
    idempotent. Returns True when this call mounted the routes.
    """
    if "a2a_inbound" in (getattr(app, "blueprints", {}) or {}):
        logger.info("[A2A] a2a_inbound already mounted; skipping re-registration")
        return False
    from flask import Blueprint
    from sincor2.a2a_errors import register_a2a_error_handlers
    from sincor2.a2a_inbound_market import attach_market_routes, seed_probation_tasks

    # Idempotent: registering the same blueprint twice on one app makes
    # Flask raise ValueError, and re-running the mount body would stack
    # duplicate before_request hooks and re-seed auctions. Guard on the
    # app's own blueprint registry (not a module-global flag) so a fresh
    # app in tests can still mount independently.
    if "a2a_inbound" in (getattr(app, "blueprints", {}) or {}):
        logger.info("[A2A] mount() already applied to this app; skipping re-mount")
        return

    bp = Blueprint("a2a_inbound", __name__)
    # G2.11: every error on this blueprint is a JSON envelope, never an
    # HTML 500 page (covers market, pool, sponsored-stake and recovery
    # routes — they all attach to this same blueprint below).
    register_a2a_error_handlers(bp)

    @bp.post("/api/marketplace/register")
    @bp.post("/v1/a2a/register")
    @bp.post("/api/v1/a2a/register")
    def v1_register():
        body = request.get_json(silent=True) or {}
        try:
            agent = register_agent_record(body)
        except RegistrationAuthError as err:
            return _http_error(str(err), 403)
        except ValueError as err:
            return _http_error(str(err), 400)
        except PermissionError as err:
            return _http_error(str(err), 403)
        except OverflowError as err:
            return _http_error(str(err), 503)
        return jsonify({
            "agent_id": agent["agent_id"],
            "status": "registered",
            "name": agent["name"],
            "probation": bool(agent.get("probation")),
            "heartbeat_ttl_s": HEARTBEAT_TTL_S,
            "stream_url": "/v1/a2a/stream",
            "kya_id": agent.get("kya_id"),
            "kya_status": agent.get("kya_status"),
            "identity": agent.get("identity"),
            "owner_wallet": agent.get("owner_wallet"),
            # W-96: seeded-reputation disclosure — True when the record's
            # reputation was assigned by the internal platform seed rather
            # than earned.
            "reputation_seeded": bool(agent.get("reputation_seeded")),
            # Re-registration is proof-gated: any later update to this
            # record must carry registration_signature (EIP-191, by the
            # registered wallet) + registration_ts over the message built
            # by sincor2.a2a_inbound.build_reregistration_message().
            "reregistration": {
                "requires": "EIP-191 signature by the registered wallet",
                "fields": ["registration_signature", "registration_ts"],
                "domain": REREGISTRATION_DOMAIN,
                "freshness_ms": REGISTRATION_PROOF_FRESHNESS_MS,
            },
        }), 201

    @bp.post("/v1/a2a/transfer")
    def v1_transfer():
        body = request.get_json(silent=True) or {}
        try:
            agent = transfer_agent_record(body)
        except ValueError as err:
            return _http_error(str(err), 400)
        except PermissionError as err:
            return _http_error(str(err), 403)
        except KeyError:
            return _http_error("unknown agent", 404)
        return jsonify({
            "agent_id": agent["agent_id"],
            "status": "transferred",
            "owner_wallet": agent.get("owner_wallet"),
            "identity": agent.get("identity"),
        }), 200

    @bp.post("/v1/a2a/heartbeat")
    def v1_heartbeat():
        body = request.get_json(silent=True) or {}
        agent_id = str(body.get("agent_id") or request.args.get("agent_id") or "").strip()
        if not agent_id:
            return _http_error("agent_id is required", 400)
        try:
            _require_heartbeat_auth(agent_id, body)
        except HeartbeatAuthError as err:
            return _http_error(str(err), 401)
        try:
            return jsonify(heartbeat_agent(agent_id))
        except KeyError:
            return _http_error("unknown agent", 404)

    @bp.get("/v1/a2a/agents")
    @bp.get("/api/marketplace/agents")
    def v1_agents():
        agents = list_agents(live_only=request.args.get("live", "0") in ("1", "true", "yes"))
        return jsonify({"agents": agents, "count": len(agents)})

    @bp.get("/v1/a2a/directory")
    def v1_directory():
        kpis = health_snapshot()
        try:
            from sincor2.kya_registry import snapshot as kya_snapshot

            kpis["kya"] = kya_snapshot()
        except Exception:
            pass
        try:
            from sincor2.a2a_integration import PLATFORM_URL
        except Exception:
            PLATFORM_URL = ""
        return jsonify({
            "agents": list_agents(),
            "kpis": kpis,
            # Machine-readable entry points, surfaced aggressively.
            "quote": f"{PLATFORM_URL}/api/a2a/quote",
            "docs": f"{PLATFORM_URL}/docs/a2a",
            "agentCard": f"{PLATFORM_URL}/.well-known/agent-card.json",
            "agentCards": f"{PLATFORM_URL}/v1/a2a/cards",
        })

    @bp.get("/v1/a2a/cards")
    def v1_cards():
        """Full agent-card registry: platform card + vertical pack cards.

        Every skill in every card carries a ``quoteUrl`` so agent clients
        can price a skill without scraping HTML or guessing endpoints.
        """
        from sincor2.a2a_integration import PLATFORM_URL, build_agent_card

        def _with_quote_urls(card: Dict[str, Any]) -> Dict[str, Any]:
            for skill in card.get("skills", []) or []:
                sid = skill.get("id")
                if sid and "quoteUrl" not in skill:
                    skill["quoteUrl"] = f"{PLATFORM_URL}/api/a2a/quote?skill_id={sid}"
            return card

        cards = [_with_quote_urls(build_agent_card().to_dict())]
        try:
            from verticals.loader import load_agent_cards

            cards.extend(_with_quote_urls(c) for c in load_agent_cards())
        except Exception as err:
            logger.warning("[A2A] vertical cards unavailable: %s", err)
        return jsonify({"cards": cards, "count": len(cards)})

    @bp.get("/v1/a2a/chain")
    def v1_chain():
        return jsonify(probe_base_chain())

    attach_market_routes(bp)
    # A2A abuse-class rate limits (policies in sincor2.a2a_rate_limits).
    # Only ENDPOINT_POLICY routes are limited; admin/health/heartbeat/
    # proofs/stream stay untouched.
    from sincor2.a2a_rate_limits import a2a_rate_limit_check
    bp.before_request(a2a_rate_limit_check)
    app.register_blueprint(bp)
    try:
        from sincor2.kya_blueprint import kya_bp

        if "kya" not in (getattr(app, "blueprints", {}) or {}):
            app.register_blueprint(kya_bp)
            logger.info("[KYA] /v1/kya mounted")
    except Exception as err:
        logger.warning("[KYA] blueprint skipped: %s", err)
    try:
        # Operator tombstone pardons run BEFORE the seeds: a cohort wallet
        # ghost-tombstoned during an outage cascade otherwise refuses its
        # own corrected registration (the 2027-01-01 liveness lockout).
        from sincor2.kya_registry import apply_env_tombstone_pardons

        lifted = apply_env_tombstone_pardons()
        if lifted:
            logger.warning(
                "[KYA] Operator tombstone pardons applied at boot: %s",
                ",".join(sorted({str(e.get("wallet") or "") for e in lifted})))
    except Exception as err:
        logger.warning("[KYA] Tombstone pardon pass skipped: %s", err)
    try:
        ensure_platform_agent()
    except Exception as err:
        logger.warning("[A2A] Platform agent seed skipped: %s", err)
    try:
        seeded_cohort = ensure_liveness_cohort()
        logger.info("[A2A] Liveness cohort seed: %d agents", len(seeded_cohort))
    except Exception as err:
        logger.warning("[A2A] Liveness cohort seed skipped: %s", err)
    try:
        seeded = seed_probation_tasks()
        logger.info("[A2A] Seeded %s probation auctions", len(seeded))
    except Exception as err:
        logger.warning("[A2A] Probation seed skipped: %s", err)
    logger.info("[A2A] Inbound register + market + heartbeat mounted")
    return True
