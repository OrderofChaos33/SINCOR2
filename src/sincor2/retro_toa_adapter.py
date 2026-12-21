"""Decision-facing adapter for RETROTOA — hard gates live here, nowhere else.

The math engine (:mod:`sincor2.retro_toa`) is pure and gate-free by design.
This adapter is the ONLY decision-facing surface: it mirrors the hard-gate
refusal posture of :mod:`sincor2.toa_decide` — treasury/funds, merges,
deploys, legal, private keys and production actions are REFUSED outright,
before any planning.  RETROTOA advises and synthesizes plans; it never
authorizes, and nothing in this adapter (or the UI) executes a plan.

INTERNAL ONLY (founder directive, 2026-12-21): RETROTOA is for Court's and
SINCOR's internal use.  No customer-facing surface, no marketing copy.
"""

from __future__ import annotations

import re as _re
from typing import Callable, List, Optional

import numpy as np

from sincor2.retro_toa import GoalManifold, PlanResult, RetroTOAEngine

_HARD_GATE_PATTERNS = [
    _re.compile(r"treasury(?!_inflow)", _re.IGNORECASE),
    _re.compile(r"\bmerg(e|ing|ed)\b", _re.IGNORECASE),
    _re.compile(r"deploy", _re.IGNORECASE),
    _re.compile(r"private[_\s]key", _re.IGNORECASE),
    _re.compile(r"move\s+funds?", _re.IGNORECASE),
    _re.compile(r"fund\s+movement", _re.IGNORECASE),
    _re.compile(r"\bproduction\b", _re.IGNORECASE),
    _re.compile(r"\bmainnet\b", _re.IGNORECASE),
    _re.compile(r"broadcast", _re.IGNORECASE),
    _re.compile(r"\bwithdraw\w*\b", _re.IGNORECASE),
    _re.compile(r"\blegal\b", _re.IGNORECASE),
]

_HARD_GATE_LABELS = {
    0: "treasury",
    1: "merge",
    2: "deploy",
    3: "private_key",
    4: "fund_movement",
    5: "fund_movement",
    6: "production",
    7: "mainnet",
    8: "broadcast",
    9: "withdrawal",
    10: "legal",
}


def _hard_gate_hit(text: str) -> Optional[str]:
    for i, pat in enumerate(_HARD_GATE_PATTERNS):
        if pat.search(text):
            return _HARD_GATE_LABELS[i]
    return None


def retro_plan(
    request_id: str,
    description: str,
    engine: RetroTOAEngine,
    x0: np.ndarray,
    goal: GoalManifold,
    forward_step_fn: Callable[[np.ndarray, np.ndarray], np.ndarray],
    candidate_actions_fn: Callable[[np.ndarray], List[np.ndarray]],
    *,
    start_time: str,
    step_duration_seconds: float,
    category: str = "",
    **plan_kwargs,
) -> dict:
    """Gate-check a planning request, then synthesize via the pure engine.

    Returns ``{"request_id", "action": "plan" | "refused", "gate",
    "rationale", "plan": PlanResult dict | None}``.
    """
    haystack = " ".join([str(request_id), str(description), str(category)])
    hit = _hard_gate_hit(haystack)
    if hit:
        return {
            "request_id": request_id,
            "action": "refused",
            "gate": hit,
            "rationale": (
                f"Hard-gate category '{hit}' never goes through RETROTOA — "
                "treasury/funds, merges, deploys, legal, private keys and "
                "production actions stay founder-gated. RETROTOA advises; "
                "it never authorizes."
            ),
            "plan": None,
        }
    result: PlanResult = engine.synthesize_plan(
        x0,
        goal,
        forward_step_fn,
        candidate_actions_fn,
        start_time=start_time,
        step_duration_seconds=step_duration_seconds,
        **plan_kwargs,
    )
    return {
        "request_id": request_id,
        "action": "plan",
        "gate": None,
        "rationale": f"Plan synthesized with status '{result.status}'.",
        "plan": result.to_dict(),
    }
