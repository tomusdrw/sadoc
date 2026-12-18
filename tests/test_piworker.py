"""Exercise the RPC boundary without a model server."""

import json
import os
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import Mock

import pytest

from sadoc.config import load
from sadoc.pipeline import Worker
from sadoc.piworker import (
    PiError,
    PiInactivityTimeout,
    PiIncompleteResponse,
    PiModel,
    PiPromptTimeout,
    PiSession,
)


def session_with_events(tmp_path, *events):
    session = PiSession(tmp_path, PiModel("test", "http://localhost:1", "test"), tmp_path)
    session._proc = Mock()
    session._proc.poll.return_value = None
    for event in events:
        session._events.put(event)
    return session


@pytest.mark.parametrize("effort", [None, 0, 0.9, "low"])
@pytest.mark.parametrize("reasoning", [False, True])
def test_configures_chat_template_kwargs_only_when_set(tmp_path, effort, reasoning):
    model = PiModel(
        "test", "http://localhost:1", "test", reasoning=reasoning, reasoning_effort=effort
    )
    session = PiSession(tmp_path, model, tmp_path)
    session._write_models_json()
    spec = json.loads((tmp_path / "models.json").read_text())["providers"]["test"]["models"][0]
    assert spec["reasoning"] == (reasoning or effort is not None)
    if effort is None:
        assert "compat" not in spec
    else:
        assert spec["compat"] == {
            "thinkingFormat": "chat-template",
            "chatTemplateKwargs": {"reasoning_effort": effort},
        }


@pytest.mark.parametrize("effort", [None, 0, "low"])
def test_pi_sends_configured_task_and_reasoning_effort(tmp_path, monkeypatch, effort):
    if not shutil.which("pi"):
        pytest.skip("pi is needed for the provider request smoke test")
    monkeypatch.setenv("PI_OFFLINE", "1")
    requests = []

    class Catcher(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for delta, finish in [({"content": "OK"}, None), ({}, "stop")]:
                chunk = {
                    "id": "fixture",
                    "object": "chat.completion.chunk",
                    "model": "test-model",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Catcher) as server:
        path = tmp_path / "config.toml"
        (tmp_path / "rules.md").write_text("Zostaw {{ERROR}}.", encoding="utf-8")
        config = (
            '[agent]\nrules_file = "rules.md"\n'
            '[model]\nmodel = "test-model"\nreasoning = false\n'
            f'base_url = "http://127.0.0.1:{server.server_port}/v1"\n'
        )
        if effort is not None:
            config += f"[models.fixci]\nreasoning_effort = {json.dumps(effort)}\n"
        path.write_text(config)
        cfg = load(path)
        worker = Worker(cfg, Mock(), Mock())
        prompt = worker._load_prompt("fixci", UPDATES="widget", ERROR="CI failed")
        session = PiSession(
            tmp_path,
            PiModel.from_spec(cfg.model_for("fixci")),
            tmp_path / "agent",
            extra_args=["--no-skills", "--no-mcp", "--no-context-files", "--no-tools"],
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            session.start()
            assert session.prompt(prompt, timeout=20).text == "OK"
        finally:
            session.close()
            server.shutdown()
            thread.join()

    [(route, body)] = requests
    assert route == "/v1/chat/completions"
    [message] = [item["content"] for item in body["messages"] if item["role"] == "user"]
    if isinstance(message, list):
        message = "".join(part["text"] for part in message if part["type"] == "text")
    header, _, task = message.partition("\n\n---\n\n")
    assert header == "# Reguły agentów (globalne)\n\nZostaw {{ERROR}}."
    assert "CI failed" in task and "{{ERROR}}" not in task
    if effort is None:
        assert "chat_template_kwargs" not in body
    else:
        assert body["chat_template_kwargs"] == {"reasoning_effort": effort}


def test_provider_error_is_not_an_empty_success(tmp_path):
    session = session_with_events(
        tmp_path,
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [],
                "stopReason": "error",
                "errorMessage": "Connection refused",
            },
        },
        {"type": "agent_settled"},
    )
    with pytest.raises(PiError, match="Connection refused"):
        session.prompt("discover")


def test_rejected_prompt_fails_immediately(tmp_path):
    session = session_with_events(
        tmp_path,
        {
            "type": "response",
            "id": "req-1",
            "success": False,
            "error": "Model not found",
        },
    )
    with pytest.raises(PiError, match="Model not found"):
        session.prompt("discover", timeout=0.01)


def test_timeout_does_not_accept_partial_recipe(tmp_path):
    session = session_with_events(
        tmp_path,
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "VERIFY: true"},
        },
    )
    with pytest.raises(PiError, match="timed out"):
        session.prompt("discover", timeout=0.01)


def test_empty_settled_turn_is_an_error(tmp_path):
    session = session_with_events(tmp_path, {"type": "agent_settled"})
    with pytest.raises(PiIncompleteResponse, match="empty"):
        session.prompt("discover")


def test_successful_retry_can_recover_provider_error(tmp_path):
    session = session_with_events(
        tmp_path,
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [],
                "stopReason": "error",
                "errorMessage": "busy",
            },
        },
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "VERIFY: make check"}],
                "stopReason": "stop",
            },
        },
        {"type": "agent_settled"},
    )
    assert session.prompt("discover").text == "VERIFY: make check"


@pytest.mark.parametrize(
    "mode,marker", [("report_only", "SADOC_REPORT_ONLY"), ("read_only", "SADOC_READ_ONLY")]
)
def test_restricted_prompt_uses_the_extension_marker(tmp_path, mode, marker):
    import json

    session = session_with_events(
        tmp_path,
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "stop",
                "content": [{"type": "text", "text": "STATUS: blocked"}],
            },
        },
        {"type": "agent_settled"},
    )
    assert session.prompt("Reformat", timeout=120, **{mode: True}).text == "STATUS: blocked"
    payload = json.loads(session._proc.stdin.write.call_args.args[0])
    assert payload["message"] == f"[{marker}]\nReformat"


def test_rpc_bash_uses_the_sandbox_and_scrubs_credentials(tmp_path, monkeypatch):
    import shutil

    if not shutil.which("pi") or not shutil.which("bwrap"):
        pytest.skip("pi and bubblewrap are needed for the RPC sandbox smoke test")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("GH_TOKEN", "test-token-must-not-reach-pi")
    session = PiSession(
        workspace, PiModel("test", "http://localhost:1", "test"), tmp_path / "agent"
    )
    try:
        session.start()
        response = session.bash('printf "%s:%s" "$SADOC_SANDBOX" "${GH_TOKEN-unset}"', timeout=20)
        assert response["data"]["exitCode"] == 0
        assert response["data"]["output"] == "1:unset"
        outside = tmp_path / "outside"
        response = session.bash(f"printf escaped > {outside}", timeout=20)
        # /tmp is writable inside the sandbox, but must not touch the host.
        assert not outside.exists()
        response = session.bash('printf "%s" "$PLAYWRIGHT_BROWSERS_PATH"', timeout=20)
        assert response["data"]["output"] == str(
            session._build_env()["SADOC_CACHE_DIR"] + "/ms-playwright"
        )
        response = session.bash("git push", timeout=20)
        assert response["data"]["exitCode"] == 1
        assert "Blocked by sadoc policy" in response["data"]["output"]
    finally:
        session.close()


def test_package_manager_data_stays_in_writable_persistent_cache(tmp_path, monkeypatch):
    import json
    import shutil

    if not shutil.which("pi") or not shutil.which("bwrap"):
        pytest.skip("pi and bubblewrap are needed for the RPC sandbox smoke test")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cache = tmp_path / "tool cache"
    monkeypatch.setenv("SADOC_CACHE_DIR", str(cache))
    # Host settings must not send installs back to the read-only real home.
    for name in ("XDG_DATA_HOME", "PNPM_HOME", "npm_config_store_dir", "COREPACK_HOME"):
        monkeypatch.setenv(name, f"/usr/share/host-only/{name}")
    session = PiSession(
        workspace, PiModel("test", "http://localhost:1", "test"), tmp_path / "agent"
    )
    try:
        session.start()
        response = session.bash(
            "python3 - <<'PY'\n"
            "import os,json\n"
            "from pathlib import Path\n"
            "paths = {key: os.environ[key] for key in "
            "['XDG_DATA_HOME', 'PNPM_HOME', 'npm_config_store_dir', 'COREPACK_HOME']}\n"
            "print(json.dumps(paths))\n"
            "for path in paths.values():\n"
            " p = Path(path); p.mkdir(parents=True, exist_ok=True)\n"
            " (p / 'cached-evidence').write_text('retained')\n"
            "PY",
            timeout=20,
        )
        assert response["data"]["exitCode"] == 0, response["data"]["output"]
        paths = json.loads(response["data"]["output"])
        for path in paths.values():
            assert Path(path).is_relative_to(cache)
            assert (Path(path) / "cached-evidence").read_text() == "retained"
        # Each command gets a fresh /tmp; package-manager data must survive it.
        response = session.bash('cat "$npm_config_store_dir/cached-evidence"', timeout=20)
        assert response["data"]["exitCode"] == 0
        assert response["data"]["output"] == "retained"
    finally:
        session.close()


@pytest.mark.parametrize("reason", ["length", "toolUse"])
def test_incomplete_final_response_cannot_supply_a_recipe(tmp_path, reason):
    session = session_with_events(
        tmp_path,
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": reason,
                "content": [{"type": "text", "text": "STATUS: ready\nVERIFY: make build"}],
            },
        },
        {"type": "agent_settled"},
    )
    with pytest.raises(PiError, match=reason):
        session.prompt("discover")


def test_empty_final_answer_cannot_reuse_an_intermediate_recipe(tmp_path):
    session = session_with_events(
        tmp_path,
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "toolUse",
                "content": [{"type": "text", "text": "VERIFY: make build"}],
            },
        },
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "stop",
                "content": [],
            },
        },
        {"type": "agent_settled"},
    )
    with pytest.raises(PiIncompleteResponse, match="empty"):
        session.prompt("discover")


def test_timeout_identifies_active_command_and_preserves_partial_output(tmp_path):
    import json

    session = session_with_events(
        tmp_path,
        {
            "type": "tool_execution_start",
            "toolCallId": "slow",
            "toolName": "bash",
            "args": {"command": "pnpm test"},
        },
        {
            "type": "tool_execution_update",
            "toolCallId": "slow",
            "toolName": "bash",
            "partialResult": {"content": [{"type": "text", "text": "waiting for database"}]},
        },
    )
    with pytest.raises(PiError, match="pnpm test"):
        session.prompt("discover", timeout=0.01)
    diagnostic = json.loads(session.diagnostics())
    assert diagnostic["active_tools"][0]["command"] == "pnpm test"
    assert diagnostic["active_tools"][0]["output"] == "waiting for database"
    assert diagnostic["active_tools"][0]["elapsed_s"] >= 0


def test_diagnostics_bound_output_and_keep_completed_tool_timing(tmp_path):
    import json

    session = session_with_events(
        tmp_path,
        {
            "type": "tool_execution_start",
            "toolCallId": "a",
            "toolName": "bash",
            "args": {"command": "make check"},
        },
        {
            "type": "tool_execution_end",
            "toolCallId": "a",
            "toolName": "bash",
            "isError": True,
            "result": {"content": [{"type": "text", "text": "x" * 100000 + "failure"}]},
        },
        {"type": "agent_settled"},
    )
    with pytest.raises(PiError):
        session.prompt("discover")
    raw = session.diagnostics()
    assert len(raw) < 10000
    diagnostic = json.loads(raw)
    assert diagnostic["active_tools"] == []
    tool = diagnostic["tools"][-1]
    assert tool["output"].endswith("failure")
    assert tool["command"] == "make check"
    assert tool["is_error"] is True
    assert tool["duration_s"] >= 0


def test_session_environments_have_unique_container_ownership(tmp_path):
    a = PiSession(tmp_path, PiModel("test", "http://localhost:1", "test"), tmp_path)
    b = PiSession(tmp_path, a.model, tmp_path)
    assert a._build_env()["SADOC_SESSION_ID"] != b._build_env()["SADOC_SESSION_ID"]


@pytest.mark.parametrize("suffix", ["", "w2"])
def test_forced_close_removes_only_owned_containers(tmp_path, monkeypatch, suffix):
    import subprocess

    session = PiSession(
        tmp_path,
        PiModel("test", "http://localhost:1", "test"),
        tmp_path,
        allow_containers=True,
        session_suffix=suffix,
    )
    session._proc = Mock()
    session._proc.wait.side_effect = [subprocess.TimeoutExpired("pi", 20), None]
    calls = []

    def runtime(argv, **kwargs):
        calls.append(argv)
        if "ps" in argv:
            session_id = session._build_env()["SADOC_SESSION_ID"]
            assert session_id.partition("-")[2] == suffix
            assert f"label=io.sadoc.session={session_id}" in argv
            return subprocess.CompletedProcess(argv, 0, "abc123\n", "")
        assert argv == ["podman", "rm", "--force", "--volumes", "abc123"]
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("sadoc.piworker.subprocess.run", runtime)
    session.close()
    assert len(calls) == 2


def test_container_cleanup_failure_is_reported(tmp_path, monkeypatch):
    import subprocess

    session = PiSession(
        tmp_path, PiModel("test", "http://localhost:1", "test"), tmp_path, allow_containers=True
    )
    session._proc = Mock()
    monkeypatch.setattr(
        "sadoc.piworker.subprocess.run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "runtime unavailable"),
    )
    with pytest.raises(PiError, match="container cleanup"):
        session.close()


def test_rpc_user_message_string_does_not_break_diagnostics(tmp_path):
    session = session_with_events(
        tmp_path,
        {"type": "message_end", "message": {"role": "user", "content": "discover"}},
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "stop",
                "content": [{"type": "text", "text": "ready"}],
            },
        },
        {"type": "agent_settled"},
    )
    assert session.prompt("discover").text == "ready"


def test_rpc_recipe_timeout_retains_command_and_streamed_output(tmp_path):
    import json

    session = session_with_events(
        tmp_path,
        {"type": "bash_execution_update", "id": "req-1", "delta": "waiting for database\n"},
    )
    with pytest.raises(PiError, match="make check"):
        session.bash("make check", timeout=0.01)
    active = json.loads(session.diagnostics())["active_tools"]
    assert active[0]["command"] == "make check"
    assert active[0]["output"].endswith("waiting for database\n")


def test_rpc_recipe_completion_is_timed_and_bounds_output(tmp_path):
    import json

    session = session_with_events(
        tmp_path,
        {
            "type": "response",
            "id": "req-1",
            "success": True,
            "data": {"output": "x" * 100000 + "done", "exitCode": 1},
        },
    )
    session.bash("make check")
    diagnostics = json.loads(session.diagnostics())
    assert not diagnostics["active_tools"]
    assert diagnostics["tools"][-1]["duration_s"] >= 0
    assert diagnostics["tools"][-1]["is_error"]
    assert diagnostics["tools"][-1]["output"].endswith("done")
    assert len(diagnostics["tools"][-1]["output"]) <= 4000


def test_close_kills_helper_descendants_before_container_cleanup(tmp_path):
    import os
    import subprocess
    import sys
    import time

    marker = tmp_path / "late-container"
    script = (
        "import os,sys,time\n"
        "if os.fork() == 0:\n"
        " time.sleep(0.5)\n"
        ' open(sys.argv[1], "w").write("late create")\n'
        " os._exit(0)\n"
        'print("started", flush=True)\n'
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(marker)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
        text=True,
    )
    session = PiSession(tmp_path, PiModel("test", "http://localhost:1", "test"), tmp_path)
    session._proc = proc
    session._process_group = proc.pid
    try:
        assert proc.stdout.readline().strip() == "started"
        session.close()
        time.sleep(0.7)
        assert not marker.exists()
    finally:
        try:
            os.killpg(proc.pid, 9)
        except ProcessLookupError:
            pass
        proc.wait()


def timed_session(tmp_path, monkeypatch, schedule, *, scale=1.0):
    """Drive the RPC clock without real waits or a model server."""
    import queue

    clock = [0.0]
    events = iter(schedule)
    pending = next(events, None)

    class TimedEvents:
        def get(self, timeout):
            nonlocal pending
            if pending is not None and pending[0] <= clock[0] + timeout * scale:
                clock[0], event = pending
                pending = next(events, None)
                return event
            clock[0] += timeout * scale
            raise queue.Empty

    monkeypatch.setattr("sadoc.piworker.time.monotonic", lambda: clock[0] / scale)
    session = session_with_events(tmp_path)
    session._events = TimedEvents()
    return session


@pytest.mark.parametrize(
    "event",
    [
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_delta", "delta": "working"},
        },
        {
            "type": "tool_execution_start",
            "toolCallId": "build",
            "toolName": "bash",
            "args": {"command": "make check"},
        },
        {"type": "tool_execution_update", "toolCallId": "build", "partialResult": "checking"},
        {"type": "tool_execution_end", "toolCallId": "build", "result": "passed"},
        {"type": "compaction_start"},
        {"type": "compaction_end"},
    ],
)
def test_active_migration_can_outlive_idle_budget(tmp_path, monkeypatch, event):
    session = timed_session(
        tmp_path,
        monkeypatch,
        [
            (8, event),
            (16, event),
            (24, event),
            (
                25,
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "stopReason": "stop",
                        "content": [{"type": "text", "text": "FIXED: yes"}],
                    },
                },
            ),
            (25, {"type": "agent_settled"}),
        ],
    )
    assert session.prompt("migrate", timeout=100, idle_timeout=10).text == "FIXED: yes"


@pytest.mark.parametrize(
    "event",
    [
        {"type": "heartbeat"},
        {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": ""}},
    ],
)
def test_unproductive_events_do_not_extend_idle_budget(tmp_path, monkeypatch, event):
    session = timed_session(tmp_path, monkeypatch, [(i, event) for i in range(1, 100)])
    with pytest.raises(PiInactivityTimeout, match="inactivity limit"):
        session.prompt("migrate", timeout=100, idle_timeout=10)
    assert session.diagnostics()
    assert json.loads(session.diagnostics())["prompt"]["duration_s"] == 10


def test_configured_inactivity_stops_a_silent_prompt(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text("[timeouts]\nprompt_wall_clock = 5400\nprompt_inactivity = 900\n")
    worker = Worker(load(path), Mock(), Mock())
    monkeypatch.setenv("SADOC_TIMEOUT_SCALE", "0.0001")
    scale = float(os.environ["SADOC_TIMEOUT_SCALE"])
    progress = {
        "type": "message_update",
        "assistantMessageEvent": {"type": "thinking_delta", "delta": "working"},
    }
    session = timed_session(tmp_path, monkeypatch, [(700 * scale, progress)], scale=scale)

    with pytest.raises(PiPromptTimeout, match=r"1600.0s \(inactivity limit\); 900.0s since"):
        worker._prompt(session, "migrate", timeout=7200, idle_timeout=600)


@pytest.mark.parametrize(
    ("idle_timeout", "http_timeout"), [(None, None), (120, 300000), (900, 900000)]
)
def test_pi_http_timeout_covers_configured_inactivity(tmp_path, idle_timeout, http_timeout):
    session = PiSession(
        tmp_path,
        PiModel("test", "http://localhost:1", "test"),
        tmp_path,
        http_idle_timeout_s=idle_timeout,
    )
    session._write_models_json()
    settings = json.loads((tmp_path / "settings.json").read_text())
    assert settings.get("httpIdleTimeoutMs") == http_timeout


def test_streaming_cannot_extend_absolute_deadline(tmp_path, monkeypatch):
    delta = {
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "delta": "still working"},
    }
    session = timed_session(
        tmp_path,
        monkeypatch,
        [(i, delta) for i in range(1, 24)] + [(24, {"type": "message_start"})],
    )
    with pytest.raises(PiPromptTimeout, match="timed out after 25.*wall-clock limit") as exc:
        session.prompt("migrate", timeout=25, idle_timeout=10)
    assert "last event: message_start" in str(exc.value)
    assert "2.0s since last progress" in str(exc.value)
    import json

    diagnostic = json.loads(session.diagnostics())["prompt"]
    assert diagnostic["duration_s"] == 25
    assert "still working" in diagnostic["text_tail"]


def test_github_app_key_hidden_from_pi_shell(tmp_path, monkeypatch):
    import shutil
    from pathlib import Path

    if not shutil.which("pi") or not shutil.which("bwrap"):
        pytest.skip("pi and bubblewrap are needed for the RPC sandbox smoke test")
    from tempfile import TemporaryDirectory

    # A key under /tmp would also be hidden by the inner shell sandbox.
    with TemporaryDirectory(dir=Path.home()) as location:
        key_dir = Path(location)
        marker = key_dir / "private-key.pem"
        marker.write_text("test key")
        monkeypatch.setattr("sadoc.piworker.KEY_DIR", key_dir)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        session = PiSession(
            workspace, PiModel("test", "http://localhost:1", "test"), tmp_path / "agent"
        )
        with session:
            result = session.bash(f"test ! -r {marker}", timeout=20)
            assert result["data"]["exitCode"] == 0
        assert marker.read_text() == "test key"


def test_protected_key_environment_does_not_reach_container_worker(tmp_path, monkeypatch):
    from sadoc.github_app import KEY_FD_ENV

    monkeypatch.setenv(KEY_FD_ENV, "3")
    monkeypatch.setenv("LISTEN_FDNAMES", "sadoc-github-key")
    monkeypatch.setenv("GH_TOKEN", "test-token")
    session = PiSession(
        tmp_path,
        PiModel("test", "http://localhost:1", "test"),
        tmp_path / "agent",
        allow_containers=True,
        scrub_env=False,
    )
    env = session._build_env()
    assert env["SADOC_ALLOW_CONTAINERS"] == "1"
    assert KEY_FD_ENV not in env
    assert "LISTEN_FDNAMES" not in env
    assert "GH_TOKEN" not in env


def test_isolated_podman_uses_distinct_uid_and_clean_environment(monkeypatch):
    from types import SimpleNamespace

    from sadoc.piworker import container_runtime_command

    monkeypatch.setenv("SADOC_PODMAN_USER", "sadoc-podman")
    monkeypatch.setattr("sadoc.piworker.os.getuid", lambda: 1000)
    monkeypatch.setattr("sadoc.piworker.os.geteuid", lambda: 1000)
    account = SimpleNamespace(pw_uid=1500, pw_dir="/var/lib/sadoc-podman")
    monkeypatch.setattr("sadoc.piworker.pwd.getpwnam", lambda _: account)

    command = container_runtime_command("podman")
    assert command[:7] == ["/usr/bin/sudo", "-n", "-u", "#1500", "--", "/usr/bin/env", "-i"]
    assert "HOME=/var/lib/sadoc-podman" in command
    assert "XDG_RUNTIME_DIR=/run/user/1500" in command
    assert command[-1] == "/usr/bin/podman"

    account.pw_uid = 1000
    with pytest.raises(PiError, match="separate unprivileged account"):
        container_runtime_command("podman")


def test_isolated_podman_cleanup_starts_from_a_public_directory(tmp_path, monkeypatch):
    import subprocess

    prefix = ["/usr/bin/sudo", "-n", "-u", "#955", "/usr/bin/podman"]
    monkeypatch.setattr("sadoc.piworker.container_runtime_command", lambda _: prefix)
    session = PiSession(
        tmp_path, PiModel("test", "http://localhost:1", "test"), tmp_path, allow_containers=True
    )
    monkeypatch.setattr(session, "_build_env", lambda: {"SADOC_CACHE_DIR": str(tmp_path)})
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, "abc123\n", ""),
            subprocess.CompletedProcess([], 0, "", ""),
        ]
    )
    monkeypatch.setattr("sadoc.piworker.subprocess.run", run)

    session._cleanup_containers()

    assert [call.kwargs.get("cwd") for call in run.call_args_list] == ["/tmp", "/tmp"]


def test_custom_checkout_restriction_without_app_key(tmp_path, monkeypatch):
    from sadoc import piworker

    monkeypatch.setattr(piworker, "KEY_DIR", tmp_path / "absent")
    monkeypatch.delenv(piworker.KEY_FD_ENV, raising=False)
    monkeypatch.delenv("SADOC_APP_SANDBOX", raising=False)
    session = PiSession(
        tmp_path, PiModel("test", "http://localhost:1", "test"), tmp_path, restrict_checkout=True
    )
    env = session._build_env()
    assert env["SADOC_RESTRICT_CHECKOUT"] == env["SADOC_APP_SANDBOX"] == "1"


def test_on_event_streams_reasoning_tools_retries_and_clean_commands(tmp_path):
    events: list[dict] = []
    session = PiSession(
        tmp_path, PiModel("test", "http://localhost:1", "test"), tmp_path, on_event=events.append
    )
    session._proc = Mock()
    session._proc.poll.return_value = None
    for ev in (
        {"type": "turn_start"},
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_start", "contentIndex": 0},
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "thinking_delta",
                "contentIndex": 0,
                "delta": "Checking tests",
            },
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "thinking_end",
                "contentIndex": 0,
                "content": "Checking tests",
            },
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "toolcall_start",
                "contentIndex": 1,
                "id": "tc-1",
                "toolName": "bash",
            },
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "toolcall_delta",
                "contentIndex": 1,
                "delta": '{"command":"npm test"}',
            },
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "toolcall_end",
                "contentIndex": 1,
                "toolCall": {"id": "tc-1", "name": "bash", "arguments": {"command": "npm test"}},
            },
        },
        {
            "type": "tool_execution_start",
            "toolCallId": "tc-1",
            "toolName": "bash",
            "args": {"command": "timeout --kill-after=5s 1800s bwrap --ro-bind / / bash -c ..."},
        },
        {
            "type": "tool_execution_update",
            "toolCallId": "tc-1",
            "toolName": "bash",
            "partialResult": {"content": [{"type": "text", "text": "running suite..."}]},
        },
        {
            "type": "tool_execution_end",
            "toolCallId": "tc-1",
            "toolName": "bash",
            "result": {"content": [{"type": "text", "text": "all passed"}]},
            "isError": False,
        },
        {"type": "compaction_start", "reason": "threshold"},
        {
            "type": "compaction_end",
            "reason": "threshold",
            "result": {"tokensBefore": 1000, "estimatedTokensAfter": 300},
            "aborted": False,
            "willRetry": False,
        },
        {
            "type": "auto_retry_start",
            "attempt": 1,
            "maxAttempts": 3,
            "delayMs": 1000,
            "errorMessage": "503",
        },
        {"type": "auto_retry_end", "success": True, "attempt": 2},
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_start", "contentIndex": 0},
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "Done."},
        },
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "stop",
                "content": [{"type": "text", "text": "Done."}],
                "usage": {"input": 10, "output": 5, "totalTokens": 15},
            },
        },
        {"type": "agent_settled"},
    ):
        session._events.put(ev)

    turn = session.prompt("check")
    assert turn.text == "Done."
    assert events[0] == {"type": "sadoc_prompt_start", "model": "test", "mode": "edit"}
    assert events[-1]["type"] == "sadoc_prompt_end"
    assert events[-1]["settled"] is True
    assert events[-1]["stop_reason"] == "stop"
    assert events[-1]["error"] is None
    assert events[-1]["usage"] == {"input": 10, "output": 5, "totalTokens": 15}
    subtypes = [
        (ev.get("assistantMessageEvent") or {}).get("type")
        for ev in events
        if ev.get("type") == "message_update"
    ]
    assert "toolcall_delta" not in subtypes
    assert "thinking_delta" in subtypes
    assert "text_delta" in subtypes
    tool_start = next(ev for ev in events if ev.get("type") == "tool_execution_start")
    assert tool_start["displayCommand"] == "npm test"
    tool_upd = next(ev for ev in events if ev.get("type") == "tool_execution_update")
    assert tool_upd["output"] == "running suite..."
    tool_end = next(ev for ev in events if ev.get("type") == "tool_execution_end")
    assert tool_end["output"] == "all passed"
    assert tool_end["isError"] is False
    assert tool_end["duration_s"] >= 0
    assert {ev["type"] for ev in events} >= {
        "compaction_start",
        "compaction_end",
        "auto_retry_start",
        "auto_retry_end",
    }


def test_on_event_emits_prompt_end_on_error_and_ignores_callback_exceptions(tmp_path):
    def broken_callback(_event):
        raise RuntimeError("telemetry error")

    session = PiSession(
        tmp_path, PiModel("test", "http://localhost:1", "test"), tmp_path, on_event=broken_callback
    )
    session._proc = Mock()
    session._proc.poll.return_value = None
    session._events.put(
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "stop",
                "content": [{"type": "text", "text": "OK"}],
            },
        }
    )
    session._events.put({"type": "agent_settled"})
    assert session.prompt("hi").text == "OK"

    recorded: list[dict] = []
    failing = PiSession(
        tmp_path, PiModel("test", "http://localhost:1", "test"), tmp_path, on_event=recorded.append
    )
    failing._proc = Mock()
    failing._proc.poll.return_value = None
    failing._events.put({"type": "agent_settled"})
    with pytest.raises(PiIncompleteResponse):
        failing.prompt("hi")
    assert recorded[-1]["type"] == "sadoc_prompt_end"
    assert "empty response" in (recorded[-1]["error"] or "")


def test_rpc_bash_streams_events_and_handles_timeout(tmp_path):
    events: list[dict] = []
    session = PiSession(
        tmp_path, PiModel("test", "http://localhost:1", "test"), tmp_path, on_event=events.append
    )
    session._proc = Mock()
    session._proc.poll.return_value = None
    session._events.put({"type": "bash_execution_update", "id": "req-1", "delta": "step 1\n"})
    session._events.put(
        {
            "type": "response",
            "id": "req-1",
            "success": True,
            "data": {"output": "step 1\ndone\n", "exitCode": 0},
        }
    )
    resp = session.bash("make test")
    assert resp["data"]["exitCode"] == 0
    assert [ev["type"] for ev in events] == [
        "tool_execution_start",
        "tool_execution_update",
        "tool_execution_end",
    ]
    assert events[0]["displayCommand"] == "make test"
    assert events[0]["rpc"] is True
    assert events[1]["output"] == "step 1\n"
    assert events[2]["isError"] is False
    assert events[2]["output"] == "step 1\ndone\n"

    timeout_events: list[dict] = []
    timed = PiSession(
        tmp_path,
        PiModel("test", "http://localhost:1", "test"),
        tmp_path,
        on_event=timeout_events.append,
    )
    timed._proc = Mock()
    timed._proc.poll.return_value = None
    timed._events.put({"type": "bash_execution_update", "id": "req-1", "delta": "halfway\n"})
    with pytest.raises(PiError, match="make hang"):
        timed.bash("make hang", timeout=0.01)
    assert [ev["type"] for ev in timeout_events] == [
        "tool_execution_start",
        "tool_execution_update",
        "tool_execution_end",
    ]
    assert timeout_events[-1]["isError"] is True
    assert timeout_events[-1]["output"] == "halfway\n"
    assert json.loads(timed.diagnostics())["active_tools"][0]["command"] == "make hang"
