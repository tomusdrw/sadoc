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
CREATE TABLE IF NOT EXISTS service_manual (
    key TEXT PRIMARY KEY,
    requested_at REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS clear_manual_job AFTER DELETE ON service_jobs
BEGIN
    DELETE FROM service_manual WHERE key=OLD.key;
END;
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
    SELECT j.*, m.key AS manual_key, t.served, coalesce(p.offset, 0) AS repo_priority,
        coalesce(c.seconds, CASE j.kind WHEN 'update' THEN 900 ELSE 120 END)
        AS estimate
    FROM service_jobs j
    LEFT JOIN service_manual m USING (key)
    LEFT JOIN service_costs c USING (repo, kind)
    LEFT JOIN service_priorities p USING (repo)
    LEFT JOIN service_turns t USING (repo, kind, priority)
)
SELECT *, priority + repo_priority + max(0, :now - max(due, coalesce(served, due))) / 1800.0
    AS score
FROM estimated
"""


# Dependency updates and PR-mode custom jobs share the publication budget.
_BUDGET = "(:updates OR (kind != 'update' AND (kind != 'custom' OR json_extract(payload,'$.mode') = 'report')))"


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
        disabled: frozenset | set = frozenset(),
        custom: Mapping[tuple[str, str], str] | None = None,
    ) -> None:
        """Reconcile an authoritative scope/PR snapshot without resetting existing deadlines."""
        repos = set(repos)
        monitors = {
            f"monitor:{repo}:{number}": (repo, number)
            for repo, number in prs
            if (repo, "monitor") not in disabled
        }
        custom_jobs = {
            f"custom:{repo}:{key}": (repo, json.dumps({"id": key, "mode": mode}))
            for (repo, key), mode in (custom or {}).items()
        }
        with self.conn as db:
            db.execute("DELETE FROM service_priorities")
            if priorities:
                db.executemany(
                    "INSERT INTO service_priorities(repo,offset) VALUES (?,?)", priorities.items()
                )
            db.executemany(
                """INSERT OR IGNORE INTO service_jobs(key,kind,repo,priority,due,reason)
                   VALUES (?,'scan',?,20,?,'new repository')""",
                ((f"scan:{repo}", repo, now) for repo in repos if (repo, "scan") not in disabled),
            )
            db.executemany(
                """INSERT OR IGNORE INTO service_jobs(key,kind,repo,payload,priority,due,reason)
                   VALUES (?,'monitor',?,?,60,?,'open pull request')""",
                (
                    (key, repo, json.dumps({"number": n}), now)
                    for key, (repo, n) in monitors.items()
                ),
            )
            db.executemany(
                """INSERT INTO service_jobs(key,kind,repo,payload,priority,due,reason)
                   VALUES (?,'custom',?,?,25,?,'nightly custom run')
                   ON CONFLICT(key) DO UPDATE SET payload=excluded.payload""",
                ((key, repo, payload, now) for key, (repo, payload) in custom_jobs.items()),
            )
            existing = db.execute(
                "SELECT key, kind, repo FROM service_jobs WHERE claimed IS NULL"
            ).fetchall()
            stale = []
            for key, kind, repo in existing:
                if kind == "custom":
                    keep = key in custom_jobs
                elif kind == "monitor":
                    keep = key in monitors
                else:
                    keep = repo in repos and (repo, kind) not in disabled
                if not keep:
                    stale.append((key,))
            db.executemany("DELETE FROM service_jobs WHERE key=?", stale)

    def status(self, now: float, page: int = 1, *, after: str = "") -> list[sqlite3.Row]:
        """Browse by immutable job key so state transitions do not reorder the display."""
        return self.conn.execute(
            _RANKED + """WHERE key > :after ORDER BY key LIMIT 100 OFFSET :offset""",
            {"now": now, "after": after, "offset": (page - 1) * 100},
        ).fetchall()

    @staticmethod
    def request_run(db, job_key, now, allow_updates):
        """Mark an existing unclaimed job for one dispatch outside the schedule."""
        with db:
            db.execute("BEGIN IMMEDIATE")
            if job_key is None:
                row = db.execute(
                    _RANKED
                    + f"""WHERE claimed IS NULL AND {_BUDGET}
                    ORDER BY max(due, :now), score DESC, served, estimate, due, key LIMIT 1""",
                    {"now": now, "updates": allow_updates},
                ).fetchone()
            else:
                row = db.execute(
                    f"SELECT key FROM service_jobs WHERE key=:key AND claimed IS NULL AND {_BUDGET}",
                    {"key": job_key, "updates": allow_updates},
                ).fetchone()
            if row is None:
                return None
            key = row["key"]
            db.execute(
                "INSERT OR IGNORE INTO service_manual VALUES (?, ?)",
                (key, now),
            )
            return key

    def manual_pending(self, allow_updates):
        return (
            self.conn.execute(
                f"SELECT 1 FROM service_manual JOIN service_jobs USING (key) WHERE {_BUDGET} LIMIT 1",
                {"updates": allow_updates},
            ).fetchone()
            is not None
        )

    def claim(
        self,
        now: float,
        remaining: float | None,
        allow_updates: bool,
        *,
        window_seconds: float | None = None,
    ) -> sqlite3.Row | None:
        """Take one ready job fitting the open window; remaining=None means 24/7."""
        with self.conn as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM service_jobs WHERE claimed IS NOT NULL LIMIT 1"
            ).fetchone():
                return None
            candidates = db.execute(
                _RANKED
                + f"""WHERE (manual_key IS NOT NULL OR (:open AND due <= :now)) AND {_BUDGET}
                     ORDER BY (manual_key IS NOT NULL) DESC, score DESC, served, estimate, due, key""",
                {"now": now, "updates": allow_updates, "open": remaining is None or remaining > 0},
            )
            monitors = db.execute(
                _RANKED
                + """WHERE kind='monitor' AND due > :now AND due <= :limit
                     ORDER BY due""",
                {"now": now, "limit": now + min(MONITOR_LOOKAHEAD, remaining or MONITOR_LOOKAHEAD)},
            ).fetchall()
            for job in candidates:
                if (
                    job["manual_key"] is None
                    and remaining is not None
                    and job["estimate"] > remaining
                ):
                    # Reserve an early slot for a job that repeatedly misses the
                    # cutoff, allowing one polling tick of slack in short windows.
                    early = window_seconds is None or (
                        remaining >= window_seconds - max(30, 0.1 * window_seconds)
                    )
                    if not early or now - job["due"] < 86400:
                        continue
                if job["manual_key"] is None and any(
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
            db.execute("DELETE FROM service_manual WHERE key=?", (job["key"],))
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
            db.execute("DELETE FROM service_manual WHERE key=?", (job["key"],))
            self._cost(job, duration)
            if job["kind"] == "monitor":
                db.execute(
                    """UPDATE service_jobs SET due=?, claimed=NULL, attempts=0,
                       reason='open pull request' WHERE key=?""",
                    (now + MONITOR_INTERVAL, job["key"]),
                )
            else:
                db.execute("DELETE FROM service_jobs WHERE key=?", (job["key"],))

    def discard(self, job):
        """A claim that is no longer enabled must leave the queue."""
        with self.conn as db:
            db.execute("DELETE FROM service_jobs WHERE key=?", (job["key"],))

    def blocked(self, job: sqlite3.Row, now: float) -> None:
        """An open pull request still owns this group's files; check again next cycle."""
        self.defer(job, now + MONITOR_INTERVAL, "waiting for overlapping pull request")

    def defer(self, job, due, reason):
        with self.conn as db:
            db.execute("DELETE FROM service_manual WHERE key=?", (job["key"],))
            db.execute(
                """UPDATE service_jobs SET due=?, claimed=NULL,
                   reason=? WHERE key=?""",
                (due, reason, job["key"]),
            )

    def failed(self, job: sqlite3.Row, now: float) -> None:
        """Preserve the job and retry after five minutes, doubling to a six-hour ceiling."""
        delay = min(6 * 3600, 300 * 2 ** min(job["attempts"], 7))
        with self.conn as db:
            db.execute("DELETE FROM service_manual WHERE key=?", (job["key"],))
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
