# Watcher

Watcher is a small desktop window that watches
things — Jenkins jobs, GitHub pull request status checks, GitHub
Actions workflow runs, AWS Step Functions executions, AWS Systems Manager Run Commands
(paste the console URL; AWS watchers require the `aws` CLI), and local GitHub
Copilot app sessions (pick an open one from the Add dialog's "Copilot session…" menu — newest activity first, five at a time, with a status badge and a "More…" item — or paste the session ID; alerts when the session is done or
needs your input by reading `~/.copilot/session-state/<id>/events.jsonl`, an
undocumented format that may change; generated session labels refresh when the
Copilot session title changes). When Copilot Desktop associates a PR with a
session, Watcher automatically treats them as one expandable parent task: the
session and PR share one status and one "Got it" acknowledgment, while each
remains independently openable. The link comes from Copilot Desktop's local
metadata rather than a title or branch-name guess. Sessions without an
associated PR keep their existing single-row behavior, and an existing
standalone PR watcher for the same URL is folded underneath the parent rather
than producing a second alert. Watcher can also monitor
the progress bar of any running
macOS app (pick it from the Add dialog's "Running app…" menu), and commands
running in a terminal (pick one from "Running command…") — and notifies
you when they become actionable (e.g. a build finishes or all checks pass).

GitHub-hosted cloud sessions are also supported: paste the session ID into the
Add dialog. Watcher reads their SDK events through GitHub's Mission Control API
using `gh`, selecting the GitHub account associated with the cloud host in
Copilot Desktop. That account must also be signed in through `gh auth login`;
Watcher does not switch your active CLI account or read Desktop's stored tokens.
Opening the session in Desktop does not move its logs to this machine.
The session picker still lists local sessions only. SSH/other remote hosts are
not supported. Cloud reads never resume sessions or send prompts, and API/auth
failures appear as errors rather than stale completion notifications.
The Mission Control API, like local event logs, is undocumented and may change.

GitHub Copilot coding agent tasks can also be watched directly by pasting a
`https://github.com/owner/repo/tasks/<task-id>` URL into Add, including the
optional `session_id` query parameter to watch that specific session. This
does not require Copilot Desktop. Watcher uses `gh` authentication and reports
task completion, not whether the generated fix is correct. The task status API
is undocumented and may change.

## What it does

- Shows a compact window with native macOS title bar (close/minimize/zoom) listing everything you're
  watching, with a live status dot (idle / building / success / failure /
  error) and the last-checked time for each.
- Polls each watched item on a background timer (default every 15s) without
  blocking the UI.
- Detects state transitions — e.g. a Jenkins job going from *building* to
  *success*/*failure*, a GitHub PR's checks going from running to
  passed/failed, or a GitHub Actions run completing — and fires a
  notification once per newly completed run, not on every poll.
- When a watched item finishes (success, failure, or aborted), its whole row
  turns bright green/red and keeps notifying on every app restart until you
  click **Got it** to acknowledge it — so a finished build can't be missed.
- Fires a native macOS notification (via `osascript`/`display notification`,
  no extra dependency) when something becomes actionable.
- Has a "Mode" dropdown (**At Desk** / **Away**) that controls which
  notifier(s) fire. "At Desk" uses native macOS notifications; "Away"
  publishes to a configurable [ntfy](https://ntfy.sh/) topic so you can get
  a push notification on your phone via the ntfy app.
- Has a Settings window (⌘,) for the ntfy server and topic used by "Away"
  mode, polling interval, text size and keep-on-top.
- Can nudge a stalled Copilot Agent Merge session through Copilot Desktop
  after its associated PR's completed state and the session remain idle and
  unchanged for five minutes.
- Saves everything you add to `~/.watcher/config.json` so your watchers
  survive an app restart.

For Systems Manager Run Command URLs, Watcher tries configured AWS CLI profiles
and needs permission to list the command and its invocations. It summarizes
running and pending targets, and reports failure if any target fails, times out,
is cancelled, or cannot be reached, even if AWS reports overall success.

## Installing a pre-built release (recommended)

Every merge to `main` is automatically built and published as a new
[GitHub Release](../../releases) — the most recent one there is always the
current "latest good build", no manual release step needed.

1. Download `Watcher-<version>-macos.zip` from the
   [latest release](../../releases/latest) and unzip it.
2. Drag `Watcher.app` to `/Applications` (or the Dock).
3. **First launch only:** these builds aren't Apple-notarized (no paid Apple
   Developer account), so downloading via a browser leaves a quarantine flag
   that makes Gatekeeper refuse to open it, reporting it as **"damaged"**
   rather than the more familiar "unidentified developer" warning —
   right-click → Open does *not* help with this particular dialog. Instead,
   clear the quarantine flag once from Terminal:

   ```bash
   xattr -cr /Applications/Watcher.app   # or wherever you dragged it
   ```

   After that one-time step, it opens normally (including from the Dock).

**Getting notified of updates:** Watcher checks GitHub for a newer release
shortly after it starts (and periodically while it keeps running) and shows
a small banner at the top of the window if one's available — click it to
open the release page, or the **×** to dismiss that version. There's no
silent/automatic install step: download and re-drag the new `.app` into
`/Applications` the same way as above.

**Versioning:** released builds are versioned `<base>.<build number>` (e.g.
`0.1.47`), where `<build number>` is the commit count on `main` at build
time — it increments on every merge automatically, so the update checker
can tell builds apart even between intentional version bumps. `<base>` is
bumped by hand in `watcher/__init__.py` only for notable milestones.

## Running it

If you'd rather run from source (e.g. to make changes). This needs Python
3.12+ and Swift 5.9+ (Xcode or the Command Line Tools):

```bash
pip install -r requirements.txt
cd macos && WATCHER_REPO=.. swift run WatcherApp   # run from source
./scripts/build_native_app.sh                      # build dist/Watcher.app
./scripts/build_and_run.sh                         # build, then launch it
```

`macos/` is a SwiftUI app that launches the Python engine as a sidecar and
talks to it over the local API (see below). When run from source it finds the
repo (or `WATCHER_REPO`) and uses its `.venv`/`WATCHER_PYTHON`/`python3`; the
built app embeds a frozen copy of the engine instead. Notifications
(including Away-mode ntfy) are delivered by the engine.

The build script uses a project-local `.venv`/`venv` interpreter if one
exists, otherwise `python3` on `PATH`. Drag the resulting `Watcher.app` into
the Dock or `/Applications`. See `packaging/macos/Watcher.icns` for the icon.

Builds made anywhere other than GitHub Actions are marked as dev builds so
you can tell them from the official release at a glance: an orange "DEV"
badge in the toolbar, "DEV BUILD" in the window title, a "DEV" Dock badge, a
`-dev` version suffix and the `packaging/macos/WatcherDev.icns` icon. Set
`WATCHER_BUILD_CHANNEL=release` or `dev` to override.

From the window:

- Click **+** and paste a Jenkins job, GitHub PR or GitHub Actions run URL;
  the type is detected from the URL.
  - Jenkins: enter the job URL (e.g. `https://jenkins.example.com/job/my-job`)
    and an optional label.
  - GitHub PR: enter the PR URL (e.g.
    `https://github.com/owner/repo/pull/123`) and an optional label. This
    uses your existing `gh` CLI login — see below.
  - GitHub Actions Run: enter the run URL (e.g.
    `https://github.com/owner/repo/actions/runs/123456`) and an optional
    label. Also uses your existing `gh` CLI login — see below.
- Right-click a row to open it in the browser, edit it, or remove it;
  clicking it opens it in the browser.
- Drag a row between other rows to reorder watches within the current tab.
  The right-click menu also offers **Move to Top** and **Move to Bottom**.
- When a row turns green/red, click **Got it** to acknowledge the finished
  build and clear the highlight.
- **Settings** (⌘,) has text size, keep-window-on-top, polling and ntfy options.

The window is unauthenticated/anonymous-access only for Jenkins right now —
no credentials are sent, so the job must allow anonymous read access to its
`api/json` endpoint. HTTP Jenkins URLs are upgraded to HTTPS. TLS certificates
are verified normally; untrusted or invalid certificates are reported as
polling errors rather than bypassed.

### Copilot Agent Merge nudge

Copilot session and associated PR state are combined into one parent task.
When Desktop associates a newly created PR with a watched session, Watcher
creates the PR child automatically; a duplicate standalone PR watcher is not
required.

The optional **Nudge Copilot Agent Merge after 5 idle minutes** setting uses
macOS Accessibility to target a session in Copilot Desktop. It is off by
default because delivery briefly switches to the Desktop app. Enable it under
Settings after granting Watcher Accessibility permission. Watcher never overwrites a
draft in the message composer and permits one automatic nudge per unchanged
stalled state, whether or not that session is currently selected in Desktop.
Once GitHub reports the open PR as clean and mergeable, Watcher shows **Ready
to merge** and disables stale-session nudging for it. A session, review, or
head-commit change resets the timer.

Right-click a Copilot session watcher and choose **Nudge Copilot** to perform
the same action immediately. This UI automation is intentionally separate from
the session event log: `events.jsonl` is read-only state, not an input queue.

When GitHub reports an associated PR as clean and mergeable, its child row also
shows a small merge button beside **Open**. The same action is available from
the PR row's context menu. It asks for confirmation, is independent of Agent
Merge being enabled, and retries the merge with each GitHub account logged into
`gh` until one has permission.

### Running app progress watcher (macOS)

Click **+**, then **Running app…** to pick an app (stored as
`app://<bundle-id>[?window=<title>][&dock=1]`). Watcher reads the app's progress bars
through the Accessibility API using the bundled `watcher-ax` helper, and
reports `building` while a bar is showing. When a bar that was showing has
been gone for two polls (ten if its last reading was under 90%, to ride out
glitches), the app is reported as ready (green) and you're notified once. An app that quits is never reported as done. Use the optional
window-title filter for apps that host many windows (e.g. a Python script's
window, whose bundle id is shared by every Python app).

Grant Watcher access under System Settings → Privacy & Security →
Accessibility. Other platforms have no implementation yet, and show an error
row saying so.

Some apps (such as Lightroom Classic) draw progress as pixels, on their Dock
icon, without exposing it to Accessibility. Tick **Also read the Dock icon's
progress bar** (`&dock=1`) for those: when the app exposes no progress bar,
Watcher locates its Dock tile, screenshots just that tile and measures a
horizontal bar (a light fill beside a long track) on it, so it works while the
app is minimized. Grant Watcher Screen Recording permission under System
Settings → Privacy & Security for this. The detection is heuristic and was
verified against Lightroom Classic only; apps whose Dock icons change for other
reasons could be misread.

### Running command (process) watcher

Click **+**, then **Running command…** to pick a command that is currently
running in the foreground of any terminal (VS Code, Terminal.app, iTerm, …);
it can be started before Watcher knew about it. Stored as
`proc://<pid>?started=<epoch>[&cmd=<text>]`. Watcher polls the process with
`ps` and reports `building` while it runs, then notifies once when it exits.
Nothing is installed in your shell, and no terminal output is read. The start
time is recorded so a recycled pid isn't mistaken for the original process.

The exit code of an unrelated process isn't available, so a finished command is
always reported as success ("Process finished"), never failure.

### GitHub PR / GitHub Actions run watcher setup

GitHub PR watchers poll `gh pr view <pr_url> --json ...` to read the PR's
status-check rollup (GitHub Actions check runs and/or legacy commit
statuses), and report `building` while any check is still running,
`failure` if any finished check failed, or `success` once all have passed.
If checks failed but a Copilot coding session started after the failure and
hasn't finished (per the PR timeline's `copilot_work_started` /
`copilot_work_finished` events, ignoring sessions older than 3 hours), the PR
is reported as `building` ("Copilot is working on a fix") instead.

If workflow runs for the PR's head commit are blocked waiting for approval
(`action_required`, typical right after Copilot pushes), the PR is reported
as `approval_required` (yellow) and notifies you, since you need to open the PR
and approve the run, even if a required check has not reported or a Copilot
session is still active. Any missing required checks are also listed.

If checks passed but a Copilot review was requested more than 10 minutes ago
and never started (GitHub occasionally drops automatic requests), the PR is
reported as `needs_input` (orange) and notifies you; remove Copilot from the
reviewers and re-request it. Open PRs also show Copilot's outstanding review
issues in the detail: unresolved Copilot review threads ("3 open Copilot review
issues"), plus the "previously missed" issues in unchanged code that Copilot
lists only in its review summary ("0 open, 5 previously missed Copilot review issues").

This requires the [GitHub CLI](https://cli.github.com/) (`gh`) to be
installed and already authenticated on your machine:

```bash
gh auth login     # one-time, if you haven't already
gh auth status     # sanity check
```

No separate configuration is needed in Watcher itself — it shells out to
`gh`, which reuses your existing CLI session/token, so private repos you
already have `gh` access to work out of the box. If `gh` isn't installed or
isn't authenticated, the watcher row shows an `error` status with the
underlying `gh` error message as the detail text.

GitHub Actions Run watchers work the same way, but poll `gh run view
<run_id> --repo owner/repo --json ...` for a single workflow run (the
whole run, not an individual job within it), reporting `building` while
the run is queued/in progress, `failure` if it concluded as a failure,
cancellation, timeout, or similar, and `success` once it completes
cleanly. Re-running the workflow is detected (via the run's attempt
number) and notifies again once the new attempt finishes.

## Project layout

```
watcher/
  core/
    base.py        # Status enum, CheckResult, abstract Watcher interface
    registry.py     # watcher_type -> class registry (for config loading)
    config.py       # JSON load/save for ~/.watcher/config.json
    scheduler.py     # background polling thread + thread-safe results queue
    engine.py        # headless Engine: watchers, polling, notifications, config, update checks
  api/
    server.py       # localhost HTTP/JSON + SSE API over the Engine (contract: docs/api.yaml)
    __main__.py     # `python -m watcher.api`: run the engine headless
  watchers/
    jenkins.py      # JenkinsWatcher plugin (polls <job_url>/api/json)
    github_pr.py    # GitHubPRWatcher plugin (polls `gh pr view` status checks)
    github_actions_run.py # GitHubActionsRunWatcher plugin (polls `gh run view`)
    process.py      # ProcessWatcher plugin (polls `ps` until a terminal command exits)
    aws_step_function.py # AwsStepFunctionWatcher plugin (polls `aws stepfunctions describe-execution`, tries every AWS profile)
    aws_run_command.py # AwsRunCommandWatcher plugin (polls SSM command and target invocations)
  notifiers/
    base.py         # abstract Notifier interface
    macos.py        # MacOSNotifier (osascript "display notification")
    away.py         # AwayNotifier (publishes to a configurable ntfy topic)
    router.py       # NotificationRouter: mode -> notifier(s) dispatch
tests/
  test_jenkins_watcher.py    # unit tests for Jenkins status + transition logic
  test_github_pr_watcher.py  # unit tests for GitHub PR status + transition logic
  test_github_actions_run_watcher.py # unit tests for GitHub Actions run status + transition logic
  test_engine.py             # unit tests for the headless Engine
  test_api.py                # tests for the local HTTP API
macos/              # SwiftUI app (Package.swift, Sources/WatcherKit, Sources/WatcherApp, Tests)
docs/
  api.yaml          # OpenAPI contract for the local API
```

## Headless engine and local API

Everything except drawing the window lives in `watcher.core.engine.Engine`;
the SwiftUI app is a thin client of it. The engine runs on its own and is
driven over a localhost-only HTTP/JSON API (with a Server-Sent Events stream),
so another native UI (e.g. a future Windows app) can reuse it:

```bash
python -m watcher.api --exit-on-stdin-close
# prints {"port": 51234, "token": "..."} then serves http://127.0.0.1:<port>/v1/...
```

Every request needs `Authorization: Bearer <token>`. See
[`docs/api.yaml`](docs/api.yaml) for the full contract.

### Long-term watchers

Besides the default `immediate` watchers (polled every few seconds), the API
can add `long_term` watchers for GitHub PR/issue URLs that may take hours or
days: `POST /v1/watchers` with `"category": "long_term"`, a `trigger`, and an
optional `poll_interval` (seconds, default 600). Triggers: `closed` (PR
merged/closed or issue closed; the default), `activity` (any update to the
item), and `checks` (PR status checks finished; PRs only). The first poll of
an `activity` watcher records a baseline rather than alerting. Alerts stay
highlighted and re-notify until acknowledged, like immediate watchers.

## Plugin architecture

Watcher is built so that new "things to watch" (AWS Step Functions, a
filesystem path, a CI pipeline on another platform, ...) can be added without
touching the UI or scheduler.

To add a new watcher type:

1. Subclass `watcher.core.base.Watcher` and implement:
   - `check() -> CheckResult` — poll the target, return a normalized
     `Status` (`idle`/`building`/`success`/`failure`/`error`) plus whether
     this check represents something *newly* actionable.
   - `to_config()` / `from_config()` — serialize/restore the watcher's
     settings (e.g. a URL) to/from the JSON config.
2. Set a unique `watcher_type` class attribute and decorate the class with
   `@register` from `watcher.core.registry` so the config loader can
   reconstruct it on startup.
3. Import the new module somewhere that's loaded at startup (see how
   `core/engine.py` imports `watcher.watchers.jenkins` purely for its
   registration side effect).

The scheduler, engine, and config layer only ever interact with the `Watcher`
base class — they never need to know about Jenkins (or any other) specifics.

Notifiers follow the same pattern: subclass `watcher.notifiers.base.Notifier`
and implement `notify(title, message)`, then wire it into
`watcher.notifiers.router.NotificationRouter` under the mode(s) that should
trigger it.

## Tests and linting

Unit tests cover the Jenkins, GitHub PR, and GitHub Actions run
polling/state-transition logic (HTTP calls and `gh` CLI invocations are
mocked, so no network, real Jenkins
server, or `gh` auth is required to run the tests). Linting is done
with [ruff](https://docs.astral.sh/ruff/) (style, pyflakes, isort, McCabe
complexity, and Google-style docstrings — see `pyproject.toml`):

```bash
pip install -r requirements.txt   # installs pytest + ruff (dev dependencies)
ruff check .
pytest
```

Both run automatically on every pull request via the `CI` GitHub Actions
workflow (`.github/workflows/ci.yml`), across all currently supported
Python versions (3.12–3.15).

## Known limitations / next steps

- Jenkins access is anonymous-only; no credentials/API token support yet.
- GitHub PR and GitHub Actions run watching both require the `gh` CLI to be
  installed and authenticated separately (`gh auth login`); Watcher does not
  manage GitHub credentials itself.
- GitHub Actions Run watchers track the whole run's status, not an
  individual job within a multi-job run.
- "Away" mode notifications require a reachable ntfy server (defaults to
  the public `ntfy.sh`) and the user to subscribe to the configured topic in
  the ntfy app on their phone; there's no in-app verification that the topic
  is actually being received.
- App progress watching is macOS-only, and "bar disappeared" can't tell
  completion from a cancelled job or a closed window.
- Poll interval is a single global value for all watchers (set in Settings),
  not per watcher.
- The UI is macOS-only for now; the engine and its API (`docs/api.yaml`) are
  platform-neutral, so a Windows UI could be added as another client.
