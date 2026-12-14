"""Tests for Systems Manager Run Command watching."""

from unittest.mock import patch

import pytest

from watcher.core.base import Status
from watcher.core.engine import Engine
from watcher.watchers.aws_run_command import AwsRunCommandWatcher, _status

COMMAND_ID = "21e5775e-ca07-401b-af94-d81c87c9d6bb"
URL = (
    "https://442493194935-luekjqk2.us-west-2.console.aws.amazon.com/"
    f"systems-manager/run-command/{COMMAND_ID}?region=us-west-2"
)


def invocation(status):
    """Make an invocation response."""
    return {"Status": status, "StatusDetails": status}


def test_url_detection_and_persistence(tmp_path, monkeypatch):
    """The engine detects, opens, saves, and restores a Run Command URL."""
    monkeypatch.setattr("watcher.core.scheduler.Scheduler.poll_once_async", lambda self, force=False: None)
    path = tmp_path / "config.json"
    engine = Engine(config_path=path, check_updates=False, deliver_notifications=False)
    item = engine.add_watcher(URL)
    assert item["type"] == "aws_run_command"
    assert item["url"] == URL
    restored = Engine(config_path=path, check_updates=False, deliver_notifications=False)
    watcher = restored.watchers[item["id"]]
    assert watcher.region == "us-west-2" and watcher.command_id == COMMAND_ID
    assert watcher.display_url == URL
    assert not AwsRunCommandWatcher.matches_url(URL.replace("console.aws.amazon.com", "example.com"))
    assert not AwsRunCommandWatcher.matches_url(URL.replace(COMMAND_ID, "not-a-command"))


def test_running_and_pending_targets_are_counted():
    """Active invocations keep a command building, even after a target fails."""
    command = {"Status": "InProgress", "TargetCount": 4}
    status, detail = _status(command, [
        invocation("In Progress"), invocation("Pending"), invocation("Success"), invocation("Failed"),
    ])
    assert status == Status.BUILDING
    assert detail == "1 in progress, 1 pending, 1 succeeded, 1 failed / 4 targets"


@pytest.mark.parametrize(
    "failed_status",
    ["Failed", "Delivery Timed Out", "Execution Timed Out", "Undeliverable", "Invalid Platform",
     "Access Denied", "Terminated", "Cancelled"],
)
def test_any_failed_target_overrides_aggregate_success(failed_status):
    """AWS aggregate success cannot hide failed or undeliverable targets."""
    status, detail = _status(
        {"Status": "Success", "TargetCount": 2}, [invocation("Success"), invocation(failed_status)]
    )
    assert status == Status.FAILURE
    assert "1 failed" in detail


def test_missing_or_unknown_targets_do_not_report_success():
    """Wait for missing results and do not treat unknown target states as success."""
    command = {"Status": "Success", "TargetCount": 2}
    assert _status(command, [invocation("Success")])[0] == Status.BUILDING
    assert _status(command, [invocation("Success"), invocation("FutureStatus")])[0] == Status.UNKNOWN
    assert _status({"Status": "Success", "TargetCount": 0}, [])[0] == Status.FAILURE
    assert _status({"Status": "Failed", "TargetCount": 0}, [])[0] == Status.FAILURE


def test_profiles_polling_acknowledgment_and_errors():
    """Retry profiles, poll both APIs, notify on completion, and persist acknowledgments."""
    watcher = AwsRunCommandWatcher(URL, profile="bad")
    response = {"Status": "InProgress", "TargetCount": 2}
    targets = [invocation("InProgress"), invocation("Pending")]

    def run(args, profile, region):
        assert region == "us-west-2"
        if profile == "bad":
            raise RuntimeError("AccessDenied")
        if args[1] == "list-commands":
            return {"Commands": [response]}
        return {"CommandInvocations": targets}

    with patch("watcher.watchers.aws_run_command.list_profiles", return_value=["bad", "good"]), patch(
        "watcher.watchers.aws_run_command.run_aws", side_effect=run
    ):
        result = watcher.check()
        assert result.status == Status.BUILDING and result.config_changed
        assert watcher.profile == "good"
        response["Status"] = "Success"
        targets[:] = [invocation("Success"), invocation("Failed")]
        result = watcher.check()
        assert result.status == Status.FAILURE and result.newly_actionable and result.unacknowledged
        assert not watcher.check().newly_actionable
        watcher.acknowledge()
        restored = AwsRunCommandWatcher.from_config(watcher.to_config())
        assert not restored.check().unacknowledged
        restored = AwsRunCommandWatcher.from_config(watcher.to_config())
        restored.forget_acknowledgment()
        assert restored.check().newly_actionable

    with patch("watcher.watchers.aws_run_command.list_profiles", return_value=[]), patch(
        "watcher.watchers.aws_run_command.run_aws", side_effect=RuntimeError("AccessDenied")
    ):
        assert watcher.check().status == Status.ERROR


def test_invocation_read_failure_does_not_report_success():
    """A profile must be able to read both command and invocations."""
    watcher = AwsRunCommandWatcher(URL)

    def run(args, profile, region):
        if args[1] == "list-commands":
            return {"Commands": [{"Status": "Success", "TargetCount": 1}]}
        raise RuntimeError("invocations denied")

    with patch("watcher.watchers.aws_run_command.list_profiles", return_value=[]), patch(
        "watcher.watchers.aws_run_command.run_aws", side_effect=run
    ):
        result = watcher.check()
    assert result.status == Status.ERROR
    assert "invocations denied" in result.detail


def test_invalid_response_is_an_error():
    """Malformed AWS output is surfaced rather than becoming a false success."""
    watcher = AwsRunCommandWatcher(URL)
    with patch("watcher.watchers.aws_run_command.list_profiles", return_value=[]), patch(
        "watcher.watchers.aws_run_command.run_aws", return_value={}
    ):
        result = watcher.check()
    assert result.status == Status.ERROR
    assert "Invalid list-commands response" in result.detail
