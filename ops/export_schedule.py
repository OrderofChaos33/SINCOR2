#!/usr/bin/env python3
"""Export the live cron board to ops/schedule.yaml (schedules as code).

Usage:
    python ops/export_schedule.py <paths-file> [output-file]

<paths-file> lists, one per line, the definition-file paths of the jobs on
the LIVE board (the `path` field of each entry returned by the scheduler's
job-list call). The live list is the authority for WHICH jobs exist; each
definition file's YAML frontmatter is the authority for the job's fields
(id, title, enabled, owner, mode, schedule). Files on disk that are not on
the live board (stale definitions of removed jobs) are never included,
because they are never in the paths file.

The export is sorted by job id so diffs stay reviewable. Each job carries a
heartbeat expectation: a recurring job is late when its last run is more
than `max_lateness_intervals` (2) schedule periods old. See
ops/dead_mans_switch.py for the check that consumes this file.
"""

from __future__ import annotations

import datetime as _dt
import re
import sys
from pathlib import Path

import yaml


class _BoardDumper(yaml.SafeDumper):
    """SafeDumper that double-quotes HH:MM[:SS] strings: unquoted, YAML 1.1
    sexagesimal resolution silently reloads some of them as integers
    (e.g. '21:55:19' -> 78919), corrupting schedule times."""


def _str_representer(dumper: yaml.SafeDumper, data: str):
    style = '"' if re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", data) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_BoardDumper.add_representer(str, _str_representer)

# Nominal period lengths for calendar kinds whose true period varies.
# monthly is nominal 30 days; the dead-man's switch treats these as the
# expectation the founder set (2 intervals of lateness), not as exact
# calendar arithmetic.
CALENDAR_PERIOD_SECONDS = {
    "daily": 86_400,
    "weekly": 604_800,
    "monthly": 2_592_000,  # nominal 30d
    "yearly": 31_536_000,  # nominal 365d
}

_INTERVAL_RE = re.compile(r"^(\d+)\s*([smh])$")
_INTERVAL_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3_600}

# Schedule keys worth carrying into the export, in display order.
_SCHEDULE_KEYS = ("kind", "timezone", "every", "at", "time", "dow", "dom",
                  "month", "timing", "window")


def parse_interval_seconds(every: str) -> int:
    m = _INTERVAL_RE.match(str(every).strip())
    if not m:
        raise ValueError(f"unparseable interval: {every!r}")
    return int(m.group(1)) * _INTERVAL_UNIT_SECONDS[m.group(2)]


def period_seconds(schedule: dict) -> int | None:
    """Expected seconds between runs, or None for one-shot jobs."""
    kind = schedule.get("kind")
    if kind == "interval":
        return parse_interval_seconds(schedule["every"])
    if kind in CALENDAR_PERIOD_SECONDS:
        return CALENDAR_PERIOD_SECONDS[kind]
    return None  # runonce: no recurrence to be late against


def read_frontmatter(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise ValueError(f"{path}: no YAML frontmatter")
    _, frontmatter, _ = text.split("---", 2)
    data = yaml.safe_load(frontmatter)
    if not isinstance(data, dict) or "id" not in data:
        raise ValueError(f"{path}: frontmatter missing id")
    return data


def schedule_from_key(schedule_key: str) -> dict:
    """Rebuild a schedule dict from a compact schedule key such as
    'daily@08:00:00', 'weekly@Mon-08:21:27', 'monthly@1-08:22:00',
    'interval@12h', 'runonce@2026-12-13T09:15:00'. Used only when a job's
    definition file is not present on disk (system jobs)."""
    kind, _, rest = schedule_key.partition("@")
    schedule: dict = {"kind": kind}
    if rest.endswith("_user_current"):
        schedule["timezone"] = "@user.current"
        rest = rest[: -len("_user_current")]
    if kind == "interval":
        schedule["every"] = rest
    elif kind == "daily":
        schedule["time"] = rest
    elif kind == "weekly":
        dow, _, time = rest.partition("-")
        schedule["dow"] = [dow]
        schedule["time"] = time
    elif kind == "monthly":
        dom, _, time = rest.partition("-")
        schedule["dom"] = [int(dom)]
        schedule["time"] = time
    elif kind == "runonce":
        schedule["at"] = rest
    return schedule


def build_entry_from_key(path: Path) -> dict:
    """Fallback entry for a live job whose definition file is absent on
    disk. The filename encodes '<id>__<schedule_key>.md'; everything else
    is unknown and recorded as such, never invented."""
    stem = path.name[: -len(".md")]
    job_id, _, schedule_key = stem.partition("__")
    schedule = schedule_from_key(schedule_key)
    period = period_seconds(schedule)
    heartbeat: dict = {"max_lateness_intervals": 2}
    if period is not None:
        heartbeat["period_seconds"] = period
        heartbeat["max_lateness_seconds"] = period * 2
    return {
        "id": job_id,
        "title": None,
        "enabled": True,
        "owner": None,
        "mode": "task",
        "system": "/system-cron.d/" in str(path),
        "schedule": schedule,
        "heartbeat": heartbeat,
        "definition_path": str(path),
        "definition_on_disk": False,
        "note": ("definition file reported by the scheduler but absent on "
                 "disk; entry built from the live job list only"),
    }


def build_entry(path: Path) -> dict:
    if not path.exists():
        return build_entry_from_key(path)
    fm = read_frontmatter(path)
    schedule_in = fm.get("schedule") or {}
    schedule = {}
    for k in _SCHEDULE_KEYS:
        if k in schedule_in:
            v = schedule_in[k]
            if isinstance(v, (_dt.datetime, _dt.date)):
                v = v.isoformat()
            elif k == "time" and isinstance(v, int):
                # The definition file stored the time unquoted and YAML 1.1
                # sexagesimal resolution already turned 'HH:MM:SS' into an
                # int of total seconds; decode it back.
                v = f"{v // 3600:02d}:{(v % 3600) // 60:02d}:{v % 60:02d}"
            schedule[k] = v
    period = period_seconds(schedule)
    heartbeat: dict = {"max_lateness_intervals": 2}
    if period is not None:
        heartbeat["period_seconds"] = period
        heartbeat["max_lateness_seconds"] = period * 2
        if schedule.get("kind") in ("monthly", "yearly"):
            heartbeat["period_is_nominal"] = True
    else:
        heartbeat["period_seconds"] = None
        heartbeat["max_lateness_seconds"] = None
        heartbeat["note"] = "one-shot job; no recurrence expectation"
    entry = {
        "id": fm["id"],
        "title": fm.get("title"),
        "enabled": bool(fm.get("enabled", False)),
        "owner": fm.get("owner"),
        "mode": fm.get("mode", "task"),
        "system": "/system-cron.d/" in str(path),
        "schedule": schedule,
        "heartbeat": heartbeat,
        "definition_path": str(path),
    }
    return entry


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    paths = [line.strip() for line in Path(argv[1]).read_text().splitlines()
             if line.strip()]
    entries = [build_entry(Path(p)) for p in paths]
    entries.sort(key=lambda e: e["id"])
    ids = [e["id"] for e in entries]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate job ids in export")
    header = (
        "# SINCOR cron board — schedules as code (plan v2, Item 4).\n"
        "# Source of truth for WHAT SHOULD EXIST. Generated by\n"
        "# ops/export_schedule.py from the live scheduler board\n"
        "# (job list + each job's saved definition frontmatter).\n"
        "# Reconcile with ops/install_schedules.py; check liveness with\n"
        "# ops/dead_mans_switch.py. System jobs (system: true) are\n"
        "# runtime-managed: recorded here for visibility, never installed\n"
        "# or modified by the installer.\n"
    )
    body = yaml.dump({"version": 1, "jobs": entries}, Dumper=_BoardDumper,
                     sort_keys=False, allow_unicode=True, width=100)
    out = header + body
    if len(argv) > 2:
        Path(argv[2]).write_text(out, encoding="utf-8")
    else:
        sys.stdout.write(out)
    enabled = sum(1 for e in entries if e["enabled"])
    print(f"exported {len(entries)} jobs ({enabled} enabled, "
          f"{len(entries) - enabled} disabled, "
          f"{sum(1 for e in entries if e['system'])} system)",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
