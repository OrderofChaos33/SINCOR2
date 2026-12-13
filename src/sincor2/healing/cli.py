"""CLI for the Layer 3 escalation dispatcher.

  python -m sincor2.healing scan  --state-dir DIR --faults FAULTS.jsonl
                                  --healing-log LOG [--now ISO]
      One dispatcher pass: read fault reports (one JSON object per line),
      dispatch a swarm for every fault whose trigger fires, print one JSON
      line per new escalation. Deduped against open escalations in the
      state dir, so a 5m cron can run it unconditionally.

  python -m sincor2.healing status --state-dir DIR
      Print every escalation in the state dir with its status.

  python -m sincor2.healing expire --state-dir DIR --healing-log LOG
                                   --key-file FILE [--now ISO]
      Expiry sweep: park every open escalation past its 60-minute bound
      and file its receipt.

Fault files are untrusted witness output: a malformed line never kills
the pass — it is reported as an {"error": ...} line and the remaining
faults are still evaluated.

  python -m sincor2.healing drill --base-dir DIR --healing-log LOG
                                  --key-file FILE [--now ISO]
      Live-fire drill in test scope (see drill.py).

The verifier key comes from --key-file or the SINCOR_HEALING_VERIFIER_KEY
environment variable. `scan` never signs anything (it only dispatches);
`drill` needs a key to sign its receipt.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from .dispatcher import Dispatcher
from .drill import run_drill
from .faults import fault_from_dict, parse_ts


def _load_key(args):
    if getattr(args, "key_file", None):
        return Path(args.key_file).read_bytes().strip()
    env = os.environ.get("SINCOR_HEALING_VERIFIER_KEY")
    return env.encode("utf-8") if env else None


def _load_reviewer_key(args):
    if getattr(args, "reviewer_key_file", None):
        return Path(args.reviewer_key_file).read_bytes().strip()
    env = os.environ.get("SINCOR_HEALING_REVIEWER_KEY")
    return env.encode("utf-8") if env else None


def _now(args):
    if getattr(args, "now", None):
        return parse_ts(args.now)
    return datetime.now(timezone.utc)


def _emit(out, obj):
    line = json.dumps(obj, sort_keys=True) + "\n"
    if out is not None:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(line)
    else:
        sys.stdout.write(line)


def main(argv=None, out=None):
    parser = argparse.ArgumentParser(prog="sincor2.healing")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan")
    p_scan.add_argument("--state-dir", required=True)
    p_scan.add_argument("--faults", required=True)
    p_scan.add_argument("--healing-log", required=True)
    p_scan.add_argument("--key-file")
    p_scan.add_argument("--now")

    p_status = sub.add_parser("status")
    p_status.add_argument("--state-dir", required=True)

    p_expire = sub.add_parser("expire")
    p_expire.add_argument("--state-dir", required=True)
    p_expire.add_argument("--healing-log", required=True)
    p_expire.add_argument("--key-file")
    p_expire.add_argument("--reviewer-key-file")
    p_expire.add_argument("--now")

    p_drill = sub.add_parser("drill")
    p_drill.add_argument("--base-dir", required=True)
    p_drill.add_argument("--healing-log", required=True)
    p_drill.add_argument("--key-file")
    p_drill.add_argument("--now")

    args = parser.parse_args(argv)
    now = _now(args)
    if out is not None:
        Path(out).touch(exist_ok=True)

    if args.command == "scan":
        dispatcher = Dispatcher(args.state_dir,
                                healing_log_path=args.healing_log,
                                verifier_key=_load_key(args))
        faults = []
        with open(args.faults, "r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    faults.append(fault_from_dict(json.loads(line)))
                except (ValueError, TypeError) as exc:
                    _emit(out, {"error": f"faults line {lineno}: {exc}",
                                "line": lineno})
        for esc in dispatcher.evaluate(faults, now=now):
            _emit(out, esc.to_dict())
        return 0

    if args.command == "status":
        dispatcher = Dispatcher(args.state_dir)
        for esc in dispatcher.escalations().values():
            _emit(out, esc.to_dict())
        return 0

    if args.command == "expire":
        key = _load_key(args)
        if key is None:
            parser.error("expire needs a verifier key (--key-file or "
                         "SINCOR_HEALING_VERIFIER_KEY)")
        dispatcher = Dispatcher(args.state_dir,
                                healing_log_path=args.healing_log,
                                verifier_key=key,
                                reviewer_key=_load_reviewer_key(args))
        for esc in dispatcher.sweep_expired(now=now):
            _emit(out, {"parked": esc.escalation_id, "fault_id": esc.fault_id})
        return 0

    if args.command == "drill":
        key = _load_key(args)
        if key is None:
            parser.error("drill needs a verifier key (--key-file or "
                         "SINCOR_HEALING_VERIFIER_KEY)")
        receipt = run_drill(args.base_dir, healing_log_path=args.healing_log,
                            verifier_key=key, now=now)
        _emit(out, receipt)
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
