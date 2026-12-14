"""Layer 3 trigger rules (design Part 3 of SELF-HEALING-ARCHITECTURE).

Any one rule firing escalates the fault to a swarm:

(a) layer2_exhausted  — Layer 2 reports the same fault unhealed after 2
    repair attempts (Layer 2's own bound; a third failure is beyond it).
(b) age_exceeded      — the fault's age exceeds 2x its component's normal
    cadence window with no successful heal.
(c) unknown_fault_class — a FAIL with no pre-written repair path at all.
(d) witness_silence   — the loop-health witness or the dead-man's switch
    reports the component silent past its lateness budget.

A healed fault never triggers: escalation is for faults that are still
faults. Rules are evaluated in design order; the first that fires is the
escalation's primary trigger, all of them are recorded.
"""

from __future__ import annotations

TRIGGER_LAYER2_EXHAUSTED = "layer2_exhausted"
TRIGGER_AGE_EXCEEDED = "age_exceeded"
TRIGGER_UNKNOWN_CLASS = "unknown_fault_class"
TRIGGER_WITNESS_SILENCE = "witness_silence"

LAYER2_ATTEMPT_BOUND = 2
AGE_CADENCE_MULTIPLIER = 2.0


def evaluate_triggers(fault, now):
    """Return the list of trigger rules firing for `fault` at `now`."""
    if fault.healed:
        return []
    fired = []
    if fault.layer2_attempts >= LAYER2_ATTEMPT_BOUND:
        fired.append(TRIGGER_LAYER2_EXHAUSTED)
    if fault.first_seen is not None and fault.cadence_window_s:
        age_s = (now - fault.first_seen).total_seconds()
        if age_s > AGE_CADENCE_MULTIPLIER * fault.cadence_window_s:
            fired.append(TRIGGER_AGE_EXCEEDED)
    if fault.is_unknown_class:
        fired.append(TRIGGER_UNKNOWN_CLASS)
    if (fault.silent_for_s is not None and fault.lateness_budget_s is not None
            and fault.silent_for_s > fault.lateness_budget_s):
        fired.append(TRIGGER_WITNESS_SILENCE)
    return fired
