"""HTTP contract for configuration edits and model-proposed repairs."""

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from sadoc.config import Config, ModelSpec, Service, load
from sadoc.ui import ActivityHub, UIServer
from sadoc.ui_chat import _changed_lines
from sadoc.ui_config import ConfigEditor, EditorError, _request_completion

TOKEN = "config-ui-test"


def test_highlight_separates_edits_around_repeated_lines():
    middle = ["# Keep this note", ""] * 122
    before = ["[run]", "workers = 1", *middle, "# Old footer"]
    after = ["[run]", "workers = 2", "# Added comment", *middle]
    assert _changed_lines("\r\n".join(before), "\n".join(after)) == [[1, 3], [247, 247]]


def call(url, path="/api/config", body=None, *, auth=True, action=True):
    headers = {"Authorization": f"Bearer {TOKEN}"} if auth else {}
    if body is not None:
        headers["Content-Type"] = "application/json"
        if action:
            headers["X-Sadoc-Action"] = "config"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url + path, data=data, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=5)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.status, json.load(response)


@pytest.fixture
def model():
    requests = []
    replies = []

    class ModelHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            assert self.headers.get("Authorization") is None
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            reply = replies.pop(0)
            if isinstance(reply, HTTPStatus):
                self.send_error(reply)
                return
            content = json.dumps(reply)
            body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests, replies
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def editor(tmp_path, model):
    path = tmp_path / "custom.toml"
    path.write_bytes(b"# Keep this comment\r\n[run]\r\nworkers = 1\r\n")
    path.chmod(0o640)
    cfg = Config(
        service=Service(ui_port=0),
        default_model=ModelSpec(base_url=model[0]),
        notify={"smtp_password_env": "SADOC_TEST_MAIL_CREDENTIAL"},
    )
    server = UIServer(cfg, tmp_path / "state.db", ActivityHub(), config_path=path, auth_token=TOKEN)
    try:
        yield server.start(), path
    finally:
        server.stop()


def test_save_preserves_text_and_rejects_stale_drafts(editor):
    url, path = editor
    status, config = call(url)
    assert status == 200
    assert config["text"] == path.read_bytes().decode()
    update = {"text": config["text"].replace("= 1", "= 2"), "revision": config["revision"]}
    status, saved = call(url, "/api/config/save", update)
    assert status == 200
    assert saved["revision"] != config["revision"]
    assert path.read_bytes() == update["text"].encode()
    assert path.stat().st_mode & 0o777 == 0o640
    assert load(path).run_workers == 2

    assert call(url, "/api/config/save", update)[0] == 409
    path.write_text("[run]\nworkers = 3\n")
    assert call(url, "/api/config/save", {**update, "revision": saved["revision"]})[0] == 409
    assert load(path).run_workers == 3


@pytest.mark.parametrize("same_content", [False, True])
def test_retargeted_config_link_rejects_stale_draft(editor, same_content):
    url, path = editor
    old_target = path.with_name("old.toml")
    path.rename(old_target)
    path.symlink_to(old_target)
    _, first = call(url)
    new_target = path.with_name("new.toml")
    new_target.write_bytes(old_target.read_bytes() if same_content else b"[run]\nworkers = 2\n")
    path.unlink()
    path.symlink_to(new_target)

    update = {"text": "[run]\nworkers = 3\n", "revision": first["revision"]}
    assert call(url, "/api/config/save", update)[0] == 409
    _, current = call(url)
    assert call(url, "/api/config/save", {**update, "revision": current["revision"]})[0] == 200
    assert load(old_target).run_workers == 1
    assert path.is_symlink()
    assert load(new_target).run_workers == 3


def test_preserves_existing_unrecognized_settings(editor):
    url, path = editor
    path.write_text("legacy_setting = true\n")
    _, current = call(url)
    text = current["text"] + "dry_run = true\n"
    assert call(url, "/api/config/save", {"text": text, "revision": current["revision"]})[0] == 200
    assert path.read_text() == text


@pytest.mark.parametrize(
    ("text", "diagnostic"),
    [
        ("[run", "invalid TOML"),
        ("[run]\nworkers = @", "invalid TOML"),
        ("[run]\nworkers = 4", "run.workers"),
        ("[service]\nwindow = '29:00-06:00'", "service.window"),
        ("scope = false", "scope"),
        ("[models.config]\nbase_url = 42", "models.config.base_url"),
        ("[notify]\nenabled = true\nbackend = 42", "notify.backend"),
        ("[scope]\ninclude = 'one-repo'", "scope.include"),
        ("[merge]\nauto_merge_tiers = []", "merge.auto_merge_tiers"),
    ],
)
def test_invalid_draft_is_rejected_with_diagnostic(editor, text, diagnostic):
    url, path = editor
    _, config = call(url)
    status, result = call(url, "/api/config/save", {"text": text, "revision": config["revision"]})
    assert status == 422
    assert diagnostic in result["error"]
    assert result["location"]["line"] == len(text.splitlines())
    assert path.read_bytes().decode() == config["text"]


def test_repair_uses_validation_error_and_leaves_save_to_operator(editor, model):
    url, path = editor
    _, requests, replies = model
    original = path.read_bytes()
    draft = "[run]\nworkers = 4\n"
    repaired = draft.replace("4", "3")
    replies.append({"reply": "Sadoc supports up to three workers.", "text": repaired})
    status, proposal = call(
        url, "/api/config/chat", {"text": draft, "messages": [], "repair": True}
    )
    assert status == 200
    assert proposal == {"reply": "Sadoc supports up to three workers.", "text": repaired}
    assert "run.workers must be" in requests[0]["messages"][-1]["content"]
    assert draft.strip().replace("\n", "\\n") in requests[0]["messages"][-1]["content"]
    assert "tools" not in requests[0]
    assert path.read_bytes() == original


def test_chat_uses_history_and_refuses_invalid_model_output(editor, model):
    url, path = editor
    _, requests, replies = model
    replies.append({"reply": "Changed the limit.", "text": "[run]\nworkers = 5"})
    history = [
        {"role": "user", "content": "Help me change the worker limit."},
        {"role": "assistant", "content": "How many workers?"},
        {"role": "user", "content": "Use two."},
    ]
    status, result = call(url, "/api/config/chat", {"text": path.read_text(), "messages": history})
    assert status == 502
    assert "run.workers" in result["error"]
    assert requests[0]["messages"][1:3] == history[:2]
    assert json.loads(requests[0]["messages"][-1]["content"])["request"] == "Use two."
    assert load(path).run_workers == 1


@pytest.mark.parametrize(
    ("failure", "status", "diagnostic"),
    [
        (TimeoutError(), 504, "timed out waiting for the model (limit: 15 minutes)"),
        (urllib.error.URLError(TimeoutError()), 504, "timed out waiting for the model"),
        (urllib.error.HTTPError("", 504, "", {}, None), 504, "reported a timeout (HTTP 504)"),
        (urllib.error.HTTPError("", 503, "", {}, None), 502, "endpoint returned HTTP 503"),
        (urllib.error.URLError(ConnectionRefusedError()), 502, "Could not reach"),
    ],
)
def test_chat_reports_model_failure(monkeypatch, failure, status, diagnostic):
    def fail(request, timeout):
        assert timeout == 15 * 60
        raise failure

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    with pytest.raises(EditorError) as caught:
        _request_completion(ModelSpec(), [{"role": "user", "content": "Help"}])
    assert caught.value.status == status
    assert diagnostic in str(caught.value)


@pytest.mark.parametrize(
    "output",
    [
        b"startup message\n{}",
        b"null",
        b'{"reply": "ok"}',
        b'{"reply": "ok", "text": []}',
        b'{"error": "failure", "status": "invalid"}',
        b'{"error": [], "status": 504}',
        b'{"error": "failure", "status": 200}',
    ],
)
def test_invalid_child_output_returns_bad_gateway(tmp_path, monkeypatch, output):
    child = subprocess.CompletedProcess([], 0, stdout=output)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: child)
    editor = ConfigEditor(tmp_path / "config.toml", Config())
    with pytest.raises(EditorError, match="unreadable response") as caught:
        editor._complete([])
    assert caught.value.status == 502


@pytest.mark.parametrize(
    ("model_status", "editor_status", "message"),
    [
        (
            HTTPStatus.GATEWAY_TIMEOUT,
            504,
            "The model endpoint reported a timeout (HTTP 504). Try again.",
        ),
        (HTTPStatus.SERVICE_UNAVAILABLE, 502, "The model endpoint returned HTTP 503."),
    ],
)
def test_chat_relays_child_error_to_http_client(
    editor, model, model_status, editor_status, message
):
    url, _ = editor
    _, _, replies = model
    replies.append(model_status)
    body = {"text": "", "messages": [{"role": "user", "content": "Help"}]}
    status, result = call(url, "/api/config/chat", body)
    assert status == editor_status
    assert result["error"] == message


def test_configuration_conversation_keeps_model_timeout(editor, model):
    url, _ = editor
    _, _, replies = model
    replies.append(HTTPStatus.GATEWAY_TIMEOUT)
    endpoint = "/api/config/conversation"
    status, transcript = call(url, endpoint, {"text": "", "message": "Help"})
    assert status == 200
    turn_id = transcript["turns"][0]["id"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status, transcript = call(url, endpoint)
        assert status == 200
        (turn,) = transcript["turns"]
        if turn["error"]:
            assert turn["id"] == turn_id
            assert turn["error"] == "The model endpoint reported a timeout (HTTP 504). Try again."
            break
        time.sleep(0.02)
    else:
        pytest.fail("The background model timeout did not reach the conversation")


def test_child_crash_logs_redacted_diagnostic(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("MODEL_API_KEY", "example-secret-value")

    def crash(*args, **kwargs):
        raise subprocess.CalledProcessError(
            1, [], stderr=b"TypeError: could not process example-secret-value"
        )

    monkeypatch.setattr(subprocess, "run", crash)
    editor = ConfigEditor(tmp_path / "config.toml", Config())
    with pytest.raises(EditorError, match="request failed") as caught:
        editor._complete([])
    assert caught.value.status == 502
    assert "TypeError: could not process [REDACTED]" in caplog.text
    assert "example-secret-value" not in caplog.text
    assert "TypeError" not in str(caught.value)


def test_chat_deadline_closes_trickling_response_and_allows_retry(tmp_path, model, monkeypatch):
    disconnected = threading.Event()

    class SlowModel(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b" ")
                    time.sleep(0.05)
            except ConnectionError:
                disconnected.set()

    editor = ConfigEditor(tmp_path / "config.toml", Config())
    body = {"text": "", "messages": [{"role": "user", "content": "Help"}]}
    with ThreadingHTTPServer(("127.0.0.1", 0), SlowModel) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            editor.model.base_url = f"http://127.0.0.1:{server.server_port}"
            with monkeypatch.context() as patch:
                patch.setattr("sadoc.ui_config._CONFIG_MODEL_TIMEOUT_MINUTES", 2 / 60)
                with pytest.raises(EditorError, match="timed out") as caught:
                    editor.chat(body)
            assert caught.value.status == 504
            assert disconnected.wait(2)
        finally:
            server.shutdown()
            thread.join()

    editor.model.base_url, _, replies = model
    replies.append({"reply": "Ready.", "text": None})
    assert editor.chat(body)["reply"] == "Ready."


def test_config_requires_auth_and_action_header(editor, model, monkeypatch):
    url, _ = editor
    _, requests, _ = model
    body = {"text": "", "messages": [{"role": "user", "content": "Can you help?"}]}
    assert call(url, auth=False)[0] == 401
    assert call(url, "/api/config/chat", body, auth=False)[0] == 401
    assert call(url, "/api/config/save", body, action=False)[0] == 403
    assert call(url, "/api/config/restart", {}, auth=False)[0] == 401
    assert call(url, "/api/config/restart", {}, action=False)[0] == 403
    assert call(url, "/api/config/restart", {})[0] == 503
    monkeypatch.setenv("GH_TOKEN", "test-token-with-mutation-scope")
    body["text"] = "# test-token-with-mutation-scope"
    assert call(url, "/api/config/chat", body)[0] == 422
    assert requests == []


@pytest.mark.parametrize("supervised", [False, True])
def test_serve_restarts_with_saved_config(tmp_path, supervised):
    # Exercise the actual CLI and listener. Keep repository discovery offline.
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\necho '[]'\n")
    gh.chmod(0o755)
    path = tmp_path / "custom.toml"
    path.write_text('[service]\ntimezone = "UTC"\n')
    env = {
        "HOME": str(tmp_path),
        "PATH": str(tmp_path) + os.pathsep + os.defpath,
        "SADOC_UI_TOKEN": TOKEN,
        "SADOC_SUPERVISED_RESTART": str(int(supervised)),
    }
    log = tmp_path / "service.log"
    command = [
        sys.executable,
        "-m",
        "sadoc.cli",
        "--config",
        str(path),
        "--dry-run",
        "serve",
        "--port",
        "0",
    ]
    with (
        log.open("w") as output,
        subprocess.Popen(command, env=env, stdout=output, stderr=output) as proc,
    ):

        def wait_for_listener(number):
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and proc.poll() is None:
                urls = re.findall(r"UI listening on (http://\S+)", log.read_text())
                if len(urls) >= number:
                    return urls[number - 1]
                time.sleep(0.05)
            pytest.fail(log.read_text())

        try:
            url = wait_for_listener(1)
            _, snapshot = call(url)
            assert snapshot["can_restart"] and not snapshot["restart_pending"]
            original = {"revision": snapshot["revision"], "instance": snapshot["instance"]}
            path.write_text("[invalid")
            _, invalid = call(url)
            assert (
                call(url, "/api/config/restart", {**original, "revision": invalid["revision"]})[0]
                == 422
            )
            _, saved = call(
                url,
                "/api/config/save",
                {
                    "revision": invalid["revision"],
                    "text": '[service]\ntimezone = "Europe/Warsaw"\n',
                },
            )
            assert call(url, "/api/config/restart", original)[0] == 409
            request = {**original, "revision": saved["revision"]}
            assert call(url, "/api/config/restart", request) == (202, {"restart_pending": True})
            if supervised:
                assert proc.wait(timeout=8) == 0
            else:
                url = wait_for_listener(2)
                assert call(url, "/api/overview")[1]["service"]["timezone"] == "Europe/Warsaw"
                assert call(url)[1]["instance"] != original["instance"]
                assert call(url, "/api/config/restart", request)[0] == 409
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


def test_config_chat_blocks_configured_notification_secret(editor, model, monkeypatch):
    url, _ = editor
    _, requests, _ = model
    monkeypatch.setenv("SADOC_TEST_MAIL_CREDENTIAL", "custom-mail-credential")
    body = {
        "text": "",
        "messages": [{"role": "user", "content": "I pasted custom-mail-credential in the chat."}],
    }
    assert call(url, "/api/config/chat", body)[0] == 422
    assert requests == []


def test_remote_editor_requires_verified_auth(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("")
    cfg = Config(service=Service(ui_host="0.0.0.0", ui_port=0))
    server = UIServer(
        cfg,
        tmp_path / "state.db",
        ActivityHub(),
        config_path=path,
        auth_token="",
        trust_proxy_auth=True,
        trusted_proxies="",
    )
    try:
        server.start()
        url = f"http://127.0.0.1:{server.port}"
        assert call(url, auth=False)[0] == 403
        assert call(url, "/api/config/chat", {"text": ""}, auth=False)[0] == 403
        assert (
            call(
                url,
                "/api/config/save",
                {"text": "dry_run = true", "revision": "missing"},
                auth=False,
            )[0]
            == 403
        )
        assert path.read_text() == ""
    finally:
        server.stop()


def test_reference_guides_chat_and_accepts_documented_overrides(editor, model):
    url, path = editor
    _, requests, replies = model
    _, snapshot = call(url)
    reference = snapshot["reference"]
    draft = '[scope]\nminimum_release_age_days = 3\n[repos."o/r"]\nexempt_security_fixes = false\n'
    assert (
        call(url, "/api/config/save", {"text": draft, "revision": snapshot["revision"]})[0] == 200
    )
    replies.append({"reply": "The repo inherits the three-day wait.", "text": None})
    status, answer = call(
        url,
        "/api/config/chat",
        {
            "text": draft,
            "messages": [{"role": "user", "content": "When are updates eligible for o/r?"}],
        },
    )
    assert status == 200 and answer["text"] is None
    instructions = requests[0]["messages"][0]["content"]
    assert reference["scope"]["minimum_release_age_days"] in instructions
    assert reference['repos."owner/name"']["exempt_security_fixes"] in instructions
    assert path.read_text() == draft


def test_config_conversation_survives_reload_during_reply(editor, monkeypatch):
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from test_ui_live_wire_browser import (
        _close_chromium,
        _find_chromium,
        _launch_chromium_page,
        _short_temp_base,
    )

    browser = _find_chromium()
    if not browser:
        pytest.skip("Chromium is required for the conversation reload test")
    started, finish = threading.Event(), threading.Event()
    url, path = editor
    header = "".join(f"# Setting {i}\n" for i in range(50))
    path.write_bytes(header.replace("\n", "\r\n").encode() + path.read_bytes())
    proposal = header + "[run]\nworkers = 2"

    def respond(self, messages):
        started.set()
        assert finish.wait(15)
        return "Use two workers.", proposal

    monkeypatch.setattr(ConfigEditor, "_complete", respond)
    with TemporaryDirectory(prefix="sd-chat-", dir=_short_temp_base()) as profile:
        proc, page = _launch_chromium_page(browser, Path(profile))
        try:
            page._send_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": "delete URLSearchParams.prototype.size"},
            )
            page.navigate(url)
            page.evaluate(
                'fetch("/api/auth", {method:"POST", headers:{"Content-Type":"application/json"},'
                f'body:JSON.stringify({{token:"{TOKEN}"}})}})'
            )
            page.navigate(url)
            open_config = """document.querySelector('.index-tab[data-view="config"]').click()"""
            page.evaluate(open_config)
            page.wait_for(
                'document.querySelector("#config-message:enabled:not([readonly])") !== null'
            )
            page.evaluate("""
                const input = document.querySelector("#config-message");
                input.value = "Change the worker count";
                input.dispatchEvent(new Event("input"));
            """)
            for modifier in ["shiftKey", "isComposing"]:
                assert page.evaluate(
                    'input.dispatchEvent(new KeyboardEvent("keydown", '
                    f'{{key:"Enter", cancelable:true, {modifier}:true}}))'
                )
            assert not started.is_set()
            page.evaluate('input.dispatchEvent(new KeyboardEvent("keydown", {key:"Enter"}))')
            assert started.wait(3), page.evaluate(
                'document.querySelector("#config-chat-status").textContent'
            )
            page.reload()
            page.evaluate(open_config)
            page.wait_for(
                'document.querySelector("#config-messages").textContent.includes("worker count")'
            )
            assert page.evaluate('document.querySelector("#config-message").readOnly')
            page.wait_for(
                """performance.getEntriesByType("resource").some(({name}) => {
                    const url = new URL(name);
                    return url.pathname === "/api/config/conversation" && url.searchParams.get("known");
                })"""
            )
            page.evaluate("""
                const draft = document.querySelector("#config-text");
                const original = draft.value;
                draft.value = "[run]\\nworkers = 42";
                draft.dispatchEvent(new Event("input"));
                document.querySelector("#config-save").click();
            """)
            page.wait_for(
                'document.querySelector("#config-status").textContent.includes("Automatic repair could not start")'
            )
            page.evaluate('draft.value = original; draft.dispatchEvent(new Event("input"));')
            finish.set()
            page.wait_for(
                'document.querySelector("#config-messages").textContent.includes("Use two workers.")'
            )
            assert page.evaluate("draft.value") == proposal
            assert (
                page.evaluate('document.querySelector(".toml-changed").textContent')
                == "workers = 2"
            )
            assert (
                page.evaluate('document.querySelector(".toml-deleted-before").textContent')
                == "[run]"
            )
            assert "workers = 1" in path.read_text()
            assert page.evaluate("""
                const change = document.querySelector(".toml-changed").getBoundingClientRect();
                const viewport = draft.getBoundingClientRect();
                draft.scrollTop > 0 && change.top >= viewport.top && change.bottom <= viewport.bottom
            """)
            page.evaluate('document.querySelector("#config-save").click()')
            page.wait_for(
                'document.querySelector("#config-save").disabled && !document.querySelector(".toml-changed")'
            )
            assert path.read_bytes() == proposal.replace("\n", "\r\n").encode()

            # A later reply must not replace edits made while the agent was responding.
            started.clear()
            finish.clear()
            page.evaluate("""
                draft.value = original;
                draft.dispatchEvent(new Event("input"));
                const message = document.querySelector("#config-message");
                message.value = "Use two workers again";
                message.dispatchEvent(new Event("input"));
                document.querySelector("#config-send").click();
            """)
            assert started.wait(3)
            page.evaluate('draft.value += "# my edit"; draft.dispatchEvent(new Event("input"));')
            finish.set()
            page.wait_for(
                'document.querySelector("#config-status").textContent.includes("different draft")'
            )
            assert page.evaluate("draft.value").endswith("# my edit")
            assert not page.evaluate('!!document.querySelector(".toml-changed")')
            assert page.exceptions == []
        finally:
            finish.set()
            _close_chromium(proc, page)


def test_rejected_secrets_never_enter_conversation(editor, monkeypatch):
    url, path = editor
    endpoint = "/api/config/conversation"
    monkeypatch.setenv("SADOC_TEST_MAIL_CREDENTIAL", "test-mail-password")
    for body in [
        {"message": "test-mail-password", "text": path.read_text()},
        {"message": "Review this", "text": "# test-mail-password"},
    ]:
        assert call(url, endpoint, body)[0] == 422
    assert call(url, endpoint)[1]["turns"] == []


def test_reopening_chat_db_recovers_completed_and_interrupted_turns(editor, monkeypatch):
    import sqlite3
    from contextlib import closing

    from sadoc.ui_chat import CHAT_SCHEMA

    url, path = editor
    with closing(sqlite3.connect(path.parent / "state.db")) as conn, conn:
        conn.executescript(CHAT_SCHEMA)
        conn.executemany(
            "INSERT INTO editor_chat(scope,message,draft,result) VALUES('config', ?, '', ?)",
            [("First", json.dumps({"reply": "Done", "text": None})), ("Second", None)],
        )
    status, transcript = call(url, "/api/config/conversation")
    assert status == 200
    first, second = transcript["turns"]
    assert first["result"]["reply"] == "Done"
    assert second["message"] == "Second" and "restarted" in second["error"]

    monkeypatch.setattr("sadoc.ui_chat.CHAT_PAGE_SIZE", 1)
    endpoint = "/api/config/conversation"
    _, newest = call(url, endpoint)
    assert newest["turns"] == [second] and newest["has_earlier"]
    assert call(url, endpoint + "?known=" + newest["version"])[1] == {"unchanged": True}
    _, earlier = call(url, endpoint + "?before=" + str(second["id"]))
    assert earlier["turns"] == [first] and not earlier["has_earlier"]
