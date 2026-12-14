"""Watch an AWS Systems Manager Run Command and its target invocations."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from watcher.core.aws_cli import list_profiles, run_aws
from watcher.core.base import CheckResult, Status, Watcher
from watcher.core.registry import register

_PATH = re.compile(
    r"^/systems-manager/run-command/"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/?$",
    re.IGNORECASE,
)
_HOST = re.compile(r"^(?:(?:[a-z0-9-]+)\.)*console\.aws\.amazon\.com(?:\.cn)?$", re.IGNORECASE)
_REGION = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d+$")
_ACTIVE = {"pending", "inprogress", "delayed", "cancelling"}
_FAILURE = {
    "failed", "timedout", "deliverytimedout", "executiontimedout", "cancelled",
    "undeliverable", "invalidplatform", "terminated", "accessdenied", "incomplete",
    "rateexceeded", "limitexceeded", "noinstancesintag",
}


def _parse_url(url: str) -> Tuple[str, str]:
    """
    Extract the command ID and region from an AWS console URL.

    Returns:
        The command ID and AWS region.

    Raises:
        ValueError: If the URL does not identify a Run Command.
    """
    parsed = urlparse(url)
    match = _PATH.fullmatch(parsed.path)
    host = parsed.hostname or ""
    region = parse_qs(parsed.query).get("region", [""])[0]
    if not region:
        region = next((part for part in host.split(".") if _REGION.fullmatch(part)), "")
    if parsed.scheme != "https" or not _HOST.fullmatch(host) or not match or not _REGION.fullmatch(region):
        raise ValueError(f"Not a recognized AWS Systems Manager Run Command URL: {url!r}")
    return match.group(1).lower(), region


def _normalize(value: str) -> str:
    return re.sub(r"[\s_-]+", "", value).lower()


def _status(command: Dict[str, Any], invocations: List[Dict[str, Any]]) -> Tuple[Status, str]:
    """
    Summarize the command and all target invocation statuses.

    Returns:
        The normalized status and human-readable target counts.
    """
    command_status = command.get("StatusDetails") or command.get("Status") or "unknown"
    raw = _normalize(command_status)
    states = [_normalize(item.get("StatusDetails") or item.get("Status") or "") for item in invocations]
    running = states.count("inprogress")
    pending = sum(state in _ACTIVE and state != "inprogress" for state in states)
    failed = sum(state in _FAILURE for state in states)
    succeeded = states.count("success")
    total = max(command.get("TargetCount", 0), len(states))
    missing = total - len(states)
    summary = (
        f"{running} in progress, {pending} pending, {succeeded} succeeded, {failed} failed / {total} targets"
    )
    if missing:
        summary += f" ({missing} awaiting results)"
    if raw in _ACTIVE or running or pending:
        return Status.BUILDING, summary
    if raw in _FAILURE or failed:
        return Status.FAILURE, f"Command {command_status}: {summary}"
    if raw != "success":
        return Status.UNKNOWN, f"Command {command_status}: {summary}"
    if missing:
        return Status.BUILDING, summary
    if any(state != "success" for state in states):
        return Status.UNKNOWN, f"Unknown target status: {summary}"
    if total == 0:
        return Status.FAILURE, "Command completed without matching any targets"
    return Status.SUCCESS, summary


@register
class AwsRunCommandWatcher(Watcher):
    """Watches one Systems Manager Run Command."""

    watcher_type = "aws_run_command"

    def __init__(
        self, url: str, watcher_id: Optional[str] = None, label: str = "", notes: str = "",
        profile: Optional[str] = None, last_completed: Optional[str] = None,
        acknowledged_completed: Optional[str] = None,
    ):
        """Initialize from a Run Command console URL."""
        self.command_id, self.region = _parse_url(url)
        self.url = url
        super().__init__(watcher_id=watcher_id, label=label, notes=notes)
        self.profile = profile
        self.last_completed = last_completed
        self.acknowledged_completed = acknowledged_completed
        self._checked_since_start = False

    def default_label(self) -> str:
        """Return a short command label."""
        return f"Run Command {self.command_id[:8]}"

    @property
    def display_url(self) -> str:
        """The original console URL."""
        return self.url

    @classmethod
    def matches_url(cls, url: str) -> bool:
        """Return whether the URL identifies a Run Command."""
        try:
            _parse_url(url)
        except ValueError:
            return False
        return True

    def _fetch(self) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        candidates: List[Optional[str]] = []
        if self.profile:
            candidates.append(self.profile)
        candidates.extend(name for name in list_profiles() if name not in candidates)
        candidates.append(None)
        errors = []
        for profile in candidates:
            try:
                args = ["ssm", "list-commands", "--command-id", self.command_id]
                data = run_aws(args, profile, self.region)
                commands = data.get("Commands") if isinstance(data, dict) else None
                if not isinstance(commands, list):
                    raise RuntimeError("Invalid list-commands response")
                if not commands:
                    raise RuntimeError("Command not found")
                if (
                    not isinstance(commands[0], dict)
                    or not isinstance(commands[0].get("Status"), str)
                    or not isinstance(commands[0].get("StatusDetails", ""), str)
                    or not isinstance(commands[0].get("TargetCount"), int)
                    or commands[0]["TargetCount"] < 0
                ):
                    raise RuntimeError("Invalid command status or target count")
                args = ["ssm", "list-command-invocations", "--command-id", self.command_id]
                data = run_aws(args, profile, self.region)
                invocations = data.get("CommandInvocations") if isinstance(data, dict) else None
                if not isinstance(invocations, list) or any(
                    not isinstance(item, dict)
                    or not isinstance(item.get("Status"), str)
                    or not isinstance(item.get("StatusDetails", ""), str)
                    for item in invocations
                ):
                    raise RuntimeError("Invalid list-command-invocations response")
            except RuntimeError as exc:
                if "aws cli not found" in str(exc).lower():
                    raise
                errors.append(f"{profile or 'default'}: {str(exc).splitlines()[-1] if str(exc) else exc}")
                continue
            self.profile = profile
            return commands[0], invocations
        self.profile = None
        raise RuntimeError(
            "No AWS profile could read this command and its invocations (try `aws sso login`). "
            + "; ".join(errors[:3])
        )

    def check(self) -> CheckResult:
        """
        Poll the command and report progress or its final outcome.

        Returns:
            The command's current status.
        """
        previous_profile = self.profile
        try:
            command, invocations = self._fetch()
        except RuntimeError as exc:
            self.last_status = Status.ERROR
            self.last_detail = str(exc)
            return CheckResult(status=Status.ERROR, detail=str(exc), config_changed=self.profile != previous_profile)

        status, detail = _status(command, invocations)
        marker = status.value
        unacknowledged = status.is_actionable and marker != self.acknowledged_completed
        newly_actionable = unacknowledged and (marker != self.last_completed or not self._checked_since_start)
        self._checked_since_start = True
        if status.is_actionable:
            self.last_completed = marker
        self.last_status, self.last_detail, self.unacknowledged = status, detail, unacknowledged
        return CheckResult(
            status=status, detail=detail, newly_actionable=newly_actionable,
            unacknowledged=unacknowledged, config_changed=self.profile != previous_profile,
        )

    def acknowledge(self) -> None:
        """Mark the current completion as seen."""
        self.acknowledged_completed = self.last_completed
        self.unacknowledged = False

    def forget_acknowledgment(self) -> None:
        """Allow the last completion to notify again."""
        self.acknowledged_completed = None

    def to_config(self) -> Dict[str, Any]:
        """
        Serialize this watcher for config storage.

        Returns:
            The watcher configuration.
        """
        return {
            "watcher_type": self.watcher_type, "id": self.id, "label": self.label, "url": self.url,
            "notes": self.notes, "profile": self.profile, "last_completed": self.last_completed,
            "acknowledged_completed": self.acknowledged_completed,
        }

    @classmethod
    def from_config(cls, data: Dict[str, Any]) -> "AwsRunCommandWatcher":
        """
        Restore a watcher from its saved config.

        Returns:
            The restored watcher.
        """
        return cls(
            data["url"], watcher_id=data.get("id"), label=data.get("label", ""), notes=data.get("notes", ""),
            profile=data.get("profile"), last_completed=data.get("last_completed"),
            acknowledged_completed=data.get("acknowledged_completed"),
        )
