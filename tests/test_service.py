import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sadoc import service
from sadoc.config import Config
from sadoc.detect import Update
from sadoc.gh import Gh, GhError
from sadoc.jobqueue import Queue
from sadoc.pipeline import JobResult, group_updates
from sadoc.state import State


def test_scan_ignores_own_pr_activity_for_planner_and_fallback(tmp_path, monkeypatch):
    now = service.datetime.fromisoformat("2026-06-15T12:00:00Z").timestamp()
    monkeypatch.setattr(service.time, "time", lambda: now)
    offline = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(service.planner.urllib.request, "urlopen", offline)
    monkeypatch.setattr("sadoc.gh.shutil.which", lambda binary: binary)
    gh = Gh()
    recent = "2026-06-15T11:00:00Z"
    earlier = "2026-05-16T12:00:00Z"
    head = "refs/heads/deps/pkg-2"
    activity = [
        {"activity_type": "branch_deletion", "ref": head, "timestamp": recent},
        {
            "activity_type": "pr_merge",
            "ref": "refs/heads/main",
            "after": "abc",
            "timestamp": recent,
        },
        {"activity_type": "push", "ref": head, "timestamp": recent},
        {"activity_type": "branch_creation", "ref": head, "timestamp": recent},
        {"activity_type": "push", "ref": "refs/heads/deps/human", "timestamp": earlier},
    ]
    pulls = [{"number": 7, "merged_at": recent, "merge_commit_sha": "abc"}]
    gh.api = Mock(side_effect=[activity, pulls])
    with closing(State(tmp_path / "state.db")) as state:
        state.record_pr("o/a", 7, branch="deps/pkg-2", state="merged")
        state.record_pr("o/b", 8, branch="deps/human")
        queue = Queue(state.conn)
        queue.sync(["o/a"], [], now)
        daemon = service.Service(Mock(cfg=Config(), state=state, gh=gh), queue)
        daemon.entries = {"o/a": {"pushed_at": recent}}
        monkeypatch.setattr(daemon, "_groups", lambda repo: ([], []))
        daemon.execute(queue.claim(now, None, True))
        request = json.loads(offline.call_args.args[0].data)
        assert json.loads(request["messages"][-1]["content"])["days_since_push"] == 30
        assert queue.status(now)[0]["interval"] > 7 * service.planner.DAY
        assert [call.args[0] for call in gh.api.call_args_list] == [
            "repos/o/a/activity",
            "repos/o/a/pulls",
        ]


def test_planner_push_only_looks_up_repos_with_own_work_and_tolerates_failure(tmp_path):
    with closing(State(tmp_path / "state.db")) as state:
        worker = Mock(cfg=Config(), state=state)
        daemon = service.Service(worker, Queue(state.conn))
        recent = "2026-06-15T11:00:00Z"
        daemon.entries = {"o/a": {"pushed_at": recent}}
        assert daemon._planner_push("o/a") == recent
        worker.gh.latest_external_push.assert_not_called()
        daemon.catalog.claim("o/a", "docs", "2026-06-15")
        daemon.catalog.finish(
            "o/a",
            "docs",
            "2026-06-15",
            {
                "status": "pr_opened",
                "branch": "maintenance/run-docs-abc",
                "pr_url": "https://github.com/o/a/pull/12",
            },
        )
        worker.gh.latest_external_push.side_effect = GhError("offline")
        assert daemon._planner_push("o/a") == ""
        worker.gh.latest_external_push.assert_called_once()
        repo, is_tracked = worker.gh.latest_external_push.call_args.args
        assert repo == "o/a"
        assert is_tracked("maintenance/run-docs-abc")
        assert is_tracked(12)
        assert not is_tracked(13)


def test_planner_checks_old_prs_without_reading_the_whole_history(tmp_path, monkeypatch):
    monkeypatch.setattr("sadoc.gh.shutil.which", lambda binary: binary)
    gh = Gh()
    gh.api = Mock(
        side_effect=[
            [
                {"ref": "refs/heads/topic-1", "activity_type": "push", "timestamp": "new"},
                {
                    "ref": "refs/heads/main",
                    "activity_type": "pr_merge",
                    "after": "abc",
                    "timestamp": "recent",
                },
                {"ref": "refs/heads/other", "activity_type": "push", "timestamp": "older"},
            ],
            [{"number": 1, "merged_at": "recent", "merge_commit_sha": "abc"}],
        ]
    )
    with closing(State(tmp_path / "state.db")) as state:
        daemon = service.Service(Mock(cfg=Config(), state=state, gh=gh), Queue(state.conn))
        with state.tx() as db:
            db.executemany(
                "INSERT INTO prs(repo,number,branch) VALUES ('o/a',?,?)",
                ((i, f"topic-{i}") for i in range(1, 5001)),
            )
            db.executemany(
                """INSERT INTO custom_executions(repo,id,cycle,started,result)
                   VALUES ('o/a','docs',?,0,json_object('status','pr_opened',
                           'branch','docs-' || ?, 'pr_url','https://github.com/o/a/pull/' || ?))""",
                ((i, i, i) for i in range(5001, 10001)),
            )
        # A scan over either history exceeds this SQLite instruction budget.
        state.conn.set_progress_handler(lambda: 1, 5000)
        assert daemon._has_pr("o/a", "docs-9999")
        assert daemon._has_pr("o/a", 9999)
        assert not daemon._has_pr("o/a", 10001)
        assert daemon._planner_push("o/a") == "older"


def test_scan_update_restart_and_daily_limit(tmp_path, monkeypatch):
    cfg = Config(max_prs_per_night=1)
    cfg.state_db = tmp_path / "state.db"
    worker = Mock(cfg=cfg)
    worker.gh.default_branch.return_value = "main"
    worker.detect_repo.return_value = [
        Update("o/a", "package.json", "npm", "bar", "", "", "1", "2", "major", None)
    ]
    worker.build_groups.side_effect = group_updates
    worker.overlapping_pr.return_value = None
    monkeypatch.setattr(service.planner, "plan", lambda *a, **kw: (86400, "test"))
    state = State(cfg.state_db)
    worker.state = state
    queue = Queue(state.conn)
    queue.sync(["o/a"], [], 100)
    daemon = service.Service(worker, queue)
    daemon.entries = {"o/a": {"repo": "o/a", "pushed_at": ""}}
    daemon.execute(queue.claim(100, float("inf"), True))
    assert len(state.outdated_deps("o/a")) == 1
    state.close()

    state = State(cfg.state_db)
    worker.state = state
    queue = Queue(state.conn)
    daemon = service.Service(worker, queue)
    job = queue.claim(service.time.time() + 1, float("inf"), True)
    assert job["kind"] == "update"
    assert json.loads(job["payload"])["touch"]

    def publish(*args, before_publish, **kwargs):
        assert kwargs["defer_ci"]
        before_publish()
        return JobResult("o/a", "B", status="pr_opened")

    worker.process_repo.side_effect = publish
    daemon.execute(job)
    assert not daemon.budget_available(service.time.time())
    assert daemon.budget_available(service.time.time() + 86400)
    state.close()


def test_closed_window_only_dispatches_requested_work(tmp_path, monkeypatch):
    state = State(tmp_path / "state.db")
    worker = SimpleNamespace(cfg=Config(), state=state, gh=Mock(), log=Mock())
    queue = Queue(state.conn)
    daemon = service.Service(worker, queue)
    monkeypatch.setattr(service.planner, "remaining_window", lambda cfg, now: 0)
    scope = Mock(return_value=[{"repo": "o/a", "pushed_at": ""}])
    monkeypatch.setattr(service.detect, "resolve_scope", scope)
    queue.sync(["o/a"], [], 0)
    assert not daemon.tick()
    scope.assert_not_called()
    monkeypatch.setattr(daemon, "_groups", lambda repo: ([], []))
    assert daemon.request_run("scan:o/a") == "scan:o/a"
    assert daemon.tick()
    scope.assert_called_once()
    assert queue.status(0)[0]["interval"] > 0
    assert not daemon.tick()
    state.close()


def test_stop_during_discovery_leaves_next_job_queued(tmp_path, monkeypatch):
    with closing(State(tmp_path / "state.db")) as state:
        worker = Mock(cfg=Config(), state=state)
        queue = Queue(state.conn)
        daemon = service.Service(worker, queue)

        def finish_discovery(*args, **kwargs):
            daemon.stopped.set()
            return [{"repo": "o/a", "pushed_at": ""}]

        monkeypatch.setattr(service.detect, "resolve_scope", finish_discovery)
        assert not daemon.tick()
        job = queue.claim(service.time.time(), float("inf"), True)
        assert job["key"] == "scan:o/a"


def test_unlimited_scope_keeps_projects_beyond_first_batch():
    from sadoc.gh import Gh

    gh = Mock(app=None)
    gh.run.side_effect = [json.dumps(list(range(500))), json.dumps(list(range(510)))]
    assert len(Gh.my_repos(gh, limit=None, owner="org")) == 510
    assert gh.run.call_count == 2


def test_refresh_only_dispatches_in_scope_prs(monkeypatch, tmp_path):
    state = State(tmp_path / "state.db")
    state.record_pr("o/out", 1)
    state.record_pr("o/in", 2)
    cfg = Config(repos={"o/in": {"priority": 7}})
    worker = Mock(cfg=cfg, state=state)
    daemon = service.Service(worker, Mock())
    daemon.queue.claim.return_value = None
    monkeypatch.setattr(
        service.detect, "resolve_scope", lambda *a, **kw: [{"repo": "o/in", "pushed_at": ""}]
    )
    assert not daemon.tick()
    args, kwargs = daemon.queue.sync.call_args
    assert args[1] == [("o/in", 2)]
    assert kwargs["priorities"] == {"o/in": 7}
    state.close()


def test_service_preserves_groups_blocked_by_open_pr(tmp_path):
    state = State(tmp_path / "state.db")
    worker = Mock(cfg=Config(), state=state)
    worker.detect_repo.return_value = [
        Update("o/a", "package.json", "npm", "bar", "", "", "1", "2", "major", None)
    ]
    worker.build_groups.side_effect = group_updates
    worker.overlapping_pr.return_value = {"number": 5}
    group = group_updates(worker.detect_repo.return_value)[0]
    payload = service._group_payload(group)
    daemon = service.Service(worker, Mock())
    job = {"kind": "update", "repo": "o/a", "payload": json.dumps(payload)}
    daemon.execute(job)
    daemon.queue.blocked.assert_called_once()
    worker.process_repo.assert_not_called()
    state.close()


def test_interrupted_publication_still_charges_the_day(tmp_path):
    state = State(tmp_path / "state.db")
    cfg = Config(max_prs_per_night=1)
    daemon = service.Service(Mock(cfg=cfg, state=state), Queue(state.conn))
    daemon.reserve_submission()
    state.close()
    state = State(tmp_path / "state.db")
    daemon = service.Service(Mock(cfg=cfg, state=state), Queue(state.conn))
    assert not daemon.budget_available(service.time.time())
    state.close()


def test_dispatch_log_failure_releases_claim(tmp_path):
    state = State(tmp_path / "state.db")
    worker = Mock(cfg=Config(), state=state)
    worker.log.side_effect = [BrokenPipeError(), None]
    queue = Queue(state.conn)
    daemon = service.Service(worker, queue)
    daemon.entries = {"o/app": {}}
    daemon.refresh_at = float("inf")
    assert daemon.tick()
    job = queue.status(service.time.time())[0]
    assert job["claimed"] is None
    assert job["attempts"] == 1
    assert queue.claim(job["due"], None, True)
    state.close()


def test_stale_group_is_replaced_before_next_scan(tmp_path):
    state = State(tmp_path / "state.db")
    worker = Mock(cfg=Config(), state=state)
    worker.detect_repo.return_value = [
        Update("o/a", "new/package.json", "npm", "bar", "", "", "1", "2", "major", None)
    ]
    worker.build_groups.side_effect = group_updates
    queue = Queue(state.conn)
    queue.sync(["o/a"], [], 0)
    queue.scanned(
        queue.claim(0, None, True),
        [("old", 30, {"touch": ["old/package.json"], "toolchain": None})],
        1e12,
        1,
        "quiet",
    )
    service.Service(worker, queue).execute(queue.claim(2, None, True))
    job = queue.claim(service.time.time() + 1, None, True)
    assert job["kind"] == "update"
    assert "new/package.json" in json.loads(job["payload"])["touch"]
    worker.process_repo.assert_not_called()
    state.close()


def test_job_reset_keeps_successful_advisory_lookups_and_retries_failed_reads(tmp_path):
    from sadoc.pipeline import Worker

    gh = Mock()
    gh.api_paginate.side_effect = [OSError(), [], AssertionError("extra lookup")]
    state = State(tmp_path / "state.db")
    worker = Worker(Config(), gh, state)
    for _ in range(3):
        worker.adv_cache.advisories_for("npm", "example")
        worker.reset_discovery()
    assert gh.api_paginate.call_count == 2
    state.close()


def test_scope_refresh_commits_one_complete_snapshot(tmp_path):
    state = State(tmp_path / "state.db")
    state.upsert_repo("o", "r0", last_scan_at=17)
    gh = Mock()
    gh.my_repos.return_value = [
        {"owner": {"login": "o"}, "name": f"r{i}", "isArchived": i == 500} for i in range(501)
    ]
    statements = []
    state.conn.set_trace_callback(statements.append)
    entries = service.detect.resolve_scope(Config(), gh, state, all_repos=True)
    gh.my_repos.assert_called_once_with(limit=None)
    assert len(entries) == 500
    assert statements.count("COMMIT") == 1
    assert state.conn.execute("SELECT last_scan_at FROM repos WHERE name='r0'").fetchone()[0] == 17
    archived = state.conn.execute(
        "SELECT in_scope, scope_reason FROM repos WHERE name='r500'"
    ).fetchone()
    assert tuple(archived) == (0, "archived")
    state.close()


def test_status_refresh_updates_dashboard_and_preserves_monitor_work(tmp_path):
    from sadoc.ui import ActivityHub, StateReader

    state = State(tmp_path / "state.db")
    state.record_pr("o/a", 7, state="open", branch="updates")
    worker = Mock(cfg=Config(), state=state)
    worker.gh.pr_status.return_value = "merged"
    daemon = service.Service(worker, Queue(state.conn))
    reader = StateReader(state.path, worker.cfg, ActivityHub())

    assert daemon.refresh_prs() == {"failed": 0}
    assert reader.pr_detail("o/a", 7)["pr"]["state"] == "merged"
    assert reader.prs_list()["counts"]["open"] == 0
    assert reader.overview()["open_prs"] == []
    assert state.open_prs()[0]["number"] == 7
    worker.monitor_pr.assert_not_called()
    daemon.refresh_prs()
    worker.gh.pr_status.assert_called_once_with("o", "a", 7)

    worker.gh.pr_status.side_effect = RuntimeError("offline")
    assert daemon.refresh_prs("o/a", 7) == {"failed": 1}
    assert reader.pr_detail("o/a", 7)["pr"]["state"] == "merged"
    state.close()


def test_status_poller_rechecks_open_pr_after_interval(tmp_path):
    state = State(tmp_path / "state.db")
    state.record_pr("o/a", 7)
    worker = Mock(cfg=Config(), state=state)
    worker.gh.pr_status.side_effect = ["open", "closed"]
    daemon = service.Service(worker, Queue(state.conn))
    stopped = Mock()
    stopped.is_set.return_value = False
    stopped.wait.side_effect = [False, True]

    daemon.poll_prs(stopped)

    assert [call.args for call in stopped.wait.call_args_list] == [(900,), (900,)]
    assert worker.gh.pr_status.call_count == 2
    assert state.conn.execute("SELECT state FROM dashboard_prs").fetchone()[0] == "closed"
    state.close()


def test_failed_lookup_leaves_other_prs_fresh_and_closed_pr_can_reopen(tmp_path):
    state = State(tmp_path / "state.db")
    state.record_pr("o/a", 1)
    state.record_pr("o/a", 2)
    worker = Mock(cfg=Config(), state=state)
    daemon = service.Service(worker, Queue(state.conn))
    remote = {1: "open", 2: "closed"}

    def status(owner, repo, number):
        if number == 1:
            raise RuntimeError("offline")
        return remote[number]

    worker.gh.pr_status.side_effect = status
    assert daemon.refresh_prs() == {"failed": 1}
    assert dict(state.conn.execute("SELECT number, state FROM dashboard_prs")) == {
        1: "open",
        2: "closed",
    }
    remote[2] = "open"
    result = daemon.refresh_prs("o/a", 2)
    assert result["pr"]["state"] == "open"
    assert result["pr"]["status_checked_at"] > 0
    state.close()


def test_overlapping_sweeps_and_consecutive_lookup_failures(tmp_path):
    state = State(tmp_path / "state.db")
    for number in range(1, 10):
        state.record_pr("o/a", number)
    worker = Mock(cfg=Config(), state=state)
    daemon = service.Service(worker, Queue(state.conn))

    overlapping = []

    def offline(*args):
        if worker.gh.pr_status.call_count == 1:
            overlapping.append(daemon.refresh_prs())
        raise RuntimeError("offline")

    worker.gh.pr_status.side_effect = offline
    assert daemon.refresh_prs() == {"failed": 5, "skipped": 4}
    assert overlapping == [{"busy": True}]
    assert worker.gh.pr_status.call_count == 5
    worker.gh.pr_status.reset_mock()
    worker.gh.pr_status.side_effect = None
    worker.gh.pr_status.return_value = "open"
    assert daemon.refresh_prs() == {"failed": 0}
    assert worker.gh.pr_status.call_args_list[0].args == ("o", "a", 6)
    state.close()


def test_dashboard_migration_rolls_back_and_retries(tmp_path):
    state = State(tmp_path / "state.db")
    db = state.conn
    db.executescript("DROP TRIGGER reset_pr_observation; DROP VIEW dashboard_prs;")

    def deny_trigger(action, *_):
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_CREATE_TRIGGER else sqlite3.SQLITE_OK

    db.set_authorizer(deny_trigger)
    with pytest.raises(sqlite3.DatabaseError):
        state._migrate()
    assert not db.in_transaction
    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='dashboard_prs'").fetchone()
    db.set_authorizer(None)
    state._migrate()
    assert db.execute("SELECT count(*) FROM dashboard_prs").fetchone()[0] == 0
    state.close()


def test_poller_retries_unexpected_errors(tmp_path):
    state = State(tmp_path / "state.db")
    daemon = service.Service(Mock(cfg=Config(), state=state), Queue(state.conn))
    daemon.refresh_prs = Mock(side_effect=[ValueError("unexpected"), {"failed": 0}])
    stopped = Mock()
    stopped.is_set.return_value = False
    stopped.wait.side_effect = [False, True]
    daemon.poll_prs(stopped)
    assert daemon.refresh_prs.call_count == 2
    state.close()


def test_sweep_pages_forward_through_failures_then_wraps(tmp_path, monkeypatch):
    state = State(tmp_path / "state.db")
    for number in range(1, 15):
        state.record_pr("o/a", number)
    worker = Mock(cfg=Config(), state=state)
    daemon = service.Service(worker, Queue(state.conn))
    monkeypatch.setattr(service, "_PR_SWEEP_PAGE", 6)

    def lookup(owner, name, number):
        if number <= 10:
            raise RuntimeError("unavailable")
        return "open"

    worker.gh.pr_status.side_effect = lookup
    for expected in [range(1, 6), range(6, 11), range(11, 15), range(1, 6)]:
        worker.gh.pr_status.reset_mock()
        daemon.refresh_prs()
        assert [c.args[2] for c in worker.gh.pr_status.call_args_list] == list(expected)

    worker.gh.pr_status.side_effect = None
    worker.gh.pr_status.return_value = "open"
    assert daemon.refresh_prs()["more"]
    assert worker.gh.pr_status.call_args_list[-1].args[2] == 11
    worker.gh.pr_status.reset_mock()
    assert daemon.refresh_prs() == {"failed": 0}
    assert [c.args[2] for c in worker.gh.pr_status.call_args_list] == [12, 13, 14]
    state.close()


def test_sweep_resumes_unchecked_rows_after_deadline(tmp_path, monkeypatch):
    state = State(tmp_path / "state.db")
    for number in range(1, 4):
        state.record_pr("o/a", number)
    worker = Mock(cfg=Config(), state=state)
    daemon = service.Service(worker, Queue(state.conn))
    now = 100
    monkeypatch.setattr(service.time, "monotonic", lambda: now)

    def slow_lookup(*args):
        nonlocal now
        now += 60
        return "open"

    worker.gh.pr_status.side_effect = slow_lookup
    assert daemon.refresh_prs() == {"failed": 0, "skipped": 2}
    assert daemon.refresh_prs() == {"failed": 0, "skipped": 1}
    assert [c.args[2] for c in worker.gh.pr_status.call_args_list] == [1, 2]
    state.close()


def test_disabled_update_discards_an_existing_claim_before_detection(tmp_path):
    from sadoc.run_catalog import RunCatalog

    with closing(State(tmp_path / "state.db")) as state:
        worker = Mock(cfg=Config(), state=state)
        queue = Queue(state.conn)
        queue.sync(["o/r"], [], 0)
        queue.scanned(queue.claim(0, None, True), [("a", 30, {})], 900, 1, "active")
        job = queue.claim(2, None, True)
        RunCatalog(state.conn).set_override("o/r", "update", {"enabled": False})
        service.Service(worker, queue).execute(job)
        assert [row["kind"] for row in queue.status(2)] == ["scan"]
        worker.detect_repo.assert_not_called()


def test_custom_runs_follow_local_day_and_react_to_dashboard_edits(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo

    from sadoc.run_catalog import RunCatalog

    state = State(tmp_path / "state.db")
    cfg = Config(max_prs_per_night=0)
    cfg.service = replace(cfg.service, timezone=ZoneInfo("Pacific/Honolulu"))
    worker = Mock(cfg=cfg, state=state)
    daemon = service.Service(worker, Queue(state.conn))
    daemon.entries = {"o/app": {"repo": "o/app"}}
    daemon.refresh_at = float("inf")
    catalog = RunCatalog(state.conn)
    catalog.set_override("o/app", "scan", {"enabled": False})
    clock = [service.datetime.fromisoformat("2026-03-10T09:59:00+00:00").timestamp()]
    monkeypatch.setattr(service.time, "time", lambda: clock[0])
    calls = []

    def execute(_worker, entry, run, cycle, *, before_publish):
        calls.append((entry["repo"], run["id"], cycle))
        assert catalog.claim(entry["repo"], run["id"], cycle)
        catalog.finish(entry["repo"], run["id"], cycle, {"status": "report"})
        return {"status": "report"}

    monkeypatch.setattr("sadoc.custom_runs.execute", execute)
    assert not daemon.tick()
    with sqlite3.connect(state.path) as db:
        RunCatalog(db).set_override("o/app", "installation-guide", {"enabled": True})
    assert daemon.tick()
    assert not daemon.tick()
    clock[0] += 120
    assert daemon.tick()
    assert calls == [
        ("o/app", "installation-guide", "2026-03-09"),
        ("o/app", "installation-guide", "2026-03-10"),
    ]
    state.close()


def test_saved_settings_clear_pending_work_while_the_service_window_is_closed(
    tmp_path, monkeypatch
):
    from sadoc.run_catalog import RunCatalog

    with closing(State(tmp_path / "state.db")) as state:
        worker = Mock(cfg=Config(), state=state)
        daemon = service.Service(worker, Queue(state.conn))
        daemon.entries = {"o/r": {"repo": "o/r"}}
        daemon.refresh_at = float("inf")
        daemon.queue.sync(daemon.entries, [], service.time.time() + 86400)
        assert not daemon.tick()
        monkeypatch.setattr(service.planner, "remaining_window", lambda cfg, now: 0)
        with sqlite3.connect(state.path) as db:
            RunCatalog(db).set_override("o/r", "scan", {"enabled": False})
        assert not daemon.tick()
        assert daemon.queue.status(service.time.time()) == []
        assert daemon.request_run("scan:o/r") is None


def test_overnight_custom_run_uses_the_opening_date_and_keeps_calendar_pr_budget(
    tmp_path, monkeypatch
):
    from datetime import time
    from zoneinfo import ZoneInfo

    from sadoc.run_catalog import RunCatalog

    with closing(State(tmp_path / "state.db")) as state:
        cfg = Config(max_prs_per_night=1)
        cfg.service = replace(
            cfg.service, start=time(22), end=time(2), timezone=ZoneInfo("Europe/Warsaw")
        )
        worker = Mock(cfg=cfg, state=state)
        daemon = service.Service(worker, Queue(state.conn))
        daemon.entries = {"o/app": {"repo": "o/app"}}
        daemon.refresh_at = float("inf")
        catalog = RunCatalog(state.conn)
        catalog.set_override("o/app", "scan", {"enabled": False})
        catalog.set_override("o/app", "installation-guide", {"enabled": True})
        calls = []

        def execute(_worker, entry, run, cycle, *, before_publish):
            calls.append(cycle)
            assert catalog.claim(entry["repo"], run["id"], cycle)
            catalog.finish(entry["repo"], run["id"], cycle, {"status": "report"})
            return {"status": "report"}

        monkeypatch.setattr("sadoc.custom_runs.execute", execute)

        def at(instant):
            now = service.datetime.fromisoformat(instant).timestamp()
            monkeypatch.setattr(service.time, "time", lambda: now)
            return now

        previous = at("2026-10-24T23:59:00+02:00")
        assert daemon.tick()
        daemon.reserve_submission()
        assert not daemon.budget_available(previous)
        after_midnight = at("2026-10-25T00:01:00+02:00")
        assert daemon.budget_available(after_midnight)
        assert not daemon.tick()
        at("2026-10-25T22:00:00+01:00")
        assert daemon.tick()
        assert calls == ["2026-10-24", "2026-10-25"]


def test_disabled_scan_recheck_ignores_new_dependency_in_same_queued_manifest(tmp_path):
    from sadoc.run_catalog import RunCatalog

    with closing(State(tmp_path / "state.db")) as state:
        worker = Mock(cfg=Config(), state=state)
        existing, new = (
            Update("o/a", "package.json", "npm", name, "", "", "1", "2", "major", None)
            for name in ("known", "fresh")
        )
        worker.detect_repo.return_value = [existing, new]
        worker.build_groups.side_effect = group_updates
        worker.overlapping_pr.return_value = None
        queue = Queue(state.conn)
        queue.sync(["o/a"], [], 0)
        queue.scanned(
            queue.claim(0, None, True),
            service._pending_groups(group_updates([existing])),
            900,
            1,
            "active",
        )
        state.record_dep("o/a", existing.as_dict())
        RunCatalog(state.conn).set_override("o/a", "scan", {"enabled": False})
        service.Service(worker, queue).execute(queue.claim(2, None, True))
        assert [u.name for u in worker.process_repo.call_args.args[3]] == ["known"]


def test_instance_scope_dispatches_for_new_repositories_and_removes_exceptions(tmp_path):
    with closing(State(tmp_path / "state.db")) as state:
        worker = Mock(cfg=Config(), state=state)
        daemon = service.Service(worker, Queue(state.conn))
        fields = {"name": "Installation", "prompt": "Check the installation instructions"}
        scope = {"mode": "all", "repos": ["org/archive"]}
        key = daemon.catalog.save_template(None, fields, enabled=True, scope=scope)
        daemon.entries = {"org/app": {}, "org/archive": {}}

        def queued():
            daemon._sync_queue(10, "2026-03-10")
            return {j["repo"] for j in daemon.queue.status(10) if j["kind"] == "custom"}

        assert queued() == {"org/app"}
        daemon.entries["org/new"] = {}
        assert queued() == {"org/new", "org/app"}
        daemon.catalog.save_template(
            key, fields, enabled=True, scope={"mode": "selected", "repos": ["org/archive"]}
        )
        assert queued() == {"org/archive"}


def test_reconciliation_checks_requested_cycle_even_with_a_newer_result(tmp_path):
    with closing(State(tmp_path / "state.db")) as state:
        daemon = service.Service(Mock(cfg=Config(), state=state), Queue(state.conn))
        repo, key = "org/app", "installation-guide"
        daemon.entries = {repo: {}}
        daemon.catalog.set_override(repo, key, {"enabled": True})
        for cycle in ("2026-03-10", "2026-03-11"):
            assert daemon.catalog.claim(repo, key, cycle)
            daemon.catalog.finish(repo, key, cycle, {"status": "report"})

        # A window change can move the effective cycle back one day.
        daemon._sync_queue(10, "2026-03-10")
        assert all(job["kind"] != "custom" for job in daemon.queue.status(10))
        daemon._sync_queue(10, "2026-03-12")
        assert any(job["kind"] == "custom" for job in daemon.queue.status(10))


def test_reconciliation_reads_catalog_once_for_the_whole_scope(tmp_path):
    with closing(State(tmp_path / "state.db")) as state:
        daemon = service.Service(Mock(cfg=Config(), state=state), Queue(state.conn))
        daemon.entries = {f"org/App{i}": {} for i in range(50)}
        daemon.catalog.set_override("org/app3", "installation-guide", {"enabled": True})
        daemon.catalog.set_override("org/app7", "installation-guide", {"enabled": True})
        daemon.catalog.claim("org/app7", "installation-guide", "2026-03-10")
        statements = []
        state.conn.set_trace_callback(statements.append)
        daemon._sync_queue(10, "2026-03-10")
        state.conn.set_trace_callback(None)
        assert [j["repo"] for j in daemon.queue.status(10) if j["kind"] == "custom"] == ["org/App3"]
        catalog_reads = [
            sql for sql in statements if "run_templates" in sql or "custom_executions" in sql
        ]
        assert len(catalog_reads) == 1


def test_restart_skips_claimed_preview_but_allows_real_run(tmp_path):
    from sadoc.run_catalog import RunCatalog

    db = tmp_path / "state.db"
    repo, key, cycle = "org/app", "installation-guide", "2026-03-10"
    with closing(State(db)) as state:
        catalog = RunCatalog(state.conn)
        catalog.set_override(repo, key, {"enabled": True})
        assert catalog.claim(repo, key, cycle, dry_run=True)

    with closing(State(db)) as state:
        worker = Mock(cfg=Config(dry_run=True), state=state)
        daemon = service.Service(worker, Queue(state.conn))
        daemon.entries = {repo: {}}
        daemon._sync_queue(10, cycle)
        assert all(job["kind"] != "custom" for job in daemon.queue.status(10))
        worker.cfg.dry_run = False
        daemon._sync_queue(10, cycle)
        assert any(job["kind"] == "custom" for job in daemon.queue.status(10))


def test_deferred_advisory_keeps_group_and_next_eligible_time(tmp_path):
    with closing(State(tmp_path / "state.db")) as state:
        worker = Mock(cfg=Config(), state=state)
        worker.detect_repo.return_value = [
            Update("o/a", "package.json", "npm", "bar", "", "", "1", "2", "major", None)
        ]
        worker.build_groups.side_effect = group_updates
        worker.overlapping_pr.return_value = None
        worker.process_repo.return_value = JobResult(
            "o/a", "B", status="deferred", retry_at=900, detail="HTTP 502 for bar@2"
        )
        group = group_updates(worker.detect_repo.return_value)[0]
        queue = Queue(state.conn)
        queue.sync(["o/a"], [], 0)
        scan = queue.claim(0, None, True)
        queue.scanned(scan, service._pending_groups([group]), 86400, 1, "test")
        now = service.time.time() + 1
        job = queue.claim(now, None, True)
        assert job["kind"] == "update"
        assert service.Service(worker, queue).execute(job) == "deferred"
        row = state.conn.execute("SELECT * FROM service_jobs WHERE key=?", (job["key"],)).fetchone()
        assert row["due"] == 900 and row["claimed"] is None
        assert row["reason"] == "HTTP 502 for bar@2"
