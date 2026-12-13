"""Layer 3 swarm-escalation dispatcher (SELF-HEALING-ARCHITECTURE Part 3).

When a fault stays unhealed after Layer 2's attempts, this package
dispatches a bounded swarm — diagnoser, fixer, independent verifier, plus
a second reviewer on money/security paths — and closes the escalation
with a verifier-signed receipt in the healing log. The never-touch
bounds (no spending, no deletions, no executor arming, no deploys
outside standing gates, none of Court's true taps) are enforced in
bounds.py, in code.
"""

from .bounds import ALLOWED_ACTIONS, FORBIDDEN_ACTIONS, NeverTouchViolation, check_action
from .dispatcher import Dispatcher, Escalation, EscalationError, SWARM_BOUND
from .faults import FaultReport, fault_from_dict
from .log import append_receipt, read_receipts, sign_receipt, verify_receipt
from .triggers import evaluate_triggers

__all__ = [
    "ALLOWED_ACTIONS", "FORBIDDEN_ACTIONS", "NeverTouchViolation", "check_action",
    "Dispatcher", "Escalation", "EscalationError", "SWARM_BOUND",
    "FaultReport", "fault_from_dict",
    "append_receipt", "read_receipts", "sign_receipt", "verify_receipt",
    "evaluate_triggers",
]
