"""Fault reports: the normalized input to the Layer 3 dispatcher.

A fault report is what a Layer 1/Layer 2 witness hands up when a component
is failing: the loop-health witness (FAIL lines), a watchdog's repair report
(how many Layer 2 attempts it already burned), or the dead-man's switch
(a component silent past its lateness budget). The dispatcher never probes
components itself; it judges reports.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

PATHS = frozenset({"money", "security", "other"})
MONEY_SECURITY_PATHS = frozenset({"money", "security"})


def parse_ts(value):
    """Parse an ISO 8601 timestamp into an aware datetime (or None)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass
class FaultReport:
    fault_id: str
    component: str
    fault_class: str | None = None
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    cadence_window_s: float | None = None
    layer2_attempts: int = 0
    healed: bool = False
    has_repair_path: bool = True
    path: str = "other"
    evidence: str = ""
    source: str = ""
    silent_for_s: float | None = None
    lateness_budget_s: float | None = None
    extra: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.path not in PATHS:
            raise ValueError(f"unknown fault path: {self.path!r}")
        if self.layer2_attempts < 0:
            raise ValueError("layer2_attempts cannot be negative")

    @property
    def is_unknown_class(self):
        """Design Part 3, trigger (c): a FAIL with no pre-written repair
        path at all. Only an explicit witness statement that no repair
        path exists counts — a report that merely omits the class name
        is incomplete data, not an unknown-class fault, and is left to
        the other trigger rules."""
        return self.has_repair_path is False


def _coerce_bool(data, key, default):
    value = data.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    raise ValueError(f"field {key!r} must be a boolean, got {value!r}")


def _coerce_int(data, key, default):
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"field {key!r} must be an integer, got {value!r}")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(
                f"field {key!r} must be an integer, got {value!r} "
                "(fractional values are refused, never truncated)")
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"field {key!r} must be an integer, got {value!r}")


def _coerce_float(data, key):
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"field {key!r} must be a number, got {value!r}")
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"field {key!r} must be a number, got {value!r}")
    if not math.isfinite(result):
        raise ValueError(f"field {key!r} must be a finite number, got {value!r}")
    return result


def fault_from_dict(data):
    """Build a FaultReport from a plain dict (one JSONL line from a witness).

    Witness output is untrusted input: field types are coerced strictly
    and anything malformed raises ValueError naming the field, so one
    bad line can be isolated by the caller instead of silently changing
    meaning (a string "false" must never read as healed=True).
    """
    if not isinstance(data, dict):
        raise ValueError(f"fault report must be a JSON object, got {type(data).__name__}")
    for required in ("fault_id", "component"):
        if not isinstance(data.get(required), str) or not data[required]:
            raise ValueError(
                f"fault report field {required!r} must be a non-empty string, "
                f"got {data.get(required)!r}")
    known = {
        "fault_id", "component", "fault_class", "cadence_window_s",
        "layer2_attempts", "healed", "has_repair_path", "path", "evidence",
        "source", "silent_for_s", "lateness_budget_s",
    }
    kwargs = {
        "fault_id": data["fault_id"],
        "component": data["component"],
        "fault_class": data.get("fault_class"),
        "cadence_window_s": _coerce_float(data, "cadence_window_s"),
        "layer2_attempts": _coerce_int(data, "layer2_attempts", 0),
        "healed": _coerce_bool(data, "healed", False),
        "has_repair_path": _coerce_bool(data, "has_repair_path", True),
        "path": data.get("path", "other"),
        "evidence": data.get("evidence", ""),
        "source": data.get("source", ""),
        "silent_for_s": _coerce_float(data, "silent_for_s"),
        "lateness_budget_s": _coerce_float(data, "lateness_budget_s"),
        "first_seen": parse_ts(data.get("first_seen")),
        "last_seen": parse_ts(data.get("last_seen")),
        "extra": {k: v for k, v in data.items()
                  if k not in known and k not in ("first_seen", "last_seen")},
    }
    return FaultReport(**kwargs)
