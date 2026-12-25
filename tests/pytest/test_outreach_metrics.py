"""Outreach telemetry: durable record() + summary() with Postgres."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from sincor2 import outreach_metrics as om  # noqa: E402

psycopg2 = pytest.importorskip("psycopg2")


@pytest.fixture()
def pg(tmp_path, monkeypatch):
    url = os.environ.get("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("no TEST_POSTGRES_URL")
    conn = psycopg2.connect(url)
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS outreach_events")
    conn.commit()
    conn.close()
    monkeypatch.setenv("DATABASE_URL", url)
    return url


def test_summary_funnel_counts(pg):
    assert om.record("send", "a@x.com", "A", meta={"touch": 1})
    assert om.record("send", "b@x.com", "B")
    assert om.record("followup", "a@x.com", "A")
    assert om.record("reply", "b@x.com", "B")
    assert om.record_cycle({"sent": 2, "leads_found": 200, "followups": 1,
                            "variants": {}, "category": "hvac", "status": "ok"})
    s = om.summary()
    assert s["ok"] and s["sent_7d"] == 2 and s["followups_7d"] == 1
    assert s["replies_7d"] == 1 and s["contacted_7d"] == 2
    assert s["variants"]["B"] == {"sent": 1, "replied": 1}
    assert s["last_cycle_sent"] == 2 and s["recent_cycles"]


def test_record_never_raises_on_bad_db(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://nouser@127.0.0.1:1/none")
    assert om.record("send", "x@y.com") is False
