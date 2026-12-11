"""Watch a GitHub-hosted Copilot task directly, without Desktop metadata."""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlsplit

from watcher.core.base import CheckResult, Status, Watcher
from watcher.core.gh_cli import run_gh
from watcher.core.registry import register

_UUID = r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}"
_PATH = re.compile(rf"^/([^/]+)/([^/]+)/tasks/({_UUID})/?$")
_SESSION_ID = re.compile(rf"^{_UUID}$")


def _parse_url(url: str) -> Tuple[str, str, str, Optional[str]]:
    parts = urlsplit(url.strip())
    match = _PATH.fullmatch(parts.path)
    if parts.scheme != "https" or parts.netloc.lower() != "github.com" or not match:
        raise ValueError("Not a recognized GitHub Copilot task URL")
    sessions = parse_qs(parts.query, keep_blank_values=True).get("session_id", [])
    if len(sessions) > 1 or (sessions and not _SESSION_ID.fullmatch(sessions[0])):
        raise ValueError("Invalid Copilot task session ID")
    return match.group(1), match.group(2), match.group(3).lower(), sessions[0].lower() if sessions else None


def _read_task(task_id: str) -> Dict[str, Any]:
    try:
        proc = run_gh(
            "api", "-H", "Copilot-Integration-Id: copilot-developer-app",
            f"/cmc_internal/api/agents/tasks/{task_id}",
            "--jq", "{id, state, name, repository: .repository.full_name, "
            "sessions: [.sessions[] | {id, state, error}]}",
            timeout=30,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("GitHub CLI (gh) is required to watch Copilot tasks") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("GitHub Copilot task request timed out") from exc
    except OSError as exc:
        raise RuntimeError(f"Cannot run GitHub CLI: {exc}") from exc
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip()[:500] or "GitHub Copilot task request failed")
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError("GitHub returned unreadable Copilot task data") from exc
    if not isinstance(data, dict):
        raise RuntimeError("GitHub returned an unexpected Copilot task response")
    return data


def _selected_state(
    data: Dict[str, Any], task_id: str, repository: str, session_id: Optional[str],
) -> Tuple[Any, str, Any]:
    if data.get("id") != task_id or not isinstance(data.get("repository"), str):
        raise RuntimeError("GitHub returned invalid Copilot task metadata")
    if data["repository"].lower() != repository.lower():
        raise RuntimeError("Copilot task does not belong to the repository in the URL")
    sessions = data.get("sessions")
    if not isinstance(sessions, list) or not all(isinstance(s, dict) for s in sessions):
        raise RuntimeError("GitHub returned invalid Copilot task sessions")
    if not session_id:
        return data.get("state"), ",".join(sorted(str(s.get("id")) for s in sessions)), None
    selected = next((s for s in sessions if s.get("id") == session_id), None)
    if selected is None:
        raise RuntimeError("The session in the URL is not present in this Copilot task")
    return selected.get("state"), session_id, selected.get("error")


def _task_status(data: Dict[str, Any], task_id: str, repository: str, session_id: Optional[str]) -> Tuple[
    Status, str, str
]:
    state, marker, error = _selected_state(data, task_id, repository, session_id)
    if not isinstance(state, str):
        raise RuntimeError("GitHub returned a Copilot task without a state")
    state = state.lower()
    if error or state in {"failed", "failure", "cancelled", "canceled", "error"}:
        return Status.FAILURE, f"Copilot task {state}" + (f": {error}" if error else ""), f"{marker}:{state}"
    if state in {"queued", "pending", "in_progress", "running", "starting"}:
        return Status.BUILDING, f"Copilot task {state.replace('_', ' ')}", ""
    if state == "completed":
        return Status.SUCCESS, "Copilot task completed (outcome not verified)", f"{marker}:{state}"
    if state in {"waiting", "waiting_for_input", "requires_action"}:
        return Status.NEEDS_INPUT, f"Copilot task {state.replace('_', ' ')}", f"{marker}:{state}"
    raise RuntimeError(f"Unrecognized Copilot task state: {state}")


@register
class GitHubCopilotTaskWatcher(Watcher):
    """Watch one GitHub Copilot task or the session selected in its URL."""

    watcher_type = "github_copilot_task"

    def __init__(
        self, task_url: str, watcher_id: Optional[str] = None, label: str = "", notes: str = "",
        last_marker: str = "", acknowledged_marker: str = "",
    ):
        """Initialize a task watcher."""
        self.owner, self.repo, self.task_id, self.session_id = _parse_url(task_url)
        self.task_url = f"https://github.com/{self.owner}/{self.repo}/tasks/{self.task_id}"
        if self.session_id:
            self.task_url += "?" + urlencode({"session_id": self.session_id})
        super().__init__(watcher_id=watcher_id, label=label, notes=notes)
        self.last_marker = last_marker
        self.acknowledged_marker = acknowledged_marker
        self._checked_since_start = False

    def default_label(self) -> str:
        """Return a short task label."""
        return f"{self.owner}/{self.repo} Copilot task {self.task_id[:8]}"

    @property
    def display_url(self) -> str:
        """The task target for opening in a browser."""
        return self.task_url

    @classmethod
    def matches_url(cls, url: str) -> bool:
        """Return whether the URL identifies a GitHub Copilot task."""
        try:
            _parse_url(url)
        except ValueError:
            return False
        return True

    def check(self) -> CheckResult:
        """
        Poll the task and notify on a new actionable state.

        Returns:
            The current state and notification flags.
        """
        try:
            data = _read_task(self.task_id)
            status, detail, marker = _task_status(
                data, self.task_id, f"{self.owner}/{self.repo}", self.session_id,
            )
        except RuntimeError as exc:
            self.last_status = Status.ERROR
            self.last_detail = str(exc)
            return CheckResult(status=Status.ERROR, detail=str(exc))
        config_changed = False
        if not marker and self.last_marker:
            self.acknowledged_marker = ""
            config_changed = True
        unacknowledged = bool(marker and marker != self.acknowledged_marker)
        newly_actionable = unacknowledged and (marker != self.last_marker or not self._checked_since_start)
        self._checked_since_start = True
        self.last_marker = marker
        self.last_status = status
        self.last_detail = detail
        self.unacknowledged = unacknowledged
        return CheckResult(status=status, detail=detail, newly_actionable=newly_actionable,
                           unacknowledged=unacknowledged, config_changed=config_changed)

    def acknowledge(self) -> None:
        """Mark the current actionable state as seen."""
        self.acknowledged_marker = self.last_marker
        self.unacknowledged = False

    def forget_acknowledgment(self) -> None:
        """Allow the current actionable state to notify again."""
        self.acknowledged_marker = ""

    def to_config(self) -> Dict[str, Any]:
        """
        Serialize the watcher and acknowledgment state.

        Returns:
            A configuration dictionary.
        """
        return {
            "watcher_type": self.watcher_type, "id": self.id, "label": self.label, "notes": self.notes,
            "task_url": self.task_url, "last_marker": self.last_marker,
            "acknowledged_marker": self.acknowledged_marker,
        }

    @classmethod
    def from_config(cls, data: Dict[str, Any]) -> "GitHubCopilotTaskWatcher":
        """
        Restore a watcher from its persisted configuration.

        Returns:
            The restored task watcher.
        """
        return cls(
            task_url=data["task_url"], watcher_id=data.get("id"), label=data.get("label", ""),
            notes=data.get("notes", ""), last_marker=data.get("last_marker", ""),
            acknowledged_marker=data.get("acknowledged_marker", ""),
        )
