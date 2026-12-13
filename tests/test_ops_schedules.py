"""Tests for the schedules-as-code tooling (ops/, plan v2 Item 4).

Self-contained: loads the ops scripts by file path, imports no app code.
Run: ~/.venvs/sincor2/bin/python -m pytest tests/test_ops_schedules.py \
        --noconftest -q
"""

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

OPS = Path(__file__).resolve().parent.parent / "ops"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, OPS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


export_schedule = _load("export_schedule")
install_schedules = _load("install_schedules")
dead_mans_switch = _load("dead_mans_switch")


# ---------------------------------------------------------------- export

def test_parse_interval_seconds():
    assert export_schedule.parse_interval_seconds("5m") == 300
    assert export_schedule.parse_interval_seconds("12h") == 43_200
    assert export_schedule.parse_interval_seconds("30s") == 30
    with pytest.raises(ValueError):
        export_schedule.parse_interval_seconds("soon")


def test_period_seconds_by_kind():
    assert export_schedule.period_seconds(
        {"kind": "interval", "every": "10m"}) == 600
    assert export_schedule.period_seconds({"kind": "daily"}) == 86_400
    assert export_schedule.period_seconds({"kind": "weekly"}) == 604_800
    assert export_schedule.period_seconds(
        {"kind": "runonce", "at": "2026-12-13T09:15:00"}) is None


def test_schedule_from_key_variants():
    assert export_schedule.schedule_from_key("interval@12h") == {
        "kind": "interval", "every": "12h"}
    assert export_schedule.schedule_from_key("daily@08:00:00_user_current") == {
        "kind": "daily", "timezone": "@user.current", "time": "08:00:00"}
    assert export_schedule.schedule_from_key("weekly@Mon-07:22:00") == {
        "kind": "weekly", "dow": ["Mon"], "time": "07:22:00"}
    assert export_schedule.schedule_from_key("monthly@1-08:22:00") == {
        "kind": "monthly", "dom": [1], "time": "08:22:00"}
    assert export_schedule.schedule_from_key(
        "runonce@2026-12-13T09:15:00") == {
        "kind": "runonce", "at": "2026-12-13T09:15:00"}


def test_build_entry_decodes_sexagesimal_time(tmp_path):
    # A definition file that stored the daily time unquoted: YAML loads
    # 21:55:19 as the integer 78919. The export must decode it back.
    p = tmp_path / "job__daily@21:55:19.md"
    p.write_text("---\nid: job\ntitle: T\nenabled: true\n"
                 "owner: goal:x\nmode: task\nschedule:\n  kind: daily\n"
                 "  time: 21:55:19\n---\nbody\n")
    entry = export_schedule.build_entry(p)
    assert entry["schedule"]["time"] == "21:55:19"
    assert entry["heartbeat"]["period_seconds"] == 86_400
    assert entry["heartbeat"]["max_lateness_seconds"] == 172_800


def test_build_entry_interval_heartbeat(tmp_path):
    p = tmp_path / "job__interval@5m.md"
    p.write_text("---\nid: job\nenabled: false\nschedule:\n"
                 "  kind: interval\n  every: 5m\n"
                 "  at: 2026-12-11T15:21:17\n---\nbody\n")
    entry = export_schedule.build_entry(p)
    assert entry["enabled"] is False
    assert entry["schedule"]["at"] == "2026-12-11T15:21:17"
    assert entry["heartbeat"]["max_lateness_seconds"] == 600


# --------------------------------------------------------------- install

def _job(job_id, **over):
    job = {"id": job_id, "title": "T", "enabled": True,
           "owner": "goal:x", "mode": "task", "system": False,
           "schedule": {"kind": "interval", "every": "5m",
                        "timezone": "America/Chicago"}}
    job.update(over)
    return job


def test_plan_classifies_create_update_sync_drift():
    desired = {"a": _job("a"), "b": _job("b"), "c": _job("c")}
    live = {"a": _job("a"), "b": _job("b", enabled=False),
            "z": _job("z")}
    plan = install_schedules.build_plan(desired, live)
    assert [c["id"] for c in plan["create"]] == ["c"]
    assert [u["id"] for u in plan["update"]] == ["b"]
    assert plan["in_sync"] == ["a"]
    assert plan["drift"] == ["z"]


def test_drift_never_produces_an_action():
    desired = {"a": _job("a")}
    live = {"a": _job("a"), "z": _job("z", enabled=True)}
    plan = install_schedules.build_plan(desired, live)
    actions = install_schedules.plan_actions(plan)
    assert all(a["id"] != "z" for a in actions)
    assert {a["action"] for a in actions} <= {"add", "update"}


def test_system_jobs_are_notes_never_actions():
    desired = {"s": _job("s", system=True)}
    live = {"s": _job("s", system=True, enabled=False)}
    plan = install_schedules.build_plan(desired, live)
    assert plan["update"] == [] and plan["create"] == []
    assert plan["system_notes"]  # difference is reported, not actioned


def test_installer_is_idempotent_on_identical_boards():
    board = {"a": _job("a"), "b": _job("b", enabled=False)}
    plan = install_schedules.build_plan(board, dict(board))
    assert plan["create"] == [] and plan["update"] == []
    assert sorted(plan["in_sync"]) == ["a", "b"]


def test_interval_anchor_difference_is_not_an_update():
    desired = {"a": _job("a", schedule={"kind": "interval", "every": "5m",
                                        "at": "2026-01-01T00:00:00"})}
    live = {"a": _job("a", schedule={"kind": "interval", "every": "5m",
                                     "at": "2026-06-01T00:00:00"})}
    plan = install_schedules.build_plan(desired, live)
    assert plan["update"] == []


def test_schedule_difference_is_an_update():
    desired = {"a": _job("a")}
    live = {"a": _job("a", schedule={"kind": "interval", "every": "10m"})}
    plan = install_schedules.build_plan(desired, live)
    assert [u["id"] for u in plan["update"]] == ["a"]


# --------------------------------------------------------- dead-man switch

NOW = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)


def _board(*jobs):
    return {"version": 1, "jobs": list(jobs)}


def _recurring(job_id, budget=600, enabled=True):
    return {"id": job_id, "enabled": enabled, "system": False,
            "schedule": {"kind": "interval", "every": "5m"},
            "heartbeat": {"max_lateness_intervals": 2,
                          "period_seconds": budget // 2,
                          "max_lateness_seconds": budget}}


def test_dms_on_time_late_missing_disabled():
    board = _board(_recurring("fresh"), _recurring("stale"),
                   _recurring("ghost"), _recurring("off", enabled=False))
    runs = {"fresh": "2026-12-13T11:58:00+00:00",
            "stale": "2026-12-13T11:00:00+00:00"}
    result = dead_mans_switch.check(board, runs, NOW)
    assert result["on_time"] == ["fresh"]
    assert [e["id"] for e in result["late"]] == ["stale"]
    assert [e["id"] for e in result["missing"]] == ["ghost"]
    assert [s["id"] for s in result["skipped"]] == ["off"]


def test_dms_runonce_past_without_run_is_a_miss():
    job = {"id": "once", "enabled": True, "system": False,
           "schedule": {"kind": "runonce", "at": "2026-12-13T09:15:00"},
           "heartbeat": {"max_lateness_intervals": 2,
                         "period_seconds": None,
                         "max_lateness_seconds": None}}
    result = dead_mans_switch.check(_board(job), {}, NOW)
    assert [e["id"] for e in result["missing"]] == ["once"]


def test_dms_runonce_future_is_skipped():
    job = {"id": "once", "enabled": "true", "system": False,
           "schedule": {"kind": "runonce", "at": "2027-01-01T00:00:00"},
           "heartbeat": {"max_lateness_seconds": None}}
    job["enabled"] = True
    result = dead_mans_switch.check(_board(job), {}, NOW)
    assert result["missing"] == []
    assert [s["id"] for s in result["skipped"]] == ["once"]


def test_parse_ts_zulu_and_offset():
    assert dead_mans_switch.parse_ts("2026-12-13T12:00:00Z") == NOW
    assert dead_mans_switch.parse_ts("2026-12-13T06:00:00-06:00") == NOW


def test_export_file_is_loadable_and_consistent():
    board_path = OPS / "schedule.yaml"
    if not board_path.exists():
        pytest.skip("board export not generated yet")
    import yaml
    board = yaml.safe_load(board_path.read_text())
    jobs = board["jobs"]
    assert len(jobs) == len({j["id"] for j in jobs})
    for j in jobs:
        hb = j["heartbeat"]
        assert hb["max_lateness_intervals"] == 2
        if hb["period_seconds"] is not None:
            assert hb["max_lateness_seconds"] == hb["period_seconds"] * 2
        sched = j["schedule"]
        for key in ("time", "at", "every"):
            if key in sched:
                assert isinstance(sched[key], str), (j["id"], key)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
