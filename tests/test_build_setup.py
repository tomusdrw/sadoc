"""Build discovery against real Git checkouts and SQLite; only pi is replaced."""

import json
import os
import shlex
import sqlite3
import subprocess
import sys
from contextlib import nullcontext
from unittest.mock import Mock, call

import pytest

from sadoc.config import Config
from sadoc.detect import Update
from sadoc.gitops import Git, GitError
from sadoc.pipeline import PrGroup, Worker, _recipe_command
from sadoc.piworker import PiError, TurnResult
from sadoc.state import State
from sadoc.toolchains import Pin

REPORT = """```
STATUS: ready
SETUP: export BUILD_MARKER=ready && printf generated > artifact
VERIFY: test "$BUILD_MARKER" = ready && test -f artifact
PREREQUISITES: none
CI_ONLY: production smoke test requires the deployed service
NOTES: Check the generated artifact.
```"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    git = Git(root)
    git._run("init", "-b", "main")
    git._run("config", "--local", "user.name", "Test")
    git._run("config", "--local", "user.email", "test@example.com")
    (root / ".gitignore").write_text("artifact\n")
    (root / "README.md").write_text("A project with unconventional build steps.\n")
    git.commit("initial")
    state = State(tmp_path / "state.db")
    worker = Worker(Config(disable_dependabot=False), Mock(), state)
    worker.gh.api.return_value = []
    worker.gh.default_branch.return_value = "main"
    worker.prepare_clone = lambda *a: nullcontext(git)

    class LocalSession:
        report = REPORT
        prompts = []
        commands = []

        def __init__(self, **kwargs):
            self.cwd = kwargs["cwd"]

        def start(self):
            pass

        def prompt(self, prompt, **kwargs):
            self.prompts.append(prompt)
            # Discovery left behind an ignored artifact, which replay must remove.
            (root / "artifact").write_text("from interactive discovery")
            if isinstance(self.report, Exception):
                raise self.report
            return TurnResult(text=self.report, settled=True)

        def bash(self, command, **kwargs):
            self.commands.append(command)
            proc = subprocess.run(command, shell=True, cwd=self.cwd, capture_output=True, text=True)
            return {
                "success": True,
                "data": {
                    "output": proc.stdout + proc.stderr,
                    "exitCode": proc.returncode,
                    "cancelled": False,
                },
            }

        def diagnostics(self):
            return "{}"

        def close(self):
            pass

    monkeypatch.setattr("sadoc.pipeline.PiSession", LocalSession)
    yield worker, git, LocalSession
    state.close()


def test_setup_is_saved_and_replayed_in_the_verification_shell(project, tmp_path):
    worker, git, session = project
    rules = tmp_path / "rules.md"
    rules.write_text("Zasada odkrywania.", encoding="utf-8")
    worker.cfg.rules_file = str(rules)
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "ok"
    saved = worker.state.setup("alice/repo")
    assert "export BUILD_MARKER" in saved["setup_command"]
    assert "production smoke" in saved["ci_only"]
    assert saved["fingerprint"]
    assert not (git.path / "artifact").exists()
    assert worker.run_verify(git, "alice/repo", session(cwd=git.path))[0]
    [discovery] = session.prompts
    assert discovery.startswith("# Reguły agentów (globalne)\n\nZasada odkrywania.\n\n---\n\n")
    assert session.commands[-1] == _recipe_command(saved["setup_command"], saved["verify_command"])


@pytest.mark.parametrize("found_fixture", [True, False])
def test_discovery_recovers_missing_smoke_fixture_in_clean_checkout(project, found_fixture):
    worker, git, session = project

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        if len(self.prompts) == 1 or not found_fixture:
            return TurnResult(
                text="STATUS: fixture_missing\nNOTES: The CLI needs a binary trace.",
                settled=True,
            )
        assert "Use a checked-in fixture or generate a valid input" in text
        assert not kwargs.get("report_only")
        assert not (git.path / "artifact").exists()
        return TurnResult(
            text="STATUS: ready\nSETUP: printf 'trace' > artifact\nVERIFY: grep -qx trace artifact",
            settled=True,
        )

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert len(session.prompts) == 2
    if not found_fixture:
        assert result["status"] == "blocked"
        assert "reproducible smoke-test fixture" in result["prerequisites"]
        assert "binary trace" in result["verify_output"]
        assert result["verify_command"] is None
        return
    assert result["status"] == "ok"
    assert (
        session.commands.count(
            _recipe_command("printf 'trace' > artifact", "grep -qx trace artifact")
        )
        == 2
    )
    assert not (git.path / "artifact").exists()


@pytest.mark.parametrize(
    "outcome",
    [
        "publish",
        "wrong_pin",
        "wrong_integrity",
        "unrelated_pin",
        "unlocked_install",
        "still_fails",
        "replay_rewrites_lock",
        "replay_regenerates_output",
    ],
)
def test_pipeline_repairs_npm_exports_with_original_fixture_and_checks(
    project, monkeypatch, outcome
):
    worker, git, session = project
    package = "@example/lib"
    manifest = {"dependencies": {package: "^0.5.0", "other": "^1.0.0"}}
    lock = {
        "lockfileVersion": 3,
        "packages": {
            "": manifest,
            f"node_modules/{package}": {"version": "0.5.0"},
            "node_modules/other": {"version": "1.0.0"},
        },
    }
    manifest_path = git.path / "package.json"
    lock_path = git.path / "package-lock.json"
    manifest_path.write_text(json.dumps(manifest))
    lock_path.write_text(json.dumps(lock))
    error = (
        "Error [ERR_PACKAGE_PATH_NOT_EXPORTED]: Package subpath './codec' is not defined "
        f'by "exports" in {git.path}/node_modules/{package}/package.json imported from index.js'
    )
    installed = "1.0.0" if outcome == "unlocked_install" else "0.5.0"
    installed_manifest = shlex.quote(json.dumps({"name": package, "version": installed}))
    (git.path / "smoke.sh").write_text(
        "set -e\ngrep -qx trace artifact\n"
        "if ! grep -q '0.5.11' package-lock.json; then\n"
        f"  mkdir -p node_modules/{package}\n"
        f"  echo {installed_manifest} > node_modules/{package}/package.json\n"
        f"  echo {shlex.quote(error)} >&2; exit 1\nfi\n"
        + ("exit 2\n" if outcome == "still_fails" else "")
    )
    (git.path / "generated.txt").write_text("original\n")
    git.commit("Add npm package and smoke test")
    base = git.commit_sha()
    worker.gh.pr_list.return_value = []
    worker.gh.open_pr.return_value = {"url": "https://github.com/alice/repo/pull/42"}
    push = Mock()
    monkeypatch.setattr(git, "push", push)
    fetch = Mock(
        return_value=json.dumps(
            {
                "versions": {
                    "0.5.11": {
                        "exports": {"./codec": "./codec.js"},
                        "dist": {"integrity": "sha512-selected"},
                    }
                }
            }
        ).encode()
    )
    monkeypatch.setattr("sadoc.registry._fetch", fetch)
    session.report = (
        "STATUS: baseline_failed\nSETUP: printf 'trace' > artifact\nVERIFY: bash smoke.sh\n"
        "NOTES: The smoke test could not import the codec.\n"
        + "CHECKS: "
        + _baseline_checks(("bash smoke.sh", 1, "ERR_PACKAGE_PATH_NOT_EXPORTED"))
    )
    if outcome == "publish":
        discover = session.prompt

        def prompt(self, text, **kwargs):
            if not self.prompts:
                self.prompts.append(text)
                return TurnResult(text="STATUS: fixture_missing\nNOTES: Find a trace", settled=True)
            return discover(self, text, **kwargs)

        session.prompt = prompt
    run = session.bash
    replay = _recipe_command("printf 'trace' > artifact", "bash smoke.sh")

    def bash(self, command, **kwargs):
        if "npm install" not in command:
            response = run(self, command, **kwargs)
            if command == replay and response["data"]["exitCode"] == 0:
                if outcome == "replay_rewrites_lock":
                    if self.commands.count(replay) == 1:
                        lock_path.write_text(lock_path.read_text() + "\n")
                    else:
                        # The second replay can undo what the first one changed.
                        lock_path.write_text(lock_path.read_text().removesuffix("\n\n") + "\n")
                if outcome == "replay_regenerates_output":
                    (git.path / "generated.txt").write_text("regenerated\n")
            return response
        assert f"{package}@0.5.11" in command
        assert "--ignore-scripts" in command
        assert "--package-lock-only" in command
        new_lock = json.loads(lock_path.read_text())
        new_lock["packages"][""]["dependencies"][package] = "0.5.11"
        new_lock["packages"][f"node_modules/{package}"]["version"] = (
            "0.5.12" if outcome == "wrong_pin" else "0.5.11"
        )
        new_lock["packages"][f"node_modules/{package}"]["integrity"] = (
            "sha512-unexpected" if outcome == "wrong_integrity" else "sha512-selected"
        )
        if outcome == "unrelated_pin":
            new_lock["packages"]["node_modules/other"]["version"] = "1.1.0"
        manifest_path.write_text(json.dumps(new_lock["packages"][""]))
        lock_path.write_text(json.dumps(new_lock))
        return {"success": True, "data": {"exitCode": 0, "output": ""}}

    session.bash = bash
    result = worker.process_repo("alice", "repo", "A", [])
    if outcome == "unlocked_install":
        fetch.assert_not_called()
        assert len(session.prompts) == 2
    else:
        assert len(session.prompts) == (2 if outcome == "publish" else 1)
    assert json.loads(manifest_path.read_text()) == manifest
    if outcome in ("publish", "replay_regenerates_output"):
        assert result.status == "pr_opened"
        assert result.changes == ["package-lock.json"]
        assert session.commands.count(replay) == 2
        repaired = json.loads(lock_path.read_text())["packages"]
        assert repaired[""] == manifest
        assert repaired[f"node_modules/{package}"]["version"] == "0.5.11"
        assert (git.path / "generated.txt").read_text() == "original\n"
        push.assert_called_once()
    else:
        assert result.status == "failed"
        assert git.commit_sha() == base
        push.assert_not_called()
        worker.gh.open_pr.assert_not_called()
        if outcome == "replay_rewrites_lock":
            assert "modified the manifest or lockfile" in result.detail
            assert session.commands.count(replay) == 1


@pytest.mark.parametrize("outcome", ["ready", "blocked", "replay_failed", "no_podman", "baseline"])
def test_playwright_visual_discovery_recovery(project, outcome):
    worker, git, session = project
    worker.cfg.allow_containers = outcome != "no_podman"
    blocked = (
        f"STATUS: {'baseline_failed' if outcome == 'baseline' else 'blocked'}\n"
        "VERIFY: NONE\n"
        "NOTES: Playwright visual screenshot baselines differ on the host"
    )

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        artifact = git.path / "artifact"
        if len(self.prompts) == 1:
            artifact.write_text("from first discovery")
            return TurnResult(text=blocked, settled=True)
        assert not artifact.exists()
        assert "Playwright visual screenshot baselines differ" in text
        assert "SADOC_PLAYWRIGHT_RUNNER" in text and "--image-only" in text
        artifact.write_text("from recovery")
        reply = REPORT
        if outcome == "blocked":
            reply = blocked.replace(
                "NOTES: Playwright visual screenshot baselines differ on the host",
                "NOTES: podman run visual-check exited 125: image unavailable",
            )
        elif outcome == "replay_failed":
            reply = REPORT.replace(
                'test "$BUILD_MARKER" = ready && test -f artifact',
                "printf image-error; false",
            )
        return TurnResult(text=reply, settled=True)

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert not (git.path / "artifact").exists()
    if outcome in ("no_podman", "baseline"):
        assert result["status"] == "blocked"
        assert len(session.prompts) == 1
        assert session.commands == []
        return

    assert len(session.prompts) == 2
    if outcome == "ready":
        assert result["status"] == "ok"
        assert worker.verify_command("alice/repo")
        assert len(session.commands) == 3  # syntax, clean replay and repeat replay
    else:
        assert result["status"] == "blocked"
        assert worker.verify_command("alice/repo") is None
        assert "baselines differ" in result["verify_output"]
        if outcome == "blocked":
            assert "podman run visual-check exited 125" in result["notes"]
            assert session.commands == []
        else:
            assert "printf image-error; false" in result["verify_output"]
            assert "image-error" in result["notes"]
            assert len(session.commands) == 2


def test_discovery_rejects_setup_that_fails_when_repeated(project):
    worker, git, session = project
    session.report = REPORT.replace("printf generated > artifact", "mkdir .venv").replace(
        "test -f artifact", "test -d .venv"
    )

    result = worker.ensure_build_setup("alice", "repo", "main", git)

    assert result["status"] == "validation_failed"
    assert "Repeat replay failed" in result["verify_output"]
    assert ".venv" in result["verify_output"]
    assert not (git.path / ".venv").exists()


@pytest.mark.parametrize(("version", "status"), [("3.14", "validation_failed"), ("3.15", "ok")])
def test_toolchain_discovery_validates_runtime_after_setup(project, version, status):
    worker, git, session = project
    session.report = REPORT.replace(
        "export BUILD_MARKER", f'python() {{ echo "Python {version}"; }}; export BUILD_MARKER'
    )
    plan = {
        "scope": ".",
        "tool": "python",
        "target": "3.15.2",
        "pins": [vars(Pin("python", ".python-version", "3.14", 0, 4, "install", "."))],
        "lockfiles": [],
    }

    result = worker.ensure_build_setup("alice", "repo", "main", git, [plan])

    assert result["status"] == status
    assert "python" in session.prompts[0] and "3.15" in session.prompts[0]
    if status == "validation_failed":
        assert "verification must use 3.15" in session.prompts[-1]


def test_repository_major_hold_keeps_other_updates(project, monkeypatch):
    worker, _, _ = project
    worker.cfg.repos["alice/repo"] = {"hold_major": ["npm:typescript"]}
    major = Update(
        "alice/repo",
        "package.json",
        "npm",
        "typescript",
        "",
        "",
        "6.0.0",
        "7.0.0",
        "major",
        "^6.0.0",
    )
    patch = Update(
        "alice/repo",
        "package.json",
        "npm",
        "typescript",
        "",
        "",
        "6.0.0",
        "6.0.1",
        "patch",
        "^6.0.0",
    )
    other = Update(
        "alice/repo",
        "package.json",
        "npm",
        "storybook",
        "",
        "",
        "9.0.0",
        "10.0.0",
        "major",
        "^9.0.0",
    )
    monkeypatch.setattr("sadoc.detect.detect_repo", lambda *args, **kwargs: [major, patch, other])

    assert worker.detect_repo("alice", "repo", "main") == [patch, other]
    assert worker.detect_repo("bob", "repo", "main") == [major, patch, other]


@pytest.mark.parametrize("field", ["SETUP", "VERIFY"])
def test_discovery_rejects_fixed_playwright_image_before_replay(project, field):
    worker, git, session = project
    # Even a passing command cannot establish that a fixed image will match
    # the installed Playwright package after dependency updates.
    session.report = REPORT.replace(
        f"{field}: ", f"{field}: printf mcr.microsoft.com/playwright:v1.63.0-noble; "
    )
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "invalid_report"
    assert "--image-only" in result["notes"]
    assert session.commands == []


def test_cached_fixed_playwright_image_is_rediscovered_with_previous_recipe(project):
    worker, git, session = project
    worker.ensure_build_setup("alice", "repo", "main", git)
    saved = dict(worker.state.setup("alice/repo"))
    saved["verify_command"] += "\nprintf mcr.microsoft.com/playwright:v1.63.0-noble"
    worker.state.record_setup(
        "alice/repo",
        status="ok",
        verify_command=saved["verify_command"],
        setup_command=saved["setup_command"],
        fingerprint=saved["fingerprint"],
    )
    assert worker.verify_command("alice/repo") is None
    result = Worker(worker.cfg, worker.gh, worker.state).ensure_build_setup(
        "alice", "repo", "main", git
    )
    assert result["status"] == "ok", result["notes"]
    assert len(session.prompts) == 2
    assert saved["verify_command"] in session.prompts[-1]
    assert "--image-only" in session.prompts[-1]
    assert "mcr.microsoft.com/playwright:v1.63.0-noble" not in result["verify_command"]


@pytest.mark.parametrize(
    "setup",
    [
        "export BUILD_MARKER=ready\nprintf generated > artifact",
        "export BUILD_MARKER=ready\nif [ ! -f artifact ]; then\n  printf generated > artifact\nfi",
        "export BUILD_MARKER=ready\nprintf \\\n  generated > artifact",
        "export BUILD_MARKER=ready\n# Keep this newline.\nprintf generated > artifact",
        "export BUILD_MARKER=ready\ncat > artifact <<'EOF'\n  generated\n\nEOF",
        "export BUILD_MARKER=ready\ncat > artifact <<'EOF'\n```json\ncontent\n```\nEOF",
    ],
)
@pytest.mark.parametrize("wrapped", [False, True])
def test_multiline_recipes_survive_discovery_and_cached_replay(project, setup, wrapped):
    worker, git, session = project
    verify = 'test "$BUILD_MARKER" = ready\ntest -s artifact\nprintf verified'
    session.report = f"STATUS: ready\nSETUP: {setup}\nVERIFY: {verify}\nNOTES: checked"
    if wrapped:
        session.report = "```\n" + session.report + "\n```"
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "ok", result["notes"]
    saved = worker.state.setup("alice/repo")
    assert saved["setup_command"] == setup
    assert saved["verify_command"] == verify
    assert worker.run_verify(git, "alice/repo", session(cwd=git.path))[0]


@pytest.mark.parametrize("padding", ["", "\n", " \n\n"])
@pytest.mark.parametrize("closing_space", ["", "  "])
def test_fenced_shell_preserves_heredoc_whitespace_and_report_like_content(
    project, padding, closing_space
):
    worker, git, session = project
    content = "  indented  \n\nNOTES: literal data\nVERIFY: also data\n```\n\twith tab\n"
    setup = "cat > artifact <<'EOF'\n" + content + "EOF"
    verify = "test -s artifact\nprintf verified"
    session.report = (
        f"STATUS: ready\nSETUP:\n{padding}````bash\n{setup}\n````{closing_space}\n"
        f"VERIFY:\n```bash\n{verify}\n```\nNOTES: checked"
    )
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "ok", result["notes"]
    assert result["setup_command"] == setup
    assert result["verify_command"] == verify
    assert result["notes"] == "checked"
    assert worker.run_verify(git, "alice/repo", session(cwd=git.path))[0]
    assert (git.path / "artifact").read_text() == content


def test_multiline_setup_failure_stops_verification(project):
    worker, git, session = project
    session.report = (
        "STATUS: ready\nSETUP: export BUILD_MARKER=ready\nfalse\n"
        "printf setup-after-failure\nVERIFY: printf verification-ran"
    )
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "validation_failed"
    assert "setup-after-failure" not in result["verify_output"]
    assert "verification-ran" not in result["verify_output"]


def test_public_report_prose_still_folds_continuation_lines(project):
    worker, _, _ = project
    assert worker._public_note("NOTES: Updated the library.\n  Checks passed.") == (
        "Updated the library. Checks passed."
    )


def test_syntax_failure_does_not_execute_setup(project):
    worker, git, session = project
    marker = git.path.parent / "must-not-exist"
    session.report = f"STATUS: ready\nSETUP: touch {marker}\nVERIFY: if then"
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "validation_failed"
    assert "syntax error" in result["verify_output"]
    assert not marker.exists()


def test_unterminated_heredoc_cannot_swallow_verification(project):
    worker, git, session = project
    session.report = "STATUS: ready\nSETUP: cat > artifact <<'EOF'\ntext\nVERIFY: false"
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "validation_failed"
    assert "here-document" in result["verify_output"]
    assert worker.verify_command("alice/repo") is None


def test_syntax_check_allows_extended_globs_enabled_by_setup(project):
    worker, git, session = project
    session.report = (
        "STATUS: ready\nSETUP: shopt -s extglob\nprintf data > artifact\nVERIFY: cat +(artifact)"
    )
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "ok", result["notes"]
    assert "data" in result["verify_output"]


def test_discovery_and_repair_turns_have_migration_class_time_budgets(project):
    """Heavy repos build, seed databases and run browser suites during discovery.

    A productive turn must not be killed by an absolute limit sized below the
    work, and a wedged turn must die on inactivity instead of burning the
    whole budget (see docs/design.md, migration time budgets).
    """
    worker, git, session = project

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        assert kwargs["idle_timeout"] == 600
        if len(self.prompts) == 1:
            assert kwargs["timeout"] == 7200
            return TurnResult(
                text="STATUS: ready\nVERIFY: printf first-failure; false", settled=True
            )
        assert kwargs["timeout"] == 3600
        return TurnResult(text=REPORT, settled=True)

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "ok", result["notes"]
    assert len(session.prompts) == 2


@pytest.mark.parametrize(
    "bad_setup",
    ["if then", "export MARKER=value mkdir -p cache", "printf earlier > artifact"],
)
def test_failed_recipe_gets_one_repair_and_clean_replay(project, bad_setup):
    worker, git, session = project
    original = git.commit_sha()

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        if len(self.prompts) == 1:
            return TurnResult(
                text=f"STATUS: ready\nSETUP: {bad_setup}\nVERIFY: printf first-failure; false",
                settled=True,
            )
        assert git.commit_sha() == original
        assert not (git.path / "artifact").exists()
        assert bad_setup in text
        assert "exit " in text
        # Exploration changes, even committed ones, cannot validate the repair.
        (git.path / "shortcut").write_text("exploration")
        git.stage_all()
        git._run(
            "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "edit"
        )
        return TurnResult(
            text=REPORT.replace("SETUP: ", "SETUP: test ! -e shortcut && "), settled=True
        )

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "ok", result["notes"]
    assert len(session.prompts) == 2
    assert "Attempt 1" in result["verify_output"]
    assert "Attempt 2" in result["verify_output"]
    assert git.commit_sha() == original
    assert not (git.path / "shortcut").exists()
    assert not (git.path / "artifact").exists()
    assert worker.state.setup("alice/repo")["status"] == "ok"
    assert worker.run_verify(git, "alice/repo", session(cwd=git.path))[0]


@pytest.mark.parametrize(
    "report",
    [
        "STATUS: ready\nVERIFY: false",
        "STATUS: blocked\nVERIFY: NONE\nNOTES: Playwright visual screenshot baselines differ",
        "STATUS: fixture_missing\nNOTES: A smoke fixture is missing",
        "STATUS: tool_mismatch\nNOTES: The project requires a newer compiler",
    ],
)
def test_discovery_reloads_rules_when_replacing_or_extending_prompt(project, tmp_path, report):
    worker, git, session = project
    worker.cfg.allow_containers = True
    rules = tmp_path / "rules.md"
    rules.write_text("Reguła 1.", encoding="utf-8")
    worker.cfg.rules_file = str(rules)

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        rules.write_text(f"Reguła {len(self.prompts) + 1}.", encoding="utf-8")
        return TurnResult(text=report, settled=True)

    session.prompt = prompt
    worker.ensure_build_setup("alice", "repo", "main", git)
    assert len(session.prompts) >= 2
    for attempt, text in enumerate(session.prompts, start=1):
        assert text.startswith(f"# Reguły agentów (globalne)\n\nReguła {attempt}.\n\n---\n\n")
        assert text.count("# Reguły agentów (globalne)") == 1


def test_failed_repairs_stop_and_are_memoized_with_all_errors(project):
    worker, git, session = project

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        return TurnResult(
            text=f"STATUS: ready\nVERIFY: printf failure-{len(self.prompts)}; false", settled=True
        )

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "validation_failed"
    assert "failure-1" in result["verify_output"]
    assert "failure-2" in result["verify_output"]
    assert "failure-3" in result["verify_output"]
    assert "failure-3" in result["notes"]
    assert worker.ensure_build_setup("alice", "repo", "main", git) == result
    assert len(session.prompts) == 3
    assert len(session.commands) == 6  # syntax and execution for each attempt
    assert worker.verify_command("alice/repo") is None


@pytest.mark.parametrize(
    ("replacement", "status", "reason"),
    [
        ("STATUS: blocked\nVERIFY: NONE\nNOTES: missing tool", "blocked", "missing tool"),
        ("STATUS: baseline_failed\nNOTES: source broken", "blocked", "source broken"),
        ("STATUS: ready\nNOTES: no command", "invalid_report", "VERIFY"),
        ('STATUS: ready\nVERIFY: true\nINPUTS: ["../bad"]', "invalid_report", "INPUTS"),
        (PiError("repair timed out"), "agent_failed", "repair timed out"),
    ],
)
def test_unusable_repair_retains_original_failure(project, replacement, status, reason):
    worker, git, session = project

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        if len(self.prompts) == 1:
            return TurnResult(
                text="STATUS: ready\nVERIFY: printf original-failure; false", settled=True
            )
        if isinstance(replacement, Exception):
            raise replacement
        return TurnResult(text=replacement, settled=True)

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == status
    assert reason in result["notes"]
    assert "original-failure" in result["verify_output"]
    assert len(session.prompts) == (3 if status == "invalid_report" else 2)
    assert len(session.commands) == 2  # initial syntax and execution; no repair replay
    assert worker.verify_command("alice/repo") is None


def test_unclosed_shell_fence_is_an_invalid_report(project):
    worker, git, session = project
    session.report = "STATUS: ready\nVERIFY:\n```bash\nprintf should-not-run"
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "invalid_report"
    assert "Unclosed shell block" in result["notes"]
    assert not session.commands


@pytest.mark.parametrize(
    "replacement,status",
    [
        (REPORT, "ok"),
        ("STATUS: blocked\nVERIFY: NONE\nNOTES: WebKit libraries unavailable", "blocked"),
    ],
)
def test_malformed_final_report_gets_tool_free_format_recovery(project, replacement, status):
    worker, git, session = project

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        if len(self.prompts) == 1:
            return TurnResult(text="Cleanup confirmed. The report above is final.", settled=True)
        assert kwargs["report_only"] is True
        assert kwargs["timeout"] == 600
        assert kwargs["idle_timeout"] == 300
        assert "Cleanup confirmed" in text
        (git.path / "artifact").write_text("must not survive clean replay")
        return TurnResult(text=replacement, settled=True)

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == status, result["notes"]
    assert len(session.prompts) == 2
    assert len(session.commands) == (3 if status == "ok" else 0)
    assert not (git.path / "artifact").exists()


def test_format_recovery_is_bounded_and_never_accepts_the_earlier_report(project):
    worker, git, session = project
    session.report = "Cleanup confirmed. The report above is final."
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "invalid_report"
    assert len(session.prompts) == 2
    assert not session.commands
    assert worker.verify_command("alice/repo") is None


def test_format_recovery_cannot_repeat_after_recipe_repair(project):
    worker, git, session = project
    replies = iter(
        [
            "not a report",
            "STATUS: ready\nVERIFY: printf original-error; false",
            "again not a report",
        ]
    )

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        assert bool(kwargs.get("report_only")) == (len(self.prompts) == 2)
        return TurnResult(text=next(replies), settled=True)

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "invalid_report"
    assert len(session.prompts) == 3
    assert "original-error" in result["verify_output"]
    assert worker.verify_command("alice/repo") is None


def test_format_recovery_can_follow_a_malformed_recipe_repair(project):
    worker, git, session = project
    replies = iter(
        [
            "STATUS: ready\nVERIFY: printf original-error; false",
            "Cleanup confirmed. The repaired recipe is above.",
            REPORT,
        ]
    )

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        assert bool(kwargs.get("report_only")) == (len(self.prompts) == 3)
        return TurnResult(text=next(replies), settled=True)

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "ok", result["notes"]
    assert len(session.prompts) == 3
    assert len(session.commands) == 5  # syntax and replay for each recipe, plus successful repeat
    assert "original-error" in result["verify_output"]
    assert worker.verify_command("alice/repo")


def test_format_recovery_errors_preserve_the_malformed_report_diagnosis(project):
    worker, git, session = project

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        if kwargs.get("report_only"):
            raise PiError("format timeout")
        return TurnResult(text="Cleanup confirmed", settled=True)

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "agent_failed"
    assert "format timeout" in result["notes"]
    assert "Cleanup confirmed" in result["notes"]
    assert not session.commands


def test_a_recipe_that_stops_working_is_thrown_away(project):
    """A cached recipe that fails must not be trusted for ever."""
    worker, git, session = project
    worker.ensure_build_setup("alice", "repo", "main", git)
    assert worker.state.setup("alice/repo")["status"] == "ok"

    # A later run replays the cached recipe, and it fails.
    next_run = Worker(worker.cfg, worker.gh, worker.state)
    next_run._invalidate_recipe("alice", "repo", "exit 1\nthe build is broken")
    assert worker.state.setup("alice/repo")["status"] == "stale"
    assert worker.verify_command("alice/repo") is None

    # The next run works it out again rather than failing the same way.
    third = Worker(worker.cfg, worker.gh, worker.state)
    assert third.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    assert len(session.prompts) == 2


def test_a_recipe_worked_out_this_run_is_not_thrown_away(project):
    """A recipe that was just discovered has already recorded its failure."""
    worker, git, session = project
    session.report = REPORT.replace("export BUILD_MARKER=ready", "export BUILD_MARKER=wrong")
    worker.ensure_build_setup("alice", "repo", "main", git)
    worker._invalidate_recipe("alice", "repo", "exit 1")
    assert worker.state.setup("alice/repo")["status"] != "stale"


def test_generated_artifacts_cannot_make_an_incomplete_recipe_pass(project):
    worker, git, session = project
    session.report = REPORT.replace(
        "export BUILD_MARKER=ready && printf generated > artifact", "export BUILD_MARKER=ready"
    )
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "validation_failed"
    assert worker.verify_command("alice/repo") is None
    assert "exit" in result["notes"].lower()
    assert not (git.path / "artifact").exists()


def test_cache_reused_across_workers_but_refreshed_when_tree_changes(project):
    worker, git, session = project
    worker.ensure_build_setup("alice", "repo", "main", git)
    second = Worker(worker.cfg, worker.gh, worker.state)
    assert second.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    assert len(session.prompts) == 1
    (git.path / "README.md").write_text("New build instructions\n")
    git.stage_all()
    git._run("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "change")
    assert second.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    assert len(session.prompts) == 2


def test_pre_multiline_validation_cache_is_rediscovered(project):
    worker, git, session = project
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "ok"
    old_fingerprint = "recipe-v3:" + result["fingerprint"].split(":", 1)[1]
    worker.state.conn.execute(
        "UPDATE repo_setup SET fingerprint=? WHERE repo=?", (old_fingerprint, "alice/repo")
    )
    worker.state.conn.commit()
    next_run = Worker(worker.cfg, worker.gh, worker.state)
    assert next_run.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    assert len(session.prompts) == 2


def test_cache_does_not_cross_owners_or_trust_legacy_entries(project):
    worker, git, session = project
    worker.state.record_setup("repo", "legacy-command")
    worker.ensure_build_setup("alice", "repo", "main", git)
    worker.ensure_build_setup("bob", "repo", "main", git)
    assert len(session.prompts) == 2
    assert worker.state.setup("alice/repo")["status"] == "ok"
    assert worker.state.setup("bob/repo")["status"] == "ok"


@pytest.mark.parametrize(
    ("report", "status", "detail"),
    [
        (PiError("Connection refused"), "agent_failed", "Connection refused"),
        ("I could not find a command.", "invalid_report", "VERIFY"),
        (
            "STATUS: blocked\nVERIFY: NONE\nPREREQUISITES: libfoo\nNOTES: missing library",
            "blocked",
            "missing library",
        ),
        (
            "STATUS: baseline_failed\nVERIFY: make test\nNOTES: existing test fails",
            "blocked",
            "existing test fails",
        ),
    ],
)
def test_failures_are_actionable_and_not_repeated_for_each_update_group(
    project, report, status, detail
):
    worker, git, session = project
    session.report = report
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == status
    assert detail in result["notes"]
    worker.ensure_build_setup("alice", "repo", "main", git)
    assert len(session.prompts) == (2 if status == "invalid_report" else 1)
    assert worker.verify_command("alice/repo") is None


def test_explicit_override_takes_precedence_without_discovery(project):
    worker, git, session = project
    worker.cfg.repos = {"repo": {"verify": "make test"}, "alice/repo": {"verify": "make check"}}
    assert worker.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    assert worker.verify_command("alice/repo") == "make check"
    assert worker.verify_command("bob/repo") == "make test"
    assert not session.prompts


def test_verification_requires_a_recipe_and_a_sandbox_session(project):
    worker, git, _ = project
    assert worker.run_verify(git, "alice/repo")[0] is False
    worker.cfg.repos = {"repo": {"verify": "true"}}
    assert worker.run_verify(git, "alice/repo")[0] is False


def test_old_database_migrates_without_losing_setup(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as c:
        c.execute(
            "CREATE TABLE repo_setup (repo TEXT PRIMARY KEY, verify_command TEXT, "
            "prerequisites TEXT, notes TEXT, status TEXT, created_at REAL, updated_at REAL)"
        )
        c.execute("INSERT INTO repo_setup VALUES ('old', 'make test', '', '', 'ok', 1, 1)")
    state = State(path)
    try:
        assert state.setup("old")["verify_command"] == "make test"
        state.record_setup(
            "alice/repo",
            "make test",
            setup_command="make generate",
            fingerprint="tree",
            ci_only="deployment",
            verify_output="passed",
            diagnostics='{"tools": []}',
        )
        assert state.setup("alice/repo")["setup_command"] == "make generate"
        assert state.setup("alice/repo")["diagnostics"] == '{"tools": []}'
    finally:
        state.close()


@pytest.mark.parametrize(
    "outcome", ["ready", "blocked", "tool_mismatch", "baseline_failed", "ordinary_block"]
)
def test_discovery_recovers_a_reported_tool_mismatch(project, outcome):
    worker, git, session = project
    mismatch = (
        "STATUS: tool_mismatch\nVERIFY: NONE\n"
        "NOTES: The local schema checker is 3.0; the workflow's build image uses 2.4."
    )
    check = "echo 'unsupported schema'; exit 1"
    baseline = (
        f"STATUS: baseline_failed\nVERIFY: {check}\n"
        "CI_ACTION: publisher/schema-check@v2\nNOTES: The exact CI tool cannot read the schema.\n"
        + "CHECKS: "
        + _baseline_checks((check, 1, "unsupported schema"))
    )

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        if len(self.prompts) == 1:
            (git.path / "artifact").write_text("first discovery")
            reply = mismatch
            if outcome == "ordinary_block":
                reply = (
                    "STATUS: blocked\nVERIFY: NONE\n"
                    "NOTES: cargo deny failed to deserialize deny.toml"
                )
            return TurnResult(text=reply, settled=True)
        assert len(self.prompts) == 2
        assert not (git.path / "artifact").exists()
        assert "the workflow's build image uses 2.4" in text
        assert "CI_ACTION" in text
        reply = {
            "ready": REPORT,
            "blocked": "STATUS: blocked\nNOTES: No compatible CI tool available",
            "tool_mismatch": mismatch,
            "baseline_failed": baseline,
        }[outcome]
        return TurnResult(text=reply, settled=True)

    session.prompt = prompt
    setup = worker.ensure_build_setup("alice", "repo", "main", git)
    assert len(session.prompts) == (1 if outcome == "ordinary_block" else 2)
    assert setup["status"] == {"ready": "ok", "baseline_failed": "baseline_failed"}.get(
        outcome, "blocked"
    )
    if outcome == "baseline_failed":
        assert setup["ci_action"] == "publisher/schema-check@v2"
        assert setup["verify_command"] == check
    if outcome == "ready":
        assert len(session.commands) == 3  # syntax check, clean replay, repeat replay
    else:
        if outcome != "baseline_failed":
            assert session.commands == []
        assert worker.verify_command("alice/repo") is None
    assert not (git.path / "artifact").exists()


def test_pipeline_stops_before_bump_on_failed_setup(project):
    worker, git, session = project
    session.report = PiError("endpoint unavailable")
    result = worker.process_repo("alice", "repo", "A", [], dry_run=True)
    assert result.status == "failed"
    assert "agent_failed" in result.detail
    assert "endpoint unavailable" in result.detail
    assert git.current_branch() == "main"
    assert len(session.prompts) == 1


@pytest.mark.parametrize(
    "outcome",
    [
        "publish",
        "branch_collision",
        "concurrent_pr",
        "budget_exhausted",
        "dry_run",
        "already_open",
        "repair_fails",
        "no_recipe",
    ],
)
def test_pipeline_repairs_baseline_on_a_separate_branch(project, monkeypatch, outcome):
    worker, git, session = project
    script = git.path / "prepare.sh"
    script.write_text("echo 'Workspace contracts not found' >&2\nexit 1\n")
    git.commit("Add build script")
    base = git.commit_sha()
    verify = "NONE" if outcome == "no_recipe" else "bash prepare.sh && test -f artifact"
    worker.gh.pr_list.return_value = []
    if outcome == "already_open":
        worker.gh.pr_list.return_value = [
            {"headRefName": "repairs/build-baseline/older", "number": 123}
        ]
    worker.gh.open_pr.return_value = {"url": "https://github.com/alice/repo/pull/42"}
    push = Mock()
    monkeypatch.setattr(git, "push", push)
    if outcome == "branch_collision":
        push.side_effect = [GitError("! [rejected] (non-fast-forward)"), None]
        monkeypatch.setattr(git, "has_remote_branch", lambda branch: False)
    before_publish = Mock()
    if outcome == "budget_exhausted":
        before_publish.side_effect = RuntimeError("daily pull request budget exhausted")
    if outcome == "concurrent_pr":
        branch = f"repairs/build-baseline/{base[:12]}"
        worker.gh.pr_list.side_effect = [[], [], [{"headRefName": branch, "number": 123}]]
        push.side_effect = GitError("! [rejected] (non-fast-forward)")
        monkeypatch.setattr(git, "has_remote_branch", Mock())

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        if len(self.prompts) == 1:
            (git.path / "artifact").write_text("discovery")
            return TurnResult(
                text=(
                    "STATUS: baseline_failed\nSETUP: touch artifact\n"
                    f"VERIFY: {verify}\n"
                    "NOTES: Workspace contracts not found\n"
                    + "CHECKS: "
                    + _baseline_checks((verify, 1, "Workspace contracts not found"))
                ),
                settled=True,
            )
        assert len(self.prompts) == 2
        assert "Workspace contracts not found" in text
        assert "change dependency versions, or change the verification recipe" in text
        assert "The orchestrator selected" not in text
        assert not (git.path / "artifact").exists()
        script.write_text("exit 2\n" if outcome == "repair_fails" else "echo protocols\n")
        # A repair turn cannot replace the original verification recipe.
        return TurnResult(text="VERIFY: true", settled=True)

    session.prompt = prompt
    result = worker.process_repo(
        "alice", "repo", "A", [], dry_run=outcome == "dry_run", before_publish=before_publish
    )
    assert worker.verify_command("alice/repo") is None
    assert not (git.path / "artifact").exists()
    if outcome in ("budget_exhausted", "concurrent_pr"):
        before_publish.assert_called_once_with()
        worker.gh.open_pr.assert_not_called()
        if outcome == "budget_exhausted":
            push.assert_not_called()
            assert result.status == "failed"
            assert "budget exhausted" in result.detail
        else:
            push.assert_called_once_with(branch)
            git.has_remote_branch.assert_not_called()
            assert result.status == "skipped"
            assert "PR #123" in result.detail
        return
    if outcome in ("publish", "branch_collision"):
        assert result.status == "pr_opened"
        assert result.pr_number == 42
        assert result.changes == ["prepare.sh"]
        branch = git.current_branch()
        assert branch.startswith("repairs/build-baseline/")
        assert git.commit_sha("HEAD^") == base
        if outcome == "branch_collision":
            assert branch.endswith("-2")
            assert push.call_args_list == [call(branch.removesuffix("-2")), call(branch)]
        else:
            push.assert_called_once_with(branch)
        before_publish.assert_called_once_with()
        worker.gh.open_pr.assert_called_once()
        row = worker.state.open_prs("alice/repo")[0]
        assert row["branch"] == branch
        assert worker.state.pr_details("alice/repo", 42)["branch"] == branch
        worker.cfg.auto_merge_tiers.append(row["tier"])
        assert not worker.may_auto_merge("alice", "repo", 42, row["tier"])[0]
        repair_pr = {"headRefName": branch, "number": 42}
        worker.gh.pr_list.return_value = [repair_pr]
        assert worker.overlapping_pr("alice", "repo", PrGroup("A", [], set())) == repair_pr
        worker.gh.pr_view.return_value = {
            "state": "OPEN",
            "mergeStateStatus": "BEHIND",
            "headRefOid": git.commit_sha(),
        }
        worker.gh.pr_checks_for_commit.return_value = [{"bucket": "fail"}]
        assert "awaiting human review" in worker.monitor_pr(row)
        worker.gh.pr_review_threads.assert_not_called()
        assert len(session.prompts) == 2
    else:
        push.assert_not_called()
        before_publish.assert_not_called()
        worker.gh.open_pr.assert_not_called()
        assert result.status == ("skipped" if outcome in ("dry_run", "already_open") else "failed")
    if outcome in ("publish", "branch_collision", "dry_run", "repair_fails"):
        command = _recipe_command("touch artifact", verify)
        assert session.commands.count(command) == (1 if outcome == "repair_fails" else 2)
    else:
        assert len(session.prompts) == 1


@pytest.mark.parametrize(
    "outcome", ["publish", "wrong_pin", "no_upgrade", "untracked_action", "still_fails"]
)
def test_baseline_repair_upgrades_the_failing_ci_action(project, monkeypatch, outcome):
    worker, git, session = project
    workflow = git.path / ".github/workflows/audit.yml"
    workflow.parent.mkdir(parents=True)
    action = "publisher/dependency-audit"
    workflow.write_text(f"steps:\n  - uses: {action}@v1\n")
    (git.path / "audit.conf").write_text("legacy")
    git.commit("Pin the CI audit")
    base = git.commit_sha()
    worker.gh.pr_list.return_value = []
    worker.gh.open_pr.return_value = {"url": "https://github.com/alice/repo/pull/42"}
    fallback = outcome in ("no_upgrade", "untracked_action")
    lookup = Mock(return_value="v1.0.0" if outcome == "no_upgrade" else "v2.3.4")
    monkeypatch.setattr("sadoc.pipeline.registry.action_latest", lookup)
    push = Mock()
    monkeypatch.setattr(git, "push", push)
    verify = "grep -qx modern audit.conf"
    if not fallback:
        verify = (
            "grep -Eq '@v2\\.' .github/workflows/audit.yml || "
            f"{{ echo 'unsupported advisory format'; exit 1; }}\n{verify}"
        )
    pin = "other/unrelated@v1" if outcome == "untracked_action" else f"{action}@v1"
    session.report = (
        "STATUS: baseline_failed\n"
        f"VERIFY:\n```bash\n{verify}\n```\n"
        f"CI_ACTION: {pin}\n"
        "NOTES: The pinned action cannot read the current advisory database\n"
        + "CHECKS: "
        + _baseline_checks((verify, 1, "" if fallback else "unsupported advisory format"))
    )
    discover = session.prompt

    def prompt(self, text, **kwargs):
        if not self.prompts:
            return discover(self, text, **kwargs)
        self.prompts.append(text)
        assert "change dependency versions, or change the verification recipe" in text
        if fallback:
            assert "The orchestrator selected" not in text
        else:
            assert "unsupported advisory format" in text
            assert f"The orchestrator selected {action}@v2.3.4" in text
            target = "v2.9.9" if outcome == "wrong_pin" else "v2.3.4"
            workflow.write_text(f"steps:\n  - uses: {action}@{target}\n")
        if outcome != "still_fails":
            (git.path / "audit.conf").write_text("modern")
        return TurnResult(text="Migrated the action and its configuration.", settled=True)

    session.prompt = prompt
    result = worker.process_repo("alice", "repo", "A", [])
    if outcome == "untracked_action":
        lookup.assert_not_called()
    else:
        lookup.assert_called_once_with(action, gh=worker.gh)
    command = _recipe_command("", verify)
    if outcome == "publish" or fallback:
        assert result.status == "pr_opened"
        assert session.commands.count(command) == 2  # both post-repair replays
        push.assert_called_once()
        assert worker.state.open_prs("alice/repo")[0]["tier"] == "baseline-repair"
        if fallback:
            assert workflow.read_text() == f"steps:\n  - uses: {action}@v1\n"
    else:
        assert result.status == "failed"
        assert session.commands.count(command) == (1 if outcome == "still_fails" else 0)
        assert git.commit_sha() == base
        push.assert_not_called()
        worker.gh.open_pr.assert_not_called()


def test_pr_details_failure_rolls_back_pr_record(project):
    worker, _, _ = project
    state = worker.state
    state.conn.execute(
        "CREATE TRIGGER reject_details BEFORE INSERT ON pr_details "
        "BEGIN SELECT RAISE(ABORT, 'details rejected'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="details rejected"):
        state.record_pr("alice/repo", 42, state="open", details={"verify_output": "passed"})
    assert not state.open_prs("alice/repo")


@pytest.mark.parametrize(
    ("toolchain_status", "base_status", "expected"),
    [
        ("baseline_failed", "ok", "unchanged default branch passed discovery"),
        ("baseline_failed", "blocked", "Default branch discovery (blocked): missing runtime"),
        ("agent_failed", None, "toolchain build discovery (agent_failed)"),
    ],
)
def test_toolchain_discovery_failure_reports_stage_and_base(
    project, monkeypatch, toolchain_status, base_status, expected
):
    worker, git, _ = project
    base = git.commit_sha()
    update = Mock(action="toolchain", bump_kind="minor", toolchain_plan=None)
    update.as_dict.return_value = {"ecosystem": "toolchain", "name": "rust", "latest": "1.0"}
    group = PrGroup("A", [update])

    def prepare(git, updates, session_factory):
        (git.path / "README.md").write_text("Toolchain edit")
        git.commit("Toolchain edit")

    def discover(owner, repo, branch, git, plans=()):
        if plans:
            assert git.commit_sha() != base
            return {"status": toolchain_status, "notes": "new compiler failed"}
        assert base_status is not None
        assert git.commit_sha() == base
        return {"status": base_status, "notes": "" if base_status == "ok" else "missing runtime"}

    monkeypatch.setattr(worker, "_prepare_toolchains", prepare)
    monkeypatch.setattr(worker, "ensure_build_setup", discover)
    result = worker.process_repo("alice", "repo", "A", [], group=group, dry_run=True)
    assert result.status == "failed"
    assert result.detail.startswith("toolchain build discovery")
    assert "new compiler failed" in result.detail
    assert expected in result.detail
    worker.gh.open_pr.assert_not_called()


def test_pipeline_uses_the_qualified_recipe(project):
    worker, git, session = project
    discover = session.prompt

    def prompt(self, text, **kwargs):
        if "STATUS: ready" in text:
            return discover(self, text, **kwargs)
        # Stand in for a dependency edit, then let the real verification path run.
        (git.path / "README.md").write_text("Dependency update\n")
        return TurnResult(text="NOTES: Updated dependencies", settled=True)

    session.prompt = prompt
    result = worker.process_repo("alice", "repo", "A", [], dry_run=True)
    assert result.status == "skipped"
    assert "would open PR" in result.detail
    assert len(session.commands) == 4  # syntax, two baseline replays, updated-tree verification
    assert worker.state.setup("alice/repo")["status"] == "ok"


@pytest.mark.parametrize(
    "response",
    [
        {"success": False, "error": "shell unavailable"},
        {"success": True, "data": {"exitCode": 0, "cancelled": True}},
        {"success": True, "data": {"output": "no exit code"}},
    ],
)
def test_shell_failures_cannot_validate_a_recipe(project, response):
    worker, git, session = project
    session.bash = lambda *a, **kw: response
    assert worker.ensure_build_setup("alice", "repo", "main", git)["status"] == "validation_failed"


def test_failed_setup_cannot_be_hidden_by_successful_verification(project):
    worker, git, session = project
    session.report = "STATUS: ready\nSETUP: false\nVERIFY: printf should-not-run\nNOTES: test"
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "validation_failed"
    assert "should-not-run" not in result["verify_output"]


def test_replay_uses_original_commit_even_if_discovery_commits_changes(project):
    worker, git, session = project
    initial_sha = git.commit_sha()

    def prompt(self, text, **kwargs):
        (git.path / "shortcut").write_text("not part of the original checkout")
        git.stage_all()
        git._run(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "unexpected discovery edit",
        )
        return TurnResult(text="STATUS: ready\nVERIFY: test -f shortcut", settled=True)

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "validation_failed"
    assert git.commit_sha() == initial_sha
    assert not (git.path / "shortcut").exists()


def test_failed_setup_and_list_cannot_be_hidden_by_later_verification(project):
    worker, git, session = project
    session.report = (
        "STATUS: ready\nSETUP: false && printf setup-should-not-run\n"
        "VERIFY: printf verification-ran\nNOTES: test"
    )
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "validation_failed"
    assert "verification-ran" not in result["verify_output"]


def test_discovery_fixture_clones_do_not_survive_clean_replay(project):
    worker, git, session = project

    def prompt(self, text, **kwargs):
        fixture = git.path / "fixtures"
        fixture.mkdir()
        Git(fixture)._run("init")
        (fixture / "data").write_text("fixture data")
        return TurnResult(text="STATUS: ready\nVERIFY: test -f fixtures/data", settled=True)

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "validation_failed"
    assert not (git.path / "fixtures").exists()


def test_discovery_submodule_checkout_must_be_part_of_setup(project):
    worker, git, session = project
    source = git.path.parent / "submodule-source"
    source.mkdir()
    submodule = Git(source)
    submodule._run("init")
    (source / "fixture").write_text("data")
    submodule.stage_all()
    submodule._run(
        "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "fixture"
    )
    git._run("-c", "protocol.file.allow=always", "submodule", "add", str(source), "fixtures")
    git.stage_all()
    git._run(
        "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "submodule"
    )
    git._run("submodule", "deinit", "--force", "--all")

    def prompt(self, text, **kwargs):
        git._run("-c", "protocol.file.allow=always", "submodule", "update", "--init")
        return TurnResult(text="STATUS: ready\nVERIFY: test -f fixtures/fixture", settled=True)

    session.prompt = prompt
    assert worker.ensure_build_setup("alice", "repo", "main", git)["status"] == "validation_failed"


def test_cleanup_failure_preserves_the_agent_error_and_records_it(project, monkeypatch):
    from sadoc.gitops import GitError

    worker, git, session = project
    session.report = PiError("endpoint unavailable")

    def fail_cleanup(*args, **kwargs):
        raise GitError("cannot remove generated files")

    monkeypatch.setattr(git, "clean", fail_cleanup)
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "agent_failed"
    assert "endpoint unavailable" in result["notes"]
    assert "cannot remove generated files" in result["notes"]
    assert worker.state.setup("alice/repo")["status"] == "agent_failed"
    assert worker.verify_command("alice/repo") is None


def test_failed_final_cleanup_cannot_cache_a_successful_recipe(project, monkeypatch):
    from sadoc.gitops import GitError

    worker, git, session = project
    clean = git.clean
    calls = 0

    def fail_final_cleanup(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise GitError("cannot reset the checkout")
        clean(*args, **kwargs)

    monkeypatch.setattr(git, "clean", fail_final_cleanup)
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "cleanup_failed"
    assert "cannot reset the checkout" in result["notes"]
    assert worker.state.setup("alice/repo")["status"] == "cleanup_failed"
    assert worker.verify_command("alice/repo") is None


def test_session_close_failure_still_cleans_the_checkout(project):
    worker, git, session = project
    session.report = PiError("endpoint unavailable")

    def fail_close(self):
        raise OSError("cannot close agent process")

    session.close = fail_close
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "agent_failed"
    assert "endpoint unavailable" in result["notes"]
    assert "cannot close agent process" in result["notes"]
    assert not (git.path / "artifact").exists()


def test_new_run_retries_failed_discovery_without_a_source_change(project):
    worker, git, session = project
    session.report = PiError("endpoint unavailable")
    assert worker.ensure_build_setup("alice", "repo", "main", git)["status"] == "agent_failed"
    session.report = REPORT
    next_run = Worker(worker.cfg, worker.gh, worker.state)
    assert next_run.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    assert next_run.verify_command("alice/repo") is not None
    assert len(session.prompts) == 2


def commit_build_inputs(git):
    git.stage_all()
    git._run("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "inputs")


def test_cache_survives_unrelated_source_test_and_doc_changes(project):
    worker, git, session = project
    session.report = REPORT + "\nINPUTS: []"
    first = worker.ensure_build_setup("alice", "repo", "main", git)
    (git.path / "app.py").write_text('print("new source")\n')
    (git.path / "test_app.py").write_text("def test_app(): assert True\n")
    (git.path / "CHANGELOG.md").write_text("New release\n")
    commit_build_inputs(git)
    next_run = Worker(worker.cfg, worker.gh, worker.state)
    cached = next_run.ensure_build_setup("alice", "repo", "main", git)
    assert cached["fingerprint"] == first["fingerprint"]
    assert len(session.prompts) == 1
    assert worker.state.setup("alice/repo")["build_inputs"] == "[]"


@pytest.mark.parametrize(
    "path",
    [
        "package.json",
        "packages/backend/pyproject.toml",
        ".github/workflows/ci.yml",
        ".tool-versions",
        "scripts/check.sh",
        "app/vite.config.ts",
        "crates/core/build.rs",
        "ruff.toml",
        "Makefile.am",
        "cmake/toolchain.cmake",
    ],
)
@pytest.mark.parametrize("change", ["add", "edit", "delete"])
def test_build_config_changes_refresh_cached_recipe(project, path, change):
    worker, git, session = project
    session.report = REPORT + "\nINPUTS: []"
    file = git.path / path
    file.parent.mkdir(parents=True, exist_ok=True)
    if change != "add":
        file.write_text("old configuration\n")
        commit_build_inputs(git)
    worker.ensure_build_setup("alice", "repo", "main", git)
    if change == "delete":
        file.unlink()
    else:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("new configuration\n")
    commit_build_inputs(git)
    assert worker.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    assert len(session.prompts) == 2


@pytest.mark.parametrize("change", ["add", "delete"])
def test_a_lockfile_appearing_or_going_refreshes_cached_recipe(project, change):
    """A lockfile records what was resolved, so its content is not the recipe."""
    worker, git, session = project
    session.report = REPORT + "\nINPUTS: []"
    file = git.path / "pnpm-lock.yaml"
    if change == "delete":
        file.write_text("lockfileVersion: '9.0'\n")
        commit_build_inputs(git)
    worker.ensure_build_setup("alice", "repo", "main", git)
    if change == "delete":
        file.unlink()
    else:
        file.write_text("lockfileVersion: '9.0'\n")
    commit_build_inputs(git)
    assert worker.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    assert len(session.prompts) == 2


def test_a_lockfile_changing_content_keeps_the_cached_recipe(project):
    """Resolving different versions does not change how the project is built."""
    worker, git, session = project
    session.report = REPORT + "\nINPUTS: []"
    file = git.path / "pnpm-lock.yaml"
    file.write_text("lockfileVersion: '9.0'\n")
    commit_build_inputs(git)
    worker.ensure_build_setup("alice", "repo", "main", git)
    file.write_text("lockfileVersion: '9.0'\npackages:\n  react@19.0.0: {}\n")
    commit_build_inputs(git)
    assert worker.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    assert len(session.prompts) == 1


def test_custom_build_inputs_and_new_files_in_watched_directories_refresh(project):
    worker, git, session = project
    (git.path / "automation").mkdir()
    (git.path / "automation" / "driver.py").write_text("old driver")
    (git.path / "recipe.py").write_text("old recipe")
    commit_build_inputs(git)
    session.report = REPORT + '\nINPUTS: ["automation/", "recipe.py"]'
    worker.ensure_build_setup("alice", "repo", "main", git)
    (git.path / "recipe.py").write_text("new recipe")
    commit_build_inputs(git)
    next_run = Worker(worker.cfg, worker.gh, worker.state)
    next_run.ensure_build_setup("alice", "repo", "main", git)
    (git.path / "automation" / "new_step.py").write_text("new step")
    commit_build_inputs(git)
    next_run.ensure_build_setup("alice", "repo", "main", git)
    assert len(session.prompts) == 3


def test_missing_input_list_keeps_conservative_fallback(project):
    worker, git, session = project
    worker.ensure_build_setup("alice", "repo", "main", git)
    (git.path / "unconventional.py").write_text("changed")
    commit_build_inputs(git)
    worker.ensure_build_setup("alice", "repo", "main", git)
    assert len(session.prompts) == 2


@pytest.mark.parametrize(
    "inputs",
    ["not-json", '"file.py"', "[42]", '["../outside"]', '["/absolute"]', '["scripts/*.py"]'],
)
def test_invalid_build_inputs_are_not_cached_as_success(project, inputs):
    worker, git, session = project
    session.report = REPORT + "\nINPUTS: " + inputs
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "invalid_report"
    assert "INPUTS" in result["notes"]
    assert worker.verify_command("alice/repo") is None


def test_network_policy_change_refreshes_recipe(project):
    worker, git, session = project
    session.report = REPORT + "\nINPUTS: []"
    worker.ensure_build_setup("alice", "repo", "main", git)
    worker.cfg.allow_network = False
    worker.ensure_build_setup("alice", "repo", "main", git)
    assert len(session.prompts) == 2


def test_watched_symlink_tracks_its_target(project):
    worker, git, session = project
    (git.path / "driver.py").write_text("old driver")
    (git.path / "build.py").symlink_to("driver.py")
    commit_build_inputs(git)
    session.report = REPORT + '\nINPUTS: ["build.py"]'
    worker.ensure_build_setup("alice", "repo", "main", git)
    (git.path / "driver.py").write_text("new driver")
    commit_build_inputs(git)
    worker.ensure_build_setup("alice", "repo", "main", git)
    assert len(session.prompts) == 2


@pytest.mark.parametrize("inputs", ["[]", '["scripts/check.py"]'])
def test_script_directory_symlinks_track_custom_target_files(project, inputs):
    worker, git, session = project
    (git.path / "automation").mkdir()
    (git.path / "automation" / "check.py").write_text("old script")
    (git.path / "scripts").symlink_to("automation", target_is_directory=True)
    commit_build_inputs(git)
    session.report = REPORT + "\nINPUTS: " + inputs
    worker.ensure_build_setup("alice", "repo", "main", git)
    (git.path / "automation" / "check.py").write_text("new script")
    commit_build_inputs(git)
    worker.ensure_build_setup("alice", "repo", "main", git)
    assert len(session.prompts) == 2


def test_symlink_parent_components_resolve_after_intermediate_symlinks(project):
    worker, git, session = project
    (git.path / "custom" / "nested").mkdir(parents=True)
    (git.path / "custom" / "nested" / "keep").write_text("tracked directory")
    (git.path / "custom" / "driver.py").write_text("old driver")
    (git.path / "alias").symlink_to("custom/nested", target_is_directory=True)
    (git.path / "build.py").symlink_to("alias/../driver.py")
    commit_build_inputs(git)
    session.report = REPORT + '\nINPUTS: ["build.py"]'
    worker.ensure_build_setup("alice", "repo", "main", git)
    (git.path / "custom" / "driver.py").write_text("new driver")
    commit_build_inputs(git)
    worker.ensure_build_setup("alice", "repo", "main", git)
    assert len(session.prompts) == 2


@pytest.mark.parametrize("target", ["build.py", "../external", "/opt/build.py"])
def test_unresolvable_symlinks_use_conservative_cache_invalidation(project, target):
    worker, git, session = project
    (git.path / "build.py").symlink_to(target)
    commit_build_inputs(git)
    session.report = REPORT + '\nINPUTS: ["build.py"]'
    worker.ensure_build_setup("alice", "repo", "main", git)
    (git.path / "app.py").write_text("new source")
    commit_build_inputs(git)
    worker.ensure_build_setup("alice", "repo", "main", git)
    assert len(session.prompts) == 2


def test_a_working_recipe_is_not_blocked_by_listed_toolchain(project):
    """A model may list what the build needs and still have a working recipe.

    PREREQUISITES is for requirements the sandbox could not meet. Treating any
    non-empty field as blocking threw away recipes that had been verified.
    """
    worker, git, session = project
    session.report = (
        "STATUS: ready\n"
        "SETUP: export BUILD_MARKER=ready\n"
        "VERIFY: printf should-not-run\n"
        "PREREQUISITES: Go 1.26.0 and Bun, both already installed in the sandbox\n"
        "NOTES: verified\n"
    )
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "ok"
    assert worker.verify_command("alice/repo") is not None


def test_unmet_prerequisites_still_block_when_the_status_is_not_ready(project):
    worker, git, session = project
    session.report = (
        "STATUS: blocked\n"
        "VERIFY: printf should-not-run\n"
        "PREREQUISITES: libfoo-dev is missing and cannot be installed\n"
        "NOTES: cannot verify\n"
    )
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "blocked"
    assert worker.verify_command("alice/repo") is None


@pytest.mark.parametrize("report", [REPORT, PiError("pi prompt timed out")])
def test_discovery_diagnostics_are_persisted_even_on_failure(project, report):
    worker, git, session = project
    session.report = report
    session.diagnostics = lambda self: '{"tools":[{"command":"make check","output":"last output"}]}'
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["diagnostics"] == worker.state.setup("alice/repo")["diagnostics"]
    assert "last output" in result["diagnostics"]


def test_recipe_can_repair_toolchain_then_database_url(project):
    worker, git, session = project
    check_url = (
        shlex.quote(sys.executable)
        + " -c "
        + shlex.quote(
            "import os; from urllib.parse import urlsplit; "
            'assert urlsplit(os.environ["DATABASE_URL"]).hostname == "127.0.0.1", '
            '"invalid database URL"'
        )
    )
    bad = (
        "STATUS: ready\n"
        "SETUP: export DATABASE_URL='postgres://user:pass:127.0.0.1:5432/db'\n"
        f"VERIFY: {check_url}"
    )
    reports = iter(
        [
            "STATUS: ready\nVERIFY: echo missing-toolchain; false",
            bad,
            bad.replace("pass:127", "pass@127"),
        ]
    )

    def prompt(self, text, **kwargs):
        self.prompts.append(text)
        assert not (git.path / "artifact").exists()
        return TurnResult(text=next(reports), settled=True)

    session.prompt = prompt
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "ok", result["notes"]
    assert "missing-toolchain" in session.prompts[1]
    assert "invalid database URL" in session.prompts[2]
    assert "Attempt 3" in result["verify_output"]
    assert worker.run_verify(git, "alice/repo", session(cwd=git.path))[0]


def test_locked_npm_install_enforces_engines_before_tests(tmp_path):
    setup = 'npm() { echo "engine-strict=$npm_config_engine_strict"; return 1; }\nnpm ci'
    result = subprocess.run(
        _recipe_command(setup, "echo tests-ran"),
        shell=True,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"]},
    )
    assert result.returncode == 1
    assert result.stdout == "engine-strict=true\n"


def test_cached_npm_recipe_recovers_with_newer_node_without_reapplying_update(project, monkeypatch):
    worker, git, session = project
    baseline = '{"dependencies":{"widget":"1.0.0"}}'
    updated = '{"dependencies":{"widget":"2.0.0"}}'
    manifest = git.path / "package.json"
    manifest.write_text(baseline)
    (git.path / "Dockerfile").write_text("FROM node:22.22-alpine\n")
    git.stage_all()
    git._run(
        "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Node pins"
    )

    session.report = """STATUS: ready
SETUP:
```bash
npm() {
    if grep -q '2.0.0' package.json && [[ "$npm_config_engine_strict" == true ]]; then
        echo 'npm error code EBADENGINE' >&2
        echo 'npm error engine Not compatible with your version of node/npm: widget@2.0.0' >&2
        echo 'npm error notsup Required: {"node":">=22.22.2"}' >&2
        echo 'npm error notsup Actual: {"node":"v22.14.0"}' >&2
        return 1
    fi
}
npm ci
```
VERIFY: test -s package.json
INPUTS: []
"""
    worker.ensure_build_setup("alice", "repo", "main", git)
    assert worker.state.setup("alice/repo")["status"] == "ok"
    latest = Mock(return_value="22.22.3")
    monkeypatch.setattr("sadoc.toolchains.toolchain_releases.latest", latest)
    events = []

    def prompt(self, text, **kwargs):
        if "## Breaking updates to assess" in text:
            return TurnResult(text="Assess widget APIs after update.", settled=True)
        if "## Updates to apply" in text:
            events.append("bump")
            manifest.write_text(updated)
            return TurnResult(text="Updated widget.", settled=True)
        assert "Use exactly Node 22.22.3" in text
        assert "widget@2.0.0" in text
        assert self.cwd != git.path
        assert (self.cwd / "package.json").read_text() == baseline
        assert manifest.read_text() == updated
        events.append("recover")
        return TurnResult(
            text="""STATUS: ready
SETUP:
```bash
node() { echo v22.22.3; }
npm() { test "$npm_config_engine_strict" = true; }
npm ci
```
VERIFY: true
INPUTS: []
""",
            settled=True,
        )

    session.prompt = prompt
    update = Update(
        repo="alice/repo",
        manifest="package.json",
        ecosystem="npm",
        name="widget",
        section="dependencies",
        kind="runtime",
        current="1.0.0",
        latest="2.0.0",
        bump_kind="major",
        constraint="1.0.0",
    )
    outcome = worker.process_repo("alice", "repo", "A", [update], dry_run=True)
    assert outcome.status == "skipped", outcome.detail
    assert "would open PR" in outcome.detail
    assert events == ["bump", "recover"]
    latest.assert_called_once_with("node", "22.22")
    assert manifest.read_text() == updated
    assert worker.state.setup("alice/repo")["status"] == "ok"
    assert "v22.22.3" in worker.verify_command("alice/repo")
    assert worker.state.setup("alice/repo")["verify_command"] == "test -s package.json"


def _baseline_checks(*checks):
    return json.dumps(
        [
            {
                "command": command,
                "exit": code,
                "diagnostic": diagnostic,
                "version_command": "printf '%s\\n' checker-1.0",
                "version": "checker-1.0",
            }
            for command, code, diagnostic in checks
        ]
    )


@pytest.mark.parametrize(
    ("case", "status", "reason"),
    [
        ("omitted", "blocked", "omitted"),
        ("wrong_failure", "blocked", "diagnostic"),
        ("wrong_tool", "blocked", "toolchain"),
        ("setup_failed", "blocked", "setup"),
        ("missing", "blocked", "CHECKS"),
        ("repeat_failed", "blocked", "repeat"),
        ("green", "ok", "twice"),
        ("reproduced", "baseline_failed", "lint-drift"),
    ],
)
def test_baseline_discrepancy_keeps_required_check_evidence(project, case, status, reason):
    worker, git, session = project
    lint = "bash lint.sh"
    later = "echo tests passed"
    contents = {
        "wrong_failure": "echo unrelated; exit 101",
        "reproduced": "echo lint-drift; exit 101",
        "repeat_failed": "if test -f artifact; then exit 2; fi; touch artifact",
    }.get(case, "true")
    (git.path / "lint.sh").write_text(contents)
    git.commit("add lint check")
    checks = _baseline_checks((lint, 101, "lint-drift"), (later, 0, ""))
    if case == "wrong_tool":
        checks = checks.replace('"version": "checker-1.0"', '"version": "checker-2.0"')
    session.report = (
        "STATUS: baseline_failed\n"
        + ("SETUP: exit 101\n" if case == "setup_failed" else "")
        + "VERIFY:\n```bash\n"
        + ("" if case == "omitted" else lint + "\n")
        + later
        + "\n```\nNOTES: lint-drift on the unchanged branch\n"
        + ("" if case == "missing" else "CHECKS: " + checks)
    )
    setup = worker.ensure_build_setup("alice", "repo", "main", git)
    assert setup["status"] == status
    assert reason.lower() in setup["notes"].lower()
    saved = worker.state.setup("alice/repo")
    if case not in {"missing", "omitted"}:
        for item in (lint, later, "checker-1.0", "101", "lint-drift"):
            assert item in saved["baseline_evidence"]
    assert bool(worker.verify_command("alice/repo")) == (case == "green")


@pytest.mark.parametrize(
    "override",
    [
        "export PNPM_CONFIG_STRICT_DEP_BUILDS=false",
        "pnpm install --frozen-lockfile --config.strict-dep-builds=false",
    ],
)
def test_ci_strict_build_override_invalidates_new_and_cached_recipe(project, override):
    worker, git, session = project
    worker.ensure_build_setup("alice", "repo", "main", git)
    with worker.state.tx() as c:
        c.execute("UPDATE repo_setup SET setup_command=?", (override,))
    assert worker.verify_command("alice/repo") is None
    session.report = f"STATUS: ready\nSETUP: {override}\nVERIFY: true"
    # Simulate the following run loading the recipe and attempting discovery.
    worker._setup_attempts.clear()
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] != "ok"
    assert "strict" in result["notes"].lower()


def test_discovery_validates_recipe_with_staged_release_inputs(project):
    import hashlib

    from sadoc.config import parse

    worker, git, session = project
    data = b"fixture bytes"
    owner_repo = "alice/repo"
    cfg = parse(
        f'[[repos."{owner_repo}".release_inputs]]\n'
        'tag = "v1"\nasset = "fixture.tar.gz"\n'
        f'sha256 = "{hashlib.sha256(data).hexdigest()}"\n'
    )
    worker.cfg = cfg
    mounted = []

    def download(*args, **kwargs):
        from pathlib import Path

        Path(args[args.index("--output") + 1]).write_bytes(data)

    worker.gh.run.side_effect = download

    def init(self, cwd, release_inputs_dir, **kwargs):
        self.cwd = cwd
        self.inputs = release_inputs_dir
        mounted.append(release_inputs_dir)

    session.__init__ = init
    session.report = (
        'STATUS: ready\nSETUP: cat "$SADOC_RELEASE_INPUTS/fixture.tar.gz" > artifact\n'
        "VERIFY: grep -qx 'fixture bytes' artifact"
    )
    original = session.bash

    def bash(self, command, **kwargs):
        assert self.inputs.is_dir()
        return original(
            self,
            f"export SADOC_RELEASE_INPUTS={shlex.quote(str(self.inputs))}\n" + command,
            **kwargs,
        )

    session.bash = bash
    first = worker.ensure_build_setup("alice", "repo", "main", git)
    assert first["status"] == "ok", first["notes"]
    assert "fixture.tar.gz" in session.prompts[0]
    assert not mounted[0].exists()
    assert not (git.path / "artifact").exists()
    cached = worker.ensure_build_setup("alice", "repo", "main", git)
    assert cached["fingerprint"] == first["fingerprint"]
    worker.gh.run.assert_called_once()
    cfg.repos[owner_repo]["release_inputs"][0]["tag"] = "v2"
    refreshed = worker.ensure_build_setup("alice", "repo", "main", git)
    assert refreshed["status"] == "ok"
    assert refreshed["fingerprint"] != first["fingerprint"]
    assert worker.gh.run.call_count == 2


def test_release_input_fetch_failure_records_a_stable_actionable_incident(project):
    from sadoc.config import parse
    from sadoc.gh import GhError

    worker, git, session = project
    worker.cfg = parse(
        '[[repos."alice/repo".release_inputs]]\n'
        'tag = "v1"\nasset = "fixture.tar.gz"\n'
        f'sha256 = "{"0" * 64}"\n'
    )
    worker.gh.run.side_effect = GhError("secret signed URL")
    worker.gh.pr_list.return_value = []
    worker.notify = Mock()
    first = worker.process_repo("alice", "repo", "A", [])
    second = worker.process_repo("alice", "repo", "B", [])
    assert first.status == second.status == "failed"
    assert first.detail == "could not download release input alice/repo@v1/fixture.tar.gz"
    calls = [call.args[0] for call in worker.notify.call_args_list]
    assert len(calls) == 2
    assert {alert.incident_scope for alert in calls} == {"release inputs"}
    assert calls[0].dedupe_key == calls[1].dedupe_key
    assert not session.prompts


@pytest.mark.parametrize("second_plain", [False, True])
def test_ci_build_policy_checks_the_jobs_running_pnpm(project, second_plain):
    worker, git, session = project
    workflow = git.path / ".github/workflows/test.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "jobs:\n  test:\n    env:\n      PNPM_CONFIG_STRICT_DEP_BUILDS: 'false'\n"
        "    steps:\n      - run: pnpm install --frozen-lockfile\n"
        + (
            "  strict:\n    steps:\n      - run: pnpm install --frozen-lockfile\n"
            if second_plain
            else ""
        )
    )
    git.commit("configure the CI pnpm policy")
    session.report = (
        "STATUS: ready\nSETUP: export PNPM_CONFIG_STRICT_DEP_BUILDS=false\nVERIFY: true"
    )
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert (result["status"] == "ok") == (not second_plain)
    assert worker.run_verify(git, "alice/repo", session(cwd=git.path))[0] == (not second_plain)


def test_pnpm_diagnostic_is_not_a_recipe_override(project):
    worker, git, session = project
    (git.path / "lint.sh").write_text(
        "echo 'do not set PNPM_CONFIG_STRICT_DEP_BUILDS=false'; exit 2"
    )
    git.commit("add policy check")
    command = "bash lint.sh"
    session.report = "STATUS: baseline_failed\nVERIFY: bash lint.sh\nCHECKS: " + _baseline_checks(
        (command, 2, "do not set PNPM_CONFIG_STRICT_DEP_BUILDS=false")
    )
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "baseline_failed"


def test_toolchain_preflight_uses_ci_policy_after_recipe_export(project):
    worker, git, session = project
    workflow = git.path / ".github/workflows/test.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("jobs:\n  test:\n    steps:\n      - run: pnpm install --frozen-lockfile\n")
    pnpm = git.path / "pnpm"
    pnpm.write_text(
        "#!/bin/sh\n"
        "test \"$*\" = 'install --frozen-lockfile' || exit 99\n"
        'test "${PNPM_CONFIG_STRICT_DEP_BUILDS:-true}" = false && exit 0\n'
        "echo ERR_PNPM_IGNORED_BUILDS >&2\nexit 1\n"
    )
    pnpm.chmod(0o755)
    git.commit("declare plain frozen install in CI")
    # SETUP obtains its environment from a script. The independent preflight
    # must exercise CI's install even without a literal false in the recipe.
    worker.state.record_setup(
        "alice/repo",
        "true",
        setup_command='export PATH="$PWD:$PATH"; export PNPM_CONFIG_STRICT_DEP_BUILDS=$(printf false)',
    )
    plan = {"scope": ".", "tool": "pnpm", "pins": [], "lockfiles": ["pnpm-lock.yaml"]}
    ok, output = worker.run_verify(
        git, "alice/repo", session(cwd=git.path), [Mock(toolchain_plan=plan)]
    )
    assert not ok
    assert "ERR_PNPM_IGNORED_BUILDS" in output


def test_blocked_setup_is_reused_until_repo_config_protocol_or_ttl_changes(project, monkeypatch):
    worker, git, session = project
    worker.cfg.allow_containers = True
    session.report = (
        "STATUS: blocked\nVERIFY: NONE\nPREREQUISITES: missing private fixture\nNOTES: cannot build"
    )
    first = worker.ensure_build_setup("alice", "repo", "main", git)
    assert first["status"] == "blocked"
    assert len(session.prompts) == 1

    # A fresh worker (or reset_discovery between service jobs) reuses the cached block.
    next_run = Worker(worker.cfg, worker.gh, worker.state)
    second = next_run.ensure_build_setup("alice", "repo", "main", git)
    assert second["status"] == "blocked"
    assert len(session.prompts) == 1

    # Upgrading the host recipe protocol invalidates the cached block immediately.
    monkeypatch.setattr("sadoc.buildcache.RECIPE_PROTOCOL", 99)
    third = next_run.ensure_build_setup("alice", "repo", "main", git)
    assert third["status"] == "blocked"
    assert len(session.prompts) == 2

    # Any repository change invalidates the cached block immediately.
    (git.path / "fixture.dat").write_text("added")
    commit_build_inputs(git)
    session.report = REPORT
    fourth = next_run.ensure_build_setup("alice", "repo", "main", git)
    assert fourth["status"] == "ok"
    assert len(session.prompts) == 3


def test_blocked_discovery_without_blocker_ids_deduplicates_alerts_across_retries(project):
    from sadoc import notify

    worker, git, session = project
    backend = Mock()
    backend.send.return_value = "msg-1"
    worker.notifier = notify.Notifier(backend, state=worker.state, to=["a@b.c"])
    worker._analyze_failure = lambda alert: alert
    worker.gh.pr_list.return_value = []
    session.report = "STATUS: fixture_missing\nNOTES: Missing private fixture local/data.gridset"

    first = worker.process_repo("alice", "repo", "A", [])
    assert first.status == "failed"
    assert backend.send.call_count == 1

    # Re-running against the unchanged repository reuses the blocked cache and does not re-email.
    worker.reset_discovery()
    second = worker.process_repo("alice", "repo", "A", [])
    assert second.status == "failed"
    assert backend.send.call_count == 1
    assert len(session.prompts) == 2  # initial + single fixture_missing retry only


def test_cached_blocked_setup_preserves_blocker_ids_for_incident_dedupe(project):
    from sadoc import notify

    worker, git, session = project
    backend = Mock()
    backend.send.return_value = "msg-1"
    worker.notifier = notify.Notifier(backend, state=worker.state, to=["a@b.c"])
    worker._analyze_failure = lambda alert: alert
    worker.gh.pr_list.return_value = []
    session.report = (
        "STATUS: blocked\n"
        "VERIFY: NONE\n"
        "PREREQUISITES: missing private fixture\n"
        "BLOCKER_IDS: fixture:local-gridset\n"
        "NOTES: Missing private fixture"
    )

    first = worker.process_repo("alice", "repo", "A", [])
    assert first.status == "failed"
    assert backend.send.call_count == 1
    assert worker.state.setup("alice/repo")["blocker_ids"] == "fixture:local-gridset"

    worker.reset_discovery()
    second = worker.process_repo("alice", "repo", "A", [])
    assert second.status == "failed"
    assert backend.send.call_count == 1
    assert len(session.prompts) == 1


@pytest.fixture
def publications(project):
    """The checkout only signals interest. GitHub serves the approved snapshot."""
    import base64
    import hashlib

    worker, git, session = project
    worker.cfg.owner = "alice"
    (git.path / "help").mkdir()
    (git.path / "help/publication.json").write_text("untrusted PR content")
    (git.path / "package.json").write_text('{"scripts":{"help:release-inputs":"exit 1"}}')
    git.commit("Request help assets")
    digest = hashlib.sha256(b"approved").hexdigest()
    pin = {"assetName": "first.json.gz", "releaseTag": "v1", "sha256": digest}
    documents = {
        "package.json": {"scripts": {"help:release-inputs": "ignored"}},
        "help/publication.json": {
            "guides": {"a": {"status": "published", "bundle": pin}, "b": {"status": "draft"}}
        },
        "src/lib/help/another-publication.json": {
            "status": "published",
            "bundle": {**pin, "assetName": "second.json.gz"},
        },
    }
    blobs = {}

    def api(endpoint, **kwargs):
        if endpoint == "repos/alice/repo/commits" and kwargs == {"per_page": 1}:
            return [{"sha": "a" * 40}]
        if endpoint == "repos/alice/repo/git/trees/" + "a" * 40 + "?recursive=1":
            tree = []
            for path, doc in documents.items():
                data = json.dumps(doc).encode()
                sha = hashlib.sha1(data).hexdigest()
                blobs[sha] = base64.b64encode(data).decode()
                tree.append({"mode": "100644", "path": path, "sha": sha, "size": len(data)})
            return {"tree": tree, "truncated": False}
        prefix = "repos/alice/repo/git/blobs/"
        assert endpoint.startswith(prefix)
        return {"encoding": "base64", "content": blobs[endpoint[len(prefix) :]]}

    def download(*args, **kwargs):
        from pathlib import Path

        assert args[args.index("--repo") + 1] == "github.com/alice/repo"
        Path(args[args.index("--output") + 1]).write_bytes(b"approved")

    worker.gh.repo_info.return_value = {"full_name": "alice/repo"}
    worker.gh.api.side_effect = api
    worker.gh.run.side_effect = download
    return documents, pin


def test_default_branch_pins_refresh_discovery_and_ignore_pr_content(project, publications):
    worker, git, session = project
    documents, pin = publications
    first = worker.ensure_build_setup("alice", "repo", "main", git)
    assert first["status"] == "ok"
    assert "first.json.gz" in session.prompts[0] and "second.json.gz" in session.prompts[0]
    assert worker.gh.run.call_count == 2
    assert worker.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    assert len(session.prompts) == 1
    pin["releaseTag"] = "v2"
    refreshed = worker.ensure_build_setup("alice", "repo", "main", git)
    assert refreshed["status"] == "ok"
    assert refreshed["fingerprint"] != first["fingerprint"]
    assert len(session.prompts) == 2
    assert worker.gh.run.call_args_list[2].args[2] == "v2"


@pytest.mark.parametrize(
    "bad",
    [
        {"assetName": "../secret"},
        {"releaseTag": "--help"},
        {"sha256": "bad"},
        {"repository": "alice/other"},
        {"assetName": "second.json.gz"},
    ],
)
def test_invalid_publication_blocks_before_any_download(project, publications, bad):
    worker, git, session = project
    _, pin = publications
    pin.update(bad)
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "blocked"
    assert "release" in result["notes"]
    assert not session.prompts
    worker.gh.run.assert_not_called()


def test_checkout_cannot_enable_release_downloads_on_its_own(project, publications):
    worker, git, session = project
    documents, _ = publications
    documents["package.json"] = {}
    assert worker.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    worker.gh.run.assert_not_called()


def test_only_configured_owners_can_discover_assets(project, publications):
    worker, git, session = project
    worker.cfg.owner = "other"
    assert worker.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    worker.gh.api.assert_not_called()
    worker.gh.run.assert_not_called()


def test_operator_can_migrate_fixed_pins_without_changing_old_workers(project, publications):
    worker, git, session = project
    _, pin = publications
    settings = {"release_inputs": [{"tag": "old", "asset": "fixed", "sha256": pin["sha256"]}]}
    worker.cfg.repos["alice/repo"] = settings
    worker.ensure_build_setup("alice", "repo", "main", git)
    assert "fixed" in session.prompts[0]
    worker.gh.api.assert_not_called()
    settings["auto_release_inputs"] = True
    worker.ensure_build_setup("alice", "repo", "main", git)
    assert "second.json.gz" in session.prompts[-1]
    assert settings["release_inputs"][0]["asset"] == "fixed"


def test_moved_repo_cannot_supply_private_inputs(project, publications):
    worker, git, session = project
    worker.gh.repo_info.return_value = {"full_name": "other/repo"}
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "blocked"
    assert "repository" in result["notes"]
    worker.gh.run.assert_not_called()


def test_input_discovery_failure_does_not_cache_or_leak(project, publications):
    from sadoc.gh import GhError

    worker, git, session = project
    api = worker.gh.api.side_effect
    worker.gh.api.side_effect = GhError("secret signed URL")
    blocked = worker.ensure_build_setup("alice", "repo", "main", git)
    assert blocked["status"] == "blocked"
    assert "secret" not in str(blocked)
    assert not session.prompts
    worker.gh.api.side_effect = api
    assert worker.ensure_build_setup("alice", "repo", "main", git)["status"] == "ok"
    assert "first.json.gz" in session.prompts[0]


def test_auto_inputs_bypass_cached_block_and_freeze_during_job(project, publications):
    from sadoc.release_inputs import stage

    worker, git, session = project
    _, pin = publications
    repo = "alice/repo"
    worker.cfg.repos[repo] = {"auto_release_inputs": False}
    session.report = "STATUS: blocked\nPREREQUISITES: private help assets"
    assert worker.ensure_build_setup("alice", "repo", "main", git)["status"] == "blocked"
    worker.gh.api.assert_not_called()
    worker.cfg.repos.clear()
    session.report = REPORT
    with stage(worker.cfg, worker.gh, repo, git.path) as root:
        assert (root / "second.json.gz").read_bytes() == b"approved"
        pin["sha256"] = "0" * 64
        result = worker.ensure_build_setup("alice", "repo", "main", git)
        assert result["status"] == "ok"
        assert worker.gh.run.call_count == 2
    assert not root.exists()
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "blocked"
    assert "SHA-256" in result["notes"]


@pytest.mark.parametrize("issue", ["symlink", "oversized", "truncated"])
def test_discovery_rejects_unsafe_or_incomplete_trees(project, publications, issue):
    worker, git, session = project
    api = worker.gh.api.side_effect

    def unsafe_tree(endpoint, **kwargs):
        response = api(endpoint, **kwargs)
        if "/git/trees/" in endpoint:
            entry = next(
                item for item in response["tree"] if item["path"] == "help/publication.json"
            )
            if issue == "symlink":
                entry["mode"] = "120000"
            elif issue == "oversized":
                entry["size"] = 1024 * 1024 + 1
            else:
                response["truncated"] = True
        return response

    worker.gh.api.side_effect = unsafe_tree
    result = worker.ensure_build_setup("alice", "repo", "main", git)
    assert result["status"] == "blocked"
    assert not session.prompts
    worker.gh.run.assert_not_called()
