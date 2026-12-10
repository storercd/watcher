"""Tests for GitHub CLI account fallback behavior."""

from __future__ import annotations

import subprocess
from unittest import mock

import pytest

from watcher.core.gh_cli import run_gh, run_gh_with_account_fallback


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


def test_explicit_account_does_not_use_or_switch_the_active_account():
    """Cloud polling uses the selected account even if an environment token is present."""
    auth = subprocess.CompletedProcess(["gh"], 0, "work-token\n", "")
    denied = subprocess.CompletedProcess(["gh"], 1, "", "HTTP 404")
    with mock.patch.dict("os.environ", {"GITHUB_TOKEN": "wrong-token"}), mock.patch(
        "watcher.core.gh_cli.subprocess.run", side_effect=[auth, denied]
    ) as run:
        result = run_gh("api", "/session", timeout=10, account="work", hostname="github.com")
    assert result is denied
    assert run.call_count == 2
    assert run.call_args_list[0].args[0][-4:] == ["--hostname", "github.com", "--user", "work"]
    assert run.call_args.kwargs["env"]["GH_TOKEN"] == "work-token"
    assert "GITHUB_TOKEN" not in run.call_args.kwargs["env"]


@pytest.mark.parametrize("returncode,stdout", [(1, ""), (0, "")])
def test_missing_explicit_account_never_falls_back(returncode, stdout):
    """An unavailable account reports the sign-in action rather than using another identity."""
    auth = subprocess.CompletedProcess(["gh"], returncode, stdout, "no token")
    with mock.patch("watcher.core.gh_cli.subprocess.run", return_value=auth) as run:
        result = run_gh("api", "/session", timeout=10, account="work")
    assert result.returncode == 1
    assert "gh auth login --hostname github.com" in result.stderr
    assert "work" in result.stderr
    assert run.call_count == 1
