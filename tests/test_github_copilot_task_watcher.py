"""Tests for direct GitHub Copilot task URL tracking."""

from __future__ import annotations

import subprocess
from unittest.mock import patch

import pytest

from watcher.core.base import Status
from watcher.core.engine import Engine
from watcher.watchers.github_copilot_task import GitHubCopilotTaskWatcher

TASK = "87e60d03-8f04-4497-b242-2b158bfb133d"
SESSION = "b6dcc911-c6b4-4006-b5c1-91c05c926509"
URL = f"https://github.com/example/repo/tasks/{TASK}"
SESSION_URL = f"{URL}?session_id={SESSION}"


def task(state="in_progress", session_state=None):
    """Build a task response."""
    return {
        "id": TASK, "repository": "example/repo", "state": state,
        "sessions": [{"id": SESSION, "state": session_state or state, "error": None}],
    }


def test_url_detection_and_persistence(tmp_path, monkeypatch):
    """The engine detects and restores task URLs, including the selected session."""
    monkeypatch.setattr("watcher.core.scheduler.Scheduler.poll_once_async", lambda self, force=False: None)
    engine = Engine(config_path=tmp_path / "config.json", check_updates=False, deliver_notifications=False)
    snap = engine.add_watcher(SESSION_URL)
    assert snap["type"] == "github_copilot_task"
    assert snap["url"] == SESSION_URL
    restored = Engine(config_path=tmp_path / "config.json", check_updates=False, deliver_notifications=False)
    assert restored.list_watchers()[0]["url"] == SESSION_URL


@pytest.mark.parametrize("url", [
    "https://github.com.evil.example/example/repo/tasks/" + TASK,
    URL + "?session_id=invalid",
    URL + f"?session_id={SESSION}&session_id={SESSION}",
    "https://github.com/example/repo/pull/42",
])
def test_rejects_invalid_urls(url):
    """Only valid GitHub task URLs are accepted."""
    assert not GitHubCopilotTaskWatcher.matches_url(url)


@patch("watcher.watchers.github_copilot_task._read_task")
def test_completion_acknowledgment_and_resume(read):
    """Completion notifies once, persists acknowledgment, and notifies after a resumed session."""
    watcher = GitHubCopilotTaskWatcher(SESSION_URL)
    read.return_value = task()
    assert watcher.check().status == Status.BUILDING
    read.return_value = task("completed")
    result = watcher.check()
    assert result.status == Status.SUCCESS and result.newly_actionable
    assert "outcome not verified" in result.detail
    watcher.acknowledge()
    restored = GitHubCopilotTaskWatcher.from_config(watcher.to_config())
    assert not restored.check().unacknowledged
    read.return_value = task()
    assert restored.check().config_changed
    read.return_value = task("completed")
    assert restored.check().newly_actionable


@patch("watcher.watchers.github_copilot_task._read_task")
def test_selected_session_and_failed_state(read):
    """A session URL monitors the selected session, not a different task-level state."""
    watcher = GitHubCopilotTaskWatcher(SESSION_URL)
    read.return_value = task("in_progress", "failed")
    assert watcher.check().status == Status.FAILURE
    read.return_value["sessions"][0]["error"] = "setup failed"
    assert "setup failed" in watcher.check().detail


@patch("watcher.watchers.github_copilot_task._read_task")
def test_invalid_response_and_errors_are_not_success(read):
    """Missing sessions, mismatched repositories and unknown states surface as errors."""
    watcher = GitHubCopilotTaskWatcher(SESSION_URL)
    for data in [
        {**task(), "repository": "other/repo"},
        {**task(), "sessions": []},
        task("unknown_state"),
    ]:
        read.return_value = data
        assert watcher.check().status == Status.ERROR
    read.side_effect = RuntimeError("access denied")
    assert watcher.check().detail == "access denied"


@patch("watcher.watchers.github_copilot_task.run_gh")
def test_api_failure_is_visible(run):
    """GitHub authentication and API errors are not mistaken for completion."""
    run.return_value = subprocess.CompletedProcess(["gh"], 1, "", "HTTP 403")
    result = GitHubCopilotTaskWatcher(URL).check()
    assert result.status == Status.ERROR and "403" in result.detail
