"""Command line: python -m sincor2.swarm <command>

Subcommands: status, next, run, close, block, unblock, publish.
Global options --catalog-dir and --state-dir come before the subcommand and
resolve relative to the current working directory.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone

from .catalog import CatalogError, load_catalog
from .publish import PublishError, publish as publish_tasks
from .runner import FAILED, NO_ACCEPTS, NO_TASK, Refusal, Runner
from .state import claim_is_fresh

DEFAULT_CATALOG_DIR = "liveness/defi_catalog"
DEFAULT_STATE_DIR = "state/swarm"


def build_parser():
    parser = argparse.ArgumentParser(prog="sincor2.swarm")
    parser.add_argument("--catalog-dir", default=DEFAULT_CATALOG_DIR)
    parser.add_argument("--state-dir", default=DEFAULT_STATE_DIR)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status")
    sub.add_parser("next")
    sub.add_parser("run")

    p_close = sub.add_parser("close")
    p_close.add_argument("key")
    p_close.add_argument("--evidence", required=True)

    p_block = sub.add_parser("block")
    p_block.add_argument("key")
    p_block.add_argument("--reason", required=True)

    p_unblock = sub.add_parser("unblock")
    p_unblock.add_argument("key")

    p_publish = sub.add_parser("publish")
    p_publish.add_argument("--limit", type=int, default=None)
    p_publish.add_argument("--live", action="store_true")
    return parser


def _status_counts(runner, now):
    catalog = runner.catalog
    states = runner.states(now=now)
    from .state import is_startable

    per_product = {}
    for project_id, tasks in sorted(catalog.by_product().items()):
        counts = {
            "total": len(tasks),
            "closed": 0,
            "blocked": 0,
            "claimed": 0,
            "open": 0,
            "startable": 0,
        }
        for task in tasks:
            state = states[task["task_key"]]
            if state.status == "closed":
                counts["closed"] += 1
            elif state.status == "blocked":
                counts["blocked"] += 1
            elif state.status == "claimed" and claim_is_fresh(
                state, now, runner.stale_after
            ):
                counts["claimed"] += 1
            else:
                counts["open"] += 1
            if is_startable(
                catalog, states, task["task_key"], now=now,
                stale_after=runner.stale_after,
            ):
                counts["startable"] += 1
        per_product[project_id] = counts
    return per_product, states


def cmd_status(runner, now):
    per_product, states = _status_counts(runner, now)
    totals = {"total": 0, "closed": 0, "blocked": 0, "claimed": 0, "open": 0,
              "startable": 0}
    for project_id, counts in per_product.items():
        print(
            f"{project_id}: total={counts['total']} closed={counts['closed']} "
            f"blocked={counts['blocked']} claimed={counts['claimed']} "
            f"open={counts['open']} startable={counts['startable']}"
        )
        for field in totals:
            totals[field] += counts[field]
    bounty_closed = sum(
        runner.catalog.get(key).get("bounty_axm", 0)
        for key, state in states.items()
        if state.status == "closed"
    )
    print(
        f"TOTAL: total={totals['total']} closed={totals['closed']} "
        f"blocked={totals['blocked']} claimed={totals['claimed']} "
        f"open={totals['open']} startable={totals['startable']}"
    )
    print(f"bounty closed: {bounty_closed} / {runner.catalog.total_bounty} AXM")
    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        catalog = load_catalog(args.catalog_dir)
    except (CatalogError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    runner = Runner(catalog, args.state_dir)
    now = datetime.now(timezone.utc)

    try:
        if args.command == "status":
            return cmd_status(runner, now)
        if args.command == "next":
            task = runner.next_task(now=now)
            if task is None:
                print("no startable task", file=sys.stderr)
                return 1
            print(task["task_key"])
            print(json.dumps(task, indent=2, sort_keys=True))
            return 0
        if args.command == "run":
            result = runner.run(now=now)
            print(json.dumps(
                {
                    "code": result.code,
                    "task_key": result.task_key,
                    "exit_code": result.exit_code,
                    "accepts": result.accepts,
                    "message": result.message,
                },
                indent=2,
                sort_keys=True,
            ))
            if result.code in (FAILED, NO_TASK):
                return 1
            if result.code == NO_ACCEPTS:
                print(result.message, file=sys.stderr)
                return 3
            return 0
        if args.command == "close":
            runner.close(args.key, args.evidence, now=now)
            print(f"closed {args.key}")
            return 0
        if args.command == "block":
            runner.block(args.key, args.reason, now=now)
            print(f"blocked {args.key}")
            return 0
        if args.command == "unblock":
            runner.unblock(args.key, now=now)
            print(f"unblocked {args.key}")
            return 0
        if args.command == "publish":
            results = publish_tasks(
                runner, limit=args.limit, live=args.live, now=now
            )
            for payload in results:
                print(json.dumps(payload, sort_keys=True))
            print(
                f"{'published' if args.live else 'dry-run'}: {len(results)} listing(s)",
                file=sys.stderr,
            )
            return 0
    except Refusal as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except PublishError as exc:
        print(f"publish failed: {exc}", file=sys.stderr)
        return 1
    return 2
