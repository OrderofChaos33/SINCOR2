"""Hardening tests for the OFAC auto-refresh loop (2026-11-28).

The PR #536 loop refreshed at boot + every 24h and swallowed every
failure, so one failed fetch + one late run could breach the 48h
fail-closed freshness window with zero visibility. This suite pins the
hardening:

- default interval is 6h, not 24h;
- after a failed attempt the loop retries at 1h, backing off on
  consecutive failures and capped at the regular interval — a single
  bad day can never reach the 48h wall;
- last-attempt / last-success / last-error are recorded in module
  state and surfaced as additive provenance fields on
  ``GET /api/compliance/ofac-status``;
- the kill switch and idempotent-start behavior are preserved.

Hermetic: ``sincor2.refresh_ofac_sdn.refresh`` is monkeypatched in
every test; no network, no vendored data file is written.
"""
from __future__ import annotations

import datetime
import inspect
import threading
import time

import pytest

import sincor2.sanctions_screen as ss
from sincor2 import ofac_auto_refresh, ofac_status, refresh_ofac_sdn

_FAKE_RESULT = {
    "status": "refreshed",
    "publication_date": "2026-11-23",
    "previous_publication_date": "2026-11-23",
    "entry_count": 19629,
    "fetched_at": "2026-11-28T23:51:27+00:00",
    "path": "/tmp/p20_ofac_sdn.json",
}

SIX_HOURS = 21600.0
ONE_HOUR = 3600.0


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.delenv("SINCOR_OFAC_AUTO_REFRESH", raising=False)
    ofac_auto_refresh._reset_for_tests()
    yield
    ofac_auto_refresh._reset_for_tests()


def _ok_refresh():
    return dict(_FAKE_RESULT)


def _boom_refresh():
    raise ValueError("simulated SDN fetch failure")


# ---------------------------------------------------------------------------
# Interval: 24h -> 6h
# ---------------------------------------------------------------------------

def test_default_interval_is_six_hours():
    assert ofac_auto_refresh._DEFAULT_INTERVAL_SECONDS == SIX_HOURS
    default = inspect.signature(
        ofac_auto_refresh.start_auto_refresh).parameters[
            "interval_seconds"].default
    assert default == SIX_HOURS


# ---------------------------------------------------------------------------
# Backoff scheduling (pure schedule computation)
# ---------------------------------------------------------------------------

def test_next_wait_after_success_is_full_interval():
    assert ofac_auto_refresh._next_wait_seconds(SIX_HOURS, 0) == SIX_HOURS


def test_next_wait_first_failure_retries_at_one_hour():
    assert ofac_auto_refresh._next_wait_seconds(SIX_HOURS, 1) == ONE_HOUR


def test_next_wait_backs_off_and_caps_at_interval():
    assert ofac_auto_refresh._next_wait_seconds(SIX_HOURS, 2) == 2 * ONE_HOUR
    assert ofac_auto_refresh._next_wait_seconds(SIX_HOURS, 3) == 4 * ONE_HOUR
    # 8h of backoff would exceed the 6h interval: capped at the interval.
    assert ofac_auto_refresh._next_wait_seconds(SIX_HOURS, 4) == SIX_HOURS
    assert ofac_auto_refresh._next_wait_seconds(SIX_HOURS, 10) == SIX_HOURS


def test_next_wait_never_exceeds_a_small_interval():
    # Tiny intervals (used by the loop tests) must not be stretched by
    # the failure retry floor.
    assert ofac_auto_refresh._next_wait_seconds(0.05, 1) == 0.05
    assert ofac_auto_refresh._next_wait_seconds(0.05, 5) == 0.05


# ---------------------------------------------------------------------------
# Backoff scheduling (the loop itself, with a recording stop event)
# ---------------------------------------------------------------------------

class _RecordingStopEvent:
    """Stand-in for threading.Event that records wait durations and
    stops the loop after ``stop_after`` waits."""

    def __init__(self, stop_after: int):
        self.waits: list[float] = []
        self._stop_after = stop_after
        self._done = False

    def is_set(self) -> bool:
        return self._done

    def wait(self, timeout=None) -> bool:
        self.waits.append(timeout)
        if len(self.waits) >= self._stop_after:
            self._done = True
            return True
        return False

    def set(self) -> None:
        self._done = True

    def clear(self) -> None:
        self._done = False


def _scripted_refresh_once(results):
    queue = list(results)

    def _fake():
        return queue.pop(0)

    return _fake


def test_loop_retries_failures_on_backoff_schedule(monkeypatch):
    event = _RecordingStopEvent(stop_after=4)
    monkeypatch.setattr(ofac_auto_refresh, "_stop_event", event)
    monkeypatch.setattr(
        ofac_auto_refresh, "refresh_once",
        _scripted_refresh_once([{"ok": False, "error": "x"}] * 4))
    ofac_auto_refresh._loop(SIX_HOURS)
    assert event.waits == [ONE_HOUR, 2 * ONE_HOUR, 4 * ONE_HOUR, SIX_HOURS]


def test_loop_success_resets_backoff_to_full_interval(monkeypatch):
    event = _RecordingStopEvent(stop_after=3)
    monkeypatch.setattr(ofac_auto_refresh, "_stop_event", event)
    monkeypatch.setattr(
        ofac_auto_refresh, "refresh_once",
        _scripted_refresh_once([
            {"ok": False, "error": "x"},
            {"ok": True, "status": "refreshed"},
            {"ok": False, "error": "y"},
        ]))
    ofac_auto_refresh._loop(SIX_HOURS)
    assert event.waits == [ONE_HOUR, SIX_HOURS, ONE_HOUR]


# ---------------------------------------------------------------------------
# Refresh state recording (last attempt / success / error)
# ---------------------------------------------------------------------------

def test_refresh_state_starts_empty():
    state = ofac_auto_refresh.refresh_state()
    assert state["refresh_last_attempt_at"] is None
    assert state["refresh_last_success_at"] is None
    assert state["refresh_last_error"] is None


def test_refresh_once_records_attempt_and_success(monkeypatch):
    monkeypatch.setattr(refresh_ofac_sdn, "refresh", _ok_refresh)
    result = ofac_auto_refresh.refresh_once()
    assert result["ok"] is True
    state = ofac_auto_refresh.refresh_state()
    assert state["refresh_last_attempt_at"] is not None
    assert state["refresh_last_success_at"] is not None
    assert state["refresh_last_error"] is None
    # ISO-8601 timestamps that actually parse.
    datetime.datetime.fromisoformat(state["refresh_last_attempt_at"])
    datetime.datetime.fromisoformat(state["refresh_last_success_at"])


def test_refresh_once_records_error_on_failure(monkeypatch):
    monkeypatch.setattr(refresh_ofac_sdn, "refresh", _boom_refresh)
    result = ofac_auto_refresh.refresh_once()
    assert result["ok"] is False
    state = ofac_auto_refresh.refresh_state()
    assert state["refresh_last_attempt_at"] is not None
    assert state["refresh_last_success_at"] is None
    assert "ValueError" in state["refresh_last_error"]


def test_later_success_clears_recorded_error(monkeypatch):
    monkeypatch.setattr(refresh_ofac_sdn, "refresh", _boom_refresh)
    ofac_auto_refresh.refresh_once()
    monkeypatch.setattr(refresh_ofac_sdn, "refresh", _ok_refresh)
    ofac_auto_refresh.refresh_once()
    state = ofac_auto_refresh.refresh_state()
    assert state["refresh_last_error"] is None
    assert state["refresh_last_success_at"] is not None


def test_reset_for_tests_clears_refresh_state(monkeypatch):
    monkeypatch.setattr(refresh_ofac_sdn, "refresh", _boom_refresh)
    ofac_auto_refresh.refresh_once()
    assert ofac_auto_refresh.refresh_state()["refresh_last_error"] is not None
    ofac_auto_refresh._reset_for_tests()
    state = ofac_auto_refresh.refresh_state()
    assert state["refresh_last_attempt_at"] is None
    assert state["refresh_last_success_at"] is None
    assert state["refresh_last_error"] is None


# ---------------------------------------------------------------------------
# Status surfacing on GET /api/compliance/ofac-status payload
# ---------------------------------------------------------------------------

def _fixture_snapshot(*, age_seconds: float) -> dict:
    fetched = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        seconds=age_seconds)
    return {
        "source": "test-source",
        "source_url": "https://example.invalid/sdn.xml",
        "publication_date": "2026-11-23",
        "fetched_at": fetched.isoformat(),
        "entry_count": 19629,
        "record_count": 19629,
        "entries": [],
    }


def test_status_surfaces_refresh_state_after_success(monkeypatch):
    monkeypatch.setattr(
        ss, "load_screen_snapshot",
        lambda: _fixture_snapshot(age_seconds=60))
    monkeypatch.setattr(refresh_ofac_sdn, "refresh", _ok_refresh)
    ofac_auto_refresh.refresh_once()
    payload = ofac_status.ofac_status()
    assert payload["refresh_last_attempt_at"] is not None
    assert payload["refresh_last_success_at"] is not None
    assert payload["refresh_last_error"] is None
    # Still provenance-only: no snapshot entries leak in.
    assert "entries" not in payload


def test_status_surfaces_last_error_after_failure(monkeypatch):
    monkeypatch.setattr(
        ss, "load_screen_snapshot",
        lambda: _fixture_snapshot(age_seconds=60))
    monkeypatch.setattr(refresh_ofac_sdn, "refresh", _boom_refresh)
    ofac_auto_refresh.refresh_once()
    payload = ofac_status.ofac_status()
    assert payload["refresh_last_attempt_at"] is not None
    assert payload["refresh_last_success_at"] is None
    assert "ValueError" in payload["refresh_last_error"]


def test_status_includes_refresh_fields_when_snapshot_missing(monkeypatch):
    def _boom():
        raise RuntimeError("snapshot file gone")

    monkeypatch.setattr(ss, "load_screen_snapshot", _boom)
    payload = ofac_status.ofac_status()  # must not raise
    assert payload["status"] == "unknown"
    assert payload["refresh_last_attempt_at"] is None
    assert payload["refresh_last_success_at"] is None
    assert payload["refresh_last_error"] is None


# ---------------------------------------------------------------------------
# Preserved behavior: kill switch + idempotent start
# ---------------------------------------------------------------------------

def test_kill_switch_still_disables_start(monkeypatch):
    calls = []

    def _counting():
        calls.append(1)
        return dict(_FAKE_RESULT)

    monkeypatch.setattr(refresh_ofac_sdn, "refresh", _counting)
    monkeypatch.setenv("SINCOR_OFAC_AUTO_REFRESH", "0")
    assert ofac_auto_refresh.start_auto_refresh(
        interval_seconds=0.05) is False
    time.sleep(0.15)
    assert calls == []


def test_start_still_idempotent_single_thread(monkeypatch):
    monkeypatch.setattr(refresh_ofac_sdn, "refresh", _ok_refresh)
    assert ofac_auto_refresh.start_auto_refresh(
        interval_seconds=3600.0) is True
    assert ofac_auto_refresh.start_auto_refresh(
        interval_seconds=3600.0) is False
    threads = [t for t in threading.enumerate()
               if t.name == "sincor2-ofac-auto-refresh"]
    assert len(threads) == 1
