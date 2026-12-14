"""Persistent state for sadoc (SQLite).

Everything the nightly run needs to resume lives here: which repos are in scope,
which dependency updates were detected, which PRs are open, and what happened in
each attempt. A crashed run resumes from this without re-doing work or
double-opening PRs.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .config import HOME
from .live_pi import PI_STREAM_MAX_ROWS, build_persisted_record, deserialize_persisted_stream

DEFAULT_DB = HOME / "state.db"

METRICS_SNAPSHOT_INTERVAL = 15 * 60
METRICS_SNAPSHOT_FIELDS = (
    "queue_total",
    "queue_running",
    "queue_ready",
    "queue_overdue",
    "queue_scheduled",
    "queue_retrying",
    "queue_blocked",
    "queue_update",
    "queue_monitor",
    "queue_custom",
    "queue_scan",
    "prs_open",
    "prs_merged",
    "prs_closed",
    "repos_in_scope",
    "repos_excluded",
    "outdated_total",
    "outdated_major",
    "outdated_minor",
    "outdated_patch",
)


def read_metrics_snapshot(conn: sqlite3.Connection | None, now: float) -> dict[str, int | float]:
    """Read a live point-in-time snapshot from SQLite, tolerating missing tables."""

    def _one(sql: str, params=()):
        if conn is None:
            return None
        try:
            return conn.execute(sql, params).fetchone()
        except sqlite3.OperationalError:
            return None

    q = _one(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN claimed IS NOT NULL THEN 1 ELSE 0 END) AS running, "
        "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) LIKE '%overlapping%' THEN 1 ELSE 0 END) AS blocked, "
        "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' AND attempts > 0 AND due > :now THEN 1 ELSE 0 END) AS retrying, "
        "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' AND due <= :now AND (:now - due) >= 60 THEN 1 ELSE 0 END) AS overdue, "
        "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' AND due <= :now THEN 1 ELSE 0 END) AS ready, "
        "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' AND attempts = 0 AND due > :now THEN 1 ELSE 0 END) AS scheduled, "
        "SUM(CASE WHEN kind='update' THEN 1 ELSE 0 END) AS update_n, "
        "SUM(CASE WHEN kind='monitor' THEN 1 ELSE 0 END) AS monitor_n, "
        "SUM(CASE WHEN kind='custom' THEN 1 ELSE 0 END) AS custom_n, "
        "SUM(CASE WHEN kind='scan' THEN 1 ELSE 0 END) AS scan_n "
        "FROM service_jobs",
        {"now": now},
    )
    p = _one(
        "SELECT "
        "SUM(CASE WHEN state='open' THEN 1 ELSE 0 END) AS open_n, "
        "SUM(CASE WHEN state='merged' THEN 1 ELSE 0 END) AS merged_n, "
        "SUM(CASE WHEN state='closed' THEN 1 ELSE 0 END) AS closed_n "
        "FROM dashboard_prs"
    )
    if p is None:
        p = _one(
            "SELECT "
            "SUM(CASE WHEN state='open' THEN 1 ELSE 0 END) AS open_n, "
            "SUM(CASE WHEN state='merged' THEN 1 ELSE 0 END) AS merged_n, "
            "SUM(CASE WHEN state='closed' THEN 1 ELSE 0 END) AS closed_n "
            "FROM prs"
        )
    r = _one(
        "SELECT "
        "SUM(CASE WHEN in_scope=1 THEN 1 ELSE 0 END) AS in_scope, "
        "SUM(CASE WHEN in_scope=0 THEN 1 ELSE 0 END) AS excluded "
        "FROM repos"
    )
    d = _one(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN bump_kind='major' THEN 1 ELSE 0 END) AS major, "
        "SUM(CASE WHEN bump_kind='minor' THEN 1 ELSE 0 END) AS minor, "
        "SUM(CASE WHEN bump_kind='patch' THEN 1 ELSE 0 END) AS patch "
        "FROM deps WHERE bump_kind IS NOT NULL"
    )
    return {
        "ts": float(now),
        "queue_total": int((q["total"] or 0) if q else 0),
        "queue_running": int((q["running"] or 0) if q else 0),
        "queue_ready": int((q["ready"] or 0) if q else 0),
        "queue_overdue": int((q["overdue"] or 0) if q else 0),
        "queue_scheduled": int((q["scheduled"] or 0) if q else 0),
        "queue_retrying": int((q["retrying"] or 0) if q else 0),
        "queue_blocked": int((q["blocked"] or 0) if q else 0),
        "queue_update": int((q["update_n"] or 0) if q else 0),
        "queue_monitor": int((q["monitor_n"] or 0) if q else 0),
        "queue_custom": int((q["custom_n"] or 0) if q else 0),
        "queue_scan": int((q["scan_n"] or 0) if q else 0),
        "prs_open": int((p["open_n"] or 0) if p else 0),
        "prs_merged": int((p["merged_n"] or 0) if p else 0),
        "prs_closed": int((p["closed_n"] or 0) if p else 0),
        "repos_in_scope": int((r["in_scope"] or 0) if r else 0),
        "repos_excluded": int((r["excluded"] or 0) if r else 0),
        "outdated_total": int((d["total"] or 0) if d else 0),
        "outdated_major": int((d["major"] or 0) if d else 0),
        "outdated_minor": int((d["minor"] or 0) if d else 0),
        "outdated_patch": int((d["patch"] or 0) if d else 0),
    }


SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
    owner TEXT NOT NULL,
    name  TEXT NOT NULL,
    default_branch TEXT,
    is_fork INTEGER DEFAULT 0,
    is_archived INTEGER DEFAULT 0,
    pushed_at TEXT,
    in_scope INTEGER DEFAULT 0,
    scope_reason TEXT,
    last_scan_at REAL,
    PRIMARY KEY (owner, name)
);

CREATE TABLE IF NOT EXISTS release_observations (
    ecosystem TEXT NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL, first_seen REAL NOT NULL,
    PRIMARY KEY (ecosystem, name, version)
);
CREATE TABLE IF NOT EXISTS deps (
    repo TEXT NOT NULL,
    manifest TEXT NOT NULL,
    ecosystem TEXT NOT NULL,
    name TEXT NOT NULL,
    section TEXT,
    dep_kind TEXT,
    current TEXT,
    latest TEXT,
    bump_kind TEXT,
    action TEXT DEFAULT 'manifest',
    installed TEXT,
    constraint_text TEXT,
    first_seen REAL,
    last_seen REAL,
    PRIMARY KEY (repo, manifest, name)
);

CREATE TABLE IF NOT EXISTS prs (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    tier TEXT,
    title TEXT,
    url TEXT,
    branch TEXT,
    state TEXT DEFAULT 'open',
    created_at REAL,
    updated_at REAL,
    last_checked REAL,
    mergeable TEXT,
    review_decision TEXT,
    checks_state TEXT,
    checked_head TEXT,
    checks_missing_since REAL,
    auto_merged INTEGER DEFAULT 0,
    ci_attempts INTEGER DEFAULT 0,
    ci_repair_note TEXT DEFAULT '',
    PRIMARY KEY (repo, number)
);

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT,
    pr_number INTEGER,
    stage TEXT,
    attempt INTEGER,
    started_at REAL,
    ended_at REAL,
    status TEXT,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL,
    repo TEXT,
    level TEXT,
    message TEXT,
    data TEXT
);

CREATE TABLE IF NOT EXISTS pr_comments (
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    comment_id TEXT NOT NULL,
    created_at REAL,
    processed_at REAL,
    outcome TEXT,
    PRIMARY KEY (repo, pr_number, comment_id)
);

CREATE TABLE IF NOT EXISTS repo_setup (
    repo TEXT NOT NULL,
    verify_command TEXT,
    prerequisites TEXT,
    notes TEXT,
    status TEXT,
    created_at REAL,
    updated_at REAL,
    PRIMARY KEY (repo)
);

CREATE TABLE IF NOT EXISTS pr_details (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    ref_id TEXT,
    tier TEXT,
    model TEXT,
    base_url TEXT,
    branch TEXT,
    updates TEXT,
    agent_notes TEXT,
    operator_notes TEXT,
    review_note TEXT,
    verify_output TEXT,
    transcript TEXT,
    created_at REAL,
    PRIMARY KEY (repo, number)
);

CREATE TABLE IF NOT EXISTS failure_incidents (
    key TEXT PRIMARY KEY, repo TEXT NOT NULL, scope TEXT NOT NULL,
    first_seen REAL NOT NULL, last_seen REAL NOT NULL, occurrences INTEGER NOT NULL,
    delivery_claim REAL, delivered INTEGER NOT NULL DEFAULT 0, resolved_at REAL
);

CREATE TABLE IF NOT EXISTS notification_claims (
    dedupe_key TEXT PRIMARY KEY, claimed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    dedupe_key TEXT PRIMARY KEY,
    ts REAL,
    repo TEXT,
    pr_number INTEGER,
    kind TEXT,
    subject TEXT,
    sent_id TEXT,
    ok INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS metrics_snapshots (
    ts REAL PRIMARY KEY,
    queue_total INTEGER NOT NULL DEFAULT 0,
    queue_running INTEGER NOT NULL DEFAULT 0,
    queue_ready INTEGER NOT NULL DEFAULT 0,
    queue_overdue INTEGER NOT NULL DEFAULT 0,
    queue_scheduled INTEGER NOT NULL DEFAULT 0,
    queue_retrying INTEGER NOT NULL DEFAULT 0,
    queue_blocked INTEGER NOT NULL DEFAULT 0,
    queue_update INTEGER NOT NULL DEFAULT 0,
    queue_monitor INTEGER NOT NULL DEFAULT 0,
    queue_custom INTEGER NOT NULL DEFAULT 0,
    queue_scan INTEGER NOT NULL DEFAULT 0,
    prs_open INTEGER NOT NULL DEFAULT 0,
    prs_merged INTEGER NOT NULL DEFAULT 0,
    prs_closed INTEGER NOT NULL DEFAULT 0,
    repos_in_scope INTEGER NOT NULL DEFAULT 0,
    repos_excluded INTEGER NOT NULL DEFAULT 0,
    outdated_total INTEGER NOT NULL DEFAULT 0,
    outdated_major INTEGER NOT NULL DEFAULT 0,
    outdated_minor INTEGER NOT NULL DEFAULT 0,
    outdated_patch INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_deps_repo ON deps(repo);
CREATE INDEX IF NOT EXISTS idx_prs_state ON prs(state);
CREATE INDEX IF NOT EXISTS idx_prs_branch ON prs(repo, branch, number);
CREATE INDEX IF NOT EXISTS idx_open_pr_keys ON prs(state, repo, number) WHERE state='open';
CREATE INDEX IF NOT EXISTS idx_events_repo ON events(repo, ts);
"""

PI_STREAMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS pi_streams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id INTEGER,
    job_key TEXT,
    repo TEXT,
    kind TEXT,
    stage TEXT,
    model TEXT,
    mode TEXT,
    status TEXT,
    status_detail TEXT,
    job_status TEXT,
    turn INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 0,
    interrupted INTEGER NOT NULL DEFAULT 0,
    started_at REAL,
    updated_at REAL,
    finished_at REAL,
    usage TEXT,
    items_count INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pi_streams_attempt_id
    ON pi_streams(attempt_id) WHERE attempt_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_pi_streams_updated_at
    ON pi_streams(updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_pi_streams_repo
    ON pi_streams(repo, updated_at DESC, id DESC);
"""

SCHEMA = SCHEMA + PI_STREAMS_SCHEMA

_PI_STREAM_COLS = (
    "attempt_id",
    "job_key",
    "repo",
    "kind",
    "stage",
    "model",
    "mode",
    "status",
    "status_detail",
    "job_status",
    "turn",
    "active",
    "interrupted",
    "started_at",
    "updated_at",
    "finished_at",
    "usage",
    "items_count",
    "payload",
)
_PI_STREAM_UPDATE_SQL = ", ".join(f"{col}=?" for col in _PI_STREAM_COLS)
_PI_STREAM_INSERT_SQL = (
    f"INSERT INTO pi_streams ({', '.join(_PI_STREAM_COLS)}) "
    f"VALUES ({', '.join('?' for _ in _PI_STREAM_COLS)})"
)


def _pi_stream_values(record: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        record.get("attempt_id"),
        record.get("job_key"),
        record.get("repo"),
        record.get("kind"),
        record.get("stage"),
        record.get("model"),
        record.get("mode"),
        record.get("status"),
        record.get("status_detail"),
        record.get("job_status"),
        int(record.get("turn") or 0),
        int(bool(record.get("active"))),
        int(bool(record.get("interrupted"))),
        record.get("started_at"),
        record.get("updated_at"),
        record.get("finished_at"),
        record.get("usage_json") or "{}",
        int(record.get("items_count") or 0),
        record["payload_json"],
    )


def _row_dict(cursor: sqlite3.Cursor, row: Any) -> dict[str, Any]:
    if hasattr(row, "keys"):
        return dict(row)
    cols = [d[0] for d in (cursor.description or ())]
    return dict(zip(cols, row, strict=True))


def upsert_pi_stream(
    conn: sqlite3.Connection,
    record: Mapping[str, Any],
    *,
    stream_id: int | None = None,
    max_rows: int = PI_STREAM_MAX_ROWS,
) -> int:
    """Insert or update a persisted Live Wire Pi stream row and prune older rows."""
    values = _pi_stream_values(record)
    attempt_id = record.get("attempt_id")
    row_id: int | None = None

    if attempt_id is not None:
        existing = conn.execute(
            "SELECT id FROM pi_streams WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        if existing is not None:
            row_id = int(existing[0])
            if stream_id is not None and stream_id != row_id:
                conn.execute(
                    "DELETE FROM pi_streams WHERE id=? AND attempt_id IS NULL",
                    (stream_id,),
                )
            conn.execute(
                f"UPDATE pi_streams SET {_PI_STREAM_UPDATE_SQL} WHERE id=?", (*values, row_id)
            )
        elif stream_id is not None:
            cur = conn.execute(
                f"UPDATE pi_streams SET {_PI_STREAM_UPDATE_SQL} "
                "WHERE id=? AND (attempt_id IS NULL OR attempt_id=?)",
                (*values, stream_id, attempt_id),
            )
            if cur.rowcount:
                row_id = int(stream_id)
    elif stream_id is not None:
        cur = conn.execute(
            f"UPDATE pi_streams SET {_PI_STREAM_UPDATE_SQL} WHERE id=? AND attempt_id IS NULL",
            (*values, stream_id),
        )
        if cur.rowcount:
            row_id = int(stream_id)

    if row_id is None:
        cur = conn.execute(_PI_STREAM_INSERT_SQL, values)
        row_id = int(cur.lastrowid)

    if max_rows > 0:
        conn.execute(
            "DELETE FROM pi_streams WHERE id != ? AND id NOT IN ("
            "SELECT id FROM pi_streams WHERE id != ? "
            "ORDER BY COALESCE(updated_at, started_at, 0) DESC, id DESC LIMIT ?"
            ")",
            (row_id, row_id, max(0, int(max_rows) - 1)),
        )
    return row_id


def recover_interrupted_pi_streams(
    conn: sqlite3.Connection,
    now: float | None = None,
    *,
    secret_names: Iterable[str] = (),
    extra_redact: Iterable[str] = (),
) -> int:
    """Mark any Pi streams left ``active=1`` after a crash or restart as interrupted."""
    try:
        cur = conn.execute("SELECT * FROM pi_streams WHERE active = 1")
        rows = [_row_dict(cur, row) for row in cur.fetchall()]
    except sqlite3.OperationalError:
        return 0
    if not rows:
        return 0
    ts = time.time() if now is None else now
    for row in rows:
        snap = deserialize_persisted_stream(
            row,
            mark_interrupted_if_active=True,
            secret_names=secret_names,
            extra_redact=extra_redact,
            now=ts,
        )
        rec = build_persisted_record(snap, secret_names=secret_names, extra_redact=extra_redact)
        conn.execute(
            "UPDATE pi_streams SET active=0, interrupted=1, status=?, status_detail=?, "
            "job_status=?, finished_at=?, items_count=?, usage=?, payload=? WHERE id=?",
            (
                rec["status"],
                rec["status_detail"],
                rec["job_status"],
                rec["finished_at"],
                rec["items_count"],
                rec["usage_json"],
                rec["payload_json"],
                row["id"],
            ),
        )
    return len(rows)


def read_latest_pi_stream(conn: sqlite3.Connection | None) -> sqlite3.Row | None:
    if conn is None:
        return None
    try:
        return conn.execute(
            "SELECT * FROM pi_streams ORDER BY COALESCE(updated_at, started_at, 0) DESC, id DESC LIMIT 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return None


def read_attempt_pi_stream(conn: sqlite3.Connection | None, attempt_id: int) -> sqlite3.Row | None:
    if conn is None:
        return None
    try:
        return conn.execute(
            "SELECT * FROM pi_streams WHERE attempt_id=? LIMIT 1", (attempt_id,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None


def read_pi_stream_by_id(conn: sqlite3.Connection | None, stream_id: int) -> sqlite3.Row | None:
    if conn is None:
        return None
    try:
        return conn.execute("SELECT * FROM pi_streams WHERE id=? LIMIT 1", (stream_id,)).fetchone()
    except sqlite3.OperationalError:
        return None


def list_pi_streams(
    conn: sqlite3.Connection | None, *, repo: str = "", limit: int = 25
) -> list[sqlite3.Row]:
    if conn is None:
        return []
    limit = max(1, min(int(limit), PI_STREAM_MAX_ROWS))
    cols = (
        "id, attempt_id, job_key, repo, kind, stage, model, mode, status, status_detail, "
        "job_status, turn, active, interrupted, started_at, updated_at, finished_at, usage, items_count"
    )
    q = repo.strip().casefold()
    try:
        if q:
            return list(
                conn.execute(
                    f"SELECT {cols} FROM pi_streams WHERE lower(coalesce(repo,'')) LIKE ? "
                    "ORDER BY COALESCE(updated_at, started_at, 0) DESC, id DESC LIMIT ?",
                    (f"%{q}%", limit),
                )
            )
        return list(
            conn.execute(
                f"SELECT {cols} FROM pi_streams "
                "ORDER BY COALESCE(updated_at, started_at, 0) DESC, id DESC LIMIT ?",
                (limit,),
            )
        )
    except sqlite3.OperationalError:
        return []


class State:
    # Columns added after the first release. An existing database is migrated in
    # place, so an upgrade does not lose the history.
    MIGRATIONS = {
        "pr_details": {"operator_notes": "TEXT", "review_note": "TEXT"},
        "prs": {
            "checked_head": "TEXT",
            "checks_missing_since": "REAL",
            "ci_attempts": "INTEGER DEFAULT 0",
            "ci_repair_note": "TEXT DEFAULT ''",
            "conflict_attempts": "INTEGER DEFAULT 0",
            "github_state": "TEXT",
            "status_checked_at": "REAL",
        },
        "repo_setup": {
            "setup_command": "TEXT DEFAULT ''",
            "fingerprint": "TEXT DEFAULT ''",
            "ci_only": "TEXT DEFAULT ''",
            "verify_output": "TEXT DEFAULT ''",
            "build_inputs": "TEXT DEFAULT ''",
            "diagnostics": "TEXT DEFAULT ''",
            "baseline_evidence": "TEXT DEFAULT ''",
            "blocker_ids": "TEXT DEFAULT ''",
        },
    }

    def __init__(self, path: str | Path = DEFAULT_DB, *, worker: bool = False):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._worker = worker
        self.conn = sqlite3.connect(str(self.path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        if not worker:
            self.conn.executescript(SCHEMA)
            self._migrate()
            self.conn.commit()

    def _migrate(self) -> None:
        # A monitor and a reminder can start together after an upgrade.
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            for table, columns in self.MIGRATIONS.items():
                existing = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in existing:
                        self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        # Dashboard observations must not consume a merge before monitor_pr can
        # send the notification and check whether a release is owed.
        with self.conn:
            self.conn.executescript("""
                BEGIN;
                CREATE VIEW IF NOT EXISTS dashboard_prs AS
                SELECT repo, number, tier, title, url, branch,
                       coalesce(github_state, state) AS state, created_at, updated_at,
                       last_checked, mergeable, review_decision, checks_state, auto_merged,
                       ci_attempts, conflict_attempts, status_checked_at
                FROM prs;
                CREATE TRIGGER IF NOT EXISTS reset_pr_observation AFTER UPDATE OF state ON prs
                BEGIN
                    UPDATE prs SET github_state=NULL, status_checked_at=NULL
                    WHERE repo=NEW.repo AND number=NEW.number;
                END;
            """)
        # Older doctor runs saved the PR URL but always keyed the row by zero.
        with self.tx() as conn:
            rows = conn.execute("SELECT repo, url FROM prs WHERE number=0 AND tier='D'").fetchall()
            for row in rows:
                prefix = f"https://github.com/{row['repo']}/pull/"
                match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]{0,9})", row["url"] or "")
                if match:
                    conn.execute(
                        "UPDATE OR IGNORE prs SET number=? WHERE repo=? AND number=0",
                        (int(match[1]), row["repo"]),
                    )
                    # A real-number row, if present, already owns this PR's state.
                    conn.execute("DELETE FROM prs WHERE repo=? AND number=0", (row["repo"],))

    @contextmanager
    def tx(self):
        try:
            if self._worker:
                # The coordinator initializes the schema before any worker starts.
                # Each worker connection acquires SQLite's writer lock up front.
                self.conn.execute("BEGIN IMMEDIATE")
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # ------------------------------------------------------------- repos
    def upsert_repo(self, owner: str, name: str, **fields) -> None:
        cols = ["owner", "name"] + list(fields)
        placeholders = ",".join("?" for _ in cols)
        updates = ",".join(f"{c}=excluded.{c}" for c in cols[2:])
        with self.tx() as c:
            c.execute(
                f"INSERT INTO repos ({','.join(cols)}) VALUES ({placeholders}) "
                f"ON CONFLICT(owner,name) DO UPDATE SET {updates}",
                [owner, name] + list(fields.values()),
            )

    def set_scope(self, owner: str, name: str, in_scope: bool, reason: str) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE repos SET in_scope=?, scope_reason=? WHERE owner=? AND name=?",
                (int(in_scope), reason, owner, name),
            )

    def record_scope(self, snapshot):
        with self.tx() as conn:
            conn.executemany(
                """INSERT INTO repos(owner,name,default_branch,is_fork,is_archived,pushed_at,
                                     in_scope,scope_reason) VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(owner,name) DO UPDATE SET default_branch=excluded.default_branch,
                   is_fork=excluded.is_fork, is_archived=excluded.is_archived,
                   pushed_at=excluded.pushed_at, in_scope=excluded.in_scope,
                   scope_reason=excluded.scope_reason""",
                snapshot,
            )

    def scoped_repos(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM repos WHERE in_scope=1 ORDER BY name"))

    # -------------------------------------------------------------- deps
    def first_seen_release(self, ecosystem: str, name: str, version: str, now: float) -> float:
        key = ecosystem, name, version
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO release_observations VALUES (?,?,?,?)", (*key, now))
            return c.execute(
                "SELECT first_seen FROM release_observations WHERE ecosystem=? AND name=? AND version=?",
                key,
            ).fetchone()[0]

    def record_dep(self, repo: str, dep: dict) -> None:
        now = time.time()
        with self.tx() as c:
            c.execute(
                "INSERT INTO deps (repo,manifest,ecosystem,name,section,dep_kind,"
                "current,latest,bump_kind,action,installed,constraint_text,first_seen,last_seen) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(repo,manifest,name) DO UPDATE SET "
                "ecosystem=excluded.ecosystem, section=excluded.section,"
                "dep_kind=excluded.dep_kind, current=excluded.current,"
                "latest=excluded.latest, bump_kind=excluded.bump_kind,"
                "action=excluded.action, installed=excluded.installed, "
                "constraint_text=excluded.constraint_text, "
                "last_seen=excluded.last_seen",
                (
                    repo,
                    dep["manifest"],
                    dep["ecosystem"],
                    dep["name"],
                    dep.get("section"),
                    dep.get("kind"),
                    dep.get("current"),
                    dep.get("latest"),
                    dep.get("bump_kind"),
                    dep.get("action", "manifest"),
                    dep.get("installed"),
                    dep.get("constraint"),
                    now,
                    now,
                ),
            )

    def clear_missing_deps(self, repo: str, seen: set[tuple[str, str]]) -> None:
        """Drop deps that no longer exist (they were fixed or removed upstream)."""
        with self.tx() as c:
            rows = c.execute("SELECT manifest,name FROM deps WHERE repo=?", (repo,)).fetchall()
            for r in rows:
                if (r["manifest"], r["name"]) not in seen:
                    c.execute(
                        "DELETE FROM deps WHERE repo=? AND manifest=? AND name=?",
                        (repo, r["manifest"], r["name"]),
                    )

    def outdated_deps(self, repo: str | None = None) -> list[sqlite3.Row]:
        if repo:
            return list(
                self.conn.execute(
                    "SELECT * FROM deps WHERE repo=? AND bump_kind IS NOT NULL "
                    "ORDER BY repo, manifest, name",
                    (repo,),
                )
            )
        return list(
            self.conn.execute(
                "SELECT * FROM deps WHERE bump_kind IS NOT NULL ORDER BY repo, manifest, name"
            )
        )

    # --------------------------------------------------------------- prs
    def record_pr(self, repo: str, number: int, *, details: dict | None = None, **fields) -> None:
        now = time.time()
        fields.setdefault("created_at", now)
        fields.setdefault("updated_at", now)
        cols = ["repo", "number"] + list(fields)
        placeholders = ",".join("?" for _ in cols)
        updates = ",".join(f"{c}=excluded.{c}" for c in cols[2:])
        with self.tx() as c:
            c.execute(
                f"INSERT INTO prs ({','.join(cols)}) VALUES ({placeholders}) "
                f"ON CONFLICT(repo,number) DO UPDATE SET {updates}",
                [repo, number] + list(fields.values()),
            )
            if details is not None:
                self._write_pr_details(c, repo, number, **details)

    def open_pr_page(self, after: tuple[str, int], limit: int = 100) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT repo, number FROM prs WHERE state='open' AND (repo, number) > (?, ?) "
            "ORDER BY repo, number LIMIT ?",
            (*after, limit),
        ).fetchall()

    def open_prs(self, repo: str | None = None) -> list[sqlite3.Row]:
        if repo:
            return list(
                self.conn.execute(
                    "SELECT * FROM prs WHERE repo=? AND state='open' ORDER BY COALESCE(last_checked, 0), created_at, repo, number",
                    (repo,),
                )
            )
        return list(
            self.conn.execute(
                "SELECT * FROM prs WHERE state='open' ORDER BY COALESCE(last_checked, 0), created_at, repo, number"
            )
        )

    def pr_for_branch(self, repo: str, branch: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM prs WHERE repo=? AND branch=? AND state='open'", (repo, branch)
        ).fetchone()

    def bump_ci_attempts(self, repo: str, number: int, note: str = "") -> int:
        """Keep the latest repair outcome for the separate reminder sweep."""
        with self.tx() as c:
            c.execute(
                "UPDATE prs SET ci_attempts = COALESCE(ci_attempts, 0) + 1, ci_repair_note=? "
                "WHERE repo=? AND number=?",
                (note, repo, number),
            )
            row = c.execute(
                "SELECT ci_attempts FROM prs WHERE repo=? AND number=?", (repo, number)
            ).fetchone()
        return row["ci_attempts"] if row else 0

    # ------------------------------------------------------- repo setup
    def invalidate_setup(self, repo: str, notes: str = "") -> None:
        """Throw away a recipe that no longer works.

        A recipe that fails on the tree it is replayed against is not a
        recipe any more. It is marked stale so the next run works it out
        again, rather than failing the same way for ever.
        """
        now = time.time()
        with self.tx() as c:
            c.execute(
                "UPDATE repo_setup SET status='stale', updated_at=?, notes=? WHERE repo=?",
                (now, (notes or "the recipe no longer works on this tree")[:2000], repo),
            )

    def record_setup(
        self,
        repo: str,
        verify_command: str | None,
        prerequisites: str = "",
        notes: str = "",
        status: str = "ok",
        *,
        setup_command: str = "",
        fingerprint: str = "",
        ci_only: str = "",
        verify_output: str = "",
        build_inputs: str = "",
        diagnostics: str = "",
        baseline_evidence: str = "",
        blocker_ids: str = "",
    ) -> None:
        """Remember how to build a repository, so it only has to be worked out once."""
        now = time.time()
        with self.tx() as c:
            c.execute(
                "INSERT INTO repo_setup (repo,verify_command,prerequisites,notes,status,"
                "created_at,updated_at,setup_command,fingerprint,ci_only,verify_output,"
                "build_inputs,diagnostics,baseline_evidence,blocker_ids) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(repo) DO UPDATE SET verify_command=excluded.verify_command,"
                "prerequisites=excluded.prerequisites, notes=excluded.notes,"
                "status=excluded.status, updated_at=excluded.updated_at, "
                "setup_command=excluded.setup_command, fingerprint=excluded.fingerprint, "
                "ci_only=excluded.ci_only, verify_output=excluded.verify_output, "
                "build_inputs=excluded.build_inputs, diagnostics=excluded.diagnostics, "
                "baseline_evidence=excluded.baseline_evidence, blocker_ids=excluded.blocker_ids",
                (
                    repo,
                    verify_command,
                    prerequisites[:1000],
                    notes[:2000],
                    status,
                    now,
                    now,
                    setup_command,
                    fingerprint,
                    ci_only[:2000],
                    verify_output[-20000:],
                    build_inputs,
                    diagnostics,
                    baseline_evidence,
                    blocker_ids[:1000],
                ),
            )

    def setup(self, repo: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM repo_setup WHERE repo=?", (repo,)).fetchone()

    # ------------------------------------------------------- pr details
    def record_pr_details(self, repo: str, number: int, **fields) -> None:
        """Store everything about a PR that must NOT appear in the PR itself."""
        with self.tx() as c:
            self._write_pr_details(c, repo, number, **fields)

    @staticmethod
    def _write_pr_details(c: sqlite3.Connection, repo: str, number: int, **fields) -> None:
        fields["created_at"] = time.time()
        cols = ["repo", "number"] + list(fields)
        placeholders = ",".join("?" for _ in cols)
        updates = ",".join(f"{c}=excluded.{c}" for c in cols[2:])
        c.execute(
            f"INSERT INTO pr_details ({','.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(repo,number) DO UPDATE SET {updates}",
            [repo, number] + [fields[k] for k in fields],
        )

    def pr_details(self, repo: str, number: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM pr_details WHERE repo=? AND number=?", (repo, number)
        ).fetchone()

    def pr_by_ref(self, ref_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM pr_details WHERE ref_id=?", (ref_id,)).fetchone()

    # ------------------------------------------------------- notifications
    def observe_incident(self, key, repo, scope):
        """Count every occurrence and claim delivery once across concurrent workers."""
        now = time.time()
        with self.tx() as c:
            c.execute(
                """INSERT INTO failure_incidents
                   (key,repo,scope,first_seen,last_seen,occurrences) VALUES (?,?,?,?,?,1)
                   ON CONFLICT(key) DO UPDATE SET last_seen=excluded.last_seen,
                   occurrences=occurrences+1, resolved_at=NULL,
                   delivered=CASE WHEN resolved_at IS NULL THEN delivered ELSE 0 END""",
                (key, repo, scope, now, now),
            )
            # A crashed worker's claim expires before the next nightly run.
            claimed = c.execute(
                """UPDATE failure_incidents SET delivery_claim=? WHERE key=? AND delivered=0
                   AND (delivery_claim IS NULL OR delivery_claim < ?)""",
                (now, key, now - 900),
            ).rowcount
            return now if claimed else None

    def finish_incident_delivery(self, key, claim, sent):
        with self.tx() as c:
            c.execute(
                """UPDATE failure_incidents SET delivery_claim=NULL, delivered=?
                   WHERE key=? AND delivery_claim=?""",
                (int(sent), key, claim),
            )

    def resolve_incidents(self, repo, scope):
        with self.tx() as c:
            c.execute(
                "UPDATE failure_incidents SET resolved_at=?, delivery_claim=NULL "
                "WHERE repo=? AND scope=? AND resolved_at IS NULL",
                (time.time(), repo, scope),
            )

    @contextmanager
    def claim_notification(self, key: str):
        """Reserve one unsent email across workers without locking SQLite during delivery."""
        now = time.time()
        with self.tx() as c:
            claimed = c.execute(
                """INSERT INTO notification_claims(dedupe_key, claimed_at)
                   SELECT ?, ? WHERE NOT EXISTS (
                       SELECT 1 FROM notifications WHERE dedupe_key=? AND ok=1
                   )
                   ON CONFLICT(dedupe_key) DO UPDATE SET claimed_at=excluded.claimed_at
                   WHERE claimed_at < ?""",
                (key, now, key, now - 900),
            ).rowcount
        try:
            yield bool(claimed)
        finally:
            if claimed:
                with self.tx() as c:
                    c.execute(
                        "DELETE FROM notification_claims WHERE dedupe_key=? AND claimed_at=?",
                        (key, now),
                    )

    def notification_delivered_at(self, dedupe_key: str) -> float | None:
        row = self.conn.execute(
            "SELECT ts FROM notifications WHERE dedupe_key=? AND ok=1", (dedupe_key,)
        ).fetchone()
        return row["ts"] if row else None

    def record_notification(
        self,
        dedupe_key: str,
        repo: str | None,
        pr_number: int | None,
        kind: str,
        subject: str,
        sent_id: str = "",
        ok: bool = True,
    ) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO notifications (dedupe_key,ts,repo,pr_number,kind,subject,sent_id,ok) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(dedupe_key) DO UPDATE SET "
                "ts=excluded.ts, kind=excluded.kind, subject=excluded.subject, sent_id=excluded.sent_id, ok=excluded.ok",
                (dedupe_key, time.time(), repo, pr_number, kind, subject[:300], sent_id, int(ok)),
            )

    def recent_notifications(self, limit: int = 50) -> list[sqlite3.Row]:
        return list(
            self.conn.execute("SELECT * FROM notifications ORDER BY ts DESC LIMIT ?", (limit,))
        )

    # ---------------------------------------------------------- attempts
    def unprocessed_comments(self, repo: str, pr_number: int) -> list[sqlite3.Row]:
        """Review comments that have not been handled yet."""
        return list(
            self.conn.execute(
                "SELECT * FROM pr_comments WHERE repo=? AND pr_number=? "
                "AND processed_at IS NULL ORDER BY created_at",
                (repo, pr_number),
            )
        )

    def mark_comment_processed(
        self, repo: str, pr_number: int, comment_id: str, outcome: str = ""
    ) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO pr_comments (repo,pr_number,comment_id,created_at,processed_at,outcome) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(repo,pr_number,comment_id) DO UPDATE SET "
                "processed_at=excluded.processed_at, outcome=excluded.outcome",
                (repo, pr_number, str(comment_id), time.time(), time.time(), outcome[:500]),
            )

    def known_comment_ids(self, repo: str, pr_number: int) -> set[str]:
        return {
            r["comment_id"]
            for r in self.conn.execute(
                "SELECT comment_id FROM pr_comments WHERE repo=? AND pr_number=?", (repo, pr_number)
            )
        }

    def start_attempt(
        self, repo: str, stage: str, pr_number: int | None = None, attempt: int = 1
    ) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO attempts (repo,pr_number,stage,attempt,started_at,status) "
                "VALUES (?,?,?,?,?,'running')",
                (repo, pr_number, stage, attempt, time.time()),
            )
            return cur.lastrowid

    def end_attempt(self, attempt_id: int, status: str, detail: str = "") -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE attempts SET ended_at=?, status=?, detail=? WHERE id=?",
                (time.time(), status, detail[:4000], attempt_id),
            )

    def consecutive_llm_deferrals(
        self, repo: str, *, exclude_attempt_id: int | None = None, limit: int = 10
    ) -> int:
        """Count leading finished attempts deferred due to model-server unavailability."""
        if exclude_attempt_id is not None:
            rows = self.conn.execute(
                "SELECT status, detail FROM attempts "
                "WHERE repo=? AND ended_at IS NOT NULL AND id!=? ORDER BY id DESC LIMIT ?",
                (repo, exclude_attempt_id, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT status, detail FROM attempts "
                "WHERE repo=? AND ended_at IS NOT NULL ORDER BY id DESC LIMIT ?",
                (repo, limit),
            ).fetchall()
        count = 0
        for row in rows:
            if row["status"] == "deferred" and "model server unavailable" in (row["detail"] or ""):
                count += 1
            else:
                break
        return count

    # ------------------------------------------------------------ events
    def log(
        self, message: str, repo: str | None = None, level: str = "info", data: dict | None = None
    ) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO events (ts,repo,level,message,data) VALUES (?,?,?,?,?)",
                (time.time(), repo, level, message, json.dumps(data) if data else None),
            )

    def recent_events(self, limit: int = 50, repo: str | None = None) -> list[sqlite3.Row]:
        if repo:
            return list(
                self.conn.execute(
                    "SELECT * FROM events WHERE repo=? ORDER BY ts DESC LIMIT ?", (repo, limit)
                )
            )
        return list(self.conn.execute("SELECT * FROM events ORDER BY ts DESC LIMIT ?", (limit,)))

    # ------------------------------------------------------- metrics
    def latest_metrics_snapshot_ts(self) -> float:
        try:
            row = self.conn.execute("SELECT MAX(ts) AS ts FROM metrics_snapshots").fetchone()
        except sqlite3.OperationalError:
            return 0.0
        return float(row["ts"]) if row and row["ts"] is not None else 0.0

    def record_metrics_snapshot(
        self, now: float | None = None, *, retention_days: int = 180
    ) -> dict[str, int | float]:
        """Capture a point-in-time snapshot of queue, PR, repo, and dependency counts."""
        ts = float(time.time() if now is None else now)
        with self.tx() as c:
            snap = read_metrics_snapshot(c, ts)
            cols = ("ts", *METRICS_SNAPSHOT_FIELDS)
            placeholders = ",".join("?" for _ in cols)
            c.execute(
                f"INSERT OR REPLACE INTO metrics_snapshots ({','.join(cols)}) "
                f"VALUES ({placeholders})",
                [snap[col] for col in cols],
            )
            if retention_days > 0:
                c.execute(
                    "DELETE FROM metrics_snapshots WHERE ts < ?",
                    (ts - retention_days * 86400,),
                )
        return snap

    # ------------------------------------------------------- live pi streams
    def upsert_pi_stream(
        self,
        record: Mapping[str, Any],
        *,
        stream_id: int | None = None,
        max_rows: int = PI_STREAM_MAX_ROWS,
    ) -> int:
        with self.tx() as c:
            return upsert_pi_stream(c, record, stream_id=stream_id, max_rows=max_rows)

    def recover_interrupted_pi_streams(
        self,
        now: float | None = None,
        *,
        secret_names: Iterable[str] = (),
        extra_redact: Iterable[str] = (),
    ) -> int:
        with self.tx() as c:
            return recover_interrupted_pi_streams(
                c, now=now, secret_names=secret_names, extra_redact=extra_redact
            )

    def latest_pi_stream(self) -> sqlite3.Row | None:
        return read_latest_pi_stream(self.conn)

    def attempt_pi_stream(self, attempt_id: int) -> sqlite3.Row | None:
        return read_attempt_pi_stream(self.conn, attempt_id)

    def pi_stream_by_id(self, stream_id: int) -> sqlite3.Row | None:
        return read_pi_stream_by_id(self.conn, stream_id)

    def recent_pi_streams(self, *, repo: str = "", limit: int = 25) -> list[sqlite3.Row]:
        return list_pi_streams(self.conn, repo=repo, limit=limit)

    def close(self) -> None:
        self.conn.close()
