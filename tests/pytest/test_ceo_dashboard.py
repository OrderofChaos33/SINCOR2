"""Court-only CEO dashboard: token gate, data collector, hold-to-confirm."""
from __future__ import annotations

import json
import sqlite3

import pytest

from sincor2 import ceo_dashboard as cd

TOKEN = "ceo-test-token-0123456789abcdefghij"


@pytest.fixture(scope="module")
def app():
    from sincor2.mvp_app import app as flask_app

    flask_app.config.update(TESTING=True)
    return flask_app


@pytest.fixture()
def client(app):
    return app.test_client()


def test_routes_404_without_or_wrong_token(client, monkeypatch):
    monkeypatch.delenv("CEO_DASH_TOKEN", raising=False)
    assert client.get("/ceo/x").status_code == 404
    monkeypatch.setenv("CEO_DASH_TOKEN", TOKEN)
    for path in ("/ceo/wrong", "/ceo/wrong/data", "/ceo/wrong/manifest.webmanifest",
                 "/ceo/wrong/sw.js"):
        assert client.get(path).status_code == 404
    assert client.post("/ceo/wrong/approve", json={}).status_code == 404


def test_page_manifest_sw_private(client, monkeypatch):
    monkeypatch.setenv("CEO_DASH_TOKEN", TOKEN)
    page = client.get(f"/ceo/{TOKEN}")
    assert page.status_code == 200
    assert page.headers["X-Robots-Tag"].startswith("noindex")
    html = page.get_data(as_text=True)
    assert "HOLD TO GO AHEAD" in html and "/static/ceo.js" in html
    man = client.get(f"/ceo/{TOKEN}/manifest.webmanifest")
    assert man.status_code == 200
    body = json.loads(man.data)
    assert body["start_url"] == f"/ceo/{TOKEN}" and body["display"] == "standalone"
    sw = client.get(f"/ceo/{TOKEN}/sw.js")
    assert sw.status_code == 200
    assert sw.headers["Service-Worker-Allowed"] == f"/ceo/{TOKEN}/"


def test_approve_requires_hold_header(client, monkeypatch):
    monkeypatch.setenv("CEO_DASH_TOKEN", TOKEN)
    r = client.post(f"/ceo/{TOKEN}/approve", json={"key": "biq_send_link"})
    assert r.status_code == 400
    r = client.post(f"/ceo/{TOKEN}/approve", json={"key": "nope"},
                    headers={"X-CEO-Confirm": "hold-to-confirm"})
    assert r.status_code == 400


def test_engine_metrics_from_board_state():
    now = 1_798_080_000_000
    state = {
        "saved_at": now,
        "tasks": [
            {"task_id": "a", "state": "settled", "created_at": now - 20 * 60000,
             "assigned_at": now - 14 * 60000},
            {"task_id": "b", "state": "settled", "created_at": now - 10 * 60000,
             "assigned_at": now - 6 * 60000},
            {"task_id": "c", "state": "auction", "created_at": now - 60000},
            {"task_id": "d", "state": "open", "created_at": now - 120000},
        ],
        "bids": [
            {"task_id": "a", "agent_id": "x1", "received_at": now - 18 * 60000},
            {"task_id": "a", "agent_id": "x2", "received_at": now - 19 * 60000},
            {"task_id": "b", "agent_id": "x2", "received_at": now - 9 * 60000},
            {"task_id": "old", "agent_id": "x3", "received_at": now - 48 * 3600000},
        ],
        "proofs": [
            {"task_id": "a", "agent_id": "x1", "submitted_at": now - 2 * 60000},
            {"task_id": "b", "agent_id": "x2", "submitted_at": now - 60000},
        ],
    }
    m = cd._engine_metrics(state, now)
    assert m["queue_in_settlement"] == 2
    assert m["agents_active_24h"] == 2
    # bid -> assigned: (14-19)=5min and (6-9)=3min -> median 4.0
    assert m["minutes_bid_to_assigned_24h"] == 4.0
    # posted -> done: 18 and 9 -> 13.5
    assert m["minutes_posted_to_done_24h"] == 13.5
    assert m["samples_24h"]["assigned"] == 2


def test_revenue_from_orders_sqlite(tmp_path):
    db = tmp_path / "orders.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE paypal_orders (order_id TEXT PRIMARY KEY, status TEXT,"
                 " created_at REAL, captured_cents INTEGER)")
    conn.execute("CREATE TABLE payments (payment_id TEXT PRIMARY KEY, state TEXT,"
                 " created_at TEXT, amount_display REAL)")
    now = cd._day_start_local(0).timestamp() + 3600
    conn.execute("INSERT INTO paypal_orders VALUES('o1','captured',?,29700)", (now,))
    conn.execute("INSERT INTO paypal_orders VALUES('o2','created',?,0)", (now,))
    conn.execute("INSERT INTO paypal_orders VALUES('o3','captured',?,5000)",
                 (now - 10 * 86400,))
    conn.execute("INSERT INTO payments VALUES('p1','settled',?,12.5)",
                 (cd._day_start_local(0).isoformat(),))
    conn.execute("INSERT INTO payments VALUES('p2','failed',?,99)",
                 (cd._day_start_local(0).isoformat(),))
    conn.commit()
    conn.close()
    r = cd._revenue(str(db))
    assert r["today_usd"] == 309.5
    assert r["last_7_days_usd"] == 309.5
    assert r["last_30_days_usd"] == 359.5
    assert r["pending_paypal_orders"] == 1
    assert r["ledger_payments_paid_all_time"] == 1


def test_revenue_missing_db_is_none_not_fake(tmp_path):
    r = cd._revenue(str(tmp_path / "nonexistent" / "nope.db"))
    assert r["today_usd"] == 0.0 and r["error"]


def test_epoch_formats():
    assert cd._epoch(None) is None
    assert cd._epoch("garbage") is None
    assert cd._epoch(1_798_000_000) == 1_798_000_000
    assert cd._epoch(1_798_000_000_000) == 1_798_000_000
    assert abs(cd._epoch("2027-01-01T00:00:00+00:00") - 1_798_761_600) < 1


def test_revenue_counts_orders_table(tmp_path):
    db = tmp_path / "orders.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE orders (order_id TEXT, amount REAL, currency TEXT,"
                 " payment_status TEXT, created_at TEXT)")
    today = cd._day_start_local(0) + cd.timedelta(hours=2) if hasattr(cd, "timedelta") \
        else cd._day_start_local(0).replace(hour=2)
    conn.execute("INSERT INTO orders VALUES('a',497,'USD','paid',?)", (today.isoformat(),))
    conn.execute("INSERT INTO orders VALUES('b',100,'USD','completed',NULL)")
    conn.execute("INSERT INTO orders VALUES('c',3500,'EUR','paid',?)", (today.isoformat(),))
    conn.commit()
    conn.close()
    r = cd._revenue(str(db))
    assert r["today_usd"] == 497.0
    assert r["all_time_usd"] == 597.0
    assert r["sources"]["orders_with_amount"] == 2
    assert r["orders_db"]["orders.db"]["orders_status"] == {"paid": 2, "completed": 1}


def test_revenue_scans_paypal_orders_db(tmp_path):
    from datetime import datetime
    orders = tmp_path / "orders.db"
    sqlite3.connect(orders).close()
    now = cd._day_start_local(0).timestamp() + 3600
    pp = sqlite3.connect(tmp_path / "paypal_orders.db")
    pp.execute("CREATE TABLE paypal_orders (order_id TEXT PRIMARY KEY, status TEXT,"
               " created_at REAL, captured_cents INTEGER)")
    pp.execute("INSERT INTO paypal_orders VALUES('v1','captured',?,49700)", (now,))
    pp.execute("INSERT INTO paypal_orders VALUES('t1','created',?,0)", (now,))
    pp.commit()
    pp.close()
    r = cd._revenue(str(orders))
    assert r["today_usd"] == 497.0
    assert r["paypal_captured_all_time_usd"] == 497.0
    assert r["pending_paypal_orders"] == 1
    assert r["orders_db"]["paypal_orders.db"]["paypal_status"]["captured"][0] == 1
