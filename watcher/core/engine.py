"""
Headless Watcher engine: everything the app does except draw a window.

The engine owns the watchers, the polling scheduler, the notification router,
config persistence and the update checker. UIs (the native SwiftUI app today, a
Windows shell later) are thin clients: they call the command
methods here (directly in-process, or over the local HTTP API in
``watcher.api``) and subscribe to events to re-render.
"""

from __future__ import annotations

import logging
import queue
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from watcher.core.ax_helper import AxHelperError
from watcher.core.base import CheckResult, Status, Watcher
from watcher.core.config import (
    DEFAULT_CONFIG_PATH,
    load_config,
    save_config,
    watchers_to_config_list,
)
from watcher.core.registry import detect_watcher_class, get_watcher_class
from watcher.core.scheduler import Scheduler
from watcher.core.update_checker import ReleaseInfo, UpdateChecker
from watcher.notifiers.away import DEFAULT_NTFY_SERVER
from watcher.notifiers.router import AT_DESK, MODES, NotificationRouter

# Importing these registers the plugins with the registry.
from watcher.watchers.app_progress import AppProgressWatcher  # noqa: F401
from watcher.watchers.aws_run_command import AwsRunCommandWatcher  # noqa: F401
from watcher.watchers.aws_step_function import AwsStepFunctionWatcher  # noqa: F401
from watcher.watchers.copilot_session import CopilotSessionWatcher  # noqa: F401
from watcher.watchers.github_actions_run import GitHubActionsRunWatcher  # noqa: F401
from watcher.watchers.github_copilot_task import GitHubCopilotTaskWatcher  # noqa: F401
from watcher.watchers.github_item import GitHubItemWatcher, triggers_for_url
from watcher.watchers.github_pr import GitHubPRWatcher  # noqa: F401
from watcher.watchers.jenkins import JenkinsWatcher  # noqa: F401
from watcher.watchers.process import ProcessWatcher  # noqa: F401

logger = logging.getLogger("watcher.engine")

CATEGORY_IMMEDIATE = "immediate"
CATEGORY_LONG_TERM = "long_term"
# Default seconds between checks for long-term watchers.
LONG_TERM_POLL_INTERVAL = 600

LONG_TERM_UNRECOGNIZED_URL_MESSAGE = (
    "Long-term watching supports GitHub pull request and issue URLs "
    "(github.com/owner/repo/pull/123 or github.com/owner/repo/issues/123)."
)

NUDGE_INTERVAL_SECONDS = 5.0
RESULT_POLL_SECONDS = 0.5

UNRECOGNIZED_URL_MESSAGE = (
    "Could not determine what kind of URL this is.\n\n"
    "Expected a Jenkins job URL (contains /job/), a GitHub PR URL "
    "(github.com/owner/repo/pull/123), or a GitHub Actions run URL "
    "(github.com/owner/repo/actions/runs/123456), or an AWS Step Functions "
    "execution URL/ARN, an AWS Systems Manager Run Command URL, a GitHub Copilot task URL, "
    "or a GitHub Copilot app session ID."
)

STATUS_LABELS = {
    Status.UNKNOWN: "unknown",
    Status.IDLE: "idle",
    Status.BUILDING: "building",
    Status.SUCCESS: "success",
    Status.FAILURE: "failure",
    Status.APPROVAL_REQUIRED: "approval required",
    Status.NEEDS_INPUT: "needs input",
    Status.ERROR: "error",
}

# Preferences that only a UI cares about; the engine just persists them.
UI_SETTING_KEYS = ("font_scale", "always_on_top", "update_dismissed_version")
# Settings the engine acts on.
ENGINE_SETTING_KEYS = (
    "mode",
    "ntfy_server",
    "ntfy_topic",
    "poll_interval",
    "renotify_on_restart",
    "auto_nudge_agent_merge",
)
SETTING_KEYS = ENGINE_SETTING_KEYS + UI_SETTING_KEYS

Event = Dict[str, Any]
Subscriber = Callable[[Event], None]


class Engine:
    """Headless core: watchers, polling, notifications, persistence, update checks."""

    def __init__(
        self,
        config_path: Path = DEFAULT_CONFIG_PATH,
        version: str = "",
        deliver_notifications: bool = True,
        check_updates: bool = True,
    ):
        """
        Load config and build (but do not start) the engine.

        Args:
            config_path: Where to load and save the JSON config.
            version: The running app version, used for update checks.
            deliver_notifications: If True the engine fires notifications
                itself from a background thread. A UI that must deliver them
                on its own main thread (e.g. AppKit) passes False and
                reacts to ``notification`` events instead.
            check_updates: Whether to poll GitHub for newer releases.
        """
        self._config_path = config_path
        self._deliver_notifications = deliver_notifications
        self._lock = threading.RLock()
        self._subscribers: List[Subscriber] = []
        self._stop_event = threading.Event()
        self._threads: List[threading.Thread] = []
        self.available_update: Optional[ReleaseInfo] = None

        self.config = load_config(config_path)
        self.scheduler = Scheduler(poll_interval=self.config.get("poll_interval", 15))
        self.router = NotificationRouter(
            mode=self.config.get("mode", AT_DESK),
            ntfy_server=self.config.get("ntfy_server", DEFAULT_NTFY_SERVER),
            ntfy_topic=self.config.get("ntfy_topic", ""),
        )
        self.watchers: Dict[str, Watcher] = {}
        self._load_watchers_from_config()
        self._configure_agent_merge_nudges()
        if self.config.get("renotify_on_restart", True):
            for watcher in self.watchers.values():
                watcher.forget_acknowledgment()
        self.scheduler.set_watchers(list(self.watchers.values()))

        self.update_checker = UpdateChecker(current_version=version) if check_updates else None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        """Start polling, result handling, nudging and update checking."""
        self._stop_event.clear()
        self.scheduler.start()
        self.scheduler.poll_once_async()
        self._spawn(self._result_loop, "watcher-engine-results")
        if self._deliver_notifications:
            self._spawn(self._nudge_loop, "watcher-engine-nudge")
        if self.update_checker is not None:
            self.update_checker.start()
            self._spawn(self._update_loop, "watcher-engine-updates")

    def stop(self) -> None:
        """Signal every background thread to stop and persist config."""
        self._stop_event.set()
        self.scheduler.stop()
        if self.update_checker is not None:
            self.update_checker.stop()
        self._save()

    def _spawn(self, target: Callable[[], None], name: str) -> None:
        thread = threading.Thread(target=target, daemon=True, name=name)
        thread.start()
        self._threads.append(thread)

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    def subscribe(self, callback: Subscriber) -> Callable[[], None]:
        """
        Register an event callback.

        Callbacks run on engine threads, so they must be fast and thread-safe
        (e.g. put the event on a queue). Event types: ``watcher_added``,
        ``watcher_updated``, ``watcher_removed``, ``settings_changed``,
        ``update_available``, ``notification``. Each has a ``type`` key plus
        a type-specific payload.

        Returns:
            A function that unsubscribes the callback.
        """
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    def _publish(self, event: Event) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for callback in subscribers:
            try:
                callback(event)
            except Exception:  # noqa: BLE001 - one bad subscriber must not break the engine
                logger.exception("event subscriber failed for %s", event.get("type"))

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------
    @staticmethod
    def snapshot_watcher(watcher: Watcher) -> Dict[str, Any]:
        """
        Describe a watcher's config plus current state as a JSON-safe dict.

        Returns:
            The watcher snapshot.
        """
        snapshot = {
            "id": watcher.id,
            "type": watcher.watcher_type,
            "label": watcher.label,
            "notes": watcher.notes,
            "url": watcher.display_url,
            "status": watcher.last_status.value,
            "detail": watcher.last_detail,
            "last_checked": watcher.last_checked,
            "unacknowledged": watcher.unacknowledged,
            "category": watcher.category,
            "poll_interval": watcher.poll_interval,
            "trigger": getattr(watcher, "trigger", None),
        }
        linked_children = getattr(watcher, "linked_children", None)
        if linked_children:
            snapshot["linked_children"] = linked_children()
        snapshot["can_merge"] = bool(getattr(watcher, "can_merge", False))
        return snapshot

    def list_watchers(self) -> List[Dict[str, Any]]:
        """
        Snapshot every watcher, in insertion order.

        Returns:
            One snapshot dict per watcher.
        """
        with self._lock:
            return [self.snapshot_watcher(w) for w in self.watchers.values()]

    def get_watcher(self, watcher_id: str) -> Optional[Dict[str, Any]]:
        """
        Snapshot one watcher.

        Returns:
            The snapshot, or None if the id is unknown.
        """
        with self._lock:
            watcher = self.watchers.get(watcher_id)
            return self.snapshot_watcher(watcher) if watcher else None

    def get_settings(self) -> Dict[str, Any]:
        """
        Return the current settings plus the list of valid modes.

        Returns:
            Settings dict; UI-only keys are included when they have been set.
        """
        with self._lock:
            settings: Dict[str, Any] = {
                "mode": self.router.mode,
                "ntfy_server": self.router.away_notifier.server,
                "ntfy_topic": self.router.away_notifier.topic,
                "poll_interval": self.scheduler.poll_interval,
                "renotify_on_restart": bool(self.config.get("renotify_on_restart", True)),
                "auto_nudge_agent_merge": bool(self.config.get("auto_nudge_agent_merge", False)),
                "modes": list(MODES),
            }
            for key in UI_SETTING_KEYS:
                if key in self.config:
                    settings[key] = self.config[key]
            return settings

    def get_state(self) -> Dict[str, Any]:
        """
        Return everything a UI needs to render from scratch.

        Returns:
            Dict with ``watchers``, ``settings`` and ``update`` (or None).
        """
        update = self.available_update
        return {
            "watchers": self.list_watchers(),
            "settings": self.get_settings(),
            "update": {"version": update.version, "url": update.html_url, "name": update.name} if update else None,
        }

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    def add_watcher(
        self,
        url: str,
        label: str = "",
        notes: str = "",
        category: str = CATEGORY_IMMEDIATE,
        trigger: Optional[str] = None,
        poll_interval: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Detect the watcher type for ``url``, start watching it, and persist.

        Args:
            url: What to watch.
            label: Optional display label.
            notes: Optional freeform notes.
            category: ``immediate`` (auto-detected type) or ``long_term``
                (a GitHub PR/issue with a ``trigger``).
            trigger: Long-term event to alert on (see ``github_item``).
            poll_interval: Seconds between checks; long-term watchers
                default to ``LONG_TERM_POLL_INTERVAL``.

        Returns:
            The new watcher's snapshot. Raises ValueError for an
            unrecognized URL or invalid category/trigger/interval.
        """
        watcher = self._construct_watcher(url, label, notes, category=category, trigger=trigger)
        self._configure_watcher_nudge(watcher)
        watcher.poll_interval = self._validated_interval(poll_interval, category)
        with self._lock:
            self.watchers[watcher.id] = watcher
            self.scheduler.add_watcher(watcher)
            self._save()
        snapshot = self.snapshot_watcher(watcher)
        self._publish({"type": "watcher_added", "watcher": snapshot})
        self.scheduler.poll_once_async()
        return snapshot

    def update_watcher(
        self,
        watcher_id: str,
        url: Optional[str] = None,
        label: Optional[str] = None,
        notes: Optional[str] = None,
        trigger: Optional[str] = None,
        poll_interval: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Edit a watcher's URL, label, notes, trigger and/or poll interval.

        Omitted fields are kept. If the URL or trigger changes, the watcher
        is replaced in place (same id) and its status resets, since it now
        points at something else.

        Returns:
            The updated snapshot. An unknown ``watcher_id`` raises KeyError, and
            an unrecognized or rejected new URL/trigger/interval raises ValueError.
        """
        with self._lock:
            watcher = self.watchers[watcher_id]
            new_label = watcher.label if label is None else label
            preserve_automatic_label = watcher.label_is_automatic and (
                label is None or label.strip() == watcher.label
            )
            new_notes = watcher.notes if notes is None else notes
            category = watcher.category
            new_interval = (
                watcher.poll_interval
                if poll_interval is None
                else self._validated_interval(poll_interval, category)
            )
            url_changed = url is not None and url != (watcher.display_url or "")
            trigger_changed = trigger is not None and trigger != getattr(watcher, "trigger", None)
            if url_changed or trigger_changed:
                watcher = self._construct_watcher(
                    url if url_changed else (watcher.display_url or ""),
                    "" if preserve_automatic_label else new_label,
                    new_notes,
                    watcher_id=watcher_id,
                    category=category,
                    trigger=trigger if trigger_changed else getattr(watcher, "trigger", None),
                )
                self.watchers[watcher_id] = watcher
                self.scheduler.add_watcher(watcher)
            else:
                if preserve_automatic_label:
                    watcher.refresh_default_label()
                else:
                    watcher.set_label(new_label)
                watcher.notes = new_notes
            watcher.poll_interval = new_interval
            self._save()
            snapshot = self.snapshot_watcher(watcher)
        self._publish({"type": "watcher_updated", "watcher": snapshot})
        if url_changed or trigger_changed:
            self.scheduler.poll_once_async()
        return snapshot

    def remove_watcher(self, watcher_id: str) -> bool:
        """
        Stop watching an item and persist.

        Returns:
            True if it existed and was removed.
        """
        with self._lock:
            if self.watchers.pop(watcher_id, None) is None:
                return False
            self.scheduler.remove_watcher(watcher_id)
            self._save()
        self._publish({"type": "watcher_removed", "id": watcher_id})
        return True

    def reorder_watchers(self, ids: List[str]) -> List[str]:
        """
        Set the watcher order and persist.

        Args:
            ids: Watcher ids in the desired order. Unknown ids are ignored; watchers
                not listed keep their relative order after the listed ones.

        Returns:
            The resulting full list of ids.
        """
        with self._lock:
            ordered = [i for i in dict.fromkeys(ids) if i in self.watchers]
            rest = [i for i in self.watchers if i not in ordered]
            self.watchers = {i: self.watchers[i] for i in ordered + rest}
            self._save()
            result = list(self.watchers)
        self._publish({"type": "watchers_reordered", "ids": result})
        return result

    def acknowledge(self, watcher_id: str) -> Optional[Dict[str, Any]]:
        """
        Mark a watcher's current actionable result as seen.

        Returns:
            The updated snapshot, or None if the id is unknown or there was
            nothing to acknowledge.
        """
        with self._lock:
            watcher = self.watchers.get(watcher_id)
            if watcher is None or not watcher.unacknowledged:
                return None
            watcher.acknowledge()
            for grouped in self.watchers.values():
                if self._linked_parent_id(grouped) == watcher_id and grouped.unacknowledged:
                    grouped.acknowledge()
            self._save()
            snapshot = self.snapshot_watcher(watcher)
        self._publish({"type": "watcher_updated", "watcher": snapshot})
        return snapshot

    def poll_now(self) -> None:
        """Trigger an immediate out-of-band poll of every watcher, ignoring per-watcher intervals."""
        self.scheduler.poll_once_async(force=True)

    def nudge_copilot(self, watcher_id: str) -> Dict[str, Any]:
        """
        Nudge one open Copilot Agent Merge session through its Desktop UI.

        Returns:
            The updated watcher snapshot.

        Raises:
            KeyError: If the watcher is unknown or is not a Copilot session.
            ValueError: If the nudge cannot be delivered.
        """
        with self._lock:
            watcher = self.watchers[watcher_id]
            nudge = getattr(watcher, "nudge_agent_merge", None)
            if nudge is None:
                raise KeyError("Not a Copilot session watcher")
            try:
                nudge()
            except AxHelperError as exc:
                raise ValueError(str(exc)) from exc
            watcher._agent_merge_nudge_detail = "Agent Merge nudged"
            if watcher._agent_merge_stale_fingerprint:
                watcher.agent_merge_last_nudged_fingerprint = watcher._agent_merge_stale_fingerprint
            suffix = f" · {watcher._agent_merge_nudge_detail}"
            if watcher.last_detail and not watcher.last_detail.endswith(suffix):
                watcher.last_detail += suffix
            elif not watcher.last_detail:
                watcher.last_detail = watcher._agent_merge_nudge_detail
            self._save()
            snapshot = self.snapshot_watcher(watcher)
        self._publish({"type": "watcher_updated", "watcher": snapshot})
        return snapshot

    def merge_pull_request(self, watcher_id: str, url: Optional[str] = None) -> Dict[str, Any]:
        """
        Merge a watched PR, or the linked PR owned by a Copilot session watcher.

        Args:
            watcher_id: The visible watcher that owns the PR.
            url: Required for linked PR children and used to select the exact PR.

        Returns:
            The updated watcher snapshot.

        Raises:
            KeyError: If the watcher does not own a mergeable PR.
            ValueError: If GitHub does not currently report the PR as ready.
        """
        with self._lock:
            watcher = self.watchers.get(watcher_id)
            if watcher is None:
                raise KeyError(watcher_id)
            merge = getattr(watcher, "merge", None)
            if merge is None:
                raise KeyError("Not a pull request watcher")
        try:
            if watcher.watcher_type == "copilot_session":
                if not url:
                    raise ValueError("'url' is required for a linked pull request")
                merge(url)
            else:
                merge()
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
        with self._lock:
            snapshot = self.snapshot_watcher(watcher)
            self._save()
        self._publish({"type": "watcher_updated", "watcher": snapshot})
        self.scheduler.poll_once_async(force=True)
        return snapshot

    def update_settings(self, changes: Dict[str, Any]) -> Dict[str, Any]:
        """
        Apply and persist a partial settings update.

        Returns:
            The full settings after the update.

        Raises:
            ValueError: If a key is unknown or a value is invalid.
        """
        unknown = set(changes) - set(SETTING_KEYS)
        if unknown:
            raise ValueError(f"Unknown setting(s): {', '.join(sorted(unknown))}")
        with self._lock:
            if "mode" in changes:
                self.router.set_mode(changes["mode"])
            if "ntfy_server" in changes or "ntfy_topic" in changes:
                self.router.configure_away(
                    server=changes.get("ntfy_server", self.router.away_notifier.server),
                    topic=changes.get("ntfy_topic", self.router.away_notifier.topic),
                )
            if "poll_interval" in changes:
                interval = changes["poll_interval"]
                if isinstance(interval, bool) or not isinstance(interval, (int, float)) or interval < 1:
                    raise ValueError("poll_interval must be a number >= 1")
                self.scheduler.poll_interval = interval
            if "renotify_on_restart" in changes:
                self.config["renotify_on_restart"] = bool(changes["renotify_on_restart"])
            if "auto_nudge_agent_merge" in changes:
                self._update_agent_merge_nudge_setting(changes["auto_nudge_agent_merge"])
            for key in UI_SETTING_KEYS:
                if key in changes:
                    self.config[key] = changes[key]
            self._save()
            settings = self.get_settings()
        self._publish({"type": "settings_changed", "settings": settings})
        return settings

    def dismiss_update(self, version: str) -> None:
        """Remember that the user dismissed the banner for ``version``."""
        update = self.available_update
        if update is not None and update.version == version:
            self.available_update = None
        self.update_settings({"update_dismissed_version": version})

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _construct_watcher(
        self,
        url: str,
        label: str,
        notes: str,
        watcher_id: Optional[str] = None,
        category: str = CATEGORY_IMMEDIATE,
        trigger: Optional[str] = None,
    ) -> Watcher:
        if category == CATEGORY_LONG_TERM:
            if not triggers_for_url(url):
                raise ValueError(LONG_TERM_UNRECOGNIZED_URL_MESSAGE)
            return GitHubItemWatcher(url, watcher_id=watcher_id, label=label, notes=notes, trigger=trigger)
        if category != CATEGORY_IMMEDIATE:
            raise ValueError(f"Unknown category: {category!r}")
        if trigger is not None:
            raise ValueError("Triggers are only supported for long-term watchers")
        watcher_cls = detect_watcher_class(url)
        if watcher_cls is None:
            raise ValueError(UNRECOGNIZED_URL_MESSAGE)
        return watcher_cls(url, watcher_id=watcher_id, label=label, notes=notes)

    @staticmethod
    def _validated_interval(interval: Optional[float], category: str) -> Optional[float]:
        if interval is None:
            return LONG_TERM_POLL_INTERVAL if category == CATEGORY_LONG_TERM else None
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) or interval < 1:
            raise ValueError("poll_interval must be a number >= 1")
        return interval

    def _load_watchers_from_config(self) -> None:
        for entry in self.config.get("watchers", []):
            try:
                watcher = get_watcher_class(entry["watcher_type"]).from_config(entry)
            except (KeyError, ValueError) as exc:
                logger.warning("skipping invalid config entry %r: %s", entry, exc)
                continue
            if entry.get("category") in (CATEGORY_IMMEDIATE, CATEGORY_LONG_TERM):
                watcher.category = entry["category"]
            interval = entry.get("poll_interval")
            if isinstance(interval, (int, float)) and not isinstance(interval, bool) and interval >= 1:
                watcher.poll_interval = interval
            automatic = entry.get("label_is_automatic")
            if isinstance(automatic, bool):
                watcher.label_is_automatic = automatic
            else:
                watcher.label_is_automatic = watcher.legacy_label_was_automatic(watcher.label)
            self.watchers[watcher.id] = watcher

    def _configure_watcher_nudge(self, watcher: Watcher) -> None:
        if hasattr(watcher, "auto_nudge_agent_merge"):
            watcher.auto_nudge_agent_merge = bool(self.config.get("auto_nudge_agent_merge", False))

    def _update_agent_merge_nudge_setting(self, enabled: Any) -> None:
        if not isinstance(enabled, bool):
            raise ValueError("auto_nudge_agent_merge must be a boolean")
        self.config["auto_nudge_agent_merge"] = enabled
        self._configure_agent_merge_nudges()

    def _configure_agent_merge_nudges(self) -> None:
        for watcher in self.watchers.values():
            self._configure_watcher_nudge(watcher)

    def _linked_parent_id(self, watcher: Watcher) -> Optional[str]:
        """
        The Copilot session watcher that owns this standalone PR watcher.

        Returns:
            The parent watcher ID, or None if this watcher remains standalone.
        """
        if watcher.watcher_type != "github_pr" or not watcher.display_url:
            return None
        for candidate in self.watchers.values():
            if (
                candidate.watcher_type == "copilot_session"
                and getattr(candidate, "linked_pr_url", "") == watcher.display_url
            ):
                return candidate.id
        return None

    def _save(self) -> None:
        with self._lock:
            self.config["watchers"] = watchers_to_config_list(list(self.watchers.values()))
            self.config["mode"] = self.router.mode
            self.config["ntfy_server"] = self.router.away_notifier.server
            self.config["ntfy_topic"] = self.router.away_notifier.topic
            self.config["poll_interval"] = self.scheduler.poll_interval
            save_config(self.config, self._config_path)

    def _handle_result(self, watcher_id: str, result: CheckResult) -> None:
        with self._lock:
            watcher = self.watchers.get(watcher_id)
            if watcher is None:
                return
            watcher.last_status = result.status
            watcher.last_detail = result.detail
            watcher.last_checked = result.checked_at
            label_changed = watcher.refresh_default_label()
            snapshot = self.snapshot_watcher(watcher)
            grouped_under_parent = self._linked_parent_id(watcher) is not None
            if result.newly_actionable or result.config_changed or label_changed:
                self._save()
        self._publish({"type": "watcher_updated", "watcher": snapshot})
        if result.newly_actionable and not grouped_under_parent:
            title = f"Watcher: {snapshot['label']}"
            message = f"{STATUS_LABELS.get(result.status, result.status.value)} — {result.detail}"
            self._publish({"type": "notification", "title": title, "message": message, "id": watcher_id})
            if self._deliver_notifications:
                self.router.notify(title=title, message=message)

    def _result_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                watcher_id, result = self.scheduler.results.get(timeout=RESULT_POLL_SECONDS)
            except queue.Empty:
                continue
            try:
                self._handle_result(watcher_id, result)
            except Exception:  # noqa: BLE001 - a bad result must not kill the loop
                logger.exception("failed handling result for %s", watcher_id)

    def has_unacknowledged(self) -> bool:
        """
        Whether any watcher has an actionable result awaiting acknowledgment.

        Returns:
            True if at least one watcher is unacknowledged.
        """
        with self._lock:
            return any(
                w.unacknowledged and not self._linked_parent_id(w)
                for w in self.watchers.values()
            )

    def nudge(self) -> None:
        """Re-assert attention via the notifiers if anything is unacknowledged."""
        try:
            self.router.nudge(self.has_unacknowledged())
        except Exception:  # noqa: BLE001 - a nudge failure must never stop the loop
            logger.exception("router.nudge() failed")

    def _nudge_loop(self) -> None:
        while not self._stop_event.wait(NUDGE_INTERVAL_SECONDS):
            self.nudge()

    def _update_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                release = self.update_checker.results.get(timeout=RESULT_POLL_SECONDS)
            except queue.Empty:
                continue
            if release.version == self.config.get("update_dismissed_version"):
                logger.debug("update %s found but already dismissed", release.version)
                continue
            self.available_update = release
            self._publish(
                {"type": "update_available", "version": release.version, "url": release.html_url, "name": release.name}
            )
