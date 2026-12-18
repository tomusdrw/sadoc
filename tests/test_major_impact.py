"""Breaking updates carry a codebase-specific assessment even when checks pass."""

import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import URLError

import pytest

from sadoc import notify, registry, sanitize, semver
from sadoc.config import Config, ModelSpec, load
from sadoc.detect import Update
from sadoc.gitops import Git
from sadoc.pipeline import Worker
from sadoc.piworker import PiError, PiPromptTimeout, TurnResult
from sadoc.report import build
from sadoc.state import State

ASSESSMENT = """### widget 1.0.0 → 2.0.0
Sources: [Migration guide](https://example.org/widget/migrate-v2).
Impact: `src/client.py:connect` uses the removed `connect_sync` API.
Migration: replace it with `connect`; integration tests must check timeout behavior.
Uncertainty: unit tests do not exercise production timeouts.
"""


def update(name="widget", current="1.0.0", latest="2.0.0"):
    return Update(
        repo="o/r",
        manifest="package.json",
        ecosystem="npm",
        name=name,
        section="dependencies",
        kind="runtime",
        current=current,
        latest=latest,
        bump_kind=semver.classify(current, latest),
        constraint=f"^{current}",
    )


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    git = Git(root)
    git._run("init", "-b", "main")
    git._run("config", "user.name", "Test")
    git._run("config", "user.email", "test@example.com")
    (root / "package.json").write_text('{"dependencies":{"widget":"^1.0.0"}}\n')
    git.commit("initial")
    monkeypatch.setattr(git, "push", Mock())
    state = State(tmp_path / "state.db")
    monkeypatch.setattr(
        "sadoc.registry.release_time", lambda *args: datetime(2026, 3, 1, tzinfo=UTC)
    )
    gh = Mock()
    gh.api.return_value = []
    gh.default_branch.return_value = "main"
    gh.open_pr.return_value = {"url": "https://github.com/o/r/pull/7"}
    worker = Worker(Config(disable_dependabot=False), gh, state)
    monkeypatch.setattr(worker, "prepare_clone", lambda *a: nullcontext(git))
    monkeypatch.setattr(worker, "ensure_build_setup", lambda *a: {"status": "ok"})
    worker.run_verify = Mock(return_value=(True, "all checks passed"))
    worker.watch_ci = Mock(return_value="pass")
    worker.may_auto_merge = Mock(return_value=(False, "requires review"))

    class Session:
        report = ASSESSMENT
        pr_note = "Updated widget to the requested version."
        updates = [update()]
        assessment_edit = False
        events = []
        prompts = {}

        def __init__(self, **kwargs):
            self.allow_network = kwargs["allow_network"]
            self.model = kwargs["model"]
            self.transcript = []
            self.prompts["http_idle_timeout_s"] = kwargs["http_idle_timeout_s"]

        def start(self):
            pass

        def prompt(self, text, **kwargs):
            if "## Breaking updates to assess" in text:
                self.events.append("impact")
                self.transcript.append({"phase": "impact", "effort": self.model.reasoning_effort})
                self.prompts["impact"] = text
                self.prompts["impact_options"] = kwargs
                assert not git.changed_files()
                if isinstance(self.report, Exception):
                    raise self.report
                if self.assessment_edit:
                    (root / "unexpected.txt").write_text("not an assessment")
                return TurnResult(text=self.report, settled=True)
            if "## Updates to apply" in text:
                assert not kwargs.get("read_only")
                self.events.append("bump")
                self.transcript.append({"phase": "bump", "effort": self.model.reasoning_effort})
                self.prompts["bump_options"] = kwargs
                (root / "package.json").write_text(
                    json.dumps({"dependencies": {u.name: f"^{u.latest}" for u in self.updates}})
                    + "\n"
                )
                return TurnResult(text="NOTES: Updated widget.", settled=True)
            if "## Failure output" in text:
                self.events.append("migrate")
                self.transcript.append({"phase": "migrate", "effort": self.model.reasoning_effort})
                self.prompts["migrate"] = text
                return TurnResult(text="NOTES: Replaced connect_sync with connect.", settled=True)
            self.events.append("prnote")
            self.prompts["prnote"] = text
            self.prompts["prnote_options"] = kwargs
            return TurnResult(text=self.pr_note, settled=True)

        def diagnostics(self):
            return "{}"

        def close(self):
            pass

    monkeypatch.setattr("sadoc.pipeline.PiSession", Session)

    def run(tier, updates):
        Session.updates = updates
        (root / "package.json").write_text(
            json.dumps({"dependencies": {u.name: f"^{u.current}" for u in updates}}) + "\n"
        )
        if git.changed_files():
            git.commit("set baseline versions")
        return worker.process_repo("o", "r", tier, updates)

    yield SimpleNamespace(worker=worker, git=git, gh=gh, session=Session, state=state, run=run)
    state.close()


@pytest.mark.parametrize(
    "tier,current,latest",
    [
        ("B", "1.0.0", "2.0.0"),
        ("C", "1.0.0", "2.0.0"),
        ("B", "0.1.0", "0.2.0"),
    ],
)
def test_breaking_updates_are_assessed_before_bump_and_published(project, tier, current, latest):
    result = project.run(tier, [update(current=current, latest=latest)])

    assert result.status == "pr_opened", result.detail
    assert project.session.events == ["impact", "bump", "prnote"]
    assert project.session.prompts["impact_options"] == {
        "read_only": True,
        "timeout": 7200,
        "idle_timeout": 600,
    }
    body = project.gh.open_pr.call_args.args[3]
    assert ASSESSMENT.strip() in body
    assert "| Package | From | To | Released (UTC) | Release age |" in body
    assert f"| `widget` | {current} | {latest} | 2026-03-01 |" in body
    assert "before changes" in body.lower()
    assert ASSESSMENT.strip() in project.state.pr_details("o/r", 7)["agent_notes"]
    assert current in project.session.prompts["impact"]
    assert latest in project.session.prompts["impact"]


@pytest.mark.parametrize("network, available", [(True, True), (True, False), (False, False)])
def test_docker_action_release_notes_reach_read_only_assessment(
    project, monkeypatch, network, available
):
    project.worker.cfg.allow_network = network
    action = update("docker/build-push-action", "v5", "v7")
    action.ecosystem = action.kind = "action"
    releases = [
        ("v8.0.0", "Unrelated future version"),
        ("v7.2.0", "Target-line patch"),
        ("v7.0.0", "New target runtime"),
        ("v6.1.0", "Intermediate minor release"),
        ("v6.0.0", "Intermediate breaking change"),
        ("v5.3.0", "Old major line"),
    ]
    fetch = Mock(
        return_value=json.dumps([{"tag_name": tag, "body": body} for tag, body in releases]),
        side_effect=None if available else URLError("unavailable"),
    )
    monkeypatch.setattr(registry, "_fetch", fetch)

    result = project.run("B", [action])

    assert result.status == "pr_opened", result.detail
    assert project.session.prompts["impact_options"]["read_only"]
    prompt = project.session.prompts["impact"]
    if network:
        assert fetch.call_count == 1
        url = fetch.call_args.args[0]
        assert url.startswith("https://api.github.com/repos/docker/build-push-action/releases?")
    else:
        fetch.assert_not_called()
    if available:
        assert "Intermediate breaking change" in prompt
        assert "New target runtime" in prompt
        assert "Target-line patch" in prompt
        assert "https://github.com/docker/build-push-action/releases/tag/v6.0.0" in prompt
        assert "Unrelated future version" not in prompt
        assert "Old major line" not in prompt
        assert "moving major pins" in prompt
    elif network:
        assert "Public GitHub release lookup failed" in prompt
    else:
        assert "Network access is disabled" in prompt


def test_configured_budgets_reach_update_and_note_sessions(project, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        "[timeouts]\nprompt_wall_clock = 5400\nprompt_inactivity = 900\nnote_generation = 1800\n"
    )
    project.worker.cfg.timeouts = load(path).timeouts
    result = project.run("B", [update()])

    assert result.status == "pr_opened", result.detail
    assert project.session.prompts["http_idle_timeout_s"] == 900
    assert project.session.prompts["impact_options"] == {
        "read_only": True,
        "timeout": 5400,
        "idle_timeout": 900,
    }
    assert project.session.prompts["bump_options"] == {"timeout": 5400, "idle_timeout": 900}
    assert project.session.prompts["prnote_options"] == {"timeout": 1800, "idle_timeout": 900}


def test_mixed_groups_assess_only_breaking_members(project):
    project.run("B", [update(), update("minor-lib", "1.0.0", "1.1.0")])
    assert "`widget`" in project.session.prompts["impact"]
    assert "minor-lib" not in project.session.prompts["impact"]


def test_nonbreaking_updates_skip_assessment(project):
    result = project.run("A", [update(latest="1.1.0")])
    assert result.status == "pr_opened", result.detail
    assert project.session.events == ["bump", "prnote"]
    assert "Major-version impact" not in project.gh.open_pr.call_args.args[3]


def test_effort_changes_for_migration_and_ci_repair(project, monkeypatch):
    project.worker.cfg.default_model.reasoning_effort = "medium"
    project.worker.cfg.models["migrate"] = ModelSpec(reasoning_effort=0)
    project.worker.cfg.models["fixci"] = ModelSpec(reasoning_effort="low")
    project.worker.run_verify.side_effect = [(False, "needs migration"), (True, "fixed")]
    project.worker.watch_ci.side_effect = ["fail", "pass"]
    project.worker._failing_workflow = Mock(return_value=None)
    project.worker.base_branch_is_also_failing = Mock(return_value=(False, ""))
    original_prompt = project.session.prompt

    def prompt(session, text, **kwargs):
        if "## Failure output" in text:
            assert session.model.reasoning_effort == 0
        if "## Updates to apply" in text:
            assert session.model.reasoning_effort == "medium"
        return original_prompt(session, text, **kwargs)

    def fix_ci(owner, repo, number, branch, base, updates, git, session):
        assert session.model.reasoning_effort == "low"
        return "fixed"

    monkeypatch.setattr(project.session, "prompt", prompt)
    monkeypatch.setattr(project.worker, "fix_ci", fix_ci)
    result = project.run("A", [update(latest="1.1.0")])

    assert result.status == "pr_opened", result.detail
    assert result.ci_state == "pass"
    summary = next(line for line in build(project.state).splitlines() if "Reasoning effort" in line)
    assert "reasoning_effort=0 (task migrate)" in summary
    assert "reasoning_effort=medium (task bump)" in summary
    assert "reasoning_effort=low (task fixci)" in summary
    assert json.loads(project.state.pr_details("o/r", 7)["transcript"]) == [
        {"phase": "bump", "effort": "medium"},
        {"phase": "migrate", "effort": 0},
    ]


def test_breaking_update_uses_bump_effort_for_manifest_edit(project):
    project.worker.cfg.models["bump"] = ModelSpec(reasoning_effort="low")
    project.worker.cfg.models["migrate"] = ModelSpec(reasoning_effort="medium")

    result = project.run("B", [update()])

    assert result.status == "pr_opened", result.detail
    assert json.loads(project.state.pr_details("o/r", 7)["transcript"]) == [
        {"phase": "impact", "effort": "medium"},
        {"phase": "bump", "effort": "low"},
    ]


@pytest.mark.parametrize("report", ["NONE", "The agent used sadoc to inspect the changelog."])
def test_missing_or_unsafe_assessment_is_explicit_in_pr(project, report):
    project.session.report = report
    result = project.run("B", [update()])
    assert result.status == "pr_opened", result.detail
    body = project.gh.open_pr.call_args.args[3]
    assert "assessment is unavailable" in body
    assert not sanitize.contains_leak(body)


def test_unavailable_sources_remain_visible_without_network(project):
    sent = []
    project.worker.notify = lambda alert: (sent.append(alert), "sent")[1]
    project.worker.cfg.allow_network = False
    project.session.report = "Changelog unavailable offline. Runtime compatibility is unverified."
    result = project.run("B", [update()])
    assert result.status == "pr_opened", result.detail
    body = project.gh.open_pr.call_args.args[3]
    assert "Runtime compatibility is unverified." in body
    assert "offline" not in body.lower()
    assert "disabled" in project.session.prompts["impact"]
    pr_alert = next(a for a in sent if a.kind == "ready_to_merge")
    assert pr_alert.attention is True
    assert "[Attention]" in pr_alert.subject
    assert "extra notes" in pr_alert.subject
    assert "Changelog unavailable offline." in pr_alert.text


def test_structured_impact_folds_details_and_routes_operator_notes_to_email(project):
    sent = []
    project.worker.notify = lambda alert: (sent.append(alert), "sent")[1]
    project.session.report = (
        "## Summary\n"
        "- `actions/checkout` v7 requires Node.js 24+ (runner >= v2.327.1).\n"
        "- `actions/upload-pages-artifact` v5 excludes dotfiles by default.\n\n"
        "## Details\n"
        "### actions/checkout: v4 → v7\n"
        "- **Sources**: [v7.0.0](https://github.com/actions/checkout/releases/tag/v7.0.0)\n"
        "- **Codebase impact**: `.github/workflows/pages-deploy.yml`\n\n"
        "### actions/upload-pages-artifact: v3 → v5\n"
        "- **Migration**: Add `include-hidden-files: true` if `_site` has dotfiles.\n\n"
        "## Operator notes\n"
        "- Runner version compatibility cannot be verified locally.\n"
        "- No local test infrastructure to verify Node.js 24+ behavior.\n"
    )
    result = project.run("B", [update("actions/checkout", "4", "v7")])
    assert result.status == "pr_opened", result.detail
    body = project.gh.open_pr.call_args.args[3]

    # Critical summary is immediately visible outside <details>.
    summary_pos = body.index("requires Node.js 24+")
    details_open = body.index("<details>")
    details_close = body.index("</details>")
    assert summary_pos < details_open < details_close
    assert "<summary>Package-by-package impact details</summary>" in body
    assert "### actions/checkout: v4 → v7" in body[details_open:details_close]
    assert "include-hidden-files: true" in body[details_open:details_close]

    # Operator notes stay out of the public PR and go to the email instead.
    assert "Operator notes" not in body
    assert "No local test infrastructure" not in body
    assert "cannot be verified locally" not in body

    pr_alert = next(a for a in sent if a.kind == "ready_to_merge")
    assert pr_alert.attention is True
    assert "[Attention]" in pr_alert.subject
    assert "extra notes" in pr_alert.subject
    assert "No local test infrastructure" in pr_alert.text
    assert "Runner version compatibility cannot be verified locally." in pr_alert.text


def test_long_pr283_style_impact_hoists_summary_folds_packages_and_strips_internals(project):
    sent = []
    project.worker.notify = lambda alert: (sent.append(alert), "sent")[1]
    project.session.report = (
        "# Breaking Dependency Update Assessment\n\n"
        "### actions/checkout: v4 → v7\n"
        "**Migration**\n"
        "- Update pin to `actions/checkout@v7`.\n\n"
        "**Validation gaps**\n"
        "- Runner version compatibility cannot be verified without access to GitHub Actions environment configuration\n"
        "- No local test infrastructure to verify Node.js 24+ behavior\n\n"
        "---\n\n"
        "### actions/deploy-pages: v4 → v5\n"
        "**Migration**\n"
        "- Update pin to `actions/deploy-pages@v5`.\n\n"
        "## Summary\n\n"
        "All updates require Node.js 24+ and runner >= v2.327.1.\n"
    )
    result = project.run("B", [update("actions/checkout", "4", "v7")])
    assert result.status == "pr_opened", result.detail
    body = project.gh.open_pr.call_args.args[3]

    assert "# Breaking Dependency Update Assessment" not in body
    assert body.index("All updates require Node.js 24+") < body.index("<details>")
    assert (
        "### actions/checkout: v4 → v7" in body[body.index("<details>") : body.index("</details>")]
    )
    assert "Validation gaps" not in body
    assert "No local test infrastructure" not in body

    pr_alert = next(a for a in sent if a.kind == "ready_to_merge")
    assert "[Attention]" in pr_alert.subject
    assert "No local test infrastructure" in pr_alert.text
    assert "GitHub Actions environment configuration" in pr_alert.text


def test_long_unstructured_impact_is_folded_automatically(project):
    lines = [f"- Item {i}: check migration detail for module_{i}." for i in range(1, 15)]
    project.session.report = "\n".join(lines)
    result = project.run("B", [update()])
    assert result.status == "pr_opened", result.detail
    body = project.gh.open_pr.call_args.args[3]
    assert "<details>" in body
    assert "<summary>Detailed impact assessment</summary>" in body
    assert "Item 14" in body[body.index("<details>") : body.index("</details>")]


@pytest.mark.parametrize("tier", ["A", "B"])
@pytest.mark.parametrize("outcome", ["auto_merged", "blocked", "ci_failed"])
def test_auto_merge_sends_only_the_outcome_with_private_notes(project, tier, outcome):
    worker = project.worker
    project.session.pr_note = "The client now uses the v1.1 API. Timeouts are unchanged."
    worker.cfg.auto_merge_tiers = [tier]
    worker.cfg.max_attempts = 1
    worker.ensure_build_setup = Mock(
        return_value={"status": "ok", "ci_only": "Playwright e2e suite"}
    )
    worker.notify = Mock()
    worker.may_auto_merge.return_value = (True, "ready")
    if outcome == "blocked":
        project.gh.pr_merge.side_effect = RuntimeError("Approval required")
    if outcome == "ci_failed":
        project.gh.pr_checks.return_value = [{"bucket": "fail"}]
        worker.watch_ci.return_value = "fail"
        worker.base_branch_is_also_failing = Mock(return_value=(False, ""))

    result = project.run(tier, [update(latest="1.1.0")])

    assert result.status == "pr_opened", result.detail
    worker.notify.assert_called_once()
    alert = worker.notify.call_args.args[0]
    assert alert.kind == outcome
    assert result.pr_url in alert.text
    assert "Playwright e2e suite" in alert.text
    assert "Playwright e2e suite" not in project.gh.open_pr.call_args.args[3]
    assert alert.attention == (outcome != "auto_merged")
    if outcome == "auto_merged":
        for body in (alert.text, alert.html):
            summary = "from 1.0.0 to 1.1.0. The client now uses the v1.1 API."
            assert (
                body.index(result.pr_url) < body.index(summary) < body.index("Merged automatically")
            )
            assert "Timeouts are unchanged" not in body
            assert body.index("Merged automatically") < body.index("Playwright e2e suite")


def test_auto_merge_includes_the_full_dependency_table(project, monkeypatch):
    worker = project.worker
    worker.may_auto_merge.return_value = (True, "ready")
    worker.notify = Mock()
    published = datetime.now(UTC) - timedelta(hours=4)
    monkeypatch.setattr(
        registry, "release_time", lambda eco, name, ver: None if name == "two" else published
    )
    result = project.run("A", [update(name, latest="1.1.0") for name in ("one", "two", "three")])
    assert result.status == "pr_opened", result.detail
    alert = worker.notify.call_args.args[0]
    date = published.date().isoformat()
    header = "Package | From | To | Released (UTC) | Release age"
    assert (
        alert.text.index("3 dependencies")
        < alert.text.index(header)
        < alert.text.index("Merged automatically")
    )
    assert f"one | 1.0.0 | 1.1.0 | {date} | 🚨 <24h" in alert.text
    assert "two | 1.0.0 | 1.1.0 | Unknown" in alert.text
    assert f"three | 1.0.0 | 1.1.0 | {date} | 🚨 <24h" in alert.text
    assert (
        alert.html.index("3 dependencies")
        < alert.html.index("<thead>")
        < alert.html.index("Merged automatically")
    )
    assert alert.html.count('<th scope="col"') == 5
    assert ">three</td>" in alert.html
    assert alert.html.count("🚨 &lt;24h") == 2
    assert (
        f"| `three` | 1.0.0 | 1.1.0 | {date} | 🚨 **<24h** |"
        in project.gh.open_pr.call_args.args[3]
    )
    assert len(worker._updates_for_pr("o/r", "A", number=7)) == 3


@pytest.mark.parametrize("note,attempts", [("model made no changes", 1), ("Pushed a repair.", 2)])
def test_immediate_ci_alert_counts_only_repairs_in_this_run(project, note, attempts):
    worker = project.worker
    worker.cfg.max_attempts = 3
    project.state.record_pr("o/r", 7, ci_attempts=3)
    project.gh.pr_checks.return_value = [{"bucket": "fail"}]
    worker.watch_ci.return_value = "fail"
    worker.base_branch_is_also_failing = Mock(return_value=(False, ""))
    worker.fix_ci = Mock(return_value=note)
    worker.notify = Mock()

    result = project.run("A", [update(latest="1.1.0")])

    assert result.status == "pr_opened", result.detail
    assert project.state.open_prs()[0]["ci_attempts"] == 3 + attempts
    alert = worker.notify.call_args.args[0]
    assert f"{attempts} repair attempt" in alert.text
    assert "in this run" in alert.text
    assert ("repair limit" in alert.text) == (attempts == 2)


def test_disabled_auto_merge_requests_review_after_ci(project):
    project.worker.cfg.auto_merge_tiers = []
    project.worker.notify = Mock()
    result = project.run("A", [update(latest="1.1.0")])
    assert result.status == "pr_opened", result.detail
    project.worker.notify.assert_called_once()
    alert = project.worker.notify.call_args.args[0]
    assert alert.kind == "ready_to_merge" and alert.attention
    assert "CI is green" in alert.text


@pytest.mark.parametrize(
    "merge_state,expected_kind", [("CLEAN", "auto_merged"), ("BLOCKED", "blocked")]
)
def test_deferred_auto_merge_is_quiet_until_an_outcome(
    project, merge_state, expected_kind, monkeypatch
):
    worker = project.worker
    project.session.pr_note = "The client now uses the asynchronous API."
    backend = Mock()
    backend.send.return_value = "message-id"
    worker.notifier = notify.Notifier(backend, state=project.state, to=["operator@example.com"])
    worker.ensure_build_setup = Mock(
        return_value={"status": "ok", "ci_only": "Playwright e2e suite"}
    )
    result = worker.process_repo("o", "r", "A", [update(latest="1.1.0")], defer_ci=True)
    assert result.status == "pr_opened", result.detail
    backend.send.assert_not_called()

    # A later service pass uses the persisted PR, including its private notes.
    monkeypatch.setattr(
        registry, "release_time", lambda *args: pytest.fail("unexpected registry lookup")
    )
    worker = Worker(worker.cfg, project.gh, project.state, notifier=worker.notifier)
    row = project.state.open_prs()[0]
    worker.collect_review_comments = Mock(return_value=[])
    project.gh.pr_view.return_value = {
        "state": "OPEN",
        "headRefName": row["branch"],
        "mergeable": "MERGEABLE",
        "url": result.pr_url,
        "mergeStateStatus": merge_state,
    }
    project.gh.pr_review_threads.return_value = []
    project.gh.pr_checks.return_value = [{"bucket": "pending"}]
    worker.monitor_pr(row)
    worker.sweep_reminders(review_after_h=0, merge_after_h=0)
    backend.send.assert_not_called()

    project.gh.pr_checks.return_value = [{"bucket": "pass"}]
    worker.monitor_pr(row)
    if merge_state == "BLOCKED":
        worker.sweep_reminders(review_after_h=0, merge_after_h=0)
        worker.monitor_pr(row)
        project.gh.pr_view.return_value["mergeStateStatus"] = "CLEAN"
        worker.monitor_pr(row)
        project.gh.pr_merge.assert_called_once()
    backend.send.assert_called_once()
    message = backend.send.call_args.args[0]
    assert message.headers["X-Sadoc-Kind"] == expected_kind
    assert result.pr_url in message.text
    assert "Playwright e2e suite" in message.text
    if expected_kind == "auto_merged":
        assert (
            "This PR updates `widget` from 1.0.0 to 1.1.0. The client now uses the asynchronous API."
            in message.text
        )
        assert "<code>widget</code> from 1.0.0 to 1.1.0." in message.html
        assert "widget | 1.0.0 | 1.1.0 | 2026-03-01" in message.text
        assert ">2026-03-01</td>" in message.html


@pytest.mark.parametrize("first_green", ["monitor", "reminder"])
def test_manual_review_waits_for_current_ci_and_reminders_start_at_handoff(project, first_green):
    worker = project.worker
    backend = Mock()
    backend.send.return_value = "delivered"
    worker.notifier = notify.Notifier(backend, state=project.state, to=["operator@example.com"])
    worker.ensure_build_setup = Mock(
        return_value={"status": "ok", "ci_only": "external test suite"}
    )
    result = worker.process_repo("o", "r", "B", [update()], defer_ci=True)
    assert result.status == "pr_opened", result.detail
    backend.send.assert_not_called()

    worker = Worker(worker.cfg, project.gh, project.state, notifier=worker.notifier)
    row = project.state.open_prs()[0]
    worker.collect_review_comments = Mock(return_value=[])
    project.gh.pr_view.return_value = {
        "state": "OPEN",
        "headRefOid": "current-head",
        "mergeable": "MERGEABLE",
        "url": result.pr_url,
        "createdAt": "2020-01-01T00:00:00Z",
    }
    # Even a green PR-level result cannot replace the new commit's empty checks.
    project.gh.pr_checks.return_value = [{"bucket": "pass"}]
    for buckets in ([], ["pass", "pending"], ["pass", "unknown"], ["fail", "pending"]):
        project.gh.pr_checks_for_commit.return_value = [{"bucket": b} for b in buckets]
        worker.monitor_pr(row)
        worker.sweep_reminders()
        backend.send.assert_not_called()

    project.gh.pr_checks_for_commit.return_value = [{"bucket": "pass"}, {"bucket": "skipping"}]
    if first_green == "reminder":
        assert worker.sweep_reminders() == ["ready_to_merge"]
    worker.monitor_pr(row)
    assert worker.sweep_reminders() == []
    backend.send.assert_called_once()
    message = backend.send.call_args.args[0]
    assert message.headers["X-Sadoc-Kind"] == "ready_to_merge"
    assert result.pr_url in message.text
    assert "widget: 1.0.0 -> 2.0.0" in message.text
    assert "external test suite" in message.text
    assert "CI is green" in message.text

    project.state.conn.execute("UPDATE notifications SET ts=ts-25*3600")
    assert worker.sweep_reminders() == ["reminder_review"]
    project.gh.pr_checks_for_commit.return_value = [{"bucket": "pending"}]
    assert worker.sweep_reminders(review_after_h=0, merge_after_h=0) == []
    assert backend.send.call_count == 2


@pytest.mark.parametrize(
    "tier,branch", [("D", "fix/repo"), ("baseline-repair", "repairs/build-baseline/abc")]
)
def test_existing_repair_pr_gets_a_decision_email_only_when_green(project, tier, branch):
    worker = project.worker
    project.state.record_pr(
        "o/r", 7, tier=tier, branch=branch, state="open", url="https://github.com/o/r/pull/7"
    )
    row = project.state.open_prs()[0]
    worker.collect_review_comments = Mock(return_value=[])
    project.gh.pr_view.return_value = {"state": "OPEN", "headRefOid": "current-head"}
    worker.notify = Mock()
    project.gh.pr_checks_for_commit.return_value = [{"bucket": "pending"}]
    worker.monitor_pr(row)
    worker.notify.assert_not_called()
    project.gh.pr_checks_for_commit.return_value = [{"bucket": "pass"}]
    worker.monitor_pr(row)
    worker.notify.assert_called_once()
    alert = worker.notify.call_args.args[0]
    assert alert.kind == "ready_to_merge"
    assert "repair" in alert.subject
    assert row["url"] in alert.text


def test_bold_operator_notes_nested_summary_and_stray_details_tags_are_safe(project):
    sent = []
    project.worker.notify = lambda alert: (sent.append(alert), "sent")[1]
    project.session.report = (
        "## Summary\n"
        "- `widget` v2 removes `connect_sync`.\n\n"
        "## Details\n"
        "### widget 1.0.0 → 2.0.0\n"
        "### Summary\n"
        "Nested summary stays inside details.\n"
        "Stray tag from upstream notes: </details>\n\n"
        "**Operator notes**\n"
        "- Podman socket returned EPERM during visual verification.\n"
    )
    result = project.run("B", [update()])
    assert result.status == "pr_opened", result.detail
    body = project.gh.open_pr.call_args.args[3]

    details_open = body.index("<details>")
    details_close = body.index("</details>")
    assert "removes `connect_sync`" in body[:details_open]
    assert "Nested summary stays inside details." not in body[:details_open]
    assert "Nested summary stays inside details." in body[details_open:details_close]
    assert "&lt;/details&gt;" in body[details_open:details_close]
    assert body.count("<details>") == body.count("</details>") == 1
    assert "Podman socket" not in body

    pr_alert = next(a for a in sent if a.kind == "ready_to_merge")
    assert pr_alert.attention is True
    assert "(extra notes)" in pr_alert.subject
    assert "Podman socket returned EPERM" in pr_alert.text

    msg = project.worker.commit_message(
        "B",
        [update()],
        "Updated widget. Could not be tested locally due to a local misconfiguration.",
    )
    assert "Updated widget." in msg
    assert "misconfiguration" not in msg


@pytest.mark.parametrize("error", ["assessment failed", "pi returned an empty response"])
def test_assessment_failure_stops_before_bump_and_publication(project, error):
    project.session.report = PiError(error)
    result = project.run("B", [update()])
    assert result.status == "failed"
    assert error in result.detail
    assert project.session.events == ["impact"]
    project.gh.open_pr.assert_not_called()
    project.git.push.assert_not_called()


def test_assessment_reaches_migration_and_migration_work_reaches_summary(project):
    project.worker.run_verify.side_effect = [(False, "connect_sync is missing"), (True, "passed")]
    result = project.run("B", [update()])
    assert result.status == "pr_opened", result.detail
    assert ASSESSMENT.strip() in project.session.prompts["migrate"]
    assert "Replaced connect_sync with connect" in project.session.prompts["prnote"]


def test_assessment_cannot_smuggle_edits_into_the_update(project):
    project.session.assessment_edit = True
    result = project.run("B", [update()])
    assert result.status == "failed"
    assert "assessment modified" in result.detail
    assert "unexpected.txt" in result.detail
    assert project.session.events == ["impact"]
    project.gh.open_pr.assert_not_called()
    project.git.push.assert_not_called()


def test_markdown_whitespace_does_not_discard_the_assessment(project):
    project.session.report = (
        "### widget\n\n- **Sources**:\n"
        "  - [Migration guide](https://example.org/widget/migrate-v2)\n\n"
        "- **Codebase impact**: `src/client.py:connect` uses a removed API.\n"
    )
    result = project.run("B", [update()])
    assert result.status == "pr_opened", result.detail
    body = project.gh.open_pr.call_args.args[3]
    assert "[Migration guide](https://example.org/widget/migrate-v2)" in body
    assert "`src/client.py:connect` uses a removed API." in body
    assert "assessment is unavailable" not in body


@pytest.mark.parametrize("error, attempts", [(PiError, 1), (PiPromptTimeout, 2)])
def test_failed_migration_keeps_local_diagnostics_and_verification(
    project, monkeypatch, error, attempts
):
    project.worker.run_verify.return_value = (False, "original build failure")
    original = project.session.prompt
    sessions = []

    def prompt(self, text, **kwargs):
        if "## Failure output" in text:
            sessions.append(self)
            raise error("migration did not finish")
        return original(self, text, **kwargs)

    monkeypatch.setattr(project.session, "prompt", prompt)
    monkeypatch.setattr(
        project.session,
        "diagnostics",
        lambda self: (
            '{"tools": [{"output": "last migration output"}]}' if self in sessions else "{}"
        ),
        raising=False,
    )
    result = project.run("B", [update()])
    assert result.status == "failed"
    assert len(set(sessions)) == len(sessions) == attempts
    assert project.worker.run_verify.call_count == attempts + (error is PiPromptTimeout)
    records = project.state.conn.execute(
        "select data from events where repo='o/r' and data is not null"
    ).fetchall()
    evidence = "\n".join(r[0] for r in records)
    assert "original build failure" in evidence
    assert evidence.count("last migration output") == attempts
    project.gh.open_pr.assert_not_called()


@pytest.mark.parametrize("recovery", ["unneeded", "settled", "timed_out"])
def test_migration_timeout_recovers_existing_edits(project, monkeypatch, recovery):
    first_session = None
    closed = []
    original = project.session.prompt

    def prompt(self, text, **kwargs):
        nonlocal first_session
        if "## Failure output" in text:
            if first_session is None:
                first_session = self
                (project.git.path / "compat.py").write_text("from widget import connect\n")
                raise PiPromptTimeout("pi prompt timed out")
            assert self is not first_session
            assert first_session in closed
            assert "documentation check failed" in text
            assert "original type error" not in text
            assert kwargs["timeout"] == 7200
            assert kwargs["idle_timeout"] == 600
            if recovery == "timed_out":
                (project.git.path / "docs.txt").write_text("Updated widget documentation\n")
                raise PiPromptTimeout("recovery timed out")
        return original(self, text, **kwargs)

    monkeypatch.setattr(project.session, "prompt", prompt)
    monkeypatch.setattr(project.session, "close", lambda self: closed.append(self))
    verification = [(False, "original type error")]
    if recovery != "unneeded":
        verification.append((False, "documentation check failed"))
    project.worker.run_verify.side_effect = [*verification, (True, "passed")]

    result = project.run("B", [update()])
    assert result.status == "pr_opened", result.detail
    assert "compat.py" in result.changes
    assert project.git._run("show", "HEAD:compat.py").strip() == "from widget import connect"
    assert project.session.events.count("migrate") == (recovery == "settled")
    assert len(closed) == (3 if recovery == "timed_out" else 2)
    if recovery == "timed_out":
        assert project.git._run("show", "HEAD:docs.txt").strip() == "Updated widget documentation"


def test_leak_check_includes_new_migration_files(project):
    (project.git.path / "compat.py").write_text('ORIGIN = "generated by the agent"\n')

    result = project.worker._check_for_leaks(project.git, project.git.changed_files())

    assert result["blocking"]


@pytest.mark.parametrize("failure", ["diagnostics", "persistence"])
def test_diagnostic_failure_does_not_replace_original_error(project, monkeypatch, failure):
    project.session.report = PiError("original prompt failure")
    if failure == "diagnostics":

        def diagnostics(self):
            raise RuntimeError("diagnostics unavailable")

        monkeypatch.setattr(project.session, "diagnostics", diagnostics)
    else:
        log = project.state.log

        def failing_log(message, **kwargs):
            if message == "pipeline session failed":
                raise RuntimeError("database temporarily locked")
            return log(message, **kwargs)

        monkeypatch.setattr(project.state, "log", failing_log)

    result = project.run("B", [update()])
    assert result.status == "failed"
    assert result.detail == "PiError: original prompt failure"


NPM_NODE_FAILURE = """exit 1
npm error code EBADENGINE
npm error engine Not compatible with your version of node/npm: jsdom@31.0.1
npm error notsup Required: {"node":"^22.22.2 || ^24.15.0 || >=26.0.0"}
npm error notsup Actual:   {"npm":"10.9.2","node":"v22.14.0"}
"""


@pytest.mark.parametrize("recovered", [True, False])
def test_node_engine_failure_attempts_recipe_recovery_before_migration(project, recovered):
    worker = project.worker
    project.state.record_setup("o/r", "npm test", setup_command="npm ci")
    worker.run_verify.return_value = (False, NPM_NODE_FAILURE)
    if recovered:
        worker.run_verify.side_effect = [(False, NPM_NODE_FAILURE), (True, "passed")]
    recovery = Mock(return_value=recovered)
    worker._recover_node_recipe = recovery

    result = project.run("B", [update()])

    recovery.assert_called_once()
    assert "migrate" not in project.session.events
    if recovered:
        assert result.status == "pr_opened"
        assert worker.run_verify.call_count == 2
    else:
        assert result.status == "failed"
        assert "jsdom@31.0.1" in result.detail
        assert "22.22.2" in result.detail
        assert "22.14.0" in result.detail
        assert project.state.setup("o/r")["status"] == "stale"


def test_npm_engine_error_with_two_requirements_does_not_select_node(project):
    failure = NPM_NODE_FAILURE.replace(
        '"node":"^22.22.2 || ^24.15.0 || >=26.0.0"', '"node":">=20","npm":">=100"'
    )
    project.state.record_setup("o/r", "npm test", setup_command="npm ci")
    project.worker.run_verify.return_value = (False, failure)

    result = project.run("B", [update()])

    assert result.status == "failed"
    assert "npm >=100 (actual 10.9.2)" in result.detail
    assert "Node >=20 (actual 22.14.0)" in result.detail
    assert project.worker.run_verify.call_count == 1
    assert "migrate" not in project.session.events
