"""Tests for GitHub CLI account fallback behavior."""

from __future__ import annotations

import subprocess
from unittest import mock

from watcher.core.gh_cli import run_gh_with_account_fallback


def test_mutating_command_retries_with_each_authenticated_account():
    """A failed active account is followed by each explicitly selected token."""
    initial = subprocess.CompletedProcess(["gh"], 1, "", "permission denied")
    success = subprocess.CompletedProcess(["gh"], 0, '{"merged":true}', "")
    with mock.patch("watcher.core.gh_cli._logged_in_accounts", return_value=["personal", "work"]), mock.patch(
        "watcher.core.gh_cli._token_for", side_effect=["personal-token", "work-token"]
    ), mock.patch(
        "watcher.core.gh_cli.subprocess.run",
        side_effect=[initial, initial, success],
    ) as run:
        result = run_gh_with_account_fallback("api", "repos/o/r/pulls/1/merge", timeout=20)

    assert result.returncode == 0
    assert run.call_count == 3
    assert run.call_args_list[-2].kwargs["env"]["GH_TOKEN"] == "personal-token"
    assert run.call_args_list[-1].kwargs["env"]["GH_TOKEN"] == "work-token"
