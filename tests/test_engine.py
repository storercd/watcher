"""Tests for the headless Engine."""

from __future__ import annotations

from typing import Any, Dict

import pytest

from watcher.core import registry
from watcher.core.base import CheckResult, Status, Watcher
from watcher.core.config import load_config
from watcher.core.engine import Engine
from watcher.watchers.copilot_session import CopilotSessionWatcher
from watcher.watchers.github_pr import GitHubPRWatcher


class FakeWatcher(Watcher):
    """A watcher that never touches the network."""

    watcher_type = "fake"
    dynamic_label = True

    def __init__(self, url: str, watcher_id=None, label: str = "", notes: str = ""):
        """Store the fake URL."""
        super().__init__(watcher_id=watcher_id, label=label, notes=notes)
        self.url = url

    @classmethod
    def matches_url(cls, url: str) -> bool:
        """Match ``fake://`` URLs."""
        return url.startswith("fake://")

    @property
    def display_url(self):
        """The fake URL."""
        return self.url

    def check(self) -> CheckResult:
        """Always report idle."""
        return CheckResult(status=Status.IDLE)

    def to_config(self) -> Dict[str, Any]:
        """Serialize to a config dict."""
        return {
            "watcher_type": self.watcher_type,
            "id": self.id,
            "label": self.label,
            "notes": self.notes,
            "url": self.url,
        }

    @classmethod
    def from_config(cls, data: Dict[str, Any]) -> "FakeWatcher":
        """Rebuild from a config dict."""
        return cls(data["url"], watcher_id=data["id"], label=data["label"], notes=data.get("notes", ""))


@pytest.fixture(autouse=True)
def fake_type():
    """Register the fake watcher type for each test."""
    registry.register(FakeWatcher)
    yield
    registry._REGISTRY.pop("fake", None)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """Build an engine with no network polling or notification delivery."""
    monkeypatch.setattr("watcher.core.scheduler.Scheduler.poll_once_async", lambda self, force=False: None)
    return Engine(config_path=tmp_path / "config.json", check_updates=False, deliver_notifications=False)


def test_add_watcher_persists_and_publishes(engine, tmp_path):
    """Adding a watcher saves it to config and emits watcher_added."""
    events = []
    engine.subscribe(events.append)

    snap = engine.add_watcher("fake://one", label="One", notes="n")

    assert snap["label"] == "One" and snap["url"] == "fake://one" and snap["status"] == "unknown"
    assert [e["type"] for e in events] == ["watcher_added"]
    saved = load_config(tmp_path / "config.json")
    assert [w["id"] for w in saved["watchers"]] == [snap["id"]]


def test_add_unrecognized_url_raises(engine):
    """An unrecognized URL is rejected with ValueError."""
    with pytest.raises(ValueError):
        engine.add_watcher("https://example.com/nope")


def test_update_watcher_label_keeps_state_and_url_change_resets(engine):
    """Renaming keeps status; changing the URL resets it but keeps the id."""
    snap = engine.add_watcher("fake://one", label="One")
    engine._handle_result(snap["id"], CheckResult(status=Status.BUILDING, detail="x"))

    renamed = engine.update_watcher(snap["id"], label="Renamed")
    assert renamed["label"] == "Renamed" and renamed["status"] == "building"

    moved = engine.update_watcher(snap["id"], url="fake://two")
    assert moved["url"] == "fake://two" and moved["status"] == "unknown" and moved["id"] == snap["id"]

    with pytest.raises(KeyError):
        engine.update_watcher("missing", label="x")


def test_remove_watcher(engine):
    """Removing returns True once, then False."""
    snap = engine.add_watcher("fake://one")
    assert engine.remove_watcher(snap["id"]) is True
    assert engine.remove_watcher(snap["id"]) is False
    assert engine.list_watchers() == []


def test_newly_actionable_result_emits_notification_and_acknowledge_clears(engine):
    """A newly actionable result emits a notification event until acknowledged."""
    snap = engine.add_watcher("fake://one", label="One")
    watcher = engine.watchers[snap["id"]]
    events = []
    engine.subscribe(events.append)

    watcher.unacknowledged = True
    engine._handle_result(
        snap["id"], CheckResult(status=Status.SUCCESS, detail="done", newly_actionable=True, unacknowledged=True)
    )

    kinds = [e["type"] for e in events]
    assert kinds == ["watcher_updated", "notification"]
    assert events[1]["title"] == "Watcher: One" and "success" in events[1]["message"]
    assert engine.has_unacknowledged()

    acked = engine.acknowledge(snap["id"])
    assert acked["unacknowledged"] is False and not engine.has_unacknowledged()
    assert engine.acknowledge(snap["id"]) is None


def test_engine_delivers_notifications_when_enabled(tmp_path, monkeypatch):
    """With deliver_notifications=True the engine calls the router itself."""
    monkeypatch.setattr("watcher.core.scheduler.Scheduler.poll_once_async", lambda self, force=False: None)
    engine = Engine(config_path=tmp_path / "c.json", check_updates=False, deliver_notifications=True)
    sent = []
    monkeypatch.setattr(engine.router, "notify", lambda title, message: sent.append((title, message)))
    snap = engine.add_watcher("fake://one", label="One")

    engine._handle_result(snap["id"], CheckResult(status=Status.FAILURE, detail="boom", newly_actionable=True))

    assert sent == [("Watcher: One", "failure — boom")]


def test_settings_roundtrip_and_validation(engine, tmp_path):
    """Settings persist, and invalid keys or values are rejected."""
    settings = engine.update_settings(
        {
            "mode": "Away",
            "ntfy_topic": "t",
            "poll_interval": 30,
            "font_scale": 1.5,
            "renotify_on_restart": False,
            "auto_nudge_agent_merge": True,
        }
    )
    assert settings["mode"] == "Away" and settings["ntfy_topic"] == "t" and settings["poll_interval"] == 30
    assert settings["font_scale"] == 1.5 and settings["renotify_on_restart"] is False
    assert settings["auto_nudge_agent_merge"] is True

    saved = load_config(tmp_path / "config.json")
    assert saved["mode"] == "Away" and saved["poll_interval"] == 30 and saved["font_scale"] == 1.5

    for bad in (
        {"nope": 1},
        {"mode": "Bogus"},
        {"poll_interval": 0},
        {"poll_interval": True},
        {"auto_nudge_agent_merge": 1},
    ):
        with pytest.raises(ValueError):
            engine.update_settings(bad)


def test_engine_propagates_agent_merge_nudge_setting(engine):
    """Existing and newly-added Copilot watchers follow the global nudge setting."""
    watcher = CopilotSessionWatcher("11111111-2222-3333-4444-555555555555")
    engine.watchers[watcher.id] = watcher

    engine.update_settings({"auto_nudge_agent_merge": True})

    assert watcher.auto_nudge_agent_merge is True


def test_watchers_reload_from_config(tmp_path, monkeypatch):
    """A new engine on the same config restores the saved watchers."""
    monkeypatch.setattr("watcher.core.scheduler.Scheduler.poll_once_async", lambda self, force=False: None)
    first = Engine(config_path=tmp_path / "c.json", check_updates=False, deliver_notifications=False)
    snap = first.add_watcher("fake://one", label="One")

    second = Engine(config_path=tmp_path / "c.json", check_updates=False, deliver_notifications=False)
    assert [w["id"] for w in second.list_watchers()] == [snap["id"]]


def test_automatic_label_survives_reload_and_custom_label_stays_fixed(engine, tmp_path, monkeypatch):
    """Automatic/custom label intent persists instead of treating a generated label as custom."""
    automatic = engine.add_watcher("fake://automatic")
    custom = engine.add_watcher("fake://custom", label="Custom")
    monkeypatch.setattr(type(engine.watchers[automatic["id"]]), "default_label", lambda self: "Updated default")

    engine._handle_result(automatic["id"], CheckResult(status=Status.IDLE))
    engine._handle_result(custom["id"], CheckResult(status=Status.IDLE))

    assert engine.get_watcher(automatic["id"])["label"] == "Updated default"
    assert engine.get_watcher(custom["id"])["label"] == "Custom"
    saved = load_config(tmp_path / "config.json")["watchers"]
    assert [item["label_is_automatic"] for item in saved] == [True, False]


def test_submitting_unchanged_automatic_label_preserves_dynamic_behavior(engine):
    """The edit form can submit the displayed generated label without making it custom."""
    snap = engine.add_watcher("fake://one")
    unchanged = engine.update_watcher(snap["id"], label=snap["label"], notes="new note")
    assert engine.watchers[unchanged["id"]].label_is_automatic is True

    renamed = engine.update_watcher(snap["id"], label="Pinned name")
    assert engine.watchers[renamed["id"]].label_is_automatic is False


def test_reorder_watchers_persists_and_publishes(engine, tmp_path):
    """Reordering applies the given order, tolerates stale ids and survives reload."""
    ids = [engine.add_watcher(f"fake://{n}")["id"] for n in "abc"]
    events = []
    engine.subscribe(events.append)
    assert engine.reorder_watchers([ids[2], "gone", ids[0]]) == [ids[2], ids[0], ids[1]]
    assert [w["id"] for w in engine.list_watchers()] == [ids[2], ids[0], ids[1]]
    assert events[-1] == {"type": "watchers_reordered", "ids": [ids[2], ids[0], ids[1]]}
    assert [w["id"] for w in load_config(tmp_path / "config.json")["watchers"]] == [ids[2], ids[0], ids[1]]


def test_linked_session_suppresses_standalone_pr_notification(engine):
    """An existing PR watcher is folded into its Copilot parent alert."""
    pr_url = "https://github.com/o/repo/pull/42"
    parent = CopilotSessionWatcher(
        "11111111-2222-3333-4444-555555555555",
        linked_pr_url=pr_url,
        linked_pr_repository="o/repo",
        linked_pr_number=42,
    )
    pr_watcher = GitHubPRWatcher(pr_url)
    engine.watchers = {parent.id: parent, pr_watcher.id: pr_watcher}
    engine.scheduler.set_watchers(list(engine.watchers.values()))
    events = []
    engine.subscribe(events.append)
    pr_watcher.unacknowledged = True

    engine._handle_result(
        pr_watcher.id,
        CheckResult(
            status=Status.SUCCESS,
            detail="All checks passed",
            newly_actionable=True,
            unacknowledged=True,
        ),
    )

    assert [event["type"] for event in events] == ["watcher_updated"]
    assert engine.has_unacknowledged() is False

    parent.unacknowledged = True
    assert engine.acknowledge(parent.id) is not None
    assert pr_watcher.unacknowledged is False


def test_merge_pull_request_targets_direct_watcher(engine, monkeypatch):
    """A direct PR watcher merges through its own URL and publishes the update."""
    watcher = GitHubPRWatcher("https://github.com/o/repo/pull/42")
    watcher.pr_state = "OPEN"
    watcher.mergeable = "MERGEABLE"
    watcher.merge_state_status = "CLEAN"
    engine.watchers[watcher.id] = watcher
    merged = []
    monkeypatch.setattr("watcher.watchers.github_pr._merge_gh_pr", merged.append)
    monkeypatch.setattr(engine.scheduler, "poll_once_async", lambda force=False: None)
    events = []
    engine.subscribe(events.append)

    snapshot = engine.merge_pull_request(watcher.id)

    assert merged == [watcher.pr_url]
    assert snapshot["can_merge"] is False
    assert events[-1] == {"type": "watcher_updated", "watcher": snapshot}


def test_merge_pull_request_rejects_other_linked_url(engine):
    """A linked Copilot merge may only target the PR associated by the session DB."""
    pr_url = "https://github.com/o/repo/pull/42"
    parent = CopilotSessionWatcher(
        "11111111-2222-3333-4444-555555555555",
        linked_pr_url=pr_url,
        linked_pr_repository="o/repo",
        linked_pr_number=42,
    )
    engine.watchers[parent.id] = parent

    with pytest.raises(ValueError, match="Unknown linked pull request"):
        engine.merge_pull_request(parent.id, "https://github.com/o/other/pull/1")
