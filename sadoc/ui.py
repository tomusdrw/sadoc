"""Built-in web UI and live observability API for ``sadoc serve``.

Uses the Python standard library only. Serves a self-contained single-page
dashboard backed by read-only SQLite queries and an in-memory Server-Sent
Events (SSE) stream fed directly by the running service loop.
"""

from __future__ import annotations

import json
import math
import queue
import socket
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import persona as persona_mod
from . import planner, sanitize
from .config import Config

_PACKAGE_DIR = Path(__file__).resolve().parent
_WEB_DIR = _PACKAGE_DIR / "web"

_STATIC_FILES: dict[str, tuple[Path, str]] = {
    "/": (_WEB_DIR / "index.html", "text/html; charset=utf-8"),
    "/index.html": (_WEB_DIR / "index.html", "text/html; charset=utf-8"),
    "/assets/app.css": (_WEB_DIR / "app.css", "text/css; charset=utf-8"),
    "/assets/app.js": (_WEB_DIR / "app.js", "application/javascript; charset=utf-8"),
    "/assets/logo.png": (_PACKAGE_DIR / "logo.png", "image/png"),
}

_QUEUE_SQL = """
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


def _parse_json(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return fallback


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _priority_label(kind: str, priority: int, payload: dict[str, Any]) -> str:
    if kind == "monitor":
        return "monitor"
    if kind == "scan":
        return "scan"
    if priority >= 90:
        return "security"
    if payload.get("toolchain"):
        return "toolchain"
    if priority >= 40:
        return "major"
    return "routine"


def _job_dict(row: Mapping[str, Any], now: float, tz) -> dict[str, Any]:
    payload = _parse_json(row["payload"], {})
    if not isinstance(payload, dict):
        payload = {}
    due = _safe_float(row["due"])
    claimed = row["claimed"]
    attempts = int(row["attempts"] or 0)
    reason = str(row["reason"] or "")
    overdue = max(0.0, now - due)
    if claimed is not None:
        status = "running"
    elif "overlapping" in reason.lower():
        status = "blocked"
    elif attempts > 0 and due > now:
        status = "retrying"
    elif due <= now:
        status = "overdue" if overdue >= 60 else "ready"
    else:
        status = "scheduled"
    try:
        due_iso = datetime.fromtimestamp(due, tz).isoformat()
    except (OSError, OverflowError, ValueError):
        due_iso = ""
    return {
        "key": row["key"],
        "kind": row["kind"],
        "repo": row["repo"],
        "priority": int(row["priority"]),
        "repo_priority": int(row["repo_priority"] or 0),
        "priority_label": _priority_label(row["kind"], int(row["priority"]), payload),
        "score": round(_safe_float(row["score"]), 2),
        "due": due,
        "due_iso": due_iso,
        "overdue_seconds": round(overdue, 1),
        "claimed": _safe_float(claimed) if claimed is not None else None,
        "elapsed_seconds": round(max(0.0, now - _safe_float(claimed)), 1)
        if claimed is not None
        else None,
        "estimate": round(_safe_float(row["estimate"]), 1),
        "attempts": attempts,
        "interval": round(_safe_float(row["interval"]), 1),
        "reason": reason,
        "status": status,
        "payload": payload,
    }


class ActivityHub:
    """Thread-safe in-memory state and SSE fan-out for a running ``sadoc serve``."""

    def __init__(self, *, max_logs: int = 600):
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._phase = "starting"
        self._active_job: dict[str, Any] | None = None
        self._last_job: dict[str, Any] | None = None
        self._last_refresh_at: float | None = None
        self._next_refresh_at: float | None = None
        self._last_error: str | None = None
        self._logs: deque[dict[str, Any]] = deque(maxlen=max_logs)
        self._seq = 0
        self._closed = False
        self._subscribers: set[queue.Queue[tuple[str, dict[str, Any]] | None]] = set()

    def _broadcast_locked(self, event: str, payload: dict[str, Any]) -> None:
        item = (event, payload)
        for sub in list(self._subscribers):
            try:
                sub.put_nowait(item)
            except queue.Full:
                try:
                    sub.get_nowait()
                except queue.Empty:
                    pass
                try:
                    sub.put_nowait(item)
                except queue.Full:
                    pass

    def _snapshot_locked(self, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        active = None
        if self._active_job is not None:
            active = dict(self._active_job)
            active["elapsed_seconds"] = round(max(0.0, ts - active["started_at"]), 1)
        return {
            "phase": self._phase,
            "started_at": self._started_at,
            "uptime_seconds": round(max(0.0, ts - self._started_at), 1),
            "active_job": active,
            "last_job": dict(self._last_job) if self._last_job else None,
            "last_refresh_at": self._last_refresh_at,
            "next_refresh_at": self._next_refresh_at,
            "last_error": self._last_error,
            "seq": self._seq,
            "server_time": ts,
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def set_phase(self, phase: str, *, last_error: str | None = None) -> None:
        with self._lock:
            changed = self._phase != phase or (
                last_error is not None and self._last_error != last_error
            )
            self._phase = phase
            if last_error is not None:
                self._last_error = last_error[:500]
            elif phase in ("working", "idle", "sleeping", "refreshing"):
                self._last_error = None
            if changed:
                self._broadcast_locked("state", self._snapshot_locked())

    def record_refresh(self, completed_at: float, next_at: float) -> None:
        with self._lock:
            self._last_refresh_at = completed_at
            self._next_refresh_at = next_at
            self._broadcast_locked("state", self._snapshot_locked())

    def job_started(self, job: Mapping[str, Any]) -> None:
        now = time.time()
        data = dict(job)
        payload = _parse_json(data.get("payload"), {})
        if not isinstance(payload, dict):
            payload = {}
        with self._lock:
            self._phase = "working"
            self._last_error = None
            self._active_job = {
                "key": data["key"],
                "kind": data["kind"],
                "repo": data["repo"],
                "priority": int(data["priority"]),
                "priority_label": _priority_label(data["kind"], int(data["priority"]), payload),
                "estimate": round(_safe_float(data.get("estimate")), 1),
                "reason": str(data.get("reason") or ""),
                "attempts": int(data.get("attempts") or 0),
                "payload": payload,
                "started_at": now,
                "step": f"Starting {data['kind']} for {data['repo']}",
            }
            self._broadcast_locked("state", self._snapshot_locked(now))

    def job_finished(
        self,
        job: Mapping[str, Any],
        *,
        status: str,
        duration: float,
        error: str = "",
    ) -> None:
        now = time.time()
        with self._lock:
            self._last_job = {
                "key": job["key"],
                "kind": job["kind"],
                "repo": job["repo"],
                "status": status,
                "duration_seconds": round(max(0.0, duration), 2),
                "finished_at": now,
                "error": error[:500] if error else "",
            }
            self._active_job = None
            self._phase = "idle"
            if error:
                self._last_error = error[:500]
            self._broadcast_locked("state", self._snapshot_locked(now))

    def record_log(
        self,
        message: str,
        *,
        repo: str | None = None,
        level: str = "info",
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        clean = sanitize.strip_terminal_sequences(str(message))
        with self._lock:
            self._seq += 1
            active_key = self._active_job["key"] if self._active_job else None
            effective_repo = repo or (self._active_job["repo"] if self._active_job else None)
            entry = {
                "seq": self._seq,
                "ts": now,
                "level": level or "info",
                "repo": effective_repo,
                "job_key": active_key,
                "message": clean,
            }
            self._logs.append(entry)
            if self._active_job is not None and clean.strip():
                first_line = clean.strip().splitlines()[0][:200]
                self._active_job["step"] = first_line
            self._broadcast_locked("log", entry)
            return entry

    def recent_logs(self, *, since: int = 0, limit: int = 300) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 600))
        with self._lock:
            items = [entry for entry in self._logs if entry["seq"] > since]
            return items[-limit:]

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]] | None]:
        sub: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue(maxsize=256)
        with self._lock:
            if self._closed:
                sub.put_nowait(None)
            else:
                self._subscribers.add(sub)
        return sub

    def unsubscribe(self, sub: queue.Queue[tuple[str, dict[str, Any]] | None]) -> None:
        with self._lock:
            self._subscribers.discard(sub)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._phase = "stopping"
            for sub in list(self._subscribers):
                try:
                    sub.put_nowait(None)
                except queue.Full:
                    try:
                        sub.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        sub.put_nowait(None)
                    except queue.Full:
                        pass
            self._subscribers.clear()


class StateReader:
    """Read-only SQLite projections backing the dashboard API."""

    def __init__(self, db_path: Path, cfg: Config, hub: ActivityHub):
        self.db_path = Path(db_path)
        self.cfg = cfg
        self.hub = hub
        self._persona = persona_mod.load(cfg.persona)

    @contextmanager
    def _connect(self):
        if not self.db_path.exists():
            yield None
            return
        conn = sqlite3.connect(str(self.db_path), timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            yield conn
        finally:
            conn.close()

    def _fetchall(
        self, conn: sqlite3.Connection | None, sql: str, params: Any = ()
    ) -> list[sqlite3.Row]:
        if conn is None:
            return []
        try:
            return list(conn.execute(sql, params))
        except sqlite3.OperationalError:
            return []

    def _fetchone(
        self, conn: sqlite3.Connection | None, sql: str, params: Any = ()
    ) -> sqlite3.Row | None:
        if conn is None:
            return None
        try:
            return conn.execute(sql, params).fetchone()
        except sqlite3.OperationalError:
            return None

    def _service_meta(self, now: float) -> dict[str, Any]:
        svc = self.cfg.service
        window_str = (
            f"{svc.start.strftime('%H:%M')}-{svc.end.strftime('%H:%M')}"
            if svc.start is not None and svc.end is not None
            else "24/7"
        )
        remaining = planner.remaining_window(self.cfg, now)
        models = {}
        for task in ("base", "bump", "migrate", "fixci", "review", "planner", "prepare"):
            spec = self.cfg.model_for(task)
            models[task] = {
                "model": spec.model,
                "provider": spec.provider,
                "reasoning": spec.reasoning,
            }
        snap = self.hub.snapshot()
        return {
            **snap,
            "window": window_str,
            "timezone": str(svc.timezone),
            "window_open": remaining > 0,
            "window_remaining_seconds": round(remaining, 1) if math.isfinite(remaining) else None,
            "dry_run": self.cfg.dry_run,
            "persona_name": self._persona.name,
            "persona_tagline": self._persona.tagline,
            "auto_merge_tiers": list(self.cfg.auto_merge_tiers),
            "tier_b_major": self.cfg.tier_b_major,
            "tier_c_security": self.cfg.tier_c_security,
            "models": models,
        }

    def overview(self) -> dict[str, Any]:
        now = time.time()
        tz = self.cfg.service.timezone
        day = datetime.fromtimestamp(now, tz).date().isoformat()
        since_24h = now - 86400

        with self._connect() as conn:
            budget_row = self._fetchone(
                conn, "SELECT submissions FROM service_budget WHERE day=?", (day,)
            )
            used = int(budget_row["submissions"]) if budget_row else 0
            limit = int(self.cfg.max_prs_per_night)

            repo_row = self._fetchone(
                conn,
                "SELECT "
                "SUM(CASE WHEN in_scope=1 THEN 1 ELSE 0 END) AS in_scope, "
                "SUM(CASE WHEN in_scope=0 THEN 1 ELSE 0 END) AS excluded "
                "FROM repos",
            )
            dep_row = self._fetchone(
                conn,
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN bump_kind='major' THEN 1 ELSE 0 END) AS major, "
                "SUM(CASE WHEN bump_kind='minor' THEN 1 ELSE 0 END) AS minor, "
                "SUM(CASE WHEN bump_kind='patch' THEN 1 ELSE 0 END) AS patch "
                "FROM deps WHERE bump_kind IS NOT NULL",
            )
            pr_row = self._fetchone(
                conn,
                "SELECT "
                "SUM(CASE WHEN state='open' THEN 1 ELSE 0 END) AS open_n, "
                "SUM(CASE WHEN state='merged' THEN 1 ELSE 0 END) AS merged_n, "
                "SUM(CASE WHEN auto_merged=1 THEN 1 ELSE 0 END) AS auto_merged_n, "
                "SUM(CASE WHEN state='closed' THEN 1 ELSE 0 END) AS closed_n "
                "FROM prs",
            )
            pr_ci_row = self._fetchone(
                conn,
                "SELECT "
                "SUM(CASE WHEN lower(coalesce(checks_state,'')) IN ('success','pass','green') THEN 1 ELSE 0 END) AS green, "
                "SUM(CASE WHEN lower(coalesce(checks_state,'')) IN ('failure','fail','error','red') THEN 1 ELSE 0 END) AS red, "
                "SUM(CASE WHEN lower(coalesce(checks_state,'')) IN ('pending','running','queued','') THEN 1 ELSE 0 END) AS pending "
                "FROM prs WHERE state='open'",
            )
            att_row = self._fetchone(
                conn,
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN status='pr_opened' THEN 1 ELSE 0 END) AS pr_opened, "
                "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed, "
                "SUM(CASE WHEN status='skipped' THEN 1 ELSE 0 END) AS skipped, "
                "SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) AS running "
                "FROM attempts WHERE started_at >= ?",
                (since_24h,),
            )

            raw_jobs = self._fetchall(conn, _QUEUE_SQL, {"now": now})
            jobs = [_job_dict(row, now, tz) for row in raw_jobs]
            jobs.sort(
                key=lambda j: (
                    0 if j["status"] == "running" else (1 if j["due"] <= now else 2),
                    -j["score"] if j["due"] <= now else j["due"],
                    j["key"],
                )
            )

            by_kind = {"scan": 0, "update": 0, "monitor": 0}
            for j in jobs:
                by_kind[j["kind"]] = by_kind.get(j["kind"], 0) + 1

            recent_attempts = [
                dict(r)
                for r in self._fetchall(
                    conn,
                    "SELECT id, repo, pr_number, stage, attempt, started_at, ended_at, status, detail "
                    "FROM attempts ORDER BY id DESC LIMIT 12",
                )
            ]
            open_prs = [
                dict(r)
                for r in self._fetchall(
                    conn,
                    "SELECT p.*, EXISTS(SELECT 1 FROM pr_details d WHERE d.repo=p.repo AND d.number=p.number) AS has_details "
                    "FROM prs p WHERE p.state='open' ORDER BY coalesce(p.updated_at, p.created_at) DESC LIMIT 10",
                )
            ]

        service_meta = self._service_meta(now)
        # If the DB shows a claimed job while in-memory hub doesn't (e.g. cold check), reflect it.
        active_job = service_meta["active_job"]
        if active_job is None:
            running_db = next((j for j in jobs if j["status"] == "running"), None)
            if running_db is not None:
                active_job = running_db

        next_due = min((j["due"] for j in jobs if j["status"] != "running"), default=None)

        return {
            "service": service_meta,
            "active_job": active_job,
            "next_due_at": next_due,
            "budget": {
                "day": day,
                "used": used,
                "limit": limit,
                "remaining": max(0, limit - used),
            },
            "counts": {
                "repos_in_scope": int((repo_row["in_scope"] or 0) if repo_row else 0),
                "repos_excluded": int((repo_row["excluded"] or 0) if repo_row else 0),
                "outdated_total": int((dep_row["total"] or 0) if dep_row else 0),
                "outdated_major": int((dep_row["major"] or 0) if dep_row else 0),
                "outdated_minor": int((dep_row["minor"] or 0) if dep_row else 0),
                "outdated_patch": int((dep_row["patch"] or 0) if dep_row else 0),
                "prs_open": int((pr_row["open_n"] or 0) if pr_row else 0),
                "prs_merged": int((pr_row["merged_n"] or 0) if pr_row else 0),
                "prs_auto_merged": int((pr_row["auto_merged_n"] or 0) if pr_row else 0),
                "prs_closed": int((pr_row["closed_n"] or 0) if pr_row else 0),
                "prs_ci_green": int((pr_ci_row["green"] or 0) if pr_ci_row else 0),
                "prs_ci_red": int((pr_ci_row["red"] or 0) if pr_ci_row else 0),
                "prs_ci_pending": int((pr_ci_row["pending"] or 0) if pr_ci_row else 0),
                "queue_total": len(jobs),
                "queue_running": sum(1 for j in jobs if j["status"] == "running"),
                "queue_overdue": sum(1 for j in jobs if j["status"] == "overdue"),
                "queue_ready": sum(1 for j in jobs if j["status"] in ("ready", "overdue")),
                "queue_scheduled": sum(1 for j in jobs if j["status"] == "scheduled"),
                "queue_blocked": sum(1 for j in jobs if j["status"] == "blocked"),
                "queue_retrying": sum(1 for j in jobs if j["status"] == "retrying"),
                "queue_by_kind": by_kind,
                "attempts_24h": {
                    "total": int((att_row["total"] or 0) if att_row else 0),
                    "pr_opened": int((att_row["pr_opened"] or 0) if att_row else 0),
                    "failed": int((att_row["failed"] or 0) if att_row else 0),
                    "skipped": int((att_row["skipped"] or 0) if att_row else 0),
                    "running": int((att_row["running"] or 0) if att_row else 0),
                },
            },
            "next_jobs": jobs[:8],
            "recent_attempts": recent_attempts,
            "open_prs": open_prs,
        }

    def queue_list(
        self,
        *,
        kind: str = "",
        status: str = "",
        query: str = "",
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        now = time.time()
        tz = self.cfg.service.timezone
        with self._connect() as conn:
            rows = self._fetchall(conn, _QUEUE_SQL, {"now": now})
        jobs = [_job_dict(r, now, tz) for r in rows]
        jobs.sort(
            key=lambda j: (
                0 if j["status"] == "running" else (1 if j["due"] <= now else 2),
                -j["score"] if j["due"] <= now else j["due"],
                j["key"],
            )
        )
        summary = {
            "total": len(jobs),
            "running": sum(1 for j in jobs if j["status"] == "running"),
            "overdue": sum(1 for j in jobs if j["status"] == "overdue"),
            "ready": sum(1 for j in jobs if j["status"] in ("ready", "overdue")),
            "scheduled": sum(1 for j in jobs if j["status"] == "scheduled"),
            "blocked": sum(1 for j in jobs if j["status"] == "blocked"),
            "retrying": sum(1 for j in jobs if j["status"] == "retrying"),
            "by_kind": {
                "update": sum(1 for j in jobs if j["kind"] == "update"),
                "monitor": sum(1 for j in jobs if j["kind"] == "monitor"),
                "scan": sum(1 for j in jobs if j["kind"] == "scan"),
            },
        }
        filtered = jobs
        if kind and kind != "all":
            filtered = [j for j in filtered if j["kind"] == kind]
        if status and status != "all":
            if status == "ready":
                filtered = [j for j in filtered if j["status"] in ("ready", "overdue")]
            else:
                filtered = [j for j in filtered if j["status"] == status]
        q = query.strip().casefold()
        if q:
            filtered = [
                j
                for j in filtered
                if q in j["repo"].casefold()
                or q in j["reason"].casefold()
                or q in j["key"].casefold()
                or q in j["priority_label"].casefold()
            ]
        limit = max(1, min(limit, 500))
        offset = max(0, offset)
        return {
            "now": now,
            "timezone": str(tz),
            "summary": summary,
            "total": len(filtered),
            "items": filtered[offset : offset + limit],
        }

    def prs_list(self, *, state: str = "open", query: str = "", limit: int = 100) -> dict[str, Any]:
        limit = max(1, min(limit, 300))
        with self._connect() as conn:
            rows = self._fetchall(
                conn,
                "SELECT p.*, "
                "EXISTS(SELECT 1 FROM pr_details d WHERE d.repo=p.repo AND d.number=p.number) AS has_details, "
                "(SELECT COUNT(*) FROM pr_comments c WHERE c.repo=p.repo AND c.pr_number=p.number) AS comments_count "
                "FROM prs p ORDER BY CASE p.state WHEN 'open' THEN 0 ELSE 1 END, "
                "coalesce(p.updated_at, p.created_at) DESC",
            )
        items = [dict(r) for r in rows]
        counts = {
            "all": len(items),
            "open": sum(1 for p in items if p["state"] == "open"),
            "merged": sum(1 for p in items if p["state"] == "merged"),
            "closed": sum(1 for p in items if p["state"] == "closed"),
        }
        if state and state != "all":
            items = [p for p in items if p["state"] == state]
        q = query.strip().casefold()
        if q:
            items = [
                p
                for p in items
                if q in (p.get("repo") or "").casefold()
                or q in (p.get("title") or "").casefold()
                or q in (p.get("branch") or "").casefold()
                or q == str(p.get("number"))
            ]
        return {"counts": counts, "total": len(items), "items": items[:limit]}

    def pr_detail(self, repo: str, number: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            pr = self._fetchone(conn, "SELECT * FROM prs WHERE repo=? AND number=?", (repo, number))
            if pr is None:
                return None
            details_row = self._fetchone(
                conn,
                "SELECT repo, number, ref_id, tier, model, branch, updates, agent_notes, "
                "verify_output, transcript, created_at FROM pr_details WHERE repo=? AND number=?",
                (repo, number),
            )
            details = None
            if details_row is not None:
                details = dict(details_row)
                details["updates"] = _parse_json(details.get("updates"), [])
            comments = [
                dict(r)
                for r in self._fetchall(
                    conn,
                    "SELECT comment_id, created_at, processed_at, outcome "
                    "FROM pr_comments WHERE repo=? AND pr_number=? ORDER BY created_at DESC",
                    (repo, number),
                )
            ]
            attempts = [
                dict(r)
                for r in self._fetchall(
                    conn,
                    "SELECT id, repo, pr_number, stage, attempt, started_at, ended_at, status, detail "
                    "FROM attempts WHERE repo=? AND (pr_number=? OR pr_number IS NULL) "
                    "ORDER BY id DESC LIMIT 15",
                    (repo, number),
                )
            ]
        return {
            "pr": dict(pr),
            "details": details,
            "comments": comments,
            "attempts": attempts,
        }

    def repos_list(self, *, scope: str = "in", query: str = "") -> dict[str, Any]:
        now = time.time()
        with self._connect() as conn:
            repos = self._fetchall(
                conn, "SELECT * FROM repos ORDER BY in_scope DESC, lower(owner), lower(name)"
            )
            deps_agg = {
                r["repo"]: dict(r)
                for r in self._fetchall(
                    conn,
                    "SELECT repo, COUNT(*) AS outdated_total, "
                    "SUM(CASE WHEN bump_kind='major' THEN 1 ELSE 0 END) AS major, "
                    "SUM(CASE WHEN bump_kind='minor' THEN 1 ELSE 0 END) AS minor, "
                    "SUM(CASE WHEN bump_kind='patch' THEN 1 ELSE 0 END) AS patch "
                    "FROM deps WHERE bump_kind IS NOT NULL GROUP BY repo",
                )
            }
            pr_agg = {
                r["repo"]: int(r["n"])
                for r in self._fetchall(
                    conn, "SELECT repo, COUNT(*) AS n FROM prs WHERE state='open' GROUP BY repo"
                )
            }
            setups = {
                r["repo"]: dict(r)
                for r in self._fetchall(
                    conn, "SELECT repo, status, verify_command, updated_at FROM repo_setup"
                )
            }
            next_jobs = {}
            for r in self._fetchall(
                conn,
                "SELECT repo, MIN(due) AS next_due, "
                "MAX(CASE WHEN claimed IS NOT NULL THEN 1 ELSE 0 END) AS is_running, "
                "COUNT(*) AS job_count FROM service_jobs GROUP BY repo",
            ):
                next_jobs[r["repo"]] = dict(r)

        items = []
        in_count = 0
        out_count = 0
        for row in repos:
            full = f"{row['owner']}/{row['name']}"
            in_scope = bool(row["in_scope"])
            if in_scope:
                in_count += 1
            else:
                out_count += 1
            dep = deps_agg.get(full, {})
            setup = setups.get(full)
            job = next_jobs.get(full, {})
            items.append(
                {
                    "repo": full,
                    "owner": row["owner"],
                    "name": row["name"],
                    "default_branch": row["default_branch"] or "",
                    "is_fork": bool(row["is_fork"]),
                    "is_archived": bool(row["is_archived"]),
                    "pushed_at": row["pushed_at"] or "",
                    "in_scope": in_scope,
                    "scope_reason": row["scope_reason"] or "",
                    "last_scan_at": row["last_scan_at"],
                    "outdated_total": int(dep.get("outdated_total") or 0),
                    "major": int(dep.get("major") or 0),
                    "minor": int(dep.get("minor") or 0),
                    "patch": int(dep.get("patch") or 0),
                    "open_prs": pr_agg.get(full, 0),
                    "setup_status": setup["status"] if setup else None,
                    "verify_command": setup["verify_command"] if setup else None,
                    "next_due": job.get("next_due"),
                    "is_running": bool(job.get("is_running")),
                    "job_count": int(job.get("job_count") or 0),
                }
            )

        if scope == "in":
            items = [r for r in items if r["in_scope"]]
        elif scope == "out":
            items = [r for r in items if not r["in_scope"]]

        q = query.strip().casefold()
        if q:
            items = [
                r for r in items if q in r["repo"].casefold() or q in r["scope_reason"].casefold()
            ]
        items.sort(key=lambda r: (-r["major"], -r["outdated_total"], -r["open_prs"], r["repo"]))
        return {
            "now": now,
            "counts": {"in": in_count, "out": out_count, "all": in_count + out_count},
            "total": len(items),
            "items": items,
        }

    def repo_detail(self, owner: str, name: str) -> dict[str, Any] | None:
        full = f"{owner}/{name}"
        now = time.time()
        tz = self.cfg.service.timezone
        with self._connect() as conn:
            repo = self._fetchone(
                conn, "SELECT * FROM repos WHERE owner=? AND name=?", (owner, name)
            )
            deps = [
                dict(r)
                for r in self._fetchall(
                    conn,
                    "SELECT * FROM deps WHERE repo=? AND bump_kind IS NOT NULL "
                    "ORDER BY CASE bump_kind WHEN 'major' THEN 0 WHEN 'minor' THEN 1 ELSE 2 END, "
                    "manifest, name",
                    (full,),
                )
            ]
            setup_row = self._fetchone(conn, "SELECT * FROM repo_setup WHERE repo=?", (full,))
            prs = [
                dict(r)
                for r in self._fetchall(
                    conn,
                    "SELECT p.*, EXISTS(SELECT 1 FROM pr_details d WHERE d.repo=p.repo AND d.number=p.number) AS has_details "
                    "FROM prs p WHERE p.repo=? ORDER BY CASE p.state WHEN 'open' THEN 0 ELSE 1 END, "
                    "coalesce(p.updated_at, p.created_at) DESC LIMIT 30",
                    (full,),
                )
            ]
            jobs = [
                _job_dict(r, now, tz)
                for r in self._fetchall(
                    conn,
                    _QUEUE_SQL + " WHERE repo = :repo ORDER BY due ASC, key ASC",
                    {"now": now, "repo": full},
                )
            ]
            attempts = [
                dict(r)
                for r in self._fetchall(
                    conn,
                    "SELECT * FROM attempts WHERE repo=? ORDER BY id DESC LIMIT 25",
                    (full,),
                )
            ]
            events = [
                dict(r)
                for r in self._fetchall(
                    conn,
                    "SELECT id, ts, repo, level, message FROM events WHERE repo=? "
                    "ORDER BY ts DESC LIMIT 40",
                    (full,),
                )
            ]
        if repo is None and not deps and not prs and not jobs and not attempts:
            return None
        repo_dict = (
            dict(repo)
            if repo is not None
            else {
                "owner": owner,
                "name": name,
                "default_branch": "",
                "in_scope": 0,
                "scope_reason": "",
                "pushed_at": "",
                "last_scan_at": None,
            }
        )
        repo_dict["repo"] = full
        return {
            "repo": repo_dict,
            "deps": deps,
            "setup": dict(setup_row) if setup_row is not None else None,
            "prs": prs,
            "jobs": jobs,
            "attempts": attempts,
            "events": events,
        }

    def attempts_list(
        self, *, status: str = "", repo: str = "", limit: int = 100
    ) -> dict[str, Any]:
        limit = max(1, min(limit, 300))
        clauses = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if repo.strip():
            clauses.append("lower(coalesce(repo,'')) LIKE ?")
            params.append(f"%{repo.strip().casefold()}%")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = self._fetchall(
                conn,
                f"SELECT id, repo, pr_number, stage, attempt, started_at, ended_at, status, detail "
                f"FROM attempts {where} ORDER BY id DESC LIMIT ?",
                (*params, limit),
            )
        return {"items": [dict(r) for r in rows]}

    def events_list(self, *, level: str = "", repo: str = "", limit: int = 150) -> dict[str, Any]:
        limit = max(1, min(limit, 400))
        clauses = []
        params: list[Any] = []
        if level and level != "all":
            clauses.append("lower(coalesce(level,'info')) = ?")
            params.append(level.casefold())
        if repo.strip():
            clauses.append("lower(coalesce(repo,'')) LIKE ?")
            params.append(f"%{repo.strip().casefold()}%")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = self._fetchall(
                conn,
                f"SELECT id, ts, repo, level, message FROM events {where} ORDER BY id DESC LIMIT ?",
                (*params, limit),
            )
        return {"items": [dict(r) for r in rows]}

    def notifications_list(self, *, limit: int = 100) -> dict[str, Any]:
        limit = max(1, min(limit, 300))
        with self._connect() as conn:
            rows = self._fetchall(
                conn,
                "SELECT dedupe_key, ts, repo, pr_number, kind, subject, ok "
                "FROM notifications ORDER BY ts DESC LIMIT ?",
                (limit,),
            )
        return {"items": [dict(r) for r in rows]}


class _SadocHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], reader: StateReader, hub: ActivityHub):
        if ":" in server_address[0]:
            self.address_family = socket.AF_INET6
        self.reader = reader
        self.hub = hub
        super().__init__(server_address, _Handler)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _SadocHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep sadoc serve's stdout/stderr focused on dependency maintenance logs.
        return

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self'",
        )

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        *,
        status: int = HTTPStatus.OK,
        cache_control: str = "no-store",
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self._send_security_headers()
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _send_json(
        self, data: Any, *, status: int = HTTPStatus.OK, head_only: bool = False
    ) -> None:
        body = json.dumps(data, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(
            body,
            "application/json; charset=utf-8",
            status=status,
            cache_control="no-store",
            head_only=head_only,
        )

    def _handle_sse(self, query: dict[str, list[str]]) -> None:
        since_raw = (query.get("since") or [self.headers.get("Last-Event-ID") or "0"])[0]
        try:
            since = max(0, int(since_raw))
        except ValueError:
            since = 0

        sub = self.server.hub.subscribe()
        self.close_connection = True
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self._send_security_headers()
            self.end_headers()

            self._write_sse("state", self.server.hub.snapshot())
            for entry in self.server.hub.recent_logs(since=since, limit=200):
                self._write_sse("log", entry, event_id=str(entry["seq"]))

            while True:
                try:
                    item = sub.get(timeout=15.0)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                if item is None:
                    break
                event, payload = item
                event_id = str(payload["seq"]) if event == "log" and "seq" in payload else None
                self._write_sse(event, payload, event_id=event_id)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.server.hub.unsubscribe(sub)

    def _write_sse(
        self, event: str, payload: dict[str, Any], *, event_id: str | None = None
    ) -> None:
        lines = []
        if event_id is not None:
            lines.append(f"id: {event_id}")
        lines.append(f"event: {event}")
        lines.append(f"data: {json.dumps(payload, allow_nan=False, separators=(',', ':'))}")
        chunk = ("\n".join(lines) + "\n\n").encode("utf-8")
        self.wfile.write(chunk)
        self.wfile.flush()

    def _int_param(self, query: dict[str, list[str]], key: str, default: int) -> int:
        raw = (query.get(key) or [None])[0]
        if raw is None:
            return default
        try:
            return int(raw)
        except ValueError:
            return default

    def _str_param(self, query: dict[str, list[str]], key: str, default: str = "") -> str:
        vals = query.get(key)
        return vals[0] if vals else default

    def _dispatch(self, *, head_only: bool = False) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path in _STATIC_FILES:
            file_path, content_type = _STATIC_FILES[path]
            if not file_path.is_file():
                self._send_json(
                    {"error": "asset not found"}, status=HTTPStatus.NOT_FOUND, head_only=head_only
                )
                return
            cache = "public, max-age=3600" if path == "/assets/logo.png" else "no-cache"
            self._send_bytes(
                file_path.read_bytes(), content_type, cache_control=cache, head_only=head_only
            )
            return

        if path == "/healthz":
            snap = self.server.hub.snapshot()
            self._send_json(
                {
                    "status": "ok",
                    "phase": snap["phase"],
                    "uptime_seconds": snap["uptime_seconds"],
                },
                head_only=head_only,
            )
            return

        if path == "/api/stream":
            if head_only:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self._send_security_headers()
                self.end_headers()
                return
            self._handle_sse(query)
            return

        reader = self.server.reader

        if path == "/api/overview":
            self._send_json(reader.overview(), head_only=head_only)
            return

        if path == "/api/queue":
            self._send_json(
                reader.queue_list(
                    kind=self._str_param(query, "kind"),
                    status=self._str_param(query, "status"),
                    query=self._str_param(query, "q"),
                    limit=self._int_param(query, "limit", 200),
                    offset=self._int_param(query, "offset", 0),
                ),
                head_only=head_only,
            )
            return

        if path == "/api/prs":
            self._send_json(
                reader.prs_list(
                    state=self._str_param(query, "state", "open"),
                    query=self._str_param(query, "q"),
                    limit=self._int_param(query, "limit", 100),
                ),
                head_only=head_only,
            )
            return

        if path.startswith("/api/prs/"):
            parts = [unquote(p) for p in path.removeprefix("/api/prs/").split("/") if p]
            if len(parts) == 3:
                try:
                    number = int(parts[2])
                except ValueError:
                    self._send_json(
                        {"error": "invalid pull request number"},
                        status=HTTPStatus.BAD_REQUEST,
                        head_only=head_only,
                    )
                    return
                detail = reader.pr_detail(f"{parts[0]}/{parts[1]}", number)
                if detail is None:
                    self._send_json(
                        {"error": "pull request not found"},
                        status=HTTPStatus.NOT_FOUND,
                        head_only=head_only,
                    )
                    return
                self._send_json(detail, head_only=head_only)
                return

        if path == "/api/repos":
            self._send_json(
                reader.repos_list(
                    scope=self._str_param(query, "scope", "in"),
                    query=self._str_param(query, "q"),
                ),
                head_only=head_only,
            )
            return

        if path.startswith("/api/repos/"):
            parts = [unquote(p) for p in path.removeprefix("/api/repos/").split("/") if p]
            if len(parts) == 2:
                detail = reader.repo_detail(parts[0], parts[1])
                if detail is None:
                    self._send_json(
                        {"error": "repository not found"},
                        status=HTTPStatus.NOT_FOUND,
                        head_only=head_only,
                    )
                    return
                self._send_json(detail, head_only=head_only)
                return

        if path == "/api/attempts":
            self._send_json(
                reader.attempts_list(
                    status=self._str_param(query, "status"),
                    repo=self._str_param(query, "repo"),
                    limit=self._int_param(query, "limit", 100),
                ),
                head_only=head_only,
            )
            return

        if path == "/api/events":
            self._send_json(
                reader.events_list(
                    level=self._str_param(query, "level"),
                    repo=self._str_param(query, "repo"),
                    limit=self._int_param(query, "limit", 150),
                ),
                head_only=head_only,
            )
            return

        if path == "/api/notifications":
            self._send_json(
                reader.notifications_list(limit=self._int_param(query, "limit", 100)),
                head_only=head_only,
            )
            return

        if path == "/api/logs":
            since = self._int_param(query, "since", 0)
            limit = self._int_param(query, "limit", 300)
            self._send_json(
                {"items": self.server.hub.recent_logs(since=since, limit=limit)},
                head_only=head_only,
            )
            return

        self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND, head_only=head_only)

    def do_GET(self) -> None:
        self._dispatch(head_only=False)

    def do_HEAD(self) -> None:
        self._dispatch(head_only=True)


class UIServer:
    """Background HTTP server bound to ``cfg.service.ui_host:ui_port``."""

    def __init__(self, cfg: Config, db_path: Path, hub: ActivityHub):
        self.cfg = cfg
        self.db_path = Path(db_path)
        self.hub = hub
        self.reader = StateReader(self.db_path, cfg, hub)
        self._httpd: _SadocHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> str:
        host = self.cfg.service.ui_host
        port = self.cfg.service.ui_port
        self._httpd = _SadocHTTPServer((host, port), self.reader, self.hub)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="sadoc-ui",
            daemon=True,
        )
        self._thread.start()
        return self.url

    @property
    def port(self) -> int:
        if self._httpd is None:
            return self.cfg.service.ui_port
        return int(self._httpd.server_address[1])

    @property
    def host(self) -> str:
        if self._httpd is None:
            return self.cfg.service.ui_host
        return str(self._httpd.server_address[0])

    @property
    def url(self) -> str:
        host = self.host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.port}"

    def stop(self) -> None:
        self.hub.close()
        httpd = self._httpd
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
