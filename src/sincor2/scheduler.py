"""SINCOR2 Central Scheduler — the single owner of all in-app APScheduler jobs.

Consolidated (2026-10-11, one-scheduler): this module is the ONLY place that
creates an APScheduler instance. The 8 standalone ``*_scheduler.py`` modules are
job-function libraries now — they no longer create schedulers of their own.

Canonical defaults live in SCHEDULER_DEFAULTS below, defined once. They equal
the previously effective production behavior, with two deliberate fixes:
outreach is registered exactly ONCE (the old setup ran it 2x per 2h), and
per P1 audit #9 the send/publish jobs (outreach_cycle, content_cycle,
launch_cycle) default OFF and require explicit env opt-in (fail closed).

STREAM C (2026-10-12): effect-tier classification lives in
``sincor2.scheduler_tiers``; Tier 2/3 jobs are wrapped at the scheduling layer
only (kill-switch SCHEDULER_EFFECTS_PAUSED, draft mode
SCHEDULER_REQUIRE_APPROVAL, hourly idempotency keys via
``sincor2.scheduler_idempotency``). Send logic itself is never touched.
"""
from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("sincor2.scheduler")

from sincor2.scheduler_ledger import wrap_with_ledger  # noqa: E402

try:
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.interval import IntervalTrigger
    from apscheduler.triggers.date import DateTrigger
    from apscheduler.triggers.cron import CronTrigger
    HAS_APSCHEDULER = True
except ImportError:
    HAS_APSCHEDULER = False
    BackgroundScheduler = None  # type: ignore

from sincor2.scheduler_guards import guarded_run

_scheduler: Optional[BackgroundScheduler] = None
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


# ---------------------------------------------------------------------------
# Canonical scheduler defaults — defined once.
#
# These equal the previously EFFECTIVE production behavior, with one deliberate
# fix: outreach runs exactly 1x per 2h (the old setup double-fired outreach).
# Do not change a default here without a founder decision — these gate live
# outbound (outreach/subscription emails), trading (polyclaw), and audits.
# ---------------------------------------------------------------------------
SCHEDULER_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "daily_ops": {
        "name": "SINCOR Daily Ops",
        "env_enabled": "DAILY_OPS_ENABLED",
        "enabled": True,
        "kind": "interval",
        "env_interval_hours": "DAILY_OPS_INTERVAL_HOURS",
        "interval_hours": 24,
        "startup_delay_sec": 120,
        "max_instances": 1,
    },
    "sadas_scan": {
        "name": "SADAS",
        "env_enabled": "SADAS_ENABLED",
        "enabled": True,
        "kind": "interval",
        "env_interval_minutes": "SADAS_INTERVAL_MINUTES",
        "interval_minutes": 15,
        "startup_delay_sec": 90,
        "max_instances": 1,
    },
    "outreach_cycle": {
        "name": "SINCOR Outreach Cycle",
        "env_enabled": "OUTREACH_ENABLED",
        # P1 audit #9 (fail closed): send/publish jobs default OFF and require
        # explicit env opt-in. This entry is the single owner of outreach —
        # it replaces the old outreach_scheduler.py standalone scheduler,
        # which double-fired the same cycle.
        "enabled": False,
        "kind": "interval",
        "env_interval_hours": "OUTREACH_INTERVAL_HOURS",
        "interval_hours": 2,
        "startup_delay_sec": 45,
        "max_instances": 1,
    },
    "content_cycle": {
        "name": "SINCOR Content Agent",
        "env_enabled": "CONTENT_AGENT_ENABLED",
        # P1 audit #9 (fail closed): default OFF, explicit opt-in required.
        "enabled": False,
        "kind": "interval",
        "env_interval_hours": "CONTENT_AGENT_INTERVAL_HOURS",
        "interval_hours": 48,
        "max_instances": 1,
    },
    "launch_cycle": {
        "name": "SINCOR Launch Content",
        "env_enabled": "LAUNCH_OPS_ENABLED",
        # P1 audit #9 (fail closed): default OFF, explicit opt-in required.
        "enabled": False,
        "kind": "interval",
        "env_interval_hours": "LAUNCH_OPS_INTERVAL_HOURS",
        "interval_hours": 24,
        "max_instances": 1,
    },
    "recursive_optimizer": {
        "name": "SINCOR2 Recursive Self-Optimizer",
        "env_enabled": "RECURSIVE_OPTIMIZER_ENABLED",
        "enabled": True,
        # ON-but-gated: the job is registered and fires, but is a no-op
        # unless the optimizer itself is enabled (see _recursive_optimizer_job).
        "kind": "interval",
        "env_interval_hours": "RECURSIVE_OPT_INTERVAL_HOURS",
        "interval_hours": 6,
        "max_instances": 1,
    },
    "subscription_reminders": {
        "name": "SINCOR Subscription Renewal Reminders",
        "env_enabled": "SUBSCRIPTION_REMINDER_ENABLED",
        "enabled": True,
        "kind": "cron",
        "env_hour": "SUBSCRIPTION_REMINDER_HOUR",
        "env_minute": "SUBSCRIPTION_REMINDER_MINUTE",
        "hour": 10,
        "minute": 0,
        "timezone": "UTC",
        "max_instances": 1,
    },
    "polyclaw_scan": {
        "name": "Polyclaw Trading Scan",
        "env_enabled": "POLYCLAW_ENABLED",
        "enabled": True,
        # Dry-run posture by default: POLYCLAW_LIVE stays default false;
        # private-key handling is untouched by this consolidation.
        "kind": "interval",
        "env_interval_seconds": "POLYCLAW_CYCLE_INTERVAL_SEC",
        "interval_seconds": 120,
        "coalesce": True,
        "max_instances": 1,
    },
    "compliance_checks": {
        "name": "SINCOR Compliance Monitor",
        "env_enabled": "COMPLIANCE_MONITOR_ENABLED",
        "enabled": False,
        "kind": "interval",
        "interval_minutes": 30,
        "misfire_grace_time": 300,
        "max_instances": 1,
    },
    "launch_review_notify": {
        "name": "SINCOR Launch Review Daily Reminder",
        "env_enabled": "LAUNCH_REVIEW_REMINDER_ENABLED",
        "enabled": False,
        # Additionally hard-disabled at module level in launch_review_notify.py
        # (_HARD_DISABLE_REMINDER_EMAILS) per operator request.
        "kind": "cron",
        "env_hour": "LAUNCH_REVIEW_REMINDER_HOUR",
        "env_minute": "LAUNCH_REVIEW_REMINDER_MINUTE",
        "hour": 9,
        "minute": 15,
        "timezone_env": "LAUNCH_OPS_TIMEZONE",
        "timezone": "America/Chicago",
        "max_instances": 1,
    },
    "partner_notify": {
        "name": "SINCOR Partner Outreach Reminder",
        "env_enabled": "PARTNER_OUTREACH_ENABLED",
        "enabled": False,
        "kind": "cron",
        "env_hour": "PARTNER_OUTREACH_REMINDER_HOUR",
        "env_minute": "PARTNER_OUTREACH_REMINDER_MINUTE",
        "hour": 8,
        "minute": 30,
        "timezone": "America/Chicago",
        "max_instances": 1,
    },
    "activity_engine_cycle": {
        "name": "AXM Activity Engine Cycle",
        "env_enabled": "ACTIVITY_ENGINE_ENABLED",
        "enabled": True,
        # Gasless ledger-only auction loop: posts sealed auctions, advances
        # commit -> reveal -> close -> settle. Fires every 2 minutes with a
        # 60s boot cycle (same cadence as the pre-consolidation registration).
        "kind": "interval",
        "env_interval_minutes": "ACTIVITY_ENGINE_INTERVAL_MINUTES",
        "interval_minutes": 2,
        "startup_delay_sec": 60,
        # The engine intentionally fires every 2 minutes; the Tier 2
        # idempotency guard dedupes per 2-minute bucket (not the default
        # hourly bucket) so the loop cadence survives while double-fires
        # within the same window are still skipped.
        "idempotency_minutes": 2,
        "max_instances": 1,
    },
    "sales_reply_responder": {
        "name": "SINCOR Sales Reply Responder",
        "env_enabled": "REPLY_RESPONDER_ENABLED",
        "enabled": False,
        # Court SLA (2026-12-24): intelligent in-thread replies within 5
        # minutes of any inbound reply. Polls Zoho IMAP every 2 minutes;
        # no-op with status=no_imap until IMAP is enabled on the account.
        "kind": "interval",
        "env_interval_minutes": "REPLY_RESPONDER_INTERVAL_MINUTES",
        "interval_minutes": 2,
        "startup_delay_sec": 75,
        "idempotency_minutes": 2,
        "max_instances": 1,
    },
    "lead_capture_cycle": {
        "name": "SINCOR Lead Capture",
        "env_enabled": "LEAD_CAPTURE_ENABLED",
        # Court (2026-12-25): capture must go UP, not stop. Capturing is
        # inbound-only (public sources); it never sends email. Sending to
        # new leads still needs OUTREACH_ALLOW_DISCOVERED=true.
        "enabled": True,
        "kind": "interval",
        "env_interval_hours": "LEAD_CAPTURE_INTERVAL_HOURS",
        "interval_hours": 2,
        "startup_delay_sec": 150,
        "max_instances": 1,
    },
}

CANONICAL_JOB_IDS: List[str] = list(SCHEDULER_DEFAULTS.keys())


def _ensure_path() -> None:
    root = str(_PROJECT_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)


def _safe_run(name: str, func: Callable[[], Any]) -> None:
    try:
        _ensure_path()
        result = func()
        if result is not None:
            logger.info("[SCHEDULER] %s completed: %s", name, result)
    except Exception as e:
        logger.error("[SCHEDULER] %s failed: %s", name, e, exc_info=True)


def _is_enabled(job_id: str) -> bool:
    spec = SCHEDULER_DEFAULTS[job_id]
    default = "true" if spec["enabled"] else "false"
    # P1 audit #9: use the canonical explicit-opt-in truthy set from
    # sincor2.comms_gating ("1"/"true"/"yes", case-insensitive) so the
    # scheduler layer agrees with the comms layer on what counts as opted in.
    from sincor2.comms_gating import _truthy

    return _truthy(os.environ.get(spec["env_enabled"], default))


def _dispatch_job(job_id: str, startup: bool = False) -> None:
    """Module-level job entrypoint (STREAM B).

    Lambdas/closures cannot be serialized into the durable SQLAlchemyJobStore,
    so the central registry dispatches through this importable function by job
    id. The ledger wrap happens here at run time so the ledger singleton
    resolves lazily (and stays in-memory when no DB is configured).
    """
    spec = SCHEDULER_DEFAULTS[job_id]
    name = spec["name"] + (" (startup)" if startup else "")
    # Wrapper composition (B + C + D), outside in:
    #   _safe_run -> ledger -> effect guard (kill-switch/approval/idempotency)
    #     -> timeout + circuit breaker -> job func.
    # The lambda is created at RUN time only; the registered entrypoint stays
    # the picklable module-level _dispatch_job (STREAM B requirement).
    # The breaker wraps the raw job func so only real executions (not
    # guard-skips) count toward consecutive failures.
    _safe_run(
        name,
        wrap_with_ledger(
            job_id,
            _wrap_job(job_id, lambda: guarded_run(job_id, name, _JOB_FUNCS[job_id])),
        ),
    )


# ---------------------------------------------------------------------------
# Tier 2/3 scheduling-layer guard (STREAM C).
#
# Wraps ONLY the scheduling layer: kill-switch, require_approval draft mode,
# and idempotency check-before-act. The underlying send logic
# (outreach_engine.run_cycle, email senders, polyclaw executors) is untouched
# — the wrapper either invokes the job function unchanged or skips it
# entirely. Tier 0/1 jobs are returned unwrapped.
# ---------------------------------------------------------------------------

_NOT_ATTEMPTED_STATUSES = frozenset({
    "no_postal_address", "no_resend_key", "no_yelp_key", "resend_not_installed",
    "no_imap", "imap_login_failed", "imap_unreachable", "no_zoho_creds",
    "no_anthropic_key", "no_postgres", "cycle_error",
})


def _effect_guard(job_id: str, func: Callable[[], None]) -> Callable[[], None]:
    from sincor2 import scheduler_idempotency as idem
    from sincor2 import scheduler_tiers

    tier = scheduler_tiers.job_tier(job_id)
    if tier < scheduler_tiers.TIER_OUTBOUND:
        return func  # Tier 0/1: no guard needed

    tier_label = scheduler_tiers.tier_name(tier)

    def guarded() -> None:
        run_id = idem.new_run_id()
        now = idem.utcnow()

        if scheduler_tiers.effects_paused():
            logger.warning(
                "[SCHEDULER] %s (tier %s) skipped: SCHEDULER_EFFECTS_PAUSED=true",
                job_id,
                tier_label,
            )
            return

        if scheduler_tiers.require_approval():
            idem.record_intent(
                job_id,
                run_id,
                f"{SCHEDULER_DEFAULTS[job_id]['name']} cycle invoked "
                f"{func.__name__}() — outbound effects withheld pending approval",
            )
            logger.info(
                "[SCHEDULER] %s (tier %s) draft-only: SCHEDULER_REQUIRE_APPROVAL=true, "
                "intent recorded, effect function not invoked",
                job_id,
                tier_label,
            )
            return

        # Idempotency: dedupe per job-configured bucket (default hourly).
        # Jobs that intentionally fire sub-hourly (e.g. the 2-minute
        # activity engine loop) set "idempotency_minutes" in their
        # SCHEDULER_DEFAULTS spec so the guard dedupes double-fires within
        # the same cadence window without throttling the intended rate.
        bucket_minutes = SCHEDULER_DEFAULTS[job_id].get("idempotency_minutes", 60)
        key = idem.make_key(job_id, now, bucket_minutes=bucket_minutes)
        if idem.already_done(key):
            logger.info("[SCHEDULER] %s idempotent skip (key %s)", job_id, key)
            return

        result = func()
        # A cycle that could not even attempt its work (missing postal
        # address, keys, client) must not consume the slot: leave the key
        # unmarked so the next fire retries instead of waiting a full
        # cadence window (seen 2026-12-23: aborted outreach run swallowed
        # the 02:43Z boot cycle).
        if isinstance(result, dict) and result.get("status") in _NOT_ATTEMPTED_STATUSES:
            logger.warning(
                "[SCHEDULER] %s did not run (status=%s); idempotency key %s left open",
                job_id, result.get("status"), key)
            return
        idem.mark_done(key)

    guarded.__name__ = f"guarded_{func.__name__}"
    return guarded


def _wrap_job(job_id: str, func: Callable[[], None]) -> Callable[[], None]:
    """Apply the Stream C scheduling-layer guard (Tier 2/3 only)."""
    return _effect_guard(job_id, func)


# ---------------------------------------------------------------------------
# Job functions (scheduling-owned wrappers). Domain logic lives in the
# per-domain modules; imports stay lazy so registration never pulls heavy
# deps at boot.
# ---------------------------------------------------------------------------

def _daily_ops_job() -> None:
    # WREN PR 4: purge expired, never-fulfilled x402 challenges in this
    # existing daily cycle (no new job). Guarded so a purge failure can
    # never take daily ops down with it.
    try:
        from sincor2.x402_payments import purge_expired_challenges
        purged = purge_expired_challenges()
        if purged:
            logger.info("[DAILY_OPS] purged %d expired x402 challenges",
                        purged)
    except Exception:
        logger.exception("[DAILY_OPS] expired-challenge purge failed")
    from sincor2.daily_ops import run_daily
    include_buyers = (
        os.environ.get("DAILY_OPS_BUYERS_WEEKLY", "true").lower() == "true"
        and datetime.now().weekday() == 6
    )
    report = run_daily(include_buyers=include_buyers)
    alerts = report.get("wallet_watch", {}).get("alerts", [])
    if alerts:
        logger.warning("[DAILY_OPS] Wallet alerts: %s", alerts)


def _sadas_job() -> None:
    from sincor2.sadas_orchestrator import run_sadas_scheduled_cycle
    anomalies = run_sadas_scheduled_cycle()
    if anomalies:
        logger.info("[SADAS] Discovered %d alpha opportunities", len(anomalies))


def _outreach_job() -> dict:
    from sincor2.outreach_engine import get_outreach_engine
    engine = get_outreach_engine()
    result = engine.run_cycle()
    logger.info("[OUTREACH] Cycle result: %s", result)
    return result if isinstance(result, dict) else {"status": "ok"}


def _sales_reply_responder_job() -> dict:
    from sincor2.sales_reply_responder import ensure_log_at_boot, poll_once
    ensure_log_at_boot()
    result = poll_once()
    logger.info("[REPLY] Responder result: %s", result)
    return result if isinstance(result, dict) else {"status": "ok"}


def _lead_capture_job() -> dict:
    from sincor2.lead_capture import capture_cycle
    result = capture_cycle()
    logger.info("[CAPTURE] Cycle result: %s", result)
    return result if isinstance(result, dict) else {"status": "ok"}


def _content_agent_job() -> None:
    from sincor2.content_agent import run_autonomous_cycle
    run_autonomous_cycle()


def _launch_content_job() -> None:
    from launch_content_engine.run_cycle import run_once
    from launch_content_engine.review_queue import list_drafts
    pipelines = ["agent_spotlight", "onchain_stats", "build_log", "referral_cta", "seo_compare"]
    ids: List[str] = []
    for pipe in pipelines:
        ids.extend(run_once(pipe))
    pending = len(list_drafts("pending"))
    logger.info("[LAUNCH_OPS] Content cycle: %d new drafts, %d pending review", len(ids), pending)
    if os.environ.get("LAUNCH_REVIEW_REMINDER_AFTER_CYCLE", "false").lower() == "true":
        from sincor2.launch_review_notify import send_launch_review_reminder
        send_launch_review_reminder()


def _recursive_optimizer_job() -> None:
    from sincor2.recursive_optimizer import get_recursive_optimizer
    opt = get_recursive_optimizer()
    if opt.enabled:
        opt.run_optimization_cycle()
    else:
        logger.debug("[RECURSIVE_OPT] Skipped (disabled)")


def _subscription_reminders_job() -> None:
    from sincor2.subscription_scheduler import _send_renewal_reminders
    _send_renewal_reminders()


def _polyclaw_scan_job() -> None:
    from sincor2.polyclaw_scheduler import run_polyclaw_cycle
    run_polyclaw_cycle()


def _compliance_checks_job() -> None:
    from sincor2.compliance_monitor import run_all_checks
    run_all_checks()


def _launch_review_notify_job() -> None:
    from sincor2.launch_review_notify import send_launch_review_reminder
    send_launch_review_reminder()


def _partner_notify_job() -> None:
    from sincor2.partner_outreach_notify import send_partner_outreach_reminder
    send_partner_outreach_reminder()


def _activity_engine_job() -> None:
    from sincor2.activity_engine import run_cycle
    summary = run_cycle()
    logger.info(
        "[ACTIVITY] cycle: posted=%d settled=%d expired=%d in_flight=%d fees=%.4f",
        len(summary["posted"]), len(summary["settled"]),
        len(summary["expired"]), summary["in_flight"], summary["fees_axm"])


_JOB_FUNCS: Dict[str, Callable[[], None]] = {
    "daily_ops": _daily_ops_job,
    "sadas_scan": _sadas_job,
    "outreach_cycle": _outreach_job,
    "sales_reply_responder": _sales_reply_responder_job,
    "lead_capture_cycle": _lead_capture_job,
    "content_cycle": _content_agent_job,
    "launch_cycle": _launch_content_job,
    "recursive_optimizer": _recursive_optimizer_job,
    "subscription_reminders": _subscription_reminders_job,
    "polyclaw_scan": _polyclaw_scan_job,
    "compliance_checks": _compliance_checks_job,
    "launch_review_notify": _launch_review_notify_job,
    "partner_notify": _partner_notify_job,
    "activity_engine_cycle": _activity_engine_job,
}


def _add_job(
    sched: BackgroundScheduler,
    job_id: str,
    registered: List[str],
) -> None:
    """Register one canonical job (interval or cron) from SCHEDULER_DEFAULTS."""
    spec = SCHEDULER_DEFAULTS[job_id]
    name = spec["name"]
    kwargs: Dict[str, Any] = {
        "id": job_id,
        "name": name,
        "replace_existing": True,
        "max_instances": spec.get("max_instances", 1),
        # STREAM B: misfire_grace_time + coalesce on ALL interval/cron jobs.
        "coalesce": spec.get("coalesce", True),
        "misfire_grace_time": spec.get("misfire_grace_time", 300),
    }
    if spec["kind"] == "interval":
        if "interval_hours" in spec:
            hours = float(os.environ.get(spec["env_interval_hours"], str(spec["interval_hours"])))
            trigger = IntervalTrigger(hours=hours)
        elif "interval_minutes" in spec:
            env_key = spec.get("env_interval_minutes")
            raw = os.environ.get(env_key, str(spec["interval_minutes"])) if env_key else str(spec["interval_minutes"])
            trigger = IntervalTrigger(minutes=int(raw))
        else:
            seconds = int(os.environ.get(spec["env_interval_seconds"], str(spec["interval_seconds"])))
            trigger = IntervalTrigger(seconds=seconds)
    else:  # cron
        hour = int(os.environ.get(spec["env_hour"], str(spec["hour"])))
        minute = int(os.environ.get(spec["env_minute"], str(spec["minute"])))
        tz = os.environ.get(spec.get("timezone_env", ""), "") or spec["timezone"]
        trigger = CronTrigger(hour=hour, minute=minute, timezone=tz)
    # _dispatch_job (not a lambda): picklable for the durable SQLAlchemyJobStore.
    # All wrapper composition (ledger / effect guard / timeout+breaker) happens
    # inside _dispatch_job at RUN time, so the registered entrypoint stays
    # importable and serializable.
    sched.add_job(_dispatch_job, args=(job_id,), trigger=trigger, **kwargs)

    startup_delay = spec.get("startup_delay_sec")
    if startup_delay:
        sched.add_job(
            _dispatch_job,
            args=(job_id, True),
            trigger=DateTrigger(run_date=datetime.now() + timedelta(seconds=startup_delay)),
            id=f"{job_id}_startup",
            replace_existing=True,
        )
    registered.append(job_id)


def _register_jobs(sched: BackgroundScheduler) -> List[str]:
    jobs_registered: List[str] = []
    for job_id in CANONICAL_JOB_IDS:
        if _is_enabled(job_id):
            _add_job(sched, job_id, jobs_registered)
    outreach_hours = float(os.environ.get("OUTREACH_INTERVAL_HOURS", "2"))
    if "outreach_cycle" in jobs_registered:
        logger.info(
            "[SCHEDULER] Outreach armed every %sh + 45s boot cycle (single owner)",
            outreach_hours,
        )
    return jobs_registered


def start_central_scheduler(app: Any = None) -> Optional[BackgroundScheduler]:
    """Boot the single in-app scheduler. Idempotent."""
    global _scheduler
    if not HAS_APSCHEDULER:
        logger.warning("[SCHEDULER] APScheduler not available")
        return None
    if _scheduler is not None and _scheduler.running:
        return _scheduler
    # STREAM B: durable job store (Postgres) with silent in-memory fallback —
    # boot never fails for lack of a DB.
    from sincor2.scheduler_store import build_jobstore, durable_db_url

    db_url = durable_db_url()
    jobstores, store_backend = build_jobstore(db_url)
    _scheduler = BackgroundScheduler(jobstores=jobstores, timezone="America/Chicago")
    try:
        registered = _register_jobs(_scheduler)
    except Exception as exc:
        if store_backend != "memory":
            logger.warning(
                "[SCHEDULER] durable job store unusable (%s); retrying in-memory",
                exc,
            )
            from apscheduler.jobstores.memory import MemoryJobStore

            _scheduler = BackgroundScheduler(
                jobstores={"default": MemoryJobStore()}, timezone="America/Chicago"
            )
            registered = _register_jobs(_scheduler)
            db_url = None
            store_backend = "memory"
        else:
            raise
    logger.info("[SCHEDULER] job store backend: %s", store_backend)
    if not registered:
        logger.info("[SCHEDULER] No automations enabled")
        _scheduler = None
        return None
    # STREAM B: boot crash-recovery — requeue interrupted Tier 0/1 runs, hold
    # Tier 2/3 for operator review. Never raises; never blocks boot.
    from sincor2.scheduler_recovery import run_boot_recovery

    run_boot_recovery(_scheduler, database_url=db_url)
    _scheduler.start()
    removed = _prune_disabled_persisted_jobs(_scheduler)
    if removed:
        logger.warning(
            "[SCHEDULER] Removed persisted jobs disabled by env: %s", removed)
    logger.info("[SCHEDULER] Started jobs: %s", registered)
    return _scheduler


def _prune_disabled_persisted_jobs(sched: BackgroundScheduler) -> List[str]:
    """Remove canonical jobs that a previous boot persisted into the
    durable job store but whose env switch now disables them.

    ``_register_jobs`` only ADDS enabled jobs; with the SQLAlchemy
    (Postgres) job store a job persisted by an earlier deploy would
    keep firing forever after ``<JOB>_ENABLED=false`` was set (e.g.
    ACTIVITY_ENGINE_ENABLED=false). Must run AFTER sched.start(), when
    pending jobs have been written to the store. Never raises.
    """
    removed: List[str] = []
    try:
        for job in sched.get_jobs():
            base = (job.id[:-len("_startup")]
                    if job.id.endswith("_startup") else job.id)
            if base in SCHEDULER_DEFAULTS and not _is_enabled(base):
                try:
                    sched.remove_job(job.id)
                    removed.append(job.id)
                except Exception:  # noqa: BLE001 - best effort per job
                    logger.warning("[SCHEDULER] failed to remove disabled job %s",
                                   job.id, exc_info=True)
    except Exception:  # noqa: BLE001 - pruning never fatal
        logger.warning("[SCHEDULER] disabled-job pruning failed", exc_info=True)
    return removed


def stop_central_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        _scheduler = None


def get_scheduler_status() -> Dict[str, Any]:
    if not _scheduler:
        return {"running": False, "jobs": []}
    jobs = []
    for job in _scheduler.get_jobs():
        base_id = job.id[:-len("_startup")] if job.id.endswith("_startup") else job.id
        try:
            from sincor2 import scheduler_tiers
            tier = scheduler_tiers.job_tier(base_id)
        except Exception:
            tier = None
        jobs.append({"id": job.id, "name": job.name, "tier": tier,
                     "next_run": str(job.next_run_time) if job.next_run_time else None})
    return {"running": _scheduler.running, "job_count": len(jobs), "jobs": jobs}


# Backwards-compatible aliases for the daily_ops_scheduler re-export chain.
def start_daily_ops_scheduler(app=None):
    if _scheduler is None or not _scheduler.running:
        return start_central_scheduler(app)
    return _scheduler


def stop_daily_ops_scheduler():
    stop_central_scheduler()
