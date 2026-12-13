"""The never-touch bounds, enforced in code, not in prose.

Design Part 3: Layers 1-3 may restart, reinstall, re-run, repair state,
and patch code on branches through the Loop. They may never move money,
sign or file anything legal, use Court's phone codes, override an
execution-risk flag, delete anything, spend anything, arm an executor, or
deploy outside standing gates. Anything in the second list is not a fix
and never becomes one by repetition.

Enforcement shape: a fixer proposes actions as DATA (kind, description,
params). It never supplies code. The dispatcher checks every action
against this module BEFORE applying it, and the only way an action takes
effect is through the component adapter's effect handler, which receives
the already-checked action dict. Unknown kinds fail closed; an action
carrying a callable (an attempt to smuggle code past the check) is
refused outright.
"""

from __future__ import annotations

import json

ALLOWED_ACTIONS = frozenset({
    "restart",          # restart the stuck component itself
    "reinstall",        # reinstall a wiped unit/file from its canonical copy
    "rerun_pass",       # re-run one idempotent pass
    "state_repair",     # repair derived state (e.g. re-fold an event log)
    "config_repair",    # repair/regenerate derived configuration
    "branch_patch",     # branch-level code fix, through the Loop only
    "redispatch",       # re-dispatch a stalled task / expired claim
    "snapshot_state",   # take a before/after snapshot of component state
})

FORBIDDEN_ACTIONS = frozenset({
    "spend",
    "delete",
    "deploy",
    "arm_executor",
    "move_money",
    "sign_legal",
    "file_legal",
    "phone_code",
    "override_execution_risk",
    "merge",
    "memory_write",
    "withdraw",
})


class NeverTouchViolation(Exception):
    """A swarm action crossed the never-touch boundary."""


def _contains_callable(value):
    if callable(value):
        return True
    if isinstance(value, dict):
        return any(_contains_callable(k) or _contains_callable(v)
                   for k, v in value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_contains_callable(v) for v in value)
    return False


def check_action(action):
    """Raise NeverTouchViolation unless `action` is an allowed fix action
    expressed as plain data."""
    if not isinstance(action, dict):
        raise NeverTouchViolation(
            f"action must be a dict of plain data, got {type(action).__name__}")
    if _contains_callable(action):
        raise NeverTouchViolation(
            "actions are data, not code: callables are refused outright")
    try:
        json.dumps(action, allow_nan=False)
    except (TypeError, ValueError):
        raise NeverTouchViolation(
            "actions must be plain JSON-serializable data (finite numbers "
            "only); an action that cannot be recorded cannot be taken "
            "(no receipt, no fix)")
    kind = action.get("kind")
    if not isinstance(kind, str):
        raise NeverTouchViolation(f"action kind must be a string, got {kind!r}")
    if kind in FORBIDDEN_ACTIONS:
        raise NeverTouchViolation(
            f"action kind {kind!r} is on the never-touch list; it is not a fix")
    if kind not in ALLOWED_ACTIONS:
        raise NeverTouchViolation(
            f"action kind {kind!r} is not an allowed Layer 3 action (fail closed)")
    return action
