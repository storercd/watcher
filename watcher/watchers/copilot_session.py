"""
GitHub Copilot app session watcher plugin.

Accepts a session ID (a bare UUID, ``copilot-session:<uuid>`` or ``ghapp://sessions/<uuid>``) and derives
the session's state from the append-only event log at
``~/.copilot/session-state/<id>/events.jsonl``. This log format is
undocumented, so parsing is tolerant: unparsable lines and unknown event
types are ignored.

* pending ``ask_user`` tool call or permission request -> needs input
* open turn or pending tool call -> running
* last turn finished -> done (waiting on the user)

A finished turn with a pending scheduled automation (clock icon) is idle, not done.

For GitHub-hosted cloud sessions, Desktop's host metadata selects the owning
GitHub account and ``gh api`` reads the same SDK events from Mission Control.
No session is resumed or changed to read its history.

Archived sessions (per the app's ``data.db``) keep their status, with " - archived"
appended to the detail, like merged PRs.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from watcher.core import ax_helper, copilot_remote
from watcher.core.base import CheckResult, Status, Watcher
from watcher.core.registry import register
from watcher.watchers.github_pr import GitHubPRWatcher

SESSION_STATE_DIR = os.path.join(os.path.expanduser("~"), ".copilot", "session-state")
APP_DB_PATH = os.path.join(os.path.expanduser("~"), ".copilot", "data.db")
URL_PREFIX = "ghapp://sessions/"
MAX_TAIL_BYTES = 4 * 1024 * 1024
AGENT_MERGE_NUDGE_AFTER_SECONDS = 5 * 60
AGENT_MERGE_NUDGE_MESSAGE = (
    "Please check the pull request for current CI results and address any unresolved "
    "review feedback, then finish the Agent Merge task or summarize what still needs human action."
)

_ID_RE = re.compile(r"^\s*(?:copilot-session:|ghapp://sessions/|github-app://sessions/)?([0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12})\s*$")


def _parse_session_id(text: str) -> str:
    """
    Extract the session UUID from user input.

    Returns:
        The lower-cased session ID.

    Raises:
        ValueError: If the text is not a session ID.
    """
    match = _ID_RE.match(text or "")
    if not match:
        raise ValueError(f"Not a recognized Copilot session ID: {text!r}")
    return match.group(1).lower()


def _read_events(path: str) -> List[Dict[str, Any]]:
    """
    Read the (tail of the) event log, skipping lines that don't parse.

    Returns:
        The parsed events in file order; unreadable files raise OSError.
    """
    with open(path, "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        truncated = size > MAX_TAIL_BYTES
        handle.seek(max(0, size - MAX_TAIL_BYTES))
        raw = handle.read()
    lines = raw.split(b"\n")
    if truncated:
        lines = lines[1:]  # first line is likely cut mid-record
    events = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


class _SessionState:
    """Mutable fold state over a session's events."""

    def __init__(self) -> None:
        self.pending_tools: Dict[str, str] = {}
        self.pending_perms: Dict[str, str] = {}
        self.turn_open = False
        self.last_end: Optional[str] = None
        self.aborted = False
        self.closed = False
        self.task_complete = False
        self.task_complete_id = ""
        self.question = ""

    def reset(self, _event: Dict[str, Any], _data: Dict[str, Any]) -> None:
        """Start of a (resumed) session run: drop everything in flight."""
        self.pending_tools.clear()
        self.pending_perms.clear()
        self.turn_open = self.aborted = self.closed = False
        self.task_complete = False
        self.task_complete_id = ""

    def turn_start(self, _event: Dict[str, Any], _data: Dict[str, Any]) -> None:
        """A user message or new turn means the agent is working."""
        self.turn_open, self.aborted = True, False
        self.task_complete = False
        self.task_complete_id = ""

    def turn_end(self, event: Dict[str, Any], data: Dict[str, Any]) -> None:
        """The agent finished a turn."""
        self.turn_open = False
        self.last_end = str(event.get("id") or data.get("turnId") or "")

    def tool_start(self, _event: Dict[str, Any], data: Dict[str, Any]) -> None:
        """Track a tool call; ask_user calls stay pending until answered."""
        self.pending_tools[str(data.get("toolCallId"))] = str(data.get("toolName"))
        if data.get("toolName") == "ask_user":
            self.question = str((data.get("arguments") or {}).get("question") or "")

    def tool_end(self, _event: Dict[str, Any], data: Dict[str, Any]) -> None:
        """A tool call completed."""
        self.pending_tools.pop(str(data.get("toolCallId")), None)

    def perm_start(self, _event: Dict[str, Any], data: Dict[str, Any]) -> None:
        """A permission prompt is waiting on the user."""
        req = data.get("permissionRequest") or {}
        self.pending_perms[str(data.get("requestId"))] = str(req.get("toolName") or req.get("kind") or "")

    def perm_end(self, _event: Dict[str, Any], data: Dict[str, Any]) -> None:
        """A permission prompt was answered."""
        self.pending_perms.pop(str(data.get("requestId")), None)

    def abort(self, _event: Dict[str, Any], _data: Dict[str, Any]) -> None:
        """The user interrupted the agent."""
        self.pending_tools.clear()
        self.pending_perms.clear()
        self.turn_open, self.aborted = False, True

    def shutdown(self, _event: Dict[str, Any], _data: Dict[str, Any]) -> None:
        """The session process closed."""
        self.closed = True

    def complete_task(self, event: Dict[str, Any], _data: Dict[str, Any]) -> None:
        """The agent declared the task complete."""
        self.task_complete = True
        self.task_complete_id = str(event.get("id") or "")

    def result(self) -> Tuple[Status, str, str]:
        """
        Summarize the folded state.

        Returns:
            A tuple of (status, detail, marker).
        """
        asks = [cid for cid, name in self.pending_tools.items() if name == "ask_user"]
        if asks:
            return Status.APPROVAL_REQUIRED, f"Needs your input: {self.question}".strip(), f"ask:{asks[-1]}"
        if self.pending_perms:
            req_id, name = next(reversed(self.pending_perms.items()))
            return Status.APPROVAL_REQUIRED, f"Waiting for permission: {name}".strip(), f"perm:{req_id}"
        if self.closed and not self.last_end:
            return Status.IDLE, "Session closed", ""
        if self.turn_open or self.pending_tools:
            return Status.BUILDING, "Running", ""
        if self.aborted:
            return Status.IDLE, "Stopped by user", ""
        if self.task_complete:
            return Status.SUCCESS, "Agent Merge task complete", f"task:{self.task_complete_id}"
        if self.last_end:
            return Status.SUCCESS, "Done - waiting for you", f"turn:{self.last_end}"
        return Status.IDLE, "No activity yet", ""


_EVENT_HANDLERS = {
    "session.start": _SessionState.reset,
    "session.resume": _SessionState.reset,
    "user.message": _SessionState.turn_start,
    "assistant.turn_start": _SessionState.turn_start,
    "assistant.turn_end": _SessionState.turn_end,
    "tool.execution_start": _SessionState.tool_start,
    "tool.execution_complete": _SessionState.tool_end,
    "permission.requested": _SessionState.perm_start,
    "permission.completed": _SessionState.perm_end,
    "abort": _SessionState.abort,
    "session.shutdown": _SessionState.shutdown,
    "session.task_complete": _SessionState.complete_task,
}


def derive_status(events: List[Dict[str, Any]]) -> Tuple[Status, str, str]:
    """
    Fold an event list into (status, detail, marker).

    The marker identifies the thing the user should look at (the finished
    turn or the pending prompt) so each is notified and acknowledged once.

    Returns:
        A tuple of (status, detail, marker).
    """
    state = _SessionState()
    for event in events:
        handler = _EVENT_HANDLERS.get(event.get("type"))
        if handler is None:
            continue
        data = event.get("data")
        handler(state, event, data if isinstance(data, dict) else {})
    return state.result()


def is_archived(session_id: str, db_path: str = APP_DB_PATH) -> bool:
    """
    Whether the Copilot app has archived the session.

    The app records this in ``workspaces.archived_at`` for project sessions and in
    ``sessions.archived_at`` for chat sessions (which have no workspace row). Any
    failure to read it (missing or locked DB, schema change) means "not archived".

    Returns:
        True if the session's workspace or session row has an archive timestamp.
    """
    if not os.path.exists(db_path):
        return False
    queries = (
        "SELECT 1 FROM workspaces WHERE (session_id = ? OR id = ?) AND archived_at IS NOT NULL LIMIT 1",
        "SELECT 1 FROM sessions WHERE id = ? AND archived_at IS NOT NULL LIMIT 1",
    )
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1)
    except sqlite3.Error:
        return False
    try:
        for sql in queries:
            try:
                if conn.execute(sql, (session_id,) * sql.count("?")).fetchone():
                    return True
            except sqlite3.Error:
                continue
    finally:
        conn.close()
    return False


def agent_merge_pr(session_id: str, db_path: str = APP_DB_PATH) -> str:
    """
    The open PR the Copilot app's agent merge is watching for this session.

    Any failure to read the DB (missing or locked, schema change) means "not watching".

    Returns:
        A label like ``PR #42`` when agent merge is enabled and the session's PR is
        open and unmerged, otherwise an empty string.
    """
    if not os.path.exists(db_path):
        return ""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1)
        try:
            row = conn.execute(
                "SELECT created_pr_number FROM workspaces WHERE (session_id = ? OR id = ?) "
                "AND agent_merge_enabled = 1 AND created_pr_number IS NOT NULL "
                "AND lower(COALESCE(created_pr_state, '')) = 'open' AND created_pr_merged_at IS NULL LIMIT 1",
                (session_id, session_id),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    return f"PR #{row[0]}" if row else ""


def scheduled_check(session_id: str, db_path: str = APP_DB_PATH) -> str:
    """
    The pending (unpaused) automation the Copilot app will wake this session with.

    The app stores these in ``session_automations`` (shown as a clock icon). Any
    failure to read the DB (missing or locked, schema change) means "none".

    Returns:
        The next run time (UTC ISO string) if one is scheduled, otherwise an empty string.
    """
    if not os.path.exists(db_path):
        return ""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1)
        try:
            row = conn.execute(
                "SELECT next_run_at FROM session_automations WHERE session_id = ? "
                "AND next_run_at IS NOT NULL AND paused_at IS NULL ORDER BY next_run_at LIMIT 1",
                (session_id,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    return str(row[0]) if row else ""


def busy_children(session_id: str, db_path: str = APP_DB_PATH, state_dir: Optional[str] = None) -> List[str]:
    """
    Titles of the non-archived sessions the given project/coordinator session created that are running.

    Children are workspaces whose ``creator_session_id`` or ``coordinating_creator_session_id``
    is this session; each child's own event log decides whether it is running. Any failure to
    read the DB (missing or locked, schema change) means "none".

    Returns:
        The names of the running child sessions, empty if none.
    """
    if not os.path.exists(db_path):
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1)
        try:
            rows = conn.execute(
                "SELECT COALESCE(session_id, id), name FROM workspaces WHERE archived_at IS NULL "
                "AND (creator_session_id = ? OR coordinating_creator_session_id = ?)",
                (session_id, session_id),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    base = state_dir or SESSION_STATE_DIR
    busy = []
    for child_id, name in rows:
        try:
            status, _detail, _marker = derive_status(_read_events(os.path.join(base, str(child_id), "events.jsonl")))
        except OSError:
            continue
        if status == Status.BUILDING:
            busy.append(str(name or child_id))
    return busy


def app_title(session_id: str, db_path: str = APP_DB_PATH) -> str:
    """
    The session title shown in the Copilot app.

    Project titles are stored in ``workspaces.name`` and chat titles in
    ``sessions.title``. Any failure to read either source means "no title".

    Returns:
        The title, or an empty string if unavailable.
    """
    if not os.path.exists(db_path):
        return ""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1)
        try:
            for sql in (
                "SELECT name FROM workspaces WHERE (session_id = ? OR id = ?) "
                "AND name IS NOT NULL AND name != '' LIMIT 1",
                "SELECT title FROM sessions WHERE id = ? AND title IS NOT NULL AND title != '' LIMIT 1",
            ):
                try:
                    row = conn.execute(sql, (session_id,) * sql.count("?")).fetchone()
                except sqlite3.Error:
                    continue
                if row:
                    return str(row[0]).strip()
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    return ""


def associated_pr(session_id: str, db_path: str = APP_DB_PATH) -> Dict[str, Any]:
    """
    The PR Copilot Desktop associates with a session.

    Sessions created from a PR use the ``source_pr_*`` fields. Sessions that
    create a PR use the ``created_pr_*`` fields. Prefer the created PR because
    it represents the task's output, falling back to its source PR.

    Returns:
        PR repository, number, URL and state, or an empty dict if unavailable.
    """
    if not os.path.exists(db_path):
        return {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1)
        try:
            row = conn.execute(
                "SELECT created_pr_repo_full_name, created_pr_number, created_pr_html_url, "
                "created_pr_state, created_pr_merged_at, source_pr_repo_full_name, "
                "source_pr_number, source_pr_html_url, source_pr_state, source_pr_merged_at "
                "FROM workspaces WHERE (session_id = ? OR id = ?) LIMIT 1",
                (session_id, session_id),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    if not row:
        return {}
    created = row[:5]
    source = row[5:]
    values = created if created[0] and created[1] else source
    repository, number, url, state, merged_at = values
    if not repository or not number:
        return {}
    return {
        "repository": str(repository),
        "number": int(number),
        "url": str(url or f"https://github.com/{repository}/pull/{number}"),
        "state": "merged" if merged_at else str(state or "").lower(),
    }


@register
class CopilotSessionWatcher(Watcher):
    """Watch local event logs or GitHub-hosted cloud session events."""

    watcher_type = "copilot_session"
    dynamic_label = True

    def __init__(
        self,
        session_id: str,
        watcher_id: Optional[str] = None,
        label: str = "",
        last_completed: Optional[str] = None,
        acknowledged_completed: Optional[str] = None,
        notes: str = "",
        linked_pr_url: str = "",
        linked_pr_repository: str = "",
        linked_pr_number: Optional[int] = None,
        linked_pr_state: str = "",
        linked_pr_last_head_sha: Optional[str] = None,
        linked_pr_acknowledged_head_sha: Optional[str] = None,
        agent_merge_last_nudged_fingerprint: Optional[str] = None,
    ):
        """Initialize a watcher for the session ID (or ``copilot-session:`` URL) given."""
        self.session_id = _parse_session_id(session_id)
        super().__init__(watcher_id=watcher_id, label=label, notes=notes)
        self.last_completed = last_completed
        self.acknowledged_completed = acknowledged_completed
        self.linked_pr_url = linked_pr_url
        self.linked_pr_repository = linked_pr_repository
        self.linked_pr_number = linked_pr_number
        self.linked_pr_state = linked_pr_state
        self._session_status = Status.UNKNOWN
        self._session_detail = ""
        self._pr_watcher = (
            GitHubPRWatcher(
                pr_url=linked_pr_url,
                last_head_sha=linked_pr_last_head_sha,
                acknowledged_head_sha=linked_pr_acknowledged_head_sha,
            )
            if linked_pr_url
            else None
        )
        self._checked_since_start = False
        self.auto_nudge_agent_merge = False
        self._agent_merge_stale_fingerprint: Optional[str] = None
        self._agent_merge_stale_since: Optional[float] = None
        self.agent_merge_last_nudged_fingerprint = agent_merge_last_nudged_fingerprint
        self._agent_merge_nudge_detail = ""
        self._cloud_reader = copilot_remote.CloudEventReader()

    @property
    def session_dir(self) -> str:
        """Directory holding this session's state."""
        return os.path.join(SESSION_STATE_DIR, self.session_id)

    def default_label(self) -> str:
        """
        Use the app's session title, else the name from workspace.yaml.

        Returns:
            The derived label.
        """
        meta = self._workspace_meta()
        repo = meta.get("repository", "").rsplit("/", 1)[-1]
        if not repo and meta.get("git_root"):
            repo = os.path.basename(meta["git_root"].rstrip("/"))
        prefix = f"Copilot: [{repo}] " if repo else "Copilot: "
        title = app_title(self.session_id) or meta.get("name", "")
        if title:
            return f"{prefix}{title}"
        return f"Copilot session {self.session_id[:8]}"

    def legacy_label_was_automatic(self, label: str) -> bool:
        """
        Recognize labels generated by older Copilot session watcher versions.

        Returns:
            Whether the label matches a generated Copilot prefix.
        """
        return label.startswith(("Copilot: ", "Copilot session "))

    def _workspace_meta(self) -> Dict[str, str]:
        """
        Read the simple ``key: value`` lines of workspace.yaml.

        Returns:
            The values by key; empty if the file is unreadable.
        """
        meta: Dict[str, str] = {}
        try:
            with open(os.path.join(self.session_dir, "workspace.yaml"), encoding="utf-8") as handle:
                for line in handle:
                    key, sep, value = line.partition(":")
                    if sep and not line[:1].isspace():
                        meta[key.strip()] = value.strip().strip("'\"")
        except OSError:
            pass
        return meta

    @property
    def display_url(self) -> Optional[str]:
        """Deep link that opens this session in the Copilot app."""
        return f"{URL_PREFIX}{self.session_id}"

    @classmethod
    def matches_url(cls, url: str) -> bool:
        """
        Whether the text is a session ID.

        Returns:
            True for a bare UUID or ``copilot-session:<uuid>``.
        """
        return bool(_ID_RE.match(url or ""))

    def check(self) -> CheckResult:
        """
        Read the event log and report the session's status.

        Returns:
            The result of inspecting the session.
        """
        try:
            status, detail, marker = derive_status(self._read_session_events())
        except OSError as exc:
            detail = f"Cannot read session log: {exc.strerror or exc}"
            self._session_status = self.last_status = Status.ERROR
            self._session_detail = self.last_detail = detail
            self.unacknowledged = False
            self._track_agent_merge_nudge(False, "", None)
            return CheckResult(status=Status.ERROR, detail=detail)

        children = []
        agent_merge_waiting = False
        session_turn_marker = ""
        if status != Status.APPROVAL_REQUIRED:
            children = busy_children(self.session_id, APP_DB_PATH, SESSION_STATE_DIR)
        if children and status != Status.BUILDING:
            status, marker = Status.BUILDING, ""
            detail = f"Running (child: {children[0]}{f' +{len(children) - 1}' if len(children) > 1 else ''})"
        elif marker.startswith("turn:"):
            session_turn_marker = marker
            pr = agent_merge_pr(self.session_id)
            if pr:
                agent_merge_waiting = True
                status, detail, marker = Status.IDLE, f"Watching {pr} (agent merge)", ""
            else:
                next_run = scheduled_check(self.session_id)
                if next_run:
                    status, detail, marker = Status.IDLE, f"Waiting for scheduled check ({next_run})", ""

        if is_archived(self.session_id):
            detail = f"{detail} - archived"
        self._session_status = status
        self._session_detail = detail

        pr_result = self._check_linked_pr()
        status, detail, marker = self._combine_linked_result(
            status, detail, marker, pr_result, agent_merge_waiting
        )
        config_changed = self._track_agent_merge_nudge(
            agent_merge_waiting, session_turn_marker, pr_result
        )
        if self._agent_merge_nudge_detail:
            detail = f"{detail} · {self._agent_merge_nudge_detail}"

        unacknowledged = status.is_actionable and marker != self.acknowledged_completed
        newly_actionable = unacknowledged and (marker != self.last_completed or not self._checked_since_start)
        self._checked_since_start = True
        if status.is_actionable:
            self.last_completed = marker

        self.last_status = status
        self.last_detail = detail
        self.unacknowledged = unacknowledged
        return CheckResult(
            status=status,
            detail=detail,
            newly_actionable=newly_actionable,
            unacknowledged=unacknowledged,
            config_changed=config_changed,
        )

    def _read_session_events(self) -> List[Dict[str, Any]]:
        cloud = copilot_remote.cloud_session(self.session_id, APP_DB_PATH)
        if cloud is not None:
            return self._cloud_reader.read(cloud, tuple(_EVENT_HANDLERS))
        return _read_events(os.path.join(self.session_dir, "events.jsonl"))

    def _track_agent_merge_nudge(
        self,
        agent_merge_waiting: bool,
        session_turn_marker: str,
        pr_result: Optional[CheckResult],
    ) -> bool:
        """
        Start or reset the stale-state timer and nudge Agent Merge once per state.

        Returns:
            True when persisted nudge state changed.
        """
        eligible = (
            agent_merge_waiting
            and pr_result is not None
            and self._pr_watcher is not None
            and self._pr_watcher.pr_state == "OPEN"
            and not self._pr_watcher.ready_to_merge
            and pr_result.status in (Status.SUCCESS, Status.FAILURE)
            and bool(self._pr_watcher.last_head_sha)
            and not is_archived(self.session_id)
        )
        if not eligible:
            self._agent_merge_stale_fingerprint = None
            self._agent_merge_stale_since = None
            self._agent_merge_nudge_detail = ""
            return False

        fingerprint = "|".join(
            (
                self.linked_pr_url,
                self._pr_watcher.last_head_sha or "",
                self._pr_watcher.review_fingerprint,
                session_turn_marker,
            )
        )
        now = time.time()
        if fingerprint != self._agent_merge_stale_fingerprint:
            self._agent_merge_stale_fingerprint = fingerprint
            self._agent_merge_stale_since = now
            self._agent_merge_nudge_detail = ""
            return False
        if self._agent_merge_stale_since is None:
            self._agent_merge_stale_since = now
            return False
        elapsed = now - self._agent_merge_stale_since
        if fingerprint == self.agent_merge_last_nudged_fingerprint:
            self._agent_merge_nudge_detail = "Agent Merge nudged; waiting for a new turn"
            return False
        remaining = AGENT_MERGE_NUDGE_AFTER_SECONDS - elapsed
        if remaining > 0:
            minutes = int(max(1, remaining // 60))
            self._agent_merge_nudge_detail = f"Agent Merge nudge in {minutes} min"
            if not self.auto_nudge_agent_merge:
                self._agent_merge_nudge_detail += " (automatic nudge off)"
            return False
        if not self.auto_nudge_agent_merge:
            self._agent_merge_nudge_detail = "Agent Merge appears stuck; automatic nudge is off"
            return False

        self.agent_merge_last_nudged_fingerprint = fingerprint
        try:
            self.nudge_agent_merge()
            self._agent_merge_nudge_detail = "Agent Merge nudged"
        except ax_helper.AxHelperError as exc:
            self._agent_merge_nudge_detail = f"Agent Merge nudge failed: {exc}"
        return True

    def nudge_agent_merge(self) -> None:
        """
        Send a standard Agent Merge nudge through the Copilot Desktop UI.

        Raises:
            AxHelperError: If Accessibility delivery cannot be completed.
        """
        try:
            cloud = copilot_remote.cloud_session(self.session_id, APP_DB_PATH)
        except copilot_remote.RemoteSessionError as exc:
            raise ax_helper.AxHelperError(str(exc)) from exc
        if cloud is not None:
            raise ax_helper.AxHelperError("Agent Merge nudging is only supported for local sessions")
        if not os.path.isfile(os.path.join(self.session_dir, "events.jsonl")):
            raise ax_helper.AxHelperError("Copilot session is no longer available locally")
        if is_archived(self.session_id):
            raise ax_helper.AxHelperError("Copilot session is archived")
        events_before = _read_events(os.path.join(self.session_dir, "events.jsonl"))
        messages_before = sum(event.get("type") == "user.message" for event in events_before)
        ax_helper.send_copilot_message(
            self.session_id,
            app_title(self.session_id) or self._workspace_meta().get("name", ""),
            AGENT_MERGE_NUDGE_MESSAGE,
        )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                messages_after = sum(
                    event.get("type") == "user.message"
                    for event in _read_events(os.path.join(self.session_dir, "events.jsonl"))
                )
            except OSError:
                messages_after = messages_before
            if messages_after > messages_before:
                return
            time.sleep(0.25)
        raise ax_helper.AxHelperError(
            "Copilot cleared the composer but no user message was recorded"
        )

    def _check_linked_pr(self) -> Optional[CheckResult]:
        """
        Refresh Copilot Desktop's PR link and poll the child watcher.

        Returns:
            The PR check result, or None when no PR is associated.
        """
        pr = associated_pr(self.session_id)
        if pr:
            self.linked_pr_repository = pr["repository"]
            self.linked_pr_number = pr["number"]
            self.linked_pr_state = pr["state"]
            if self.linked_pr_url != pr["url"]:
                self.linked_pr_url = pr["url"]
                self._pr_watcher = GitHubPRWatcher(pr_url=pr["url"])
        return self._pr_watcher.check() if self._pr_watcher else None

    def _combine_linked_result(
        self,
        session_status: Status,
        session_detail: str,
        session_marker: str,
        pr_result: Optional[CheckResult],
        agent_merge_waiting: bool = False,
    ) -> Tuple[Status, str, str]:
        """
        Fold session and PR states into one parent status and notification marker.

        Returns:
            Parent status, detail and acknowledgment marker.
        """
        if pr_result is None:
            return session_status, session_detail, session_marker
        pr_label = f"PR #{self.linked_pr_number}" if self.linked_pr_number else "Linked PR"
        pr_detail = f"{pr_label}: {pr_result.detail}"
        agent_merge_ready = (
            agent_merge_waiting
            and pr_result.status == Status.SUCCESS
            and self._pr_watcher is not None
            and self._pr_watcher.ready_to_merge
        )
        status = self._linked_parent_status(
            session_status, pr_result.status, agent_merge_waiting, agent_merge_ready
        )
        detail = (
            session_detail
            if session_status == Status.APPROVAL_REQUIRED
            else (
                f"Ready to merge · {pr_detail}"
                if agent_merge_ready
                else f"{session_detail} · {pr_detail}"
            )
        )

        if not status.is_actionable:
            return status, detail, ""
        parts = []
        if session_status.is_actionable and session_marker:
            parts.append(f"session:{session_marker}")
        if pr_result.status.is_actionable and self._pr_watcher and self._pr_watcher.last_head_sha:
            parts.append(f"pr:{self._pr_watcher.last_head_sha}")
        return status, detail, "|".join(parts)

    @staticmethod
    def _linked_parent_status(
        session_status: Status,
        pr_status: Status,
        agent_merge_waiting: bool,
        agent_merge_ready: bool = False,
    ) -> Status:
        """
        Select the parent status without alerting on PR work being handled by Copilot.

        Returns:
            The highest-priority linked task status.
        """
        if session_status in (Status.APPROVAL_REQUIRED, Status.BUILDING):
            return session_status
        if pr_status == Status.BUILDING:
            return Status.BUILDING
        if agent_merge_ready:
            return Status.SUCCESS
        if pr_status in (Status.APPROVAL_REQUIRED, Status.NEEDS_INPUT, Status.FAILURE):
            return Status.IDLE if agent_merge_waiting and pr_status == Status.FAILURE else pr_status
        if pr_status == Status.ERROR:
            return session_status if session_status.is_actionable else Status.ERROR
        if agent_merge_waiting:
            return Status.IDLE
        if session_status.is_actionable:
            return session_status
        return pr_status if pr_status.is_actionable else session_status

    def linked_children(self) -> List[Dict[str, Any]]:
        """
        Describe the session and associated PR for the expandable parent row.

        Returns:
            Linked child status, detail and URL payloads.
        """
        if not self._pr_watcher:
            return []
        children = [
            {
                "id": self.session_id,
                "type": "copilot_session",
                "label": "Copilot session",
                "url": self.display_url,
                "status": self._session_status.value,
                "detail": self._session_detail,
            }
        ]
        children.append(
            {
                "id": f"{self.linked_pr_repository}#{self.linked_pr_number}",
                "type": "github_pr",
                "label": (
                    f"PR #{self.linked_pr_number}"
                    if self.linked_pr_number
                    else "Pull request"
                ),
                "url": self.linked_pr_url,
                "status": self._pr_watcher.last_status.value,
                "detail": self._pr_watcher.last_detail,
                "can_merge": self._pr_watcher.can_merge,
            }
        )
        return children

    @property
    def can_merge(self) -> bool:
        """Whether the associated PR may be merged from the watcher UI."""
        return bool(self._pr_watcher and self._pr_watcher.can_merge)

    def merge(self, pr_url: str) -> None:
        """
        Merge the PR associated with this Copilot session.

        Args:
            pr_url: The linked child URL selected by the UI.

        Raises:
            ValueError: If the URL is not the associated, merge-ready PR.
        """
        if not self._pr_watcher or pr_url != self.linked_pr_url:
            raise ValueError("Unknown linked pull request")
        self._pr_watcher.merge()

    def acknowledge(self) -> None:
        """Mark the current turn/prompt as seen."""
        self.acknowledged_completed = self.last_completed
        if self._pr_watcher:
            self._pr_watcher.acknowledge()
        self.unacknowledged = False

    def forget_acknowledgment(self) -> None:
        """Clear the acknowledged marker so the last state re-notifies."""
        self.acknowledged_completed = None
        if self._pr_watcher:
            self._pr_watcher.forget_acknowledgment()

    def to_config(self) -> Dict[str, Any]:
        """
        Serialize for JSON config storage.

        Returns:
            A dict suitable for JSON config storage.
        """
        return {
            "watcher_type": self.watcher_type,
            "id": self.id,
            "label": self.label,
            "session_id": self.session_id,
            "last_completed": self.last_completed,
            "acknowledged_completed": self.acknowledged_completed,
            "notes": self.notes,
            "linked_pr_url": self.linked_pr_url,
            "linked_pr_repository": self.linked_pr_repository,
            "linked_pr_number": self.linked_pr_number,
            "linked_pr_state": self.linked_pr_state,
            "linked_pr_last_head_sha": self._pr_watcher.last_head_sha if self._pr_watcher else None,
            "linked_pr_acknowledged_head_sha": (
                self._pr_watcher.acknowledged_head_sha if self._pr_watcher else None
            ),
            "agent_merge_last_nudged_fingerprint": self.agent_merge_last_nudged_fingerprint,
        }

    @classmethod
    def from_config(cls, data: Dict[str, Any]) -> "CopilotSessionWatcher":
        """
        Reconstruct from a dict produced by to_config().

        Returns:
            A new CopilotSessionWatcher instance.
        """
        return cls(
            session_id=data["session_id"],
            watcher_id=data.get("id"),
            label=data.get("label", ""),
            last_completed=data.get("last_completed"),
            acknowledged_completed=data.get("acknowledged_completed"),
            notes=data.get("notes", ""),
            linked_pr_url=data.get("linked_pr_url", ""),
            linked_pr_repository=data.get("linked_pr_repository", ""),
            linked_pr_number=data.get("linked_pr_number"),
            linked_pr_state=data.get("linked_pr_state", ""),
            linked_pr_last_head_sha=data.get("linked_pr_last_head_sha"),
            linked_pr_acknowledged_head_sha=data.get("linked_pr_acknowledged_head_sha"),
            agent_merge_last_nudged_fingerprint=data.get("agent_merge_last_nudged_fingerprint"),
        )
