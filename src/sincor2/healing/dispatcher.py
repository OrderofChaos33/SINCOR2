"""The Layer 3 escalation dispatcher.

A dispatcher pass reads fault reports (loop-health FAILs, watchdog repair
reports, dead-man's-switch silence), applies the Part 3 trigger rules,
and — for every fault that fires — dispatches a swarm through task
contracts: diagnoser, fixer, independent verifier, plus a second
independent reviewer on money- and security-path faults. Every swarm is
claimed before work, carries a kill condition and an expiry, and is
bounded at 60 minutes wall clock. On expiry the swarm stops and parks the
fault in a safe state; an escalation nobody ran is parked by the expiry
sweep. The closing record is a verifier-signed receipt in the healing
log, never the fixer's say-so.

State is a pure fold over an append-only escalations.jsonl in the state
dir (the swarm queue's pattern): escalations are never rewritten, only
appended to. Every check-then-append section (dispatch dedupe, seat
claims) runs under an exclusive flock on the state dir, so two
overlapping dispatcher passes cannot dispatch duplicate swarms or
double-claim a seat.

The dispatcher itself fixes nothing. Fixers propose actions as DATA;
each action is bounds-checked and takes effect only through the
component adapter's effect handler. Seat owners must be four distinct
people/agents on a money/security path (three elsewhere): independence
is enforced, not assumed. After any closing receipt, the same fault
cannot re-escalate for the cooldown window, so an unhealable fault
cannot burn a swarm every pass forever.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .bounds import check_action
from .faults import MONEY_SECURITY_PATHS, parse_ts
from .log import ReceiptError, append_receipt, sign_receipt, state_hash, validate_receipt
from .triggers import evaluate_triggers

SWARM_BOUND = timedelta(minutes=60)
ESCALATION_COOLDOWN = timedelta(minutes=60)
BASE_ROLES = ("diagnoser", "fixer", "verifier")
SECOND_REVIEWER = "second_reviewer"
EXPIRY_SIGNER = "layer3-dispatcher"

# receipt_extra may annotate a receipt, never rewrite it: only these
# keys, and never a key the receipt itself carries.
RECEIPT_EXTRA_WHITELIST = frozenset({"drill"})

EVENT_TYPES = frozenset({
    "triggered", "claimed", "released", "diagnosed", "action",
    "verified", "receipt", "expired", "parked",
    "run_started", "run_aborted",
})

EVENTS_FILENAME = "escalations.jsonl"
TASKS_FILENAME = "tasks.jsonl"
LOCK_FILENAME = ".lock"


class EscalationError(Exception):
    """A dispatch, claim, or swarm run violated the dispatcher's rules."""


def utc_now():
    return datetime.now(timezone.utc)


def _iso(value):
    return value.isoformat() if isinstance(value, datetime) else value


@dataclass
class Escalation:
    escalation_id: str
    fault_id: str
    component: str
    trigger: str
    triggers: list
    path: str
    roles: list
    created_at: datetime
    deadline: datetime
    kill_condition: str
    evidence: str = ""
    status: str = "open"
    claims: dict = field(default_factory=dict)  # role -> owner
    receipt: dict | None = None
    run_active: bool = False  # a run_swarm execution holds the marker

    def to_dict(self):
        return {
            "escalation_id": self.escalation_id,
            "fault_id": self.fault_id,
            "component": self.component,
            "trigger": self.trigger,
            "triggers": list(self.triggers),
            "path": self.path,
            "roles": list(self.roles),
            "created_at": _iso(self.created_at),
            "deadline": _iso(self.deadline),
            "kill_condition": self.kill_condition,
            "evidence": self.evidence,
            "status": self.status,
        }


class Dispatcher:
    def __init__(self, state_dir, healing_log_path=None, verifier_key=None,
                 reviewer_key=None, cooldown=ESCALATION_COOLDOWN):
        self.state_dir = Path(state_dir)
        self.healing_log_path = (Path(healing_log_path) if healing_log_path
                                 else self.state_dir / "healing-log.jsonl")
        self.verifier_key = verifier_key
        self.reviewer_key = reviewer_key
        self.cooldown = cooldown

    # ------------------------------------------------------------ storage

    @property
    def events_path(self):
        return self.state_dir / EVENTS_FILENAME

    @contextmanager
    def _locked(self):
        """Exclusive flock over the state dir for a fold-check-append
        section, so dispatch and claim decisions are atomic."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with open(self.state_dir / LOCK_FILENAME, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _append_event(self, event):
        if event.get("type") not in EVENT_TYPES:
            raise EscalationError(f"unknown event type: {event.get('type')!r}")
        record = dict(event)
        record.setdefault("ts", utc_now().isoformat())
        self.state_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, sort_keys=True) + "\n"
        with open(self.events_path, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return record

    def _read_events(self):
        if not self.events_path.exists():
            return []
        events = []
        with open(self.events_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue  # torn line from a crash mid-append
        return events

    def _append_task_contract(self, contract):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        line = json.dumps(contract, sort_keys=True) + "\n"
        with open(self.state_dir / TASKS_FILENAME, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    # --------------------------------------------------------------- fold

    def _fold(self):
        escalations = {}
        for event in self._read_events():
            try:
                self._fold_one(escalations, event)
            except (KeyError, TypeError, ValueError, AttributeError):
                # A parseable but schema-incomplete line (corrupt writer,
                # partial edit) must not wedge every later fold: the
                # dispatcher's job is healing stuck things, starting
                # with its own log.
                continue
        return escalations

    def _fold_one(self, escalations, event):
        esc_id = event.get("escalation_id")
        if event.get("type") == "triggered":
            escalations[esc_id] = Escalation(
                escalation_id=esc_id,
                fault_id=event["fault_id"],
                component=event["component"],
                trigger=event["trigger"],
                triggers=list(event.get("triggers") or [event["trigger"]]),
                path=event.get("path", "other"),
                roles=list(event["roles"]),
                created_at=parse_ts(event["created_at"]),
                deadline=parse_ts(event["deadline"]),
                kill_condition=event["kill_condition"],
                evidence=event.get("evidence", ""),
            )
            return
        esc = escalations.get(esc_id)
        if esc is None:
            return
        etype = event.get("type")
        if etype == "claimed":
            # First live claim wins; a later claim line for a seat
            # already held changes nothing.
            esc.claims.setdefault(event["role"], event["owner"])
        elif etype == "released":
            if esc.claims.get(event["role"]) == event.get("owner"):
                esc.claims.pop(event["role"], None)
        elif etype == "run_started":
            esc.run_active = True
        elif etype == "run_aborted":
            esc.run_active = False
        elif etype == "receipt":
            receipt = event.get("receipt")
            if not isinstance(receipt, dict) \
                    or receipt.get("closing_state") not in (
                            "healed", "parked", "still_stuck"):
                return  # a receipt-shaped claim, not a receipt: ignore
            if self.verifier_key is not None:
                # The fold believes a receipt only when it would pass
                # the healing log's own gate.
                try:
                    validate_receipt(receipt, self.verifier_key,
                                     reviewer_key=self.reviewer_key)
                except ReceiptError:
                    return
            esc.receipt = receipt
            esc.status = receipt["closing_state"]
            esc.run_active = False
        elif etype == "expired":
            if esc.status == "open":
                esc.status = "expired"
        elif etype == "parked":
            if esc.status == "open":
                esc.status = "parked"

    def escalations(self):
        """All escalations in the state dir, folded from the event log."""
        return self._fold()

    def get(self, escalation_id):
        esc = self._fold().get(escalation_id)
        if esc is None:
            raise EscalationError(f"unknown escalation: {escalation_id}")
        return esc

    def open_escalations(self):
        return [e for e in self._fold().values() if e.status == "open"]

    def _last_receipt_at(self, escalations, fault_id):
        latest = None
        for esc in escalations.values():
            if esc.fault_id == fault_id and esc.receipt is not None:
                closed = parse_ts(esc.receipt.get("closed_at"))
                if closed is not None and (latest is None or closed > latest):
                    latest = closed
        return latest

    # ----------------------------------------------------------- dispatch

    def evaluate(self, faults, now=None):
        """Apply the trigger rules; dispatch a swarm per newly fired fault.

        Returns the list of Escalation objects created by this pass.
        A fault with an already-open escalation, or one closed inside
        the cooldown window, is not re-dispatched.
        """
        if now is None:
            now = utc_now()
        created = []
        with self._locked():
            escalations = self._fold()
            open_faults = {e.fault_id for e in escalations.values()
                           if e.status == "open"}
            for fault in faults:
                fired = evaluate_triggers(fault, now)
                if not fired or fault.fault_id in open_faults:
                    continue
                last_closed = self._last_receipt_at(escalations, fault.fault_id)
                if last_closed is not None and now - last_closed < self.cooldown:
                    continue
                roles = list(BASE_ROLES)
                if fault.path in MONEY_SECURITY_PATHS:
                    roles.append(SECOND_REVIEWER)
                deadline = now + SWARM_BOUND
                stamp = now.strftime("%Y%m%d%H%M%S")
                digest = hashlib.sha256(
                    f"{fault.fault_id}|{stamp}|{uuid.uuid4().hex}".encode("utf-8")
                ).hexdigest()[:12]
                esc_id = f"esc-{fault.fault_id}-{stamp}-{digest}"
                kill_condition = (
                    "Stop at the 60-minute deadline: park the fault in a safe "
                    "state and file the receipt; never cross a never-touch bound."
                )
                esc = Escalation(
                    escalation_id=esc_id, fault_id=fault.fault_id,
                    component=fault.component, trigger=fired[0], triggers=fired,
                    path=fault.path, roles=roles, created_at=now,
                    deadline=deadline, kill_condition=kill_condition,
                    evidence=fault.evidence,
                )
                self._append_event({
                    "type": "triggered", "escalation_id": esc_id,
                    "fault_id": fault.fault_id, "component": fault.component,
                    "trigger": fired[0], "triggers": fired, "path": fault.path,
                    "roles": roles, "created_at": _iso(now),
                    "deadline": _iso(deadline), "kill_condition": kill_condition,
                    "evidence": fault.evidence, "source": fault.source,
                })
                for role in roles:
                    self._append_task_contract({
                        "id": f"{esc_id}:{role}",
                        "escalation_id": esc_id,
                        "role": role,
                        "lane": "swarm-work",
                        "title": f"Layer 3 swarm seat {role}: {fault.component} "
                                 f"fault {fault.fault_id}",
                        "why": "Layer 2 could not heal this fault; Court's "
                               "doctrine escalates it to a swarm so the fix "
                               "never waits on him.",
                        "consumer": "Layer 3 escalation dispatcher",
                        "inputs": {"fault_id": fault.fault_id,
                                   "component": fault.component,
                                   "trigger": fired[0],
                                   "evidence": fault.evidence},
                        "done_when": "Seat work product recorded in the "
                                     "escalation event log",
                        "verify": "Independent verifier seat signs the receipt",
                        "priority": "high" if fault.path in MONEY_SECURITY_PATHS
                                    else "normal",
                        "status": "queued",
                        "kill_condition": kill_condition,
                        "expires_at": _iso(deadline),
                        "created_at": _iso(now),
                    })
                created.append(esc)
                open_faults.add(fault.fault_id)
        return created

    # ------------------------------------------------------------- claims

    def claim(self, escalation_id, role, owner, now=None):
        """Claim one swarm seat. Claim before work; one live claim per
        seat; no claims after the deadline. The fold-check-append runs
        under the state lock, so concurrent claims cannot both win."""
        if now is None:
            now = utc_now()
        with self._locked():
            esc = self.get(escalation_id)
            if esc.status != "open":
                raise EscalationError(
                    f"escalation {escalation_id} is {esc.status}, not open")
            if role not in esc.roles:
                raise EscalationError(
                    f"role {role!r} is not a seat on escalation {escalation_id}")
            if now > esc.deadline:
                raise EscalationError(
                    f"escalation {escalation_id} is past its deadline; "
                    "the swarm must stop, not start")
            holder = esc.claims.get(role)
            if holder is not None and holder != owner:
                raise EscalationError(
                    f"seat {role} on {escalation_id} already claimed by {holder}")
            self._append_event({
                "type": "claimed", "escalation_id": escalation_id,
                "role": role, "owner": owner, "ts": _iso(now),
            })
            return esc

    def release(self, escalation_id, role, owner, now=None):
        """Release a seat. Only the claim holder may release it."""
        if now is None:
            now = utc_now()
        with self._locked():
            esc = self.get(escalation_id)
            holder = esc.claims.get(role)
            if holder is None:
                raise EscalationError(
                    f"seat {role} on {escalation_id} is not claimed")
            if holder != owner:
                raise EscalationError(
                    f"seat {role} on {escalation_id} is held by {holder}, "
                    f"not {owner}")
            self._append_event({
                "type": "released", "escalation_id": escalation_id,
                "role": role, "owner": owner, "ts": _iso(now),
            })

    # --------------------------------------------------------- expiry sweep

    def sweep_expired(self, now=None):
        """Park every open escalation past its deadline and file its
        receipt. This is the design's expiry path for escalations nobody
        ran (or that were abandoned mid-run): they do not sit open
        forever, and they do not silently block re-dispatch — the
        cooldown in evaluate() governs what happens next."""
        if now is None:
            now = utc_now()
        if self.verifier_key is None:
            raise EscalationError("no verifier key configured; "
                                  "receipts cannot be signed")
        parked = []
        for candidate in self.open_escalations():
            if now <= candidate.deadline:
                continue
            with self._locked():
                # Re-fold under the lock: a concurrent sweep may have
                # parked this escalation since the candidate list was
                # built. Only the pass that finds it still open parks
                # it — and a live swarm run (run_active) is never parked
                # out from under its seats; the run's own deadline
                # checks park it, with its real actions on the receipt.
                esc = self._fold().get(candidate.escalation_id)
                if esc is None or esc.status != "open" or now <= esc.deadline:
                    continue
                if esc.run_active:
                    continue
                parked.append(self._park_expired_locked(esc, now))
        return parked

    def _park_expired_locked(self, esc, now):
        signer = esc.claims.get("verifier", EXPIRY_SIGNER)
        receipt = {
            "fault_id": esc.fault_id,
            "component": esc.component,
            "trigger": esc.trigger,
            "triggers": list(esc.triggers),
            "evidence": esc.evidence,
            "actions": [],
            "verification": {
                "method": "expiry sweep: deadline passed with the "
                          "escalation still open",
                "result": "not_run",
                "details": "parked by the Layer 3 expiry sweep",
                "verifier": signer,
            },
            "before_hash": state_hash(b""),
            "after_hash": state_hash(b""),
            "closing_state": "parked",
            "path": esc.path,
            "swarm_id": esc.escalation_id,
            "started_at": _iso(esc.created_at),
            "closed_at": _iso(now),
        }
        receipt["signature"] = sign_receipt(
            receipt, self.verifier_key, signer=signer,
            signer_role="verifier")
        if esc.path in MONEY_SECURITY_PATHS:
            reviewer = esc.claims.get(SECOND_REVIEWER, "unclaimed-reviewer")
            if reviewer == signer:
                reviewer = "unclaimed-reviewer"
            receipt["reviewer_signature"] = sign_receipt(
                receipt, self._reviewer_key(), signer=reviewer,
                signer_role=SECOND_REVIEWER)
        append_receipt(self.healing_log_path, receipt, self.verifier_key,
                       reviewer_key=self.reviewer_key)
        self._append_event({
            "type": "expired", "escalation_id": esc.escalation_id,
            "ts": _iso(now),
        })
        self._append_event({
            "type": "receipt", "escalation_id": esc.escalation_id,
            "receipt": receipt, "ts": _iso(now),
        })
        return esc

    def _close_with_receipt(self, escalation_id, receipt, now, pre_events=()):
        """Append a closing receipt and its events, atomically: under the
        state lock, re-fold and refuse if the escalation is no longer
        open, so no interleaving (expiry sweep, a second run) can ever
        produce two receipts for one escalation."""
        with self._locked():
            fresh = self._fold().get(escalation_id)
            if fresh is None or fresh.status != "open":
                raise EscalationError(
                    f"escalation {escalation_id} was closed concurrently; "
                    "refusing to write a second receipt")
            append_receipt(self.healing_log_path, receipt, self.verifier_key,
                           reviewer_key=self.reviewer_key)
            for event in pre_events:
                self._append_event(event)
            self._append_event({
                "type": "receipt", "escalation_id": escalation_id,
                "receipt": receipt, "ts": _iso(now),
            })

    # ---------------------------------------------------------- swarm run

    def _reviewer_key(self):
        return self.reviewer_key if self.reviewer_key is not None \
            else self.verifier_key

    def _validate_owners(self, esc, owners):
        for role in esc.roles:
            if not owners.get(role):
                raise EscalationError(f"no owner named for seat {role!r}")
        named = [owners[role] for role in esc.roles]
        if len(set(named)) != len(named):
            raise EscalationError(
                "swarm seats must be held by distinct owners: diagnoser, "
                "fixer, verifier (and second reviewer) are independent seats")

    def run_swarm(self, escalation_id, *, diagnoser, fixer, verifier,
                  second_reviewer=None, owners, state_probe,
                  effect_handler=None, now=None, clock=None,
                  receipt_extra=None):
        """Run one escalation's swarm in-process and close it with a
        verifier-signed receipt appended to the healing log.

        diagnoser(ctx) -> diagnosis (dict or str)
        fixer(ctx, diagnosis) -> [action, ...]; each action is DATA —
            {"kind", "description", "params"} — bounds-checked before it
            takes effect, and applied only through effect_handler.
        effect_handler(action) -> applies one bounds-checked action via
            the component adapter. Required when the fixer returns any
            action; a fixer-supplied callable is refused by bounds.
        verifier(ctx) -> {"method", "result": "pass"|"fail", "details"}
        second_reviewer(ctx) -> same shape; required on money/security
            paths, where its signature is also required on the receipt.
        state_probe() -> bytes of the component's current state, hashed
            before and after the fix for the receipt.
        clock() -> current time for mid-run deadline checks; defaults to
            the `now` snapshot. The bound is re-checked after every
            phase; crossing it parks the escalation instead of closing
            it with a stale timestamp.
        receipt_extra: annotations only (whitelist: {"drill"}); a key
            colliding with a receipt field is refused.
        """
        if now is None:
            now = utc_now()
        now_fn = clock or (lambda: now)
        if self.verifier_key is None:
            raise EscalationError("no verifier key configured; "
                                  "receipts cannot be signed")
        if receipt_extra:
            bad = set(receipt_extra) - RECEIPT_EXTRA_WHITELIST
            if bad:
                raise EscalationError(
                    f"receipt_extra keys not allowed: {sorted(bad)} "
                    "(annotations may never rewrite a receipt)")
        esc = self.get(escalation_id)
        if esc.status != "open":
            raise EscalationError(
                f"escalation {escalation_id} is {esc.status}, not open")
        needs_reviewer = esc.path in MONEY_SECURITY_PATHS
        if needs_reviewer and second_reviewer is None:
            raise EscalationError(
                "money/security-path escalation requires a second "
                "independent reviewer seat")
        self._validate_owners(esc, owners)

        # One live run per escalation: the marker is taken under the
        # state lock, so a second run_swarm — even with the same owners,
        # whose seat claims are idempotent — is refused instead of
        # double-applying effects and double-writing receipts.
        with self._locked():
            fresh = self._fold().get(escalation_id)
            if fresh is None or fresh.status != "open":
                raise EscalationError(
                    f"escalation {escalation_id} is no longer open")
            if fresh.run_active:
                raise EscalationError(
                    f"escalation {escalation_id} already has a live swarm run")
            self._append_event({
                "type": "run_started", "escalation_id": escalation_id,
                "ts": _iso(now),
            })

        before = state_hash(state_probe())
        if now > esc.deadline:
            return self._park(esc, owners, before, state_probe(), now,
                              reason="deadline passed before the swarm ran")

        claimed_roles = []
        try:
            for role in esc.roles:
                self.claim(escalation_id, role, owners[role], now=now)
                claimed_roles.append(role)

            ctx = {
                "escalation": esc, "fault_id": esc.fault_id,
                "component": esc.component, "state_dir": self.state_dir,
                "deadline": esc.deadline,
            }

            diagnosis = diagnoser(ctx)
            self._append_event({
                "type": "diagnosed", "escalation_id": escalation_id,
                "diagnosis": diagnosis if isinstance(diagnosis, str)
                else json.dumps(diagnosis, sort_keys=True, default=str),
                "by": owners["diagnoser"], "ts": _iso(now_fn()),
            })
            if now_fn() > esc.deadline:
                return self._park(esc, owners, before, state_probe(), now_fn(),
                                  reason="deadline crossed during diagnosis")

            actions_taken = []
            for action in fixer(ctx, diagnosis) or []:
                check_action(action)  # never-touch bounds, before anything runs
                if effect_handler is None:
                    raise EscalationError(
                        "fixer proposed actions but no effect_handler was "
                        "given; actions take effect only through the "
                        "component adapter")
                effect_handler(action)
                record = {"kind": action["kind"],
                          "description": action.get("description", "")}
                if action.get("params"):
                    record["params"] = action["params"]
                actions_taken.append(record)
                self._append_event({
                    "type": "action", "escalation_id": escalation_id,
                    **record, "by": owners["fixer"], "ts": _iso(now_fn()),
                })
            if now_fn() > esc.deadline:
                return self._park(esc, owners, before, state_probe(), now_fn(),
                                  reason="deadline crossed during fix")

            after_bytes = state_probe()
            verification = verifier(ctx)
            if not isinstance(verification, dict) \
                    or verification.get("result") not in ("pass", "fail"):
                raise EscalationError(
                    "verifier must return {'method', 'result': 'pass'|'fail', ...}")
            self._append_event({
                "type": "verified", "escalation_id": escalation_id,
                "method": verification.get("method", ""),
                "result": verification["result"],
                "by": owners["verifier"], "ts": _iso(now_fn()),
            })

            reviewer_verification = None
            if needs_reviewer:
                reviewer_verification = second_reviewer(ctx)
                if not isinstance(reviewer_verification, dict) \
                        or reviewer_verification.get("result") not in ("pass", "fail"):
                    raise EscalationError(
                        "second reviewer must return a pass/fail verification")
                self._append_event({
                    "type": "verified", "escalation_id": escalation_id,
                    "method": reviewer_verification.get("method", ""),
                    "result": reviewer_verification["result"],
                    "by": owners[SECOND_REVIEWER], "ts": _iso(now_fn()),
                })

            closed_at = now_fn()
            if closed_at > esc.deadline:
                return self._park(esc, owners, before, after_bytes, closed_at,
                                  reason="deadline crossed before verification "
                                         "completed; closure not backdated")

            healed = verification["result"] == "pass" and (
                reviewer_verification is None
                or reviewer_verification["result"] == "pass")
            receipt = {
                "fault_id": esc.fault_id,
                "component": esc.component,
                "trigger": esc.trigger,
                "triggers": list(esc.triggers),
                "evidence": esc.evidence,
                "actions": actions_taken,
                "verification": {
                    "method": verification.get("method", ""),
                    "result": verification["result"],
                    "details": verification.get("details", ""),
                    "verifier": owners["verifier"],
                },
                "before_hash": before,
                "after_hash": state_hash(after_bytes),
                "closing_state": "healed" if healed else "still_stuck",
                "path": esc.path,
                "swarm_id": escalation_id,
                "started_at": _iso(esc.created_at),
                "closed_at": _iso(closed_at),
            }
            if reviewer_verification is not None:
                receipt["reviewer_verification"] = {
                    "method": reviewer_verification.get("method", ""),
                    "result": reviewer_verification["result"],
                    "details": reviewer_verification.get("details", ""),
                    "reviewer": owners[SECOND_REVIEWER],
                }
            if receipt_extra:
                receipt.update(receipt_extra)
            receipt["signature"] = sign_receipt(
                receipt, self.verifier_key, signer=owners["verifier"],
                signer_role="verifier")
            if needs_reviewer:
                receipt["reviewer_signature"] = sign_receipt(
                    receipt, self._reviewer_key(),
                    signer=owners[SECOND_REVIEWER],
                    signer_role=SECOND_REVIEWER)
            self._close_with_receipt(escalation_id, receipt, closed_at)
            return receipt
        except Exception:
            # An aborted run releases every seat it claimed and clears
            # the run marker, so the escalation is runnable again
            # instead of wedged open.
            for role in claimed_roles:
                try:
                    self.release(escalation_id, role, owners[role], now=now_fn())
                except EscalationError:
                    pass
            try:
                self._append_event({
                    "type": "run_aborted", "escalation_id": escalation_id,
                    "ts": _iso(now_fn()),
                })
            except EscalationError:
                pass
            raise

    def _park(self, esc, owners, before_hash, current_bytes, now, reason):
        """Close an expired escalation as parked, with a signed receipt."""
        signer = owners.get("verifier")
        if not signer:
            raise EscalationError("cannot park without a verifier owner "
                                  "to sign the receipt")
        receipt = {
            "fault_id": esc.fault_id,
            "component": esc.component,
            "trigger": esc.trigger,
            "triggers": list(esc.triggers),
            "evidence": esc.evidence,
            "actions": [],
            "verification": {
                "method": "deadline check by dispatcher",
                "result": "not_run",
                "details": reason,
                "verifier": signer,
            },
            "before_hash": before_hash,
            "after_hash": state_hash(current_bytes),
            "closing_state": "parked",
            "path": esc.path,
            "swarm_id": esc.escalation_id,
            "started_at": _iso(esc.created_at),
            "closed_at": _iso(now),
        }
        receipt["signature"] = sign_receipt(
            receipt, self.verifier_key, signer=signer,
            signer_role="verifier")
        if esc.path in MONEY_SECURITY_PATHS:
            reviewer = owners.get(SECOND_REVIEWER)
            if not reviewer or reviewer == signer:
                raise EscalationError(
                    "money/security-path park requires a distinct second "
                    "reviewer owner")
            receipt["reviewer_signature"] = sign_receipt(
                receipt, self._reviewer_key(), signer=reviewer,
                signer_role=SECOND_REVIEWER)
        self._close_with_receipt(
            esc.escalation_id, receipt, now,
            pre_events=[{
                "type": "parked", "escalation_id": esc.escalation_id,
                "reason": reason, "ts": _iso(now),
            }])
        return receipt
