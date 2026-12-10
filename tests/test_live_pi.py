from __future__ import annotations

import json
import os
import subprocess
import time
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from sadoc import sanitize
from sadoc.config import Config
from sadoc.detect import Update
from sadoc.live_pi import (
    PI_MAX_ITEMS,
    PI_MAX_OUTPUT_CHARS,
    PI_MAX_TEXT_CHARS,
    LivePiTracker,
    append_bounded,
    build_persisted_record,
    clean_usage,
    deserialize_persisted_stream,
    extract_tool_output,
    summarize_tool_call,
)
from sadoc.pipeline import Worker
from sadoc.piworker import PiModel, PiSession
from sadoc.state import State
from sadoc.ui import ActivityHub


def _make_worker(*, on_pi_event=None) -> Worker:
    cfg = SimpleNamespace(
        persona=None,
        timeouts=SimpleNamespace(
            note_generation=None,
            prompt_wall_clock=None,
            prompt_inactivity=None,
        ),
    )
    worker = Worker(cfg=cfg, gh=None, state=None)
    worker.pi_event_handler = on_pi_event
    return worker


def test_append_bounded_and_clean_usage_and_extract_output() -> None:
    text, truncated = append_bounded("abcdef", "ghij", 8)
    assert text == "cdefghij"
    assert truncated is True

    text2, truncated2 = append_bounded("ab", "cd", 8)
    assert text2 == "abcd"
    assert truncated2 is False

    usage = clean_usage(
        {"input": 12, "output": 5.0, "totalTokens": 17, "cost": 0.01, "bad": "x", "cacheRead": True}
    )
    assert usage == {"input": 12, "output": 5, "totalTokens": 17}

    assert (
        extract_tool_output(
            {"content": [{"type": "text", "text": "line1\n"}, {"type": "text", "text": "line2"}]}
        )
        == "line1\nline2"
    )
    assert extract_tool_output({"output": "ok"}) == "ok"
    assert extract_tool_output({"structuredContent": {"output": "struct-ok"}}) == "struct-ok"
    assert extract_tool_output("plain") == "plain"


def test_summarize_tool_call_all_tools_and_omits_large_fields() -> None:
    assert summarize_tool_call("bash", {"command": "ignored"}, "pytest -q") == "pytest -q"
    assert summarize_tool_call("bash", {"command": "pytest -k foo"}) == "pytest -k foo"
    assert (
        summarize_tool_call("read", {"path": "sadoc/ui.py", "offset": 10, "limit": 50})
        == "sadoc/ui.py (offset=10 limit=50)"
    )
    assert summarize_tool_call("read", {"path": "README.md"}) == "README.md"
    assert (
        summarize_tool_call(
            "edit",
            {"path": "sadoc/ui.py", "oldText": "secret1", "newText": "secret2"},
        )
        == "sadoc/ui.py"
    )
    assert (
        summarize_tool_call("write", {"path": "sadoc/new.py", "content": "print(1)"})
        == "sadoc/new.py"
    )
    assert (
        summarize_tool_call("grep", {"pattern": "LivePiTracker", "path": "sadoc"})
        == "'LivePiTracker' in sadoc"
    )
    assert summarize_tool_call("find", {"pattern": "*.py", "path": "tests"}) == "*.py tests"
    assert summarize_tool_call("ls", {"path": "sadoc/web"}) == "sadoc/web"
    unknown = summarize_tool_call(
        "custom_tool",
        {"target": "foo", "content": "big", "oldText": "a", "newText": "b"},
    )
    assert "target=foo" in unknown
    assert "big" not in unknown
    assert "oldText" not in unknown


def test_live_pi_tracker_truncation_eviction_and_message_end_backfill() -> None:
    tracker = LivePiTracker()
    tracker.apply_event(
        {"type": "sadoc_prompt_start", "stage": "bump", "repo": "o/r", "model": "qwen"},
        now=100.0,
    )
    tracker.apply_event(
        {"type": "message_start", "message": {"role": "assistant"}},
        now=101.0,
    )

    chunk = "x" * (PI_MAX_TEXT_CHARS - 10)
    tracker.apply_event(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_delta", "delta": chunk},
        },
        now=102.0,
    )
    updates, _ = tracker.apply_event(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_delta", "delta": "TAIL_MARKER_123"},
        },
        now=103.0,
    )
    assert updates[-1][0] == "item_delta"
    snap = tracker.snapshot(seq=1, now=104.0)
    thinking_items = [it for it in snap["items"] if it["kind"] == "thinking"]
    assert len(thinking_items) == 1
    assert thinking_items[0]["truncated"] is True
    assert len(thinking_items[0]["text"]) <= PI_MAX_TEXT_CHARS
    assert thinking_items[0]["text"].endswith("TAIL_MARKER_123")

    tracker.apply_event(
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "stop",
                "content": [
                    {"type": "thinking", "thinking": "already streamed"},
                    {"type": "text", "text": "Final assistant answer"},
                ],
                "usage": {"input": 100, "output": 25, "totalTokens": 125},
            },
        },
        now=105.0,
    )
    snap = tracker.snapshot(seq=2, now=106.0)
    assert [it["kind"] for it in snap["items"] if it["kind"] in ("thinking", "text")] == [
        "thinking",
        "text",
    ]
    text_items = [it for it in snap["items"] if it["kind"] == "text"]
    assert len(text_items) == 1
    assert text_items[0]["text"] == "Final assistant answer"
    assert snap["usage"] == {"input": 100, "output": 25, "totalTokens": 125}

    for i in range(PI_MAX_ITEMS + 10):
        tracker.apply_event(
            {"type": "extension_error", "error": f"warn-{i}"},
            now=200.0 + i,
        )
    snap_after = tracker.snapshot(seq=3, now=400.0)
    assert len(snap_after["items"]) == PI_MAX_ITEMS
    assert tracker.valid_item_ids() == {it["id"] for it in snap_after["items"]}
    assert 1 not in tracker.valid_item_ids()


def test_live_pi_tracker_lifecycle_compaction_retries_overlapping_tools_and_dedup_errors() -> None:
    tracker = LivePiTracker()
    tracker.apply_event(
        {"type": "sadoc_prompt_start", "stage": "fix", "repo": "o/r", "model": "qwen"},
        now=10.0,
    )
    tracker.apply_event({"type": "sadoc_prompt_end", "stage": "fix"}, now=11.0)
    assert tracker.header(now=12.0)["finished_at"] == 11.0

    tracker.apply_event(
        {
            "type": "tool_execution_start",
            "toolCallId": "t1",
            "toolName": "read",
            "args": {"path": "a.py"},
        },
        now=13.0,
    )
    assert tracker.header(now=13.5)["finished_at"] is None
    assert tracker.header(now=13.5)["status_detail"] == "read: a.py"

    tracker.apply_event(
        {
            "type": "tool_execution_start",
            "toolCallId": "t2",
            "toolName": "bash",
            "args": {"command": "pytest"},
        },
        now=14.0,
    )
    assert tracker.header(now=14.5)["status_detail"] == "bash: pytest"
    tracker.apply_event(
        {
            "type": "tool_execution_end",
            "toolCallId": "t2",
            "toolName": "bash",
            "isError": False,
            "result": "pass",
        },
        now=15.0,
    )
    assert tracker.header(now=15.5)["status_detail"] == "read: a.py"
    tracker.apply_event(
        {
            "type": "tool_execution_end",
            "toolCallId": "t1",
            "toolName": "read",
            "isError": True,
            "result": "missing",
        },
        now=16.0,
    )

    tracker.apply_event({"type": "compaction_start", "reason": "threshold"}, now=17.0)
    assert tracker.header(now=17.5)["status"] == "compacting"
    tracker.apply_event(
        {
            "type": "compaction_end",
            "result": {"tokensBefore": 12000, "estimatedTokensAfter": 3000},
            "aborted": False,
        },
        now=18.0,
    )
    tracker.apply_event({"type": "compaction_end", "aborted": True}, now=19.0)
    tracker.apply_event({"type": "compaction_end", "errorMessage": "disk full"}, now=20.0)

    tracker.apply_event(
        {
            "type": "auto_retry_start",
            "attempt": 1,
            "maxAttempts": 3,
            "delayMs": 1500,
            "errorMessage": "rate limit",
        },
        now=21.0,
    )
    assert tracker.header(now=21.5)["status"] == "retrying"
    tracker.apply_event({"type": "auto_retry_end", "success": True, "attempt": 1}, now=22.0)
    tracker.apply_event(
        {"type": "auto_retry_end", "success": False, "finalError": "timeout"},
        now=22.5,
    )
    tracker.apply_event(
        {"type": "summarization_retry_scheduled", "delayMs": 500, "attempt": 2, "maxAttempts": 3},
        now=23.0,
    )
    tracker.apply_event(
        {"type": "summarization_retry_attempt_start", "source": "history"},
        now=23.2,
    )
    tracker.apply_event(
        {"type": "summarization_retry_finished", "success": True},
        now=24.0,
    )

    tracker.apply_event(
        {
            "type": "message_end",
            "message": {"role": "assistant", "content": [], "errorMessage": "context overflow"},
        },
        now=25.0,
    )
    tracker.apply_event(
        {"type": "sadoc_prompt_end", "stage": "fix", "error": "context overflow"},
        now=26.0,
    )

    snap = tracker.snapshot(seq=4, now=27.0)
    statuses = [it["text"] for it in snap["items"] if it["kind"] == "status"]
    errors = [it["text"] for it in snap["items"] if it["kind"] == "error"]
    assert any("12,000" in s and "3,000" in s for s in statuses)
    assert any("aborted" in s.lower() for s in statuses)
    assert any("retrying" in s.lower() for s in statuses)
    assert any("retry" in s.lower() and "succeeded" in s.lower() for s in statuses)
    assert any("retrying history" in s.lower() for s in statuses)
    assert any("Summarization retry finished" in s for s in statuses)
    assert [e for e in errors if "context overflow" in e] == ["context overflow"]
    assert any("disk full" in e for e in errors)
    assert any("timeout" in e for e in errors)


def test_live_pi_tracker_evicts_active_tool_and_handles_late_update_and_end() -> None:
    tracker = LivePiTracker()
    tracker.apply_event(
        {"type": "sadoc_prompt_start", "stage": "fix", "repo": "o/r", "model": "qwen"},
        now=10.0,
    )
    tracker.apply_event(
        {
            "type": "tool_execution_start",
            "toolCallId": "evict-me",
            "toolName": "bash",
            "args": {"command": "long run"},
        },
        now=11.0,
    )
    assert "evict-me" in tracker._active_tools

    for i in range(PI_MAX_ITEMS):
        tracker.apply_event({"type": "extension_error", "error": f"note-{i}"}, now=20.0 + i)

    assert "evict-me" not in tracker._active_tools

    update_actions, _ = tracker.apply_event(
        {"type": "tool_execution_update", "toolCallId": "evict-me", "output": "partial"},
        now=200.0,
    )
    assert update_actions == []

    end_actions, _ = tracker.apply_event(
        {
            "type": "tool_execution_end",
            "toolCallId": "evict-me",
            "toolName": "bash",
            "isError": False,
            "result": "finished late",
        },
        now=201.0,
    )
    assert end_actions[0][0] == "item_start"
    snap = tracker.snapshot(seq=5, now=202.0)
    assert len(snap["items"]) == PI_MAX_ITEMS
    finished_tool = end_actions[0][1]["item"]
    assert finished_tool["streaming"] is False
    assert finished_tool["output"] == "finished late"
    assert finished_tool["id"] in tracker.valid_item_ids()


def test_activity_hub_delta_coalescing_and_close_cancels_timer() -> None:
    hub = ActivityHub(max_logs=20, max_subscribers=5)
    sub = hub.subscribe()
    assert sub is not None
    try:
        hub.record_pi_event(
            {"type": "sadoc_prompt_start", "stage": "bump", "repo": "o/r", "model": "qwen"}
        )
        # Seed a thinking block and flush once so _pi_last_delta_flush is recent.
        hub.record_pi_event(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "thinking_delta", "delta": "seed "},
            }
        )
        while not sub.empty():
            sub.get_nowait()

        # Rapid small deltas within _PI_DELTA_FLUSH_INTERVAL coalesce onto the timer.
        hub.record_pi_event(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "thinking_delta", "delta": "part1 "},
            }
        )
        hub.record_pi_event(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "thinking_delta", "delta": "part2"},
            }
        )
        assert sub.empty()
        assert hub._pi_flush_timer is not None
        evt_name, payload = sub.get(timeout=1.0)
        assert evt_name == "pi"
        assert payload["action"] == "item_delta"
        assert payload["delta"] == "part1 part2"

        # Immediately emit a >= 512 char delta, which flushes synchronously without waiting.
        big_delta = "Z" * 600
        hub.record_pi_event(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "thinking_delta", "delta": big_delta},
            }
        )
        evt_name2, payload2 = sub.get_nowait()
        assert evt_name2 == "pi"
        assert payload2["action"] == "item_delta"
        assert payload2["delta"] == big_delta

        # Schedule one more pending delta, then verify hub.close() cancels timer & clears buffer.
        hub.record_pi_event(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "thinking_delta", "delta": "pending"},
            }
        )
        assert hub._pi_flush_timer is not None
        hub.close()
        time.sleep(0.12)
        assert hub._pi_flush_timer is None
        assert not hub._pi_pending_deltas
    finally:
        hub.close()
        hub.unsubscribe(sub)


def test_end_to_end_pisession_worker_activity_hub(monkeypatch, tmp_path: Path) -> None:
    hub = ActivityHub(max_logs=20, max_subscribers=5)
    events = [
        {"type": "response", "id": "req-1", "command": "prompt", "success": True},
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "message_start", "message": {"role": "assistant"}},
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_delta", "delta": "Checking files..."},
        },
        {
            "type": "tool_execution_start",
            "toolCallId": "tc-1",
            "toolName": "bash",
            "args": {"command": "git status"},
        },
        {
            "type": "tool_execution_end",
            "toolCallId": "tc-1",
            "toolName": "bash",
            "isError": False,
            "result": {"content": [{"type": "text", "text": "clean tree"}]},
        },
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "stop",
                "content": [
                    {"type": "thinking", "thinking": "Checking files..."},
                    {"type": "text", "text": "Updated dep cleanly."},
                ],
                "usage": {"input": 40, "output": 10, "totalTokens": 50},
            },
        },
        {"type": "turn_end"},
        {"type": "agent_end"},
        {"type": "agent_settled"},
    ]

    r_fd, w_fd = os.pipe()
    out_r = os.fdopen(r_fd, "rb", buffering=0)
    out_w = os.fdopen(w_fd, "wb", buffering=0)

    class _StdinProxy(StringIO):
        def write(self, s: str) -> int:
            res = super().write(s)
            if '"prompt"' in s:
                payload = ("\n".join(json.dumps(evt) for evt in events) + "\n").encode()
                out_w.write(payload)
                out_w.flush()
            return res

        def close(self) -> None:
            try:
                out_w.close()
            except OSError:
                pass
            super().close()

    class _FakeProc:
        def __init__(self) -> None:
            self.pid = 99999
            self.stdin = _StdinProxy()
            self.stdout = out_r
            self.stderr = os.fdopen(os.open(os.devnull, os.O_RDONLY), "rb")

        def poll(self):
            return 0 if out_w.closed else None

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            try:
                out_w.close()
            except OSError:
                pass

        def kill(self):
            try:
                out_w.close()
            except OSError:
                pass

    fake_proc = _FakeProc()
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: fake_proc)

    worker = _make_worker(on_pi_event=hub.record_pi_event)
    model = PiModel(
        name="depsbot-local",
        base_url="http://127.0.0.1:8080/v1",
        model="qwen3-coder",
    )
    try:
        with worker._pi_session(
            cwd=tmp_path,
            model=model,
            agent_dir=tmp_path / "agent",
            extra_secrets=["super-secret-api-key"],
        ) as session:
            assert isinstance(session, PiSession)
            worker._prompt(session, "Bump dep", timeout=10, stage="bump")

        snap = hub.pi_snapshot()
        assert snap["has_data"] is True
        assert snap["stage"] == "bump"
        assert snap["usage"] == {"input": 40, "output": 10, "totalTokens": 50}
        kinds = [it["kind"] for it in snap["items"]]
        assert "thinking" in kinds
        assert "tool" in kinds
        assert "text" in kinds
        dumped = json.dumps(snap)
        assert "super-secret-api-key" not in dumped
        assert "http://127.0.0.1:8080/v1" not in dumped
    finally:
        hub.close()
        try:
            out_w.close()
        except OSError:
            pass
        fake_proc.stderr.close()


def test_sanitize_redact_secrets_and_tool_arg_omission(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai-secret-999")
    monkeypatch.setenv("CUSTOM_TOKEN", "custom-secret-val-888")
    raw = (
        "Authorization: Bearer bearer-tok-123\n"
        "api_key=inline_secret_abc\n"
        "token=ghp_123456789012345678901234567890123456\n"
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQE\n-----END RSA PRIVATE KEY-----\n"
        "key=sk-env-openai-secret-999 custom=custom-secret-val-888\n"
        "endpoint=http://127.0.0.1:8094/v1/chat"
    )
    redacted = sanitize.redact_secrets(
        raw,
        secret_names={"CUSTOM_TOKEN"},
        extra_values=["http://127.0.0.1:8094/v1"],
    )
    for leaked in (
        "bearer-tok-123",
        "inline_secret_abc",
        "ghp_123456789012345678901234567890123456",
        "MIIEowIBAAKCAQE",
        "sk-env-openai-secret-999",
        "custom-secret-val-888",
        "http://127.0.0.1:8094/v1",
    ):
        assert leaked not in redacted
    assert "[REDACTED]" in redacted
    # Idempotent when called twice.
    assert (
        sanitize.redact_secrets(
            redacted, secret_names={"CUSTOM_TOKEN"}, extra_values=["http://127.0.0.1:8094/v1"]
        )
        == redacted
    )

    summary = summarize_tool_call(
        "http_tool",
        {
            "target": "pkg",
            "apiKey": "secret-1",
            "api_key": "secret-2",
            "baseUrl": "http://hidden",
            "base_url": "http://hidden2",
            "prompt": "full prompt payload",
            "message": "secret message",
            "token": "tok",
            "password": "pw",
        },
    )
    assert summary == "target=pkg"


def test_build_persisted_record_enforces_bounds_and_excludes_secrets(monkeypatch) -> None:
    monkeypatch.setenv("RESEND_API_KEY", "re_live_secret_value_777")
    items = [
        {
            "id": i + 1,
            "kind": "thinking" if i % 2 == 0 else "tool",
            "ts": 100.0 + i,
            "turn": 1,
            "stage": "bump",
            "text": f"step-{i} " + ("x" * 200),
            "tool": "bash",
            "summary": f"cmd-{i}",
            "output": (
                "HEAD_OUT_" + ("y" * (PI_MAX_OUTPUT_CHARS + 50)) + "_TAIL_OUT"
                if i == PI_MAX_ITEMS + 13
                else f"out-{i}"
            ),
            "streaming": True,
        }
        for i in range(PI_MAX_ITEMS + 15)
    ]
    raw_state = {
        "attempt_id": 42,
        "job_key": "update:o/r:1",
        "repo": "o/r",
        "kind": "update",
        "stage": "bump",
        "model": "qwen3-coder",
        "mode": "edit",
        "status": "thinking",
        "status_detail": "Reasoning about re_live_secret_value_777",
        "turn": 2,
        "active": True,
        "started_at": 100.0,
        "updated_at": 200.0,
        "usage": {"input": 10, "output": 5, "totalTokens": 15, "cost": 99},
        "api_key": "should-never-appear",
        "base_url": "http://secret-model-host:9999/v1",
        "prompt": "FULL SYSTEM PROMPT PAYLOAD",
        "items": items,
    }
    rec = build_persisted_record(
        raw_state,
        extra_redact=["http://secret-model-host:9999/v1"],
    )
    assert rec["items_count"] == PI_MAX_ITEMS
    assert len(rec["payload_json"].encode("utf-8")) <= 160_000
    rec_decoded = deserialize_persisted_stream({"payload": rec["payload_json"]})
    last_tool = [it for it in rec_decoded["items"] if it["kind"] == "tool"][-1]
    assert len(last_tool["output"]) == PI_MAX_OUTPUT_CHARS
    assert last_tool["output"].endswith("_TAIL_OUT")
    for forbidden in (
        "should-never-appear",
        "http://secret-model-host:9999/v1",
        "FULL SYSTEM PROMPT PAYLOAD",
        "re_live_secret_value_777",
        "api_key",
        "base_url",
    ):
        assert forbidden not in rec["payload_json"]
        assert forbidden not in (rec["status_detail"] or "")

    # 80 items each with max-length output exceed PI_PERSIST_MAX_BYTES and trim oldest items.
    heavy_state = {
        **raw_state,
        "items": [
            {
                "id": i + 1,
                "kind": "tool",
                "ts": 100.0 + i,
                "turn": 1,
                "stage": "bump",
                "tool": "bash",
                "summary": f"cmd-{i}",
                "output": "z" * PI_MAX_OUTPUT_CHARS,
                "streaming": False,
            }
            for i in range(PI_MAX_ITEMS)
        ],
    }
    heavy_rec = build_persisted_record(
        heavy_state, extra_redact=["http://secret-model-host:9999/v1"]
    )
    assert heavy_rec["items_count"] < PI_MAX_ITEMS
    assert len(heavy_rec["payload_json"].encode("utf-8")) <= 160_000

    # Tight max_bytes drops older items first, then tail-truncates the remaining oversized item.
    oversized_single = {
        "repo": "o/r",
        "stage": "bump",
        "model": "qwen",
        "status": "responding",
        "items": [
            {"id": 1, "kind": "status", "ts": 10.0, "turn": 1, "stage": "bump", "text": "older"},
            {
                "id": 2,
                "kind": "text",
                "ts": 11.0,
                "turn": 1,
                "stage": "bump",
                "text": "HEAD_" + ("A" * 5000) + "_TAIL_KEEP",
                "truncated": False,
                "streaming": False,
            },
        ],
    }
    tight = build_persisted_record(oversized_single, max_bytes=600)
    assert len(tight["payload_json"].encode("utf-8")) <= 600
    decoded = deserialize_persisted_stream({"payload": tight["payload_json"]})
    assert len(decoded["items"]) == 1
    assert decoded["items"][0]["id"] == 2
    assert decoded["items"][0]["truncated"] is True
    assert decoded["items"][0]["text"].endswith("_TAIL_KEEP")


def test_state_pi_streams_upsert_pruning_and_crash_recovery(tmp_path: Path) -> None:
    st = State(tmp_path / "state.db")
    try:
        attempt_id = st.start_attempt("o/r", "tier_a")
        first_id = st.upsert_pi_stream(
            build_persisted_record(
                {
                    "attempt_id": attempt_id,
                    "repo": "o/r",
                    "stage": "bump",
                    "model": "qwen",
                    "status": "thinking",
                    "active": True,
                    "started_at": 100.0,
                    "updated_at": 105.0,
                    "items": [
                        {
                            "id": 1,
                            "kind": "thinking",
                            "ts": 101.0,
                            "turn": 1,
                            "stage": "bump",
                            "text": "thinking...",
                            "streaming": True,
                        }
                    ],
                }
            ),
            max_rows=3,
        )
        # Updating same attempt_id reuses the same row instead of duplicating.
        second_id = st.upsert_pi_stream(
            build_persisted_record(
                {
                    "attempt_id": attempt_id,
                    "repo": "o/r",
                    "stage": "bump",
                    "model": "qwen",
                    "status": "responding",
                    "active": True,
                    "started_at": 100.0,
                    "updated_at": 110.0,
                    "items": [
                        {
                            "id": 1,
                            "kind": "thinking",
                            "ts": 101.0,
                            "turn": 1,
                            "stage": "bump",
                            "text": "thinking done",
                            "streaming": True,
                        }
                    ],
                }
            ),
            stream_id=first_id,
            max_rows=3,
        )
        assert second_id == first_id

        # Recover active row as interrupted (simulating crash recovery on startup).
        recovered = st.recover_interrupted_pi_streams(now=200.0)
        assert recovered == 1
        row = st.attempt_pi_stream(attempt_id)
        assert row is not None
        assert row["active"] == 0
        assert row["interrupted"] == 1
        assert row["status"] == "interrupted"
        assert row["job_status"] == "interrupted"
        snap = deserialize_persisted_stream(row)
        assert snap["interrupted"] is True
        assert snap["active"] is False
        assert snap["items"][0]["streaming"] is False

        # Insert 3 newer rows with max_rows=3 -> oldest row (first_id) is pruned.
        for idx in range(3):
            att_n = st.start_attempt("o/r", "tier_a")
            st.upsert_pi_stream(
                build_persisted_record(
                    {
                        "attempt_id": att_n,
                        "repo": "o/r",
                        "stage": "bump",
                        "model": "qwen",
                        "status": "done",
                        "active": False,
                        "started_at": 300.0 + idx,
                        "updated_at": 310.0 + idx,
                        "items": [],
                    }
                ),
                max_rows=3,
            )
        rows = st.recent_pi_streams(limit=10)
        assert len(rows) == 3
        assert st.pi_stream_by_id(first_id) is None
    finally:
        st.close()


def test_activity_hub_coalesces_sqlite_checkpoints_and_hydrates_restart(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-secret-99999")
    db_path = tmp_path / "state.db"
    st = State(db_path)
    attempt_id = st.start_attempt("acme/web", "tier_a")
    st.close()

    hub = ActivityHub(
        db_path=db_path,
        pi_persist_interval=0.16,
        pi_persist_urgent_interval=0.16,
        secret_names=["OPENAI_API_KEY"],
        redacted_values=["http://private-llm:8080/v1"],
    )
    try:
        hub.job_started(
            {
                "key": "update:acme/web:1",
                "kind": "update",
                "repo": "acme/web",
                "priority": 30,
                "estimate": 60.0,
                "reason": "routine",
                "attempts": 0,
                "payload": "{}",
            }
        )
        hub.record_pi_event(
            {
                "type": "sadoc_prompt_start",
                "attempt_id": attempt_id,
                "stage": "bump",
                "model": "qwen3-coder",
                "mode": "edit",
            }
        )
        hub.record_pi_event({"type": "turn_start", "attempt_id": attempt_id, "stage": "bump"})
        for i in range(200):
            hub.record_pi_event(
                {
                    "type": "message_update",
                    "attempt_id": attempt_id,
                    "stage": "bump",
                    "assistantMessageEvent": {
                        "type": "thinking_delta",
                        "contentIndex": 0,
                        "delta": f"step-{i} "
                        + ("sk-live-secret-99999 " if i == 0 else "")
                        + ("http://private-llm:8080/v1 " if i == 1 else ""),
                    },
                }
            )
        # Rapid delta burst must NOT perform synchronous SQLite writes.
        assert hub._pi_persist_count == 0
        # Wait for coalesced timer checkpoint.
        deadline = time.monotonic() + 2.0
        while hub._pi_persist_count < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert hub._pi_persist_count == 1

        hub.record_pi_event(
            {
                "type": "tool_execution_start",
                "attempt_id": attempt_id,
                "stage": "verify",
                "toolCallId": "tc-1",
                "toolName": "bash",
                "args": {"command": "pytest -q"},
            }
        )
        hub.record_pi_event(
            {
                "type": "tool_execution_end",
                "attempt_id": attempt_id,
                "stage": "verify",
                "toolCallId": "tc-1",
                "toolName": "bash",
                "isError": False,
                "output": "12 passed",
                "duration_s": 0.4,
            }
        )
        # sadoc_prompt_end triggers an immediate synchronous flush.
        count_before_end = hub._pi_persist_count
        hub.record_pi_event(
            {
                "type": "sadoc_prompt_end",
                "attempt_id": attempt_id,
                "stage": "bump",
                "settled": True,
                "stop_reason": "stop",
                "duration_s": 1.2,
                "usage": {"input": 50, "output": 20, "totalTokens": 70},
            }
        )
        assert hub._pi_persist_count > count_before_end
        hub.job_finished(
            {"key": "update:acme/web:1", "kind": "update", "repo": "acme/web"},
            status="ok",
            duration=1.5,
        )
    finally:
        hub.close()

    # Verify DB contents are secret-free.
    st2 = State(db_path)
    try:
        row = st2.attempt_pi_stream(attempt_id)
        assert row is not None
        assert "sk-live-secret-99999" not in row["payload"]
        assert "http://private-llm:8080/v1" not in row["payload"]
        assert row["job_status"] == "ok"
        attempt_id_2 = st2.start_attempt("acme/api", "tier_b")
    finally:
        st2.close()

    # Restart simulation: new ActivityHub hydrates persisted state automatically.
    hub2 = ActivityHub(
        db_path=db_path,
        pi_persist_interval=0.16,
        pi_persist_urgent_interval=0.16,
    )
    try:
        snap2 = hub2.pi_snapshot()
        assert snap2["has_data"] is True
        assert snap2["restored"] is True
        assert snap2["active"] is False
        assert snap2["attempt_id"] == attempt_id
        assert snap2["model"] == "qwen3-coder"
        assert snap2["usage"] == {"input": 50, "output": 20, "totalTokens": 70}
        assert any(it["kind"] == "thinking" and "step-199" in it["text"] for it in snap2["items"])
        assert any(it["kind"] == "tool" and it["output"] == "12 passed" for it in snap2["items"])

        # Non-Pi scan job must NOT delete or overwrite persisted Pi stream history.
        hub2.job_started(
            {
                "key": "scan:acme/web",
                "kind": "scan",
                "repo": "acme/web",
                "priority": 20,
                "estimate": 10.0,
                "reason": "scheduled",
                "attempts": 0,
                "payload": "{}",
            }
        )
        hub2.job_finished(
            {"key": "scan:acme/web", "kind": "scan", "repo": "acme/web"},
            status="ok",
            duration=0.2,
        )

        # Post-restart live event for attempt_id_2 must NOT overwrite attempt_id's archived row.
        hub2.record_pi_event(
            {
                "type": "sadoc_prompt_start",
                "attempt_id": attempt_id_2,
                "repo": "acme/api",
                "stage": "bump",
                "model": "qwen3-coder",
            }
        )
        hub2.record_pi_event(
            {
                "type": "message_update",
                "attempt_id": attempt_id_2,
                "stage": "bump",
                "assistantMessageEvent": {"type": "thinking_delta", "delta": "working live"},
            }
        )
        # Closing while active marks attempt_id_2 interrupted and persists synchronously.
    finally:
        hub2.close()

    st3 = State(db_path)
    try:
        archived = st3.attempt_pi_stream(attempt_id)
        assert archived is not None
        assert archived["repo"] == "acme/web"
        assert archived["job_status"] == "ok"
        interrupted_row = st3.attempt_pi_stream(attempt_id_2)
        assert interrupted_row is not None
        assert interrupted_row["active"] == 0
        assert interrupted_row["interrupted"] == 1
        assert interrupted_row["status"] == "interrupted"
        assert "Interrupted by service shutdown" in interrupted_row["status_detail"]
        dec = deserialize_persisted_stream(interrupted_row)
        assert all(not it.get("streaming") for it in dec["items"])
    finally:
        st3.close()


def test_worker_tags_attempt_id_in_process_repo_and_omits_when_unset(
    tmp_path: Path, monkeypatch
) -> None:
    st = State(tmp_path / "state.db")
    try:
        gh = Mock()
        gh.default_branch.return_value = "main"
        gh.pr_list.return_value = []
        recorded: list[dict] = []

        worker = Worker(Config(), gh, st)
        worker.pi_event_handler = recorded.append

        class FakeSession:
            def __init__(self, **kwargs):
                self.on_event = kwargs.get("on_event")

            def prompt(self, message, **kwargs):
                if self.on_event:
                    self.on_event({"type": "sadoc_prompt_start", "model": "m", "mode": "edit"})
                return SimpleNamespace(text="ok", settled=True, stop_reason="stop")

        monkeypatch.setattr("sadoc.pipeline.PiSession", FakeSession)

        # Outside process_repo, attempt_id and pr_number are omitted.
        s_plain = worker._pi_session(cwd=tmp_path, model=Mock(), agent_dir=tmp_path)
        worker._prompt(s_plain, "hi", stage="bump")
        assert recorded[-1] == {
            "type": "sadoc_prompt_start",
            "model": "m",
            "mode": "edit",
            "stage": "bump",
        }

        # Inside process_repo, attempt_id is attached and restored cleanly on return.
        recorded.clear()

        def fake_advisory(*_a, **_kw):
            s = worker._pi_session(cwd=tmp_path, model=Mock(), agent_dir=tmp_path)
            worker._prompt(s, "hi", stage="bump")
            return "blocked by test"

        monkeypatch.setattr("sadoc.advisories.malware_reason", fake_advisory)
        res = worker.process_repo(
            "o",
            "r",
            "A",
            [
                Update(
                    "o/r",
                    "package.json",
                    "npm",
                    "foo",
                    "dependencies",
                    "runtime",
                    "1.0.0",
                    "1.0.1",
                    "patch",
                    None,
                )
            ],
        )
        assert res.status == "skipped"
        assert len(recorded) == 1
        assert isinstance(recorded[0]["attempt_id"], int)
        assert recorded[0]["attempt_id"] > 0
        assert worker._pi_attempt_id is None
    finally:
        st.close()
