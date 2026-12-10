from __future__ import annotations

import json
import os
import subprocess
import time
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from sadoc.live_pi import (
    PI_MAX_ITEMS,
    PI_MAX_TEXT_CHARS,
    LivePiTracker,
    append_bounded,
    clean_usage,
    extract_tool_output,
    summarize_tool_call,
)
from sadoc.pipeline import Worker
from sadoc.piworker import PiModel, PiSession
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
