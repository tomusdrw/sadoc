"""Pushing a branch whose deterministic name already exists on the remote.

`deps/<package>-<version>` is regenerated every run, so a branch of the same
name can already exist on the remote: an earlier run that pushed and died
before opening the PR, or a PR that was closed unmerged. The pipeline must
skip what a PR already covers and never fail the night over a leftover
branch it is not allowed to overwrite.
"""

import json
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from sadoc import semver
from sadoc.config import Config
from sadoc.detect import Update
from sadoc.gh import GhError
from sadoc.gitops import Git, GitError
from sadoc.pipeline import PrGroup, Worker
from sadoc.piworker import TurnResult
from sadoc.state import State

BRANCH = "deps/widget-1.1.0"
REJECTED = (
    f"git push --set-upstream origin {BRANCH} failed: To https://github.com/o/r.git\n"
    f" ! [rejected]        {BRANCH} -> {BRANCH} (fetch first)\n"
    "error: failed to push some refs to 'https://github.com/o/r.git'"
)


def test_sadoc_push_skips_checkout_pre_push_hook(tmp_path):
    remote = Git(tmp_path)
    remote._run("init", "--bare", "remote.git")
    remote = Git(tmp_path / "remote.git")

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git = Git(checkout)
    git._run("init", "-b", "main")
    git._run("config", "user.name", "Test")
    git._run("config", "user.email", "test@example.com")
    git._run("commit", "--allow-empty", "-m", "initial")
    git._run("remote", "add", "origin", remote.path.as_uri())
    git._run("config", "core.hooksPath", ".githooks")
    hook = checkout / ".githooks" / "pre-push"
    hook.parent.mkdir()
    hook.write_text("#!/bin/sh\necho 'unexpected pre-push hook' >&2\nexit 1\n")
    hook.chmod(0o755)

    git.push("main")

    assert remote.commit_sha("refs/heads/main") == git.commit_sha()


def test_git_error_keeps_the_fatal_diagnostic_after_verbose_output(tmp_path):
    git = Git(tmp_path)
    git._run("init")
    git._run(
        "config",
        "alias.fail",
        "!printf '\\033[0mnotice%.0s' $(seq 300) >&2; "
        "printf '\\n\\033]8;;file:///path\\033\\\\build.sh\\033]8;;\\033\\\\: "
        "\\033[31mwasm-pvm: command not found\\033[0m\\n' >&2; exit 127",
    )

    with pytest.raises(GitError) as error:
        git._run("fail")

    assert "exit 127" in str(error.value)
    assert str(error.value).endswith("build.sh: wasm-pvm: command not found")
    assert "\x1b" not in str(error.value)


def update(name="widget", current="1.0.0", latest="1.1.0"):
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
    monkeypatch.setattr(git, "has_remote_branch", Mock(return_value=False))
    state = State(tmp_path / "state.db")
    monkeypatch.setattr(
        "sadoc.registry.release_time", lambda *args: datetime(2026, 3, 1, tzinfo=UTC)
    )
    gh = Mock()
    gh.api.return_value = []
    gh.default_branch.return_value = "main"
    gh.pr_list.return_value = []
    gh.open_pr.return_value = {"url": "https://github.com/o/r/pull/7"}
    worker = Worker(Config(disable_dependabot=False), gh, state)
    monkeypatch.setattr(worker, "prepare_clone", lambda *a: nullcontext(git))
    monkeypatch.setattr(worker, "ensure_build_setup", lambda *a: {"status": "ok"})
    worker.run_verify = Mock(return_value=(True, "all checks passed"))
    worker.watch_ci = Mock(return_value="pass")
    worker.may_auto_merge = Mock(return_value=(False, "requires review"))

    class Session:
        events: list[str] = []
        transcript: list = []

        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

        def prompt(self, text, **kwargs):
            if "## Updates to apply" in text:
                self.events.append("bump")
                (root / "package.json").write_text(
                    json.dumps({"dependencies": {"widget": "^1.1.0"}}) + "\n"
                )
                return TurnResult(text="NOTES: Updated widget.", settled=True)
            self.events.append("prnote")
            return TurnResult(text="Updated widget to the requested version.", settled=True)

        def diagnostics(self):
            return "{}"

        def close(self):
            pass

    monkeypatch.setattr("sadoc.pipeline.PiSession", Session)

    def run():
        Session.events = []
        group = PrGroup(tier="B", updates=[update()])
        result = worker.process_repo("o", "r", "B", group.updates, group=group)
        return result

    yield SimpleNamespace(worker=worker, git=git, gh=gh, session=Session, state=state, run=run)
    state.close()


def test_existing_deps_pr_matches_generated_branch_names(project):
    """The repo-level dedup must recognise the branch names sadoc generates."""
    project.gh.pr_list.return_value = [
        {"headRefName": "feature/x", "number": 1},
        {"headRefName": BRANCH, "number": 2},
    ]
    pr = project.worker.existing_deps_pr("o", "r")
    assert pr is not None and pr["number"] == 2

    project.gh.pr_list.return_value = [{"headRefName": "feature/x", "number": 3}]
    assert project.worker.existing_deps_pr("o", "r") is None


def test_skips_when_pr_already_open_for_the_branch(project):
    project.gh.pr_list.return_value = [{"headRefName": BRANCH, "number": 7}]
    result = project.run()
    assert result.status == "skipped"
    assert "7" in result.detail
    assert project.session.events == []  # no model work was spent
    project.git.push.assert_not_called()


def test_skips_when_a_pr_appeared_by_push_time(project):
    """The early check can race a PR into existence; the push must not fight it."""
    project.git.push.side_effect = GitError(REJECTED)
    project.gh.pr_list.side_effect = [[], [{"headRefName": BRANCH, "number": 9}]]
    result = project.run()
    assert result.status == "skipped"
    assert "9" in result.detail
    project.gh.open_pr.assert_not_called()
    project.git.has_remote_branch.assert_not_called()


def test_orphan_branch_falls_back_to_the_next_free_name(project):
    """A rejected push with no PR is a leftover branch; push under a free name."""
    project.git.push.side_effect = [GitError(REJECTED), ""]
    result = project.run()
    assert result.status == "pr_opened"
    assert project.git.push.call_args_list == [call(BRANCH), call(f"{BRANCH}-2")]
    assert project.gh.open_pr.call_args[0][4] == f"{BRANCH}-2"
    branches = [row["branch"] for row in project.state.open_prs()]
    assert branches == [f"{BRANCH}-2"]


def test_all_alternative_names_taken_fails_cleanly(project):
    project.git.push.side_effect = GitError(REJECTED)
    project.git.has_remote_branch.return_value = True
    result = project.run()
    assert result.status == "failed"
    assert "GitError" in result.detail
    project.gh.open_pr.assert_not_called()


def test_a_push_failure_that_is_not_a_rejection_is_not_retried(project):
    project.git.push.side_effect = GitError(
        "git push --set-upstream origin deps/widget-1.1.0 failed: could not read from remote repository"
    )
    result = project.run()
    assert result.status == "failed"
    project.git.has_remote_branch.assert_not_called()
    project.gh.open_pr.assert_not_called()


def test_push_failure_alert_identifies_publication_and_retains_error(project):
    project.git.push.side_effect = GitError(
        "git push failed: " + "\x1b[0minformational output\n" * 800 + "remote: permission denied"
    )
    project.worker.notify = Mock()

    result = project.run()

    assert result.status == "failed"
    assert result.detail.startswith("push failed")
    assert project.session.events == ["bump", "prnote"]
    alert = project.worker.notify.call_args.args[0]
    stage, output = alert.failure_context
    assert stage == "push"
    assert output.endswith("remote: permission denied")
    assert "\x1b" not in output
    assert "Traceback" not in alert.text


def test_pr_creation_failure_alert_identifies_publication(project):
    project.gh.open_pr.side_effect = GhError("HTTP 403: Resource not accessible")
    project.worker.notify = Mock()

    result = project.run()

    assert result.status == "failed"
    project.git.push.assert_called_once_with(BRANCH)
    alert = project.worker.notify.call_args.args[0]
    assert alert.failure_context == ("pull request creation", "HTTP 403: Resource not accessible")


def _toolchain_group(project):
    from dataclasses import asdict

    from sadoc import toolchains
    from sadoc.pipeline import group_updates

    files = {
        "package.json": '{"packageManager":"yarn@4.9.2","workspaces":["be"]}',
        "be/package.json": '{"packageManager":"yarn@4.9.2"}',
        "be/Dockerfile": "RUN yarn set version 4.9.2\n",
        "yarn.lock": "__metadata:\n  version: 8\n",
    }
    for filename, contents in files.items():
        path = project.git.path / filename
        path.parent.mkdir(exist_ok=True)
        path.write_text(contents)
    project.git.commit("pin Yarn throughout the workspace")
    [proposal], _ = toolchains.plan(files, resolve=lambda *_: "4.18.1")
    target = update("yarn", "4.9.2", "4.18.1")
    target.action = "toolchain"
    target.kind = target.ecosystem = "toolchain"
    target.toolchain_plan = {**asdict(proposal), "lockfiles": ["yarn.lock"]}
    [group] = group_updates([target])
    return group


def test_toolchain_pr_binds_all_pins_and_lockfile_to_verification(project, monkeypatch):
    group = _toolchain_group(project)
    project.worker.cfg.auto_merge_tiers = [group.tier]
    project.worker.notify = Mock()
    original_prompt = project.session.prompt

    def prompt(self, text, **kwargs):
        if "Lockfiles you may refresh" in text:
            assert "yarn@4.18.1" in (project.git.path / "be/package.json").read_text()
            (project.git.path / "yarn.lock").write_text("__metadata:\n  version: 10\n")
            return TurnResult(text="Lockfile refreshed.", settled=True)
        return original_prompt(self, text, **kwargs)

    def ensure_setup(*args):
        assert project.git._run("show", "HEAD:be/Dockerfile") == "RUN yarn set version 4.18.1\n"
        assert "version: 10" in project.git._run("show", "HEAD:yarn.lock")
        return {"status": "ok"}

    monkeypatch.setattr(project.session, "prompt", prompt)
    monkeypatch.setattr(project.worker, "ensure_build_setup", ensure_setup)
    result = project.worker.process_repo("o", "r", group.tier, group.updates, group=group)

    assert result.status == "pr_opened", result.detail
    assert set(result.changes) == group.touch
    assert "human review" in result.detail
    project.worker.notify.assert_called_once()
    alert = project.worker.notify.call_args.args[0]
    assert alert.kind == "ready_to_merge" and alert.attention
    project.gh.pr_merge.assert_not_called()
    [saved] = project.worker._updates_for_pr("o/r", group.tier, number=7)
    assert saved.latest == "4.18.1"
    assert set(saved.toolchain_plan["lockfiles"]) == {"yarn.lock"}


def test_partial_toolchain_update_never_pushes(project):
    group = _toolchain_group(project)

    def verify(*args):
        (project.git.path / "be/package.json").write_text('{"packageManager":"yarn@4.9.2"}')
        return True, "all checks passed"

    project.worker.run_verify.side_effect = verify
    result = project.worker.process_repo("o", "r", group.tier, group.updates, group=group)

    assert result.status == "failed"
    assert "incomplete yarn" in result.detail
    project.git.push.assert_not_called()
    project.gh.open_pr.assert_not_called()


@pytest.mark.parametrize(
    "side_effect",
    [
        "generated",
        "generated_with_lock",
        "recreated",
        "tracked",
        "tracked_lock",
        "staged",
        "unrelated",
    ],
)
def test_toolchain_preparation_retries_only_generated_mise_config(
    project, monkeypatch, side_effect
):
    group = _toolchain_group(project)
    original_prompt = project.session.prompt
    root = project.git.path
    config = root / "mise.toml"
    mise_lock = root / "mise.lock"
    lockfile = root / "yarn.lock"
    original_lock = lockfile.read_text()
    if side_effect in {"tracked", "tracked_lock"}:
        tracked = config if side_effect == "tracked" else mise_lock
        tracked.write_text("[env]\nTEST = 'original'\n")
        project.git.commit("add mise configuration")

    refreshes = 0

    def prompt(self, text, **kwargs):
        nonlocal refreshes
        if "Lockfiles you may refresh" not in text:
            return original_prompt(self, text, **kwargs)
        refreshes += 1
        if refreshes == 1 or side_effect == "recreated":
            config.write_text('[tools]\nnode = "22.23.3"\n')
            if side_effect in {"generated_with_lock", "tracked_lock"}:
                mise_lock.write_text('[[tools.node]]\nversion = "22.23.3"\n')
            lockfile.write_text("first refresh\n")
            if side_effect == "staged":
                project.git.stage_all()
            if side_effect == "unrelated":
                (root / "unexpected.txt").write_text("unexpected\n")
        else:
            assert not config.exists()
            assert not mise_lock.exists()
            assert lockfile.read_text() == original_lock
            assert '"yarn@4.18.1"' in (root / "package.json").read_text()
            lockfile.write_text("__metadata:\n  version: 10\n")
        return TurnResult(text="Lockfile refreshed.", settled=True)

    monkeypatch.setattr(project.session, "prompt", prompt)
    result = project.worker.process_repo("o", "r", group.tier, group.updates, group=group)

    if side_effect in {"generated", "generated_with_lock"}:
        assert result.status == "pr_opened", result.detail
        assert refreshes == 2
        assert not config.exists()
        assert not mise_lock.exists()
        assert project.git._run("show", "HEAD:yarn.lock") == "__metadata:\n  version: 10\n"
        assert set(result.changes) == group.touch
    else:
        assert result.status == "failed", result.detail
        expected = "modified the pinned index" if side_effect == "staged" else "unexpected files"
        assert expected in result.detail
        assert refreshes == (2 if side_effect == "recreated" else 1)
        project.git.push.assert_not_called()


def test_toolchain_retry_drops_rules_removed_between_sessions(project, tmp_path):
    group = _toolchain_group(project)
    rules = tmp_path / "rules.md"
    rules.write_text("Pierwsza reguła.", encoding="utf-8")
    project.worker.cfg.rules_file = str(rules)
    first, second = Mock(), Mock()

    def generate_config(*args, **kwargs):
        (project.git.path / "mise.toml").touch()
        rules.unlink()

    first.prompt.side_effect = generate_config
    project.worker._refresh_toolchain_lockfiles(
        project.git, group.updates, Mock(side_effect=[first, second]), ["yarn.lock"]
    )
    initial = first.prompt.call_args.args[0]
    retry = second.prompt.call_args.args[0]
    header, _, task = initial.partition("\n\n---\n\n")
    assert header == "# Reguły agentów (globalne)\n\nPierwsza reguła."
    assert retry.startswith(task)
    assert "# Reguły agentów (globalne)" not in retry
    assert "The previous attempt generated mise files" in retry


def test_toolchain_ci_repair_reports_discovery_failure(project, monkeypatch):
    group = _toolchain_group(project)
    worker = project.worker
    worker.watch_ci.return_value = "fail"
    project.gh.pr_checks.return_value = []
    worker.base_branch_is_also_failing = Mock(return_value=(False, ""))
    worker.failed_ci_logs = Mock(return_value="CI failed")
    worker.notify = Mock()
    note = "pi prompt timed out; idle for 600.0s"
    worker.ensure_build_setup = Mock(
        side_effect=[
            {"status": "ok"},
            {"status": "agent_failed", "notes": note},
        ]
    )

    def prompt(self, text, **kwargs):
        if "Lockfiles you may refresh" in text:
            (project.git.path / "yarn.lock").write_text("__metadata:\n  version: 10\n")
        elif "CI failed" in text:
            (project.git.path / "ci-fix.txt").write_text("Repair CI.\n")
        return TurnResult(text="Done.", settled=True)

    monkeypatch.setattr(project.session, "prompt", prompt)
    result = worker.process_repo("o", "r", group.tier, group.updates, group=group)

    assert result.status == "failed"
    assert "agent_failed" in result.detail
    assert note in result.detail
    alert = worker.notify.call_args.args[0]
    assert note in alert.failure_context[1]
    project.git.push.assert_called_once()


def test_malware_listed_during_build_blocks_publication_and_retries(project):
    advisory = [{"ghsa_id": "GHSA-1234-5678-abcd", "type": "malware"}]
    project.gh.api.side_effect = [[], advisory, advisory]
    assert project.run().status == "skipped"
    assert project.session.events == ["bump", "prnote"]
    assert project.run().status == "skipped"
    assert project.session.events == []
    project.gh.open_pr.assert_not_called()


def test_unavailable_advisory_defers_before_checkout_and_publication(project, monkeypatch):
    from sadoc.gh import GhError

    project.gh.api.side_effect = GhError("gh: Bad Gateway (HTTP 502)")
    monkeypatch.setattr("sadoc.advisories.time.sleep", lambda _: None)
    project.worker.prepare_clone = Mock(side_effect=AssertionError("unexpected checkout"))
    result = project.worker.process_repo("o", "r", "B", [update()], defer_ci=True)
    assert result.status == "deferred"
    assert result.retry_at > 0
    assert "HTTP 502" in result.detail and "retry at" in result.detail
    project.worker.prepare_clone.assert_not_called()
    project.git.push.assert_not_called()
    project.gh.open_pr.assert_not_called()


def test_partial_advisory_recovery_resolves_successful_target(project, monkeypatch):
    state = project.state
    scope = "advisory npm widget 1.1.0"
    claim = state.observe_incident("prior", "o/r", scope)
    state.finish_incident_delivery("prior", claim, True)
    project.gh.api.side_effect = [[]] + [GhError("gh: Bad Gateway (HTTP 502)")] * 3
    monkeypatch.setattr("sadoc.advisories.time.sleep", lambda _: None)
    result = project.worker.process_repo("o", "r", "B", [update(), update("other")])
    assert result.status == "deferred"
    assert state.observe_incident("prior", "o/r", scope) is not None
    project.git.push.assert_not_called()


@pytest.mark.parametrize("during_discovery", [True, False])
def test_transient_llm_outage_defers_quietly_without_failure_email(
    project, monkeypatch, during_discovery
):
    from sadoc.piworker import PiError, PiPromptTimeout, is_transient_llm_error

    assert is_transient_llm_error("server is shutting down")
    assert is_transient_llm_error(PiError("HTTP 503 Service Unavailable"))
    assert not is_transient_llm_error(PiPromptTimeout("pi prompt timed out"))

    project.worker.notify = Mock()
    if during_discovery:
        project.worker.ensure_build_setup = Mock(
            return_value={"status": "agent_failed", "notes": "server is shutting down"}
        )
    else:

        def fail_prompt(self, text, **kwargs):
            raise PiError("server is shutting down")

        monkeypatch.setattr(project.session, "prompt", fail_prompt)

    result = project.worker.process_repo("o", "r", "B", [update()], defer_ci=True)
    assert result.status == "deferred"
    assert result.retry_at > 0
    assert "model server unavailable" in result.detail
    project.worker.notify.assert_not_called()
    project.git.push.assert_not_called()

    # Second consecutive outage still defers quietly; third escalates with skip_analysis.
    second = project.worker.process_repo("o", "r", "B", [update()], defer_ci=True)
    assert second.status == "deferred"
    project.worker.notify.assert_not_called()

    third = project.worker.process_repo("o", "r", "B", [update()], defer_ci=True)
    assert third.status == "failed"
    assert "3 consecutive model-server outages" in third.detail
    project.worker.notify.assert_called_once()
    escalated_alert = project.worker.notify.call_args.args[0]
    assert escalated_alert.failure_context is None
    assert escalated_alert.incident_scope == "model server"

    # Once the model responds on a cached-setup run (even if skipped), the incident resolves.
    if not during_discovery:
        claim = project.state.observe_incident(
            escalated_alert.dedupe_key, "o/r", escalated_alert.incident_scope
        )
        project.state.finish_incident_delivery(escalated_alert.dedupe_key, claim, True)
        monkeypatch.setattr(
            project.session, "prompt", lambda self, text, **kw: TurnResult(text="ok", settled=True)
        )
        recovered = project.worker.process_repo("o", "r", "B", [update()], defer_ci=True)
        assert recovered.status == "skipped"
        assert (
            project.state.observe_incident(
                escalated_alert.dedupe_key, "o/r", escalated_alert.incident_scope
            )
            is not None
        )
