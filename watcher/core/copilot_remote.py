"""Read GitHub-hosted Copilot session events using the Desktop account association."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from typing import Any, Optional

from watcher.core.gh_cli import run_gh

_API_ROOT = "/cmc_internal/api/agents/sessions"


class RemoteSessionError(OSError):
    """Cloud session metadata or events could not be read reliably."""


@dataclass(frozen=True)
class CloudSession:
    """A cloud session and the GitHub identity Desktop associates with its host."""

    session_id: str
    account: str
    hostname: str


def cloud_session(session_id: str, db_path: str) -> Optional[CloudSession]:
    """
    Resolve a Desktop session's cloud host and owning GitHub account, read-only.

    Older Desktop schemas without execution locations have no cloud sessions.
    Local sessions and non-Mission-Control hosts are not handled here.

    Returns:
        The cloud target, or None for a session not hosted in GitHub's cloud.

    Raises:
        RemoteSessionError: If cloud metadata is unreadable or its account is missing.
    """
    if not os.path.exists(db_path):
        return None
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1)) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
            if "execution_location" not in columns:
                return None
            row = conn.execute(
                "SELECT execution_location FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if not row or row[0] == "local":
                return None
            location = json.loads(row[0])
            if not isinstance(location, dict) or location.get("kind") != "remote":
                return None
            host = conn.execute(
                "SELECT kind_json FROM remote_environments WHERE id = ?", (location.get("host_id"),)
            ).fetchone()
            if not host:
                raise RemoteSessionError("Desktop's remote host metadata is missing")
            kind = json.loads(host[0])
            if not isinstance(kind, dict) or kind.get("kind") != "missionControl":
                return None
            account_ref = kind.get("githubAccount")
            if not isinstance(account_ref, dict):
                raise RemoteSessionError("Desktop's cloud host has no associated GitHub account")
            account = conn.execute(
                "SELECT login, host FROM accounts WHERE id = ?", (account_ref.get("accountId"),)
            ).fetchone()
            if not account or not all(isinstance(value, str) and value for value in account):
                raise RemoteSessionError("Desktop's cloud GitHub account is unavailable")
            return CloudSession(session_id, account[0], account[1])
    except (sqlite3.Error, ValueError, TypeError) as exc:
        raise RemoteSessionError("Cannot read Desktop's cloud session metadata") from exc


class CloudEventReader:
    """Fetch cloud events only when Mission Control's session revision changes."""

    def __init__(self) -> None:
        """Initialize an empty, in-memory event cache."""
        self._revision: Optional[tuple] = None
        self._events: list[dict[str, Any]] = []

    @staticmethod
    def _get(target: CloudSession, suffix: str, jq: str) -> dict[str, Any]:
        try:
            proc = run_gh(
                "api", "--hostname", target.hostname,
                "-H", "Copilot-Integration-Id: copilot-developer-app",
                f"{_API_ROOT}/{target.session_id}{suffix}", "--jq", jq,
                timeout=30, account=target.account, hostname=target.hostname,
            )
        except FileNotFoundError as exc:
            raise RemoteSessionError("GitHub CLI (gh) is required to read cloud session logs") from exc
        except subprocess.TimeoutExpired as exc:
            raise RemoteSessionError("Cloud session request timed out") from exc
        except OSError as exc:
            raise RemoteSessionError(f"Cannot run GitHub CLI: {exc.strerror or exc}") from exc
        if proc.returncode:
            detail = proc.stderr.strip()[:500] or "GitHub API request failed"
            raise RemoteSessionError(detail)
        try:
            result = json.loads(proc.stdout)
        except ValueError as exc:
            raise RemoteSessionError("GitHub returned unreadable cloud session data") from exc
        if not isinstance(result, dict):
            raise RemoteSessionError("GitHub returned an unexpected cloud session response")
        return result

    def read(self, target: CloudSession, event_types: tuple[str, ...]) -> list[dict[str, Any]]:
        """
        Read a complete snapshot of the events needed by the session state fold.

        Mission Control currently returns all events, ignoring page/per_page.
        Filter locally in gh so model snapshots and transcripts are not retained.
        Metadata is still checked on every poll; failed reads never return cached success.

        Returns:
            Chronologically ordered SDK events for the requested session.

        Raises:
            RemoteSessionError: If the request fails or the snapshot is incomplete.
        """
        meta = self._get(target, "", "{id, state, last_updated_at}")
        if meta.get("id") != target.session_id:
            raise RemoteSessionError("GitHub returned metadata for a different cloud session")
        updated = meta.get("last_updated_at")
        revision = (target, updated, meta.get("state"), event_types)
        if isinstance(updated, str) and updated and revision == self._revision:
            return self._events
        types = json.dumps(event_types)
        snapshot = self._get(
            target, "/events",
            "{complete: ((.events | type) == \"array\" and (.events | length) == .total), "
            f"events: [.events[] | select(.type as $t | {types} | index($t))]}}",
        )
        events = snapshot.get("events")
        if snapshot.get("complete") is not True:
            raise RemoteSessionError("GitHub returned incomplete cloud session logs")
        if not isinstance(events, list) or not all(
            isinstance(event, dict) and isinstance(event.get("type"), str)
            and isinstance(event.get("data"), (dict, type(None)))
            for event in events
        ):
            raise RemoteSessionError("GitHub returned malformed cloud session events")
        self._events = events
        self._revision = revision
        return events
