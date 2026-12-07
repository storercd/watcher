"""Unit tests for the Copilot app session watcher, using synthetic event logs."""

import json
import os
import tempfile
import unittest
from unittest import mock

import pytest

from watcher.core.base import CheckResult, Status
from watcher.watchers import copilot_session
from watcher.watchers.copilot_session import CopilotSessionWatcher
from watcher.watchers.github_pr import GitHubPRWatcher

SID = "11111111-2222-3333-4444-555555555555"


def ev(kind, **data):
    """Ev."""
    return {"type": kind, "data": data, "id": f"id-{kind}-{len(json.dumps(data))}"}


class CopilotSessionWatcherTests(unittest.TestCase):
    """Status derivation and config round-tripping."""

    def setUp(self):
        """Setup."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(copilot_session, "SESSION_STATE_DIR", self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.makedirs(os.path.join(self.tmp.name, SID))
        self.w = CopilotSessionWatcher(SID)

    def write(self, events, extra=""):
        """Write."""
        with open(os.path.join(self.tmp.name, SID, "events.jsonl"), "w") as f:
            for e in events:
                f.write(json.dumps(e) + "\n")
            f.write(extra)

    def test_matches(self):
        """Test matches."""
        self.assertTrue(CopilotSessionWatcher.matches_url(SID))
        self.assertTrue(CopilotSessionWatcher.matches_url("copilot-session:" + SID))
        self.assertTrue(CopilotSessionWatcher.matches_url("ghapp://sessions/" + SID))
        self.assertFalse(CopilotSessionWatcher.matches_url("https://example.com"))

    def test_running_then_done_notifies_once(self):
        """Test running then done notifies once."""
        self.write([ev("session.start"), ev("user.message"), ev("assistant.turn_start", turnId="0")])
        self.assertEqual(self.w.check().status, Status.BUILDING)
        self.write([ev("session.start"), ev("assistant.turn_start"), ev("assistant.turn_end", turnId="0")])
        r = self.w.check()
        self.assertEqual(r.status, Status.SUCCESS)
        self.assertTrue(r.newly_actionable)
        self.assertFalse(self.w.check().newly_actionable)
        self.w.acknowledge()
        self.assertFalse(self.w.check().unacknowledged)

    def test_ask_user_pending_then_answered(self):
        """Test ask user pending then answered."""
        base = [ev("assistant.turn_start"), ev("tool.execution_start", toolCallId="a", toolName="ask_user",
                                                arguments={"question": "Ok?"})]
        self.write(base)
        r = self.w.check()
        self.assertEqual(r.status, Status.APPROVAL_REQUIRED)
        self.assertIn("Ok?", r.detail)
        self.write(base + [ev("tool.execution_complete", toolCallId="a")])
        self.assertEqual(self.w.check().status, Status.BUILDING)

    def test_permission_pending(self):
        """Test permission pending."""
        self.write([ev("permission.requested", requestId="r", permissionRequest={"toolName": "bash"})])
        self.assertEqual(self.w.check().status, Status.APPROVAL_REQUIRED)
        self.write([ev("permission.requested", requestId="r"), ev("permission.completed", requestId="r")])
        self.assertNotEqual(self.w.check().status, Status.APPROVAL_REQUIRED)

    def test_abort_and_bad_lines(self):
        """Test abort and bad lines."""
        self.write([ev("assistant.turn_start"), ev("abort", reason="user_initiated")], extra='{"type": "x"')
        self.assertEqual(self.w.check().status, Status.IDLE)

    def test_task_complete_is_actionable_even_with_agent_merge(self):
        """Agent Merge completion fires instead of returning to its idle watcher state."""
        self.write(
            [
                ev("assistant.turn_start"),
                ev("session.task_complete"),
                ev("assistant.turn_end"),
                ev("session.shutdown"),
            ]
        )
        with mock.patch.object(
            copilot_session, "agent_merge_pr", return_value="PR #42"
        ):
            result = self.w.check()
        self.assertEqual(result.status, Status.SUCCESS)
        self.assertEqual(result.detail, "Agent Merge task complete")
        self.assertTrue(result.newly_actionable)
        self.assertTrue(result.unacknowledged)

    def test_missing_log_is_error(self):
        """Test missing log is error."""
        self.assertEqual(self.w.check().status, Status.ERROR)

    def test_config_roundtrip(self):
        """Test config roundtrip."""
        again = CopilotSessionWatcher.from_config(self.w.to_config())
        self.assertEqual(again.session_id, SID)
        self.assertEqual(again.display_url, "ghapp://sessions/" + SID)


if __name__ == "__main__":
    unittest.main()


def test_is_archived(tmp_path):
    """Sessions are archived only when their workspace row has archived_at set."""
    import sqlite3

    from watcher.watchers.copilot_session import is_archived

    db = str(tmp_path / "data.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE workspaces (id TEXT, session_id TEXT, archived_at TEXT)")
    conn.execute("INSERT INTO workspaces VALUES ('w1', 's1', '2026-01-01T00:00:00Z')")
    conn.execute("INSERT INTO workspaces VALUES ('w2', 's2', NULL)")
    conn.execute("CREATE TABLE sessions (id TEXT, archived_at TEXT)")
    conn.execute("INSERT INTO sessions VALUES ('chat1', '2026-01-01T00:00:00Z')")
    conn.execute("INSERT INTO sessions VALUES ('chat2', NULL)")
    conn.commit()
    conn.close()
    assert is_archived("chat1", db)
    assert not is_archived("chat2", db)
    assert is_archived("s1", db)
    assert is_archived("w1", db)
    assert not is_archived("s2", db)
    assert not is_archived("s1", str(tmp_path / "missing.db"))


def test_app_title(tmp_path):
    """The app title is read from workspaces.name by session or workspace ID."""
    import sqlite3

    from watcher.watchers.copilot_session import app_title

    db = str(tmp_path / "data.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE workspaces (id TEXT, session_id TEXT, name TEXT)")
    conn.execute("INSERT INTO workspaces VALUES ('w1', 's1', 'Real title')")
    conn.execute("INSERT INTO workspaces VALUES ('w2', 's2', '')")
    conn.commit()
    conn.close()
    assert app_title("s1", db) == "Real title"
    assert app_title("w1", db) == "Real title"
    assert app_title("s2", db) == ""
    assert app_title("s1", str(tmp_path / "missing.db")) == ""


def test_agent_merge_pr(tmp_path):
    """Agent merge counts only when enabled and the session's PR is open and unmerged."""
    import sqlite3

    from watcher.watchers.copilot_session import agent_merge_pr

    db = str(tmp_path / "data.db")
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE workspaces (id TEXT, session_id TEXT, agent_merge_enabled INTEGER, "
        "created_pr_number INTEGER, created_pr_state TEXT, created_pr_merged_at TEXT)"
    )
    conn.execute("INSERT INTO workspaces VALUES ('w1', 's1', 1, 42, 'open', NULL)")
    conn.execute("INSERT INTO workspaces VALUES ('w2', 's2', 0, 43, 'open', NULL)")
    conn.execute("INSERT INTO workspaces VALUES ('w3', 's3', 1, 44, 'closed', NULL)")
    conn.execute("INSERT INTO workspaces VALUES ('w4', 's4', 1, 45, 'open', '2026-01-01T00:00:00Z')")
    conn.commit()
    conn.close()
    assert agent_merge_pr("s1", db) == "PR #42"
    assert agent_merge_pr("w1", db) == "PR #42"
    assert agent_merge_pr("s2", db) == ""
    assert agent_merge_pr("s3", db) == ""
    assert agent_merge_pr("s4", db) == ""
    assert agent_merge_pr("s1", str(tmp_path / "missing.db")) == ""


def test_associated_pr_prefers_created_pr_and_falls_back_to_source(tmp_path):
    """Created PRs are preferred, while source PR sessions still link correctly."""
    import sqlite3

    from watcher.watchers.copilot_session import associated_pr

    db = str(tmp_path / "data.db")
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE workspaces (id TEXT, session_id TEXT, created_pr_repo_full_name TEXT, "
        "created_pr_number INTEGER, created_pr_html_url TEXT, created_pr_state TEXT, "
        "created_pr_merged_at TEXT, source_pr_repo_full_name TEXT, source_pr_number INTEGER, "
        "source_pr_html_url TEXT, source_pr_state TEXT, source_pr_merged_at TEXT)"
    )
    conn.execute(
        "INSERT INTO workspaces VALUES ('w1', 'created', 'o/new', 42, NULL, 'open', NULL, "
        "'o/source', 10, NULL, 'closed', '2026-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO workspaces VALUES ('w2', 'source', NULL, NULL, NULL, NULL, NULL, "
        "'o/source', 11, 'https://github.com/o/source/pull/11', 'closed', NULL)"
    )
    conn.commit()
    conn.close()

    assert associated_pr("created", db) == {
        "repository": "o/new",
        "number": 42,
        "url": "https://github.com/o/new/pull/42",
        "state": "open",
    }
    assert associated_pr("source", db)["url"] == "https://github.com/o/source/pull/11"
    assert associated_pr("missing", db) == {}


def test_scheduled_check(tmp_path):
    """Only unpaused automations with a next run count as a pending scheduled check."""
    import sqlite3

    from watcher.watchers.copilot_session import scheduled_check

    db = str(tmp_path / "data.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE session_automations (session_id TEXT, next_run_at TEXT, paused_at TEXT)")
    conn.execute("INSERT INTO session_automations VALUES ('s1', '2026-11-02T19:22:40.000Z', NULL)")
    conn.execute("INSERT INTO session_automations VALUES ('s2', '2026-11-02T19:22:40.000Z', '2026-11-02T18:00:00Z')")
    conn.execute("INSERT INTO session_automations VALUES ('s3', NULL, NULL)")
    conn.commit()
    conn.close()
    assert scheduled_check("s1", db) == "2026-11-02T19:22:40.000Z"
    assert scheduled_check("s2", db) == ""
    assert scheduled_check("s3", db) == ""
    assert scheduled_check("s4", db) == ""
    assert scheduled_check("s1", str(tmp_path / "missing.db")) == ""


def test_default_label_includes_repo(tmp_path):
    """The default label includes the repository name from workspace.yaml."""
    sid = "11111111-2222-3333-4444-555555555555"
    (tmp_path / sid).mkdir()
    (tmp_path / sid / "workspace.yaml").write_text("repository: storercd/watcher\nname: My task\n")
    with mock.patch.object(copilot_session, "SESSION_STATE_DIR", str(tmp_path)), mock.patch.object(
        copilot_session, "APP_DB_PATH", str(tmp_path / "none.db")
    ):
        assert CopilotSessionWatcher(sid).default_label() == "Copilot: [watcher] My task"


def test_automatic_label_refreshes_but_custom_label_does_not(tmp_path):
    """Generated Copilot labels follow title changes without overwriting custom names."""
    sid = "11111111-2222-3333-4444-555555555555"
    (tmp_path / sid).mkdir()
    (tmp_path / sid / "workspace.yaml").write_text("repository: storercd/watcher\nname: Old task\n")
    with mock.patch.object(copilot_session, "SESSION_STATE_DIR", str(tmp_path)), mock.patch.object(
        copilot_session, "APP_DB_PATH", str(tmp_path / "none.db")
    ):
        automatic = CopilotSessionWatcher(sid)
        custom = CopilotSessionWatcher(sid, label="My important task")
        assert automatic.refresh_default_label() is False

        (tmp_path / sid / "workspace.yaml").write_text("repository: storercd/watcher\nname: New task\n")
        assert automatic.refresh_default_label() is True
        assert automatic.label == "Copilot: [watcher] New task"
        assert custom.refresh_default_label() is False
        assert custom.label == "My important task"


def test_legacy_generated_copilot_label_is_automatic(tmp_path):
    """Pre-metadata Copilot labels generated by the app are recognized during migration."""
    entry = {
        "watcher_type": "copilot_session",
        "id": "watcher-id",
        "label": "Copilot: [Maps] MAPS-123 jira task",
        "session_id": SID,
    }
    with mock.patch.object(copilot_session, "SESSION_STATE_DIR", str(tmp_path)), mock.patch.object(
        copilot_session, "APP_DB_PATH", str(tmp_path / "none.db")
    ):
        watcher = CopilotSessionWatcher.from_config(entry)
        assert watcher.legacy_label_was_automatic(watcher.label) is True
        assert CopilotSessionWatcher(SID, label="My Copilot notes").legacy_label_was_automatic(
            "My Copilot notes"
        ) is False


def test_busy_children_keep_project_running(tmp_path):
    """A finished coordinator session reports running while a child session it created is busy."""
    import sqlite3

    parent, child = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002"
    state = tmp_path / "state"
    for sid, events in ((parent, [ev("user.message"), ev("assistant.turn_end")]), (child, [ev("user.message")])):
        (state / sid).mkdir(parents=True)
        (state / sid / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events))
    db = str(tmp_path / "data.db")
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE workspaces (id TEXT, session_id TEXT, name TEXT, archived_at TEXT, "
        "creator_session_id TEXT, coordinating_creator_session_id TEXT)"
    )
    conn.execute("INSERT INTO workspaces VALUES ('w1', ?, 'Child task', NULL, ?, NULL)", (child, parent))
    conn.commit()
    conn.close()
    assert copilot_session.busy_children(parent, db, str(state)) == ["Child task"]
    assert copilot_session.busy_children("other", db, str(state)) == []
    with mock.patch.object(copilot_session, "SESSION_STATE_DIR", str(state)), mock.patch.object(
        copilot_session, "APP_DB_PATH", db
    ):
        result = CopilotSessionWatcher(parent).check()
        assert result.status == Status.BUILDING
        assert "Child task" in result.detail


def test_linked_pr_is_combined_into_one_parent_action(tmp_path):
    """A linked session and PR produce one expandable, jointly acknowledged result."""
    (tmp_path / SID).mkdir()
    events = [ev("session.start"), ev("assistant.turn_start")]
    (tmp_path / SID / "events.jsonl").write_text("\n".join(json.dumps(event) for event in events))
    pr = {
        "repository": "o/repo",
        "number": 42,
        "url": "https://github.com/o/repo/pull/42",
        "state": "open",
    }

    def pr_check(child):
        child.last_status = Status.SUCCESS
        child.last_detail = "All 3 checks passed"
        child.last_head_sha = "sha1"
        child.unacknowledged = True
        return CheckResult(status=Status.SUCCESS, detail="All 3 checks passed", newly_actionable=True)

    with mock.patch.object(copilot_session, "SESSION_STATE_DIR", str(tmp_path)), mock.patch.object(
        copilot_session, "associated_pr", return_value=pr
    ), mock.patch.object(GitHubPRWatcher, "check", pr_check):
        watcher = CopilotSessionWatcher(SID)
        running = watcher.check()
        assert running.status == Status.BUILDING
        assert running.newly_actionable is False

        (tmp_path / SID / "events.jsonl").write_text(
            "\n".join(json.dumps(event) for event in events + [ev("assistant.turn_end", turnId="1")])
        )
        finished = watcher.check()
        assert finished.status == Status.SUCCESS
        assert finished.newly_actionable is True
        assert "PR #42" in finished.detail
        assert [child["type"] for child in watcher.linked_children()] == [
            "copilot_session",
            "github_pr",
        ]

        watcher.acknowledge()
        assert watcher.check().unacknowledged is False


def test_archived_linked_session_keeps_visible_marker(tmp_path):
    """Combined PR details retain the session archive marker for presentation."""
    (tmp_path / SID).mkdir()
    (tmp_path / SID / "events.jsonl").write_text(
        "\n".join(json.dumps(event) for event in [ev("assistant.turn_start"), ev("assistant.turn_end")])
    )
    pr = {
        "repository": "o/repo",
        "number": 42,
        "url": "https://github.com/o/repo/pull/42",
        "state": "open",
    }

    def pr_check(child):
        child.last_status = Status.SUCCESS
        child.last_detail = "All 3 checks passed"
        return CheckResult(status=Status.SUCCESS, detail=child.last_detail)

    with mock.patch.object(copilot_session, "SESSION_STATE_DIR", str(tmp_path)), mock.patch.object(
        copilot_session, "associated_pr", return_value=pr
    ), mock.patch.object(copilot_session, "is_archived", return_value=True), mock.patch.object(
        GitHubPRWatcher, "check", pr_check
    ):
        watcher = CopilotSessionWatcher(SID)
        result = watcher.check()

    assert " - archived · PR #42:" in result.detail
    assert watcher.linked_children()[0]["detail"].endswith(" - archived")


def test_linked_pr_config_preserves_child_acknowledgment(tmp_path):
    """A restart retains the linked PR and its independently keyed acknowledgment."""
    watcher = CopilotSessionWatcher(
        SID,
        linked_pr_url="https://github.com/o/repo/pull/42",
        linked_pr_repository="o/repo",
        linked_pr_number=42,
        linked_pr_state="open",
        linked_pr_last_head_sha="sha1",
        linked_pr_acknowledged_head_sha="sha1",
    )
    restored = CopilotSessionWatcher.from_config(watcher.to_config())
    assert restored.linked_pr_number == 42
    assert restored._pr_watcher.last_head_sha == "sha1"
    assert restored._pr_watcher.acknowledged_head_sha == "sha1"


def test_linked_pr_does_not_alert_while_agent_merge_owns_work():
    """Agent Merge keeps a resolved PR result non-actionable until it finishes."""
    watcher = CopilotSessionWatcher(
        SID,
        linked_pr_url="https://github.com/o/repo/pull/42",
        linked_pr_repository="o/repo",
        linked_pr_number=42,
    )
    for pr_result in (
        CheckResult(status=Status.SUCCESS, detail="All 3 checks passed"),
        CheckResult(status=Status.FAILURE, detail="1/3 checks failed"),
    ):
        status, _detail, marker = watcher._combine_linked_result(
            Status.IDLE, "Watching PR #42 (agent merge)", "", pr_result, True
        )
        assert status == Status.IDLE
        assert marker == ""


def test_completed_agent_merge_reports_missing_required_checks_as_input_needed():
    """Task completion does not hide stalled required checks on the linked PR."""
    watcher = CopilotSessionWatcher(
        SID,
        linked_pr_url="https://github.com/o/repo/pull/42",
        linked_pr_repository="o/repo",
        linked_pr_number=42,
    )
    watcher._pr_watcher.last_head_sha = "sha1#needs_input"
    pr_result = CheckResult(
        status=Status.NEEDS_INPUT,
        detail="2 required checks have not reported: `build`, `validate`",
    )

    status, detail, marker = watcher._combine_linked_result(
        Status.SUCCESS,
        "Agent Merge task complete",
        "task:complete",
        pr_result,
    )

    assert status == Status.NEEDS_INPUT
    assert "Agent Merge task complete" in detail
    assert "2 required checks have not reported" in detail
    assert marker == "session:task:complete|pr:sha1#needs_input"


def test_linked_pr_reports_agent_merge_ready_when_github_is_clean():
    """An idle Agent Merge session becomes successful once GitHub is merge-ready."""
    watcher = CopilotSessionWatcher(
        SID,
        linked_pr_url="https://github.com/o/repo/pull/42",
        linked_pr_repository="o/repo",
        linked_pr_number=42,
    )
    watcher._pr_watcher.pr_state = "OPEN"
    watcher._pr_watcher.mergeable = "MERGEABLE"
    watcher._pr_watcher.merge_state_status = "CLEAN"
    watcher._pr_watcher.last_head_sha = "sha1"

    status, detail, marker = watcher._combine_linked_result(
        Status.IDLE,
        "Watching PR #42 (agent merge)",
        "",
        CheckResult(status=Status.SUCCESS, detail="All 3 checks passed"),
        True,
    )

    assert status == Status.SUCCESS
    assert detail == "Ready to merge · PR #42: All 3 checks passed"
    assert marker == "pr:sha1"


def test_agent_merge_does_not_nudge_ready_pr(tmp_path):
    """A clean PR is reported ready rather than treated as a stalled Agent Merge session."""
    (tmp_path / SID).mkdir()
    (tmp_path / SID / "events.jsonl").write_text(
        "\n".join(json.dumps(event) for event in [ev("assistant.turn_start"), ev("assistant.turn_end")])
    )
    pr = {
        "repository": "o/repo",
        "number": 42,
        "url": "https://github.com/o/repo/pull/42",
        "state": "open",
    }

    def pr_check(child):
        child.last_status = Status.SUCCESS
        child.last_detail = "All 3 checks passed"
        child.last_head_sha = "sha1"
        child.pr_state = "OPEN"
        child.mergeable = "MERGEABLE"
        child.merge_state_status = "CLEAN"
        child.review_fingerprint = "reviews-1"
        return CheckResult(status=Status.SUCCESS, detail=child.last_detail)

    with mock.patch.object(copilot_session, "SESSION_STATE_DIR", str(tmp_path)), mock.patch.object(
        copilot_session, "APP_DB_PATH", str(tmp_path / "none.db")
    ), mock.patch.object(copilot_session, "agent_merge_pr", return_value="PR #42"), mock.patch.object(
        copilot_session, "associated_pr", return_value=pr
    ), mock.patch.object(GitHubPRWatcher, "check", pr_check), mock.patch.object(
        copilot_session, "is_archived", return_value=False
    ):
        watcher = CopilotSessionWatcher(SID)
        watcher.auto_nudge_agent_merge = True
        result = watcher.check()

        assert result.status == Status.SUCCESS
        assert result.detail.startswith("Ready to merge")
        assert watcher._agent_merge_stale_fingerprint is None
        assert result.config_changed is False


def test_agent_merge_nudges_once_after_five_idle_minutes(tmp_path):
    """An unchanged, open Agent Merge session with completed checks is nudged once."""
    from watcher.watchers.copilot_session import AGENT_MERGE_NUDGE_AFTER_SECONDS

    (tmp_path / SID).mkdir()
    (tmp_path / SID / "events.jsonl").write_text(
        "\n".join(json.dumps(event) for event in [ev("assistant.turn_start"), ev("assistant.turn_end")])
    )
    pr = {
        "repository": "o/repo",
        "number": 42,
        "url": "https://github.com/o/repo/pull/42",
        "state": "open",
    }

    def pr_check(child):
        child.last_status = Status.SUCCESS
        child.last_detail = "All 3 checks passed"
        child.last_head_sha = "sha1"
        child.pr_state = "OPEN"
        child.review_fingerprint = "reviews-1"
        return CheckResult(status=Status.SUCCESS, detail=child.last_detail)

    now = 1_000.0
    with mock.patch.object(copilot_session, "SESSION_STATE_DIR", str(tmp_path)), mock.patch.object(
        copilot_session, "APP_DB_PATH", str(tmp_path / "none.db")
    ), mock.patch.object(copilot_session, "agent_merge_pr", return_value="PR #42"), mock.patch.object(
        copilot_session, "associated_pr", return_value=pr
    ), mock.patch.object(
        copilot_session, "is_archived", return_value=False
    ), mock.patch.object(
        copilot_session.time, "time", side_effect=lambda: now
    ), mock.patch.object(
        GitHubPRWatcher, "check", pr_check
    ), mock.patch.object(
        copilot_session.ax_helper, "send_copilot_message"
    ) as send:
        watcher = CopilotSessionWatcher(SID)
        watcher.auto_nudge_agent_merge = True

        assert watcher.check().config_changed is False
        now += AGENT_MERGE_NUDGE_AFTER_SECONDS - 1
        assert "nudge in" in watcher.check().detail
        send.assert_not_called()

        now += 1
        original_send = send.side_effect

        def submit(*args, **kwargs):
            if original_send:
                original_send(*args, **kwargs)
            with open(tmp_path / SID / "events.jsonl", "a") as handle:
                handle.write("\n" + json.dumps(ev("user.message")) + "\n")
            return {"sent": True}

        send.side_effect = submit
        result = watcher.check()
        assert result.config_changed is True
        assert "Agent Merge nudged" in result.detail
        send.assert_called_once_with(
            SID,
            mock.ANY,
            copilot_session.AGENT_MERGE_NUDGE_MESSAGE,
        )

        assert watcher.check().config_changed is False
        send.assert_called_once()


def test_agent_merge_state_change_restarts_nudge_timer(tmp_path):
    """A new completed turn is a new stalled episode, even when the PR SHA is unchanged."""
    (tmp_path / SID).mkdir()
    events = [ev("assistant.turn_start"), ev("assistant.turn_end")]
    (tmp_path / SID / "events.jsonl").write_text("\n".join(json.dumps(event) for event in events))
    pr = {
        "repository": "o/repo",
        "number": 42,
        "url": "https://github.com/o/repo/pull/42",
        "state": "open",
    }

    def pr_check(child):
        child.last_head_sha = "sha1"
        child.pr_state = "OPEN"
        child.review_fingerprint = "reviews-1"
        child.last_status = Status.SUCCESS
        child.last_detail = "All checks passed"
        return CheckResult(status=Status.SUCCESS, detail=child.last_detail)

    now = 10.0
    with mock.patch.object(copilot_session, "SESSION_STATE_DIR", str(tmp_path)), mock.patch.object(
        copilot_session, "APP_DB_PATH", str(tmp_path / "none.db")
    ), mock.patch.object(copilot_session, "agent_merge_pr", return_value="PR #42"), mock.patch.object(
        copilot_session, "associated_pr", return_value=pr
    ), mock.patch.object(
        copilot_session, "is_archived", return_value=False
    ), mock.patch.object(
        copilot_session.time, "time", side_effect=lambda: now
    ), mock.patch.object(
        GitHubPRWatcher, "check", pr_check
    ), mock.patch.object(copilot_session.ax_helper, "send_copilot_message"):
        watcher = CopilotSessionWatcher(SID)
        watcher.auto_nudge_agent_merge = False
        watcher.check()
        first_fingerprint = watcher._agent_merge_stale_fingerprint

        now += 10
        newer = events + [ev("assistant.turn_start"), ev("assistant.turn_end", turnId="new")]
        (tmp_path / SID / "events.jsonl").write_text("\n".join(json.dumps(event) for event in newer))
        watcher.check()

        assert watcher._agent_merge_stale_since == now
        assert watcher._agent_merge_stale_fingerprint != first_fingerprint


def test_agent_merge_manual_nudge_requires_local_session():
    """Manual delivery refuses to target a session whose state is unavailable."""
    watcher = CopilotSessionWatcher(SID)
    with mock.patch.object(copilot_session, "SESSION_STATE_DIR", "/missing"):
        with pytest.raises(copilot_session.ax_helper.AxHelperError):
            watcher.nudge_agent_merge()


def test_agent_merge_nudge_rejects_false_positive_submission(tmp_path):
    """Clearing the composer is not delivery unless a user.message event appears."""
    session = tmp_path / SID
    session.mkdir()
    (session / "events.jsonl").write_text("")
    watcher = CopilotSessionWatcher(SID)
    with mock.patch.object(copilot_session, "SESSION_STATE_DIR", str(tmp_path)), mock.patch.object(
        copilot_session, "APP_DB_PATH", str(tmp_path / "none.db")
    ), mock.patch.object(
        copilot_session.ax_helper, "send_copilot_message", return_value={"sent": True}
    ), mock.patch.object(
        copilot_session.time, "monotonic", side_effect=[0, 9]
    ):
        with pytest.raises(copilot_session.ax_helper.AxHelperError, match="no user message"):
            watcher.nudge_agent_merge()
