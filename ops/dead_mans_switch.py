#!/usr/bin/env python3
"""Dead-man's switch for the cron board (plan v2, Item 4).

Flags any ENABLED job whose last run is more than 2 schedule periods old
(the heartbeat expectation recorded per job in ops/schedule.yaml), or
which has no run record at all.

Usage:
    python ops/dead_mans_switch.py --runs last-runs.json
                                   [--board ops/schedule.yaml]
                                   [--now 2026-12-13T03:00:00-06:00]
                                   [--json]

--runs is a JSON object mapping job id -> ISO 8601 timestamp of its most
recent run, e.g. {"zoho-email-watch": "2026-12-13T02:56:00-06:00"}.
Produce it from the scheduler's per-job status (last run time) or from
the scheduler run records; see ops/README.md for the procedure. This
script reads files only — it never queries or touches the live board.

Exit codes: 0 = every enabled job is inside its lateness budget;
1 = at least one enabled job is late or has no run record;
2 = input error. Disabled jobs are skipped (a disabled job is a
decision, not a failure). One-shot (runonce) jobs have no recurrence
expectation and are skipped unless their scheduled time has passed with
no run record, which is reported as a miss.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml


def parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def check(board: dict, runs: dict[str, str], now: datetime) -> dict:
    jobs = board.get("jobs") if isinstance(board, dict) else board
    late, missing, on_time, skipped = [], [], [], []
    for job in jobs:
        job_id = job["id"]
        if not job.get("enabled"):
            skipped.append({"id": job_id, "reason": "disabled"})
            continue
        hb = job.get("heartbeat") or {}
        budget = hb.get("max_lateness_seconds")
        last_raw = runs.get(job_id)
        if budget is None:
            # One-shot: a miss only if its moment passed with no run.
            at_raw = (job.get("schedule") or {}).get("at")
            if at_raw and last_raw is None and parse_ts(at_raw) < now:
                missing.append({"id": job_id,
                                "reason": "one-shot time passed, no run "
                                          "record"})
            else:
                skipped.append({"id": job_id, "reason": "one-shot"})
            continue
        if last_raw is None:
            missing.append({"id": job_id,
                            "reason": "no run record",
                            "system": bool(job.get("system"))})
            continue
        age = (now - parse_ts(last_raw)).total_seconds()
        if age > budget:
            late.append({"id": job_id, "age_seconds": int(age),
                         "budget_seconds": budget,
                         "over_by_seconds": int(age - budget),
                         "system": bool(job.get("system"))})
        else:
            on_time.append(job_id)
    return {"late": late, "missing": missing, "on_time": on_time,
            "skipped": skipped, "checked_at": now.isoformat()}


def render_text(result: dict) -> str:
    lines = [f"checked at {result['checked_at']}"]
    lines.append(f"LATE ({len(result['late'])}):")
    for e in result["late"]:
        tag = " [system]" if e.get("system") else ""
        lines.append(f"  !! {e['id']}{tag}: last run {e['age_seconds']}s "
                     f"ago, budget {e['budget_seconds']}s, over by "
                     f"{e['over_by_seconds']}s")
    lines.append(f"MISSING RUN RECORD ({len(result['missing'])}):")
    for e in result["missing"]:
        tag = " [system]" if e.get("system") else ""
        lines.append(f"  !! {e['id']}{tag}: {e['reason']}")
    lines.append(f"ON TIME ({len(result['on_time'])}): "
                 f"{', '.join(result['on_time'])}")
    lines.append(f"SKIPPED ({len(result['skipped'])}): "
                 + ", ".join(f"{s['id']} ({s['reason']})"
                             for s in result["skipped"]))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    here = Path(__file__).resolve().parent
    ap.add_argument("--board", default=str(here / "schedule.yaml"))
    ap.add_argument("--runs", required=True,
                    help="JSON map of job id -> last run ISO timestamp")
    ap.add_argument("--now", help="override 'now' (ISO 8601); defaults "
                                  "to the current UTC time")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    try:
        board = yaml.safe_load(Path(args.board).read_text(encoding="utf-8"))
        runs = json.loads(Path(args.runs).read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"input error: {exc}", file=sys.stderr)
        return 2
    now = parse_ts(args.now) if args.now else datetime.now(timezone.utc)
    result = check(board, runs, now)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(render_text(result))
    return 1 if (result["late"] or result["missing"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
