#!/usr/bin/env python3
"""Reconcile ops/schedule.yaml to the live cron board (plan v2, Item 4).

Usage:
    python ops/install_schedules.py [--desired ops/schedule.yaml]
                                    [--live <live-export.yaml>]
                                    [--emit-actions <actions.json>]
                                    [--json]

How it works:
  1. Produce a live snapshot in the same format as schedule.yaml:
         python ops/export_schedule.py <live-paths-file> /tmp/live.yaml
     (<live-paths-file> = the definition paths from the scheduler's job
     list, one per line.)
  2. Run this script. It prints a reconciliation plan:
       create  — in the file, not on the live board
       update  — on both, but a compared field differs (field-level diff)
       in_sync — identical
       drift   — on the live board, NOT in the file
     and, with --emit-actions, writes the create/update actions as JSON
     for an agent session to execute through the scheduler tools.

Hard rules, enforced by construction:
  * This script NEVER touches the live board. It has no scheduler client;
    it reads two files and writes a plan. Applying the plan is a separate,
    deliberate step through the cron tools.
  * Drift is reported, never acted on: a job that exists live but not in
    the file produces NO action of any kind. The plan vocabulary contains
    no delete and no disable-absent-job action at all.
  * System jobs (system: true) are runtime-managed. Differences on them
    are reported as drift-class information, never as create/update
    actions.
  * Idempotent: when the live snapshot equals the file, the plan is
    empty (every job in_sync) and re-running changes nothing.

Compared fields: enabled, owner, title, and schedule (kind, timezone,
every, time, dow, dom, month, and `at` for one-shot jobs). The `at`
anchor of interval jobs is excluded: it is a phase anchor the runtime
chooses at creation, so comparing it would manufacture perpetual diffs.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

_COMPARE_FIELDS = ("enabled", "owner", "title")
_SCHEDULE_COMPARE_KEYS = ("kind", "timezone", "every", "time", "dow",
                          "dom", "month")


def load_board(path: Path) -> dict[str, dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    jobs = data.get("jobs") if isinstance(data, dict) else data
    return {j["id"]: j for j in jobs}


def schedule_diffs(desired: dict, live: dict) -> list[str]:
    diffs = []
    keys = list(_SCHEDULE_COMPARE_KEYS)
    if desired.get("kind") == "runonce" or live.get("kind") == "runonce":
        keys.append("at")
    for k in keys:
        dv, lv = desired.get(k), live.get(k)
        if dv != lv:
            diffs.append(f"schedule.{k}: file={dv!r} live={lv!r}")
    return diffs


def job_diffs(desired: dict, live: dict) -> list[str]:
    diffs = []
    for f in _COMPARE_FIELDS:
        dv, lv = desired.get(f), live.get(f)
        if dv != lv:
            diffs.append(f"{f}: file={dv!r} live={lv!r}")
    diffs.extend(schedule_diffs(desired.get("schedule") or {},
                                 live.get("schedule") or {}))
    return diffs


def build_plan(desired: dict[str, dict], live: dict[str, dict]) -> dict:
    plan: dict = {"create": [], "update": [], "in_sync": [],
                  "drift": [], "system_notes": []}
    for job_id in sorted(desired):
        d = desired[job_id]
        if d.get("system"):
            if job_id not in live:
                plan["system_notes"].append(
                    f"{job_id}: in file, not on live board (system job; "
                    "runtime-managed, no action)")
            else:
                diffs = job_diffs(d, live[job_id])
                if diffs:
                    plan["system_notes"].append(
                        f"{job_id}: differs from live (system job; "
                        f"reported only): {'; '.join(diffs)}")
                else:
                    plan["in_sync"].append(job_id)
            continue
        if job_id not in live:
            plan["create"].append({"id": job_id, "job": d})
            continue
        diffs = job_diffs(d, live[job_id])
        if diffs:
            plan["update"].append({"id": job_id, "diffs": diffs, "job": d})
        else:
            plan["in_sync"].append(job_id)
    for job_id in sorted(live):
        if job_id not in desired:
            plan["drift"].append(job_id)
    return plan


def plan_actions(plan: dict) -> list[dict]:
    """The executable subset of the plan. Drift and system notes never
    produce actions — that is the no-delete/no-disable guarantee."""
    actions = []
    for c in plan["create"]:
        actions.append({"action": "add", "id": c["id"], "job": c["job"]})
    for u in plan["update"]:
        actions.append({"action": "update", "id": u["id"],
                        "diffs": u["diffs"], "job": u["job"]})
    return actions


def render_text(plan: dict) -> str:
    lines = []
    lines.append(f"CREATE ({len(plan['create'])}):")
    for c in plan["create"]:
        lines.append(f"  + {c['id']}")
    lines.append(f"UPDATE ({len(plan['update'])}):")
    for u in plan["update"]:
        lines.append(f"  ~ {u['id']}")
        for d in u["diffs"]:
            lines.append(f"      {d}")
    lines.append(f"IN SYNC ({len(plan['in_sync'])}): "
                 f"{', '.join(plan['in_sync'])}")
    lines.append(f"DRIFT — live but not in file, reported only, "
                 f"never deleted or disabled ({len(plan['drift'])}):")
    for job_id in plan["drift"]:
        lines.append(f"  ! {job_id}")
    lines.append(f"SYSTEM NOTES ({len(plan['system_notes'])}):")
    for note in plan["system_notes"]:
        lines.append(f"  # {note}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    here = Path(__file__).resolve().parent
    ap.add_argument("--desired", default=str(here / "schedule.yaml"))
    ap.add_argument("--live", required=True,
                    help="live board snapshot in schedule.yaml format "
                         "(see ops/export_schedule.py)")
    ap.add_argument("--emit-actions",
                    help="write create/update actions JSON to this path")
    ap.add_argument("--json", action="store_true",
                    help="print the plan as JSON instead of text")
    args = ap.parse_args(argv)

    desired = load_board(Path(args.desired))
    live = load_board(Path(args.live))
    plan = build_plan(desired, live)

    if args.emit_actions:
        Path(args.emit_actions).write_text(
            json.dumps(plan_actions(plan), indent=2, default=str),
            encoding="utf-8")
    if args.json:
        printable = {k: v for k, v in plan.items()}
        print(json.dumps(printable, indent=2, default=str))
    else:
        print(render_text(plan))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
