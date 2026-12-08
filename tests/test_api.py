"""Tests for the local HTTP API."""

from __future__ import annotations

import http.client
import json
import threading
from unittest import mock

import pytest

from tests.test_engine import FakeWatcher  # noqa: F401 - also reused via the fixture below
from watcher.api.server import WatcherApiServer
from watcher.core import registry
from watcher.core.engine import Engine
from watcher.watchers.copilot_session import CopilotSessionWatcher

TOKEN = "test-token"


@pytest.fixture
def server(tmp_path, monkeypatch):
    """Serve an engine over the API on a free port."""
    monkeypatch.setattr("watcher.core.scheduler.Scheduler.poll_once_async", lambda self, force=False: None)
    registry.register(FakeWatcher)
    engine = Engine(config_path=tmp_path / "config.json", check_updates=False, deliver_notifications=False)
    srv = WatcherApiServer(engine, token=TOKEN)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    registry._REGISTRY.pop("fake", None)


def call(server, method, path, body=None, token=TOKEN, host=None):
    """Make one API request and return (status, decoded JSON or None)."""
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if host:
        headers["Host"] = host
    payload = json.dumps(body) if body is not None else None
    if payload:
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, (json.loads(raw) if raw else None)


def test_requires_token(server):
    """Requests without a valid bearer token get 401."""
    assert call(server, "GET", "/v1/state", token=None)[0] == 401
    assert call(server, "GET", "/v1/state", token="wrong")[0] == 401


def test_rejects_non_loopback_host(server):
    """A non-loopback Host header (DNS rebinding) gets 403."""
    assert call(server, "GET", "/v1/state", host="evil.example.com")[0] == 403
    assert call(server, "GET", "/v1/state", host=f"localhost:{server.port}")[0] == 200


def test_watcher_crud_flow(server):
    """Create, read, patch, acknowledge and delete a watcher."""
    status, created = call(server, "POST", "/v1/watchers", {"url": "fake://one", "label": "One"})
    assert status == 201 and created["label"] == "One"
    wid = created["id"]

    assert call(server, "GET", "/v1/watchers")[1][0]["id"] == wid
    assert call(server, "GET", f"/v1/watchers/{wid}")[1]["url"] == "fake://one"

    status, patched = call(server, "PATCH", f"/v1/watchers/{wid}", {"notes": "remember"})
    assert status == 200 and patched["notes"] == "remember"

    status, acked = call(server, "POST", f"/v1/watchers/{wid}/acknowledge")
    assert status == 200 and acked["unacknowledged"] is False

    assert call(server, "DELETE", f"/v1/watchers/{wid}")[0] == 204
    assert call(server, "GET", f"/v1/watchers/{wid}")[0] == 404
    assert call(server, "DELETE", f"/v1/watchers/{wid}")[0] == 404


def test_validation_errors(server):
    """Bad input maps to 400/404/422."""
    assert call(server, "POST", "/v1/watchers", {})[0] == 400
    assert call(server, "POST", "/v1/watchers", {"url": 5})[0] == 400
    assert call(server, "POST", "/v1/watchers", {"url": "https://example.com"})[0] == 422
    assert call(server, "PATCH", "/v1/watchers/missing", {"label": "x"})[0] == 404
    assert call(server, "GET", "/v1/nope")[0] == 404


def test_settings_and_state(server):
    """Settings can be patched and appear in /state."""
    status, settings = call(
        server,
        "PATCH",
        "/v1/settings",
        {"mode": "Away", "poll_interval": 20, "auto_nudge_agent_merge": True},
    )
    assert status == 200 and settings["mode"] == "Away"
    assert settings["auto_nudge_agent_merge"] is True
    assert call(server, "PATCH", "/v1/settings", {"mode": "Bogus"})[0] == 422
    assert call(server, "PATCH", "/v1/settings", {"bogus": 1})[0] == 422

    state = call(server, "GET", "/v1/state")[1]
    assert state["settings"]["poll_interval"] == 20 and state["watchers"] == [] and state["update"] is None


def test_processes_lists_terminal_commands(server):
    """GET /v1/processes returns the terminal command listing."""
    listing = [{"pid": 1, "tty": "ttys001", "started": 1.0, "elapsed": 2, "command": "sleep 9", "cwd": "/"}]
    with mock.patch("watcher.api.server.processes.list_terminal_commands", return_value=listing):
        assert call(server, "GET", "/v1/processes") == (200, listing)


def test_shutdown_sets_flag(server):
    """POST /v1/shutdown asks the host process to exit."""
    assert call(server, "POST", "/v1/shutdown")[0] == 202
    assert server.shutdown_requested.is_set()


def test_event_stream_sends_state_then_events(server):
    """The SSE stream sends the full state first, then live events."""
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    conn.request("GET", "/v1/events", headers={"Authorization": f"Bearer {TOKEN}"})
    resp = conn.getresponse()
    assert resp.status == 200 and resp.getheader("Content-Type") == "text/event-stream"

    def read_event():
        """Read one SSE frame as a dict of field -> value."""
        lines = []
        while True:
            line = resp.fp.readline().decode().rstrip("\n")
            if not line:
                return dict(part.split(": ", 1) for part in lines)
            lines.append(line)

    assert read_event()["event"] == "state"
    call(server, "POST", "/v1/watchers", {"url": "fake://one"})
    event = read_event()
    assert event["event"] == "watcher_added"
    assert json.loads(event["data"])["watcher"]["url"] == "fake://one"
    conn.close()


def test_reorder_endpoint(server):
    """POST /v1/watchers/order reorders and validates its body."""
    ids = []
    for n in "ab":
        status, body = call(server, "POST", "/v1/watchers", {"url": f"fake://{n}"})
        ids.append(body["id"])
    status, order = call(server, "POST", "/v1/watchers/order", {"ids": ids[::-1]})
    assert status == 200 and order == ids[::-1]
    assert call(server, "POST", "/v1/watchers/order", {"ids": "x"})[0] == 400


def test_copilot_sessions_endpoint(server):
    """The endpoint passes the limit query through and rejects a bad one."""
    with mock.patch("watcher.core.copilot_sessions.list_sessions", return_value=[]) as listing:
        assert call(server, "GET", "/v1/copilot-sessions?limit=10") == (200, [])
        listing.assert_called_with(10)
        assert call(server, "GET", "/v1/copilot-sessions?limit=x")[0] == 422


def test_nudge_endpoint_targets_copilot_watcher(server):
    """The manual nudge endpoint invokes delivery only for a Copilot watcher."""
    watcher = CopilotSessionWatcher("11111111-2222-3333-4444-555555555555")
    server.engine.watchers[watcher.id] = watcher
    with mock.patch.object(watcher, "nudge_agent_merge") as nudge:
        status, body = call(server, "POST", f"/v1/watchers/{watcher.id}/nudge")
    assert status == 200 and body["id"] == watcher.id
    nudge.assert_called_once_with()

    status, created = call(server, "POST", "/v1/watchers", {"url": "fake://one"})
    assert status == 201
    assert call(server, "POST", f"/v1/watchers/{created['id']}/nudge")[0] == 404


def test_merge_endpoint_targets_watchers_pr(server):
    """The merge endpoint dispatches direct and linked PR requests."""
    with mock.patch.object(server.engine, "merge_pull_request", return_value={"id": "w"}) as merge:
        assert call(
            server,
            "POST",
            "/v1/watchers/w/merge",
            {"url": "https://github.com/o/repo/pull/42"},
        ) == (200, {"id": "w"})

    merge.assert_called_once_with("w", "https://github.com/o/repo/pull/42")
