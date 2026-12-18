import json
import subprocess
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from sadoc.config import Config
from sadoc.custom_runs import _parse_json_response
from sadoc.gitops import Git
from sadoc.pipeline import Worker
from sadoc.piworker import PiIncompleteResponse, TurnResult
from sadoc.run_catalog import RunCatalog
from sadoc.state import State

ENTRY = {"owner": "example", "name": "project", "repo": "example/project"}


@pytest.fixture
def runner(tmp_path, monkeypatch):
    cfg = Config(workdir=tmp_path / "work", allow_network=False, allow_containers=True)
    state = State(tmp_path / "state.db")
    gh = Mock()
    gh.default_branch.return_value = "main"
    gh.api.return_value = []
    gh.open_pr.return_value = {"url": "https://github.com/example/project/pull/42"}
    worker = Worker(cfg, gh, state)
    remote = tmp_path / "remote"
    remote.mkdir()
    git = Git(remote)
    git._run("init", "--initial-branch=main")
    for var, value in (("NAME", "Test"), ("EMAIL", "test@example.com")):
        for role in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{role}_{var}", value)
    (remote / "README.md").write_text("Before\n")
    (remote / ".gitignore").write_text("scratch\n")
    git.commit("initial")
    clone_to = Git._clone_to
    monkeypatch.setattr(
        Git,
        "_clone_to",
        lambda self, dest, url, branch, depth: clone_to(self, dest, str(remote), branch, depth),
    )
    run = dict(
        RunCatalog(state.conn).list(ENTRY["repo"])[-1],
        mode="pr",
        enabled=True,
        allow_network=True,
        verification="Run the documented check.",
    )
    actions = {
        "edit": {"README.md": "Corrected\n", "scratch": "discard me"},
        "command": "test ! -e scratch && cat README.md",
        "options": [],
        "prompts": [],
    }

    @contextmanager
    def session(**opts):
        actions["options"].append(opts)
        cwd = Path(opts["cwd"])

        def prompt(*args, **kwargs):
            actions["prompts"].append(args[0])
            if kwargs.get("report_only"):
                return TurnResult(
                    text=json.dumps(
                        actions.get("verdict", {"status": "passed", "evidence": "Corrected"})
                    )
                )
            for name, value in actions["edit"].items():
                (cwd / name).write_text(value)
            return TurnResult(
                text=json.dumps(
                    {
                        "report": "Corrected the instructions. Operator record 73.",
                        "summary": "Corrects the documented installation command.",
                        "verify": actions["command"],
                    }
                )
            )

        def bash(command, **kwargs):
            if "response" in actions:
                return actions["response"]
            proc = subprocess.run(["bash", "-c", command], cwd=cwd, capture_output=True, text=True)
            return {
                "success": True,
                "data": {"exitCode": proc.returncode, "output": proc.stdout + proc.stderr},
            }

        yield Mock(prompt=prompt, bash=bash)

    monkeypatch.setattr(worker, "_pi_session", session)
    yield worker, run, git, actions
    state.close()


def execute(runner, cycle="2026-12-06", **kwargs):
    from sadoc import custom_runs

    worker, run, _, _ = runner
    return custom_runs.execute(worker, ENTRY, run, cycle, **kwargs)


@pytest.mark.parametrize(
    "wrapper",
    [
        "{}",
        "```json\n{}\n```",
        "```\n{}\n```",
        "Checked {{files}}.\n```json\n{}\n```\nAll done.",
        "My findings: {} End of report. {{extra}}",
    ],
)
def test_parse_wrapped_report(wrapper):
    report = {"report": 'Contains a "}" and {', "verify": None, "metadata": {"count": 2}}
    assert _parse_json_response(wrapper.format(json.dumps(report))) == report


@pytest.mark.parametrize("text", ["  \n", "No report available", 'Here: {"report":'])
def test_unparseable_reply_has_a_clear_error(text):
    with pytest.raises(ValueError, match="parseable JSON"):
        _parse_json_response(text)


def test_agent_rules_apply_to_custom_tasks_and_verification(runner, tmp_path):
    worker, _, _, actions = runner
    rules = tmp_path / "rules.md"
    rules.write_text("Reguła {{TASK}}.", encoding="utf-8")
    worker.cfg.rules_file = str(rules)
    result = execute(runner)
    assert result["verification_status"] == "passed"
    assert len(actions["prompts"]) == 2
    for prompt in actions["prompts"]:
        assert prompt.startswith("# Reguły agentów (globalne)\n\nReguła {{TASK}}.\n\n---\n\n")


def test_empty_turns_retry_in_place_and_fenced_replies_publish(runner, monkeypatch):
    worker, _, _, actions = runner
    prompt = worker._prompt
    stages = []

    def wrapped(session, message, **options):
        stage = options["stage"]
        stages.append(stage)
        if stages.count(stage) == 1:
            if stage == "custom":
                raise PiIncompleteResponse("pi returned an empty response, stop reason: length")
            return TurnResult(text="  \n")
        turn = prompt(session, message, **options)
        return TurnResult(text=f"Done.\n```json\n{turn.text}\n```\nEnd.")

    monkeypatch.setattr(worker, "_prompt", wrapped)
    result = execute(runner)
    assert result["status"] == "pr_opened", result
    assert result["verification_status"] == "passed"
    assert stages == ["custom", "custom", "verify", "verify"]
    assert len(actions["options"]) == 2


@pytest.mark.parametrize(
    "text, attempts, error",
    [
        ("  ", 2, "empty response"),
        ("no braces", 1, "parseable JSON"),
        ('```json\n[{"report":"ok","verify":null}]\n```', 1, "complete report"),
        ('{"report":"ok"}', 1, "complete report"),
        ('{"report":" ","verify":null}', 1, "complete report"),
        ('{"report":42,"verify":null}', 1, "complete report"),
    ],
)
def test_invalid_reports_fail_without_repeating_completed_turns(
    runner, monkeypatch, text, attempts, error
):
    worker, _, _, _ = runner
    prompt = Mock(return_value=TurnResult(text=text))
    monkeypatch.setattr(worker, "_prompt", prompt)
    result = execute(runner)
    assert result["status"] == "failed"
    assert error in result["detail"]
    assert prompt.call_count == attempts
    worker.gh.open_pr.assert_not_called()


def test_credentials_outside_report_are_still_rejected(runner, monkeypatch):
    worker, _, _, _ = runner
    secret = "sample-value-only-for-testing"
    monkeypatch.setenv("GH_TOKEN", secret)
    reply = secret + '\n```json\n{"report":"ok","verify":null}\n```'
    monkeypatch.setattr(worker, "_prompt", Mock(return_value=TurnResult(text=reply)))
    result = execute(runner)
    assert result["status"] == "failed"
    assert "credentials" in result["detail"]
    assert secret not in json.dumps(result)


def test_exhausted_retry_scrubs_diagnostic(runner, monkeypatch):
    worker, _, _, _ = runner
    secret = "sample-value-only-for-testing"
    monkeypatch.setenv("GH_TOKEN", secret)
    prompt = Mock(side_effect=PiIncompleteResponse(secret + "x" * 5000))
    monkeypatch.setattr(worker, "_prompt", prompt)
    result = execute(runner)
    assert prompt.call_count == 2
    assert result["status"] == "failed"
    assert result["detail"] == "Run failed. The diagnostic contained credentials."


def test_publishes_only_verified_snapshot_and_records_observed_evidence(runner):
    worker, run, git, actions = runner
    actions["command"] += " && echo temporary > check-output"
    result = execute(runner)
    assert result["status"] == "pr_opened", result
    assert result["verification_status"] == "passed"
    assert "Corrected" in result["verification_evidence"]
    branch = worker.gh.open_pr.call_args.args[4]
    assert git._run("show", branch + ":README.md") == "Corrected\n"
    assert git._run("ls-tree", "--name-only", branch).splitlines() == [".gitignore", "README.md"]
    saved = RunCatalog(worker.state.conn).list(ENTRY["repo"])[-1]["result"]
    assert saved["pr_url"].endswith("/42")
    assert execute(runner)["status"] == "skipped"
    assert all(not opts["allow_network"] for opts in actions["options"])


@pytest.mark.parametrize(
    "response",
    [
        {"success": True, "data": {"exitCode": 1, "output": "check failed"}},
        {"success": True, "data": {"output": "looks fine"}},
        {"success": True, "data": {"exitCode": 0, "cancelled": True}},
        {"success": False, "error": "connection lost"},
    ],
)
def test_failed_or_inconclusive_replay_withholds_publication(runner, response):
    worker, _, git, actions = runner
    actions["response"] = response
    result = execute(runner)
    assert result["status"] == "failed"
    assert result["verification_status"] != "passed"
    assert git._run("branch", "--format=%(refname:short)").strip() == "main"
    worker.gh.open_pr.assert_not_called()


@pytest.mark.parametrize(
    "verification,prompt",
    [
        ("Test the instructions", "Check the docs"),
        ("", "Task\nFix inaccurate docs.\n## Verification\nRun the client."),
        ("", "Etap\n<!-- verification -->\nUruchom aplikację."),
    ],
)
def test_missing_requested_check_is_recorded(runner, verification, prompt):
    worker, run, _, actions = runner
    run.update(verification=verification, prompt=prompt)
    actions["command"] = None
    result = execute(runner)
    assert result["status"] == "failed"
    assert result["verification_status"] == "inconclusive"
    worker.gh.open_pr.assert_not_called()


@pytest.mark.parametrize("mode,edit", [("report", {"README.md": "proposal"}), ("pr", {})])
def test_report_and_empty_changes_do_not_consume_publication_budget(runner, mode, edit):
    worker, run, _, actions = runner
    run.update(mode=mode, verification="")
    actions.update(edit=edit, command=None)
    budget = Mock()
    assert execute(runner, before_publish=budget)["status"] == "report"
    budget.assert_not_called()
    worker.gh.open_pr.assert_not_called()


def test_retry_recovers_pushed_branch_and_recognizes_open_pr_after_rename(runner):
    worker, run, git, actions = runner
    worker.gh.open_pr.side_effect = RuntimeError("interrupted")
    assert execute(runner)["status"] == "failed"
    branch = worker.gh.open_pr.call_args.args[4]
    pushed = git.commit_sha(branch)
    worker.gh.open_pr.side_effect = None
    run["name"] = "Review docs"
    assert execute(runner, "2026-12-07")["status"] == "pr_opened"
    assert worker.gh.open_pr.call_args.args[4] == branch
    assert git.commit_sha(branch) == pushed
    worker.gh.api.return_value = [
        {
            "head": {"ref": branch, "repo": {"full_name": ENTRY["repo"]}},
            "html_url": worker.gh.open_pr.return_value["url"],
        }
    ]
    actions["edit"] = {"README.md": "changed again"}
    assert execute(runner, "2026-12-08")["status"] == "skipped"
    assert worker.gh.open_pr.call_count == 2


@pytest.mark.parametrize(
    "edit",
    [
        {"requirements.txt": "foo==2.0\n"},
        {"package-lock.json": "{}"},
        {".node-version": "22.0.0"},
        {"README.md": "generated by the agent\n"},
    ],
)
def test_private_detail_and_unselected_dependency_updates_block_push(runner, edit):
    worker, _, git, actions = runner
    actions["edit"] = edit
    assert execute(runner)["status"] == "failed"
    assert git._run("branch", "--format=%(refname:short)").strip() == "main"
    worker.gh.open_pr.assert_not_called()


def test_dry_run_does_not_consume_normal_cycle(runner):
    worker, _, _, _ = runner
    worker.cfg.dry_run = True
    assert execute(runner)["status"] == "report"
    with closing(State(worker.state.path)) as reopened:
        catalog = RunCatalog(reopened.conn)
        assert not list(
            catalog.for_cycle(ENTRY["repo"], "2026-12-06", key=runner[1]["id"], dry_run=True)
        )
    assert execute(runner)["status"] == "skipped"
    worker.gh.open_pr.assert_not_called()
    worker.cfg.dry_run = False
    assert execute(runner)["status"] == "pr_opened"


@pytest.mark.parametrize(
    "verdict",
    [
        {"status": "inconclusive", "evidence": "Corrected"},
        {"status": "passed", "evidence": "50 checks passed"},
        {"status": "passed", "evidence": "exit 0"},
        {"status": "passed", "evidence": ""},
    ],
)
def test_verification_requires_a_verdict_grounded_in_actual_replay(runner, verdict):
    worker, _, _, actions = runner
    actions["verdict"] = verdict
    result = execute(runner)
    assert result["status"] == "failed"
    assert result["verification_status"] == "inconclusive"
    assert "Corrected" in result["verification_evidence"]
    worker.gh.open_pr.assert_not_called()


def test_secret_in_diff_withholds_publication(runner, monkeypatch):
    worker, _, _, actions = runner
    secret = "sample-value-only-for-testing"
    monkeypatch.setenv("GH_TOKEN", secret)
    actions["edit"] = {"README.md": secret}
    result = execute(runner)
    assert result["status"] == "failed"
    assert secret not in json.dumps(result)
    worker.gh.open_pr.assert_not_called()


def test_verification_evidence_saved_before_remote_write_and_operator_notes_stay_private(runner):
    worker, _, _, _ = runner
    observed = []

    def reserve():
        status = RunCatalog(worker.state.conn).list(ENTRY["repo"])[-1]["result"]
        observed.append(status)

    result = execute(runner, before_publish=reserve)
    assert result["status"] == "pr_opened"
    assert observed[0]["verification_status"] == "passed"
    assert "Corrected" in observed[0]["verification_evidence"]
    body = worker.gh.open_pr.call_args.args[3]
    assert "Corrects the documented installation command" in body
    assert "Operator record" not in body


@pytest.mark.parametrize(
    "content,attributes",
    [
        ("image\0sample-token-for-opaque-blob", ""),
        ("sample-token-for-opaque-blob", "notes.dat -diff\n"),
        ("++generated by the agent", "notes.dat -diff\n"),
        ("", "notes.dat -diff\n"),
    ],
)
def test_candidate_checks_actual_staged_blob_before_publication(
    runner, monkeypatch, content, attributes
):
    worker, run, git, actions = runner
    monkeypatch.setenv("GH_TOKEN", "sample-token-for-opaque-blob")
    run["verification"] = ""
    actions.update(command=None, edit={"notes.dat": content or "z" * 2_000_001})
    if attributes:
        actions["edit"][".gitattributes"] = attributes
    result = execute(runner)
    assert result["status"] == "failed"
    assert "sample-token-for-opaque-blob" not in json.dumps(result)
    assert git._run("branch", "--format=%(refname:short)").strip() == "main"
    worker.gh.open_pr.assert_not_called()


def test_clean_text_with_binary_diff_attribute_can_be_published(runner):
    worker, run, _, actions = runner
    run["verification"] = ""
    actions.update(
        command=None, edit={".gitattributes": "*.dat -diff\n", "notes.dat": "Corrected."}
    )
    assert execute(runner)["status"] == "pr_opened"


def test_restage_during_commit_cannot_publish_an_uninspected_blob(runner, monkeypatch):
    worker, run, git, actions = runner
    run["verification"] = ""
    actions.update(command=None)
    original_commit = Git.commit

    def change_file_before_commit(self, *args, **kwargs):
        (self.path / "README.md").write_text("different content")
        return original_commit(self, *args, **kwargs)

    monkeypatch.setattr(Git, "commit", change_file_before_commit)
    assert execute(runner)["status"] == "failed"
    assert git._run("branch", "--format=%(refname:short)").strip() == "main"
    worker.gh.open_pr.assert_not_called()


def test_staged_credentials_checked_before_line_endings_are_normalized(runner, monkeypatch):
    worker, run, git, actions = runner
    monkeypatch.setenv("GH_TOKEN", "first\rsecond")
    run["verification"] = ""
    actions.update(command=None, edit={"notes.dat": "first\rsecond"})
    assert execute(runner)["status"] == "failed"
    assert git._run("branch", "--format=%(refname:short)").strip() == "main"
    worker.gh.open_pr.assert_not_called()
