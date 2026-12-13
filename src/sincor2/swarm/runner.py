"""Stateless runner: one task per invocation.

Every mutating operation holds an exclusive flock on the state dir for the
whole read-fold-append critical section, so concurrent invocations cannot
double-claim a task.

A task NEVER closes by itself: `run` closes a task only when the task carries
an "accepts" shell command and that command exits 0. Without one, `run`
releases its claim and returns code NO_ACCEPTS; the task can then only be
closed manually, with evidence, via `close`.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import events as events_mod
from .state import DEFAULT_STALE_AFTER, claim_is_fresh, fold, is_startable

# Run result codes.
CLOSED = "CLOSED"
FAILED = "FAILED"
NO_ACCEPTS = "NO_ACCEPTS"
NO_TASK = "NO_TASK"

DEFAULT_ACCEPTS_TIMEOUT = 600  # seconds


class Refusal(Exception):
    """An operation was refused; the message names why."""


@dataclass
class RunResult:
    code: str
    task_key: str | None = None
    exit_code: int | None = None
    accepts: str | None = None
    message: str = ""


class Runner:
    def __init__(
        self,
        catalog,
        state_dir,
        stale_after=DEFAULT_STALE_AFTER,
        accepts_timeout=DEFAULT_ACCEPTS_TIMEOUT,
    ):
        self.catalog = catalog
        self.state_dir = state_dir
        self.stale_after = stale_after
        self.accepts_timeout = accepts_timeout

    # -- internal helpers -------------------------------------------------

    @staticmethod
    def _now(now):
        return now if now is not None else datetime.now(timezone.utc)

    def _fold(self, now):
        return fold(
            self.catalog,
            events_mod.read_events(self.state_dir),
            now=now,
            stale_after=self.stale_after,
        )

    def _require_task(self, task_key):
        task = self.catalog.get(task_key)
        if task is None:
            raise Refusal(f"unknown task_key: {task_key}")
        return task

    def _not_startable_reason(self, states, task_key, now):
        state = states[task_key]
        if state.status == "closed":
            return f"{task_key} is already closed"
        if state.status == "blocked":
            return f"{task_key} is blocked: {state.reason}"
        if claim_is_fresh(state, now, self.stale_after):
            return f"{task_key} has a fresh claim by {state.owner}"
        unclosed = [
            dep
            for dep in self.catalog.get(task_key).get("depends_on") or []
            if states[dep].status != "closed"
        ]
        if unclosed:
            return f"{task_key} has unclosed dependencies: {', '.join(unclosed)}"
        return f"{task_key} is not startable"

    # -- queries ----------------------------------------------------------

    def states(self, now=None):
        return self._fold(self._now(now))

    def next_task(self, now=None):
        """The single startable task, chosen deterministically by
        (project_id, depth, task_key). None when nothing is startable."""
        now = self._now(now)
        with events_mod.state_lock(self.state_dir):
            states = self._fold(now)
            candidates = [
                key
                for key in self.catalog.keys()
                if is_startable(
                    self.catalog, states, key, now=now, stale_after=self.stale_after
                )
            ]
        if not candidates:
            return None
        candidates.sort(
            key=lambda k: (
                self.catalog.get(k)["project_id"],
                self.catalog.depth(k),
                k,
            )
        )
        return self.catalog.get(candidates[0])

    # -- operations (each appends under the lock) --------------------------

    def claim(self, task_key, owner, now=None):
        now = self._now(now)
        self._require_task(task_key)
        with events_mod.state_lock(self.state_dir):
            states = self._fold(now)
            if not is_startable(
                self.catalog, states, task_key, now=now, stale_after=self.stale_after
            ):
                raise Refusal(self._not_startable_reason(states, task_key, now))
            return events_mod.append_event(
                self.state_dir,
                {
                    "type": "claimed",
                    "task_key": task_key,
                    "owner": owner,
                    "ts": now.isoformat(),
                },
            )

    def release(self, task_key, now=None):
        now = self._now(now)
        self._require_task(task_key)
        with events_mod.state_lock(self.state_dir):
            return events_mod.append_event(
                self.state_dir,
                {"type": "released", "task_key": task_key, "ts": now.isoformat()},
            )

    def close(self, task_key, evidence, via="attest", now=None):
        now = self._now(now)
        self._require_task(task_key)
        if evidence is None or not str(evidence).strip():
            raise Refusal("close requires non-empty evidence")
        with events_mod.state_lock(self.state_dir):
            states = self._fold(now)
            if states[task_key].status == "closed":
                raise Refusal(f"{task_key} is already closed")
            unclosed = [
                dep
                for dep in self.catalog.get(task_key).get("depends_on") or []
                if states[dep].status != "closed"
            ]
            if unclosed:
                raise Refusal(
                    f"cannot close {task_key}: dependencies not closed: "
                    f"{', '.join(unclosed)}"
                )
            return events_mod.append_event(
                self.state_dir,
                {
                    "type": "closed",
                    "task_key": task_key,
                    "evidence": evidence,
                    "via": via,
                    "ts": now.isoformat(),
                },
            )

    def block(self, task_key, reason, now=None):
        now = self._now(now)
        self._require_task(task_key)
        if reason is None or not str(reason).strip():
            raise Refusal("block requires a non-empty reason")
        with events_mod.state_lock(self.state_dir):
            states = self._fold(now)
            if states[task_key].status == "closed":
                raise Refusal(f"{task_key} is already closed")
            return events_mod.append_event(
                self.state_dir,
                {
                    "type": "blocked",
                    "task_key": task_key,
                    "reason": reason,
                    "ts": now.isoformat(),
                },
            )

    def unblock(self, task_key, now=None):
        now = self._now(now)
        self._require_task(task_key)
        with events_mod.state_lock(self.state_dir):
            states = self._fold(now)
            if states[task_key].status == "closed":
                raise Refusal(f"{task_key} is already closed")
            return events_mod.append_event(
                self.state_dir,
                {"type": "unblocked", "task_key": task_key, "ts": now.isoformat()},
            )

    def record_published(self, task_key, market_task_id, now=None):
        now = self._now(now)
        self._require_task(task_key)
        with events_mod.state_lock(self.state_dir):
            return events_mod.append_event(
                self.state_dir,
                {
                    "type": "published",
                    "task_key": task_key,
                    "market_task_id": market_task_id,
                    "seed_key": task_key,
                    "ts": now.isoformat(),
                },
            )

    # -- run ---------------------------------------------------------------

    def run(self, task_key=None, owner="runner", now=None):
        """Claim one task and run its accepts command, if it has one.

        Returns a RunResult with code CLOSED, FAILED, NO_ACCEPTS, or NO_TASK.
        Raises Refusal when a named task is not startable.
        """
        now = self._now(now)
        if task_key is None:
            task = self.next_task(now=now)
            if task is None:
                return RunResult(code=NO_TASK, message="no startable task")
            task_key = task["task_key"]
        else:
            task = self._require_task(task_key)
        self.claim(task_key, owner, now=now)

        accepts = task.get("accepts")
        if not accepts:
            self.release(task_key, now=now)
            return RunResult(
                code=NO_ACCEPTS,
                task_key=task_key,
                message=(
                    f"{task_key} has no accepts command; it can only be "
                    "closed manually with evidence (close --evidence ...)"
                ),
            )

        try:
            proc = subprocess.run(
                accepts,
                shell=True,
                timeout=self.accepts_timeout,
                capture_output=True,
                text=True,
            )
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            exit_code = -1

        with events_mod.state_lock(self.state_dir):
            events_mod.append_event(
                self.state_dir,
                {
                    "type": "run",
                    "task_key": task_key,
                    "accepts": accepts,
                    "exit_code": exit_code,
                    "ts": self._now(None).isoformat(),
                },
            )
        if exit_code == 0:
            self.close(
                task_key,
                evidence=f"accepts command exited 0: {accepts}",
                via="accepts",
                now=now,
            )
            return RunResult(
                code=CLOSED, task_key=task_key, exit_code=0, accepts=accepts,
                message=f"{task_key} closed via accepts",
            )
        self.release(task_key, now=now)
        return RunResult(
            code=FAILED, task_key=task_key, exit_code=exit_code, accepts=accepts,
            message=f"{task_key} accepts command exited {exit_code}; claim released",
        )
