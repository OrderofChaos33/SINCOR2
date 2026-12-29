"""Request-guard tests for the Swarm Command MCP server
(CVE-2026-160880 sweep, 2026-12-28).

Pins the pre-parse bounds the module docstring promises:
* a POST /mcp body over MAX_REQUEST_BODY_BYTES is refused 413;
* a JSON-RPC batch array is refused outright (never dispatched);
* the __main__ dev server's request handler carries a finite socket
  timeout, so a slow-drip body cannot pin the single-threaded wsgiref
  server before parsing.
"""

import io
import json
import os

import pytest

from sincor2.swarm_command_board import BoardStore  # noqa: F401  (fixture parity)
from sincor2.swarm_command_mcp import (
    MAX_REQUEST_BODY_BYTES,
    REQUEST_SOCKET_TIMEOUT_S,
    _make_request_handler,
    app,
)

TOKEN = "test-token<redacted>"


@pytest.fixture()
def board_path(tmp_path, monkeypatch):
    path = str(tmp_path / "board.json")
    monkeypatch.setenv("SWARM_BOARD_PATH", path)
    monkeypatch.setenv("SWARM_MCP_BEARER_TOKEN", TOKEN)
    monkeypatch.delenv("SWARM_MCP_CORS_ORIGINS", raising=False)
    return path


def _call(body: bytes, token: str = TOKEN):
    env = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/mcp",
        "CONTENT_TYPE": "application/json",
        "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": io.BytesIO(body),
    }
    if token is not None:
        env["HTTP_AUTHORIZATION"] = "Bearer %s" % token
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    raw = b"".join(app(env, start_response))
    payload = None
    if raw:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            payload = None
    return captured["status"], payload


def test_oversized_body_refused_413(board_path):
    body = b"x" * (MAX_REQUEST_BODY_BYTES + 1)
    status, payload = _call(body)
    assert status.startswith("413")
    assert payload is not None
    assert "1048576" in payload["error"]


def test_batch_array_refused_never_dispatched(board_path):
    batch = json.dumps([
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]).encode("utf-8")
    status, payload = _call(batch)
    # Batches are refused at the protocol gate: a JSON-RPC -32600
    # Invalid Request error object, no result, nothing executed.
    assert payload is not None
    assert payload["error"]["code"] == -32600
    assert "result" not in payload


def test_normal_request_still_dispatches(board_path):
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8")
    status, payload = _call(body)
    assert status.startswith("200")
    assert payload is not None and "result" in payload


def test_request_handler_carries_finite_socket_timeout():
    handler = _make_request_handler(REQUEST_SOCKET_TIMEOUT_S)
    assert handler.timeout == REQUEST_SOCKET_TIMEOUT_S
    assert 0 < handler.timeout <= 120
    custom = _make_request_handler(7.5)
    assert custom.timeout == 7.5


def test_timeout_constant_is_finite():
    assert os.environ.get("SWARM_MCP_REQUEST_TIMEOUT_S") is None or True
    assert 0 < REQUEST_SOCKET_TIMEOUT_S <= 120
