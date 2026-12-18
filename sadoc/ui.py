"""Built-in web UI and live observability API for ``sadoc serve``.

Uses the Python standard library only. Serves a self-contained single-page
dashboard backed by read-only SQLite queries and an in-memory Server-Sent
Events (SSE) stream fed directly by the running service loop.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import math
import os
import queue
import socket
import sqlite3
import threading
import time
import uuid
from bisect import bisect_left
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import persona as persona_mod
from . import planner, sanitize
from .config import Config
from .live_pi import (
    PI_MAX_TEXT_CHARS,
    PI_PERSIST_MAX_BYTES,
    PI_STREAM_MAX_ROWS,
    LivePiTracker,
    build_persisted_record,
    deserialize_persisted_stream,
)
from .state import (
    METRICS_SNAPSHOT_FIELDS,
    METRICS_SNAPSHOT_INTERVAL,
    PI_STREAMS_SCHEMA,
    list_pi_streams,
    read_attempt_pi_stream,
    read_latest_pi_stream,
    read_metrics_snapshot,
    read_pi_stream_by_id,
    upsert_pi_stream,
)
from .ui_chat import EditorChats, run_chat_scope
from .ui_config import MAX_REQUEST_BYTES, ConfigEditor, EditorError, RunEditor

_PACKAGE_DIR = Path(__file__).resolve().parent
_WEB_DIR = _PACKAGE_DIR / "web"

_STATIC_FILES: dict[str, tuple[Path, str]] = {
    "/": (_WEB_DIR / "index.html", "text/html; charset=utf-8"),
    "/index.html": (_WEB_DIR / "index.html", "text/html; charset=utf-8"),
    "/assets/app.css": (_WEB_DIR / "app.css", "text/css; charset=utf-8"),
    "/assets/app.js": (_WEB_DIR / "app.js", "application/javascript; charset=utf-8"),
    "/assets/chat.js": (_WEB_DIR / "chat.js", "application/javascript; charset=utf-8"),
    "/assets/runs.js": (_WEB_DIR / "runs.js", "application/javascript; charset=utf-8"),
    "/assets/config.js": (_WEB_DIR / "config.js", "application/javascript; charset=utf-8"),
    "/assets/charts.js": (_WEB_DIR / "charts.js", "application/javascript; charset=utf-8"),
    "/assets/markdown.js": (_WEB_DIR / "markdown.js", "application/javascript; charset=utf-8"),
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

_QUEUE_ORDER_SQL = """
ORDER BY
    CASE WHEN claimed IS NOT NULL THEN 0 WHEN due <= :now THEN 1 ELSE 2 END ASC,
    CASE WHEN due <= :now THEN -score ELSE due END ASC,
    key ASC
"""

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
UI_TOKEN_ENV = "SADOC_UI_TOKEN"
UI_UNSAFE_LIVE_ENV = "SADOC_UI_UNSAFE_LIVE"
UI_TRUSTED_PROXIES_ENV = "SADOC_UI_TRUSTED_PROXIES"
UI_TRUSTED_PROXY_HOST_ENV = "SADOC_UI_TRUSTED_PROXY_HOST"
UI_TRUST_PROXY_AUTH_ENV = "SADOC_UI_TRUST_PROXY_AUTH"
UI_ALLOWED_HOSTS_ENV = "SADOC_UI_ALLOWED_HOSTS"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes"})
_PROXY_DNS_TTL = 1.0
_PROXY_DNS_TIMEOUT = 1.0
_ProxyNetworks = tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
_AUTH_COOKIE = "sadoc_ui_token"
_MAX_AUTH_BODY = 4096
_AUTH_RATE_WINDOW = 60.0
_AUTH_RATE_LIMIT = 5
_AUTH_RATE_MAX_CLIENTS = 1024
_METRICS_PR_LIMIT = 10000
_PI_DELTA_FLUSH_INTERVAL = 0.08
_PI_DELTA_FLUSH_CHARS = 512
_PI_PERSIST_INTERVAL = 2.0
_PI_PERSIST_URGENT_INTERVAL = 0.2
_PI_URGENT_PERSIST_EVENTS = frozenset(
    {
        "sadoc_prompt_start",
        "tool_execution_start",
        "tool_execution_end",
        "message_end",
        "extension_error",
        "compaction_end",
        "auto_retry_start",
        "auto_retry_end",
        "agent_settled",
    }
)


def _count_open_at_cutoffs(prs: list[tuple[float, float, str]], cutoffs: list[float]) -> list[int]:
    """Count PRs open at each sorted cutoff timestamp in O(P log B + B) time."""
    m = len(cutoffs)
    if not m or not prs:
        return [0] * m
    diff = [0] * (m + 1)
    for created, updated, st in prs:
        if created <= 0:
            continue
        start_i = bisect_left(cutoffs, created)
        if start_i >= m:
            continue
        if st == "open":
            diff[start_i] += 1
        else:
            end_i = bisect_left(cutoffs, updated)
            if end_i <= start_i:
                continue
            diff[start_i] += 1
            if end_i < m:
                diff[end_i] -= 1
    counts = [0] * m
    running = 0
    for i in range(m):
        running += diff[i]
        counts[i] = running
    return counts


def _parse_trusted_proxies(raw: str) -> _ProxyNetworks:
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in raw.split(","):
        token = item.strip()
        if not token:
            continue
        try:
            nets.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            continue
    return tuple(nets)


def _parse_allowed_hosts(raw: str) -> frozenset[str]:
    hosts: list[str] = []
    for item in raw.split(","):
        token = item.strip()
        if not token or any(ch in token for ch in ("*", "/", "?", "#", " ", "\t", "\r", "\n")):
            continue
        host = _extract_host(token)
        if host:
            hosts.append(host)
    return frozenset(hosts)


def _ip_in_networks(ip_str: str, nets: _ProxyNetworks) -> bool:
    if not nets:
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in nets)


def _session_cookie_value(token: str) -> str:
    return hmac.new(token.encode("utf-8"), b"sadoc-ui-session", "sha256").hexdigest()


def _token_matches(candidate: str, expected: str) -> bool:
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def is_loopback_host(host: str) -> bool:
    return _extract_host(host) in _LOOPBACK_HOSTS


def _extract_host(raw: str | None) -> str:
    if not raw:
        return ""
    host = raw.strip()
    if host.startswith("["):
        end = host.find("]")
        return host[1:end].lower() if end != -1 else host.lower()
    if host.count(":") == 1:
        return host.split(":", 1)[0].lower()
    return host.lower()


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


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
    if kind in ("custom", "monitor", "scan"):
        return kind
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

    def __init__(
        self,
        *,
        max_logs: int = 600,
        max_subscribers: int = 32,
        db_path: Path | str | None = None,
        pi_persist_interval: float = _PI_PERSIST_INTERVAL,
        pi_persist_urgent_interval: float = _PI_PERSIST_URGENT_INTERVAL,
        pi_max_rows: int = PI_STREAM_MAX_ROWS,
        pi_max_bytes: int = PI_PERSIST_MAX_BYTES,
        secret_names: Iterable[str] = (),
        redacted_values: Iterable[str] = (),
        hydrate: bool = True,
    ):
        self._lock = threading.Lock()
        self._persist_lock = threading.Lock()
        self._instance_id = uuid.uuid4().hex[:12]
        self._started_at = time.time()
        self._phase = "starting"
        self._active_job: dict[str, Any] | None = None
        self._last_job: dict[str, Any] | None = None
        self._last_refresh_at: float | None = None
        self._next_refresh_at: float | None = None
        self._last_error: str | None = None
        self._logs: deque[dict[str, Any]] = deque(maxlen=max_logs)
        self._max_subscribers = max(1, max_subscribers)
        self._seq = 0
        self._closed = False
        self._subscribers: set[queue.Queue[tuple[str, dict[str, Any]] | None]] = set()
        self._pi_seq = 0
        self._pi_flush_timer: threading.Timer | None = None
        self._pi_last_delta_flush = 0.0
        self._pi_pending_deltas: dict[int, dict[str, Any]] = {}
        self._pi = LivePiTracker()
        self._db_path = Path(db_path) if db_path is not None else None
        self._pi_persist_interval = max(0.01, float(pi_persist_interval))
        self._pi_persist_urgent_interval = max(
            0.01, min(self._pi_persist_interval, float(pi_persist_urgent_interval))
        )
        self._pi_max_rows = max(1, int(pi_max_rows))
        self._pi_max_bytes = max(512, int(pi_max_bytes))
        self._pi_secret_names = tuple(str(x) for x in secret_names if x)
        self._pi_redacted_values = tuple(str(x) for x in redacted_values if x)
        self._pi_persist_timer: threading.Timer | None = None
        self._pi_persist_timer_urgent = False
        self._pi_persist_last = 0.0
        self._pi_persist_gen = 0
        self._pi_persisted_gen = 0
        self._pi_run_token = 0
        self._pi_has_run = False
        self._pi_schema_ready = False
        self._pi_persist_count = 0
        if self._db_path is not None and hydrate:
            self.hydrate_from_db()

    def has_live_pi_run(self) -> bool:
        with self._lock:
            return self._pi_has_run

    def hydrate_from_db(self, db_path: Path | str | None = None) -> bool:
        """Load the most recent persisted Live Wire Pi stream from SQLite."""
        path = Path(db_path) if db_path is not None else self._db_path
        if path is None or not path.exists():
            return False
        try:
            conn = sqlite3.connect(str(path), timeout=5)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA query_only = ON")
                conn.execute("PRAGMA busy_timeout = 5000")
                row = read_latest_pi_stream(conn)
            finally:
                conn.close()
        except sqlite3.Error:
            logging.getLogger(__name__).warning(
                "Could not hydrate Live Wire Pi stream", exc_info=True
            )
            return False
        if row is None:
            return False
        with self._lock:
            if self._pi_has_run:
                return False
            loaded = self._pi.hydrate(
                row,
                mark_interrupted_if_active=True,
                secret_names=self._pi_secret_names,
                extra_redact=self._pi_redacted_values,
            )
            if loaded:
                self._pi_seq = max(self._pi_seq, 1)
            return loaded

    def _cancel_pi_persist_timer_locked(self) -> None:
        if self._pi_persist_timer is not None:
            self._pi_persist_timer.cancel()
            self._pi_persist_timer = None
        self._pi_persist_timer_urgent = False

    def _schedule_pi_persist_locked(self, *, urgent: bool = False) -> None:
        if self._closed or self._db_path is None:
            return
        if self._pi_persist_timer is not None:
            if not urgent or self._pi_persist_timer_urgent:
                return
            self._pi_persist_timer.cancel()
            self._pi_persist_timer = None
        interval = self._pi_persist_urgent_interval if urgent else self._pi_persist_interval
        timer: threading.Timer | None = None

        def run_persist() -> None:
            with self._lock:
                if self._pi_persist_timer is not timer:
                    return
                self._pi_persist_timer = None
                self._pi_persist_timer_urgent = False
                if self._closed:
                    return
            self._persist_pi_now()

        timer = threading.Timer(interval, run_persist)
        timer.daemon = True
        self._pi_persist_timer = timer
        self._pi_persist_timer_urgent = urgent
        timer.start()

    def _persist_pi_now(self) -> bool:
        if self._db_path is None:
            return False
        with self._persist_lock:
            with self._lock:
                if self._pi_persist_gen <= self._pi_persisted_gen or not self._pi.has_data():
                    return False
                target_gen = self._pi_persist_gen
                run_token = self._pi_run_token
                stream_id = self._pi.stream_id
                snap = self._pi.snapshot(self._pi_seq)
            record = build_persisted_record(
                snap,
                secret_names=self._pi_secret_names,
                extra_redact=self._pi_redacted_values,
                max_bytes=self._pi_max_bytes,
            )
            try:
                self._db_path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(str(self._db_path), timeout=10, isolation_level=None)
                try:
                    conn.execute("PRAGMA busy_timeout = 10000")
                    if not self._pi_schema_ready:
                        conn.executescript(PI_STREAMS_SCHEMA)
                        self._pi_schema_ready = True
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        row_id = upsert_pi_stream(
                            conn,
                            record,
                            stream_id=stream_id,
                            max_rows=self._pi_max_rows,
                        )
                        conn.execute("COMMIT")
                    except Exception:
                        conn.execute("ROLLBACK")
                        raise
                finally:
                    conn.close()
            except (sqlite3.Error, OSError):
                self._pi_schema_ready = False
                logging.getLogger(__name__).warning(
                    "Could not persist Live Wire Pi stream", exc_info=True
                )
                return False
            with self._lock:
                self._pi_persisted_gen = max(self._pi_persisted_gen, target_gen)
                self._pi_persist_last = time.monotonic()
                self._pi_persist_count += 1
                if run_token == self._pi_run_token:
                    self._pi.set_stream_id(row_id)
            return True

    def flush_pi_persistence(self) -> bool:
        """Synchronously flush any dirty Live Wire Pi stream checkpoint to SQLite."""
        with self._lock:
            self._cancel_pi_persist_timer_locked()
        return self._persist_pi_now()

    def _emit_pi_locked(
        self,
        action: str,
        *,
        now: float | None = None,
        **extra: Any,
    ) -> None:
        self._pi_seq += 1
        payload: dict[str, Any] = {
            "action": action,
            "seq": self._pi_seq,
            "instance_id": self._instance_id,
            "header": self._pi.header(now),
            **extra,
        }
        self._broadcast_locked("pi", payload)

    def _emit_pi_snapshot_locked(self, action: str, *, now: float | None = None) -> None:
        self._pi_seq += 1
        snap = self._pi.snapshot(self._pi_seq, now)
        snap["instance_id"] = self._instance_id
        self._broadcast_locked(
            "pi",
            {
                "action": action,
                "seq": self._pi_seq,
                "instance_id": self._instance_id,
                "state": snap,
            },
        )

    def _flush_pi_deltas_locked(self, now: float | None = None) -> None:
        if self._pi_flush_timer is not None:
            self._pi_flush_timer.cancel()
            self._pi_flush_timer = None
        if not self._pi_pending_deltas:
            return
        pending_items = list(self._pi_pending_deltas.values())
        self._pi_pending_deltas.clear()
        self._pi_last_delta_flush = time.monotonic()
        for entry in pending_items:
            self._emit_pi_locked("item_delta", now=now, **entry)

    def _maybe_flush_pi_deltas_locked(self, now: float) -> None:
        if self._closed:
            return
        total_pending = sum(
            len(v.get("delta", "")) + len(v.get("output", ""))
            for v in self._pi_pending_deltas.values()
        )
        elapsed = time.monotonic() - self._pi_last_delta_flush
        if elapsed >= _PI_DELTA_FLUSH_INTERVAL or total_pending >= _PI_DELTA_FLUSH_CHARS:
            self._flush_pi_deltas_locked(now)
        elif self._pi_flush_timer is None:
            timer: threading.Timer | None = None

            def run_flush() -> None:
                with self._lock:
                    if self._pi_flush_timer is not timer:
                        return
                    self._pi_flush_timer = None
                    if not self._closed:
                        self._flush_pi_deltas_locked()

            timer = threading.Timer(_PI_DELTA_FLUSH_INTERVAL, run_flush)
            timer.daemon = True
            self._pi_flush_timer = timer
            timer.start()

    def pi_snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._flush_pi_deltas_locked()
            snap = self._pi.snapshot(self._pi_seq)
            snap["instance_id"] = self._instance_id
            return snap

    def record_pi_event(self, event: Mapping[str, Any]) -> None:
        if not isinstance(event, Mapping):
            return
        etype = str(event.get("type") or "")
        if not etype:
            return
        sub = ""
        if etype == "message_update" and isinstance(event.get("assistantMessageEvent"), Mapping):
            sub = str(event["assistantMessageEvent"].get("type") or "")
        is_pure_delta = etype == "tool_execution_update" or (
            etype == "message_update" and sub in ("thinking_delta", "text_delta")
        )
        raw_attempt = event.get("attempt_id")
        incoming_attempt_id = (
            raw_attempt
            if isinstance(raw_attempt, int)
            and not isinstance(raw_attempt, bool)
            and raw_attempt > 0
            else None
        )

        flush_previous = False
        with self._lock:
            if self._closed:
                return
            if (
                incoming_attempt_id is not None
                and self._pi.attempt_id is not None
                and incoming_attempt_id != self._pi.attempt_id
                and self._db_path is not None
                and self._pi_persist_gen > self._pi_persisted_gen
                and self._pi.has_data()
            ):
                self._cancel_pi_persist_timer_locked()
                flush_previous = True
        if flush_previous:
            self._persist_pi_now()

        now = time.time()
        flush_now = False
        with self._lock:
            if self._closed:
                return
            if self._pi.is_restored() or (
                incoming_attempt_id is not None
                and self._pi.attempt_id is not None
                and incoming_attempt_id != self._pi.attempt_id
            ):
                self._flush_pi_deltas_locked(now)
                self._pi_pending_deltas.clear()
                self._cancel_pi_persist_timer_locked()
                had_pi_data = self._pi.reset()
                self._pi_run_token += 1
                self._pi_persist_last = 0.0
                if had_pi_data:
                    self._emit_pi_snapshot_locked("reset", now=now)
            self._pi_has_run = True
            if not is_pure_delta:
                self._flush_pi_deltas_locked(now)
            actions, step_update = self._pi.apply_event(event, now)
            if self._pi_pending_deltas:
                valid_ids = self._pi.valid_item_ids()
                for item_id in list(self._pi_pending_deltas):
                    if item_id not in valid_ids:
                        self._pi_pending_deltas.pop(item_id, None)
            if step_update and self._active_job is not None:
                self._active_job["step"] = step_update[:200]
            for action, fields in actions:
                if action == "item_delta":
                    item_id = fields["item_id"]
                    pending = self._pi_pending_deltas.setdefault(
                        item_id, {"item_id": item_id, "kind": fields["kind"]}
                    )
                    if "delta" in fields:
                        pending["delta"] = (pending.get("delta", "") + fields["delta"])[
                            -PI_MAX_TEXT_CHARS:
                        ]
                    if fields.get("truncated"):
                        pending["truncated"] = True
                    if "output" in fields:
                        pending["output"] = fields["output"]
                    self._maybe_flush_pi_deltas_locked(now)
                else:
                    self._flush_pi_deltas_locked(now)
                    if action == "snapshot":
                        self._emit_pi_snapshot_locked("snapshot", now=now)
                    else:
                        self._emit_pi_locked(action, now=now, **fields)
            if self._db_path is not None and self._pi.has_data():
                self._pi_persist_gen += 1
                if etype == "sadoc_prompt_end":
                    self._cancel_pi_persist_timer_locked()
                    flush_now = True
                else:
                    self._schedule_pi_persist_locked(urgent=(etype in _PI_URGENT_PERSIST_EVENTS))
        if flush_now:
            self._persist_pi_now()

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
            next_error = (
                last_error[:500]
                if last_error is not None
                else (
                    None
                    if phase in ("working", "idle", "sleeping", "refreshing")
                    else self._last_error
                )
            )
            clear_active = phase != "working" and self._active_job is not None
            changed = self._phase != phase or self._last_error != next_error or clear_active
            self._phase = phase
            self._last_error = next_error
            if clear_active:
                self._active_job = None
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
        flush_previous = False
        with self._lock:
            if (
                self._db_path is not None
                and self._pi_persist_gen > self._pi_persisted_gen
                and self._pi.has_data()
            ):
                self._cancel_pi_persist_timer_locked()
                flush_previous = True
        if flush_previous:
            self._persist_pi_now()
        with self._lock:
            self._flush_pi_deltas_locked(now)
            self._pi_pending_deltas.clear()
            self._cancel_pi_persist_timer_locked()
            self._pi_run_token += 1
            self._pi_persist_last = 0.0
            self._pi_has_run = True
            had_pi_data = self._pi.reset(job_key=data["key"], repo=data["repo"], kind=data["kind"])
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
            if had_pi_data:
                self._emit_pi_snapshot_locked("reset", now=now)

    def job_finished(
        self,
        job: Mapping[str, Any],
        *,
        status: str,
        duration: float,
        error: str = "",
    ) -> None:
        now = time.time()
        flush_now = False
        with self._lock:
            self._flush_pi_deltas_locked(now)
            has_pi_data = self._pi.finish_job(status, now, error=error)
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
            if has_pi_data:
                self._emit_pi_snapshot_locked("snapshot", now=now)
                if self._db_path is not None:
                    self._cancel_pi_persist_timer_locked()
                    self._pi_persist_gen += 1
                    flush_now = True
        if flush_now:
            self._persist_pi_now()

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

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]] | None] | None:
        sub: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue(maxsize=512)
        with self._lock:
            if self._closed:
                sub.put_nowait(None)
                return sub
            if len(self._subscribers) >= self._max_subscribers:
                return None
            self._subscribers.add(sub)
        return sub

    def unsubscribe(self, sub: queue.Queue[tuple[str, dict[str, Any]] | None]) -> None:
        with self._lock:
            self._subscribers.discard(sub)

    def close(self) -> None:
        flush_now = False
        now = time.time()
        with self._lock:
            self._closed = True
            self._phase = "stopping"
            if self._pi_flush_timer is not None:
                self._pi_flush_timer.cancel()
                self._pi_flush_timer = None
            self._pi_pending_deltas.clear()
            self._cancel_pi_persist_timer_locked()
            if self._db_path is not None and self._pi.has_data():
                if self._pi.is_active():
                    self._pi.mark_interrupted(now, detail="Interrupted by service shutdown")
                    self._pi_persist_gen += 1
                if self._pi_persist_gen > self._pi_persisted_gen:
                    flush_now = True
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
        if flush_now:
            self._persist_pi_now()


class StateReader:
    """Read-only SQLite projections backing the dashboard API."""

    def __init__(self, db_path: Path, cfg: Config, hub: ActivityHub, *, live_previews: bool = True):
        self.live_previews = live_previews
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
        if not self.live_previews and snap["active_job"]:
            # The current step can contain a service log line or live Pi output.
            snap["active_job"].pop("step", None)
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
                "FROM dashboard_prs",
            )
            pr_ci_row = self._fetchone(
                conn,
                "SELECT "
                "SUM(CASE WHEN lower(coalesce(checks_state,'')) IN ('success','pass','green') THEN 1 ELSE 0 END) AS green, "
                "SUM(CASE WHEN lower(coalesce(checks_state,'')) IN ('failure','fail','error','red') THEN 1 ELSE 0 END) AS red, "
                "SUM(CASE WHEN lower(coalesce(checks_state,'')) IN ('pending','running','queued','') THEN 1 ELSE 0 END) AS pending "
                "FROM dashboard_prs WHERE state='open'",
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

            queue_agg = self._fetchone(
                conn,
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN claimed IS NOT NULL THEN 1 ELSE 0 END) AS running, "
                "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) LIKE '%overlapping%' THEN 1 ELSE 0 END) AS blocked, "
                "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' AND attempts > 0 AND due > :now THEN 1 ELSE 0 END) AS retrying, "
                "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' AND due <= :now AND (:now - due) >= 60 THEN 1 ELSE 0 END) AS overdue, "
                "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' AND due <= :now THEN 1 ELSE 0 END) AS ready, "
                "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' AND attempts = 0 AND due > :now THEN 1 ELSE 0 END) AS scheduled, "
                "SUM(CASE WHEN kind='scan' THEN 1 ELSE 0 END) AS scan_n, "
                "SUM(CASE WHEN kind='custom' THEN 1 ELSE 0 END) AS custom_n, "
                "SUM(CASE WHEN kind='update' THEN 1 ELSE 0 END) AS update_n, "
                "SUM(CASE WHEN kind='monitor' THEN 1 ELSE 0 END) AS monitor_n, "
                "MIN(CASE WHEN claimed IS NULL THEN due END) AS next_due "
                "FROM service_jobs",
                {"now": now},
            )
            next_rows = self._fetchall(
                conn, _QUEUE_SQL + _QUEUE_ORDER_SQL + " LIMIT 8", {"now": now}
            )
            next_jobs = [_job_dict(row, now, tz) for row in next_rows]
            running_row = self._fetchone(
                conn,
                _QUEUE_SQL + " WHERE claimed IS NOT NULL ORDER BY claimed ASC, key ASC LIMIT 1",
                {"now": now},
            )
            by_kind = {
                "custom": int((queue_agg["custom_n"] or 0) if queue_agg else 0),
                "scan": int((queue_agg["scan_n"] or 0) if queue_agg else 0),
                "update": int((queue_agg["update_n"] or 0) if queue_agg else 0),
                "monitor": int((queue_agg["monitor_n"] or 0) if queue_agg else 0),
            }

            recent_attempts = self._attach_attempt_pi_meta(
                conn,
                [
                    dict(r)
                    for r in self._fetchall(
                        conn,
                        "SELECT id, repo, pr_number, stage, attempt, started_at, ended_at, status, detail "
                        "FROM attempts ORDER BY id DESC LIMIT 12",
                    )
                ],
            )
            open_prs = [
                dict(r)
                for r in self._fetchall(
                    conn,
                    "SELECT p.*, EXISTS(SELECT 1 FROM pr_details d WHERE d.repo=p.repo AND d.number=p.number) AS has_details "
                    "FROM dashboard_prs p WHERE p.state='open' "
                    "ORDER BY coalesce(p.updated_at, p.created_at) DESC, p.repo ASC, p.number ASC LIMIT 10",
                )
            ]

        service_meta = self._service_meta(now)
        # If the DB shows a claimed job while in-memory hub doesn't (e.g. cold check), reflect it.
        active_job = service_meta["active_job"]
        if active_job is None and running_row is not None:
            active_job = _job_dict(running_row, now, tz)

        next_due = (
            _safe_float(queue_agg["next_due"])
            if queue_agg and queue_agg["next_due"] is not None
            else None
        )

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
                "queue_total": int((queue_agg["total"] or 0) if queue_agg else 0),
                "queue_running": int((queue_agg["running"] or 0) if queue_agg else 0),
                "queue_overdue": int((queue_agg["overdue"] or 0) if queue_agg else 0),
                "queue_ready": int((queue_agg["ready"] or 0) if queue_agg else 0),
                "queue_scheduled": int((queue_agg["scheduled"] or 0) if queue_agg else 0),
                "queue_blocked": int((queue_agg["blocked"] or 0) if queue_agg else 0),
                "queue_retrying": int((queue_agg["retrying"] or 0) if queue_agg else 0),
                "queue_by_kind": by_kind,
                "attempts_24h": {
                    "total": int((att_row["total"] or 0) if att_row else 0),
                    "pr_opened": int((att_row["pr_opened"] or 0) if att_row else 0),
                    "failed": int((att_row["failed"] or 0) if att_row else 0),
                    "skipped": int((att_row["skipped"] or 0) if att_row else 0),
                    "running": int((att_row["running"] or 0) if att_row else 0),
                },
            },
            "next_jobs": next_jobs,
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
        limit = max(1, min(limit, 500))
        offset = max(0, offset)
        clauses: list[str] = []
        params: dict[str, Any] = {"now": now, "limit": limit, "offset": offset}
        if kind and kind != "all":
            clauses.append("kind = :kind")
            params["kind"] = kind
        if status and status != "all":
            if status == "running":
                clauses.append("claimed IS NOT NULL")
            elif status == "blocked":
                clauses.append(
                    "claimed IS NULL AND lower(coalesce(reason,'')) LIKE '%overlapping%'"
                )
            elif status == "retrying":
                clauses.append(
                    "claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' "
                    "AND attempts > 0 AND due > :now"
                )
            elif status == "overdue":
                clauses.append(
                    "claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' "
                    "AND due <= :now AND (:now - due) >= 60"
                )
            elif status == "ready":
                clauses.append(
                    "claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' "
                    "AND due <= :now"
                )
            elif status == "scheduled":
                clauses.append(
                    "claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' "
                    "AND attempts = 0 AND due > :now"
                )
        q = query.strip().casefold()
        if q:
            clauses.append(
                "(lower(repo) LIKE :q OR lower(reason) LIKE :q OR lower(key) LIKE :q "
                "OR lower(CASE WHEN kind IN ('monitor', 'scan', 'custom') THEN kind "
                "WHEN priority >= 90 THEN 'security' "
                "WHEN payload LIKE '%\"toolchain\": \"%\"%' THEN 'toolchain' "
                "WHEN priority >= 40 THEN 'major' ELSE 'routine' END) LIKE :q)"
            )
            params["q"] = f"%{q}%"
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._connect() as conn:
            agg = self._fetchone(
                conn,
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN claimed IS NOT NULL THEN 1 ELSE 0 END) AS running, "
                "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) LIKE '%overlapping%' THEN 1 ELSE 0 END) AS blocked, "
                "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' AND attempts > 0 AND due > :now THEN 1 ELSE 0 END) AS retrying, "
                "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' AND due <= :now AND (:now - due) >= 60 THEN 1 ELSE 0 END) AS overdue, "
                "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' AND due <= :now THEN 1 ELSE 0 END) AS ready, "
                "SUM(CASE WHEN claimed IS NULL AND lower(coalesce(reason,'')) NOT LIKE '%overlapping%' AND attempts = 0 AND due > :now THEN 1 ELSE 0 END) AS scheduled, "
                "SUM(CASE WHEN kind='custom' THEN 1 ELSE 0 END) AS custom_n, "
                "SUM(CASE WHEN kind='update' THEN 1 ELSE 0 END) AS update_n, "
                "SUM(CASE WHEN kind='monitor' THEN 1 ELSE 0 END) AS monitor_n, "
                "SUM(CASE WHEN kind='scan' THEN 1 ELSE 0 END) AS scan_n "
                "FROM service_jobs",
                {"now": now},
            )
            count_row = self._fetchone(
                conn, f"SELECT COUNT(*) AS n FROM service_jobs{where}", params
            )
            rows = self._fetchall(
                conn,
                _QUEUE_SQL + where + _QUEUE_ORDER_SQL + " LIMIT :limit OFFSET :offset",
                params,
            )

            requested = {
                row["key"] for row in self._fetchall(conn, "SELECT key FROM service_manual")
            }

        summary = {
            "total": int((agg["total"] or 0) if agg else 0),
            "running": int((agg["running"] or 0) if agg else 0),
            "overdue": int((agg["overdue"] or 0) if agg else 0),
            "ready": int((agg["ready"] or 0) if agg else 0),
            "scheduled": int((agg["scheduled"] or 0) if agg else 0),
            "blocked": int((agg["blocked"] or 0) if agg else 0),
            "retrying": int((agg["retrying"] or 0) if agg else 0),
            "by_kind": {
                "update": int((agg["update_n"] or 0) if agg else 0),
                "monitor": int((agg["monitor_n"] or 0) if agg else 0),
                "custom": int((agg["custom_n"] or 0) if agg else 0),
                "scan": int((agg["scan_n"] or 0) if agg else 0),
            },
        }
        return {
            "now": now,
            "timezone": str(tz),
            "summary": summary,
            "total": int((count_row["n"] or 0) if count_row else 0),
            "items": [
                _job_dict(r, now, tz) | {"run_requested": r["key"] in requested} for r in rows
            ],
        }

    def prs_list(self, *, state: str = "open", query: str = "", limit: int = 100) -> dict[str, Any]:
        limit = max(1, min(limit, 300))
        clauses: list[str] = []
        params: list[Any] = []
        if state and state != "all":
            clauses.append("p.state = ?")
            params.append(state)
        q = query.strip().casefold()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(lower(coalesce(p.repo,'')) LIKE ? OR lower(coalesce(p.title,'')) LIKE ? "
                "OR lower(coalesce(p.branch,'')) LIKE ? OR CAST(p.number AS TEXT) = ?)"
            )
            params.extend([like, like, like, q])
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._connect() as conn:
            state_rows = self._fetchall(
                conn, "SELECT state, COUNT(*) AS n FROM dashboard_prs GROUP BY state"
            )
            count_row = self._fetchone(
                conn, f"SELECT COUNT(*) AS n FROM dashboard_prs p{where}", params
            )
            rows = self._fetchall(
                conn,
                "SELECT p.*, "
                "EXISTS(SELECT 1 FROM pr_details d WHERE d.repo=p.repo AND d.number=p.number) AS has_details, "
                "(SELECT COUNT(*) FROM pr_comments c WHERE c.repo=p.repo AND c.pr_number=p.number) AS comments_count "
                f"FROM dashboard_prs p{where} "
                "ORDER BY CASE p.state WHEN 'open' THEN 0 ELSE 1 END, "
                "coalesce(p.updated_at, p.created_at) DESC, p.repo ASC, p.number ASC "
                "LIMIT ?",
                (*params, limit),
            )

        by_state = {r["state"]: int(r["n"] or 0) for r in state_rows}
        counts = {
            "all": sum(by_state.values()),
            "open": by_state.get("open", 0),
            "merged": by_state.get("merged", 0),
            "closed": by_state.get("closed", 0),
        }
        return {
            "counts": counts,
            "total": int((count_row["n"] or 0) if count_row else 0),
            "items": [dict(r) for r in rows],
        }

    def pr_detail(self, repo: str, number: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            pr = self._fetchone(
                conn, "SELECT * FROM dashboard_prs WHERE repo=? AND number=?", (repo, number)
            )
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
                    "FROM pr_comments WHERE repo=? AND pr_number=? "
                    "ORDER BY created_at DESC, comment_id ASC LIMIT 100",
                    (repo, number),
                )
            ]
            attempts = self._attach_attempt_pi_meta(
                conn,
                [
                    dict(r)
                    for r in self._fetchall(
                        conn,
                        "SELECT id, repo, pr_number, stage, attempt, started_at, ended_at, status, detail "
                        "FROM attempts WHERE repo=? AND (pr_number=? OR pr_number IS NULL) "
                        "ORDER BY id DESC LIMIT 15",
                        (repo, number),
                    )
                ],
            )
        return {
            "pr": dict(pr),
            "details": details,
            "comments": comments,
            "attempts": attempts,
        }

    def repos_list(self, *, scope: str = "in", query: str = "", limit: int = 500) -> dict[str, Any]:
        now = time.time()
        limit = max(1, min(limit, 500))
        clauses: list[str] = []
        params: list[Any] = []
        if scope == "in":
            clauses.append("r.in_scope = 1")
        elif scope == "out":
            clauses.append("r.in_scope = 0")
        q = query.strip().casefold()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(lower(r.owner || '/' || r.name) LIKE ? OR lower(coalesce(r.scope_reason,'')) LIKE ?)"
            )
            params.extend([like, like])
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._connect() as conn:
            scope_row = self._fetchone(
                conn,
                "SELECT "
                "SUM(CASE WHEN in_scope=1 THEN 1 ELSE 0 END) AS in_n, "
                "SUM(CASE WHEN in_scope=0 THEN 1 ELSE 0 END) AS out_n "
                "FROM repos",
            )
            count_row = self._fetchone(conn, f"SELECT COUNT(*) AS n FROM repos r{where}", params)
            rows = self._fetchall(
                conn,
                "SELECT r.*, "
                "coalesce(d.outdated_total, 0) AS outdated_total, "
                "coalesce(d.major, 0) AS major, "
                "coalesce(d.minor, 0) AS minor, "
                "coalesce(d.patch, 0) AS patch, "
                "coalesce(p.open_prs, 0) AS open_prs, "
                "s.status AS setup_status, s.verify_command AS verify_command "
                "FROM repos r "
                "LEFT JOIN ("
                "  SELECT repo, COUNT(*) AS outdated_total, "
                "  SUM(CASE WHEN bump_kind='major' THEN 1 ELSE 0 END) AS major, "
                "  SUM(CASE WHEN bump_kind='minor' THEN 1 ELSE 0 END) AS minor, "
                "  SUM(CASE WHEN bump_kind='patch' THEN 1 ELSE 0 END) AS patch "
                "  FROM deps WHERE bump_kind IS NOT NULL GROUP BY repo"
                ") d ON d.repo = (r.owner || '/' || r.name) "
                "LEFT JOIN ("
                "  SELECT repo, COUNT(*) AS open_prs FROM dashboard_prs WHERE state='open' GROUP BY repo"
                ") p ON p.repo = (r.owner || '/' || r.name) "
                "LEFT JOIN repo_setup s ON s.repo = (r.owner || '/' || r.name)"
                f"{where} "
                "ORDER BY major DESC, outdated_total DESC, open_prs DESC, r.owner ASC, r.name ASC "
                "LIMIT ?",
                (*params, limit),
            )
            repo_names = [f"{r['owner']}/{r['name']}" for r in rows]
            next_jobs: dict[str, dict[str, Any]] = {}
            if repo_names:
                placeholders = ",".join("?" for _ in repo_names)
                for jr in self._fetchall(
                    conn,
                    "SELECT repo, MIN(due) AS next_due, "
                    "MAX(CASE WHEN claimed IS NOT NULL THEN 1 ELSE 0 END) AS is_running, "
                    f"COUNT(*) AS job_count FROM service_jobs WHERE repo IN ({placeholders}) GROUP BY repo",
                    repo_names,
                ):
                    next_jobs[jr["repo"]] = dict(jr)

        in_count = int((scope_row["in_n"] or 0) if scope_row else 0)
        out_count = int((scope_row["out_n"] or 0) if scope_row else 0)
        items = []
        for row in rows:
            full = f"{row['owner']}/{row['name']}"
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
                    "in_scope": bool(row["in_scope"]),
                    "scope_reason": row["scope_reason"] or "",
                    "last_scan_at": row["last_scan_at"],
                    "outdated_total": int(row["outdated_total"] or 0),
                    "major": int(row["major"] or 0),
                    "minor": int(row["minor"] or 0),
                    "patch": int(row["patch"] or 0),
                    "open_prs": int(row["open_prs"] or 0),
                    "setup_status": row["setup_status"],
                    "verify_command": row["verify_command"],
                    "next_due": job.get("next_due"),
                    "is_running": bool(job.get("is_running")),
                    "job_count": int(job.get("job_count") or 0),
                }
            )
        return {
            "now": now,
            "counts": {"in": in_count, "out": out_count, "all": in_count + out_count},
            "total": int((count_row["n"] or 0) if count_row else 0),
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
                    "manifest ASC, name ASC LIMIT 500",
                    (full,),
                )
            ]
            setup_row = self._fetchone(conn, "SELECT * FROM repo_setup WHERE repo=?", (full,))
            prs = [
                dict(r)
                for r in self._fetchall(
                    conn,
                    "SELECT p.*, EXISTS(SELECT 1 FROM pr_details d WHERE d.repo=p.repo AND d.number=p.number) AS has_details "
                    "FROM dashboard_prs p WHERE p.repo=? ORDER BY CASE p.state WHEN 'open' THEN 0 ELSE 1 END, "
                    "coalesce(p.updated_at, p.created_at) DESC, p.number ASC LIMIT 30",
                    (full,),
                )
            ]
            jobs = [
                _job_dict(r, now, tz)
                for r in self._fetchall(
                    conn,
                    _QUEUE_SQL + " WHERE repo = :repo ORDER BY due ASC, key ASC LIMIT 100",
                    {"now": now, "repo": full},
                )
            ]
            attempts = self._attach_attempt_pi_meta(
                conn,
                [
                    dict(r)
                    for r in self._fetchall(
                        conn,
                        "SELECT * FROM attempts WHERE repo=? ORDER BY id DESC LIMIT 25",
                        (full,),
                    )
                ],
            )
            events = [
                dict(r)
                for r in self._fetchall(
                    conn,
                    "SELECT id, ts, repo, level, message FROM events WHERE repo=? "
                    "ORDER BY ts DESC, id DESC LIMIT 40",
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
        self, *, status: str = "", repo: str = "", limit: int = 100, days: int = 30
    ) -> dict[str, Any]:
        limit = max(1, min(limit, 300))
        days = max(1, min(days, 365))
        clauses = ["started_at >= ?"]
        params: list[Any] = [time.time() - days * 86400]
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if repo.strip():
            clauses.append("lower(coalesce(repo,'')) LIKE ?")
            params.append(f"%{repo.strip().casefold()}%")
        where = f"WHERE {' AND '.join(clauses)}"
        with self._connect() as conn:
            rows = self._fetchall(
                conn,
                f"SELECT id, repo, pr_number, stage, attempt, started_at, ended_at, status, detail "
                f"FROM attempts {where} ORDER BY id DESC LIMIT ?",
                (*params, limit),
            )
            items = self._attach_attempt_pi_meta(conn, [dict(r) for r in rows])
        return {"items": items}

    def _pi_redaction_params(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        secret_names = tuple(sorted(self.cfg.notify_secret_names()))
        urls: list[str] = []
        for spec in (self.cfg.base_model, *self.cfg.models.values()):
            if getattr(spec, "base_url", None):
                urls.append(str(spec.base_url))
        return secret_names, tuple(dict.fromkeys(urls))

    def _attach_attempt_pi_meta(
        self, conn: sqlite3.Connection | None, attempts: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if not self.live_previews:
            for attempt in attempts:
                attempt["has_pi_stream"] = False
            return attempts
        if not attempts:
            return attempts
        live = self.hub.pi_snapshot()
        live_attempt_id = live.get("attempt_id") if live.get("has_data") else None
        by_attempt: dict[int, dict[str, Any]] = {}
        ids = [int(a["id"]) for a in attempts if a.get("id") is not None]
        if ids and conn is not None:
            has_table = self._fetchone(
                conn, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pi_streams'"
            )
            if has_table:
                placeholders = ",".join("?" for _ in ids)
                meta_rows = self._fetchall(
                    conn,
                    "SELECT id AS pi_stream_id, attempt_id, model AS pi_model, "
                    "stage AS pi_stage, status AS pi_status, turn AS pi_turn, "
                    "items_count AS pi_items_count, interrupted AS pi_interrupted, "
                    f"usage AS pi_usage FROM pi_streams WHERE attempt_id IN ({placeholders})",
                    ids,
                )
                for row in meta_rows:
                    by_attempt[int(row["attempt_id"])] = dict(row)
        for att in attempts:
            att_id = att.get("id")
            if att_id is not None and live_attempt_id == att_id and live.get("active"):
                att["has_pi_stream"] = True
                att["pi_stream_id"] = live.get("stream_id")
                att["pi_model"] = live.get("model") or ""
                att["pi_stage"] = live.get("stage") or ""
                att["pi_status"] = live.get("status") or ""
                att["pi_turn"] = int(live.get("turn") or 0)
                att["pi_items_count"] = len(live.get("items") or ())
                att["pi_interrupted"] = bool(live.get("interrupted"))
                att["pi_usage"] = dict(live.get("usage") or {})
                continue
            meta = by_attempt.get(int(att_id)) if att_id is not None else None
            if meta is not None:
                att["has_pi_stream"] = True
                att["pi_stream_id"] = meta["pi_stream_id"]
                att["pi_model"] = meta["pi_model"] or ""
                att["pi_stage"] = meta["pi_stage"] or ""
                att["pi_status"] = meta["pi_status"] or ""
                att["pi_turn"] = int(meta["pi_turn"] or 0)
                att["pi_items_count"] = int(meta["pi_items_count"] or 0)
                att["pi_interrupted"] = bool(meta["pi_interrupted"])
                att["pi_usage"] = _parse_json(meta["pi_usage"], {})
            elif att_id is not None and live_attempt_id == att_id:
                att["has_pi_stream"] = True
                att["pi_stream_id"] = live.get("stream_id")
                att["pi_model"] = live.get("model") or ""
                att["pi_stage"] = live.get("stage") or ""
                att["pi_status"] = live.get("status") or ""
                att["pi_turn"] = int(live.get("turn") or 0)
                att["pi_items_count"] = len(live.get("items") or ())
                att["pi_interrupted"] = bool(live.get("interrupted"))
                att["pi_usage"] = dict(live.get("usage") or {})
            else:
                att["has_pi_stream"] = False
        return attempts

    def live_pi_snapshot(self) -> dict[str, Any]:
        snap = self.hub.pi_snapshot()
        if snap["has_data"] or self.hub.has_live_pi_run():
            return snap
        with self._connect() as conn:
            row = read_latest_pi_stream(conn)
        if row is None:
            return snap
        secret_names, extra_redact = self._pi_redaction_params()
        restored = deserialize_persisted_stream(
            row,
            mark_interrupted_if_active=True,
            secret_names=secret_names,
            extra_redact=extra_redact,
            restored=True,
            seq=snap.get("seq", 0),
        )
        restored["instance_id"] = snap.get("instance_id")
        return restored

    def attempt_pi_stream(self, attempt_id: int) -> dict[str, Any] | None:
        live = self.hub.pi_snapshot()
        if live.get("has_data") and live.get("attempt_id") == attempt_id and live.get("active"):
            return live
        with self._connect() as conn:
            row = read_attempt_pi_stream(conn, attempt_id)
        if row is not None:
            secret_names, extra_redact = self._pi_redaction_params()
            return deserialize_persisted_stream(
                row,
                mark_interrupted_if_active=True,
                secret_names=secret_names,
                extra_redact=extra_redact,
                restored=True,
                seq=live.get("seq", 0),
            )
        if live.get("has_data") and live.get("attempt_id") == attempt_id:
            return live
        return None

    def pi_stream_by_id(self, stream_id: int) -> dict[str, Any] | None:
        live = self.hub.pi_snapshot()
        if live.get("has_data") and live.get("stream_id") == stream_id and live.get("active"):
            return live
        with self._connect() as conn:
            row = read_pi_stream_by_id(conn, stream_id)
        if row is None:
            return None
        secret_names, extra_redact = self._pi_redaction_params()
        return deserialize_persisted_stream(
            row,
            mark_interrupted_if_active=True,
            secret_names=secret_names,
            extra_redact=extra_redact,
            restored=True,
            seq=live.get("seq", 0),
        )

    def pi_streams_list(self, *, repo: str = "", limit: int = 25) -> dict[str, Any]:
        with self._connect() as conn:
            rows = list_pi_streams(conn, repo=repo, limit=limit)
        items = []
        for r in rows:
            entry = dict(r)
            entry["active"] = bool(entry.get("active"))
            entry["interrupted"] = bool(entry.get("interrupted"))
            entry["usage"] = _parse_json(entry.get("usage"), {})
            items.append(entry)
        return {"items": items}

    def events_list(
        self, *, level: str = "", repo: str = "", limit: int = 150, days: int = 30
    ) -> dict[str, Any]:
        limit = max(1, min(limit, 400))
        days = max(1, min(days, 365))
        clauses = ["ts >= ?"]
        params: list[Any] = [time.time() - days * 86400]
        if level and level != "all":
            clauses.append("lower(coalesce(level,'info')) = ?")
            params.append(level.casefold())
        if repo.strip():
            clauses.append("lower(coalesce(repo,'')) LIKE ?")
            params.append(f"%{repo.strip().casefold()}%")
        where = f"WHERE {' AND '.join(clauses)}"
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
            incidents = self._fetchone(
                conn, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='failure_incidents'"
            )
            # Read-only dashboards can open a database from an older worker.
            extra = ", i.occurrences, i.last_seen" if incidents else ""
            join = "LEFT JOIN failure_incidents i ON i.key=n.dedupe_key" if incidents else ""
            order = "coalesce(i.last_seen, n.ts)" if incidents else "n.ts"
            rows = self._fetchall(
                conn,
                f"SELECT n.dedupe_key,n.ts,n.repo,n.pr_number,n.kind,n.subject,n.ok{extra} "
                f"FROM notifications n {join} ORDER BY {order} DESC,n.dedupe_key LIMIT ?",
                (limit,),
            )
        return {"items": [dict(r) for r in rows]}

    def _live_snapshot(self, conn: sqlite3.Connection | None, now: float) -> dict[str, int | float]:
        return read_metrics_snapshot(conn, now)

    def metrics_history(self, *, days: int = 14) -> dict[str, Any]:
        days = max(1, min(int(days), 365))
        now = time.time()
        tz = self.cfg.service.timezone
        local_now = datetime.fromtimestamp(now, tz)
        today = local_now.date()

        snap_fields = METRICS_SNAPSHOT_FIELDS

        # Build snapshot time buckets: hourly for 24h, 6h for <=7d, 12h for <=14d, daily for >14d.
        if days <= 14:
            step_sec = 3600 if days == 1 else (6 * 3600 if days <= 7 else 12 * 3600)
            n_slots = days * (86400 // step_sec)
            end_slot = int(now // step_sec) * step_sec
            start_slot = end_slot - (n_slots - 1) * step_sec
            snap_buckets: list[dict[str, Any]] = []
            for idx in range(n_slots):
                slot_ts = float(start_slot + idx * step_sec)
                dt = datetime.fromtimestamp(slot_ts, tz)
                short_lbl = dt.strftime("%H:%M") if days == 1 else dt.strftime("%b %d")
                full_lbl = dt.strftime("%b %d, %H:%M")
                snap_buckets.append(
                    {
                        "ts": slot_ts,
                        "end_ts": slot_ts + step_sec,
                        "label": short_lbl,
                        "full_label": full_lbl,
                        "has_data": False,
                        "queue_peak": None,
                        **dict.fromkeys(snap_fields),
                    }
                )
            snap_start_ts = float(start_slot)

            def snap_index(ts: float) -> int:
                return int((ts - snap_start_ts) // step_sec)
        else:
            snap_day_dates = [today - timedelta(days=days - 1 - i) for i in range(days)]
            snap_day_idx = {d.isoformat(): i for i, d in enumerate(snap_day_dates)}
            snap_buckets = []
            for d in snap_day_dates:
                start_dt = datetime(d.year, d.month, d.day, tzinfo=tz)
                next_d = d + timedelta(days=1)
                end_dt = datetime(next_d.year, next_d.month, next_d.day, tzinfo=tz)
                snap_buckets.append(
                    {
                        "ts": start_dt.timestamp(),
                        "end_ts": end_dt.timestamp(),
                        "label": start_dt.strftime("%b %d"),
                        "full_label": d.isoformat(),
                        "has_data": False,
                        "queue_peak": None,
                        **dict.fromkeys(snap_fields),
                    }
                )
            snap_start_ts = snap_buckets[0]["ts"]

            def snap_index(ts: float) -> int:
                return snap_day_idx.get(datetime.fromtimestamp(ts, tz).date().isoformat(), -1)

        # Build activity buckets: 24 hourly buckets for 1d, daily buckets for >1d.
        if days == 1:
            act_step = 3600
            act_end = int(now // act_step) * act_step
            act_start = float(act_end - 23 * act_step)
            activity_buckets: list[dict[str, Any]] = []
            for idx in range(24):
                slot_ts = act_start + idx * act_step
                dt = datetime.fromtimestamp(slot_ts, tz)
                activity_buckets.append(
                    {
                        "ts": slot_ts,
                        "end_ts": slot_ts + act_step,
                        "key": dt.strftime("%Y-%m-%d %H"),
                        "label": dt.strftime("%H:%M"),
                        "full_label": dt.strftime("%b %d, %H:%M"),
                    }
                )

            def act_index(ts: float) -> int:
                return int((ts - act_start) // act_step)
        else:
            act_dates = [today - timedelta(days=days - 1 - i) for i in range(days)]
            act_day_idx = {d.isoformat(): i for i, d in enumerate(act_dates)}
            activity_buckets = []
            for d in act_dates:
                start_dt = datetime(d.year, d.month, d.day, tzinfo=tz)
                next_d = d + timedelta(days=1)
                end_dt = datetime(next_d.year, next_d.month, next_d.day, tzinfo=tz)
                activity_buckets.append(
                    {
                        "ts": start_dt.timestamp(),
                        "end_ts": end_dt.timestamp(),
                        "key": d.isoformat(),
                        "label": start_dt.strftime("%b %d"),
                        "full_label": d.isoformat(),
                    }
                )
            act_start = activity_buckets[0]["ts"]

            def act_index(ts: float) -> int:
                return act_day_idx.get(datetime.fromtimestamp(ts, tz).date().isoformat(), -1)

        act_zero = {
            "prs_opened": 0,
            "prs_merged": 0,
            "prs_closed": 0,
            "prs_open_est": 0,
            "attempts_pr_opened": 0,
            "attempts_failed": 0,
            "attempts_deferred": 0,
            "attempts_skipped": 0,
            "attempts_other": 0,
            "runs_tier_a": 0,
            "runs_tier_b": 0,
            "runs_tier_c": 0,
            "runs_other": 0,
            "runs_custom": 0,
            "custom_ok": 0,
            "custom_failed": 0,
            "events_info": 0,
            "events_warning": 0,
            "events_error": 0,
            "notifications_ok": 0,
            "notifications_failed": 0,
        }
        for b in activity_buckets:
            b.update(act_zero)

        budget_span = max(days, 7)
        budget_dates = [today - timedelta(days=budget_span - 1 - i) for i in range(budget_span)]
        budget_map: dict[str, int] = {d.isoformat(): 0 for d in budget_dates}

        with self._connect() as conn:
            live = self._live_snapshot(conn, now)
            stored_snaps = self._fetchall(
                conn,
                "SELECT * FROM metrics_snapshots WHERE ts >= ? ORDER BY ts ASC",
                (snap_start_ts,),
            )
            snapshot_count = len(stored_snaps)

            all_snaps = [dict(row) for row in stored_snaps]
            if not all_snaps or abs(now - _safe_float(all_snaps[-1].get("ts"))) >= 30:
                all_snaps.append(live)

            for row in all_snaps:
                ts = _safe_float(row.get("ts"))
                idx = snap_index(ts)
                if 0 <= idx < len(snap_buckets):
                    bucket = snap_buckets[idx]
                    bucket["has_data"] = True
                    q_tot = int(row.get("queue_total") or 0)
                    prev_peak = bucket["queue_peak"]
                    bucket["queue_peak"] = q_tot if prev_peak is None else max(prev_peak, q_tot)
                    for field in snap_fields:
                        bucket[field] = int(row.get(field) or 0)

            pr_window_start = min(act_start, snap_start_ts)
            pr_rows = self._fetchall(
                conn,
                "SELECT state, created_at, updated_at FROM dashboard_prs "
                "WHERE state = 'open' OR created_at >= ? OR coalesce(updated_at, created_at) >= ? "
                "ORDER BY created_at ASC, repo ASC, number ASC LIMIT ?",
                (pr_window_start, pr_window_start, _METRICS_PR_LIMIT),
            )
            parsed_prs: list[tuple[float, float, str]] = []
            for row in pr_rows:
                created = _safe_float(row["created_at"])
                updated = _safe_float(row["updated_at"]) or created
                st = str(row["state"] or "")
                parsed_prs.append((created, updated, st))
                if created >= act_start:
                    idx = act_index(created)
                    if 0 <= idx < len(activity_buckets):
                        activity_buckets[idx]["prs_opened"] += 1
                if st in ("merged", "closed") and updated >= act_start:
                    idx = act_index(updated)
                    if 0 <= idx < len(activity_buckets):
                        activity_buckets[idx][f"prs_{st}"] += 1

            act_open_counts = _count_open_at_cutoffs(
                parsed_prs, [min(now, b["end_ts"]) for b in activity_buckets]
            )
            for b, count in zip(activity_buckets, act_open_counts, strict=True):
                b["prs_open_est"] = count

            # Backfill prs_open on snapshot buckets where no snapshot existed yet using prs table.
            missing_snap_idxs = [i for i, b in enumerate(snap_buckets) if not b["has_data"]]
            if missing_snap_idxs:
                missing_counts = _count_open_at_cutoffs(
                    parsed_prs, [min(now, snap_buckets[i]["end_ts"]) for i in missing_snap_idxs]
                )
                for idx, count in zip(missing_snap_idxs, missing_counts, strict=True):
                    snap_buckets[idx]["prs_open_est"] = count
            for b in snap_buckets:
                if b["has_data"]:
                    b["prs_open_est"] = b["prs_open"]

            attempt_rows = self._fetchall(
                conn,
                "SELECT stage, status, started_at FROM attempts WHERE started_at >= ?",
                (act_start,),
            )
            for row in attempt_rows:
                idx = act_index(_safe_float(row["started_at"]))
                if not (0 <= idx < len(activity_buckets)):
                    continue
                b = activity_buckets[idx]
                st = str(row["status"] or "").lower()
                if st == "pr_opened":
                    b["attempts_pr_opened"] += 1
                elif st == "failed":
                    b["attempts_failed"] += 1
                elif st == "deferred":
                    b["attempts_deferred"] += 1
                elif st == "skipped":
                    b["attempts_skipped"] += 1
                else:
                    b["attempts_other"] += 1

                stage = str(row["stage"] or "").lower()
                if stage == "tier_a":
                    b["runs_tier_a"] += 1
                elif stage == "tier_b":
                    b["runs_tier_b"] += 1
                elif stage == "tier_c":
                    b["runs_tier_c"] += 1
                else:
                    b["runs_other"] += 1

            custom_tables = (
                ("custom_executions", "custom_previews")
                if self.cfg.dry_run
                else ("custom_executions",)
            )
            for table in custom_tables:
                custom_rows = self._fetchall(
                    conn,
                    f"SELECT started, result FROM {table} WHERE started >= ?",
                    (act_start,),
                )
                for row in custom_rows:
                    idx = act_index(_safe_float(row["started"]))
                    if not (0 <= idx < len(activity_buckets)):
                        continue
                    b = activity_buckets[idx]
                    b["runs_custom"] += 1
                    res = _parse_json(row["result"], {})
                    st = str(res.get("status", "") if isinstance(res, dict) else "").lower()
                    if st == "failed":
                        b["custom_failed"] += 1
                    else:
                        b["custom_ok"] += 1

            event_rows = self._fetchall(
                conn, "SELECT ts, level FROM events WHERE ts >= ?", (act_start,)
            )
            for row in event_rows:
                idx = act_index(_safe_float(row["ts"]))
                if not (0 <= idx < len(activity_buckets)):
                    continue
                lvl = str(row["level"] or "info").lower()
                if lvl in ("error", "critical"):
                    activity_buckets[idx]["events_error"] += 1
                elif lvl in ("warn", "warning"):
                    activity_buckets[idx]["events_warning"] += 1
                else:
                    activity_buckets[idx]["events_info"] += 1

            notif_rows = self._fetchall(
                conn, "SELECT ts, ok FROM notifications WHERE ts >= ?", (act_start,)
            )
            for row in notif_rows:
                idx = act_index(_safe_float(row["ts"]))
                if not (0 <= idx < len(activity_buckets)):
                    continue
                if row["ok"]:
                    activity_buckets[idx]["notifications_ok"] += 1
                else:
                    activity_buckets[idx]["notifications_failed"] += 1

            budget_rows = self._fetchall(
                conn,
                "SELECT day, submissions FROM service_budget WHERE day >= ?",
                (budget_dates[0].isoformat(),),
            )
            for row in budget_rows:
                day_key = str(row["day"] or "")
                if day_key in budget_map:
                    budget_map[day_key] = int(row["submissions"] or 0)

            cost_rows = self._fetchall(
                conn,
                "SELECT repo, kind, seconds FROM service_costs "
                "ORDER BY seconds DESC, repo ASC, kind ASC LIMIT 10",
            )

        budget_days = [
            {
                "day": d.isoformat(),
                "label": datetime(d.year, d.month, d.day, tzinfo=tz).strftime("%b %d"),
                "used": budget_map[d.isoformat()],
            }
            for d in budget_dates
        ]

        populated_snaps = [b for b in snap_buckets if b["has_data"]]
        q_totals = [int(b["queue_total"]) for b in populated_snaps]
        q_peaks = [int(b["queue_peak"]) for b in populated_snaps if b["queue_peak"] is not None]
        queue_stats = {
            "current": int(live["queue_total"]),
            "peak": max(q_peaks) if q_peaks else int(live["queue_total"]),
            "avg": round(sum(q_totals) / len(q_totals), 1) if q_totals else 0.0,
            "delta": (q_totals[-1] - q_totals[0]) if len(q_totals) >= 2 else None,
            "samples": snapshot_count,
        }

        for b in snap_buckets:
            b.pop("end_ts", None)
        for b in activity_buckets:
            b.pop("end_ts", None)

        return {
            "now": now,
            "days": days,
            "timezone": str(tz),
            "snapshot_interval_seconds": METRICS_SNAPSHOT_INTERVAL,
            "snapshot_count": snapshot_count,
            "budget_limit": int(self.cfg.max_prs_per_night),
            "queue_stats": queue_stats,
            "snapshots": snap_buckets,
            "activity": activity_buckets,
            "budget_days": budget_days,
            "costs": [
                {
                    "repo": str(r["repo"]),
                    "kind": str(r["kind"]),
                    "seconds": round(_safe_float(r["seconds"]), 1),
                }
                for r in cost_rows
            ],
        }


class _ProxyLookup(threading.Thread):
    """One DNS query shared by concurrent requests, with a common deadline."""

    def __init__(self, host: str, family: int):
        super().__init__(name="sadoc-proxy-dns", daemon=True)
        self.host = host
        self.family = family
        self.deadline = time.monotonic() + _PROXY_DNS_TIMEOUT
        self.expires = self.deadline + _PROXY_DNS_TTL
        self.networks: _ProxyNetworks = ()

    def run(self) -> None:
        try:
            records = socket.getaddrinfo(self.host, None, self.family, socket.SOCK_STREAM)
            addresses = {record[4][0] for record in records}
        except (OSError, ValueError):
            addresses = set()
        now = time.monotonic()
        if now < self.deadline:
            self.expires = now + _PROXY_DNS_TTL
            if len(addresses) == 1:
                self.networks = (ipaddress.ip_network(addresses.pop()),)


class _SadocHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        reader: StateReader,
        hub: ActivityHub,
        *,
        refresh_prs: Callable[[str | None, int | None], dict[str, Any]] | None = None,
        request_run: Callable[[str | None], str | None] | None = None,
        config_editor: ConfigEditor | None = None,
        auth_token: str | None = None,
        trusted_proxies: _ProxyNetworks = (),
        trusted_proxy_host: str = "",
        trust_proxy_auth: bool = False,
        allowed_hosts: frozenset[str] = frozenset(),
    ):
        if ":" in server_address[0]:
            self.address_family = socket.AF_INET6
        self.reader = reader
        self.hub = hub
        self.refresh_prs = refresh_prs
        self.request_run = request_run
        self.config_editor = config_editor
        self.chats = EditorChats(reader.db_path)
        self.run_editor = RunEditor(reader.db_path, reader.cfg)
        self.auth_token = auth_token or ""
        self.trusted_proxies = trusted_proxies
        self.trusted_proxy_host = trusted_proxy_host
        self._proxy_lock = threading.Lock()
        self._proxy_lookup: _ProxyLookup | None = None
        self.proxy_auth_required = trust_proxy_auth and bool(trusted_proxy_host or trusted_proxies)
        self.allowed_hosts = allowed_hosts
        self.allow_job_actions = bool(
            auth_token or trust_proxy_auth or is_loopback_host(server_address[0])
        )
        self._auth_lock = threading.Lock()
        self._auth_failures: dict[str, deque[float]] = {}
        super().__init__(server_address, _Handler)

    def proxy_networks(self) -> _ProxyNetworks:
        if not self.trusted_proxy_host:
            return self.trusted_proxies
        # getaddrinfo cannot be cancelled. Keep at most one query in flight,
        # even after timeout, and never fall back to a previously trusted IP.
        with self._proxy_lock:
            lookup = self._proxy_lookup
            if lookup is None or (not lookup.is_alive() and time.monotonic() >= lookup.expires):
                lookup = _ProxyLookup(self.trusted_proxy_host, self.address_family)
                lookup.start()
                self._proxy_lookup = lookup
        lookup.join(timeout=max(0, lookup.deadline - time.monotonic()))
        return () if lookup.is_alive() else lookup.networks

    def auth_rate_limited(self, client_ip: str) -> bool:
        now = time.monotonic()
        cutoff = now - _AUTH_RATE_WINDOW
        with self._auth_lock:
            hits = self._auth_failures.get(client_ip)
            if not hits:
                return False
            while hits and hits[0] < cutoff:
                hits.popleft()
            if not hits:
                self._auth_failures.pop(client_ip, None)
                return False
            return len(hits) >= _AUTH_RATE_LIMIT

    def record_auth_failure(self, client_ip: str) -> None:
        now = time.monotonic()
        cutoff = now - _AUTH_RATE_WINDOW
        with self._auth_lock:
            if (
                client_ip not in self._auth_failures
                and len(self._auth_failures) >= _AUTH_RATE_MAX_CLIENTS
            ):
                oldest = next(iter(self._auth_failures))
                self._auth_failures.pop(oldest, None)
            hits = self._auth_failures.setdefault(client_ip, deque())
            while hits and hits[0] < cutoff:
                hits.popleft()
            hits.append(now)

    def clear_auth_failures(self, client_ip: str) -> None:
        with self._auth_lock:
            self._auth_failures.pop(client_ip, None)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _SadocHTTPServer
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep sadoc serve's stdout/stderr focused on dependency maintenance logs.
        return

    def _host_allowed(self) -> bool:
        host = _extract_host(self.headers.get("Host"))
        bind = _extract_host(str(self.server.server_address[0]))
        if not host:
            return self.request_version != "HTTP/1.1" and bind in _LOOPBACK_HOSTS
        if bind in ("0.0.0.0", "::"):
            host_ok = (
                host in _LOOPBACK_HOSTS or _is_ip_literal(host) or host in self.server.allowed_hosts
            )
        else:
            host_ok = host in _LOOPBACK_HOSTS or host == bind or host in self.server.allowed_hosts
        if not host_ok:
            return False
        origin = self.headers.get("Origin")
        if origin:
            origin_host = _extract_host(urlparse(origin).netloc)
            if origin_host and origin_host != host:
                return False
        return True

    def _authorized(self, proxies: _ProxyNetworks | None = None) -> bool:
        expected = self.server.auth_token
        if not expected:
            if self.server.proxy_auth_required:
                if proxies is None:
                    proxies = self.server.proxy_networks()
                return _ip_in_networks(self.client_address[0], proxies)
            return True
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer ") and _token_matches(auth[7:].strip(), expected):
            return True
        raw_cookie = self.headers.get("Cookie")
        if raw_cookie:
            jar = SimpleCookie()
            try:
                jar.load(raw_cookie)
            except Exception:  # noqa: BLE001
                return False
            morsel = jar.get(_AUTH_COOKIE)
            if morsel is not None and _token_matches(morsel.value, _session_cookie_value(expected)):
                return True
        return False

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
        if self.close_connection:
            self.send_header("Connection", "close")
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
        if sub is None:
            self._send_json(
                {"error": "too many concurrent event streams"},
                status=HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return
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
            pi_snap = self.server.reader.live_pi_snapshot()
            if pi_snap["has_data"]:
                self._write_sse(
                    "pi",
                    {
                        "action": "snapshot",
                        "seq": pi_snap["seq"],
                        "instance_id": pi_snap.get("instance_id"),
                        "state": pi_snap,
                    },
                )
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
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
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
        if not self._host_allowed():
            self._send_json(
                {"error": "forbidden"}, status=HTTPStatus.FORBIDDEN, head_only=head_only
            )
            return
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
            body = file_path.read_bytes()
            if path in ("/", "/index.html"):
                mode = "disabled"
                if self.server.reader.live_previews:
                    mode = "token" if self.server.auth_token else "unsafe"
                body = body.replace(b"{{live_mode}}", mode.encode("ascii"))
                body = body.replace(
                    b"{{job_actions}}", b"enabled" if self.server.allow_job_actions else b"disabled"
                )
            self._send_bytes(body, content_type, cache_control=cache, head_only=head_only)
            return

        if path == "/healthz":
            if (
                self.server.auth_token or self.server.proxy_auth_required
            ) and not self._authorized():
                self._send_json({"status": "ok"}, head_only=head_only)
                return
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

        if path.startswith("/api/") and not self._authorized():
            self._send_json(
                {"error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED, head_only=head_only
            )
            return

        reader = self.server.reader
        if not reader.live_previews and (
            path in ("/api/stream", "/api/logs", "/api/live", "/api/live/history")
            or (path.startswith("/api/attempts/") and path.endswith("/pi"))
        ):
            self._send_json(
                {"error": "Live previews are disabled."},
                status=HTTPStatus.FORBIDDEN,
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

        if path in ("/api/config/conversation", "/api/runs/conversation"):
            self._handle_config("conversation", head_only=head_only)
            return

        if path == "/api/runs":
            self._handle_config("list", repo=self._str_param(query, "repo"), head_only=head_only)
            return

        if path == "/api/config":
            self._handle_config("read", head_only=head_only)
            return

        if path == "/api/overview":
            self._send_json(reader.overview(), head_only=head_only)
            return

        if path == "/api/metrics":
            self._send_json(
                reader.metrics_history(days=self._int_param(query, "days", 14)),
                head_only=head_only,
            )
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
                    limit=self._int_param(query, "limit", 500),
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
                    days=self._int_param(query, "days", 30),
                ),
                head_only=head_only,
            )
            return

        if path.startswith("/api/attempts/") and path.endswith("/pi"):
            raw_id = path.removeprefix("/api/attempts/").removesuffix("/pi").strip("/")
            try:
                attempt_id = int(raw_id)
                if attempt_id <= 0:
                    raise ValueError
            except ValueError:
                self._send_json(
                    {"error": "invalid attempt id"},
                    status=HTTPStatus.BAD_REQUEST,
                    head_only=head_only,
                )
                return
            stream = reader.attempt_pi_stream(attempt_id)
            if stream is None:
                self._send_json(
                    {"error": "pi stream not found"},
                    status=HTTPStatus.NOT_FOUND,
                    head_only=head_only,
                )
                return
            self._send_json(stream, head_only=head_only)
            return

        if path == "/api/events":
            self._send_json(
                reader.events_list(
                    level=self._str_param(query, "level"),
                    repo=self._str_param(query, "repo"),
                    limit=self._int_param(query, "limit", 150),
                    days=self._int_param(query, "days", 30),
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

        if path == "/api/live":
            if "stream_id" in query:
                raw_sid = self._str_param(query, "stream_id")
                try:
                    stream_id = int(raw_sid)
                    if stream_id <= 0:
                        raise ValueError
                except ValueError:
                    self._send_json(
                        {"error": "invalid stream id"},
                        status=HTTPStatus.BAD_REQUEST,
                        head_only=head_only,
                    )
                    return
                stream = reader.pi_stream_by_id(stream_id)
                if stream is None:
                    self._send_json(
                        {"error": "pi stream not found"},
                        status=HTTPStatus.NOT_FOUND,
                        head_only=head_only,
                    )
                    return
                self._send_json(stream, head_only=head_only)
                return
            self._send_json(reader.live_pi_snapshot(), head_only=head_only)
            return

        if path == "/api/live/history":
            self._send_json(
                reader.pi_streams_list(
                    repo=self._str_param(query, "repo"),
                    limit=self._int_param(query, "limit", 25),
                ),
                head_only=head_only,
            )
            return

        self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND, head_only=head_only)

    def do_GET(self) -> None:
        self._dispatch(head_only=False)

    def do_HEAD(self) -> None:
        self._dispatch(head_only=True)

    def _config_access_allowed(self) -> bool:
        return is_loopback_host(str(self.server.server_address[0])) or bool(
            self.server.auth_token or self.server.proxy_auth_required
        )

    def _handle_config(self, action: str, *, repo: str = "", head_only: bool = False) -> None:
        editor = self.server.config_editor
        try:
            if editor is None and action in ("read", "chat", "save", "restart"):
                raise EditorError(HTTPStatus.NOT_FOUND, "Configuration editor unavailable.")
            if not self._config_access_allowed():
                raise EditorError(
                    HTTPStatus.FORBIDDEN,
                    "Remote configuration access requires a UI token or a configured trusted proxy.",
                )
            if action in ("conversation", "send_turn"):
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if parsed.path.startswith("/api/config/"):
                    if editor is None:
                        raise EditorError(HTTPStatus.NOT_FOUND, "Configuration editor unavailable.")
                    scope = "config"
                else:
                    scope = run_chat_scope(
                        self._str_param(query, "id"), self._str_param(query, "repo")
                    )
                    editor = self.server.run_editor
            if action == "conversation":
                result = self.server.chats.read(
                    scope, self._str_param(query, "known"), self._int_param(query, "before", 0)
                )
            elif action == "list":
                result = self.server.run_editor.handle("list", {"repo": repo})
            elif action == "read":
                result = editor.read()
            else:
                if self.headers.get("X-Sadoc-Action") != "config":
                    raise EditorError(HTTPStatus.FORBIDDEN, "forbidden")
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= MAX_REQUEST_BYTES:
                        raise ValueError
                    body = json.loads(self.rfile.read(length))
                    if not isinstance(body, dict):
                        raise ValueError
                except (ValueError, RecursionError):
                    raise EditorError(
                        HTTPStatus.BAD_REQUEST, "Invalid configuration request."
                    ) from None
                if action == "send_turn":
                    result = self.server.chats.submit(scope, editor, body)
                elif action == "save":
                    result = editor.save(body)
                elif action == "restart":
                    editor.prepare_restart(body)
                elif action == "chat":
                    result = editor.chat(body)
                else:
                    result = self.server.run_editor.handle(action, body)
        except EditorError as exc:
            error = {"error": str(exc)}
            if exc.location is not None:
                error["location"] = exc.location
            self._send_json(error, status=exc.status, head_only=head_only)
        except sqlite3.Error:
            self._send_json(
                {"error": "Run settings unavailable."},
                status=HTTPStatus.SERVICE_UNAVAILABLE,
                head_only=head_only,
            )
        except OSError:
            message = "Could not read the configuration file."
            if action == "save":
                message = "Could not write the configuration file. Check its permissions and mount."
            self._send_json(
                {"error": message}, status=HTTPStatus.SERVICE_UNAVAILABLE, head_only=head_only
            )
        else:
            if action == "restart":
                try:
                    self._send_json({"restart_pending": True}, status=HTTPStatus.ACCEPTED)
                finally:
                    editor.request_restart()
            else:
                self._send_json(result, head_only=head_only)

    def _limiter_key(self, proxies: _ProxyNetworks) -> str:
        peer = self.client_address[0] if self.client_address else "unknown"
        if not proxies or not _ip_in_networks(peer, proxies):
            return peer
        forwarded = self.headers.get("X-Forwarded-For") or ""
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        # Walk right-to-left skipping trusted proxy hops so spoofed leading entries are ignored.
        for hop in reversed(hops):
            if _is_ip_literal(hop) and not _ip_in_networks(hop, proxies):
                return hop
        return peer

    def do_POST(self) -> None:
        if not self._host_allowed():
            self.close_connection = True
            self._send_json({"error": "forbidden"}, status=HTTPStatus.FORBIDDEN)
            return
        parsed = urlparse(self.path)
        path = parsed.path
        config_action = {
            "/api/config/conversation": "send_turn",
            "/api/runs/conversation": "send_turn",
            "/api/config/save": "save",
            "/api/config/restart": "restart",
            "/api/config/chat": "chat",
            "/api/runs/draft": "draft",
            "/api/runs/chat": "run_chat",
            "/api/runs/template": "template",
            "/api/runs/override": "override",
        }.get(path)
        if path not in ("/api/auth", "/api/run", "/api/prs/refresh") and config_action is None:
            self.close_connection = True
            self._send_json({"error": "method not allowed"}, status=HTTPStatus.METHOD_NOT_ALLOWED)
            return
        expected = self.server.auth_token
        if path == "/api/auth" and not expected:
            self.close_connection = True
            if not self._authorized():
                self._send_json({"error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
                return
            self._send_json({"authenticated": True})
            return
        proxies = self.server.proxy_networks()
        client_ip = self._limiter_key(proxies)
        if self.server.auth_rate_limited(client_ip):
            self.close_connection = True
            body = b'{"error":"too many failed attempts"}'
            self.send_response(HTTPStatus.TOO_MANY_REQUESTS)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Retry-After", str(int(_AUTH_RATE_WINDOW)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)
            return
        if path in ("/api/run", "/api/prs/refresh") or config_action is not None:
            self.close_connection = True
            if not self._authorized(proxies):
                self.server.record_auth_failure(client_ip)
                self._send_json({"error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
                return
            self.server.clear_auth_failures(client_ip)
            if path in ("/api/run", "/api/prs/refresh") and not self.server.allow_job_actions:
                self._send_json(
                    {"error": "Remote job controls require authentication."},
                    status=HTTPStatus.FORBIDDEN,
                )
                return
            if path == "/api/prs/refresh":
                if self.headers.get("X-Sadoc-Action") != "refresh":
                    self._send_json({"error": "forbidden"}, status=HTTPStatus.FORBIDDEN)
                    return
                if self.server.refresh_prs is None:
                    self._send_json(
                        {"error": "refresh unavailable"}, status=HTTPStatus.SERVICE_UNAVAILABLE
                    )
                    return
                try:
                    repo, number = None, None
                    if parsed.query:
                        query = parse_qs(parsed.query, strict_parsing=True)
                        repo = query["repo"][0]
                        number = int(query["number"][0])
                        if not 0 < number < 2**63:
                            raise ValueError
                except (KeyError, ValueError):
                    self._send_json(
                        {"error": "invalid pull request"}, status=HTTPStatus.BAD_REQUEST
                    )
                    return
                try:
                    result = self.server.refresh_prs(repo, number)
                except KeyError:
                    self._send_json(
                        {"error": "pull request not found"}, status=HTTPStatus.NOT_FOUND
                    )
                    return
                except sqlite3.Error:
                    self._send_json(
                        {"error": "database unavailable"}, status=HTTPStatus.SERVICE_UNAVAILABLE
                    )
                    return
                except Exception:
                    logging.getLogger(__name__).exception("Pull request refresh failed")
                    self._send_json(
                        {"error": "refresh failed"}, status=HTTPStatus.INTERNAL_SERVER_ERROR
                    )
                    return
                self._send_json(result)
                return
            if config_action is not None:
                self._handle_config(config_action)
                return
            # A browser cannot send this header cross-origin without a CORS preflight.
            if self.headers.get("X-Sadoc-Action") != "run":
                self._send_json({"error": "forbidden"}, status=HTTPStatus.FORBIDDEN)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= _MAX_AUTH_BODY:
                    raise ValueError
                data = json.loads(self.rfile.read(length))
                action = data["action"]
                job_key = data.get("key")
                if action == "next" and job_key is None:
                    pass
                elif action != "job" or not isinstance(job_key, str) or not job_key:
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                self._send_json({"error": "invalid run request"}, status=HTTPStatus.BAD_REQUEST)
                return
            if self.server.request_run is None:
                self._send_json(
                    {"error": "worker unavailable"}, status=HTTPStatus.SERVICE_UNAVAILABLE
                )
                return
            try:
                key = self.server.request_run(job_key)
            except sqlite3.Error:
                self._send_json(
                    {"error": "queue unavailable"}, status=HTTPStatus.SERVICE_UNAVAILABLE
                )
                return
            if key is None:
                self._send_json(
                    {"error": "No eligible job is waiting."}, status=HTTPStatus.CONFLICT
                )
            else:
                self._send_json({"queued": key}, status=HTTPStatus.ACCEPTED)
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self.close_connection = True
            self._send_json({"error": "invalid content length"}, status=HTTPStatus.BAD_REQUEST)
            return
        if not 0 < length <= _MAX_AUTH_BODY:
            self.close_connection = True
            self._send_json({"error": "invalid payload size"}, status=HTTPStatus.BAD_REQUEST)
            return
        raw = self.rfile.read(length)
        payload = _parse_json(raw.decode("utf-8", errors="replace"), {})
        candidate = payload.get("token") if isinstance(payload, dict) else ""
        if not isinstance(candidate, str) or not _token_matches(candidate, expected):
            self.server.record_auth_failure(client_ip)
            self._send_json({"error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
            return
        self.server.clear_auth_failures(client_ip)
        body = b'{"authenticated":true}'
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Set-Cookie",
            f"{_AUTH_COOKIE}={_session_cookie_value(expected)}; Path=/; Max-Age=86400; "
            "HttpOnly; Secure; SameSite=Strict",
        )
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)


class UIServer:
    """Background HTTP server bound to ``cfg.service.ui_host:ui_port``."""

    def __init__(
        self,
        cfg: Config,
        db_path: Path,
        hub: ActivityHub,
        *,
        refresh_prs: Callable[[str | None, int | None], dict[str, Any]] | None = None,
        request_run: Callable[[str | None], str | None] | None = None,
        config_path: Path | None = None,
        request_restart: Callable[[], None] | None = None,
        auth_token: str | None = None,
        trusted_proxies: str | None = None,
        trust_proxy_auth: bool | None = None,
        allowed_hosts: str | None = None,
    ):
        self.cfg = cfg
        self.db_path = Path(db_path)
        self.hub = hub
        token = os.environ.get(UI_TOKEN_ENV, "") if auth_token is None else auth_token
        self.refresh_prs = refresh_prs
        self.request_run = request_run
        self.config_editor = (
            ConfigEditor(config_path, cfg, request_restart=request_restart)
            if config_path is not None
            else None
        )
        self.auth_token = token.strip()
        if trust_proxy_auth is None:
            raw_trust = os.environ.get(UI_TRUST_PROXY_AUTH_ENV, "").strip().lower()
            self.trust_proxy_auth = raw_trust in _TRUTHY_ENV_VALUES
        else:
            self.trust_proxy_auth = bool(trust_proxy_auth)
        raw_proxies = (
            os.environ.get(UI_TRUSTED_PROXIES_ENV, "")
            if trusted_proxies is None
            else trusted_proxies
        )
        self.trusted_proxies = _parse_trusted_proxies(raw_proxies)
        self.trusted_proxy_host = os.environ.get(UI_TRUSTED_PROXY_HOST_ENV, "").strip()
        raw_allowed_hosts = (
            os.environ.get(UI_ALLOWED_HOSTS_ENV, "") if allowed_hosts is None else allowed_hosts
        )
        self.allowed_hosts = _parse_allowed_hosts(raw_allowed_hosts)
        unsafe_live = os.environ.get(UI_UNSAFE_LIVE_ENV, "").strip().lower() in _TRUTHY_ENV_VALUES
        self.reader = StateReader(
            self.db_path, cfg, hub, live_previews=bool(self.auth_token) or unsafe_live
        )
        self._httpd: _SadocHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> str:
        host = self.cfg.service.ui_host
        port = self.cfg.service.ui_port
        self._httpd = _SadocHTTPServer(
            (host, port),
            self.reader,
            self.hub,
            request_run=self.request_run,
            refresh_prs=self.refresh_prs,
            config_editor=self.config_editor,
            auth_token=self.auth_token,
            trusted_proxies=self.trusted_proxies,
            trusted_proxy_host=self.trusted_proxy_host,
            trust_proxy_auth=self.trust_proxy_auth,
            allowed_hosts=self.allowed_hosts,
        )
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
