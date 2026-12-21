"""Smoke tests for the RETROTOA local UI (tools/retrotoa_ui/server.py).

Starts the real server on an ephemeral localhost port and checks: the page
loads, the demo endpoint returns a real plan + verification, a custom plan
run returns a timeline, and the verify action round-trips.
"""

import http.client
import importlib.util
import json
import threading
from pathlib import Path

import pytest

_SERVER_PATH = Path(__file__).resolve().parents[2] / "tools" / "retrotoa_ui" / "server.py"
spec = importlib.util.spec_from_file_location("retrotoa_ui_server", _SERVER_PATH)
ui_server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ui_server)


@pytest.fixture(scope="module")
def server():
    srv = ui_server.make_server(0)  # ephemeral port
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()


def _req(server, method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=60)
    payload = json.dumps(body) if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data


def test_page_loads(server):
    status, data = _req(server, "GET", "/")
    assert status == 200
    assert b"RETRO" in data and b"Synthesize plan" in data


def test_demo_endpoint_returns_plan_and_verify(server):
    status, data = _req(server, "GET", "/api/demo")
    assert status == 200
    payload = json.loads(data)
    plan = payload["plan"]
    assert plan["status"] in ("feasible", "degraded")
    assert len(plan["steps"]) == 4
    assert plan["steps"][0]["timestamp"] == "2026-12-22T09:00:00Z"
    assert payload["verify"]["ok"] is True


def test_custom_plan_and_verify_roundtrip(server):
    body = {
        "target_mean": [3.9, 2.0],
        "target_min": [3.85, 1.95],
        "horizon_steps": 4,
        "start_time": "2026-12-22T09:00:00Z",
        "step_duration_seconds": 900,
        "beta": 1.5,
        "beam_width": 16,
        "n_backward_paths": 128,
        "seed": 42,
    }
    status, data = _req(server, "POST", "/api/plan", body)
    assert status == 200
    plan = json.loads(data)["plan"]
    assert plan["terminal"]["goal_met"] is True
    status, data = _req(server, "POST", "/api/verify", {"plan": plan})
    assert status == 200
    assert json.loads(data)["verify"]["ok"] is True
