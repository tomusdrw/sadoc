"""Durable scheduling for the single service worker. All timestamps are Unix seconds."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping

MONITOR_INTERVAL = 15 * 60
MONITOR_LOOKAHEAD = 5 * 60

_SCHEMA = """
CREATE TABLE IF NOT EXISTS service_jobs (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    repo TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    priority INTEGER NOT NULL,
    due REAL NOT NULL,
    claimed REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    interval REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS service_jobs_repo ON service_jobs(repo, kind);
CREATE TABLE IF NOT EXISTS service_priorities (
    repo TEXT PRIMARY KEY,
    offset INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS service_turns (
    repo TEXT NOT NULL,
    kind TEXT NOT NULL,
    priority INTEGER NOT NULL,
    served REAL NOT NULL,
    PRIMARY KEY (repo,kind,priority)
);
CREATE TABLE IF NOT EXISTS service_costs (
    repo TEXT NOT NULL,
    kind TEXT NOT NULL,
    seconds REAL NOT NULL,
    PRIMARY KEY (repo, kind)
);
"""

# Each repo earns two points per hour waiting for its turn. Dispatch spends
# the accumulated age of its peers in the same class, keeping a large backlog
# from monopolizing the worker. Security dispatch never spends routine age.
_RANKED = """
WITH estimated AS (
    SELECT j.*, t.served, coalesce(p.offset, 0) AS repo_priority,
        coalesce(c.seconds, CASE j.kind WHEN 'update' THEN 900 ELSE 120 END)
        AS estimate
    FROM service_jobs j
    LEFT JOIN service_costs c USING (repo, kind)
    LEFT JOIN service_priorities p USING (repo)
    LEFT JOIN service_turns t USING (repo, kind, priority)
)
SELECT *, priority + repo_priority + max(0, :now - max(due, coalesce(served, due))) / 1800.0
    AS score
FROM estimated
"""


class Queue:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        conn.executescript(_SCHEMA)

    def sync(
        self,
        repos: Iterable[str],
        prs: Iterable[tuple[str, int]],
        now: float,
        *,
        priorities: Mapping[str, int] | None = None,
    ) -> None:
        """Reconcile an authoritative scope/PR snapshot without resetting existing deadlines."""
        repos = set(repos)
        monitors = {f"monitor:{repo}:{number}": (repo, number) for repo, number in prs}
        with self.conn as db:
            db.execute("DELETE FROM service_priorities")
            if priorities:
                db.executemany(
                    "INSERT INTO service_priorities(repo,offset) VALUES (?,?)", priorities.items()
                )
            db.executemany(
                """INSERT OR IGNORE INTO service_jobs(key,kind,repo,priority,due,reason)
                   VALUES (?,'scan',?,20,?,'new repository')""",
                ((f"scan:{repo}", repo, now) for repo in repos),
            )
            db.executemany(
                """INSERT OR IGNORE INTO service_jobs(key,kind,repo,payload,priority,due,reason)
                   VALUES (?,'monitor',?,?,60,?,'open pull request')""",
                (
                    (key, repo, json.dumps({"number": n}), now)
                    for key, (repo, n) in monitors.items()
                ),
            )
            existing = db.execute("SELECT key, kind, repo FROM service_jobs").fetchall()
            stale = []
            for key, kind, repo in existing:
                keep = key in monitors if kind == "monitor" else repo in repos
                if not keep:
                    stale.append((key,))
            db.executemany("DELETE FROM service_jobs WHERE key=?", stale)

    def status(self, now: float, page: int = 1) -> list[sqlite3.Row]:
        """Show running work first, then ready work in dispatch order, then future jobs."""
        return self.conn.execute(
            _RANKED
            + """ORDER BY claimed IS NULL, max(0, due - :now), score DESC, served, estimate, due, key LIMIT 100 OFFSET :offset""",
            {"now": now, "offset": (page - 1) * 100},
        ).fetchall()

    def claim(
        self,
        now: float,
        remaining: float | None,
        allow_updates: bool,
        *,
        window_seconds: float | None = None,
    ) -> sqlite3.Row | None:
        """Take one ready job fitting the open window; remaining=None means 24/7."""
        if remaining is not None and remaining <= 0:
            return None
        with self.conn as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM service_jobs WHERE claimed IS NOT NULL LIMIT 1"
            ).fetchone():
                return None
            candidates = db.execute(
                _RANKED
                + """WHERE due <= :now AND (:updates OR kind != 'update')
                     ORDER BY score DESC, served, estimate, due, key""",
                {"now": now, "updates": allow_updates},
            )
            monitors = db.execute(
                _RANKED
                + """WHERE kind='monitor' AND due > :now AND due <= :limit
                     ORDER BY due""",
                {"now": now, "limit": now + min(MONITOR_LOOKAHEAD, remaining or MONITOR_LOOKAHEAD)},
            ).fetchall()
            for job in candidates:
                if remaining is not None and job["estimate"] > remaining:
                    # Reserve an early slot for a job that repeatedly misses the
                    # cutoff, allowing one polling tick of slack in short windows.
                    early = window_seconds is None or (
                        remaining >= window_seconds - max(30, 0.1 * window_seconds)
                    )
                    if not early or now - job["due"] < 86400:
                        continue
                if any(
                    monitor["score"] > job["score"] and now + job["estimate"] > monitor["due"]
                    for monitor in monitors
                ):
                    continue
                db.execute("UPDATE service_jobs SET claimed=? WHERE key=?", (now, job["key"]))
                claimed = db.execute(
                    _RANKED + "WHERE key=:key", {"now": now, "key": job["key"]}
                ).fetchone()
                db.execute(
                    """INSERT INTO service_turns(repo,kind,priority,served) VALUES (?,?,?,?)
                       ON CONFLICT(repo,kind,priority) DO UPDATE SET served=excluded.served""",
                    (job["repo"], job["kind"], job["priority"], now),
                )
                return claimed
        return None

    def _cost(self, job: sqlite3.Row, duration: float) -> None:
        self.conn.execute(
            """INSERT INTO service_costs(repo,kind,seconds) VALUES (?,?,?)
               ON CONFLICT(repo,kind) DO UPDATE SET seconds=0.5*(seconds+excluded.seconds)""",
            (job["repo"], job["kind"], max(1, duration)),
        )

    def scanned(
        self,
        job: sqlite3.Row,
        groups: Iterable[tuple[str, int, dict]],
        next_due: float,
        duration: float,
        reason: str,
    ) -> None:
        """Replace this repository's pending group set and schedule its next scan atomically."""
        now = job["claimed"] + duration
        repo = job["repo"]
        with self.conn as db:
            self._cost(job, duration)
            self._replace_groups(db, repo, groups, now)
            db.execute(
                """UPDATE service_jobs SET due=?, interval=?, reason=?, claimed=NULL, attempts=0
                   WHERE key=?""",
                (next_due, max(0, next_due - now), reason, job["key"]),
            )

    def _replace_groups(self, db, repo, groups, now):
        live = set()
        for suffix, priority, payload in groups:
            key = f"update:{repo}:{suffix}"
            live.add(key)
            db.execute(
                """INSERT INTO service_jobs(key,kind,repo,payload,priority,due,reason)
                   VALUES (?,'update',?,?,?,?,'detected update group')
                   ON CONFLICT(key) DO UPDATE SET payload=excluded.payload,
                       priority=excluded.priority""",
                (key, repo, json.dumps(payload), priority, now),
            )
        previous = db.execute(
            "SELECT key FROM service_jobs WHERE repo=? AND kind='update'", (repo,)
        ).fetchall()
        db.executemany(
            "DELETE FROM service_jobs WHERE key=?",
            ((key,) for (key,) in previous if key not in live),
        )

    def regroup(self, job, groups, now):
        """Replace stale update footprints without moving the planned scan deadline."""
        with self.conn as db:
            self._replace_groups(db, job["repo"], groups, now)

    def done(self, job: sqlite3.Row, now: float, duration: float) -> None:
        with self.conn as db:
            self._cost(job, duration)
            if job["kind"] == "monitor":
                db.execute(
                    """UPDATE service_jobs SET due=?, claimed=NULL, attempts=0,
                       reason='open pull request' WHERE key=?""",
                    (now + MONITOR_INTERVAL, job["key"]),
                )
            else:
                db.execute("DELETE FROM service_jobs WHERE key=?", (job["key"],))

    def blocked(self, job: sqlite3.Row, now: float) -> None:
        """An open pull request still owns this group's files; check again next cycle."""
        with self.conn as db:
            db.execute(
                """UPDATE service_jobs SET due=?, claimed=NULL,
                   reason='waiting for overlapping pull request' WHERE key=?""",
                (now + MONITOR_INTERVAL, job["key"]),
            )

    def failed(self, job: sqlite3.Row, now: float) -> None:
        """Preserve the job and retry after five minutes, doubling to a six-hour ceiling."""
        delay = min(6 * 3600, 300 * 2 ** min(job["attempts"], 7))
        with self.conn as db:
            self._cost(job, now - job["claimed"])
            db.execute(
                """UPDATE service_jobs SET due=?, attempts=attempts+1,
                   claimed=NULL, reason='retry after failure' WHERE key=?""",
                (now + delay, job["key"]),
            )

    def recover(self) -> None:
        """Called once with the exclusive service lock, before dispatch resumes."""
        with self.conn as db:
            db.execute("UPDATE service_jobs SET claimed=NULL WHERE claimed IS NOT NULL")
