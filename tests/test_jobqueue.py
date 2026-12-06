import json

import pytest

from sadoc.jobqueue import Queue
from sadoc.state import State


@pytest.fixture
def queue(tmp_path):
    state = State(tmp_path / "state.db")
    yield Queue(state.conn)
    state.close()


def test_sync_keeps_open_prs_and_removes_stale_work(queue):
    queue.sync(["o/a", "o/b"], [("o/a", 1), ("o/b", 2)], 0)
    queue.sync(["o/a"], [("o/b", 2)], 100)
    rows = queue.status(100)
    assert {(r["kind"], r["repo"], r["due"]) for r in rows} == {
        ("scan", "o/a", 0),
        ("monitor", "o/b", 0),
    }
    assert json.loads(rows[0]["payload"])["number"] == 2


def test_scan_reconciles_updates_without_losing_wait_or_backoff(queue):
    queue.sync(["o/a"], [], 100)
    scan = queue.claim(100, None, True)
    queue.scanned(scan, [("a", 40, {"v": 1}), ("b", 30, {})], 200, 5, "active")
    update = queue.claim(106, None, True)
    queue.failed(update, 110)
    retry_due = next(r["due"] for r in queue.status(110) if r["key"] == update["key"])
    scan = queue.claim(200, None, False)
    assert scan["interval"] == 95
    assert scan["reason"] == "active"
    queue.scanned(scan, [("a", 90, {"v": 2})], 2000, 10, "active")
    rows = [r for r in queue.status(210) if r["kind"] == "update"]
    assert len(rows) == 1
    assert rows[0]["due"] == retry_due
    assert json.loads(rows[0]["payload"]) == {"v": 2}
    assert rows[0]["priority"] == 90
    queue.sync([], [], 300)
    assert queue.status(300) == []


def test_claim_recovers_after_restart_and_reschedules_monitor(tmp_path):
    with_db = tmp_path / "state.db"
    state = State(with_db)
    first = Queue(state.conn)
    first.sync([], [("o/a", 42)], 0)
    claimed = first.claim(10, None, False)
    state.close()
    state = State(with_db)
    queue = Queue(state.conn)
    assert queue.claim(20, None, False) is None
    queue.recover()
    again = queue.claim(20, None, False)
    assert again["key"] == claimed["key"]
    queue.done(again, 30, 10)
    monitor = queue.status(30)[0]
    assert monitor["due"] > 30
    assert monitor["estimate"] == 10
    assert queue.claim(30, None, False) is None
    assert queue.claim(monitor["due"], None, False)["key"] == claimed["key"]
    state.close()


def test_priorities_age_and_updates_obey_pr_budget(queue):
    queue.sync(["o/a"], [], 0)
    scan = queue.claim(0, None, True)
    queue.scanned(scan, [("old", 30, {"name": "old"})], 3 * 86400, 0, "routine")
    scan = queue.claim(3 * 86400, None, False)
    queue.scanned(
        scan,
        [("old", 30, {"name": "old"}), ("fresh", 90, {"name": "security"})],
        4 * 86400,
        0,
        "routine",
    )
    assert queue.claim(3 * 86400, None, False) is None
    first = queue.claim(3 * 86400, None, True)
    assert json.loads(first["payload"])["name"] == "old"
    queue.done(first, 3 * 86400 + 30, 30)
    second = queue.claim(3 * 86400 + 30, None, True)
    assert json.loads(second["payload"])["name"] == "security"
    assert second["estimate"] == 30


def test_ready_security_precedes_routine_jobs(queue):
    queue.sync(["o/a"], [], 0)
    scan = queue.claim(0, None, True)
    queue.scanned(scan, [("a", 30, {}), ("z", 90, {})], 10000, 10, "active")
    queue.sync(["o/a"], [("o/a", 1)], 10)
    assert queue.claim(10, None, True)["priority"] == 90


def test_short_work_fits_and_aged_oversized_work_runs_early_in_window(queue):
    queue.sync(["o/a"], [], 0)
    scan = queue.claim(0, None, True)
    queue.scanned(scan, [("first", 90, {}), ("second", 30, {})], 10 * 86400, 5, "active")
    long = queue.claim(5, None, True)
    queue.done(long, 4005, 4000)
    queue.sync(["o/a", "o/b"], [], 4010)
    short = queue.claim(4010, 500, True, window_seconds=3600)
    assert (short["kind"], short["repo"]) == ("scan", "o/b")
    queue.scanned(short, [], 10 * 86400, 100, "idle")
    assert queue.claim(2 * 86400, 10, True, window_seconds=3600) is None
    assert queue.claim(2 * 86400, 0, True, window_seconds=3600) is None
    assert queue.claim(3 * 86400, 3599, True, window_seconds=3600)["kind"] == "update"


def test_soon_due_monitor_reserves_time_for_followup(queue):
    queue.sync(["o/a"], [("o/a", 1)], 0)
    monitor = queue.claim(0, None, True)
    queue.done(monitor, 10, 10)
    due = next(r["due"] for r in queue.status(10) if r["kind"] == "monitor")
    scan = queue.claim(10, None, True)
    queue.scanned(scan, [("a", 30, {})], due + 1000, 2, "active")
    assert queue.claim(due - 30, None, True) is None
    assert queue.claim(due, None, True)["kind"] == "monitor"


def test_aged_nearly_full_window_job_tolerates_polling_delay(queue):
    queue.sync(["o/a"], [], 0)
    first = queue.claim(0, None, True)
    queue.scanned(first, [], 3600, 3600, "active")
    assert queue.claim(3600, 3590, True, window_seconds=3600) is None
    assert queue.claim(2 * 86400, 3590, True, window_seconds=3600)["kind"] == "scan"


def test_bad_group_rolls_back_entire_scan_completion(queue):
    queue.sync(["o/a"], [], 1)
    scan = queue.claim(1, None, True)
    with pytest.raises(TypeError):
        queue.scanned(scan, [("a", 30, {}), ("b", 30, {"bad": object()})], 500, 5, "active")
    jobs = queue.status(10)
    assert [(r["kind"], r["claimed"], r["due"], r["interval"]) for r in jobs] == [("scan", 1, 1, 0)]


def test_repo_priority_changes_apply_to_existing_work_without_accumulating(queue):
    queue.sync(["o/a", "o/b"], [], 0, priorities={"o/b": 10})
    before = [r["score"] for r in queue.status(0)]
    queue.sync(["o/a", "o/b"], [], 0, priorities={"o/b": 10})
    assert [r["score"] for r in queue.status(0)] == before
    scan = queue.claim(0, None, True)
    assert scan["repo"] == "o/b"
    queue.scanned(scan, [("update", 30, {})], 86400, 1, "updates")
    queue.sync(["o/a", "o/b"], [], 1, priorities={"o/b": -10, "o/a": 10})
    assert queue.claim(1, None, True)["repo"] == "o/a"


def test_higher_priority_monitor_can_reserve_time_behind_an_earlier_monitor(queue):
    priorities = {"o/b": -10, "o/c": 10}
    queue.sync(["o/a"], [("o/b", 1)], 0, priorities=priorities)
    low = queue.claim(0, None, True)
    queue.done(low, 5, 5)
    queue.sync(["o/a"], [("o/b", 1), ("o/c", 2)], 5, priorities=priorities)
    high = queue.claim(5, None, True)
    queue.done(high, 15, 10)
    scan = queue.claim(15, None, True)
    queue.scanned(scan, [("update", 60, {})], 86400, 3, "routine")
    assert queue.claim(900, None, True) is None


def test_large_repo_backlog_shares_new_update_turns(queue):
    queue.sync(["o/a"], [], 0)
    scan = queue.claim(0, None, True)
    bulk = [(f"item-{i}", 30, {}) for i in range(1000)]
    queue.scanned(scan, bulk, 10 * 86400, 1, "active")
    queue.sync(["o/a", "o/b"], [], 86400)
    scan = queue.claim(86400, None, False)
    queue.scanned(scan, [("single", 30, {})], 10 * 86400, 1, "active")
    first = queue.claim(86401, None, True)
    assert first["repo"] == "o/a"
    queue.done(first, 86402, 1)
    second = queue.claim(86402, None, True)
    assert second["repo"] == "o/b"


def test_blocked_update_retries_without_teaching_queue_cheap_update_cost(queue):
    queue.sync(["o/a"], [], 0)
    scan = queue.claim(0, None, True)
    queue.scanned(scan, [("update", 30, {})], 86400, 10, "updates")
    job = queue.claim(10, None, True)
    queue.blocked(job, 20)
    assert queue.claim(21, None, True) is None
    update = next(r for r in queue.status(21) if r["kind"] == "update")
    assert "overlapping" in update["reason"]
    retry = queue.claim(update["due"], None, True)
    assert retry["estimate"] == job["estimate"]
    assert retry["key"] == job["key"]


def test_status_pages_have_stable_boundaries(queue):
    queue.sync([f"o/repo-{n}" for n in range(203)], [], 0)
    pages = [queue.status(1, page) for page in range(1, 4)]
    assert [len(rows) for rows in pages] == [100, 100, 3]
    assert len({row["key"] for rows in pages for row in rows}) == 203


def test_live_status_cursor_survives_queue_changes(queue):
    repos = [f"o/r{i:03}" for i in range(104)]
    queue.sync(repos, [], 0)
    first = queue.status(1)
    # Remove an already displayed job and promote the final repo to running.
    queue.sync(repos[1:], [], 2, priorities={repos[-1]: 10})
    assert queue.claim(2, None, True)["repo"] == repos[-1]
    rest = queue.status(3, after=first[-1]["key"])
    assert [r["repo"] for r in first + rest] == repos


def test_manual_run_outside_window(queue):
    queue.sync(["o/a", "o/b"], [], 900)
    assert Queue.request_run(queue.conn, "scan:o/b", 100, True) == "scan:o/b"
    job = queue.claim(100, 0, True)
    assert job["key"] == "scan:o/b"
    assert queue.claim(100, 0, True) is None
    queue.scanned(job, [("group", 40, {})], 1000, 1, "routine")
    assert queue.claim(101, 0, False) is None
    assert queue.claim(101, 0, True) is None
    key = "update:o/b:group"
    assert Queue.request_run(queue.conn, key, 101, False) is None
    assert Queue.request_run(queue.conn, key, 101, True) == key
    update = queue.claim(101, 0, True)
    assert update["key"] == key
    queue.failed(update, 102)
    assert queue.claim(103, 0, True) is None


def test_run_next_uses_earliest_future_job_once(queue):
    queue.sync(["o/a"], [], 500)
    queue.sync(["o/a", "o/b"], [], 300)
    assert Queue.request_run(queue.conn, None, 100, True) == "scan:o/b"
    job = queue.claim(100, 0, True)
    queue.scanned(job, [], 900, 2, "routine")
    assert queue.claim(103, 0, True) is None


def test_sync_prunes_disabled_queued_and_manual_work_without_cancelling_active_jobs(queue):
    queue.sync(["o/a"], [("o/a", 7)], 0)
    active = queue.claim(0, None, True)
    assert active["kind"] == "monitor"
    assert Queue.request_run(queue.conn, "scan:o/a", 1, True)
    queue.sync(["o/a"], [], 2, disabled={("o/a", "scan")})
    assert [(row["key"], row["claimed"]) for row in queue.status(2)] == [(active["key"], 0)]
    assert not queue.manual_pending(True)


def test_custom_report_can_run_after_pr_budget_exhaustion(queue):
    jobs = {("o/r", "guide"): "pr", ("o/r", "audit"): "report"}
    queue.sync(["o/r"], [], 0, disabled={("o/r", "scan")}, custom=jobs)
    assert Queue.request_run(queue.conn, "custom:o/r:guide", 0, False) is None
    report = queue.claim(0, None, False)
    assert json.loads(report["payload"])["id"] == "audit"
    queue.done(report, 1, 1)
    assert queue.claim(2, None, False) is None
    assert json.loads(queue.claim(2, None, True)["payload"])["id"] == "guide"
