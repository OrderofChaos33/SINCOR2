"""Command line: ``python -m sincor2.swarm <command>``.

Commands
--------
``status``   derived state of the whole build (never hand-written)
``next``     the single task an agent should do now, with its full spec
``run``      execute one task's acceptance command and record the result
``close``    attest a task that has no executable acceptance command
``block``    park a task that needs a human decision
``publish``  mirror eligible tasks to the marketplace as sealed auctions
``doctor``   structural validation of the catalog graph
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from typing import List, Optional

from .catalog import load_catalog
from .ledger import EventLedger
from .publisher import Publisher
from .runner import Locked, SwarmRunner


def _status(args: argparse.Namespace) -> int:
    catalog = load_catalog()
    ledger = EventLedger()
    fold = ledger.fold()
    closed, blocked = fold.closed(), fold.blocked()
    in_flight = fold.in_flight()
    eligible = catalog.eligible(closed=closed, in_flight=in_flight, blocked=blocked)
    published = sum(1 for v in fold.tasks.values() if v.published_task_id)

    if args.json:
        print(json.dumps({
            "catalog_tasks": len(catalog),
            "events": fold.events,
            "closed": len(closed),
            "blocked": len(blocked),
            "in_flight": len(in_flight),
            "stale_claims": len(fold.stale()),
            "eligible": len(eligible),
            "published": published,
            "bounty_outstanding_axm": round(sum(t.bounty_axm for t in catalog.tasks.values()
                                                if t.key not in set(closed)), 2),
            "problems": catalog.problems,
        }, indent=2))
        return 0

    by_project = catalog.by_project()
    done_by_project = Counter(k.split("-")[0].upper() for k in closed)
    print(f"SINCOR swarm — {len(catalog)} catalog tasks, {fold.events} ledger events")
    print(f"closed {len(closed)} | blocked {len(blocked)} | in flight {len(in_flight)} | "
          f"eligible now {len(eligible)} | published {published}")
    print()
    print(f"{'product':8} {'name':38} {'done':>5} {'total':>6}")
    for pid in sorted(by_project):
        bucket = by_project[pid]
        name = bucket[0].project_name if bucket else ""
        print(f"{pid:8} {name[:38]:38} {done_by_project.get(pid, 0):5} {len(bucket):6}")
    if fold.stale():
        print()
        print("stale claims (crashed runs, reclaimable): " + ", ".join(fold.stale()[:10]))
    if catalog.problems:
        print()
        print(f"catalog problems: {len(catalog.problems)}")
        for problem in catalog.problems[:10]:
            print("  - " + problem)
    return 0


def _next(args: argparse.Namespace) -> int:
    runner = SwarmRunner()
    task = runner.next_task()
    if task is None:
        print("IDLE — no eligible task. Everything ready is either done, blocked or in flight.")
        return 0
    if args.json:
        print(json.dumps(task.to_dict(), indent=2))
        return 0
    print(f"{task.key}")
    print(f"{task.project_id} · {task.project_name} · phase={task.phase} · "
          f"effort={task.effort} · bounty={task.bounty_axm} AXM")
    print()
    print(task.title)
    print()
    print(task.description)
    if task.depends_on:
        print()
        print("depends on: " + ", ".join(task.depends_on))
    return 0


def _run(args: argparse.Namespace) -> int:
    try:
        with SwarmRunner() as runner:
            result = runner.run_once(task_key=args.task, dry_run=args.dry_run)
    except Locked as err:
        print(f"locked: {err}", file=sys.stderr)
        return 3
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.outcome in ("closed", "skipped") else 1


def _close(args: argparse.Namespace) -> int:
    with SwarmRunner() as runner:
        result = runner.attest(args.task, args.evidence, actor=args.actor)
    print(json.dumps(result.to_dict(), indent=2))
    return 0


def _block(args: argparse.Namespace) -> int:
    with SwarmRunner() as runner:
        result = runner.block(args.task, args.reason, actor=args.actor)
    print(json.dumps(result.to_dict(), indent=2))
    return 0


def _publish(args: argparse.Namespace) -> int:
    publisher = Publisher(board=args.board)
    results = publisher.publish(limit=args.limit, dry_run=not args.live, project=args.project)
    total = 0.0
    for row in results:
        total += row.bounty_axm
        line = f"{row.outcome:8} {row.task_key:42} {row.bounty_axm:6.2f} AXM"
        if row.task_id:
            line += f"  -> {row.task_id}"
        if row.detail and args.live:
            line += f"  {row.detail}"
        print(line)
    if not args.live:
        print()
        print(f"DRY RUN — {len(results)} listings composed, {total:.2f} AXM total, nothing posted. "
              "Re-run with --live to open the auctions.")
    return 0


def _doctor(args: argparse.Namespace) -> int:
    catalog = load_catalog()
    print(f"tasks: {len(catalog)}")
    print(f"bounty: {catalog.total_bounty()} AXM")
    print(f"problems: {len(catalog.problems)}")
    for problem in catalog.problems:
        print("  - " + problem)
    return 0 if not catalog.problems else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m sincor2.swarm",
                                     description="Queue-driven execution for the SINCOR build.")
    subs = parser.add_subparsers(dest="command", required=True)

    status = subs.add_parser("status", help="derived build state")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=_status)

    nxt = subs.add_parser("next", help="show the next eligible task")
    nxt.add_argument("--json", action="store_true")
    nxt.set_defaults(func=_next)

    run = subs.add_parser("run", help="execute one task's acceptance command")
    run.add_argument("--task", default=None)
    run.add_argument("--dry-run", action="store_true")
    run.set_defaults(func=_run)

    close = subs.add_parser("close", help="attest a task with evidence")
    close.add_argument("task")
    close.add_argument("--evidence", required=True)
    close.add_argument("--actor", default="attestor")
    close.set_defaults(func=_close)

    block = subs.add_parser("block", help="park a task that needs a decision")
    block.add_argument("task")
    block.add_argument("--reason", required=True)
    block.add_argument("--actor", default="operator")
    block.set_defaults(func=_block)

    publish = subs.add_parser("publish", help="mirror eligible tasks to the marketplace")
    publish.add_argument("--limit", type=int, default=10)
    publish.add_argument("--project", default=None)
    publish.add_argument("--board", default="https://getsincor.com")
    publish.add_argument("--live", action="store_true", help="actually post (allocates pool AXM)")
    publish.set_defaults(func=_publish)

    doctor = subs.add_parser("doctor", help="validate the catalog graph")
    doctor.set_defaults(func=_doctor)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
