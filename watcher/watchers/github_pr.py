"""
GitHub pull request status-check watcher plugin.

Polls a PR's status checks via the ``gh`` CLI (``gh pr view --json
headRefOid,...,statusCheckRollup``) and reports whether checks are still
running, have all passed, or any have failed. Uses the invoking user's
existing ``gh`` command-line authentication (``gh auth login``) — no
credentials are stored or sent by Watcher itself.

Requires the `GitHub CLI <https://cli.github.com/>`_ (``gh``) to be
installed and authenticated (``gh auth status``).
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from watcher.core.base import CheckResult, Status, Watcher
from watcher.core.gh_cli import run_gh, run_gh_with_account_fallback
from watcher.core.registry import register

REQUEST_TIMEOUT_SECONDS = 20

# Conclusions/states that count as a failing check.
_FAILING_CONCLUSIONS = {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STALE", "STARTUP_FAILURE"}
_FAILING_STATES = {"ERROR", "FAILURE"}

# A Copilot session with no finish event after this long is treated as stalled
# rather than masking a failure forever.
COPILOT_SESSION_MAX_AGE = timedelta(hours=3)

_COPILOT_START_EVENT = "copilot_work_started"

# A requested Copilot review that hasn't produced a run or review after this
# long is considered stalled (GitHub sometimes drops automatic requests).
COPILOT_REVIEW_STALL_AFTER = timedelta(minutes=10)

# A required context that never appears after the head commit is likely a
# trigger/ruleset problem rather than a check that is still starting.
REQUIRED_CHECK_STALL_AFTER = timedelta(minutes=10)
REQUIRED_CHECK_CACHE_SECONDS = 5 * 60

_PR_URL_RE = re.compile(r"github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+)/pull/(?P<number>\d+)")


def _normalize_pr_url(pr_url: str) -> str:
    """
    Rebuild a clean canonical PR URL from whatever was parsed out of it.

    Pasting can leave stray surrounding/duplicated text around the actual
    URL (e.g. a double-paste); ``_PR_URL_RE.search`` happily ignores that
    junk when parsing, but storing the raw text as-is means ``display_url``
    later hands a mangled link to the browser. Falls back to the
    slash-trimmed raw input if it doesn't match the expected pattern.

    Returns:
        The canonical ``github.com/<owner>/<repo>/pull/<number>`` URL, or
        the raw input (with any trailing slash stripped) if it isn't
        recognized.
    """
    stripped = pr_url.rstrip("/")
    match = _PR_URL_RE.search(stripped)
    if not match:
        return stripped
    return f"https://github.com/{match.group('owner')}/{match.group('repo')}/pull/{match.group('number')}"


def _run_gh_pr_view(pr_url: str) -> Dict[str, Any]:
    """
    Run ``gh pr view <pr_url> --json ...`` and parse its JSON output.

    Returns:
        The parsed JSON response body.

    Raises:
        RuntimeError: If the ``gh`` CLI is missing, not authenticated, or
            fails for any other reason (its stderr is included in the
            message).
    """
    fields = (
        "headRefOid,number,title,state,url,isDraft,baseRefName,mergeable,mergeStateStatus,"
        "commits,statusCheckRollup,reviews,reviewDecision"
    )
    try:
        proc = run_gh("pr", "view", pr_url, "--json", fields, timeout=REQUEST_TIMEOUT_SECONDS)
    except FileNotFoundError as exc:
        raise RuntimeError(
            "gh CLI not found. Install it from https://cli.github.com/ and run `gh auth login`."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"gh pr view timed out after {REQUEST_TIMEOUT_SECONDS}s") from exc

    if proc.returncode != 0:
        stderr = proc.stderr.strip() or f"gh exited with code {proc.returncode}"
        raise RuntimeError(stderr)

    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Could not parse gh output: {exc}") from exc


def _repository_merge_method(owner: str, repository: str) -> str:
    """
    Return an enabled repository merge strategy, preferring GitHub's normal default.

    Returns:
        ``merge``, ``squash`` or ``rebase``.

    Raises:
        RuntimeError: If settings cannot be read or no merge strategy is enabled.
    """
    try:
        proc = run_gh(
            "api", f"repos/{owner}/{repository}", timeout=REQUEST_TIMEOUT_SECONDS
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "gh CLI not found. Install it from https://cli.github.com/ and run `gh auth login`."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"gh repository lookup timed out after {REQUEST_TIMEOUT_SECONDS}s") from exc
    if proc.returncode != 0:
        stderr = proc.stderr.strip() or f"gh exited with code {proc.returncode}"
        raise RuntimeError(stderr)
    try:
        settings = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Could not parse GitHub repository settings: {exc}") from exc

    for method, enabled_key in (
        ("merge", "allow_merge_commit"),
        ("squash", "allow_squash_merge"),
        ("rebase", "allow_rebase_merge"),
    ):
        if settings.get(enabled_key):
            return method
    raise RuntimeError("Repository has no enabled pull request merge methods")


def _merge_gh_pr(pr_url: str) -> None:
    """
    Merge a pull request using GitHub's configured default merge behavior.

    GitHub's REST endpoint defaults to a merge commit, which fails when a
    repository disables that strategy. Read the repository's enabled methods
    and select the normal REST default when available, otherwise the first
    enabled alternative.

    Raises:
        RuntimeError: If the PR cannot be merged by any logged-in account.
    """
    match = _PR_URL_RE.search(pr_url)
    if not match:
        raise RuntimeError("Not a GitHub pull request URL")
    endpoint = (
        f"repos/{match.group('owner')}/{match.group('repo')}"
        f"/pulls/{match.group('number')}/merge"
    )
    merge_method = _repository_merge_method(
        match.group("owner"), match.group("repo")
    )
    try:
        proc = run_gh_with_account_fallback(
            "api",
            "--method",
            "PUT",
            endpoint,
            "-f",
            f"merge_method={merge_method}",
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "gh CLI not found. Install it from https://cli.github.com/ and run `gh auth login`."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"gh pr merge timed out after {REQUEST_TIMEOUT_SECONDS}s") from exc

    if proc.returncode != 0:
        stderr = proc.stderr.strip() or f"gh exited with code {proc.returncode}"
        raise RuntimeError(stderr)
    try:
        result = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Could not parse GitHub merge response: {exc}") from exc
    if not result.get("merged", True):
        raise RuntimeError(str(result.get("message") or "GitHub did not merge the pull request"))


def _parse_ts(value: Optional[str]) -> Optional[datetime]:
    """
    Parse a GitHub ISO-8601 timestamp (``...Z``).

    Returns:
        The parsed datetime, or None if absent/invalid.
    """
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _fetch_required_status_checks(pr_url: str, base_ref: str) -> List[str]:
    """
    Return required status-context names from applicable rules and branch protection.

    GitHub omits never-created required checks from ``statusCheckRollup``. They
    must therefore be discovered from the base branch's rules. Configuration
    lookup is best-effort because older protection APIs can require elevated
    permissions even though the PR itself is readable.

    Returns:
        A sorted, de-duplicated list of required context names.
    """
    match = _PR_URL_RE.search(pr_url)
    if not match or not base_ref:
        return []

    prefix = f"repos/{match.group('owner')}/{match.group('repo')}"
    encoded_ref = quote(base_ref, safe="")
    contexts = set()

    try:
        rules = json.loads(_run_gh_api_strict(f"{prefix}/rules/branches/{encoded_ref}"))
        contexts.update(_required_contexts_from_rules(rules))
    except (RuntimeError, json.JSONDecodeError, TypeError):
        pass

    try:
        protection = json.loads(
            _run_gh_api_strict(f"{prefix}/branches/{encoded_ref}/protection/required_status_checks")
        )
        contexts.update(_required_contexts_from_protection(protection))
    except (RuntimeError, json.JSONDecodeError, TypeError):
        pass

    return sorted(contexts)


def _required_contexts_from_rules(payload: Any) -> set[str]:
    """
    Extract required status contexts from a branch-rules API response.

    Returns:
        The context names found in required-status-check rules.
    """
    contexts = set()
    if not isinstance(payload, list):
        return contexts
    for rule in payload:
        if not isinstance(rule, dict) or rule.get("type") != "required_status_checks":
            continue
        required = (rule.get("parameters") or {}).get("required_status_checks") or []
        contexts.update(
            str(check["context"])
            for check in required
            if isinstance(check, dict) and check.get("context")
        )
    return contexts


def _required_contexts_from_protection(payload: Any) -> set[str]:
    """
    Extract required status contexts from a legacy branch-protection response.

    Returns:
        The context names found in the protection configuration.
    """
    if not isinstance(payload, dict):
        return set()
    contexts = {str(context) for context in payload.get("contexts") or [] if context}
    contexts.update(
        str(check["context"])
        for check in payload.get("checks") or []
        if isinstance(check, dict) and check.get("context")
    )
    return contexts


def _head_commit_time(data: Dict[str, Any]) -> Optional[datetime]:
    """
    Return the latest commit time included in ``gh pr view --json commits``.

    Returns:
        The newest parseable commit timestamp, or None.
    """
    timestamps = []
    for commit in data.get("commits") or []:
        if not isinstance(commit, dict):
            continue
        parsed = _parse_ts(commit.get("committedDate"))
        if parsed:
            timestamps.append(parsed)
    return max(timestamps) if timestamps else None


def _reported_check_names(rollup: List[Dict[str, Any]]) -> set[str]:
    """Return check names present in the rollup, including legacy statuses."""
    names = set()
    for check in rollup:
        if not isinstance(check, dict):
            continue
        name = check.get("name") or check.get("context")
        if name:
            names.add(str(name))
    return names


def _run_gh_api_strict(*args: str) -> str:
    """
    Run ``gh api ...`` and return stdout, raising if the call fails.

    Used for lookups that decide the watcher's status: a failed lookup must
    surface as an error rather than be mistaken for "nothing there", which
    would flip the status and re-alert once the connection returns.

    Returns:
        The command's stdout.

    Raises:
        RuntimeError: If gh is missing, times out, or exits non-zero.
    """
    try:
        proc = run_gh("api", *args, timeout=REQUEST_TIMEOUT_SECONDS)
    except FileNotFoundError as exc:
        raise RuntimeError(
            "gh CLI not found. Install it from https://cli.github.com/ and run `gh auth login`."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"gh api timed out after {REQUEST_TIMEOUT_SECONDS}s") from exc
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh exited with code {proc.returncode}")
    return proc.stdout


def _fetch_copilot_events(pr_url: str) -> List[Dict[str, Any]]:
    """
    Fetch the PR timeline's Copilot work start/finish events, oldest first.

    Returns:
        The ``{event, created_at}`` dicts for Copilot work events. A failed
        fetch propagates as ``RuntimeError``.
    """
    match = _PR_URL_RE.search(pr_url)
    if not match:
        return []
    endpoint = f"repos/{match.group('owner')}/{match.group('repo')}/issues/{match.group('number')}/timeline"
    jq = '.[] | select(.event | startswith("copilot_work")) | {event, created_at}'
    events = []
    for line in _run_gh_api_strict(endpoint, "--paginate", "--jq", jq).splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def _count_runs_awaiting_approval(pr_url: str, head_sha: str) -> int:
    """
    Count workflow runs for ``head_sha`` that are blocked waiting for approval.

    These (e.g. first-time-contributor or Copilot-pushed runs) typically
    create no check runs, so they never appear in ``statusCheckRollup``.

    Returns:
        The number of runs awaiting approval.

    Raises:
        RuntimeError: If the runs can't be fetched or parsed.
    """
    match = _PR_URL_RE.search(pr_url)
    if not match:
        return 0
    endpoint = (
        f"repos/{match.group('owner')}/{match.group('repo')}/actions/runs"
        f"?head_sha={head_sha}&status=action_required&per_page=100"
    )
    out = _run_gh_api_strict(endpoint, "--jq", ".total_count")
    try:
        return int(out.strip())
    except ValueError as exc:
        raise RuntimeError(f"Could not parse gh output: {out.strip()!r}") from exc


def _count_copilot_review_runs_in_progress(pr_url: str, head_sha: str) -> int:
    """
    Count Copilot code review workflow runs for ``head_sha`` that haven't finished.

    The review runs as a separate dynamic workflow, so it never appears in
    ``statusCheckRollup``.

    Returns:
        The number of unfinished Copilot code review runs.

    Raises:
        RuntimeError: If the runs can't be fetched or parsed.
    """
    match = _PR_URL_RE.search(pr_url)
    if not match:
        return 0
    endpoint = (
        f"repos/{match.group('owner')}/{match.group('repo')}/actions/runs"
        f"?head_sha={head_sha}&per_page=100"
    )
    jq = '[.workflow_runs[] | select(.status != "completed" and (.name | test("copilot code review"; "i")))] | length'
    out = _run_gh_api_strict(endpoint, "--jq", jq)
    try:
        return int(out.strip())
    except ValueError as exc:
        raise RuntimeError(f"Could not parse gh output: {out.strip()!r}") from exc


def _copilot_review_stalled(pr_url: str, now: Optional[datetime] = None) -> bool:
    """
    Whether a Copilot review was requested but never started.

    True when the latest Copilot ``review_requested`` timeline event is older than
    ``COPILOT_REVIEW_STALL_AFTER`` and no later Copilot review or request removal
    exists. Callers must already have ruled out an in-progress review run.

    Returns:
        True if a Copilot review request appears stuck. A failed fetch
        propagates as ``RuntimeError``.
    """
    match = _PR_URL_RE.search(pr_url)
    if not match:
        return False
    endpoint = f"repos/{match.group('owner')}/{match.group('repo')}/issues/{match.group('number')}/timeline"
    jq = (
        '.[] | select((.event == "review_requested" or .event == "review_request_removed")'
        ' and ((.requested_reviewer.login // "") | test("^copilot"; "i"))'
        ' or (.event == "reviewed" and ((.user.login // "") | test("^copilot"; "i"))))'
        ' | {event, at: (.created_at // .submitted_at)}'
    )
    requested: Optional[datetime] = None
    settled: Optional[datetime] = None
    for line in _run_gh_api_strict(endpoint, "--paginate", "--jq", jq).splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = _parse_ts(item.get("at"))
        if not ts:
            continue
        if item.get("event") == "review_requested":
            requested = max(requested, ts) if requested else ts
        else:
            settled = max(settled, ts) if settled else ts
    if not requested or (settled and settled >= requested):
        return False
    return (now or datetime.now(timezone.utc)) - requested > COPILOT_REVIEW_STALL_AFTER


_REVIEW_THREADS_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 100) {
        nodes { isResolved comments(first: 1) { nodes { author { login } } } }
      }
    }
  }
}
"""


def _count_open_copilot_review_threads(pr_url: str) -> int:
    """
    Count unresolved review threads that Copilot's review started.

    Best-effort: any failure yields 0. Only the first 100 threads are inspected.

    Returns:
        The number of unresolved Copilot-authored review threads.
    """
    match = _PR_URL_RE.search(pr_url)
    if not match:
        return 0
    try:
        proc = run_gh(
            "api", "graphql",
            "-f", f"query={_REVIEW_THREADS_QUERY}",
            "-f", f"owner={match.group('owner')}",
            "-f", f"repo={match.group('repo')}",
            "-F", f"number={match.group('number')}",
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            return 0
        threads = json.loads(proc.stdout)["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    except (FileNotFoundError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return 0
    count = 0
    for thread in threads:
        if thread.get("isResolved"):
            continue
        comments = (thread.get("comments") or {}).get("nodes") or []
        login = ((comments[0].get("author") or {}).get("login") or "") if comments else ""
        if login.lower().startswith("copilot"):
            count += 1
    return count


_MISSED_ISSUES_RE = re.compile(r"(\d+)\s+previously\s+missed\s+issues?", re.IGNORECASE)


def _count_previously_missed_copilot_issues(pr_url: str) -> int:
    """
    Read how many "previously missed" issues Copilot's latest review lists.

    Copilot reports problems in unchanged code in its review summary rather than
    as review threads. The summary format is undocumented, so parsing is tolerant
    and best-effort: any failure or non-matching text yields 0.

    Returns:
        The count from the newest Copilot review summary, or 0.
    """
    match = _PR_URL_RE.search(pr_url)
    if not match:
        return 0
    endpoint = f"repos/{match.group('owner')}/{match.group('repo')}/pulls/{match.group('number')}/reviews"
    jq = '.[] | select((.user.login // "") | test("^copilot"; "i")) | {at: .submitted_at, body}'
    try:
        proc = run_gh("api", endpoint, "--paginate", "--jq", jq, timeout=REQUEST_TIMEOUT_SECONDS)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return 0
    if proc.returncode != 0:
        return 0
    latest: Optional[Tuple[str, str]] = None
    for line in proc.stdout.splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        at, body = item.get("at") or "", item.get("body") or ""
        if "ccr-overview" in body and (latest is None or at > latest[0]):
            latest = (at, body)
    found = _MISSED_ISSUES_RE.search(latest[1]) if latest else None
    return int(found.group(1)) if found else 0


def _copilot_issues_suffix(pr_url: str) -> str:
    """
    Summarize Copilot's outstanding review issues for the status detail.

    Open issues are the live unresolved Copilot review threads; "previously
    missed" issues come from the latest review summary.

    Returns:
        A string like `` - 0 open, 5 previously missed Copilot review issues``,
        or an empty string when there is nothing outstanding.
    """
    open_issues = _count_open_copilot_review_threads(pr_url)
    missed = _count_previously_missed_copilot_issues(pr_url)
    if not open_issues and not missed:
        return ""
    if missed:
        return f" - {open_issues} open, {missed} previously missed Copilot review issues"
    return f" - {open_issues} open Copilot review issue{'s' if open_issues != 1 else ''}"


def _review_fingerprint(data: Dict[str, Any]) -> str:
    """
    Describe the latest review state so a new review response restarts stale timers.

    Returns:
        A compact, stable fingerprint; body content is hashed rather than retained.
    """
    reviews = []
    for review in data.get("reviews") or []:
        if not isinstance(review, dict):
            continue
        reviews.append(
            (
                str(((review.get("author") or {}).get("login") or "")),
                str(review.get("state") or ""),
                str(review.get("submittedAt") or ""),
                hashlib.sha256(str(review.get("body") or "").encode("utf-8")).hexdigest()[:16],
                str(review.get("id") or ""),
            )
        )
    serialized = json.dumps(
        {"decision": data.get("reviewDecision") or "", "reviews": reviews},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _latest_failure_time(rollup: List[Dict[str, Any]]) -> Optional[datetime]:
    """
    Find the latest completion time among failing checks.

    Returns:
        The latest failure time, or None if unknown.
    """
    times = []
    for check in rollup:
        resolved, passing = _check_outcome(check)
        if resolved and not passing:
            ts = _parse_ts(check.get("completedAt") or check.get("startedAt"))
            if ts:
                times.append(ts)
    return max(times) if times else None


def _active_copilot_session(
    events: List[Dict[str, Any]],
    failed_at: Optional[datetime],
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """
    Find an in-progress Copilot session that postdates the failure.

    A session is active when the latest Copilot event is a start (no later
    finish), it began after the failing checks completed (when known), and
    it is not older than ``COPILOT_SESSION_MAX_AGE``.

    Returns:
        The session start time, or None if no such session is active.
    """
    timed = []
    for event in events:
        ts = _parse_ts(event.get("created_at"))
        if ts:
            timed.append((ts, event.get("event")))
    if not timed:
        return None
    started_at, event_name = max(timed, key=lambda t: t[0])
    if event_name != _COPILOT_START_EVENT:
        return None
    if failed_at and started_at < failed_at:
        return None
    if (now or datetime.now(timezone.utc)) - started_at > COPILOT_SESSION_MAX_AGE:
        return None
    return started_at


def _check_outcome(check: Dict[str, Any]) -> Tuple[bool, bool]:
    """
    Determine (is_resolved, is_passing) for a single statusCheckRollup entry.

    Handles both GitHub Actions ``CheckRun`` entries (``status``/
    ``conclusion``) and legacy commit ``StatusContext`` entries (``state``).

    Returns:
        A tuple of (is_resolved, is_passing) for the check.
    """
    if "state" in check:
        # Legacy StatusContext: state is one of SUCCESS/PENDING/ERROR/FAILURE.
        state = (check.get("state") or "").upper()
        if state == "PENDING":
            return False, False
        return True, state not in _FAILING_STATES

    # CheckRun: status is QUEUED/IN_PROGRESS/COMPLETED; conclusion set once COMPLETED.
    status = (check.get("status") or "").upper()
    if status != "COMPLETED":
        return False, False
    conclusion = (check.get("conclusion") or "").upper()
    return True, conclusion not in _FAILING_CONCLUSIONS


def _status_from_checks(rollup: List[Dict[str, Any]]) -> Tuple[Status, str]:
    """
    Translate a PR's statusCheckRollup into a (Status, detail) tuple.

    Returns:
        A tuple of (status, human-readable detail message).
    """
    if not rollup:
        return Status.IDLE, "No status checks found"

    total = len(rollup)
    pending = 0
    failing = 0
    for check in rollup:
        resolved, passing = _check_outcome(check)
        if not resolved:
            pending += 1
        elif not passing:
            failing += 1

    if pending:
        return Status.BUILDING, f"{pending}/{total} checks running"
    if failing:
        return Status.FAILURE, f"{failing}/{total} checks failed"
    return Status.SUCCESS, f"All {total} checks passed"


def _approval_detail(awaiting_approval: int, missing: List[str]) -> str:
    """
    Describe approval and any required checks that have not reported.

    Returns:
        The approval message and any missing check names.
    """
    detail = f"{awaiting_approval} workflow run(s) awaiting approval"
    if missing:
        noun = "check has" if len(missing) == 1 else "checks have"
        names = ", ".join(f"`{name}`" for name in missing)
        detail += f"; {len(missing)} required {noun} not reported: {names}"
    return detail


def _state_key(head_sha: Optional[str], status: Status) -> Optional[str]:
    """
    Key the notification state by commit, with a suffix for user-action statuses.

    Returns:
        The key, or None when the head SHA is unknown.
    """
    if head_sha is None:
        return None
    if status in (Status.APPROVAL_REQUIRED, Status.NEEDS_INPUT):
        return f"{head_sha}#{status.value}"
    return head_sha


def _default_label_from_url(pr_url: str) -> str:
    """
    Derive a short ``owner/repo#123`` label from a GitHub PR URL.

    Returns:
        The derived label, or the raw URL if it doesn't match the expected
        pattern.
    """
    match = _PR_URL_RE.search(pr_url)
    if not match:
        return pr_url
    return f"{match.group('owner')}/{match.group('repo')}#{match.group('number')}"


@register
class GitHubPRWatcher(Watcher):
    """Watches a single GitHub pull request's status checks via the gh CLI."""

    watcher_type = "github_pr"

    def __init__(
        self,
        pr_url: str,
        watcher_id: Optional[str] = None,
        label: str = "",
        last_head_sha: Optional[str] = None,
        acknowledged_head_sha: Optional[str] = None,
        notes: str = "",
    ):
        """Initialize a GitHub PR watcher for the given PR URL."""
        self.pr_url = _normalize_pr_url(pr_url)
        super().__init__(watcher_id=watcher_id, label=label, notes=notes)
        # The head SHA we've last resolved a finished check-run state for.
        self.last_head_sha = last_head_sha
        # The head SHA the user has acknowledged (e.g. by clicking the row).
        # A resolved head SHA that doesn't match this is "unacknowledged" and
        # keeps notifying/highlighting across app restarts until acknowledged.
        self.acknowledged_head_sha = acknowledged_head_sha
        # In-memory only: whether this watcher has completed at least one
        # check() since the app started, used to re-alert once per restart -
        # and to notify on the very first check for a PR that was already
        # finished when it was added - for a completion that's still
        # unacknowledged.
        self._checked_since_start = False
        self.pr_state = ""
        self.is_draft = False
        self.mergeable = ""
        self.merge_state_status = ""
        self.review_fingerprint = ""
        self._missing_checks_fingerprint = ""
        self._missing_checks_since = 0.0
        self._required_checks_base_ref = ""
        self._required_checks_at = 0.0
        self._required_checks: List[str] = []

    @property
    def ready_to_merge(self) -> bool:
        """
        Whether GitHub considers this open, non-draft pull request merge-ready.

        ``CLEAN`` folds together required checks, required reviews, and branch
        protection rules into GitHub's own current merge assessment.

        Returns:
            True only when GitHub currently reports the PR as mergeable and clean.
        """
        return (
            self.pr_state == "OPEN"
            and not self.is_draft
            and self.mergeable == "MERGEABLE"
            and self.merge_state_status == "CLEAN"
        )

    @property
    def can_merge(self) -> bool:
        """Whether the UI may offer an explicit merge action."""
        return self.ready_to_merge

    def merge(self) -> None:
        """
        Merge this pull request after validating the watched GitHub state.

        Raises:
            ValueError: If the latest GitHub state is not merge-ready.
        """
        if not self.ready_to_merge:
            raise ValueError("Pull request is not currently reported as merge-ready")
        _merge_gh_pr(self.pr_url)
        self.pr_state = "MERGED"
        self.mergeable = ""
        self.merge_state_status = ""
        self.unacknowledged = False
        self.last_detail = f"{self.last_detail} - merged"

    def default_label(self) -> str:
        """
        Derive a label like ``owner/repo#123`` from the PR URL.

        Returns:
            The derived label.
        """
        return _default_label_from_url(self.pr_url)

    @property
    def display_url(self) -> Optional[str]:
        """The GitHub PR URL, for opening in a browser."""
        return self.pr_url

    @classmethod
    def matches_url(cls, url: str) -> bool:
        """
        Whether a pasted URL looks like a GitHub pull request URL.

        Returns:
            True if the URL matches ``github.com/<owner>/<repo>/pull/<number>``.
        """
        return bool(_PR_URL_RE.search(url))

    def _resolve_status(
        self,
        head_sha: Optional[str],
        rollup: List[Dict[str, Any]],
        base_ref: str = "",
        head_committed_at: Optional[datetime] = None,
    ) -> Tuple[Status, str]:
        """
        Combine the check rollup with the secondary GitHub lookups.

        Returns:
            The status and detail. A failed lookup propagates as ``RuntimeError``.
        """
        status, detail = _status_from_checks(rollup)
        required = self._required_status_checks(base_ref)
        missing = sorted(set(required) - _reported_check_names(rollup))
        self._track_missing_checks(head_sha, missing)

        awaiting_approval = _count_runs_awaiting_approval(self.pr_url, head_sha) if head_sha else 0
        if awaiting_approval:
            return Status.APPROVAL_REQUIRED, _approval_detail(awaiting_approval, missing)

        if missing:
            missing_since = self._missing_checks_since
            if head_committed_at:
                committed_at = head_committed_at.timestamp()
                missing_since = min(missing_since, committed_at) if missing_since else committed_at
            elapsed = max(0.0, time.time() - missing_since)
            names = ", ".join(f"`{name}`" for name in missing)
            if elapsed >= REQUIRED_CHECK_STALL_AFTER.total_seconds():
                noun = "check has" if len(missing) == 1 else "checks have"
                return (
                    Status.NEEDS_INPUT,
                    f"{len(missing)} required {noun} not reported: {names}",
                )
            noun = "check has" if len(missing) == 1 else "checks have"
            return (
                Status.BUILDING,
                f"{len(missing)} required {noun} not reported yet: {names}",
            )
        if status == Status.FAILURE and _active_copilot_session(
            _fetch_copilot_events(self.pr_url), _latest_failure_time(rollup)
        ):
            # Copilot is still working on it, so this isn't actionable yet.
            return Status.BUILDING, f"Copilot is working on a fix ({detail})"
        if (
            status in (Status.SUCCESS, Status.BUILDING)
            and head_sha
            and _count_copilot_review_runs_in_progress(self.pr_url, head_sha)
        ):
            # Passing checks aren't "ready" while a Copilot review is pending.
            if status == Status.BUILDING:
                return status, f"{detail}, Copilot review in progress"
            return Status.BUILDING, f"Copilot review in progress ({detail})"
        if status == Status.SUCCESS and _copilot_review_stalled(self.pr_url):
            # The request was dropped; only the user can nudge it (remove and re-request).
            return (
                Status.NEEDS_INPUT,
                f"Copilot review requested but never started; remove and re-request it ({detail})",
            )
        return status, detail

    def _track_missing_checks(self, head_sha: Optional[str], missing: List[str]) -> None:
        """Track when the current set of missing required checks first appeared."""
        if not missing:
            self._missing_checks_fingerprint = ""
            self._missing_checks_since = 0.0
            return
        fingerprint = "|".join((head_sha or "", *missing))
        if fingerprint != self._missing_checks_fingerprint:
            self._missing_checks_fingerprint = fingerprint
            self._missing_checks_since = time.time()

    def _required_status_checks(self, base_ref: str) -> List[str]:
        """
        Return cached required checks for the base branch.

        Returns:
            Required context names, refreshed at most once every five minutes.
        """
        now = time.time()
        if (
            base_ref != self._required_checks_base_ref
            or now - self._required_checks_at >= REQUIRED_CHECK_CACHE_SECONDS
        ):
            self._required_checks = _fetch_required_status_checks(self.pr_url, base_ref)
            self._required_checks_base_ref = base_ref
            self._required_checks_at = now
        return self._required_checks

    def check(self) -> CheckResult:
        """
        Poll the PR's status checks and report status/newly-actionable state.

        Returns:
            The result of polling the PR's status checks.
        """
        try:
            data = _run_gh_pr_view(self.pr_url)
        except RuntimeError as exc:
            self.last_status = Status.ERROR
            self.last_detail = str(exc)
            return CheckResult(status=Status.ERROR, detail=str(exc))

        try:
            head_sha = data.get("headRefOid")
            self.pr_state = str(data.get("state") or "").upper()
            self.is_draft = bool(data.get("isDraft"))
            self.mergeable = str(data.get("mergeable") or "").upper()
            self.merge_state_status = str(data.get("mergeStateStatus") or "").upper()
            self.review_fingerprint = _review_fingerprint(data)
            status, detail = self._resolve_status(
                head_sha,
                data.get("statusCheckRollup") or [],
                str(data.get("baseRefName") or ""),
                _head_commit_time(data),
            )
        except RuntimeError as exc:
            # A failed lookup must not be read as "nothing pending": that would
            # flip the status and re-alert once the connection returns.
            self.last_status = Status.ERROR
            self.last_detail = str(exc)
            return CheckResult(status=Status.ERROR, detail=str(exc))

        if (data.get("state") or "").upper() == "OPEN":
            detail = f"{detail}{_copilot_issues_suffix(self.pr_url)}"

        # Merged PRs keep their check-derived status (a force-merge over
        # failing checks isn't green); we only annotate the detail.
        if (data.get("state") or "").upper() == "MERGED":
            detail = f"{detail} - merged"

        # Approval-required is tracked under its own key so that once the run
        # is approved, the resulting success/failure on the same commit still
        # notifies instead of looking like an already-seen state.
        state_key = _state_key(head_sha, status)

        unacknowledged = (
            status.is_actionable and state_key is not None and state_key != self.acknowledged_head_sha
        )
        # Notify when checks newly resolve on a new commit (head_sha
        # advanced), or - on the first poll since the app started - when a
        # completion from before the watcher was added is still
        # unacknowledged, so adding an already-finished PR still notifies
        # instead of silently requiring a new commit first.
        newly_actionable = unacknowledged and (
            state_key != self.last_head_sha or not self._checked_since_start
        )
        self._checked_since_start = True

        if state_key is not None and status != Status.BUILDING:
            # Only "commit" the head SHA once checks have finished, so we
            # don't miss a transition if we happen to poll mid-run.
            self.last_head_sha = state_key

        self.last_status = status
        self.last_detail = detail
        self.unacknowledged = unacknowledged
        return CheckResult(
            status=status, detail=detail, newly_actionable=newly_actionable, unacknowledged=unacknowledged
        )

    def acknowledge(self) -> None:
        """Mark the current resolved head SHA as seen, clearing the unacknowledged state."""
        self.acknowledged_head_sha = self.last_head_sha
        self.unacknowledged = False

    def forget_acknowledgment(self) -> None:
        """Clear the acknowledged head SHA so the last resolved commit re-notifies."""
        self.acknowledged_head_sha = None

    def to_config(self) -> Dict[str, Any]:
        """
        Serialize this watcher's URL, id, label, and head-SHA-tracking state.

        Returns:
            A dict suitable for JSON config storage.
        """
        return {
            "watcher_type": self.watcher_type,
            "id": self.id,
            "label": self.label,
            "pr_url": self.pr_url,
            "last_head_sha": self.last_head_sha,
            "acknowledged_head_sha": self.acknowledged_head_sha,
            "notes": self.notes,
        }

    @classmethod
    def from_config(cls, data: Dict[str, Any]) -> "GitHubPRWatcher":
        """
        Reconstruct a GitHubPRWatcher from a dict produced by to_config().

        Returns:
            A new GitHubPRWatcher instance.
        """
        return cls(
            pr_url=data["pr_url"],
            watcher_id=data.get("id"),
            label=data.get("label", ""),
            last_head_sha=data.get("last_head_sha"),
            acknowledged_head_sha=data.get("acknowledged_head_sha"),
            notes=data.get("notes", ""),
        )
