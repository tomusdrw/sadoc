"""CI email diagnosis runs at delivery time and survives missing evidence."""

import json
import subprocess
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from sadoc import alerts, notify
from sadoc.config import Config, ModelSpec
from sadoc.gh import Gh
from sadoc.pipeline import Worker
from sadoc.piworker import PiError, TurnResult
from sadoc.state import State


@pytest.fixture
def worker(tmp_path):
    state = State(tmp_path / "state.db")
    state.record_pr("o/r", 7, branch="deps/update", tier="A")
    gh = Gh.__new__(Gh)
    gh.pr_view = Mock(
        return_value={
            "state": "OPEN",
            "headRefOid": "current",
            "url": "https://github.com/o/r/pull/7",
        }
    )
    gh.pr_checks_for_commit = Mock(
        return_value=[
            {
                "bucket": "pass",
                "name": "lint",
                "link": "https://github.com/o/r/actions/runs/10/job/1",
            },
            {
                "bucket": "fail",
                "name": "pytest",
                "link": "https://github.com/o/r/actions/runs/12/job/2",
            },
            {
                "bucket": "cancel",
                "name": "build",
                "link": "https://github.com/o/r/actions/runs/12/job/3",
            },
        ]
    )
    gh.run_logs_failed = Mock(
        return_value="\x1b[31mImportError: widget\x1b[0m\napi_key=secret-value"
    )
    gh.job_logs = Mock(return_value="")
    cfg = Config(max_attempts=1, models={"diagnose": ModelSpec(model="diagnostic-model")})
    worker = Worker(cfg, gh, state, notifier=notify.Notifier(Mock(), state=state))
    worker.notifier.backend.send.return_value = "msg"
    worker._pi_session = Mock()
    worker._pi_session.return_value.prompt.return_value = TurnResult(
        settled=True,
        text="**Diagnosis**\nImport failed.\n**Why CI is still red**\nNo patch.\n**Suggested next step**\nCheck the import.",
    )
    yield worker
    state.close()


def test_reminder_uses_head_logs_and_last_repair_once(worker):
    worker.state.bump_ci_attempts("o/r", 7, "No changes. CAUSE: Missing module")
    worker.notifier.dry_run = True
    assert worker.sweep_reminders() == []
    worker.gh.run_logs_failed.assert_not_called()
    worker._pi_session.assert_not_called()
    worker.notifier.dry_run = False
    assert worker.sweep_reminders() == ["ci_failed"]
    assert worker.sweep_reminders() == []
    worker.gh.run_logs_failed.assert_called_once()
    assert worker.gh.run_logs_failed.call_args.args == ("o", "r", "12")
    worker._pi_session.assert_called_once()
    assert worker._pi_session.call_args.kwargs["model"].model == "diagnostic-model"
    assert worker._pi_session.call_args.kwargs["allow_network"] is False
    call = worker._pi_session.return_value.prompt.call_args
    assert call.kwargs["report_only"] is True
    prompt = call.args[0]
    assert "Why CI is still red" in prompt
    payload = json.loads(prompt.split("\n\n")[-1])
    assert payload["pull_request"] == 7
    assert "Missing module" in prompt and "ImportError: widget" in prompt
    assert "secret-value" not in prompt and "u001b" not in prompt
    message = worker.notifier.backend.send.call_args.args[0]
    for body in (message.text, message.html):
        assert "pytest" in body and "build" in body and "lint" not in body
        assert "Import failed." in body and "Check the import." in body
        assert "secret-value" not in body and "Missing module" not in body
        assert body.index("https://github.com/o/r/pull/7") < body.index("Import failed.")


def test_email_diagnosis_is_independent_of_repository_rules(worker, tmp_path):
    rules = tmp_path / "rules.md"
    rules.write_text("Prywatna reguła zadania.", encoding="utf-8")
    worker.cfg.rules_file = str(rules)
    alert = alerts.failure("o/r", "local verification", "ImportError: widget")
    assert worker.notify(alert) == "sent"
    prompt = worker._pi_session.return_value.prompt.call_args.args[0]
    assert "ImportError: widget" in prompt
    assert "Prywatna reguła zadania." not in prompt
    assert "# Reguły agentów (globalne)" not in prompt


def test_ci_alert_survives_log_and_model_outage(worker):
    worker.gh.run_logs_failed.side_effect = TimeoutError()
    worker._pi_session.return_value.prompt.side_effect = PiError("offline")
    alert = alerts.ci_failed("o/r", 7, "https://github.com/o/r/pull/7", "A", "Base branch failed.")
    assert worker.notify(alert) == "sent"
    worker._pi_session.return_value.prompt.assert_called_once()
    message = worker.notifier.backend.send.call_args.args[0]
    for body in (message.text, message.html):
        assert "pytest" in body and "Base branch failed." in body
        assert "offline" not in body


def test_log_timeouts_allow_repair_to_try_the_next_job(worker):
    gh = Gh.__new__(Gh)
    gh._invoke = Mock(
        side_effect=[
            subprocess.TimeoutExpired("gh run view", 120),
            subprocess.TimeoutExpired("gh api", 120),
            subprocess.CompletedProcess(["gh"], 0, stdout="missing dependency"),
        ]
    )
    checks = worker.gh.pr_checks_for_commit.return_value
    worker.gh = gh
    assert worker.failed_ci_logs("o", "r", 7, checks=checks) == "--- job 3 ---\nmissing dependency"


def test_baseline_monitor_includes_previous_repair_report(worker):
    worker.state.record_pr(
        "o/r", 7, branch="repairs/build-baseline/main", ci_repair_note="Runner unavailable"
    )
    worker.monitor_pr(worker.state.open_prs()[0])
    prompt = worker._pi_session.return_value.prompt.call_args.args[0]
    assert "Last repair report: Runner unavailable" in prompt


def test_ci_alert_without_repair_uses_job_fallback(worker):
    worker.state.record_pr("o/r", 7, branch="repairs/build-baseline/main")
    worker.gh.run_logs_failed.return_value = ""
    worker.gh.job_logs.side_effect = ["x" * 20000 + "fatal: missing tool", ""]
    assert worker.sweep_reminders() == ["ci_failed"]
    prompt = worker._pi_session.return_value.prompt.call_args.args[0]
    assert "fatal: missing tool" in prompt and "x" * 12001 not in prompt
    assert "Baseline repairs wait for human review" in prompt


@pytest.mark.parametrize("base_broken", [False, True])
def test_monitor_preserves_repair_blocker_for_later_reminder(worker, tmp_path, base_broken):
    worker.gh.default_branch = Mock(return_value="main")
    worker.gh.pr_review_comments = Mock(return_value=[])
    worker.gh.pr_issue_comments = Mock(return_value=[])
    worker._failing_workflow = Mock(return_value="CI")
    worker.base_branch_is_also_failing = Mock(return_value=(base_broken, "integration"))
    git = Mock(path=tmp_path)
    git.changed_files.return_value = []
    worker.prepare_clone = Mock(return_value=nullcontext(git))
    worker.watch_ci = Mock(return_value="fail")
    worker._pi_session.return_value.prompt.return_value = TurnResult(
        settled=True, text="FIXED: no\nCAUSE: Missing runner dependency\nNOTES: api_key=private"
    )
    worker.monitor_pr(worker.state.open_prs()[0])
    git.push.assert_not_called()
    if base_broken:
        worker._pi_session.assert_called_once()
        worker.prepare_clone.assert_not_called()
        assert worker.sweep_reminders() == []
    else:
        assert worker.sweep_reminders() == ["ci_failed"]
    prompt = worker._pi_session.return_value.prompt.call_args.args[0]
    if base_broken:
        assert "base branch is also failing (integration)" in prompt
        assert "skipped CI repair" in prompt
    else:
        assert "model made no changes" in prompt and "Missing runner dependency" in prompt
        assert "private" not in prompt
        assert "1 repair attempt on this pull request" in prompt and "repair limit" in prompt
