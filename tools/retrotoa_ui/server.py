#!/usr/bin/env python3
"""RETROTOA local UI server — INTERNAL ONLY, localhost only, advisory only.

Serves one self-contained page that wraps the RetroTOA engine over the
built-in demo dataset (sincor2.retro_toa_demo — the synthetic fixture from
the test suite), so the UI produces a real plan the moment it opens.

There is NO execution capability of any kind: the only operations are
"synthesize a plan" and "verify a plan".  Plans are advisory; hard gates
live in sincor2.retro_toa_adapter and nothing here acts on a plan.

Launch:
    PYTHONPATH=src:. python tools/retrotoa_ui/server.py [port]
    (default port 8765, binds 127.0.0.1 only)
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "src"))

import numpy as np  # noqa: E402

from sincor2 import retro_toa_demo as demo  # noqa: E402
from sincor2.retro_toa import GoalManifold, verify_plan  # noqa: E402

_INDEX = Path(__file__).resolve().parent / "index.html"


class DemoService:
    """Demo engine + dynamics, built once; plan/verify are pure reads."""

    def __init__(self):
        self.engine = demo.build_demo_engine()
        self._demo_cache = None

    def plan(self, req: dict) -> dict:
        goal = GoalManifold(
            target_mean=np.array(req["target_mean"], dtype=np.float64),
            target_min=np.array(req["target_min"], dtype=np.float64),
            horizon_steps=int(req.get("horizon_steps", 4)),
            exceed_margin=float(req.get("exceed_margin", 0.05)),
        )
        x0 = np.array(req.get("x0", demo.DEMO_X0), dtype=np.float64)
        result = self.engine.synthesize_plan(
            x0,
            goal,
            demo.forward_step_fn,
            demo.candidate_actions_fn,
            start_time=str(req.get("start_time", "2026-12-22T09:00:00Z")),
            step_duration_seconds=float(req.get("step_duration_seconds", 900.0)),
            n_backward_paths=int(req.get("n_backward_paths", 192)),
            beta=float(req.get("beta", 1.5)),
            beam_width=int(req.get("beam_width", 16)),
            seed=int(req.get("seed", 42)),
        )
        return result.to_dict()

    def verify(self, plan: dict) -> dict:
        return verify_plan(plan, self.engine, demo.forward_step_fn)

    def demo_payload(self) -> dict:
        if self._demo_cache is None:
            goal = demo.make_demo_goal(4)
            plan = self.plan(
                {
                    "target_mean": goal.target_mean.tolist(),
                    "target_min": goal.target_min.tolist(),
                    "horizon_steps": 4,
                }
            )
            self._demo_cache = {"plan": plan, "verify": self.verify(plan)}
        return self._demo_cache


def make_handler(service: DemoService):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep the console quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code: int, obj):
            self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

        def _read_json(self) -> dict:
            n = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self._send(200, _INDEX.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/demo":
                try:
                    self._send_json(200, service.demo_payload())
                except Exception as exc:  # surface, never crash the server
                    self._send_json(500, {"error": str(exc)})
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self):
            try:
                if self.path == "/api/plan":
                    self._send_json(200, {"plan": service.plan(self._read_json())})
                elif self.path == "/api/verify":
                    body = self._read_json()
                    self._send_json(200, {"verify": service.verify(body["plan"])})
                else:
                    self._send_json(404, {"error": "not found"})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})

    return Handler


def make_server(port: int = 8765) -> ThreadingHTTPServer:
    service = DemoService()
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(service))


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    server = make_server(port)
    print(f"RETROTOA UI (internal, advisory only) at http://127.0.0.1:{port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
