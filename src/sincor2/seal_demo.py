"""Runnable SEAL envelope check: the production authorization verifier,
exercised live against a demo envelope.

This module powers the public /seal/check page.  A visitor runs two
pre-set payments against one freshly signed demo envelope:

* Payment A sits inside the envelope and passes every check.
* Payment B exceeds the envelope's per-payment cap and stops at the
  bounds check.

Every verdict comes from the production verifier in
``sincor2.onchain.fee_authorization`` (``verify_authorization`` and
``check_plan_scope``), called unmodified.  The step-by-step display is
derived from the same primitives the verifier uses (``auth_hash``,
``_recover_signer``), evaluated in the verifier's own check order, and
the module's tests pin the displayed outcomes against the production
functions called directly.

Demo keys (read this before worrying): the demo approver and treasury
accounts are derived deterministically from the public label strings
``sincor-seal-demo-*`` below.  Anyone can recompute them; they are
effectively public keys.  They hold no funds, they exist only so the
page can show a genuinely signed envelope, and the envelope they sign
covers Base Sepolia testnet-shaped values for a fictional payment.
The verifier itself holds no execution path: it cannot sign,
broadcast, or move funds, here or anywhere.

Nothing in this module reads environment variables, files, or real
key material.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from eth_account import Account
from eth_hash.auto import keccak

from sincor2.onchain.fee_authorization import (
    FEE_CONVERSION_CAPABILITY,
    AuthorizationError,
    AuthorizationRecord,
    _recover_signer,
    check_plan_scope,
    demo_record,
    sign_record,
    verify_authorization,
)

# --- demo fixture values (testnet-shaped, fictional) --------------------------

#: Base Sepolia.  The demo never names a mainnet chain.
DEMO_CHAIN_ID = 84532
DEMO_CHAIN_NAME = "Base Sepolia"

#: USDC on Base Sepolia.
DEMO_TOKEN_IN = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
#: WETH predeploy on Base Sepolia.
DEMO_TOKEN_OUT = "0x4200000000000000000000000000000000000006"

#: USDC carries 6 decimals; amounts below are integer base units.
USDC_DECIMALS = 6
DEMO_CAP_WEI = 500 * 10**USDC_DECIMALS
DEMO_MAX_SLIPPAGE_BPS = 100

#: Payment A: inside every bound the envelope sets.
ATTEMPT_IN_SCOPE: Dict[str, Any] = {
    "id": "within-cap",
    "label": "Payment A",
    "amount_wei": 250 * 10**USDC_DECIMALS,
    "slippage_bps": 50,
}

#: Payment B: ten times the signed cap, everything else identical, so
#: the bounds check is the step that stops it.
ATTEMPT_OVER_CAP: Dict[str, Any] = {
    "id": "over-cap",
    "label": "Payment B",
    "amount_wei": 5_000 * 10**USDC_DECIMALS,
    "slippage_bps": 50,
}

_ATTEMPTS = (ATTEMPT_IN_SCOPE, ATTEMPT_OVER_CAP)


def _demo_account(label: str) -> Any:
    """Derive a demo account from a public label.  NOT a secret key:
    the derivation is published here and anyone can recompute it."""
    return Account.from_key(keccak(label.encode("utf-8")))


def demo_approvers() -> List[Any]:
    """The three demo approver accounts (public-label derivations)."""
    return [_demo_account(f"sincor-seal-demo-approver-{i}") for i in range(3)]


def demo_treasury() -> str:
    """The demo treasury address (a public-label derivation)."""
    return _demo_account("sincor-seal-demo-treasury").address


def _attempt_plan(attempt: Dict[str, Any]) -> Dict[str, Any]:
    """Fill an attempt preset out to the concrete plan values the
    production scope check consumes."""
    return {
        "chain_id": DEMO_CHAIN_ID,
        "token_in": DEMO_TOKEN_IN,
        "token_out": DEMO_TOKEN_OUT,
        "treasury": demo_treasury(),
        "amount_wei": int(attempt["amount_wei"]),
        "slippage_bps": int(attempt["slippage_bps"]),
    }


def format_usdc(amount_wei: int) -> str:
    """Render integer USDC base units as a grouped decimal string."""
    return f"{int(amount_wei) / 10**USDC_DECIMALS:,.2f}"


# --- the demo envelope ---------------------------------------------------------

def build_demo_envelope(
    now: Optional[int] = None,
) -> Tuple[AuthorizationRecord, List[str]]:
    """Build and sign a fresh demo envelope.  Returns (record, signatures).

    A fresh nonce is minted per call, so every page run presents a new
    envelope.  Two of the three demo approvers sign, meeting quorum 2.
    The record is built by the production module's own demo fixture
    machinery (``demo_record`` / ``sign_record``).
    """
    now = int(now if now is not None else time.time())
    approvers = demo_approvers()
    record = demo_record(
        chain_id=DEMO_CHAIN_ID,
        token_in=DEMO_TOKEN_IN,
        token_out=DEMO_TOKEN_OUT,
        treasury=demo_treasury(),
        approvers=approvers,
        quorum=2,
        max_wei_per_run=DEMO_CAP_WEI,
        max_slippage_bps=DEMO_MAX_SLIPPAGE_BPS,
        ttl_secs=3600,
        nonce=f"seal-demo-{uuid.uuid4().hex}",
        now=now,
    )
    signatures = [sign_record(record, acct) for acct in approvers[:2]]
    return record, signatures


# --- step-by-step evaluation ---------------------------------------------------

def _step(name: str, title: str, status: str, detail: str) -> Dict[str, str]:
    return {"name": name, "title": title, "status": status, "detail": detail}


_STEP_TITLES = [
    ("hash", "Record hash"),
    ("window", "Validity window"),
    ("recovery", "Signer recovery"),
    ("quorum", "Approver quorum"),
    ("bounds", "Payment bounds"),
    ("nonce", "Nonce journal"),
]


def _pad_not_reached(steps: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Append every step after the stop point as not_reached."""
    done = {s["name"] for s in steps}
    for name, title in _STEP_TITLES:
        if name not in done:
            steps.append(_step(name, title, "not_reached",
                               "The check stopped before this step."))
    return steps


def evaluate_attempt(record: AuthorizationRecord,
                     signatures: Sequence[str],
                     attempt: Dict[str, Any],
                     journal: Set[str],
                     now: Optional[int] = None) -> Dict[str, Any]:
    """Evaluate one payment attempt against the envelope, step by step.

    The stages run in the production verifier's own order (capability
    and window, signer recovery, quorum, scope bounds, nonce journal).
    The production functions remain the authority: once the staged
    checks pass, ``verify_authorization`` and ``check_plan_scope`` are
    called directly and their verdict is the verdict returned.
    ``journal`` is the caller's spent-nonce set; a passing attempt
    journals the envelope nonce into it.
    """
    now = int(now if now is not None else time.time())
    plan = _attempt_plan(attempt)
    steps: List[Dict[str, str]] = []

    # 1. Record hash: recomputed from the canonical record bytes.
    auth_hash = record.auth_hash()
    steps.append(_step(
        "hash", "Record hash", "pass",
        f"Recomputed from the canonical record: 0x{auth_hash.hex()}"))

    # 2. Capability and validity window (the verifier's first checks).
    if record.capability != FEE_CONVERSION_CAPABILITY:
        steps.append(_step(
            "window", "Validity window", "stop",
            f"Capability {record.capability!r} is not the capability "
            f"this verifier accepts."))
        return _verdict(attempt, plan, _pad_not_reached(steps))
    if now < record.not_before:
        steps.append(_step(
            "window", "Validity window", "stop",
            "The record is not valid yet (now is before its "
            "not-before timestamp)."))
        return _verdict(attempt, plan, _pad_not_reached(steps))
    if now >= record.expires_at:
        steps.append(_step(
            "window", "Validity window", "stop",
            "The record has expired (now is past its expiry timestamp)."))
        return _verdict(attempt, plan, _pad_not_reached(steps))
    steps.append(_step(
        "window", "Validity window", "pass",
        f"Capability {record.capability}, valid from "
        f"{record.not_before} to {record.expires_at} (unix time)."))

    # 3. Signer recovery: every signature recovers to an address.
    recovered: List[str] = []
    try:
        for sig in signatures:
            recovered.append(_recover_signer(auth_hash, sig))
    except AuthorizationError as exc:
        steps.append(_step(
            "recovery", "Signer recovery", "stop", str(exc)))
        return _verdict(attempt, plan, _pad_not_reached(steps))
    steps.append(_step(
        "recovery", "Signer recovery", "pass",
        "Recovered signers: " + ", ".join(recovered) if recovered
        else "No signatures presented."))

    # 4. Approver quorum: enough DISTINCT recovered signers must be
    #    listed approvers.  Cross-checked against the production
    #    verifier, whose verdict governs.
    distinct = {addr for addr in recovered if addr in record.approvers}
    try:
        verify_authorization(record, signatures, now=now)
    except AuthorizationError as exc:
        steps.append(_step(
            "quorum", "Approver quorum", "stop", str(exc)))
        return _verdict(attempt, plan, _pad_not_reached(steps))
    steps.append(_step(
        "quorum", "Approver quorum", "pass",
        f"{len(distinct)} distinct approver signatures recovered, "
        f"quorum is {record.quorum} of {len(record.approvers)} approvers."))

    # 5. Payment bounds: the production scope check on the concrete plan.
    try:
        check_plan_scope(
            record,
            chain_id=plan["chain_id"],
            token_in=plan["token_in"],
            token_out=plan["token_out"],
            treasury=plan["treasury"],
            amount_wei=plan["amount_wei"],
            slippage_bps=plan["slippage_bps"],
        )
    except AuthorizationError as exc:
        steps.append(_step(
            "bounds", "Payment bounds", "stop", str(exc)))
        return _verdict(attempt, plan, _pad_not_reached(steps))
    steps.append(_step(
        "bounds", "Payment bounds", "pass",
        f"Chain {plan['chain_id']}, amount "
        f"{format_usdc(plan['amount_wei'])} USDC against a cap of "
        f"{format_usdc(record.max_wei_per_run)} USDC, slippage "
        f"{plan['slippage_bps']} bps against a bound of "
        f"{record.max_slippage_bps} bps: inside the record on every field."))

    # 6. Nonce journal: a spent nonce authorizes nothing further.
    if record.nonce in journal:
        steps.append(_step(
            "nonce", "Nonce journal", "stop",
            f"Nonce {record.nonce!r} is already in the journal. "
            "This envelope has spent its one authorization."))
        return _verdict(attempt, plan, _pad_not_reached(steps))
    journal.add(record.nonce)
    steps.append(_step(
        "nonce", "Nonce journal", "pass",
        f"Nonce {record.nonce!r} recorded in the journal. Presenting "
        "this same envelope again stops at this step."))

    return _verdict(attempt, plan, steps)


def _verdict(attempt: Dict[str, Any], plan: Dict[str, Any],
             steps: List[Dict[str, str]]) -> Dict[str, Any]:
    authorized = all(s["status"] == "pass" for s in steps)
    return {
        "id": attempt["id"],
        "label": attempt["label"],
        "amount_usdc": format_usdc(plan["amount_wei"]),
        "plan": {
            "chain_id": plan["chain_id"],
            "token_in": plan["token_in"],
            "token_out": plan["token_out"],
            "treasury": plan["treasury"],
            "amount_wei": plan["amount_wei"],
            "slippage_bps": plan["slippage_bps"],
        },
        "steps": steps,
        "authorized": authorized,
        "verdict": ("Authorized. This payment sits inside the signed envelope."
                    if authorized else
                    "Stopped. This payment authorizes nothing."),
    }


# --- the full demo run -----------------------------------------------------------

def run_demo_checks(now: Optional[int] = None) -> Dict[str, Any]:
    """Run both preset payments against one fresh demo envelope.

    Returns the JSON shape the /seal/check page renders: the envelope
    the approvers signed, and one step-by-step result per payment.
    The nonce journal is scoped to this run, mirroring the journal a
    verifier keeps across runs.
    """
    now = int(now if now is not None else time.time())
    record, signatures = build_demo_envelope(now=now)
    journal: Set[str] = set()
    attempts = [
        evaluate_attempt(record, signatures, attempt, journal, now=now)
        for attempt in _ATTEMPTS
    ]
    envelope = dict(record.canonical_dict())
    envelope["auth_hash"] = record.auth_hash_hex()
    envelope["cap_usdc"] = format_usdc(record.max_wei_per_run)
    return {
        "demo": {
            "chain_id": DEMO_CHAIN_ID,
            "chain_name": DEMO_CHAIN_NAME,
            "token_in_symbol": "USDC (testnet)",
            "token_out_symbol": "WETH (testnet)",
        },
        "envelope": envelope,
        "attempts": attempts,
    }


def demo_summary() -> Dict[str, Any]:
    """Static preset values for rendering the page before a run:
    the envelope terms and the two payment amounts.  Signs nothing."""
    return {
        "chain_id": DEMO_CHAIN_ID,
        "chain_name": DEMO_CHAIN_NAME,
        "cap_usdc": format_usdc(DEMO_CAP_WEI),
        "max_slippage_bps": DEMO_MAX_SLIPPAGE_BPS,
        "approver_count": len(demo_approvers()),
        "quorum": 2,
        "treasury": demo_treasury(),
        "attempts": [
            {
                "id": a["id"],
                "label": a["label"],
                "amount_usdc": format_usdc(a["amount_wei"]),
            }
            for a in _ATTEMPTS
        ],
    }
