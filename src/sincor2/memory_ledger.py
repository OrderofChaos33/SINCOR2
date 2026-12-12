"""Append-only memory ledger — memory as records, never as a rewritten file.

The failure this replaces: an assistant keeps a single memory document and
rewrites the whole thing on every pass. Each rewrite is a new version with no
provenance, two passes can silently clobber each other, and "cross-checking"
turns into comparing two prose files that disagree.

This ledger makes that impossible:

- Every fact is an immutable JSON line with its own id and a SHA-256 hash
  chained to the previous record. Nothing is edited in place.
- A correction is a NEW record that names the record it supersedes. The old
  record stays readable forever; ``active()`` resolves the chain.
- Two sources that disagree produce a conflict record, not a rewrite. Callers
  can list conflicts with ``conflicts()`` and resolve them by appending a
  correction that cites the winning evidence.
- ``freeze()`` writes a sentinel file; every append raises ``LedgerFrozen``
  until a human runs ``unfreeze()``. This is the hard stop for "stop
  rewriting memory every pass."
- ``verify()`` recomputes the whole chain and reports the first broken link,
  so tampering or a partial write is detected rather than trusted.

Storage is one JSONL file (default ``data/memory/ledger.jsonl``), safe for
append-only backups and line-oriented review. Writes take an exclusive
``flock`` so two processes cannot interleave records.

CLI::

    python -m sincor2.memory_ledger append --subject site --predicate status \
        --value '"live"' --source probe:getsincor.com
    python -m sincor2.memory_ledger verify
    python -m sincor2.memory_ledger conflicts
    python -m sincor2.memory_ledger freeze --reason "audit in progress"
    python -m sincor2.memory_ledger unfreeze
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from sincor2.data_paths import data_dir


class LedgerError(Exception):
    """Base class for ledger errors."""


class LedgerFrozen(LedgerError):
    """Raised when a write is attempted while the ledger is frozen."""


class LedgerCorrupt(LedgerError):
    """Raised when the hash chain does not verify."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _canonical(record: dict[str, Any]) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), default=str)


def _digest(record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def default_path() -> Path:
    return Path(os.environ.get("SINCOR_MEMORY_LEDGER") or data_dir() / "memory" / "ledger.jsonl")


class MemoryLedger:
    """One append-only file; every method re-reads it, so readers never cache."""

    def __init__(self, path: Optional[str | Path] = None) -> None:
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.freeze_path = self.path.with_suffix(self.path.suffix + ".frozen")

    # -- reading -----------------------------------------------------------

    def records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out: list[dict[str, Any]] = []
        with self.path.open("r", encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise LedgerCorrupt(f"line {line_no} is not JSON: {exc}") from exc
        return out

    def last_hash(self) -> Optional[str]:
        records = self.records()
        return records[-1]["hash"] if records else None

    def verify(self) -> tuple[bool, list[str]]:
        """Recompute every hash and every prev_hash link."""
        errors: list[str] = []
        prev: Optional[str] = None
        for index, record in enumerate(self.records(), start=1):
            if record.get("prev_hash") != prev:
                errors.append(f"record {index}: prev_hash does not match the previous record")
            if record.get("hash") != _digest(record):
                errors.append(f"record {index}: hash does not match its content")
            prev = record.get("hash")
        return (not errors, errors)

    def require_valid(self) -> None:
        ok, errors = self.verify()
        if not ok:
            raise LedgerCorrupt("; ".join(errors))

    def get(self, record_id: str) -> Optional[dict[str, Any]]:
        for record in self.records():
            if record.get("id") == record_id:
                return record
        return None

    def superseded_ids(self) -> set[str]:
        return {
            str(record["supersedes"])
            for record in self.records()
            if record.get("supersedes")
        }

    def active(
        self,
        subject: Optional[str] = None,
        predicate: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Facts that no later record has superseded, newest first."""
        dead = self.superseded_ids()
        rows = [
            record
            for record in self.records()
            if record.get("kind") in ("fact", "correction")
            and record.get("id") not in dead
            and (subject is None or record.get("subject") == subject)
            and (predicate is None or record.get("predicate") == predicate)
        ]
        return list(reversed(rows))

    def history(self, subject: str, predicate: str) -> list[dict[str, Any]]:
        return [
            record
            for record in self.records()
            if record.get("subject") == subject and record.get("predicate") == predicate
        ]

    def conflicts(self) -> list[dict[str, Any]]:
        """Active facts that make different claims about the same key.

        Two sources agreeing is not a conflict. Two active records with
        different values are — and the caller resolves it by appending a
        correction that names the record it supersedes, not by rewriting.
        """
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for record in self.active():
            key = (str(record.get("subject")), str(record.get("predicate")))
            grouped.setdefault(key, []).append(record)

        found: list[dict[str, Any]] = []
        for (subject, predicate), rows in sorted(grouped.items()):
            values = {_canonical(row.get("value")) for row in rows}
            if len(values) > 1:
                found.append(
                    {
                        "subject": subject,
                        "predicate": predicate,
                        "claims": [
                            {
                                "id": row.get("id"),
                                "value": row.get("value"),
                                "source": row.get("source"),
                                "ts": row.get("ts"),
                            }
                            for row in rows
                        ],
                    }
                )
        return found

    # -- writing -----------------------------------------------------------

    def is_frozen(self) -> bool:
        return self.freeze_path.exists()

    def freeze(self, reason: str = "") -> None:
        payload = {"frozen_at": _now(), "reason": reason}
        self.freeze_path.write_text(json.dumps(payload), encoding="utf-8")

    def unfreeze(self) -> None:
        if self.freeze_path.exists():
            self.freeze_path.unlink()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def append(
        self,
        *,
        subject: str,
        predicate: str,
        value: Any,
        source: str,
        kind: str = "fact",
        confidence: float = 1.0,
        supersedes: Optional[str] = None,
        episode: Optional[str] = None,
    ) -> dict[str, Any]:
        """Append one immutable record and return it.

        ``supersedes`` must name an existing record with the same subject and
        predicate; a correction that points at nothing is a typo, not a fact.
        """
        if kind not in ("fact", "episode", "correction"):
            raise ValueError(f"unknown kind: {kind}")
        if not subject or not predicate:
            raise ValueError("subject and predicate are required")
        if supersedes:
            target = self.get(supersedes)
            if target is None:
                raise ValueError(f"supersedes target not found: {supersedes}")
            if (target.get("subject"), target.get("predicate")) != (subject, predicate):
                raise ValueError("supersedes target must have the same subject and predicate")

        with self._locked():
            if self.is_frozen():
                reason = ""
                try:
                    reason = json.loads(self.freeze_path.read_text(encoding="utf-8")).get("reason", "")
                except (OSError, ValueError):
                    pass
                raise LedgerFrozen(f"ledger is frozen: {reason or 'no reason given'}")

            records = self.records()
            record: dict[str, Any] = {
                "seq": len(records) + 1,
                "id": f"ml_{uuid.uuid4().hex[:12]}",
                "ts": _now(),
                "kind": kind,
                "subject": subject,
                "predicate": predicate,
                "value": value,
                "source": source,
                "confidence": round(float(confidence), 4),
                "supersedes": supersedes,
                "prev_hash": records[-1]["hash"] if records else None,
            }
            if episode:
                record["episode"] = episode
            record["hash"] = _digest(record)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(_canonical(record) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            return record


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="memory_ledger", description=__doc__)
    parser.add_argument("--path", default=None, help="ledger path (default: data/memory/ledger.jsonl)")
    sub = parser.add_subparsers(dest="command", required=True)

    append = sub.add_parser("append", help="append one immutable record")
    append.add_argument("--subject", required=True)
    append.add_argument("--predicate", required=True)
    append.add_argument("--value", required=True, help="JSON value, e.g. '\"live\"' or '{\"usdc\": 0}'")
    append.add_argument("--source", required=True)
    append.add_argument("--kind", default="fact", choices=("fact", "episode", "correction"))
    append.add_argument("--confidence", type=float, default=1.0)
    append.add_argument("--supersedes", default=None)

    sub.add_parser("verify", help="recompute the hash chain")
    sub.add_parser("conflicts", help="list active claims that disagree")
    freeze = sub.add_parser("freeze", help="block all writes")
    freeze.add_argument("--reason", default="")
    sub.add_parser("unfreeze", help="allow writes again")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    ledger = MemoryLedger(args.path)

    if args.command == "append":
        try:
            value = json.loads(args.value)
        except json.JSONDecodeError:
            value = args.value
        try:
            record = ledger.append(
                subject=args.subject,
                predicate=args.predicate,
                value=value,
                source=args.source,
                kind=args.kind,
                confidence=args.confidence,
                supersedes=args.supersedes,
            )
        except LedgerError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(record, indent=2))
        return 0

    if args.command == "verify":
        ok, errors = ledger.verify()
        print(json.dumps({"ok": ok, "records": len(ledger.records()), "errors": errors}, indent=2))
        return 0 if ok else 1

    if args.command == "conflicts":
        print(json.dumps(ledger.conflicts(), indent=2))
        return 0

    if args.command == "freeze":
        ledger.freeze(args.reason)
        print(f"frozen: {ledger.freeze_path}")
        return 0

    if args.command == "unfreeze":
        ledger.unfreeze()
        print("unfrozen")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
