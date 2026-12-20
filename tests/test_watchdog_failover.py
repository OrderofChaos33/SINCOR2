"""Tests for scripts/watchdog_failover.py.

Spins up a stub HTTP server on localhost: /health returns a controllable
status, /failover and /recovery record the payloads they receive.
"""
import importlib.util
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "watchdog_failover.py"
spec = importlib.util.spec_from_file_location("watchdog_failover", SCRIPT)
wf = importlib.util.module_from_spec(spec)
sys.modules["watchdog_failover"] = wf
spec.loader.exec_module(wf)


class StubHandler(BaseHTTPRequestHandler):
    health_status = 200
    received = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/health":
            self.send_response(type(self).health_status)
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        type(self).received.append((self.path, json.loads(body or b"{}")))
        self.send_response(200)
        self.end_headers()


class WatchdogFailoverTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), StubHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        StubHandler.health_status = 200
        StubHandler.received = []
        self.tmp = TemporaryDirectory()
        base = f"http://127.0.0.1:{self.port}"
        self.config = wf.WatchdogConfig(
            primary_health_url=f"{base}/health",
            failover_webhook_url=f"{base}/failover",
            recovery_webhook_url=f"{base}/recovery",
            health_timeout_seconds=5,
            failure_threshold=3,
            recovery_threshold=2,
            cooldown_seconds=300,
            state_file=Path(self.tmp.name) / "state.json",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def events(self, path):
        return [p for pth, p in StubHandler.received if pth == path]

    def test_healthy_primary_never_fires_failover(self):
        for _ in range(5):
            state = wf.run_check(self.config)
        self.assertFalse(state.failover_active)
        self.assertEqual(state.consecutive_successes, 5)
        self.assertEqual(self.events("/failover"), [])

    def test_failover_fires_once_at_threshold(self):
        StubHandler.health_status = 500
        wf.run_check(self.config)
        wf.run_check(self.config)
        self.assertEqual(self.events("/failover"), [])
        state = wf.run_check(self.config)
        self.assertTrue(state.failover_active)
        fired = self.events("/failover")
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["event"], "failover_triggered")
        self.assertEqual(fired[0]["consecutive_failures"], 3)
        # Further failures while failover is active do not re-fire.
        wf.run_check(self.config)
        wf.run_check(self.config)
        self.assertEqual(len(self.events("/failover")), 1)

    def test_recovery_webhook_after_threshold_successes(self):
        StubHandler.health_status = 500
        for _ in range(3):
            wf.run_check(self.config)
        self.assertEqual(len(self.events("/failover")), 1)
        StubHandler.health_status = 200
        wf.run_check(self.config)
        self.assertEqual(self.events("/recovery"), [])
        state = wf.run_check(self.config)
        self.assertFalse(state.failover_active)
        recovered = self.events("/recovery")
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["event"], "primary_recovered")

    def test_state_roundtrip_and_corrupt_state(self):
        StubHandler.health_status = 500
        wf.run_check(self.config)
        loaded = wf.WatchdogState.load(self.config.state_file)
        self.assertEqual(loaded.consecutive_failures, 1)
        self.assertNotEqual(loaded.last_error, "")
        self.config.state_file.write_text("{not json", encoding="utf-8")
        fresh = wf.WatchdogState.load(self.config.state_file)
        self.assertEqual(fresh.consecutive_failures, 0)

    def test_from_env_requires_urls(self):
        import os
        saved = dict(os.environ)
        try:
            os.environ.pop("PRIMARY_HEALTH_URL", None)
            os.environ.pop("FAILOVER_WEBHOOK_URL", None)
            with self.assertRaises(ValueError):
                wf.WatchdogConfig.from_env()
        finally:
            os.environ.clear()
            os.environ.update(saved)


if __name__ == "__main__":
    unittest.main()
