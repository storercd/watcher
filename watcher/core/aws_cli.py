"""
Shared helpers for locating and invoking the ``aws`` CLI.

Like ``gh_cli``, this exists because a GUI-launched ``.app`` gets a bare
``PATH`` that usually lacks Homebrew's ``bin`` directories.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any, List, Optional

REQUEST_TIMEOUT_SECONDS = 20

_FALLBACK_DIRS = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/usr/local/aws-cli",
    str(Path.home() / ".local" / "bin"),
)


@lru_cache(maxsize=1)
def find_aws() -> Optional[str]:
    """
    Locate the ``aws`` executable beyond a GUI app's bare ``PATH``.

    Returns:
        The resolved path, or ``None`` if it can't be found.
    """
    found = shutil.which("aws")
    if found:
        return found
    for directory in _FALLBACK_DIRS:
        candidate = Path(directory) / "aws"
        if candidate.is_file() and candidate.stat().st_mode & 0o111:
            return str(candidate)
    return None


def aws_command(*args: str) -> list:
    """
    Build an ``aws`` argv, falling back to the literal ``"aws"``.

    Returns:
        ``[resolved_path_or_"aws", *args]``.
    """
    return [find_aws() or "aws", *args]


def run_aws(args: List[str], profile: Optional[str], region: str) -> Any:
    """
    Run an AWS CLI command and parse its JSON output.

    Returns:
        The parsed JSON response.

    Raises:
        RuntimeError: If the CLI fails or its output is not valid JSON.
    """
    argv = aws_command(*args, "--region", region, "--output", "json", "--no-cli-pager")
    if profile:
        argv += ["--profile", profile]
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=REQUEST_TIMEOUT_SECONDS,
            check=False, env={**os.environ, "AWS_PAGER": ""},
        )
    except FileNotFoundError as exc:
        raise RuntimeError("aws CLI not found. Install it from https://aws.amazon.com/cli/") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"aws timed out after {REQUEST_TIMEOUT_SECONDS}s") from exc
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"aws exited with code {proc.returncode}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Could not parse aws output: {exc}") from exc


def list_profiles(timeout: int = 10) -> List[str]:
    """
    List the AWS CLI profiles configured on this machine.

    Returns:
        Profile names (empty if the CLI is missing or none are configured).
    """
    try:
        proc = subprocess.run(
            aws_command("configure", "list-profiles"),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
