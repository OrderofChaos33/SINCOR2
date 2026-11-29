"""OFAC SDN auto-refresh — boot + periodic background loop.

The ``wallet-sanctions-screen`` paid resource fails closed with
``503 snapshot_stale`` once its snapshot ages past the P20 48h
freshness window, so the snapshot must be refreshed at boot and
regularly without any operator action. This module is the wiring:
:func:`start_auto_refresh` runs
:func:`sincor2.refresh_ofac_sdn.refresh` immediately (the boot
refresh) and then every ``interval_seconds`` (default 6h) on a
daemon thread.

Hardening (2026-11-28): the original 24h loop waited a full interval
after *every* iteration, success or failure, and swallowed failures
silently — one failed fetch plus one late run could breach the 48h
window with zero visibility. Now:

- the default interval is 6h, so the window has 8 ticks of margin;
- after a failed attempt the loop retries at 1h, doubling on
  consecutive failures and capped at the regular interval
  (:func:`_next_wait_seconds`), so a single bad day can never reach
  the 48h wall;
- every attempt records last-attempt / last-success / last-error in
  module state (:func:`refresh_state`), surfaced as additive
  provenance fields on ``GET /api/compliance/ofac-status`` so
  staleness risk is visible *before* the wall.

Design rules:

- NEVER raises — a refresh failure must never break app boot or kill
  the loop. Every failure is logged and swallowed; the installed
  snapshot stays untouched on failure (handled inside
  :func:`sincor2.refresh_ofac_sdn.refresh`).
- Idempotent — starting twice is a no-op; the second call returns
  ``False``.
- Kill switch — env ``SINCOR_OFAC_AUTO_REFRESH=0`` (or ``false``,
  case-insensitive) disables the loop entirely.

The refresh function is looked up through the
:mod:`sincor2.refresh_ofac_sdn` module at call time so tests can
monkeypatch ``sincor2.refresh_ofac_sdn.refresh``.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any

from sincor2 import refresh_ofac_sdn

logger = logging.getLogger("sincor2.ofac_auto_refresh")

__all__ = ["refresh_once", "refresh_state", "start_auto_refresh"]

_DEFAULT_INTERVAL_SECONDS = 21600.0  # 6h
_FAILURE_RETRY_SECONDS = 3600.0  # first retry 1h after a failed attempt
_DISABLED_VALUES = frozenset({"0", "false"})

_lock = threading.Lock()
_started = False
_thread: threading.Thread | None = None
_stop_event = threading.Event()

_state_lock = threading.Lock()
_last_attempt_epoch: float | None = None
_last_success_epoch: float | None = None
_last_error: str | None = None


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def refresh_state() -> dict[str, Any]:
    """Provenance of the refresh loop itself. Never raises.

    Returns the last attempt / last success timestamps (ISO-8601 UTC,
    or ``None`` when no attempt has run yet) and the last error
    string (or ``None`` when the last attempt succeeded / none ran).
    Surfaced verbatim on ``GET /api/compliance/ofac-status``.
    """
    with _state_lock:
        return {
            "refresh_last_attempt_at": _iso(_last_attempt_epoch),
            "refresh_last_success_at": _iso(_last_success_epoch),
            "refresh_last_error": _last_error,
        }


def refresh_once() -> dict[str, Any]:
    """Run one OFAC refresh. Returns a result dict; never raises.

    On success the dict is the status dict returned by
    :func:`sincor2.refresh_ofac_sdn.refresh` plus ``ok: True``.
    On failure it is ``{"ok": False, "error": ...}``.

    Every call records the attempt (and its outcome) in the module
    state read by :func:`refresh_state`.
    """
    global _last_attempt_epoch, _last_success_epoch, _last_error
    with _state_lock:
        _last_attempt_epoch = time.time()
    try:
        result = refresh_ofac_sdn.refresh()
    except Exception as exc:  # noqa: BLE001 — never propagate
        logger.warning("OFAC auto-refresh failed: %s: %s",
                       type(exc).__name__, exc)
        error = f"{type(exc).__name__}: {exc}"
        with _state_lock:
            _last_error = error
        return {"ok": False, "error": error}
    with _state_lock:
        _last_success_epoch = time.time()
        _last_error = None
    logger.info("OFAC auto-refresh ok: %s", result)
    return {"ok": True, **result}


def _disabled() -> bool:
    value = os.environ.get("SINCOR_OFAC_AUTO_REFRESH")
    if value is None:
        return False
    return value.strip().lower() in _DISABLED_VALUES


def _next_wait_seconds(interval_seconds: float,
                       consecutive_failures: int) -> float:
    """Wait before the next attempt.

    After a success (or before any failure): the full interval.
    After failures: retry at ``_FAILURE_RETRY_SECONDS`` (1h),
    doubling per consecutive failure, capped at the interval — the
    wait never exceeds the regular cadence, and never stretches a
    shorter caller-supplied interval.
    """
    interval = float(interval_seconds)
    if consecutive_failures <= 0:
        return interval
    exponent = min(consecutive_failures - 1, 20)  # overflow guard
    backoff = _FAILURE_RETRY_SECONDS * (2.0 ** exponent)
    return min(backoff, interval)


def _loop(interval_seconds: float) -> None:
    consecutive_failures = 0
    while not _stop_event.is_set():
        try:
            result = refresh_once()
            ok = isinstance(result, dict) and bool(result.get("ok"))
        except Exception:  # refresh_once never raises; belt and braces
            logger.exception("OFAC auto-refresh loop iteration failed")
            ok = False
        consecutive_failures = 0 if ok else consecutive_failures + 1
        _stop_event.wait(
            _next_wait_seconds(interval_seconds, consecutive_failures))


def start_auto_refresh(interval_seconds: float = _DEFAULT_INTERVAL_SECONDS) -> bool:
    """Start the boot + periodic OFAC refresh loop.

    Returns ``True`` when this call started the thread, ``False``
    when the loop was already running or the kill switch is on.
    Never raises.
    """
    global _started, _thread
    if _disabled():
        logger.info("OFAC auto-refresh disabled via SINCOR_OFAC_AUTO_REFRESH")
        return False
    with _lock:
        if _started:
            return False
        _started = True
        _stop_event.clear()
        _thread = threading.Thread(
            target=_loop,
            args=(float(interval_seconds),),
            name="sincor2-ofac-auto-refresh",
            daemon=True,
        )
        _thread.start()
    logger.info("OFAC auto-refresh started (interval %.0fs)", interval_seconds)
    return True


def _reset_for_tests() -> None:
    """Stop the loop and clear state. Private test hook only."""
    global _started, _thread
    global _last_attempt_epoch, _last_success_epoch, _last_error
    _stop_event.set()
    with _lock:
        thread = _thread
        _started = False
        _thread = None
    if thread is not None:
        thread.join(timeout=5.0)
    _stop_event.clear()
    with _state_lock:
        _last_attempt_epoch = None
        _last_success_epoch = None
        _last_error = None
