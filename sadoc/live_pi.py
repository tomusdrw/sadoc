"""Live state tracker for streaming ``pi`` RPC/prompt activity into the web UI.

Uses the Python standard library only. Consumes normalized events emitted by
``PiSession`` (via ``Worker``) and maintains bounded, ANSI-stripped state plus
incremental actions for ``ActivityHub`` SSE fan-out.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from . import sanitize
from .piworker import SECRET_PATTERNS

PI_MAX_ITEMS = 80
PI_MAX_TEXT_CHARS = 24_000
PI_MAX_OUTPUT_CHARS = 4_000
PI_PERSIST_MAX_BYTES = 160_000
PI_STREAM_MAX_ROWS = 200

_OMITTED_ARG_KEYS = frozenset(
    {
        "content",
        "oldtext",
        "newtext",
        "edits",
        "api_key",
        "apikey",
        "base_url",
        "baseurl",
        "token",
        "password",
        "secret",
        "authorization",
        "prompt",
        "message",
    }
)


def _strip(val: Any) -> str:
    return sanitize.strip_terminal_sequences(str(val or ""))


def summarize_tool_call(tool_name: str, args: Any, display_command: str = "") -> str:
    """Return a concise, ANSI-stripped summary of a tool call without large payloads."""
    tool = _strip(tool_name).strip().lower()
    clean_display = _strip(display_command).strip()
    if tool in ("bash", "shell", "rpc_bash"):
        cmd = clean_display or (
            _strip(args.get("command", "")).strip() if isinstance(args, Mapping) else ""
        )
        return cmd[:500]
    if not isinstance(args, Mapping):
        return clean_display[:240]
    if tool == "read":
        path = _strip(args.get("path", "")).strip()
        offset = args.get("offset")
        limit = args.get("limit")
        parts = [
            p
            for p in (
                f"offset={offset}" if offset is not None else "",
                f"limit={limit}" if limit is not None else "",
            )
            if p
        ]
        summary = f"{path} ({' '.join(parts)})" if parts else path
        return summary[:240]
    if tool in ("edit", "write"):
        return _strip(args.get("path", "")).strip()[:240]
    if tool == "grep":
        pattern = _strip(args.get("pattern", "")).strip()
        path = _strip(args.get("path", "")).strip()
        glob = _strip(args.get("glob", "")).strip()
        parts = [
            repr(pattern) if pattern else "",
            f"in {path}" if path else "",
            f"({glob})" if glob else "",
        ]
        return " ".join(p for p in parts if p)[:240]
    if tool in ("find", "ls"):
        pattern = _strip(args.get("pattern", "")).strip()
        path = _strip(args.get("path", "")).strip()
        return " ".join(p for p in (pattern, path) if p)[:240]
    parts: list[str] = []
    for key, value in args.items():
        if str(key).lower() in _OMITTED_ARG_KEYS:
            continue
        if isinstance(value, (str, int, float, bool)):
            parts.append(f"{key}={_strip(value).strip()[:80]}")
    return ", ".join(parts)[:240]


def extract_tool_output(raw: Any) -> str:
    """Extract and sanitize the bounded output tail from a tool result payload."""
    text = ""
    if isinstance(raw, str):
        text = raw
    elif isinstance(raw, Mapping):
        if isinstance(raw.get("output"), str):
            text = raw["output"]
        elif isinstance(raw.get("structuredContent"), str):
            text = raw["structuredContent"]
        elif isinstance(raw.get("structuredContent"), Mapping):
            text = str(raw["structuredContent"].get("output", ""))
        elif isinstance(raw.get("content"), str):
            text = raw["content"]
        elif isinstance(raw.get("content"), list):
            text = "".join(
                str(block.get("text", ""))
                for block in raw["content"]
                if isinstance(block, Mapping) and block.get("type") == "text"
            )
    return sanitize.strip_terminal_sequences(text)[-PI_MAX_OUTPUT_CHARS:]


def clean_usage(raw: Any) -> dict[str, int]:
    """Keep only finite integer token-usage counters from provider messages."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, int] = {}
    for key in ("input", "output", "cacheRead", "cacheWrite", "totalTokens"):
        val = raw.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            out[key] = int(val)
    return out


def append_bounded(current: str, delta: str, limit: int) -> tuple[str, bool]:
    """Append ``delta`` while keeping at most the trailing ``limit`` characters."""
    combined = current + delta
    if len(combined) > limit:
        return combined[-limit:], True
    return combined, False


def _clean_persisted_text(
    val: Any, *, secret_names: set[str], extra_values: tuple[str, ...]
) -> str:
    stripped = sanitize.strip_terminal_sequences(str(val or ""))
    return sanitize.redact_secrets(stripped, secret_names=secret_names, extra_values=extra_values)


def _opt_finite_float(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        return float(val)
    return None


def _opt_positive_int(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool) and val > 0:
        return int(val)
    return None


def _nonneg_int(val: Any) -> int:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        return max(0, int(val))
    return 0


def _normalize_items(
    raw_items: Any, *, secret_names: set[str], extra_values: tuple[str, ...]
) -> list[dict[str, Any]]:
    if not isinstance(raw_items, list):
        return []
    out: list[dict[str, Any]] = []
    next_fallback_id = 0
    for raw_item in raw_items[-PI_MAX_ITEMS:]:
        if not isinstance(raw_item, Mapping):
            continue
        kind = _clean_persisted_text(
            raw_item.get("kind"), secret_names=secret_names, extra_values=extra_values
        ).strip()
        if kind not in ("thinking", "text", "tool", "status", "error"):
            continue
        raw_id = _opt_positive_int(raw_item.get("id"))
        if raw_id is not None:
            next_fallback_id = max(next_fallback_id, raw_id)
            item_id = raw_id
        else:
            next_fallback_id += 1
            item_id = next_fallback_id
        ts = _opt_finite_float(raw_item.get("ts"))
        turn = _nonneg_int(raw_item.get("turn"))
        stage = _clean_persisted_text(
            raw_item.get("stage"), secret_names=secret_names, extra_values=extra_values
        ).strip()[:80]
        if kind in ("thinking", "text"):
            text = _clean_persisted_text(
                raw_item.get("text"), secret_names=secret_names, extra_values=extra_values
            )
            trunc = bool(raw_item.get("truncated"))
            if len(text) > PI_MAX_TEXT_CHARS:
                text = text[-PI_MAX_TEXT_CHARS:]
                trunc = True
            out.append(
                {
                    "id": item_id,
                    "kind": kind,
                    "ts": ts,
                    "turn": turn,
                    "stage": stage,
                    "text": text,
                    "truncated": trunc,
                    "streaming": bool(raw_item.get("streaming")),
                }
            )
        elif kind == "tool":
            tool = (
                _clean_persisted_text(
                    raw_item.get("tool") or "tool",
                    secret_names=secret_names,
                    extra_values=extra_values,
                ).strip()[:120]
                or "tool"
            )
            summary = _clean_persisted_text(
                raw_item.get("summary"), secret_names=secret_names, extra_values=extra_values
            ).strip()[:500]
            output = _clean_persisted_text(
                raw_item.get("output"), secret_names=secret_names, extra_values=extra_values
            )
            trunc = bool(raw_item.get("truncated"))
            if len(output) > PI_MAX_OUTPUT_CHARS:
                output = output[-PI_MAX_OUTPUT_CHARS:]
                trunc = True
            entry: dict[str, Any] = {
                "id": item_id,
                "kind": "tool",
                "ts": ts,
                "started_at": _opt_finite_float(raw_item.get("started_at")),
                "turn": turn,
                "stage": stage,
                "tool_call_id": _clean_persisted_text(
                    raw_item.get("tool_call_id"),
                    secret_names=secret_names,
                    extra_values=extra_values,
                ).strip()[:120],
                "tool": tool,
                "summary": summary,
                "output": output,
                "is_error": bool(raw_item.get("is_error")),
                "duration_s": _opt_finite_float(raw_item.get("duration_s")),
                "rpc": bool(raw_item.get("rpc")),
                "streaming": bool(raw_item.get("streaming")),
            }
            if trunc:
                entry["truncated"] = True
            out.append(entry)
        else:
            text = _clean_persisted_text(
                raw_item.get("text"), secret_names=secret_names, extra_values=extra_values
            )[:1000]
            out.append(
                {
                    "id": item_id,
                    "kind": kind,
                    "ts": ts,
                    "turn": turn,
                    "stage": stage,
                    "text": text,
                }
            )
    return out


def build_persisted_record(
    state: Mapping[str, Any],
    *,
    secret_names: Iterable[str] = (),
    extra_redact: Iterable[str] = (),
    max_bytes: int = PI_PERSIST_MAX_BYTES,
) -> dict[str, Any]:
    """Build a secret-scrubbed, strictly bounded SQLite record from LivePiTracker state."""
    all_secrets = set(SECRET_PATTERNS) | set(secret_names)
    extra_vals = tuple(str(v) for v in extra_redact if isinstance(v, str) and v)

    def opt_text(key: str, limit: int) -> str | None:
        raw = state.get(key)
        if raw is None:
            return None
        cleaned = _clean_persisted_text(raw, secret_names=all_secrets, extra_values=extra_vals)
        cleaned = cleaned.strip()[:limit]
        return cleaned if cleaned else None

    def req_text(key: str, limit: int, default: str = "") -> str:
        raw = state.get(key)
        if raw is None:
            return default
        cleaned = _clean_persisted_text(raw, secret_names=all_secrets, extra_values=extra_vals)
        cleaned = cleaned.strip()[:limit]
        return cleaned if cleaned else default

    attempt_id = _opt_positive_int(state.get("attempt_id"))
    job_key = opt_text("job_key", 240)
    repo = opt_text("repo", 200)
    kind = opt_text("kind", 60)
    stage = req_text("stage", 80, "")
    model = req_text("model", 160, "")
    mode = req_text("mode", 40, "")
    status = req_text("status", 40, "idle")
    status_detail = req_text("status_detail", 200, "")
    job_status = opt_text("job_status", 40)
    turn = _nonneg_int(state.get("turn"))
    active = bool(state.get("active"))
    interrupted = bool(state.get("interrupted"))
    started_at = _opt_finite_float(state.get("started_at"))
    updated_at = _opt_finite_float(state.get("updated_at"))
    finished_at = _opt_finite_float(state.get("finished_at"))
    usage = clean_usage(state.get("usage"))
    items = _normalize_items(state.get("items"), secret_names=all_secrets, extra_values=extra_vals)

    payload_obj: dict[str, Any] = {
        "v": 1,
        "attempt_id": attempt_id,
        "job_key": job_key,
        "repo": repo,
        "kind": kind,
        "stage": stage,
        "model": model,
        "mode": mode,
        "status": status,
        "status_detail": status_detail,
        "job_status": job_status,
        "turn": turn,
        "active": active,
        "interrupted": interrupted,
        "started_at": started_at,
        "updated_at": updated_at,
        "finished_at": finished_at,
        "usage": usage,
        "dropped_items": 0,
        "items": items,
    }

    def _encode(obj: Mapping[str, Any]) -> str:
        return json.dumps(obj, allow_nan=False, separators=(",", ":"))

    ceiling = max(256, int(max_bytes))
    payload_json = _encode(payload_obj)
    while len(payload_json.encode("utf-8")) > ceiling:
        if len(items) > 1:
            items.pop(0)
            payload_obj["dropped_items"] += 1
        elif len(items) == 1:
            only = items[0]
            trimmed = False
            for field in ("text", "output", "summary"):
                val = only.get(field)
                if isinstance(val, str) and len(val) > 32:
                    keep = max(16, len(val) // 2)
                    only[field] = val[-keep:]
                    if field in ("text", "output"):
                        only["truncated"] = True
                    trimmed = True
                    break
            if not trimmed:
                items.pop(0)
                payload_obj["dropped_items"] += 1
        else:
            if len(payload_obj["status_detail"]) > 16:
                payload_obj["status_detail"] = payload_obj["status_detail"][
                    : len(payload_obj["status_detail"]) // 2
                ]
            else:
                break
        payload_json = _encode(payload_obj)

    usage_json = json.dumps(usage, allow_nan=False, separators=(",", ":")) if usage else "{}"
    return {
        "attempt_id": attempt_id,
        "job_key": job_key,
        "repo": repo,
        "kind": kind,
        "stage": stage,
        "model": model,
        "mode": mode,
        "status": status,
        "status_detail": payload_obj["status_detail"],
        "job_status": job_status,
        "turn": turn,
        "active": int(active),
        "interrupted": int(interrupted),
        "started_at": started_at,
        "updated_at": updated_at,
        "finished_at": finished_at,
        "usage_json": usage_json,
        "items_count": len(items),
        "payload_json": payload_json,
    }


def deserialize_persisted_stream(
    row: Any,
    *,
    mark_interrupted_if_active: bool = False,
    secret_names: Iterable[str] = (),
    extra_redact: Iterable[str] = (),
    restored: bool = True,
    seq: int = 0,
    now: float | None = None,
) -> dict[str, Any]:
    """Rehydrate a normalized, redacted Live Wire snapshot from a SQLite row or snapshot dict."""
    if hasattr(row, "keys") and not isinstance(row, Mapping):
        raw_row: dict[str, Any] = dict(row)
    elif isinstance(row, Mapping):
        raw_row = dict(row)
    else:
        raw_row = {}

    payload_data: dict[str, Any] = {}
    raw_payload = raw_row.get("payload")
    if isinstance(raw_payload, str) and raw_payload.strip():
        try:
            parsed = json.loads(raw_payload)
            if isinstance(parsed, Mapping):
                payload_data = dict(parsed)
        except (TypeError, ValueError):
            payload_data = {}
    elif isinstance(raw_payload, Mapping):
        payload_data = dict(raw_payload)

    merged: dict[str, Any] = {**payload_data}
    for key in (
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
    ):
        if key in raw_row and raw_row[key] is not None:
            merged[key] = raw_row[key]

    if "usage" in raw_row and raw_row["usage"] is not None:
        raw_usage = raw_row["usage"]
        if isinstance(raw_usage, str):
            try:
                parsed_usage = json.loads(raw_usage)
                if isinstance(parsed_usage, Mapping):
                    merged["usage"] = parsed_usage
            except (TypeError, ValueError):
                pass
        elif isinstance(raw_usage, Mapping):
            merged["usage"] = raw_usage

    all_secrets = set(SECRET_PATTERNS) | set(secret_names)
    extra_vals = tuple(str(v) for v in extra_redact if isinstance(v, str) and v)

    def opt_text(key: str, limit: int) -> str | None:
        val = merged.get(key)
        if val is None:
            return None
        cleaned = _clean_persisted_text(
            val, secret_names=all_secrets, extra_values=extra_vals
        ).strip()[:limit]
        return cleaned if cleaned else None

    def req_text(key: str, limit: int, default: str = "") -> str:
        val = merged.get(key)
        if val is None:
            return default
        cleaned = _clean_persisted_text(
            val, secret_names=all_secrets, extra_values=extra_vals
        ).strip()[:limit]
        return cleaned if cleaned else default

    stream_id = _opt_positive_int(raw_row.get("id")) or _opt_positive_int(raw_row.get("stream_id"))
    attempt_id = _opt_positive_int(merged.get("attempt_id"))
    job_key = opt_text("job_key", 240)
    repo = opt_text("repo", 200)
    kind = opt_text("kind", 60)
    stage = req_text("stage", 80, "")
    model = req_text("model", 160, "")
    mode = req_text("mode", 40, "")
    status = req_text("status", 40, "idle")
    status_detail = req_text("status_detail", 200, "")
    job_status = opt_text("job_status", 40)
    turn = _nonneg_int(merged.get("turn"))
    active = bool(merged.get("active"))
    interrupted = bool(merged.get("interrupted"))
    started_at = _opt_finite_float(merged.get("started_at"))
    updated_at = _opt_finite_float(merged.get("updated_at"))
    finished_at = _opt_finite_float(merged.get("finished_at"))
    usage = clean_usage(merged.get("usage"))
    items = _normalize_items(merged.get("items"), secret_names=all_secrets, extra_values=extra_vals)

    ts = time.time() if now is None else now
    has_streaming_items = any(bool(it.get("streaming")) for it in items)
    if mark_interrupted_if_active and (active or has_streaming_items):
        active = False
        interrupted = True
        status = "interrupted"
        if job_status is None:
            job_status = "interrupted"
        if finished_at is None:
            finished_at = updated_at or ts
        for it in items:
            if it.get("streaming"):
                it["streaming"] = False
        if not status_detail:
            status_detail = "Interrupted before completion"
        elif not status_detail.lower().startswith("interrupted"):
            status_detail = f"Interrupted ({status_detail})"[:200]

    elapsed = None
    if started_at is not None:
        end_ts = finished_at if (finished_at is not None and not active) else ts
        elapsed = round(max(0.0, end_ts - started_at), 1)

    has_data = bool(items or active or model or stage or turn or interrupted)
    return {
        "has_data": has_data,
        "active": active,
        "stream_id": stream_id,
        "attempt_id": attempt_id,
        "job_key": job_key,
        "repo": repo,
        "kind": kind,
        "stage": stage,
        "model": model,
        "mode": mode,
        "status": status,
        "status_detail": status_detail,
        "turn": turn,
        "started_at": started_at,
        "updated_at": updated_at,
        "finished_at": finished_at,
        "elapsed_seconds": elapsed,
        "job_status": job_status,
        "usage": usage,
        "active_tools": [],
        "restored": bool(restored),
        "interrupted": interrupted,
        "seq": int(seq),
        "items": items,
    }


class LivePiTracker:
    """Maintains bounded live Pi session state and emits SSE delta/item actions."""

    def __init__(self) -> None:
        self._next_item_id = 0
        self._open_blocks: dict[tuple[str, int], int] = {}
        self._seen_blocks: set[tuple[str, int]] = set()
        self._active_tools: dict[str, dict[str, Any]] = {}
        self._original_commands: dict[str, str] = {}
        self._state = self._empty_state()
        self._handlers: dict[
            str,
            Callable[
                [Mapping[str, Any], float], tuple[list[tuple[str, dict[str, Any]]], str | None]
            ],
        ] = {
            "sadoc_prompt_start": self._on_prompt_start,
            "turn_start": self._on_turn_start,
            "message_update": self._on_message_update,
            "tool_execution_start": self._on_tool_start,
            "tool_execution_update": self._on_tool_update,
            "tool_execution_end": self._on_tool_end,
            "message_end": self._on_message_end,
            "compaction_start": self._on_compaction_start,
            "compaction_end": self._on_compaction_end,
            "auto_retry_start": self._on_auto_retry_start,
            "auto_retry_end": self._on_auto_retry_end,
            "summarization_retry_scheduled": self._on_summarization_retry,
            "summarization_retry_attempt_start": self._on_summarization_retry,
            "summarization_retry_finished": self._on_summarization_retry,
            "extension_error": self._on_extension_error,
            "agent_settled": self._on_agent_settled,
            "sadoc_prompt_end": self._on_prompt_end,
        }

    @staticmethod
    def _empty_state(
        *,
        job_key: str | None = None,
        repo: str | None = None,
        kind: str | None = None,
        attempt_id: int | None = None,
    ) -> dict[str, Any]:
        return {
            "active": False,
            "attempt_id": attempt_id,
            "stream_id": None,
            "job_key": job_key,
            "repo": repo,
            "kind": kind,
            "stage": "",
            "model": "",
            "mode": "",
            "status": "idle",
            "status_detail": "",
            "turn": 0,
            "started_at": None,
            "updated_at": None,
            "finished_at": None,
            "job_status": None,
            "usage": {},
            "restored": False,
            "interrupted": False,
            "items": [],
        }

    @property
    def attempt_id(self) -> int | None:
        return self._state.get("attempt_id")

    @property
    def stream_id(self) -> int | None:
        return self._state.get("stream_id")

    def is_active(self) -> bool:
        return bool(self._state.get("active"))

    def is_restored(self) -> bool:
        return bool(self._state.get("restored"))

    def set_stream_id(self, stream_id: int | None) -> None:
        self._state["stream_id"] = stream_id

    def has_data(self) -> bool:
        s = self._state
        return bool(
            s["items"] or s["active"] or s["model"] or s["stage"] or s["turn"] or s["interrupted"]
        )

    def valid_item_ids(self) -> set[int]:
        return {it["id"] for it in self._state["items"]}

    def header(self, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        s = self._state
        started = s["started_at"]
        finished = s["finished_at"]
        elapsed = None
        if started is not None:
            end_ts = finished if (finished is not None and not s["active"]) else ts
            elapsed = round(max(0.0, end_ts - started), 1)
        return {
            "has_data": self.has_data(),
            "active": s["active"],
            "attempt_id": s["attempt_id"],
            "stream_id": s["stream_id"],
            "job_key": s["job_key"],
            "repo": s["repo"],
            "kind": s["kind"],
            "stage": s["stage"],
            "model": s["model"],
            "mode": s["mode"],
            "status": s["status"],
            "status_detail": s["status_detail"],
            "turn": s["turn"],
            "started_at": started,
            "updated_at": s["updated_at"],
            "finished_at": finished,
            "elapsed_seconds": elapsed,
            "job_status": s["job_status"],
            "usage": dict(s["usage"]),
            "restored": bool(s["restored"]),
            "interrupted": bool(s["interrupted"]),
            "active_tools": [
                {
                    "id": item["id"],
                    "tool_call_id": item.get("tool_call_id", ""),
                    "tool": item.get("tool", ""),
                    "summary": item.get("summary", ""),
                    "started_at": item.get("started_at"),
                }
                for item in self._active_tools.values()
            ],
        }

    def snapshot(self, seq: int, now: float | None = None) -> dict[str, Any]:
        snap = self.header(now)
        snap["seq"] = seq
        snap["items"] = [dict(item) for item in self._state["items"]]
        return snap

    def reset(
        self,
        *,
        job_key: str | None = None,
        repo: str | None = None,
        kind: str | None = None,
        attempt_id: int | None = None,
    ) -> bool:
        had_data = self.has_data()
        self._open_blocks.clear()
        self._seen_blocks.clear()
        self._active_tools.clear()
        self._original_commands.clear()
        self._state = self._empty_state(
            job_key=job_key, repo=repo, kind=kind, attempt_id=attempt_id
        )
        return had_data

    def finish_job(self, status: str, now: float, error: str = "") -> bool:
        self.finalize_streaming_items()
        self._state["active"] = False
        self._state["job_status"] = status
        self._state["finished_at"] = now
        if error and self.has_data():
            self._state["status"] = "error"
            self._state["status_detail"] = _strip(error)[:200]
        return self.has_data()

    def mark_interrupted(self, now: float, detail: str = "") -> bool:
        self.finalize_streaming_items()
        self._state["active"] = False
        self._state["interrupted"] = True
        self._state["status"] = "interrupted"
        if self._state["job_status"] is None:
            self._state["job_status"] = "interrupted"
        self._state["finished_at"] = self._state["finished_at"] or self._state["updated_at"] or now
        clean_detail = _strip(detail).strip()
        if clean_detail:
            self._state["status_detail"] = clean_detail[:200]
        else:
            prev = _strip(self._state.get("status_detail")).strip()
            if prev and not prev.lower().startswith("interrupted"):
                self._state["status_detail"] = f"Interrupted ({prev})"[:200]
            elif not prev:
                self._state["status_detail"] = "Interrupted before completion"
        return self.has_data()

    def hydrate(
        self,
        persisted: Any,
        *,
        mark_interrupted_if_active: bool = True,
        secret_names: Iterable[str] = (),
        extra_redact: Iterable[str] = (),
    ) -> bool:
        """Load persisted SQLite stream state into this tracker."""
        self._open_blocks.clear()
        self._seen_blocks.clear()
        self._active_tools.clear()
        self._original_commands.clear()
        snap = deserialize_persisted_stream(
            persisted,
            mark_interrupted_if_active=mark_interrupted_if_active,
            secret_names=secret_names,
            extra_redact=extra_redact,
            restored=True,
        )
        self._state = {
            "active": snap["active"],
            "attempt_id": snap["attempt_id"],
            "stream_id": snap["stream_id"],
            "job_key": snap["job_key"],
            "repo": snap["repo"],
            "kind": snap["kind"],
            "stage": snap["stage"],
            "model": snap["model"],
            "mode": snap["mode"],
            "status": snap["status"],
            "status_detail": snap["status_detail"],
            "turn": snap["turn"],
            "started_at": snap["started_at"],
            "updated_at": snap["updated_at"],
            "finished_at": snap["finished_at"],
            "job_status": snap["job_status"],
            "usage": dict(snap["usage"]),
            "restored": True,
            "interrupted": snap["interrupted"],
            "items": [dict(it) for it in snap["items"]],
        }
        max_item_id = max((int(it["id"]) for it in snap["items"] if it.get("id")), default=0)
        self._next_item_id = max(self._next_item_id, max_item_id)
        return self.has_data()

    def finalize_streaming_items(self) -> list[dict[str, Any]]:
        self._open_blocks.clear()
        self._seen_blocks.clear()
        self._active_tools.clear()
        ended: list[dict[str, Any]] = []
        for item in self._state["items"]:
            if item.get("streaming"):
                item["streaming"] = False
                ended.append(dict(item))
        return ended

    def _format_step(self, detail: str) -> str | None:
        if not detail.strip():
            return None
        stage = self._state["stage"]
        prefix = f"[{stage}] " if stage else ""
        return (prefix + detail.strip().splitlines()[0])[:200]

    def _append_item(self, item: dict[str, Any]) -> dict[str, Any]:
        self._next_item_id += 1
        item["id"] = self._next_item_id
        self._state["items"].append(item)
        if len(self._state["items"]) > PI_MAX_ITEMS:
            dropped = len(self._state["items"]) - PI_MAX_ITEMS
            del self._state["items"][:dropped]
            valid_ids = self.valid_item_ids()
            for key, item_id in list(self._open_blocks.items()):
                if item_id not in valid_ids:
                    self._open_blocks.pop(key, None)
            for call_id, tool_item in list(self._active_tools.items()):
                if tool_item.get("id") not in valid_ids:
                    self._active_tools.pop(call_id, None)
        return item

    def _find_item(self, item_id: int | None) -> dict[str, Any] | None:
        if item_id is None:
            return None
        for item in reversed(self._state["items"]):
            if item["id"] == item_id:
                return item
        return None

    def _remember_command(self, tc_id: Any, args: Any) -> None:
        key = str(tc_id or "")
        if key and isinstance(args, Mapping) and "command" in args:
            if len(self._original_commands) > 100:
                self._original_commands.clear()
            self._original_commands[key] = str(args.get("command", ""))[:2000]

    def _start_text_block(self, block_kind: str, idx: int, now: float) -> dict[str, Any]:
        self._state["active"] = True
        if self._state["started_at"] is None:
            self._state["started_at"] = now
        item = self._append_item(
            {
                "kind": block_kind,
                "ts": now,
                "turn": self._state["turn"],
                "stage": self._state["stage"],
                "text": "",
                "truncated": False,
                "streaming": True,
            }
        )
        self._open_blocks[(block_kind, idx)] = item["id"]
        self._seen_blocks.add((block_kind, idx))
        self._state["status"] = "thinking" if block_kind == "thinking" else "responding"
        self._state["status_detail"] = (
            "Reasoning…" if block_kind == "thinking" else "Writing response…"
        )
        return item

    def _record_notice(
        self, kind: str, status: str | None, detail: str, now: float
    ) -> dict[str, Any]:
        if status is not None:
            self._state["status"] = status
        self._state["status_detail"] = detail[:200]
        return self._append_item(
            {
                "kind": kind,
                "ts": now,
                "turn": self._state["turn"],
                "stage": self._state["stage"],
                "text": detail,
            }
        )

    def apply_event(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        if not isinstance(event, Mapping):
            return [], None
        etype = str(event.get("type") or "")
        if not etype:
            return [], None
        stage = _strip(event.get("stage")).strip()
        if stage:
            self._state["stage"] = stage
        repo = _strip(event.get("repo")).strip()
        if repo and not self._state["repo"]:
            self._state["repo"] = repo
        raw_attempt = event.get("attempt_id")
        if isinstance(raw_attempt, int) and not isinstance(raw_attempt, bool) and raw_attempt > 0:
            self._state["attempt_id"] = raw_attempt
        self._state["updated_at"] = now
        handler = self._handlers.get(etype)
        if handler is None:
            return [], None
        self._state["restored"] = False
        self._state["interrupted"] = False
        return handler(event, now)

    def _on_prompt_start(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        self._open_blocks.clear()
        self._seen_blocks.clear()
        model = _strip(event.get("model")).strip()
        mode = _strip(event.get("mode")).strip()
        self._state["active"] = True
        self._state["finished_at"] = None
        if self._state["started_at"] is None:
            self._state["started_at"] = now
        if model:
            self._state["model"] = model
        if mode:
            self._state["mode"] = mode
        parts = [p for p in (self._state["stage"], self._state["model"]) if p]
        detail = f"Prompt started · {' · '.join(parts)}" if parts else "Prompt started"
        item = self._record_notice("status", "waiting", detail, now)
        return [("item_start", {"item": dict(item)})], self._format_step(detail)

    def _on_turn_start(
        self, _event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        self._seen_blocks.clear()
        self._state["active"] = True
        self._state["turn"] += 1
        if self._state["started_at"] is None:
            self._state["started_at"] = now
        if self._state["status"] not in ("thinking", "responding", "tool"):
            self._state["status"] = "waiting"
            self._state["status_detail"] = f"Turn {self._state['turn']} · waiting for model"
        return [("status", {})], None

    def _on_message_update(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        usage = clean_usage(event.get("usage"))
        if usage:
            self._state["usage"] = usage
        ev = event.get("assistantMessageEvent")
        if not isinstance(ev, Mapping):
            return [], None
        sub = str(ev.get("type") or "")
        raw_idx = ev.get("contentIndex")
        idx = int(raw_idx) if isinstance(raw_idx, (int, float)) else 0

        if sub in ("thinking_start", "text_start"):
            block_kind = "thinking" if sub == "thinking_start" else "text"
            item = self._start_text_block(block_kind, idx, now)
            return [("item_start", {"item": dict(item)})], self._format_step(
                self._state["status_detail"]
            )

        if sub in ("thinking_delta", "text_delta"):
            block_kind = "thinking" if sub == "thinking_delta" else "text"
            clean_delta = _strip(ev.get("delta"))
            if not clean_delta:
                return [], None
            actions: list[tuple[str, dict[str, Any]]] = []
            step_update: str | None = None
            item = self._find_item(self._open_blocks.get((block_kind, idx)))
            if item is None:
                item = self._start_text_block(block_kind, idx, now)
                actions.append(("item_start", {"item": dict(item)}))
                step_update = self._format_step(self._state["status_detail"])
            self._seen_blocks.add((block_kind, idx))
            new_text, trunc = append_bounded(item["text"], clean_delta, PI_MAX_TEXT_CHARS)
            item["text"] = new_text
            if trunc:
                item["truncated"] = True
            self._state["active"] = True
            self._state["status"] = "thinking" if block_kind == "thinking" else "responding"
            self._state["status_detail"] = (
                "Reasoning…" if block_kind == "thinking" else "Writing response…"
            )
            delta_fields: dict[str, Any] = {
                "item_id": item["id"],
                "kind": block_kind,
                "delta": clean_delta,
            }
            if item.get("truncated"):
                delta_fields["truncated"] = True
            actions.append(("item_delta", delta_fields))
            return actions, step_update

        if sub in ("thinking_end", "text_end"):
            block_kind = "thinking" if sub == "thinking_end" else "text"
            item = self._find_item(self._open_blocks.pop((block_kind, idx), None))
            self._seen_blocks.add((block_kind, idx))
            content = _strip(ev.get("content"))
            if item is not None:
                if content:
                    if len(content) > PI_MAX_TEXT_CHARS:
                        item["text"] = content[-PI_MAX_TEXT_CHARS:]
                        item["truncated"] = True
                    else:
                        item["text"] = content
                        item["truncated"] = False
                item["streaming"] = False
                return [("item_end", {"item": dict(item)})], None
            if content:
                trunc = len(content) > PI_MAX_TEXT_CHARS
                item = self._append_item(
                    {
                        "kind": block_kind,
                        "ts": now,
                        "turn": self._state["turn"],
                        "stage": self._state["stage"],
                        "text": content[-PI_MAX_TEXT_CHARS:] if trunc else content,
                        "truncated": trunc,
                        "streaming": False,
                    }
                )
                return [("item_start", {"item": dict(item)})], None
            return [], None

        if sub == "toolcall_start":
            tool_name = _strip(ev.get("toolName") or "tool")
            self._state["active"] = True
            self._state["status"] = "tool"
            self._state["status_detail"] = f"Preparing {tool_name}…"[:200]
            return [("status", {})], self._format_step(self._state["status_detail"])

        if sub == "toolcall_end":
            tc = ev.get("toolCall")
            if isinstance(tc, Mapping):
                self._remember_command(tc.get("id"), tc.get("arguments"))
            return [], None

        if sub == "error":
            err_msg = _strip(ev.get("error") or ev.get("reason") or "Provider stream error")[:1000]
            item = self._record_notice("error", "error", err_msg, now)
            return [("item_start", {"item": dict(item)})], None

        return [], None

    def _on_tool_start(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        self._state["active"] = True
        self._state["finished_at"] = None
        if self._state["started_at"] is None:
            self._state["started_at"] = now
        model = _strip(event.get("model")).strip()
        if model and not self._state["model"]:
            self._state["model"] = model
        call_id = str(event.get("toolCallId") or f"tool-{self._next_item_id + 1}")
        tool_name = _strip(event.get("toolName") or "tool")
        display_cmd = str(event.get("displayCommand") or "") or self._original_commands.pop(
            call_id, ""
        )
        summary = summarize_tool_call(tool_name, event.get("args"), display_command=display_cmd)
        item = self._append_item(
            {
                "kind": "tool",
                "ts": now,
                "started_at": now,
                "turn": self._state["turn"],
                "stage": self._state["stage"],
                "tool_call_id": call_id,
                "tool": tool_name,
                "summary": summary,
                "output": "",
                "is_error": False,
                "duration_s": None,
                "rpc": bool(event.get("rpc")),
                "streaming": True,
            }
        )
        self._active_tools[call_id] = item
        detail = f"{tool_name}: {summary[:140]}" if summary else f"Running {tool_name}"
        self._state["status"] = "tool"
        self._state["status_detail"] = detail[:200]
        return [("item_start", {"item": dict(item)})], self._format_step(detail)

    def _on_tool_update(
        self, event: Mapping[str, Any], _now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        call_id = str(event.get("toolCallId") or "")
        item = self._active_tools.get(call_id)
        if item is None:
            return [], None
        output = (
            _strip(event["output"])[-PI_MAX_OUTPUT_CHARS:]
            if "output" in event
            else extract_tool_output(event.get("partialResult"))
        )
        if output == item["output"]:
            return [], None
        item["output"] = output
        return [("item_delta", {"item_id": item["id"], "kind": "tool", "output": output})], None

    def _on_tool_end(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        call_id = str(event.get("toolCallId") or "")
        item = self._active_tools.pop(call_id, None)
        output = (
            _strip(event["output"])[-PI_MAX_OUTPUT_CHARS:]
            if "output" in event
            else extract_tool_output(event.get("result"))
        )
        duration_s = event.get("duration_s")
        if duration_s is None and isinstance(event.get("durationMs"), (int, float)):
            duration_s = round(float(event["durationMs"]) / 1000.0, 3)
        is_error = bool(event.get("isError"))
        if item is None:
            tool_name = _strip(event.get("toolName") or "tool")
            new_item = self._append_item(
                {
                    "kind": "tool",
                    "ts": now,
                    "started_at": now,
                    "turn": self._state["turn"],
                    "stage": self._state["stage"],
                    "tool_call_id": call_id,
                    "tool": tool_name,
                    "summary": "",
                    "output": output,
                    "is_error": is_error,
                    "duration_s": duration_s,
                    "rpc": bool(event.get("rpc")),
                    "streaming": False,
                }
            )
            return [("item_start", {"item": dict(new_item)})], None

        if duration_s is None and item.get("started_at"):
            duration_s = round(max(0.0, now - item["started_at"]), 3)
        if output or not item["output"]:
            item["output"] = output
        item["is_error"] = is_error
        item["duration_s"] = duration_s
        item["streaming"] = False
        if self._active_tools:
            nxt = next(iter(self._active_tools.values()))
            self._state["status"] = "tool"
            self._state["status_detail"] = (
                f"{nxt['tool']}: {nxt['summary'][:140]}"
                if nxt.get("summary")
                else f"Running {nxt['tool']}"
            )[:200]
        else:
            self._state["status"] = "waiting"
            dur_str = f" ({duration_s:.1f}s)" if isinstance(duration_s, (int, float)) else ""
            self._state["status_detail"] = f"Finished {item['tool']}{dur_str}"[:200]
        return [("item_end", {"item": dict(item)})], self._format_step(self._state["status_detail"])

    def _on_message_end(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        msg = event.get("message")
        if not isinstance(msg, Mapping) or msg.get("role") != "assistant":
            return [], None
        actions: list[tuple[str, dict[str, Any]]] = []
        usage = clean_usage(msg.get("usage"))
        if usage:
            self._state["usage"] = usage
        for block in msg.get("content") or []:
            if isinstance(block, Mapping) and block.get("type") == "toolCall":
                self._remember_command(block.get("id"), block.get("arguments"))
        for key in list(self._open_blocks):
            open_item = self._find_item(self._open_blocks.pop(key, None))
            if open_item is not None and open_item.get("streaming"):
                open_item["streaming"] = False
                actions.append(("item_end", {"item": dict(open_item)}))
        content_blocks = msg.get("content")
        if isinstance(content_blocks, list):
            for idx, block in enumerate(content_blocks):
                if not isinstance(block, Mapping):
                    continue
                btype = block.get("type")
                if btype == "thinking" and ("thinking", idx) not in self._seen_blocks:
                    clean = _strip(block.get("thinking"))
                elif btype == "text" and ("text", idx) not in self._seen_blocks:
                    clean = _strip(block.get("text"))
                else:
                    continue
                if clean.strip():
                    trunc = len(clean) > PI_MAX_TEXT_CHARS
                    item = self._append_item(
                        {
                            "kind": btype,
                            "ts": now,
                            "turn": self._state["turn"],
                            "stage": self._state["stage"],
                            "text": clean[-PI_MAX_TEXT_CHARS:] if trunc else clean,
                            "truncated": trunc,
                            "streaming": False,
                        }
                    )
                    actions.append(("item_start", {"item": dict(item)}))
        self._seen_blocks.clear()
        err_msg = _strip(msg.get("errorMessage")).strip()
        if err_msg:
            item = self._record_notice("error", "error", err_msg[:1000], now)
            actions.append(("item_start", {"item": dict(item)}))
        elif usage and not actions:
            actions.append(("status", {}))
        return actions, None

    def _on_compaction_start(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        reason = _strip(event.get("reason") or "threshold")
        detail = f"Compacting context ({reason})…"
        item = self._record_notice("status", "compacting", detail, now)
        return [("item_start", {"item": dict(item)})], self._format_step(detail)

    def _on_compaction_end(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        aborted = bool(event.get("aborted"))
        err = _strip(event.get("errorMessage")).strip()
        res = event.get("result")
        if err:
            detail, kind, status = f"Compaction failed: {err[:240]}", "error", "error"
        elif aborted:
            detail, kind, status = "Compaction aborted", "status", "waiting"
        else:
            before = res.get("tokensBefore") if isinstance(res, Mapping) else None
            after = res.get("estimatedTokensAfter") if isinstance(res, Mapping) else None
            if isinstance(before, int) and isinstance(after, int):
                detail = f"Compacted context ({before:,} → {after:,} tokens)"
            else:
                detail = "Context compacted"
            kind, status = "status", "waiting"
        item = self._record_notice(kind, status, detail, now)
        return [("item_start", {"item": dict(item)})], None

    def _on_auto_retry_start(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        attempt = event.get("attempt")
        max_attempts = event.get("maxAttempts")
        err = _strip(event.get("errorMessage"))[:200]
        detail = f"Retrying model request ({attempt}/{max_attempts})" + (f": {err}" if err else "")
        item = self._record_notice("status", "retrying", detail, now)
        return [("item_start", {"item": dict(item)})], self._format_step(detail)

    def _on_auto_retry_end(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        ok = bool(event.get("success"))
        final_err = _strip(event.get("finalError"))[:240]
        detail = (
            f"Retry succeeded (attempt {event.get('attempt')})"
            if ok
            else f"Retry failed{': ' + final_err if final_err else ''}"
        )
        item = self._record_notice(
            "status" if ok else "error", "waiting" if ok else "error", detail, now
        )
        return [("item_start", {"item": dict(item)})], None

    def _on_summarization_retry(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        etype = str(event.get("type") or "")
        if etype == "summarization_retry_scheduled":
            detail = (
                f"Summarization retry scheduled ({event.get('attempt')}/{event.get('maxAttempts')})"
            )
            status = "retrying"
        elif etype == "summarization_retry_attempt_start":
            detail = f"Retrying {event.get('source') or 'summarization'}…"
            status = "retrying"
        else:
            detail = "Summarization retry finished"
            status = "waiting"
        item = self._record_notice("status", status, detail, now)
        return [("item_start", {"item": dict(item)})], None

    def _on_extension_error(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        err = _strip(event.get("error") or "Extension error")[:400]
        detail = f"Extension error ({event.get('event') or 'hook'}): {err}"
        item = self._record_notice("error", None, detail, now)
        return [("item_start", {"item": dict(item)})], None

    def _on_agent_settled(
        self, event: Mapping[str, Any], _now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        actions: list[tuple[str, dict[str, Any]]] = [
            ("item_end", {"item": item}) for item in self.finalize_streaming_items()
        ]
        if event.get("aborted"):
            self._state["status"] = "error"
            self._state["status_detail"] = "Agent turn aborted"
        elif self._state["status"] != "error":
            self._state["status"] = "done"
            self._state["status_detail"] = "Agent settled"
        actions.append(("status", {}))
        return actions, None

    def _on_prompt_end(
        self, event: Mapping[str, Any], now: float
    ) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
        self.finalize_streaming_items()
        usage = clean_usage(event.get("usage"))
        if usage:
            self._state["usage"] = usage
        self._state["active"] = False
        self._state["finished_at"] = now
        err = _strip(event.get("error")).strip()
        if err:
            self._state["status"] = "error"
            self._state["status_detail"] = err[:200]
            last_item = self._state["items"][-1] if self._state["items"] else None
            if not (
                last_item
                and last_item.get("kind") == "error"
                and last_item.get("text") == err[:1000]
            ):
                self._append_item(
                    {
                        "kind": "error",
                        "ts": now,
                        "turn": self._state["turn"],
                        "stage": self._state["stage"],
                        "text": err[:1000],
                    }
                )
        else:
            dur = event.get("duration_s")
            dur_txt = f" ({float(dur):.1f}s)" if isinstance(dur, (int, float)) else ""
            self._state["status"] = "done"
            self._state["status_detail"] = f"Turn completed{dur_txt}"
        return [("snapshot", {})], self._format_step(self._state["status_detail"])
