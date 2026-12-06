"""Exercise the run command with local checkouts and a fake pi provider."""

import json
import sys
from contextlib import closing
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event, Lock
from unittest.mock import Mock

import pytest

from sadoc import cli, report, workspaces
from sadoc.config import ConfigError, load
from sadoc.detect import Update
from sadoc.gitops import Git
from sadoc.pipeline import JobResult, Worker
from sadoc.piworker import PiSession, TurnResult
from sadoc.state import State


@pytest.mark.parametrize(
    "section,workers,strict",
    [
        ("", 1, False),
        ("workers = 1", 1, False),
        ("workers = 2\nrequire_slots = true", 2, True),
        ("workers = 3", 3, False),
    ],
)
def test_run_options(tmp_path, section, workers, strict):
    path = tmp_path / "config.toml"
    path.write_text("[run]\n" + section)
    cfg = load(path)
    assert (cfg.run_workers, cfg.run_require_slots) == (workers, strict)


@pytest.mark.parametrize(
    "section",
    [
        "run = 2",
        "[run]\nworkers = 0",
        "[run]\nworkers = 4",
        "[run]\nworkers = true",
        "[run]\nworkers = 2.0",
        '[run]\nworkers = "2"',
        '[run]\nrequire_slots = "yes"',
    ],
)
def test_invalid_run_options(tmp_path, section):
    path = tmp_path / "config.toml"
    path.write_text(section)
    with pytest.raises(ConfigError, match="run"):
        load(path)


@pytest.fixture
def run_command(tmp_path, monkeypatch, capsys):
    gh = Mock()
    gh.api.return_value = []
    gh.default_branch.return_value = "main"
    gh.pr_list.return_value = []
    gh.api_paginate.return_value = []
    monkeypatch.setattr(cli, "Gh", lambda: gh)
    monkeypatch.setattr(cli, "_model_reachable", lambda _: True)
    monkeypatch.setattr(cli, "_model_slots", lambda _: 3)
    config = tmp_path / "config.toml"
    db = tmp_path / "state.db"
    workdir = tmp_path / "work"
    agent_dir = tmp_path / "agent"

    def run(repos, *, settings="[run]\nworkers = 2", dry_run=False, max_prs=None, deadline=None):
        entries = [{"owner": "o", "name": name, "repo": f"o/{name}"} for name in repos]
        monkeypatch.setattr(cli.detect, "resolve_scope", lambda *_: entries)

        def detect(_self, owner, repo, _branch):
            return [
                Update(
                    repo=f"{owner}/{repo}",
                    ecosystem="pypi" if name == "two" else "npm",
                    name=name,
                    section="dependencies",
                    kind="runtime",
                    manifest="two/requirements.txt" if name == "two" else "one/package.json",
                    current="1.0.0",
                    latest="1.1.0",
                    bump_kind="minor",
                    constraint="^1.0.0",
                )
                for name in repos[repo]
            ]

        monkeypatch.setattr(Worker, "detect_repo", detect)
        config.write_text(
            f'workdir = "{workdir}"\nagent_dir = "{agent_dir}"\n'
            f'report_dir = "{tmp_path / "reports"}"\ndisable_dependabot = false\n'
            f"{settings}\n"
            '[models.bump]\nmodel = "mock-bump"\nreasoning_effort = "low"\n'
            + "\n".join(f'[repos."o/{name}"]\nverify = "true"' for name in repos)
        )
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "sadoc",
                "--config",
                str(config),
                "--db",
                str(db),
                *(["--dry-run"] if dry_run else []),
                "run",
                "--json",
                *([] if max_prs is None else ["--max-prs", str(max_prs)]),
                *([] if deadline is None else ["--deadline", str(deadline)]),
            ],
        )
        rc = cli.main()
        output = capsys.readouterr().out
        logs, separator, results = output.partition("\n[\n")
        return rc, logs, json.loads(separator + results) if separator else []

    return run, gh, db, workdir


def test_pool_dry_run_priority_repo_exclusion_and_failure(run_command, monkeypatch):
    run, gh, db, workdir = run_command
    first_pair = Barrier(2, timeout=10)
    second_in_verify = Event()
    third_in_pi = Event()
    lock = Lock()
    active = set()
    sessions = {}

    def clone(git, url, branch):
        repo = url.removesuffix(".git").split("/")[-1]
        git.path.mkdir()
        git._run("init", "-b", branch)
        git._run("config", "user.name", "Test")
        git._run("config", "user.email", "test@example.com")
        (git.path / "one").mkdir()
        (git.path / "one/package.json").write_text('{"dependencies":{"one":"^1.0.0"}}\n')
        (git.path / "two").mkdir()
        (git.path / "two/requirements.txt").write_text("two==1.0.0\n")
        git.commit(f"initial {repo}")

    class FakePi(PiSession):
        def start(self):
            self._write_models_json()
            assert self.model.reasoning_effort == "low"

        def prompt(self, text, **kwargs):
            assert kwargs["timeout"] == 120
            assert kwargs["idle_timeout"] == 30
            repo = self.cwd.rsplit("__", 1)[1]
            [name] = [name for name in ("one", "two") if f"| `{name}` |" in text]
            self.job = (repo, name)
            with lock:
                assert repo not in active
                active.add(repo)
                sessions[self.job] = (self._session_id, self.agent_dir, self.model.model)
            if self.job in {("a", "one"), ("b", "one")}:
                first_pair.wait()
            if self.job == ("a", "one"):
                assert second_in_verify.wait(timeout=10)
                with pytest.raises(workspaces.WorkspaceError, match="in use"):
                    workspaces.recover(workdir)
                raise TimeoutError("mock provider timed out")
            if self.job == ("a", "two"):
                third_in_pi.set()
            path = Path(self.cwd) / (
                "one/package.json" if name == "one" else "two/requirements.txt"
            )
            path.write_text(path.read_text().replace("1.0.0", "1.1.0"))
            return TurnResult(text="updated", settled=True)

        def bash(self, command, timeout):
            if self.job == ("b", "one"):
                second_in_verify.set()
                assert third_in_pi.wait(timeout=10)
            return {"success": True, "data": {"exitCode": 0}}

        def close(self):
            with lock:
                active.remove(self.job[0])

    monkeypatch.setattr(Git, "clone", clone)
    monkeypatch.setattr("sadoc.pipeline.PiSession", FakePi)
    rc, logs, results = run(
        {"b": ["one"], "a": ["one", "two"], "c": ["one"]},
        settings="[run]\nworkers = 2\n[timeouts]\nprompt_wall_clock = 120\nprompt_inactivity = 30",
        dry_run=True,
    )
    assert rc == 0
    assert [(r["repo"], r["status"]) for r in results] == [
        ("o/a", "failed"),
        ("o/a", "skipped"),
        ("o/b", "skipped"),
        ("o/c", "skipped"),
    ], results
    assert sessions["a", "one"][0].endswith("-w1")
    assert sessions["a", "two"][0].endswith("-w1")
    assert sessions["b", "one"][0].endswith("-w2")
    assert len({session for session, _, _ in sessions.values()}) == 4
    assert sessions["a", "one"][1] != sessions["b", "one"][1]
    assert {model for _, _, model in sessions.values()} == {"mock-bump"}
    assert "[w1] --- o/a tier A" in logs
    assert "[w2] --- o/b tier A" in logs
    assert "opened 0 PR(s)" in logs
    gh.open_pr.assert_not_called()
    with closing(State(db)) as state:
        assert sorted(row[0] for row in state.conn.execute("SELECT status FROM attempts")) == [
            "dry-run",
            "dry-run",
            "dry-run",
            "failed",
        ]
        assert "mock provider timed out" in report.build(state)


@pytest.mark.parametrize("max_prs", [None, 8])
def test_pool_budget_counts_submission_even_if_the_job_raises(run_command, monkeypatch, max_prs):
    run, _, db, _ = run_command
    lock = Lock()
    started = []
    first_pair = Barrier(2, timeout=5)

    def process(worker, owner, repo, tier, updates, **kwargs):
        with lock:
            started.append(repo)
        if repo in ("b", "c"):
            first_pair.wait()
        if repo == "a":
            raise TimeoutError("failed before submitting a PR")
        worker._job_progress.pr_submitted = True
        if repo == "b":
            worker._job_progress.attempt_id = worker.state.start_attempt("o/b", "tier_a")
            raise TimeoutError("GitHub response lost")
        return JobResult(repo=f"{owner}/{repo}", tier=tier, status="pr_opened")

    monkeypatch.setattr(Worker, "process_repo", process)
    rc, logs, results = run({name: ["one"] for name in "abcdefgh"}, max_prs=max_prs)
    assert rc == 0
    assert sorted(started) == list("abcdef")
    assert [result["status"] for result in results] == ["failed", "failed"] + ["pr_opened"] * 4
    assert "PR budget reached, stopping" in logs
    assert "opened 4 PR(s)" in logs
    with closing(State(db)) as state:
        assert [
            tuple(row)
            for row in state.conn.execute("SELECT repo, status FROM attempts ORDER BY repo")
        ] == [("o/a", "failed"), ("o/b", "failed")]


def test_pool_records_an_overlap_lookup_failure(run_command, monkeypatch):
    run, gh, db, _ = run_command
    gh.pr_list.side_effect = TimeoutError("GitHub lookup timed out")
    monkeypatch.setattr(Worker, "process_repo", Mock(side_effect=AssertionError("must skip")))
    rc, _, results = run({"a": ["one"]})
    assert rc == 0
    assert [result["status"] for result in results] == ["failed"]
    assert "could not verify open PR file overlap" in results[0]["detail"]
    Worker.process_repo.assert_not_called()
    with closing(State(db)) as state:
        assert "GitHub lookup timed out" in report.build(state)


def test_pool_finishes_active_groups_after_deadline(run_command, monkeypatch):
    run, _, _, _ = run_command
    expired = Event()
    both_started = Barrier(2, action=expired.set, timeout=5)
    clock = Mock()
    clock.time.side_effect = lambda: 11 if expired.is_set() else 10
    monkeypatch.setattr(cli, "time", clock)

    def process(worker, owner, repo, tier, updates, **kwargs):
        assert repo in ("a", "b")
        both_started.wait()
        return JobResult(repo=f"{owner}/{repo}", tier=tier, status="skipped")

    monkeypatch.setattr(Worker, "process_repo", process)
    rc, logs, results = run({"a": ["one"], "b": ["one"], "c": ["one"]}, deadline=11)
    assert rc == 0
    assert [(r["repo"], r["status"]) for r in results] == [
        ("o/a", "skipped"),
        ("o/b", "skipped"),
    ]
    assert "past the deadline for tonight, stopping" in logs


def test_one_worker_uses_legacy_order_and_logs(run_command, monkeypatch):
    run, _, _, _ = run_command
    monkeypatch.setattr(cli, "time", Mock(strftime=lambda *args: "01:00:00"))
    probe = Mock(side_effect=AssertionError("sequential runs do not probe slots"))
    monkeypatch.setattr(cli, "_model_slots", probe)

    def process(worker, owner, repo, tier, updates, **kwargs):
        return JobResult(
            repo=f"{owner}/{repo}", tier=tier, status="skipped", detail=updates[0].name
        )

    monkeypatch.setattr(Worker, "process_repo", process)
    repos = {"b": ["one"], "a": ["one", "two"]}
    explicit = run(repos, settings="[run]\nworkers = 1")
    assert explicit == run(repos, settings="")
    rc, logs, results = explicit
    assert rc == 0
    assert [r["detail"] for r in results] == ["one", "two", "one"]
    assert logs.splitlines() == [
        "[01:00:00] limits: wall=1800s inactivity=600s note=900s deadline=none",
        "[01:00:00] 2 repos have outdated dependencies",
        "[01:00:00] o/a: priority 2, 2 group(s)",
        "[01:00:00] --- o/a tier A: 1 updates (one/package.json)",
        "[01:00:00]     -> skipped one",
        "[01:00:00] --- o/a tier A: 1 updates (two/requirements.txt)",
        "[01:00:00]     -> skipped two",
        "[01:00:00] o/b: priority 1, 1 group(s)",
        "[01:00:00] --- o/b tier A: 1 updates (one/package.json)",
        "[01:00:00]     -> skipped one",
        "[01:00:00] opened 0 PR(s)",
    ]
    probe.assert_not_called()


@pytest.mark.parametrize(
    "slots,strict,expected", [(1, False, 0), (1, True, 1), (None, True, 1), (2, True, 0)]
)
def test_parallel_slot_check(run_command, monkeypatch, slots, strict, expected):
    run, _, _, _ = run_command
    probe = Mock(return_value=slots)
    monkeypatch.setattr(cli, "_model_slots", probe)
    rc, logs, _ = run({}, settings=f"[run]\nworkers = 2\nrequire_slots = {str(strict).lower()}")
    assert rc == expected
    assert ("[warning]" in logs) == (slots != 2 and not strict)
    probe.assert_called_once()


@pytest.mark.parametrize(
    "props,slots",
    [
        ({"total_slots": 4}, 4),
        ({"total_slots": True}, None),
        ({"total_slots": 0}, None),
        ({}, None),
    ],
)
def test_model_slots_reads_llama_props(monkeypatch, props, slots):
    request = Mock(return_value=BytesIO(json.dumps(props).encode()))
    monkeypatch.setattr("urllib.request.urlopen", request)
    assert cli._model_slots("http://localhost:8094/v1/") == slots
    request.assert_called_once_with("http://localhost:8094/props", timeout=10)


def test_slot_probe_accepts_truncated_response_as_unknown(monkeypatch):
    response = BytesIO()
    monkeypatch.setattr(response, "read", Mock(side_effect=IncompleteRead(b"")))
    monkeypatch.setattr("urllib.request.urlopen", Mock(return_value=response))
    assert cli._model_slots("http://localhost:8094/v1") is None


def test_strict_run_ignores_monitor_endpoints(run_command, monkeypatch):
    run, _, _, _ = run_command
    probe = Mock(side_effect=lambda url: 2 if url.endswith(":8080") else 1)
    monkeypatch.setattr(cli, "_model_slots", probe)
    rc, _, _ = run(
        {},
        settings="[run]\nworkers = 2\nrequire_slots = true\n"
        '[models.review]\nbase_url = "http://localhost:8090/v1"\n'
        '[models.fixci]\nbase_url = "http://localhost:8091/v1"\n',
    )
    assert rc == 0
    probe.assert_called_once_with("http://127.0.0.1:8080")


@pytest.mark.parametrize("workers", [1, 2])
def test_nightly_update_rechecks_only_known_candidates_when_scan_disabled(
    run_command, monkeypatch, workers
):
    from sadoc.run_catalog import RunCatalog

    run, gh, db, _ = run_command
    with closing(State(db)) as state:
        catalog = RunCatalog(state.conn)
        for repo in ["o/known", "o/new"]:
            catalog.set_override(repo, "scan", {"enabled": False})
        catalog.set_override("o/off", "update", {"enabled": False})
        state.record_dep(
            "o/known",
            {
                "manifest": "one/package.json",
                "name": "one",
                "ecosystem": "npm",
                "bump_kind": "minor",
            },
        )

    def process(worker, owner, repo, tier, updates, **kwargs):
        return JobResult(f"{owner}/{repo}", tier, "skipped", detail=updates[0].name)

    monkeypatch.setattr(Worker, "process_repo", process)
    rc, _, results = run(
        {"new": ["one"], "known": ["one", "two"], "off": ["one"]},
        settings=f"[run]\nworkers={workers}",
    )
    assert rc == 0
    assert [(r["repo"], r["detail"]) for r in results] == [("o/known", "one")]
    assert [call.args for call in gh.default_branch.call_args_list] == [("o", "known")]


def test_nightly_custom_report_runs_even_with_no_pr_budget(run_command, monkeypatch):
    from sadoc.run_catalog import RunCatalog

    run, _, db, _ = run_command
    with closing(State(db)) as state:
        catalog = RunCatalog(state.conn)
        catalog.set_override("o/a", "installation-guide", {"enabled": True})
        catalog.set_override("o/b", "installation-guide", {"enabled": True, "mode": "pr"})

    def execute(worker, entry, run, cycle, *, before_publish):
        assert entry["repo"] == "o/a"
        catalog = RunCatalog(worker.state.conn)
        assert catalog.claim("o/a", run["id"], cycle)
        catalog.finish("o/a", run["id"], cycle, {"status": "report"})
        return {"status": "report", "detail": "checked the instructions"}

    monkeypatch.setattr("sadoc.custom_runs.execute", execute)
    rc, _, results = run({"a": [], "b": []}, max_prs=0)
    assert rc == 0
    assert [(r["repo"], r["detail"]) for r in results] == [("o/a", "checked the instructions")]
    assert run({"a": [], "b": []}, max_prs=0)[2] == []


def test_nightly_custom_selection_reads_catalog_once_for_inactive_repos(tmp_path):
    from sadoc.config import Config
    from sadoc.run_catalog import RunCatalog

    with closing(State(tmp_path / "state.db")) as state:
        catalog = RunCatalog(state.conn)
        worker = Mock(state=state, cfg=Config())
        entries = [{"repo": f"org/app{i}"} for i in range(50)]
        statements = []
        state.conn.set_trace_callback(statements.append)
        assert cli._run_custom(worker, entries, catalog, "2026-03-10", 1, None) == ([], True)
        state.conn.set_trace_callback(None)
        assert len(statements) == 1


def test_custom_only_nightly_checks_base_model_without_dependency_pool_slots(
    run_command, monkeypatch
):
    from sadoc.run_catalog import RunCatalog

    run, _, db, _ = run_command
    with closing(State(db)) as state:
        catalog = RunCatalog(state.conn)
        catalog.set_override("o/a", "update", {"enabled": False})
        catalog.set_override("o/a", "installation-guide", {"enabled": True})
    slots = Mock(return_value=1)
    monkeypatch.setattr(cli, "_model_slots", slots)
    endpoints = []
    monkeypatch.setattr(cli, "_model_reachable", lambda url: endpoints.append(url) or True)
    monkeypatch.setattr("sadoc.custom_runs.execute", lambda *a, **kw: {"status": "report"})
    rc, _, results = run(
        {"a": []},
        settings='[run]\nworkers=2\nrequire_slots=true\n[models.migrate]\nbase_url="http://other/v1"',
    )
    assert rc == 0
    assert [r["status"] for r in results] == ["report"]
    assert endpoints == ["http://127.0.0.1:8080/v1"]
    slots.assert_not_called()


def test_nightly_scan_and_monitor_use_independent_repository_settings(tmp_path, monkeypatch):
    from sadoc.config import Config
    from sadoc.run_catalog import RunCatalog

    gh = Mock()
    gh.repo_tree.return_value = []
    args = cli.argparse.Namespace(json=False)
    entries = [{"owner": "o", "name": name, "repo": f"o/{name}"} for name in ("a", "b")]
    monkeypatch.setattr(cli.detect, "resolve_scope", lambda *_: entries)
    monkeypatch.setattr(Worker, "detect_repo", lambda *args: [])
    monkeypatch.setattr(Worker, "monitor_pr", lambda self, row: f"checked {row['number']}")
    with closing(State(tmp_path / "state.db")) as state:
        catalog = RunCatalog(state.conn)
        catalog.set_override("o/a", "scan", {"enabled": False})
        catalog.set_override("o/b", "monitor", {"enabled": False})
        for entry in entries:
            state.upsert_repo("o", entry["name"], in_scope=True)
            state.record_pr(entry["repo"], 1)
        assert cli.cmd_scan(args, Config(), gh, state) == 0
        assert cli.cmd_monitor(args, Config(), gh, state) == 0
        scanned = state.conn.execute("SELECT name FROM repos WHERE last_scan_at IS NOT NULL")
        assert [r[0] for r in scanned] == ["b"]
        assert [
            r[0]
            for r in state.conn.execute(
                "SELECT repo FROM events WHERE message='monitor #1: checked 1'"
            )
        ] == ["o/a"]


@pytest.mark.parametrize("workers", [1, 2])
def test_custom_pr_shares_budget_with_submitted_dependency_pr(run_command, monkeypatch, workers):
    from sadoc.run_catalog import RunCatalog

    run, _, db, _ = run_command
    with closing(State(db)) as state:
        RunCatalog(state.conn).set_override(
            "o/a", "installation-guide", {"enabled": True, "mode": "pr"}
        )

    def process(worker, owner, repo, tier, updates, *, group, before_publish):
        if before_publish:
            before_publish()
        if worker._job_progress:
            worker._job_progress.pr_submitted = True
        return JobResult(f"{owner}/{repo}", tier, "failed", detail="lost create response")

    monkeypatch.setattr(Worker, "process_repo", process)
    monkeypatch.setattr("sadoc.custom_runs.execute", lambda *a, **kw: pytest.fail("budget spent"))
    rc, _, results = run({"a": ["one"]}, settings=f"[run]\nworkers={workers}", max_prs=1)
    assert rc == 0
    assert [r["detail"] for r in results] == ["lost create response"]


def test_nightly_custom_cycle_uses_opening_date_across_dst_fold(run_command, monkeypatch):
    from datetime import datetime

    from sadoc.run_catalog import RunCatalog

    run, _, db, _ = run_command
    with closing(State(db)) as state:
        RunCatalog(state.conn).set_override("o/a", "installation-guide", {"enabled": True})
    instant = "2026-10-24T23:59:00+02:00"

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(instant).astimezone(tz)

    monkeypatch.setattr(cli, "datetime", Clock)
    calls = []

    def execute(worker, entry, run, cycle, *, before_publish):
        catalog = RunCatalog(worker.state.conn)
        assert catalog.claim(entry["repo"], run["id"], cycle)
        catalog.finish(entry["repo"], run["id"], cycle, {"status": "report"})
        calls.append(cycle)
        return {"status": "report"}

    monkeypatch.setattr("sadoc.custom_runs.execute", execute)
    settings = '[schedule]\nwindow="22:00-02:30"\n[service]\ntimezone="Europe/Warsaw"'
    assert run({"a": []}, settings=settings)[0] == 0
    # The first 02:45 precedes the second 02:30 closing boundary.
    instant = "2026-10-25T02:45:00+02:00"
    assert run({"a": []}, settings=settings)[2] == []
    instant = "2026-10-25T22:00:00+01:00"
    assert run({"a": []}, settings=settings)[0] == 0
    assert calls == ["2026-10-24", "2026-10-25"]


def test_pool_teardown_failure_withholds_custom_publication(run_command, monkeypatch):
    from sadoc.run_catalog import RunCatalog

    run, _, db, _ = run_command
    with closing(State(db)) as state:
        RunCatalog(state.conn).set_override(
            "o/a", "installation-guide", {"enabled": True, "mode": "pr"}
        )

    def publish(worker, owner, repo, tier, updates, **kwargs):
        worker._job_progress.pr_submitted = True
        return JobResult(f"{owner}/{repo}", tier, "pr_opened")

    monkeypatch.setattr(Worker, "process_repo", publish)
    pool = cli._run_pool

    def fail_after_jobs(*args):
        pool(*args)
        raise OSError("pool cleanup failed")

    monkeypatch.setattr(cli, "_run_pool", fail_after_jobs)
    monkeypatch.setattr("sadoc.custom_runs.execute", lambda *a, **kw: pytest.fail("unknown budget"))
    rc, logs, _ = run({"a": ["one"]}, settings="[run]\nworkers=2", max_prs=1)
    assert rc == 1
    assert "PR submission count unknown" in logs
    assert "opened 0 PR(s)" not in logs
