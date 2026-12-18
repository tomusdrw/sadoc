"""Configuration loading, state persistence and the notification layer."""

from __future__ import annotations

import textwrap
from contextlib import closing

import pytest

from sadoc import alerts, notify
from sadoc import config as config_mod
from sadoc import state as state_mod


def write_config(tmp_path, body: str):
    path = tmp_path / "config.toml"
    path.write_text(textwrap.dedent(body))
    return path


def test_config_defaults(tmp_path):
    cfg = config_mod.load(tmp_path / "missing.toml")
    assert cfg.owner == ""
    assert cfg.notify["enabled"] is False
    assert cfg.auto_merge_tiers == ["A"]


@pytest.mark.parametrize("port", ["587.5", "true", '"5_87"', '"587.5"', "65536", "0"])
def test_invalid_smtp_port(port):
    with pytest.raises(config_mod.ConfigError, match=r"notify\.smtp_port"):
        config_mod.parse(f"[notify]\nsmtp_port = {port}")


@pytest.mark.parametrize("port", ["587", '"587"'])
def test_smtp_port_preserves_supported_forms(port):
    cfg = config_mod.parse(f"[notify]\nbackend = 'smtp'\nsmtp_port = {port}")
    assert notify.build_backend(cfg.notify).port == 587


def test_config_reads_sections(tmp_path):
    path = write_config(
        tmp_path,
        """
        owner = "someone"

        [scope]
        skip_forks = false
        exclude = ["a", "b"]

        [merge]
        auto_merge_tier = ["A", "B"]

        [notify]
        enabled = true
        backend = "smtp"
        smtp_host = "smtp.example.com"

        [models.migrate]
        model = "big-model"
        base_url = "http://localhost:9000/v1"
        """,
    )
    cfg = config_mod.load(path)
    assert cfg.owner == "someone"
    assert cfg.skip_forks is False
    assert cfg.exclude == ["a", "b"]
    assert cfg.auto_merge_tiers == ["A", "B"]
    assert cfg.notify["enabled"] is True
    assert cfg.notify["backend"] == "smtp"
    assert cfg.model_for("migrate").model == "big-model"
    assert cfg.model_for("bump").model == cfg.base_model.model


@pytest.mark.parametrize(
    ("value", "expected"),
    [("0", 0), ("0.99", 0.99), ('"none"', "none"), ('"low"', "low"), ('"max"', "max")],
)
@pytest.mark.parametrize("section", ["model", "models.fixci"])
def test_reasoning_effort_values(tmp_path, section, value, expected):
    cfg = config_mod.load(write_config(tmp_path, f"[{section}]\nreasoning_effort = {value}"))
    assert cfg.model_for("fixci").reasoning_effort == expected


@pytest.mark.parametrize("section", ["model", "models.prepare"])
@pytest.mark.parametrize("value", ["true", "1", "-0.1", "nan", "inf", '"off"', "[]"])
def test_invalid_reasoning_effort_names_the_setting(tmp_path, section, value):
    path = write_config(tmp_path, f"[{section}]\nreasoning_effort = {value}")
    with pytest.raises(config_mod.ConfigError, match=rf"\[{section}\] reasoning_effort"):
        config_mod.load(path)


def test_reasoning_effort_inherits_and_overrides_by_task(tmp_path):
    cfg = config_mod.load(write_config(tmp_path, "[models.bump]"))
    assert cfg.model_for("bump").reasoning_effort is None
    assert cfg.model_for("fixci").reasoning_effort is None

    cfg = config_mod.load(
        write_config(
            tmp_path,
            """
            [model]
            reasoning_effort = "medium"

            [models.bump]
            model = "bump-model"

            [models.fixci]
            reasoning_effort = 0
            """,
        )
    )
    assert cfg.model_for("bump").model == "bump-model"
    assert cfg.model_for("bump").reasoning_effort == "medium"
    assert cfg.model_for("fixci").reasoning_effort == 0
    assert cfg.model_for("review").reasoning_effort == "medium"


def test_effort_only_override_keeps_the_default_endpoint(tmp_path):
    cfg = config_mod.load(
        write_config(
            tmp_path,
            """
            [model]
            provider = "lan"
            model = "inkling-2-mini"
            base_url = "http://localhost:8094/v1"

            [models.fixci]
            reasoning_effort = "low"
            """,
        )
    )
    model = cfg.model_for("fixci")
    assert (model.provider, model.model, model.base_url) == (
        "lan",
        "inkling-2-mini",
        "http://localhost:8094/v1",
    )
    assert model.reasoning_effort == "low"


def test_state_records_and_queries(tmp_path):
    st = state_mod.State(tmp_path / "state.db")
    try:
        st.upsert_repo("owner", "repo", default_branch="main", is_fork=0)
        st.set_scope("owner", "repo", True, "in scope")
        assert [r["name"] for r in st.scoped_repos()] == ["repo"]

        st.record_dep(
            "owner/repo",
            {
                "manifest": "package.json",
                "ecosystem": "npm",
                "name": "react",
                "section": "dependencies",
                "kind": "runtime",
                "current": "1.0.0",
                "latest": "2.0.0",
                "bump_kind": "major",
                "constraint": "^1.0.0",
                "action": "manifest",
                "installed": None,
            },
        )
        deps = st.outdated_deps("owner/repo")
        assert len(deps) == 1
        assert deps[0]["bump_kind"] == "major"
    finally:
        st.close()


def test_state_deduplicates_notifications(tmp_path):
    st = state_mod.State(tmp_path / "state.db")
    try:
        assert st.notification_delivered_at("k") is None
        st.record_notification("k", "owner/repo", 1, "pr_opened", "subject", "id")
        assert st.notification_delivered_at("k") is not None
    finally:
        st.close()


def test_state_tracks_processed_comments(tmp_path):
    st = state_mod.State(tmp_path / "state.db")
    try:
        st.mark_comment_processed("owner/repo", 1, "42", "done")
        assert "42" in st.known_comment_ids("owner/repo", 1)
    finally:
        st.close()


def test_console_backend_prints(capsys):
    backend = notify.ConsoleBackend()
    backend.send(notify.Message(subject="s", text="t", to=["a@b.c"]))
    out = capsys.readouterr().out
    assert "Subject: s" in out


def test_resend_backend_requires_a_key(monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    try:
        notify.build_backend({"backend": "resend"})
    except notify.NotifyError as exc:
        assert "RESEND_API_KEY" in str(exc)
    else:
        raise AssertionError("expected a NotifyError")


def test_resend_backend_builds_the_right_payload(monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    backend = notify.build_backend(
        {"backend": "resend", "from": "bot@example.com", "to": ["you@example.com"]}
    )
    assert isinstance(backend, notify.ResendBackend)
    assert backend.api_key == "re_test"
    assert backend.from_addr == "bot@example.com"


def test_notifier_deduplicates(tmp_path):
    st = state_mod.State(tmp_path / "state.db")
    try:
        n = notify.Notifier(notify.ConsoleBackend(), state=st, to=["a@b.c"])
        alert = alerts.ready_to_merge("owner/repo", 1, "http://x", "A", titles=["a: 1 -> 2"])
        assert n.send(alert) == "sent"
        assert n.send(alert) == "duplicate"
    finally:
        st.close()


def test_monitor_and_reminder_cannot_deliver_the_same_handoff_concurrently(tmp_path):
    from unittest.mock import Mock

    path = tmp_path / "state.db"
    with closing(state_mod.State(path)) as first, closing(state_mod.State(path)) as second:
        backend = Mock()
        alert = alerts.ready_to_merge("o/r", 1, "https://github.com/o/r/pull/1", "B")
        monitor = notify.Notifier(backend, state=first)
        reminder = notify.Notifier(backend, state=second)

        def during_delivery(message):
            assert reminder.send(alert) == "duplicate"
            return "message-id"

        backend.send.side_effect = during_delivery
        assert monitor.send(alert) == "sent"
        assert reminder.send(alert) == "duplicate"
        backend.send.assert_called_once()


@pytest.mark.parametrize("model_fails", [False, True])
def test_failure_email_analysis_is_best_effort(tmp_path, monkeypatch, model_fails):
    from unittest.mock import Mock

    from sadoc.pipeline import Worker
    from sadoc.piworker import PiError, TurnResult

    backend = Mock()
    backend.send.return_value = "message-id"
    session = Mock()
    if model_fails:
        session.prompt.side_effect = PiError("timed out")
    else:
        session.prompt.return_value = TurnResult(
            text="**Diagnosis**\nUse Python 3.15.", settled=True
        )
    start_session = Mock(return_value=session)
    monkeypatch.setattr("sadoc.pipeline.PiSession", start_session)

    with closing(state_mod.State(tmp_path / "state.db")) as state:
        notifier = notify.Notifier(backend, state=state, dry_run=True)
        worker = Worker(config_mod.Config(), Mock(), state, notifier=notifier)
        alert = alerts.failure("owner/repo", "local verification", "expected Python 3.15")
        assert worker.notify(alerts.failure("owner/dry-run", "pipeline", "failure")) == "dry-run"
        start_session.assert_not_called()

        notifier.dry_run = False
        assert worker.notify(alert) == "sent"
        message = backend.send.call_args.args[0]
        assert "expected Python 3.15" in message.text
        assert ("Use Python 3.15." in message.text) is (not model_fails)
        assert ("Use Python 3.15." in message.html) is (not model_fails)
        assert session.prompt.call_args.kwargs["report_only"] is True
        session.close.assert_called_once()
        assert worker.notify(alert) == "duplicate"
        start_session.assert_called_once()


def test_failure_email_omits_tool_preamble_skips_llm_outage_and_truncates_cleanly(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock

    from sadoc.pipeline import Worker
    from sadoc.piworker import TurnResult

    backend = Mock()
    backend.send.return_value = "message-id"
    session = Mock()
    start_session = Mock(return_value=session)
    monkeypatch.setattr("sadoc.pipeline.PiSession", start_session)

    with closing(state_mod.State(tmp_path / "state.db")) as state:
        notifier = notify.Notifier(backend, state=state, to=["a@b.c"])
        worker = Worker(config_mod.Config(), Mock(), state, notifier=notifier)

        # Tool-intent preamble is rejected instead of pasted into the email.
        session.prompt.return_value = TurnResult(
            text="I'll inspect the repository first to understand the context.", settled=True
        )
        alert1 = alerts.failure("owner/repo1", "toolchain build discovery", "podman failed")
        assert worker.notify(alert1) == "sent"
        msg1 = backend.send.call_args.args[0]
        assert "inspect the repository" not in msg1.text
        assert "podman failed" in msg1.text

        # Explicit skip_analysis (e.g. escalated model-server outage) skips _analyze_failure.
        start_session.reset_mock()
        alert2 = alerts.failure(
            "owner/repo2", "build discovery", "server is shutting down", skip_analysis=True
        )
        assert worker.notify(alert2) == "sent"
        start_session.assert_not_called()

        # Ordinary build failures whose logs mention ECONNREFUSED or 503 still get analyzed.
        session.prompt.return_value = TurnResult(
            text="**Diagnosis**\nPostgres was not reachable.\n**Suggested next step**\nStart the DB.",
            settled=True,
        )
        alert_build = alerts.failure(
            "owner/repo-pg", "local verification", "connect ECONNREFUSED 127.0.0.1:5432"
        )
        assert worker.notify(alert_build) == "sent"
        start_session.assert_called_once()
        assert "Postgres was not reachable." in backend.send.call_args.args[0].text

        # Overlong diagnosis and raw details truncate cleanly on word boundaries.
        long_diagnosis = (
            "**Diagnosis**\n" + ("word " * 800) + "\n**Suggested next step**\nFix the host."
        )
        session.prompt.return_value = TurnResult(text=long_diagnosis, settled=True)
        long_detail = "BEGIN_SUMMARY " + ("alpha beta gamma " * 200) + "END_TAIL_MARKER"
        alert3 = alerts.failure("owner/repo3", "build discovery", long_detail)
        assert worker.notify(alert3) == "sent"
        msg3 = backend.send.call_args.args[0]
        assert "BEGIN_SUMMARY" in msg3.text
        assert "… [truncated] …" in msg3.text
        assert "END_TAIL_MARKER" in msg3.text
        assert msg3.text.find("word…") != -1 or "…" in msg3.text


def test_alert_body_has_no_internal_detail():
    """The published note must not name the tooling."""
    alert = alerts.ready_to_merge("owner/repo", 1, "http://x", "B", titles=["a: 1 -> 2"])
    assert "model" not in alert.text.lower()
    assert "agent" not in alert.text.lower()
    assert "sadoc" not in alert.text.lower()
    assert alert.dedupe_key


def test_update_summary_uses_one_impact_sentence_after_the_versions():
    updates = [{"name": "widget", "current": "1.0", "latest": "1.1"}]
    note = "Bumps widget from 1.0 to `1.1`. The client now requires Node.js 22.1 or later."
    assert alerts.update_summary(updates, note) == (
        "This PR updates `widget` from 1.0 to 1.1. The client now requires Node.js 22.1 or later."
    )


def test_update_summary_groups_repeated_targets_and_keeps_private_notes_separate():
    updates = [
        {"name": name, "manifest": manifest, "latest": "2.0"}
        for name, manifest in [
            ("one", "package.json"),
            ("one", "app/package.json"),
            ("two", "package.json"),
            ("three", "package.json"),
        ]
    ]
    assert alerts.update_summary(updates, "Could not be tested locally.") == (
        "This PR updates 3 dependencies, including `one` to 2.0 and `two` to 2.0. "
        "It changes version requirements across 2 files."
    )


def test_update_summary_counts_packages_and_groups_distinct_version_changes():
    updates = [
        {"name": "widget", "manifest": manifest, "current": current, "latest": "1.2"}
        for manifest, current in [
            ("package.json", "1.0"),
            ("app/package.json", "1.1"),
            ("web/package.json", "1.0"),
        ]
    ]
    assert alerts.update_summary(updates, "") == (
        "This PR updates `widget` from 1.0 and 1.1 to 1.2. "
        "It changes version requirements across 3 files."
    )
    updates.extend([{"name": "other", "latest": "3"}, {"name": "third", "latest": "4"}])
    assert alerts.update_summary(updates, "").startswith(
        "This PR updates 3 dependencies, including `widget` from 1.0 and 1.1 to 1.2 and `other` to 3."
    )


def test_update_summary_distinguishes_multiple_destinations_for_one_package():
    updates = [
        {"name": "widget", "current": "1.0", "latest": "1.1"},
        {"name": "widget", "current": "2.0", "latest": "2.1"},
    ]
    assert alerts.update_summary(updates, "").startswith(
        "This PR updates `widget` (1.0 → 1.1, 2.0 → 2.1)."
    )


@pytest.mark.parametrize(
    "note",
    [
        "Bumps `widget` from 1.0 to `1.1` (patch). The client retries on timeout.",
        "Updates widget to 1.1 in the web app. The client retries on timeout.",
    ],
)
def test_update_summary_skips_repeated_versions_with_trailing_details(note):
    updates = [{"name": "widget", "current": "1.0", "latest": "1.1"}]
    assert alerts.update_summary(updates, note) == (
        "This PR updates `widget` from 1.0 to 1.1. The client retries on timeout."
    )


@pytest.mark.parametrize(
    "impact",
    [
        "The widget client now limits TLS to 1.2.",
        "The client upgrades other-widget from 1.0 to 1.2.",
        "The client moves widget from 1.0 to 1.20.",
    ],
)
def test_update_summary_keeps_distinct_impact_even_when_versions_look_similar(impact):
    updates = [{"name": "widget", "current": "1.0", "latest": "1.2"}]
    assert (
        alerts.update_summary(updates, impact)
        == f"This PR updates `widget` from 1.0 to 1.2. {impact}"
    )


def test_update_summary_distinguishes_lockfile_refreshes_from_manifest_edits():
    target = {"name": "widget", "latest": "2.0", "manifest": "package.json"}
    assert alerts.update_summary([target], "") == (
        "This PR updates `widget` to 2.0. It changes the version requirements in `package.json`."
    )
    target["action"] = "lockfile"
    assert alerts.update_summary([target], "") == (
        "This PR updates `widget` to 2.0. "
        "It refreshes the lockfile without changing the declared version ranges."
    )


def test_manual_merge_is_recorded_without_a_merge_notification(tmp_path):
    from unittest.mock import Mock

    from sadoc.pipeline import Worker

    gh = Mock()
    gh.pr_view.return_value = {"state": "MERGED"}
    with closing(state_mod.State(tmp_path / "state.db")) as state:
        state.record_pr("o/r", 1, branch="deps/update")
        worker = Worker(config_mod.Config(), gh, state)
        worker.notify = Mock()
        worker.nudge_release = Mock()

        worker.monitor_pr(state.open_prs()[0])

        row = state.conn.execute("SELECT state FROM prs WHERE repo='o/r' AND number=1").fetchone()
        assert row["state"] == "merged"
        worker.notify.assert_not_called()
        worker.nudge_release.assert_called_once_with("o", "r")


def test_email_subjects_distinguish_informative_from_attention_required():
    from sadoc import email_template as et

    informative = [
        alerts.auto_merged("o/r", 1, "http://x", "A"),
        alerts.review_received("o/r", 1, "http://x", "alice", "thanks", addressed=True),
        alerts.unsupported_ecosystem("o/r", ["Gradle"], ["build.gradle"]),
        alerts.nightly_summary(["o/r"], 1, 1, []),
    ]
    for alert in informative:
        assert alert.attention is False, alert.subject
        assert "[Attention]" not in alert.subject
        assert alert.headers["X-Sadoc-Attention"] == "false"

    attention = [
        alerts.ready_to_merge(
            "o/r",
            1,
            "http://x",
            "A",
            titles=["a: 1 -> 2"],
            operator_notes=["Playwright tests could not run locally due to misconfiguration."],
        ),
        alerts.ready_to_merge("o/r", 2, "http://x", "B", titles=["a: 1 -> 2"]),
        alerts.ready_to_merge("o/r", 3, "http://x", "C", titles=["a: 1 -> 2"]),
        alerts.ready_to_merge(
            "o/r", 4, "http://x", "A", titles=["node: 20 -> 22"], is_toolchain=True
        ),
        alerts.ready_to_merge("o/r", 1, "http://x", "A", titles=["a: 1 -> 2"]),
        alerts.ci_failed("o/r", 1, "http://x", "A", "tests failed"),
        alerts.review_received("o/r", 1, "http://x", "alice", "please split", addressed=False),
        alerts.ready_to_merge("o/r", 1, "http://x", "B"),
        alerts.reminder_review("o/r", 1, "http://x", "B", 24),
        alerts.reminder_merge("o/r", 1, "http://x", "B", 48),
        alerts.blocked("o/r", "cannot resolve conflict"),
        alerts.failure("o/r", "local verification", "boom"),
        alerts.ready_to_merge("o/r", 1, "http://x", "D", notes="fixed lint"),
        alerts.release_due("o/r", "1.2.0", "1.1.0", ["pypi"], "ready"),
        alerts.nightly_summary(["o/r"], 1, 0, ["o/r"]),
    ]
    for alert in attention:
        assert alert.attention is True, alert.subject
        assert alert.subject.startswith("[Sadoc] [Attention] "), alert.subject
        assert alert.headers["X-Sadoc-Attention"] == "true"

    # Extra notes are clearly highlighted in both subject and body, and visually styled.
    extra_alert = attention[0]
    assert "(extra notes)" in extra_alert.subject
    assert "Extra notes (kept out of the PR)" in extra_alert.text
    assert "could not run locally" in extra_alert.text
    assert et.WARN in extra_alert.html
    assert et.OK in informative[0].html
    assert et.DANGER in attention[2].html

    # Attention tag can be customized via [persona].
    from sadoc import persona as persona_mod

    custom = persona_mod.load({"subject_prefix": "[Deps]", "attention_tag": "[Action]"})
    assert custom.subject("routine", attention=False) == "[Deps] routine"
    assert custom.subject("needs look", attention=True) == "[Deps] [Action] needs look"


def test_notify_accepts_a_logger_with_the_standard_signature():
    """The worker calls log(message, repo=..., level=..., data=...)."""
    from sadoc.pipeline import Worker

    calls = []

    def log(message, repo=None, level="info", data=None):
        calls.append((message, repo, level))

    worker = Worker.__new__(Worker)
    worker.log = log
    worker.notifier = notify.Notifier(notify.ConsoleBackend(), state=None, to=["a@b.c"])
    status = worker.notify(alerts.ready_to_merge("owner/repo", 1, "http://x", "A", titles=[]))
    assert status == "sent"
    assert calls and calls[0][1] == "owner/repo"


def test_notify_survives_a_broken_logger():
    """A logging failure must never abort the pipeline."""
    from sadoc.pipeline import Worker

    def broken_log(*args, **kwargs):
        raise RuntimeError("logger exploded")

    worker = Worker.__new__(Worker)
    worker.log = broken_log
    worker.notifier = notify.Notifier(notify.ConsoleBackend(), state=None, to=["a@b.c"])
    assert (
        worker.notify(alerts.ready_to_merge("owner/repo", 1, "http://x", "A", titles=[])) == "sent"
    )


def test_notify_survives_a_logger_with_the_wrong_signature():
    from sadoc.pipeline import Worker

    worker = Worker.__new__(Worker)
    worker.log = lambda message: None  # no keyword arguments at all
    worker.notifier = notify.Notifier(notify.ConsoleBackend(), state=None, to=["a@b.c"])
    assert (
        worker.notify(alerts.ready_to_merge("owner/repo", 1, "http://x", "A", titles=[])) == "sent"
    )


def test_notify_returns_failed_when_the_backend_fails():
    from sadoc.pipeline import Worker

    class BrokenBackend(notify.Backend):
        def send(self, message):
            raise notify.NotifyError("nope")

    worker = Worker.__new__(Worker)
    worker.log = lambda *a, **k: None
    worker.notifier = notify.Notifier(BrokenBackend(), state=None, to=["a@b.c"])
    assert (
        worker.notify(alerts.ready_to_merge("owner/repo", 1, "http://x", "A", titles=[]))
        == "failed"
    )


class _FakeGh:
    """A gh stand-in that records what the pipeline asked it."""

    def __init__(self, checks):
        self.checks = checks

    def pr_checks(self, owner, repo, number):
        return self.checks


def test_failed_job_ids_parses_both_link_shapes():
    from sadoc.gh import Gh

    gh = Gh.__new__(Gh)
    gh.pr_checks = lambda o, r, n: [
        {"bucket": "fail", "link": "https://github.com/o/r/actions/runs/1/job/222"},
        {"bucket": "fail", "link": "https://github.com/o/r/actions/runs/1/jobs/333"},
        {"bucket": "pass", "link": "https://github.com/o/r/actions/runs/1/job/444"},
    ]
    assert gh.failed_job_ids("o", "r", 1) == ["222", "333"]


def test_commit_ci_includes_external_statuses_and_paginated_check_runs():
    from unittest.mock import Mock

    from sadoc.gh import Gh

    gh = Gh.__new__(Gh)
    gh.run = Mock(
        side_effect=[
            '{"name":"pytest","conclusion":"success"}\n{"name":"lint","conclusion":"timed_out"}',
            '{"context":"external-ci","state":"pending"}',
        ]
    )
    checks = gh.pr_checks_for_commit("o", "r", "current-head")
    assert [(c["name"], c["bucket"]) for c in checks] == [
        ("pytest", "pass"),
        ("lint", "fail"),
        ("external-ci", "pending"),
    ]
    assert [c.args[1] for c in gh.run.call_args_list] == [
        "repos/o/r/commits/current-head/check-runs?per_page=100",
        "repos/o/r/commits/current-head/status?per_page=100",
    ]
    assert all("--paginate" in c.args for c in gh.run.call_args_list)


def test_pr_merge_uses_a_strategy_flag():
    """`gh pr merge` takes -s/--squash, not --merge-method."""
    from sadoc.gh import Gh

    recorded = {}

    class _Gh(Gh):
        def run(self, *args, **kwargs):
            recorded["args"] = args
            return ""

    gh = _Gh()
    gh.pr_merge("o", "r", 1)
    assert "--squash" in recorded["args"]
    assert "--merge-method" not in recorded["args"]


def test_a_dry_run_does_not_send_mail(tmp_path):
    """A test run must not email anyone."""
    from sadoc.notify import Notifier

    sent = []

    class RecordingBackend(notify.Backend):
        def send(self, message):
            sent.append(message)
            return "sent"

    state = state_mod.State(tmp_path / "state.db")
    try:
        notifier = Notifier(RecordingBackend(), state=state, dry_run=True, to=["a@b.c"])
        alert = alerts.ready_to_merge("owner/repo", 1, "http://x", "A", titles=[])
        assert notifier.send(alert) == "dry-run"
        assert sent == []
        # The alert is still recorded, so a later real run can send it.
        assert state.notification_delivered_at(alert.dedupe_key) is None
        notifier.dry_run = False
        assert notifier.send(alert) == "sent"
        assert len(sent) == 1
    finally:
        state.close()


def test_a_dead_model_endpoint_is_detected():
    """A model that is not running must be noticed before any work starts."""
    from sadoc.cli import _model_reachable

    assert _model_reachable("http://127.0.0.1:9/v1") is False


def test_failure_incidents_track_repeat_observations_and_recovery(tmp_path):
    with closing(state_mod.State(tmp_path / "state.db")) as state:
        notifier = notify.Notifier(notify.ConsoleBackend(), state=state)

        def blocked(detail, version):
            return alerts.failure("o/r", "build discovery", detail, incident=f"postgres:{version}")

        assert notifier.send(blocked("database missing", 17)) == "sent"
        assert notifier.send(blocked("database startup refused again", 17)) == "duplicate"
        assert notifier.send(blocked("different required version", 18)) == "sent"
        rows = state.conn.execute(
            "SELECT occurrences,last_seen,first_seen FROM failure_incidents ORDER BY occurrences,key LIMIT 3"
        ).fetchall()
        assert [row[0] for row in rows] == [1, 2]
        assert all(row[1] >= row[2] for row in rows)
        state.resolve_incidents("o/r", "build discovery")
        assert notifier.send(blocked("database missing", 17)) == "sent"


def test_failed_incident_delivery_remains_retryable_after_restart(tmp_path):
    from unittest.mock import Mock

    path = tmp_path / "state.db"
    backend = Mock()
    backend.send.side_effect = [notify.NotifyError("unavailable"), "sent"]
    alert = alerts.failure("o/r", "advisory lookup", "HTTP 502", incident="npm:widget@1:502")
    with closing(state_mod.State(path)) as state:
        assert notify.Notifier(backend, state=state).send(alert) == "failed"
    with closing(state_mod.State(path)) as state:
        assert notify.Notifier(backend, state=state).send(alert) == "sent"
        assert notify.Notifier(backend, state=state).send(alert) == "duplicate"
