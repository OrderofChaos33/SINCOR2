"""AXM-first price book. Card rails are a human fallback only."""

from __future__ import annotations

PRICE_BOOK = {
    "kya_list": {"axm": 0, "usdc": 0, "usd_card": 0, "note": "free listing"},
    "kya_verify": {"axm": 2, "usdc": 5, "usd_card": 9, "stake_axm_min": 10},
    "sla_epoch": {"axm": 8, "usdc": 2, "usd_card": 20, "interval_s": 300},
    "sadas_month": {"axm": 40, "usdc": 25, "usd_card": 49, "axm_discount_if_verified": 10},
    "escrow_take_bps": 150,
    "quest_reward_axm": 15,
    "chain_id": 8453,
    "settlement": "AXM first, USDC second, card last",
}

# ---------------------------------------------------------------------------
# Canonical wei derivations (founder decision 2026-12-06; values set by
# TOA decision 2026-12-10).
#
# PRICE_BOOK above is the SINGLE source of truth for KYA prices. Every
# registry — the canonical sincor2.kya.registry and the legacy
# sincor2.kya_registry — derives its wei constants from here. Hardcoding
# a second price anywhere else is what created the two-price
# contradiction (book: 25/50 AXM; registries: 2/10 AXM). TOA resolved it
# by repricing the BOOK down to the live operational values the
# registries already ran (2 AXM verify fee, 10 AXM minimum stake) —
# the registries were NOT raised to 25/50.
# ---------------------------------------------------------------------------

AXM_WEI = 10**18


def kya_verify_fee_wei() -> int:
    """KYA verify fee in wei, from PRICE_BOOK['kya_verify']['axm']."""
    return int(PRICE_BOOK["kya_verify"]["axm"]) * AXM_WEI


def kya_min_stake_wei() -> int:
    """KYA minimum stake in wei, from PRICE_BOOK['kya_verify']['stake_axm_min']."""
    return int(PRICE_BOOK["kya_verify"]["stake_axm_min"]) * AXM_WEI
