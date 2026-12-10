"""Cloud session event retrieval, account routing, and watcher integration."""

import json
import sqlite3
import subprocess
from unittest import mock

import pytest

from watcher.core import copilot_remote
from watcher.core.base import Status
from watcher.watchers import copilot_session

SID = "11111111-2222-3333-4444-555555555555"
TARGET = copilot_remote.CloudSession(SID, "work", "github.com")
EVENTS = [
    {"type": "assistant.turn_start", "id": "start", "data": {}},
    {"type": "assistant.turn_end", "id": "finished", "data": {}},
]


def response(data):
    """Build a successful GitHub CLI JSON response."""
    return subprocess.CompletedProcess(["gh"], 0, json.dumps(data), "")


def metadata(updated="2026-12-10T16:15:15Z"):
    """Build the cloud revision response."""
    return response({"id": SID, "state": "idle", "last_updated_at": updated})


def snapshot(events=EVENTS):
    """Build a complete, filtered event snapshot."""
    return response({"complete": True, "events": events})


@pytest.fixture
def cloud_db(tmp_path):
    """Create Desktop cloud metadata without credentials or local session logs."""
    db = tmp_path / "data.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT, title TEXT, execution_location TEXT)")
        conn.execute("CREATE TABLE remote_environments (id TEXT, kind_json TEXT)")
        conn.execute("CREATE TABLE accounts (id TEXT, login TEXT, host TEXT)")
        conn.execute(
            "INSERT INTO sessions VALUES (?, 'Cloud work', ?)",
            (SID, json.dumps({"kind": "remote", "host_id": "cloud-host"})),
        )
        conn.execute(
            "INSERT INTO remote_environments VALUES ('cloud-host', ?)",
            (json.dumps({"kind": "missionControl", "githubAccount": {"accountId": "owner"}}),),
        )
        conn.execute("INSERT INTO accounts VALUES ('owner', 'work', 'github.com')")
    return str(db)


def test_resolves_cloud_owner_without_reading_credentials(cloud_db):
    """Session routing uses its host's account, not Desktop's default identity."""
    assert copilot_remote.cloud_session(SID, cloud_db) == TARGET
    assert copilot_remote.cloud_session("not-found", cloud_db) is None


def test_local_and_older_desktop_schemas_need_no_cloud_access(cloud_db, tmp_path):
    """Local sessions and Desktop versions predating cloud support keep the local reader."""
    with sqlite3.connect(cloud_db) as conn:
        conn.execute("UPDATE sessions SET execution_location = 'local'")
    assert copilot_remote.cloud_session(SID, cloud_db) is None
    old_db = str(tmp_path / "old.db")
    with sqlite3.connect(old_db) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT)")
    assert copilot_remote.cloud_session(SID, old_db) is None
    assert copilot_remote.cloud_session(SID, str(tmp_path / "absent.db")) is None


def test_ssh_hosts_are_not_routed_to_github(cloud_db):
    """An SSH execution host is not a Mission Control session."""
    with sqlite3.connect(cloud_db) as conn:
        conn.execute("UPDATE remote_environments SET kind_json = ?", (json.dumps({"kind": "ssh"}),))
    assert copilot_remote.cloud_session(SID, cloud_db) is None


@pytest.mark.parametrize("table", ["accounts", "remote_environments"])
def test_missing_cloud_account_or_host_is_explicit(cloud_db, table):
    """Missing cloud routing metadata must not silently fall back to local history."""
    with sqlite3.connect(cloud_db) as conn:
        conn.execute(f"DELETE FROM {table}")
    with pytest.raises(copilot_remote.RemoteSessionError):
        copilot_remote.cloud_session(SID, cloud_db)


def test_events_cache_is_scoped_to_account_and_remote_revision():
    """Poll metadata every time and refetch events on revision or identity changes."""
    reader = copilot_remote.CloudEventReader()
    other = copilot_remote.CloudSession(SID, "personal", "github.com")
    types = ("assistant.turn_start", "assistant.turn_end")
    with mock.patch.object(
        copilot_remote, "run_gh",
        side_effect=[
            metadata(), snapshot(), metadata(), metadata("new"), snapshot(),
            metadata("new"), snapshot(),
        ],
    ) as run:
        assert reader.read(TARGET, types) == EVENTS
        assert reader.read(TARGET, types) == EVENTS
        assert reader.read(TARGET, types) == EVENTS
        assert reader.read(other, types) == EVENTS
    assert run.call_count == 7
    assert run.call_args_list[0].kwargs["account"] == "work"
    assert run.call_args_list[-1].kwargs["account"] == "personal"
    args = run.call_args_list[1].args
    assert args[args.index("--jq") + 1].startswith("{complete:")
    assert "/cmc_internal/api/agents/sessions/" + SID + "/events" in args


def test_missing_revision_is_not_cached():
    """A missing revision cannot prove that cached events are current."""
    reader = copilot_remote.CloudEventReader()
    with mock.patch.object(
        copilot_remote, "run_gh", side_effect=[metadata(None), snapshot(), metadata(None), snapshot()]
    ) as run:
        reader.read(TARGET, ())
        reader.read(TARGET, ())
    assert run.call_count == 4


@pytest.mark.parametrize(
    "bad",
    [
        {"complete": False, "events": EVENTS},
        {"complete": True, "events": None},
        {"complete": True, "events": ["not an event"]},
        {"complete": True, "events": [{"type": "assistant.turn_end", "data": "invalid"}]},
    ],
)
def test_incomplete_or_malformed_events_are_not_cached(bad):
    """Rejected snapshots surface errors and are retried on the next poll."""
    reader = copilot_remote.CloudEventReader()
    with mock.patch.object(
        copilot_remote, "run_gh", side_effect=[metadata(), response(bad), metadata(), snapshot()]
    ):
        with pytest.raises(copilot_remote.RemoteSessionError):
            reader.read(TARGET, ())
        assert reader.read(TARGET, ()) == EVENTS


def test_api_failure_never_returns_cached_completion():
    """Access failures cannot turn into a stale success notification."""
    reader = copilot_remote.CloudEventReader()
    denied = subprocess.CompletedProcess(["gh"], 1, "", "HTTP 403: access denied")
    with mock.patch.object(copilot_remote, "run_gh", side_effect=[metadata(), snapshot(), denied]):
        assert reader.read(TARGET, ()) == EVENTS
        with pytest.raises(copilot_remote.RemoteSessionError, match="403"):
            reader.read(TARGET, ())


@pytest.mark.parametrize(
    "failure,message",
    [(FileNotFoundError(), "gh"), (subprocess.TimeoutExpired("gh", 30), "timed out")],
)
def test_missing_cli_and_timeout_are_actionable_errors(failure, message):
    """Missing prerequisites and timeouts provide a useful failure reason."""
    with mock.patch.object(copilot_remote, "run_gh", side_effect=failure):
        with pytest.raises(copilot_remote.RemoteSessionError, match=message):
            copilot_remote.CloudEventReader().read(TARGET, ())


def test_wrong_session_metadata_is_rejected():
    """Do not derive status from another session's events."""
    with mock.patch.object(copilot_remote, "run_gh", return_value=response({"id": "different"})) as run:
        with pytest.raises(copilot_remote.RemoteSessionError, match="different cloud session"):
            copilot_remote.CloudEventReader().read(TARGET, ())
    assert run.call_count == 1


def test_cloud_watcher_ignores_stale_local_log_and_notifies_once(cloud_db, tmp_path):
    """Cloud events take precedence and preserve completion markers and acknowledgments."""
    state = tmp_path / SID
    state.mkdir()
    (state / "events.jsonl").write_text(json.dumps(EVENTS[0]))
    with mock.patch.object(copilot_session, "APP_DB_PATH", cloud_db), mock.patch.object(
        copilot_session, "SESSION_STATE_DIR", str(tmp_path)
    ), mock.patch.object(copilot_remote, "run_gh", side_effect=[metadata(), snapshot(), metadata()]):
        watcher = copilot_session.CopilotSessionWatcher(SID)
        result = watcher.check()
        assert result.status == Status.SUCCESS
        assert result.newly_actionable
        assert watcher.last_completed == "turn:finished"
        assert not watcher.check().newly_actionable
        watcher.acknowledge()
        assert watcher.acknowledged_completed == "turn:finished"
    assert copilot_session.app_title(SID, cloud_db) == "Cloud work"


def test_cloud_input_and_failure_do_not_require_a_local_log(cloud_db, tmp_path):
    """Remote questions notify normally; a subsequent read failure clears stale attention."""
    ask = {"type": "tool.execution_start", "id": "ask", "data": {
        "toolCallId": "question", "toolName": "ask_user", "arguments": {"question": "Proceed?"},
    }}
    with mock.patch.object(copilot_session, "APP_DB_PATH", cloud_db), mock.patch.object(
        copilot_session, "SESSION_STATE_DIR", str(tmp_path)
    ), mock.patch.object(
        copilot_remote, "run_gh",
        side_effect=[metadata(), snapshot([EVENTS[0], ask]), FileNotFoundError()],
    ):
        watcher = copilot_session.CopilotSessionWatcher(SID)
        result = watcher.check()
        assert result.status == Status.APPROVAL_REQUIRED
        assert result.newly_actionable and "Proceed?" in result.detail
        result = watcher.check()
        assert result.status == Status.ERROR
        assert not result.unacknowledged and not watcher.unacknowledged
        assert "session log" in result.detail
        assert watcher._session_status == Status.ERROR


def test_cloud_nudge_cannot_use_a_stale_local_log(cloud_db, tmp_path):
    """Reading cloud history must never cause an Accessibility prompt to be submitted."""
    state = tmp_path / SID
    state.mkdir()
    (state / "events.jsonl").write_text(json.dumps(EVENTS[-1]))
    with mock.patch.object(copilot_session, "APP_DB_PATH", cloud_db), mock.patch.object(
        copilot_session, "SESSION_STATE_DIR", str(tmp_path)
    ), mock.patch.object(copilot_session.ax_helper, "send_copilot_message") as send:
        watcher = copilot_session.CopilotSessionWatcher(SID)
        with pytest.raises(copilot_session.ax_helper.AxHelperError, match="only supported for local"):
            watcher.nudge_agent_merge()
    send.assert_not_called()
