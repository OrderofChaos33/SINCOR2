"""The runner: execute exactly one task, then exit.

Design rules that are not negotiable
------------------------------------
1. **One task per invocation.** No loops, no daemons, no re-planning. A
   runner that cannot decide what to do next cannot rewrite the plan.
2. **The acceptance command is the definition of done.** If a task has no
   ``accepts`` command it can be executed but never auto-closed — a human or
   an auditor attests with evidence. Prose acceptance criteria are not a
   gate; an exit code is.
3. **Two attempts, then blocked.** Prevents the retry loop that burns a
   month of credits on one import error.
4. **Exclusive lock via flock.** The kernel releases it when the process
   dies, so a crashed run cannot leave a stale lock behind. A second runner
   exits cleanly instead of fighting over the ledger.
5. **A stop switch.** ``.swarm/STOP`` halts everything on the next
   invocation, without needing to kill a process.
"""
from __future__ import annotations

import fcntl
import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from .catalog import Catalog, Task, load_catalog
from .ledger import EventLedger, FoldResult

MAX_ATTEMPTS = 2
DEFAULT_TIMEOUT = 1800


class RunnerError(RuntimeError):
    pass


class Locked(RunnerError):
    """Another runner holds the lock."""


@dataclass
class RunResult:
    task_key: str
    outcome: str                 # closed | attempt_failed | blocked | skipped
    exit_code: Optional[int] = None
    evidence: str = ""
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "task_key": self.task_key,
            "outcome": self.outcome,
            "exit_code": self.exit_code,
            "evidence": self.evidence,
            "reason": self.reason,
        }


def _tail(text: str, limit: int = 4000) -> str:
    text = (text or "").strip()
    return text[-limit:] if len(text) > limit else text


class SwarmRunner:
    def __init__(self, catalog: Optional[Catalog] = None,
                 ledger: Optional[EventLedger] = None,
                 lock_path: Optional[Path] = None,
                 stop_path: Optional[Path] = None,
                 workdir: Optional[Path] = None,
                 timeout: int = DEFAULT_TIMEOUT,
                 actor: str = "runner"):
        self.catalog = catalog or load_catalog()
        self.ledger = ledger or EventLedger()
        base = Path(ledger.path).parent if ledger else Path.cwd() / "state" / "swarm"
        self.lock_path = Path(lock_path) if lock_path else base / ".swarm.lock"
        self.stop_path = Path(stop_path) if stop_path else base / "STOP"
        self.workdir = Path(workdir) if workdir else Path.cwd()
        self.timeout = timeout
        self.actor = actor
        self._lock_handle = None

    # -- lock ----------------------------------------------------------
    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.lock_path.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise Locked(f"another runner holds {self.lock_path}")
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        self._lock_handle = handle

    def release(self) -> None:
        if self._lock_handle is not None:
            try:
                fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._lock_handle.close()
                self._lock_handle = None

    def __enter__(self) -> "SwarmRunner":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()

    # -- selection -----------------------------------------------------
    def stopped(self) -> bool:
        return self.stop_path.exists()

    def state(self) -> FoldResult:
        return self.ledger.fold()

    def next_task(self, fold: Optional[FoldResult] = None) -> Optional[Task]:
        fold = fold or self.state()
        eligible = self.catalog.eligible(
            closed=fold.closed(),
            in_flight=[k for k in fold.in_flight() if not fold.state(k).stale_claim],
            blocked=fold.blocked(),
        )
        # stale claims are reclaimable; report them first so a crashed run
        # does not silently park a task forever
        stale = [k for k in fold.stale() if k in self.catalog]
        for key in stale:
            if all(dep in set(fold.closed()) for dep in self.catalog.get(key).depends_on):
                return self.catalog.get(key)
        return eligible[0] if eligible else None

    # -- execution -----------------------------------------------------
    def run_once(self, task_key: Optional[str] = None, dry_run: bool = False) -> RunResult:
        if self.stopped():
            return RunResult(task_key or "-", "skipped", reason=f"stop switch present: {self.stop_path}")
        fold = self.state()
        task = self.catalog.get(task_key) if task_key else self.next_task(fold)
        if task is None:
            return RunResult("-", "skipped", reason="no eligible task")
        if task_key and task_key in fold.closed():
            return RunResult(task_key, "skipped", reason="already closed")
        if task_key and task_key in fold.blocked():
            return RunResult(task_key, "skipped", reason="blocked; clear it before re-running")
        missing = [d for d in task.depends_on if d not in set(fold.closed())]
        if missing:
            return RunResult(task.key, "skipped", reason="dependencies not closed: " + ", ".join(missing))

        if dry_run:
            return RunResult(task.key, "skipped", reason="dry run", evidence=task.accepts or "no acceptance command")

        if not task.accepts:
            # Executable, but not closable by a machine. Never fake a close.
            self.ledger.append("started", task.key, actor=self.actor,
                               note="no acceptance command; evidence required")
            return RunResult(task.key, "skipped",
                             reason="no acceptance command — execute the work, then attest with evidence")

        self.ledger.append("started", task.key, actor=self.actor, note=task.accepts)
        command = shlex.split(task.accepts)
        try:
            proc = subprocess.run(command, cwd=str(self.workdir), capture_output=True,
                                  text=True, timeout=self.timeout)
            exit_code, output = proc.returncode, (proc.stdout or "") + (proc.stderr or "")
        except subprocess.TimeoutExpired:
            exit_code, output = 124, f"timeout after {self.timeout}s"
        except FileNotFoundError as err:
            exit_code, output = 127, str(err)

        evidence = _tail(f"$ {task.accepts}\nexit={exit_code}\n{output}")
        attempts = fold.state(task.key).attempts + 1

        if exit_code == 0:
            self.ledger.append("closed", task.key, actor=self.actor, evidence=evidence,
                               note=f"acceptance passed: {task.accepts}")
            return RunResult(task.key, "closed", exit_code, evidence, "acceptance passed")

        if attempts >= MAX_ATTEMPTS:
            self.ledger.append("attempt_failed", task.key, actor=self.actor, evidence=evidence)
            self.ledger.append("blocked", task.key, actor=self.actor, evidence=evidence,
                               note=f"{attempts} failed attempts — needs a human decision")
            return RunResult(task.key, "blocked", exit_code, evidence,
                             f"{attempts} failed attempts")
        self.ledger.append("attempt_failed", task.key, actor=self.actor, evidence=evidence)
        return RunResult(task.key, "attempt_failed", exit_code, evidence,
                         f"attempt {attempts}/{MAX_ATTEMPTS}")

    # -- manual closure ------------------------------------------------
    def attest(self, task_key: str, evidence: str, actor: str = "attestor") -> RunResult:
        """Close a task that has no executable acceptance command.

        Evidence is mandatory: what was produced, where it lives, and how it
        was checked. An attestation without evidence is a closed task that
        nobody can verify, which is the failure mode this system exists to
        prevent.
        """
        if task_key not in self.catalog:
            raise RunnerError(f"unknown task: {task_key}")
        if not (evidence or "").strip():
            raise RunnerError("attestation requires --evidence")
        self.ledger.append("closed", task_key, actor=actor, evidence=_tail(evidence),
                           note="attested (no automated acceptance command)")
        return RunResult(task_key, "closed", None, _tail(evidence), "attested")

    def block(self, task_key: str, reason: str, actor: str = "operator") -> RunResult:
        if task_key not in self.catalog:
            raise RunnerError(f"unknown task: {task_key}")
        if not (reason or "").strip():
            raise RunnerError("blocking a task requires a reason")
        self.ledger.append("blocked", task_key, actor=actor, note=reason)
        return RunResult(task_key, "blocked", None, "", reason)
