"""Continuous single-worker dependency maintenance on a durable job queue."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import signal
import sqlite3
import time
from contextlib import closing
from copy import copy
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event, Lock, Thread

from . import detect, planner, workspaces
from .github_app import KEY_FD_ENV
from .jobqueue import MONITOR_INTERVAL, Queue
from .pipeline import Worker
from .run_catalog import RunCatalog
from .state import METRICS_SNAPSHOT_INTERVAL, State
from .ui import ActivityHub, UIServer

_PR_SWEEP_PAGE = 500
# Leave room inside the dashboard's 65s deadline for a final 12s gh lookup and DB write.
_PR_SWEEP_START_WINDOW = 45
_PRIORITY = {"A": 30, "B": 40, "C": 90}
SNAPSHOT_INTERVAL = METRICS_SNAPSHOT_INTERVAL
SNAPSHOT_MIN_EVENT_GAP = 5 * 60


class RestartRequested(Exception):
    """Re-enter the CLI after service and database cleanup."""


def _group_payload(group):
    return {"touch": sorted(group.touch), "toolchain": group.identity if group.toolchain else None}


def _pending_groups(groups):
    pending = []
    for group in groups:
        payload = _group_payload(group)
        suffix = hashlib.sha256(json.dumps(payload).encode()).hexdigest()
        priority = max(_PRIORITY[group.tier], 50 if group.toolchain else 0)
        pending.append((suffix, priority, payload))
    return pending


class Service:
    def __init__(self, worker, queue, *, hub: ActivityHub | None = None):
        self.worker = worker
        self.cfg = worker.cfg
        self.state = worker.state
        self.catalog = RunCatalog(self.state.conn)
        self._data_version = None
        self._cycle = None
        self.queue = queue
        self.hub = hub
        self.stopped = Event()
        self.entries = {}
        self._pr_sweep_lock = Lock()
        self._pr_sweep_after = ("", 0)
        self.refresh_at = 0
        self.sync_prs = True
        self.last_reminder_check = time.time()
        last_snap = (
            self.state.latest_metrics_snapshot_ts() if isinstance(self.state, State) else 0.0
        )
        self._last_snapshot_at = float(last_snap) if isinstance(last_snap, (int, float)) else 0.0
        self.state.conn.execute(
            "CREATE TABLE IF NOT EXISTS service_budget (day TEXT PRIMARY KEY, submissions INTEGER)"
        )

    def _day(self, now):
        return datetime.fromtimestamp(now, self.cfg.service.timezone).date().isoformat()

    def budget_available(self, now, conn=None):
        db = self.state.conn if conn is None else conn
        row = db.execute(
            "SELECT submissions FROM service_budget WHERE day=?", (self._day(now),)
        ).fetchone()
        return (row[0] if row else 0) < self.cfg.max_prs_per_night

    def request_run(self, job_key):
        # HTTP requests run on separate threads from the worker.
        with closing(sqlite3.connect(self.state.path)) as db:
            db.row_factory = sqlite3.Row
            now = time.time()
            return Queue.request_run(db, job_key, now, self.budget_available(now, db))

    def refresh_prs(self, repo=None, number=None, *, stopped=None):
        """Read GitHub lifecycle states without running any monitor actions."""
        if repo is not None:
            return self._refresh_prs(repo, number, stopped)
        if not self._pr_sweep_lock.acquire(blocking=False):
            return {"busy": True}
        try:
            return self._refresh_prs(repo, number, stopped)
        finally:
            self._pr_sweep_lock.release()

    def _pr_sweep_page(self, db):
        owner_repo, number = self._pr_sweep_after
        return db.execute(
            "SELECT repo, number, state FROM prs WHERE number>0 "
            "AND coalesce(github_state, state)='open' "
            "AND repo>=? AND (repo>? OR number>?) "
            "ORDER BY repo, number LIMIT ?",
            (owner_repo, owner_repo, number, _PR_SWEEP_PAGE + 1),
        ).fetchall()

    def _refresh_prs(self, repo, number, stopped):
        failures = consecutive_failures = skipped = 0
        deadline = time.monotonic() + _PR_SWEEP_START_WINDOW
        more = False
        with closing(sqlite3.connect(self.state.path, timeout=3)) as db:
            if repo is None:
                rows = self._pr_sweep_page(db)
                if not rows and self._pr_sweep_after != ("", 0):
                    # Rows after the cursor may have closed since the previous sweep.
                    self._pr_sweep_after = ("", 0)
                    rows = self._pr_sweep_page(db)
                more = len(rows) > _PR_SWEEP_PAGE
                if more:
                    rows.pop()
            else:
                rows = db.execute(
                    "SELECT repo, number, state FROM prs WHERE repo=? AND number=? AND number>0",
                    (repo, number),
                ).fetchall()
            if repo is not None and not rows:
                raise KeyError("untracked pull request")
            for index, (tracked_repo, pr_number, previous) in enumerate(rows):
                if stopped is not None and stopped.is_set():
                    break
                if repo is None:
                    if time.monotonic() >= deadline:
                        skipped = len(rows) - index
                        break
                    self._pr_sweep_after = (tracked_repo, pr_number)
                started = time.time()
                try:
                    owner, name = tracked_repo.split("/", 1)
                    status = self.worker.gh.pr_status(owner, name, pr_number)
                except Exception:
                    logging.getLogger(__name__).warning(
                        "Could not refresh GitHub status for %s#%d", tracked_repo, pr_number
                    )
                    failures += 1
                    consecutive_failures += 1
                    if repo is None and consecutive_failures == 5:
                        skipped = len(rows) - index - 1
                        break
                    continue
                consecutive_failures = 0
                with db:
                    db.execute(
                        "UPDATE prs SET github_state=?, status_checked_at=? "
                        "WHERE repo=? AND number=? AND state=? AND coalesce(status_checked_at,0)<?",
                        (status, started, tracked_repo, pr_number, previous, started),
                    )
            result = {"failed": failures}
            if more:
                result["more"] = True
            elif repo is None and not skipped:
                self._pr_sweep_after = ("", 0)
            if skipped:
                result["skipped"] = skipped
            if repo is not None and not failures:
                row = db.execute(
                    "SELECT state, status_checked_at FROM dashboard_prs WHERE repo=? AND number=?",
                    (repo, number),
                ).fetchone()
                if row is None:
                    raise KeyError("untracked pull request")
                result["pr"] = {"state": row[0], "status_checked_at": row[1]}
            return result

    def poll_prs(self, stopped):
        while not stopped.is_set():
            try:
                self.refresh_prs(stopped=stopped)
            except Exception:
                logging.getLogger(__name__).exception("Could not refresh tracked pull requests")
            if stopped.wait(MONITOR_INTERVAL):
                break

    def poll_malware(self, stopped):
        with closing(State(self.state.path, worker=True)) as state:
            notifier = copy(self.worker.notifier)
            if notifier is not None:
                notifier.state = state
            worker = Worker(self.cfg, self.worker.gh, state, notifier=notifier)
            while not stopped.is_set():
                started = time.monotonic()
                try:
                    worker.sweep_malware(stopped)
                except Exception:
                    logging.getLogger(__name__).exception("Could not check malware advisories")
                stopped.wait(max(0, 300 - (time.monotonic() - started)))

    def reserve_submission(self):
        # Charge before the remote call. A lost GitHub response still consumes a slot.
        now = time.time()
        with self.state.tx() as conn:
            if not self.budget_available(now):
                raise RuntimeError("daily pull request budget exhausted")
            conn.execute(
                "INSERT INTO service_budget VALUES (?,1) ON CONFLICT(day) DO UPDATE "
                "SET submissions=submissions+1",
                (self._day(now),),
            )

    def _groups(self, repo, *, known_only=False):
        known = None
        if known_only:
            known = {(r["manifest"], r["name"]) for r in self.state.outdated_deps(repo)}
            if not known:
                return [], []
        owner, name = repo.split("/")
        branch = self.worker.gh.default_branch(owner, name)
        updates = self.worker.detect_repo(owner, name, branch)
        if known is not None:
            updates = [u for u in updates if (u.manifest, u.name) in known]
        if len(updates) < self.cfg.min_outdated_count:
            return updates, []
        groups = [
            g
            for g in self.worker.build_groups(updates)
            if (g.tier != "B" or self.cfg.tier_b_major)
            and (g.tier != "C" or self.cfg.tier_c_security)
        ]
        return updates, groups

    def _has_pr(self, repo: str, key: str | int | None = None) -> bool:
        """Check for any PR, an exact branch name, or a merged PR number."""
        # Custom PRs have no monitor row. Probe both histories by index so
        # even a very old PR can be recognized without loading all past PRs.
        if key is None:
            query = """
                SELECT 1 FROM prs WHERE repo=?1 AND number>0
                UNION ALL SELECT 1 FROM custom_executions WHERE repo=?1
                    AND json_extract(result,'$.status')='pr_opened' LIMIT 1"""
            params = (repo,)
        elif isinstance(key, int):
            query = """
                SELECT 1 FROM prs WHERE repo=?1 AND number=?2
                UNION ALL SELECT 1 FROM custom_executions WHERE repo=?1
                    AND json_extract(result,'$.status')='pr_opened'
                    AND rtrim(json_extract(result,'$.pr_url'),'/')=?3 COLLATE NOCASE LIMIT 1"""
            params = (repo, key, f"https://github.com/{repo}/pull/{key}")
        else:
            query = """
                SELECT 1 FROM prs WHERE repo=?1 AND branch=?2 AND number>0
                UNION ALL SELECT 1 FROM custom_executions WHERE repo=?1
                    AND json_extract(result,'$.status')='pr_opened'
                    AND json_extract(result,'$.branch')=?2 LIMIT 1"""
            params = (repo, key)
        return self.state.conn.execute(query, params).fetchone() is not None

    def _planner_push(self, repo: str) -> str:
        """Keep Sadoc's own PRs from resetting the planner's inactivity clock."""
        if not self.cfg.github_app_id and not self._has_pr(repo):
            return self.entries[repo]["pushed_at"]
        try:
            return self.worker.gh.latest_external_push(repo, lambda key: self._has_pr(repo, key))
        except Exception:
            # Unknown is safer than feeding a potentially self-generated push back in.
            logging.getLogger(__name__).warning("Could not check repository activity for %s", repo)
            return ""

    def _scan(self, job, started):
        repo = job["repo"]
        updates, groups = self._groups(repo)
        previous = len(self.state.outdated_deps(repo)) if job["interval"] else None
        for update in updates:
            self.state.record_dep(repo, update.as_dict())
        self.state.clear_missing_deps(repo, {(u.manifest, u.name) for u in updates})
        with self.state.tx() as conn:
            conn.execute(
                "UPDATE repos SET last_scan_at=? WHERE owner=? AND name=?",
                (time.time(), *repo.split("/")),
            )
        last_update = self.state.conn.execute(
            "SELECT ended_at-started_at AS duration, status FROM attempts WHERE repo=? "
            "AND stage IN ('tier_a','tier_b','tier_c') AND ended_at IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (repo,),
        ).fetchone()
        interval, reason = planner.plan(
            self.cfg,
            pushed_at=self._planner_push(repo),
            updates=len(updates),
            duration=time.monotonic() - started,
            previous_interval=job["interval"] or None,
            previous_updates=previous,
            last_update_seconds=last_update[0] if last_update else None,
            last_update_status=last_update[1] if last_update else None,
            now=time.time(),
        )
        if not self.catalog.enabled(repo, "update"):
            groups = []
        self.queue.scanned(
            job, _pending_groups(groups), time.time() + interval, time.monotonic() - started, reason
        )

    def execute(self, job):
        started = time.monotonic()
        repo = job["repo"]
        kind = job["kind"]
        if kind != "custom" and not self.catalog.enabled(repo, kind):
            self.queue.discard(job)
            return
        if kind == "scan":
            self._scan(job, started)
            return
        payload = json.loads(job["payload"])
        if kind == "custom":
            from .custom_runs import execute

            cycle = planner.custom_cycle(self.cfg, time.time())
            run = next(
                self.catalog.for_cycle(repo, cycle, key=payload["id"], dry_run=self.cfg.dry_run),
                None,
            )
            if not run or not run["enabled"]:
                self.queue.discard(job)
                return
            if (
                run["mode"] == "pr"
                and not self.cfg.dry_run
                and not self.budget_available(time.time())
            ):
                # Mode can change after reconciliation. Rebuild the budget filter.
                self.queue.discard(job)
                self.sync_prs = True
                return
            result = execute(
                self.worker, self.entries[repo], run, cycle, before_publish=self.reserve_submission
            )
            if result["status"] == "failed":
                raise RuntimeError(result.get("detail", "custom run failed"))
        elif kind == "monitor":
            row = self.state.conn.execute(
                "SELECT * FROM prs WHERE repo=? AND number=? AND state='open'",
                (repo, payload["number"]),
            ).fetchone()
            if row:
                note = self.worker.monitor_pr(row)
                self.state.log(note, repo=repo)
        else:
            # A queued group can outlive a merge, registry release or configuration edit.
            # Rebuild its targets against today's default branch before editing any files.
            _, groups = self._groups(repo, known_only=not self.catalog.enabled(repo, "scan"))
            owner, name = repo.split("/")
            group = next((g for g in groups if _group_payload(g) == payload), None)
            if group is None:
                if self.catalog.enabled(repo, "scan"):
                    self.queue.regroup(job, _pending_groups(groups), time.time())
                else:
                    self.queue.discard(job)
                return
            if self.worker.overlapping_pr(owner, name, group):
                self.queue.blocked(job, time.time())
                return
            result = self.worker.process_repo(
                owner,
                name,
                group.tier,
                group.updates,
                group=group,
                defer_ci=True,
                before_publish=self.reserve_submission,
            )
            if result.status == "deferred":
                self.queue.defer(job, result.retry_at, result.detail)
                return "deferred"
            if result.status == "failed":
                raise RuntimeError(result.detail)
        self.queue.done(job, time.time(), time.monotonic() - started)
        self.sync_prs = True

    def _remind_if_due(self, now):
        clock = self.cfg.service.reminder_time
        if clock is None or not self.worker.notifier:
            return False
        zone = self.cfg.service.timezone
        local_now = datetime.fromtimestamp(now, zone)
        scheduled = datetime.combine(local_now.date(), clock, tzinfo=zone)
        if scheduled.timestamp() > now:
            scheduled -= timedelta(days=1)
        due = scheduled.timestamp()
        previous, self.last_reminder_check = self.last_reminder_check, now
        if not previous <= due <= now:
            return False
        if datetime.fromtimestamp(due, zone).time() != clock:
            return False  # This wall time did not occur on the spring clock change.
        # Claim before any email or GitHub side effect, including across clock
        # adjustments and service restarts. A failed daily run is not replayed.
        with self.state.tx() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS service_reminders (day TEXT PRIMARY KEY)")
            claim = conn.execute(
                "INSERT OR IGNORE INTO service_reminders VALUES (?)",
                (scheduled.date().isoformat(),),
            )
        if not claim.rowcount:
            return False
        self.worker.log("running scheduled reminder sweep")
        try:
            self.worker.sweep_reminders(
                review_after_h=int(self.cfg.notify.get("review_reminder_hours", 24)),
                merge_after_h=int(self.cfg.notify.get("merge_reminder_hours", 48)),
            )
        except Exception as exc:
            self.worker.log(f"scheduled reminder sweep failed: {exc}", level="error")
        self.sync_prs = True
        return True

    def _sync_queue(self, now, cycle):
        disabled = set()
        custom = {}
        for repo, run in self.catalog.for_cycle_many(self.entries, cycle, dry_run=self.cfg.dry_run):
            identity = (repo, run["id"])
            if run["builtin"]:
                if not run["enabled"]:
                    disabled.add(identity)
            elif run["enabled"]:
                custom[identity] = "report" if self.cfg.dry_run else run["mode"]
        prs = [(p["repo"], p["number"]) for p in self.state.open_prs() if p["repo"] in self.entries]
        priorities = {
            repo: self.cfg.repos.get(repo, {}).get(
                "priority", self.cfg.repos.get(repo.split("/")[1], {}).get("priority", 0)
            )
            for repo in self.entries
        }
        self.queue.sync(
            self.entries, prs, now, priorities=priorities, disabled=disabled, custom=custom
        )

    def _sync_if_needed(self, now):
        version = self.state.conn.execute("PRAGMA data_version").fetchone()[0]
        cycle = planner.custom_cycle(self.cfg, now)
        if self.sync_prs or version != self._data_version or cycle != self._cycle:
            self._sync_queue(now, cycle)
            self._data_version = version
            self._cycle = cycle
            self.sync_prs = False

    def _maybe_snapshot(self, now: float, *, min_interval: float = SNAPSHOT_INTERVAL) -> None:
        if now - self._last_snapshot_at < min_interval:
            return
        if not isinstance(self.state, State):
            return
        try:
            self.state.record_metrics_snapshot(now)
            self._last_snapshot_at = now
        except sqlite3.Error:
            logging.getLogger(__name__).warning("Could not record metrics snapshot", exc_info=True)

    def tick(self):
        now = time.time()
        if self._remind_if_due(now):
            return True
        if not planner.remaining_window(self.cfg, now) and not self.queue.manual_pending(
            self.budget_available(now)
        ):
            if self.entries:
                self._sync_if_needed(now)
            self._maybe_snapshot(now)
            if self.hub is not None:
                self.hub.set_phase("sleeping")
            return False
        refreshed = False
        if now >= self.refresh_at:
            if self.hub is not None:
                self.hub.set_phase("refreshing")
            entries = detect.resolve_scope(self.cfg, self.worker.gh, self.state, all_repos=True)
            self.entries = {e["repo"]: e for e in entries}
            self.refresh_at = time.time() + 900
            self.sync_prs = True
            refreshed = True
            if self.hub is not None:
                self.hub.record_refresh(now, self.refresh_at)
        self._sync_if_needed(now)
        now = time.time()
        self._maybe_snapshot(
            now, min_interval=SNAPSHOT_MIN_EVENT_GAP if refreshed else SNAPSHOT_INTERVAL
        )
        remaining = planner.remaining_window(self.cfg, now)
        # A restart can arrive while scope discovery or queue synchronization is running.
        if self.stopped.is_set():
            return False
        job = self.queue.claim(
            now,
            remaining,
            self.budget_available(now),
            window_seconds=planner.window_seconds(self.cfg),
        )
        if job is None:
            if self.hub is not None:
                self.hub.set_phase("idle")
            return False
        started = time.monotonic()
        if self.hub is not None:
            self.hub.job_started(job)
        try:
            self.worker.log(f"{job['kind']} {job['repo']}")
            status = self.execute(job) or "ok"
        except Exception as exc:
            try:
                self.queue.failed(job, time.time())
            finally:
                if self.hub is not None:
                    self.hub.job_finished(
                        job, status="failed", duration=time.monotonic() - started, error=str(exc)
                    )
            self.worker.log(f"{job['kind']} failed: {exc}", repo=job["repo"], level="error")
            self.sync_prs = True
        else:
            if self.hub is not None:
                self.hub.job_finished(job, status=status, duration=time.monotonic() - started)
        self._maybe_snapshot(time.time(), min_interval=SNAPSHOT_MIN_EVENT_GAP)
        return True


def _model_base_urls(cfg) -> tuple[str, ...]:
    urls: list[str] = []
    base_model = getattr(cfg, "base_model", None)
    if getattr(base_model, "base_url", None):
        urls.append(str(base_model.base_url))
    models = getattr(cfg, "models", None)
    if isinstance(models, dict):
        for spec in models.values():
            if getattr(spec, "base_url", None):
                urls.append(str(spec.base_url))
    return tuple(dict.fromkeys(urls))


def serve(worker, *, config_path: Path | None = None):
    state = worker.state
    with state.path.with_name(state.path.name + ".serve.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            worker.log("another service owns this queue", level="error")
            return 1
        try:
            state.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        workspaces.recover(worker.cfg.workdir)
        queue = Queue(state.conn)
        queue.recover()
        secret_names = (
            tuple(worker.cfg.notify_secret_names())
            if hasattr(worker.cfg, "notify_secret_names")
            else ()
        )
        base_urls = _model_base_urls(worker.cfg)
        if isinstance(state, State):
            state.recover_interrupted_pi_streams(secret_names=secret_names, extra_redact=base_urls)
        hub = (
            ActivityHub(
                db_path=state.path,
                secret_names=secret_names,
                redacted_values=base_urls,
            )
            if worker.cfg.service.ui
            else None
        )
        ui_server: UIServer | None = None
        original_log = worker.log
        original_pi_handler = getattr(worker, "pi_event_handler", None)
        daemon = Service(worker, queue, hub=hub)
        wake = Event()
        stopped = daemon.stopped
        signalled = False
        supervised = os.environ.get("SADOC_SUPERVISED_RESTART") == "1"

        def request_stop():
            stopped.set()
            wake.set()

        def request_run(job_key):
            key = daemon.request_run(job_key)
            if key:
                wake.set()
            return key

        if hub is not None:
            ui_server = UIServer(
                worker.cfg,
                state.path,
                hub,
                request_run=request_run,
                refresh_prs=daemon.refresh_prs,
                # A protected signing descriptor must be supplied anew by its launcher.
                request_restart=request_stop
                if supervised or KEY_FD_ENV not in os.environ
                else None,
                config_path=config_path,
            )
            try:
                url = ui_server.start()
            except (OSError, ValueError) as exc:
                hub.close()
                worker.log(
                    f"could not start UI on {worker.cfg.service.ui_host}:"
                    f"{worker.cfg.service.ui_port}: {exc}",
                    level="error",
                )
                return 1

            def tee_log(msg: str, *args, **kwargs) -> None:
                hub.record_log(
                    msg,
                    repo=kwargs.get("repo"),
                    level=kwargs.get("level", "info"),
                    data=kwargs.get("data"),
                )
                original_log(msg, *args, **kwargs)

            worker.log = tee_log
            worker.pi_event_handler = hub.record_pi_event
            if worker.cfg.service.ui_host.strip("[]").lower() not in (
                "127.0.0.1",
                "localhost",
                "::1",
            ):
                worker.log(
                    f"UI bound to non-loopback address {worker.cfg.service.ui_host}; "
                    "restrict network access or place behind an authenticated proxy",
                    level="warning",
                )
            worker.log(f"UI listening on {url}")

        def stop(signum, frame):
            nonlocal signalled
            signalled = True
            request_stop()

        previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
        poller = Thread(target=daemon.poll_prs, args=(stopped,), name="pr-status", daemon=True)
        guard = Thread(
            target=daemon.poll_malware, args=(stopped,), name="malware-check", daemon=True
        )
        guard.start()
        poller.start()
        try:
            while True:
                wake.clear()
                if stopped.is_set():
                    break
                try:
                    if daemon.tick():
                        worker.reset_discovery()
                        continue
                except Exception as exc:
                    if hub is not None:
                        hub.set_phase("idle", last_error=f"service refresh failed: {exc}")
                    worker.log(f"service refresh failed: {exc}", level="error")
                wake.wait(30)
        finally:
            stopped.set()
            poller.join()
            guard.join()
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            worker.log = original_log
            worker.pi_event_handler = original_pi_handler
            if ui_server is not None:
                ui_server.stop()
    if not signalled:
        worker.log("Restarting Sadoc to load the saved configuration")
        if not supervised:
            raise RestartRequested
    return 0
