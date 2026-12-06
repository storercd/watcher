"""
Local JSON config persistence for Watcher.

Config lives at ``~/.watcher/config.json`` by default and stores the list of
watchers (serialized via ``Watcher.to_config()``) plus app-level settings
(poll interval, notification mode).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List

DEFAULT_CONFIG_DIR = Path(os.path.expanduser("~/.watcher"))
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.json"

DEFAULT_POLL_INTERVAL = 15
DEFAULT_MODE = "At Desk"
DEFAULT_NTFY_SERVER = "https://ntfy.sh"
DEFAULT_NTFY_TOPIC = ""
DEFAULT_AUTO_NUDGE_AGENT_MERGE = False
# Whether a result the user already acknowledged in a prior session should be
# treated as unacknowledged again on the next startup - re-highlighting its
# row and re-firing notifications - instead of staying silently acknowledged
# forever. Defaults on: a restart is a good a time as any to re-surface
# anything still outstanding.
DEFAULT_RENOTIFY_ON_RESTART = True

_DEFAULT_CONFIG: Dict[str, Any] = {
    "poll_interval": DEFAULT_POLL_INTERVAL,
    "mode": DEFAULT_MODE,
    "ntfy_server": DEFAULT_NTFY_SERVER,
    "ntfy_topic": DEFAULT_NTFY_TOPIC,
    "auto_nudge_agent_merge": DEFAULT_AUTO_NUDGE_AGENT_MERGE,
    "renotify_on_restart": DEFAULT_RENOTIFY_ON_RESTART,
    "watchers": [],
}


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    """
    Load config from disk, returning defaults if the file doesn't exist.

    Returns:
        The loaded (or default) config dict.
    """
    if not path.exists():
        return dict(_DEFAULT_CONFIG)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (json.JSONDecodeError, OSError):
        return dict(_DEFAULT_CONFIG)

    merged = dict(_DEFAULT_CONFIG)
    merged.update(data)
    merged.setdefault("watchers", [])
    return merged


def save_config(config: Dict[str, Any], path: Path = DEFAULT_CONFIG_PATH) -> None:
    """Atomically write config to disk, creating the parent dir if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2, sort_keys=True)
    tmp_path.replace(path)


def watchers_to_config_list(watchers: List) -> List[Dict[str, Any]]:
    """
    Serialize a list of Watcher instances for storage.

    Each Watcher's ``to_config()`` is expected to already include
    ``watcher_type``, ``id``, and ``label`` alongside its own fields.

    Returns:
        A list of config dicts, one per watcher.
    """
    entries = []
    for w in watchers:
        entry = w.to_config()
        entry["category"] = w.category
        entry["poll_interval"] = w.poll_interval
        entry["label_is_automatic"] = w.label_is_automatic
        entries.append(entry)
    return entries
