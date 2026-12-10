"""Live state tracker for streaming ``pi`` RPC/prompt activity into the web UI.

Uses the Python standard library only. Consumes normalized events emitted by
``PiSession`` (via ``Worker``) and maintains bounded, ANSI-stripped state plus
incremental actions for ``ActivityHub`` SSE fan-out.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from typing import Any

from . import sanitize

PI_MAX_ITEMS = 80
PI_MAX_TEXT_CHARS = 24_000
PI_MAX_OUTPUT_CHARS = 4_000

_OMITTED_ARG_KEYS = frozenset({"content", "oldText", "newText", "edits"})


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
        if key in _OMITTED_ARG_KEYS:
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
    ) -> dict[str, Any]:
        return {
            "active": False,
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
            "items": [],
        }

    def has_data(self) -> bool:
        s = self._state
        return bool(s["items"] or s["active"] or s["model"] or s["stage"] or s["turn"])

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
    ) -> bool:
        had_data = self.has_data()
        self._open_blocks.clear()
        self._seen_blocks.clear()
        self._active_tools.clear()
        self._original_commands.clear()
        self._state = self._empty_state(job_key=job_key, repo=repo, kind=kind)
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
        self._state["updated_at"] = now
        handler = self._handlers.get(etype)
        if handler is None:
            return [], None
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
