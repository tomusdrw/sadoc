"""End-to-end headless Chromium browser smoke test for Live Wire."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from sadoc.config import Config, Service
from sadoc.state import State
from sadoc.ui import ActivityHub, UIServer

_BROWSER_ENV_VARS = (
    "SADOC_UI_TOKEN",
    "SADOC_UI_TRUSTED_PROXIES",
    "SADOC_UI_TRUSTED_PROXY_HOST",
    "SADOC_UI_TRUST_PROXY_AUTH",
    "SADOC_UI_ALLOWED_HOSTS",
)


def _find_chromium() -> str | None:
    return (
        shutil.which("google-chrome")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
    )


def _short_temp_base() -> str | None:
    if len(tempfile.gettempdir()) <= 32:
        return None
    for candidate in ("/tmp", "/var/tmp"):
        if os.path.isdir(candidate) and os.access(candidate, os.W_OK | os.X_OK):
            return candidate
    return None


def _http_get_json_direct(url: str, *, timeout: float = 5.0) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class _CDPPage:
    """Minimal Python stdlib Chrome DevTools Protocol client over RFC 6455 WebSocket."""

    def __init__(self, ws_url: str) -> None:
        parsed = urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        sock = socket.create_connection((host, port), timeout=10.0)
        sock.settimeout(10.0)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.sendall(handshake)

        raw = bytearray()
        while b"\r\n\r\n" not in raw:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise RuntimeError("EOF during CDP WebSocket handshake")
            raw.extend(chunk)
        header, rest = bytes(raw).split(b"\r\n\r\n", 1)
        status_line = header.splitlines()[0]
        if b" 101 " not in status_line:
            sock.close()
            raise RuntimeError(f"Unexpected CDP handshake response: {status_line!r}")

        self._sock = sock
        self._buf = bytearray(rest)
        self._next_id = 0
        self.exceptions: list[str] = []
        self.console_errors: list[str] = []
        self.network_requests: list[str] = []

        self._send_cmd("Page.enable")
        self._send_cmd("Runtime.enable")
        self._send_cmd("Network.enable")

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        frame = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            frame.append(0x80 | length)
        elif length < 65536:
            frame.append(0x80 | 126)
            frame.extend(struct.pack("!H", length))
        else:
            frame.append(0x80 | 127)
            frame.extend(struct.pack("!Q", length))
        frame.extend(mask)
        frame.extend(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(frame))

    def _read_exact(self, count: int) -> bytes:
        while len(self._buf) < count:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise EOFError("CDP WebSocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:count])
        del self._buf[:count]
        return out

    def _recv_message(self) -> dict[str, Any]:
        chunks: list[bytes] = []
        msg_opcode: int | None = None
        while True:
            b1, b2 = self._read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            data = self._read_exact(length)
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))

            if opcode == 0x8:
                raise EOFError("CDP WebSocket closed")
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue

            if opcode != 0x0:
                msg_opcode = opcode
            chunks.append(data)
            if fin:
                if msg_opcode == 0x1 or msg_opcode is None:
                    return json.loads(b"".join(chunks).decode("utf-8"))
                chunks.clear()
                msg_opcode = None

    def _handle_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            text = details.get("text") or "Uncaught JS exception"
            desc = (details.get("exception") or {}).get("description")
            self.exceptions.append(f"{text}: {desc}" if desc else str(text))
        elif method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            parts = [
                str(arg.get("value") if "value" in arg else arg.get("description") or "")
                for arg in (params.get("args") or [])
            ]
            self.console_errors.append(" ".join(p for p in parts if p) or "console.error")
        elif method == "Network.requestWillBeSent":
            url = (params.get("request") or {}).get("url")
            if isinstance(url, str):
                self.network_requests.append(url)

    def _send_cmd(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 10.0
    ) -> dict[str, Any]:
        self._next_id += 1
        cmd_id = self._next_id
        payload = json.dumps({"id": cmd_id, "method": method, "params": params or {}}).encode(
            "utf-8"
        )
        self._sock.settimeout(timeout)
        self._send_frame(0x1, payload)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for CDP response to {method}")
            self._sock.settimeout(remaining)
            msg = self._recv_message()
            if msg.get("id") == cmd_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                return msg.get("result") or {}
            if "method" in msg:
                self._handle_event(msg)

    def request_count(self, path: str) -> int:
        return sum(1 for url in self.network_requests if urlparse(url).path == path)

    def live_request_count(self) -> int:
        return self.request_count("/api/live")

    def evaluate(self, expression: str) -> Any:
        result = self._send_cmd(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            desc = (details.get("exception") or {}).get("description") or details.get("text")
            raise AssertionError(f"JS exception evaluating {expression!r}: {desc}")
        return (result.get("result") or {}).get("value")

    def wait_for(self, expression: str, *, timeout: float = 10.0, desc: str = "") -> Any:
        deadline = time.monotonic() + timeout
        last_val: Any = None
        while True:
            try:
                last_val = self.evaluate(expression)
                if last_val:
                    return last_val
            except (RuntimeError, AssertionError) as exc:
                msg = str(exc)
                transient = any(
                    marker in msg
                    for marker in (
                        "Execution context was destroyed",
                        "Cannot find context with specified id",
                        "Inspected target navigated or closed",
                    )
                )
                if not transient:
                    raise
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"Timed out waiting for {desc or expression}; last={last_val!r}"
                )
            time.sleep(0.03)

    def navigate(self, url: str) -> None:
        self._send_cmd("Page.navigate", {"url": url})
        self.wait_for('document.readyState === "complete"', desc="initial page load")

    def reload(self) -> None:
        self.evaluate("window.__smokeReload = 1")
        self._send_cmd("Page.reload", {"ignoreCache": True})
        self.wait_for(
            "window.__smokeReload === undefined "
            '&& document.readyState === "complete" '
            '&& document.getElementById("conn-indicator")?.dataset.state === "live"',
            desc="page reload and live SSE reconnect",
        )

    def close(self) -> None:
        with suppress(OSError):
            self._sock.close()


def _launch_chromium_page(browser: str, tmp_dir: Path) -> tuple[subprocess.Popen[str], _CDPPage]:
    profile_dir = tmp_dir / "p"
    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_dir)
    env["TEMP"] = str(tmp_dir)
    env["TMP"] = str(tmp_dir)

    proc = subprocess.Popen(
        [
            browser,
            "--headless",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--window-size=1440,900",
            "--remote-debugging-port=0",
            f"--user-data-dir={profile_dir}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )

    ws_holder: list[str] = []
    stderr_tail: deque[str] = deque(maxlen=200)
    ready = threading.Event()

    def drain_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_tail.append(line.rstrip("\n"))
            if not ws_holder:
                match = re.search(r"DevTools listening on (ws://\S+)", line)
                if match:
                    ws_holder.append(match.group(1))
                    ready.set()
        ready.set()

    stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
    stderr_thread.start()

    try:
        # A cold browser on a hosted runner can take longer than 15s to expose DevTools.
        if not ready.wait(timeout=45.0) or not ws_holder:
            tail = "\n".join(stderr_tail)
            raise RuntimeError(
                f"Chromium did not expose a DevTools WebSocket (rc={proc.poll()}):\n{tail}"
            )
        ws_browser = ws_holder[0]
        hostport = urlparse(ws_browser).netloc
        deadline = time.monotonic() + 5.0
        targets: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            try:
                targets = _http_get_json_direct(f"http://{hostport}/json/list", timeout=2.0)
                if any(t.get("type") == "page" and t.get("webSocketDebuggerUrl") for t in targets):
                    break
            except (urllib.error.URLError, OSError):
                time.sleep(0.05)
        page_ws = next(
            (t["webSocketDebuggerUrl"] for t in targets if t.get("type") == "page"),
            None,
        )
        if not page_ws:
            raise RuntimeError(f"No page DevTools target found: {targets!r}")
        page = _CDPPage(page_ws)
    except Exception:
        proc.terminate()
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        stderr_thread.join(timeout=2)
        raise

    proc._sadoc_stderr_thread = stderr_thread  # type: ignore[attr-defined]
    return proc, page


def _close_chromium(proc: subprocess.Popen[str], page: _CDPPage | None) -> None:
    if page is not None:
        page.close()
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    stderr_thread = getattr(proc, "_sadoc_stderr_thread", None)
    if stderr_thread is not None:
        stderr_thread.join(timeout=2)


def test_tokenless_dashboard_without_live_previews(tmp_path, monkeypatch):
    browser = _find_chromium()
    if not browser:
        pytest.skip("Chromium/Chrome is required for the dashboard browser test")
    for var in (*_BROWSER_ENV_VARS, "SADOC_UI_UNSAFE_LIVE"):
        monkeypatch.delenv(var, raising=False)

    cfg = Config(service=Service(ui=True, ui_host="0.0.0.0", ui_port=0))
    server = UIServer(cfg, tmp_path / "empty.db", ActivityHub())
    server.start()
    url = f"http://127.0.0.1:{server.port}"
    try:
        with tempfile.TemporaryDirectory(prefix="sd-ui-", dir=_short_temp_base()) as short_dir:
            proc, page = _launch_chromium_page(browser, Path(short_dir))
            try:
                for _ in range(2):
                    page.navigate(url)
                    page.wait_for(
                        'document.getElementById("conn-indicator")?.dataset.state === "disabled"'
                        ' && document.getElementById("last-sync").textContent.startsWith("Synced")',
                        desc="dashboard loaded with previews disabled",
                    )
                    assert page.evaluate(
                        'document.querySelector("#auth-backdrop").offsetHeight === 0'
                    )
                    assert page.evaluate(
                        'document.querySelector(".live-disabled").offsetHeight > 0'
                    )
                    assert page.evaluate(
                        'document.querySelector(".unsafe-live-warning").offsetHeight === 0'
                    )
                assert page.request_count("/api/stream") == page.live_request_count() == 0
                assert page.exceptions == []
                assert page.console_errors == []
            finally:
                _close_chromium(proc, page)
    finally:
        server.stop()


@pytest.mark.parametrize("mode", ["untrusted", "expired", "token", "mixed"])
def test_dashboard_auth_recovery(tmp_path, monkeypatch, mode):
    browser = _find_chromium()
    if not browser:
        pytest.skip("Chromium/Chrome is required for the dashboard browser test")
    for var in _BROWSER_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SADOC_UI_UNSAFE_LIVE", "1")
    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    token_mode = mode in ("token", "mixed")
    server = UIServer(
        cfg,
        tmp_path / "empty.db",
        ActivityHub(),
        auth_token="secret" if token_mode else "",
        trust_proxy_auth=True,
        trusted_proxies="192.0.2.1" if mode == "untrusted" else "127.0.0.1",
    )
    url = server.start()
    try:
        with tempfile.TemporaryDirectory(prefix="sd-ui-", dir=_short_temp_base()) as short_dir:
            proc, page = _launch_chromium_page(browser, Path(short_dir))
            try:
                if mode == "mixed":
                    # Race a plain proxy 401 against a delayed token challenge at boot.
                    page._send_cmd(
                        "Page.addScriptToEvaluateOnNewDocument",
                        {
                            "source": """
                            const originalFetch = window.fetch;
                            const hold = new Promise(resolve => { window.releaseToken = resolve; });
                            window.fetch = async (...args) => {
                                if (args[0] === "/api/overview") {
                                    return new Response("authentication required", {status: 401});
                                }
                                if (args[0] === "/api/live") {
                                    await hold;
                                    return originalFetch(...args);
                                }
                                return new Response("{}");
                            };
                        """
                        },
                    )
                page.navigate(url)
                live = 'document.getElementById("conn-indicator")?.dataset.state === "live"'
                if mode == "expired":
                    page.wait_for(live)
                    # Nori only serves its login form for a browser navigation.
                    page.evaluate("""
                        window.fetch = async () => new Response("authentication required", {status: 401});
                        document.querySelector("#refresh-btn").click();
                    """)
                page.wait_for('document.querySelector("#auth-backdrop")?.offsetHeight > 0')
                if mode == "mixed":
                    assert page.evaluate('document.querySelector("#auth-reload").offsetHeight > 0')
                    page.evaluate("window.fetch = originalFetch; window.releaseToken()")
                    page.wait_for('document.activeElement?.id === "auth-token-input"', timeout=3)
                    assert (
                        page.evaluate('document.querySelector("#auth-title").textContent')
                        == "Unlock Sadoc"
                    )
                    assert page.evaluate(
                        'document.querySelector("#auth-reload").offsetHeight === 0'
                    )
                assert page.request_count("/api/stream") == (1 if mode == "expired" else 0)
                assert (
                    page.evaluate('document.querySelector("#auth-token-input").offsetHeight > 0')
                    == token_mode
                )
                if token_mode:
                    page.evaluate("""
                        document.querySelector("#auth-token-input").value = "secret";
                        document.querySelector("#auth-form").requestSubmit();
                    """)
                    page.wait_for(live)
                    assert page.request_count("/api/auth") == 1
                elif mode == "expired":
                    assert (
                        page.evaluate('document.querySelector("#auth-reload").textContent')
                        == "Sign in again"
                    )
                    page.evaluate('document.querySelector("#auth-reload").click()')
                    page.wait_for(live)
                    assert page.request_count("/api/stream") == 2
                else:
                    assert (
                        "proxy"
                        in page.evaluate(
                            'document.querySelector("#auth-title").textContent'
                        ).lower()
                    )
                    assert page.evaluate('document.querySelector("#auth-reload").offsetHeight > 0')
                assert page.exceptions == []
            finally:
                _close_chromium(proc, page)
    finally:
        server.stop()


def test_live_wire_browser_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    browser = _find_chromium()
    if not browser:
        pytest.skip("Chromium/Chrome is required for the Live Wire browser smoke test")

    for var in _BROWSER_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("SADOC_UI_UNSAFE_LIVE", "1")
    db_path = tmp_path / "state.db"
    State(db_path).close()

    hub = ActivityHub()
    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    server = UIServer(cfg, db_path, hub)
    url = server.start()

    proc: subprocess.Popen[str] | None = None
    page: _CDPPage | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="sd-lw-", dir=_short_temp_base()) as short_dir:
            proc, page = _launch_chromium_page(browser, Path(short_dir))
            page.navigate(url)
            page.wait_for(
                'document.getElementById("conn-indicator")?.dataset.state === "live" '
                '&& document.getElementById("last-sync")?.textContent.startsWith("Synced")',
                desc="live SSE connection and initial overview sync",
            )

            assert page.evaluate('document.querySelector(".unsafe-live-warning").offsetHeight > 0')
            page.navigate(url)
            page.wait_for(
                'document.getElementById("conn-indicator")?.dataset.state === "live"',
                desc="tokenless live stream reconnected after reload",
            )
            assert page.evaluate('document.querySelector("#auth-backdrop").offsetHeight === 0')
            # 1. Initial idle state
            assert (
                page.evaluate(
                    'getComputedStyle(document.getElementById("overview-pi-status")).display'
                )
                == "none"
            )
            page.evaluate("document.querySelector('.index-tab[data-view=\"logs\"]').click()")
            page.wait_for(
                'document.getElementById("view-logs")?.classList.contains("active") '
                '&& performance.getEntriesByType("resource")'
                '.filter(r => r.name.includes("/api/overview")).length >= 2',
                desc="Chronicle view activation and overview settle",
            )
            idle_state = page.evaluate(
                """(() => ({
                    liveBar: getComputedStyle(document.getElementById("live-task-bar")).display,
                    modeSwitch: getComputedStyle(document.getElementById("wire-mode-switch")).display,
                    piPane: getComputedStyle(document.getElementById("pi-pane")).display,
                    logsPane: getComputedStyle(document.getElementById("logs-pane")).display,
                    panesMode: document.getElementById("wire-panes").dataset.mode,
                    reasoningBtn: document.getElementById("log-reasoning-btn").textContent,
                }))()"""
            )
            assert idle_state["liveBar"] == "none"
            assert idle_state["modeSwitch"] == "none"
            assert idle_state["piPane"] == "none"
            assert idle_state["logsPane"] != "none"
            assert idle_state["panesMode"] == "logs-only"
            assert idle_state["reasoningBtn"] == "Reasoning: On"

            # 2. Active non-Pi job visibility (#live-task-bar shown; Pi controls stay hidden)
            overview_before_job = page.evaluate(
                'performance.getEntriesByType("resource")'
                '.filter(r => r.name.includes("/api/overview")).length'
            )
            hub.job_started(
                {
                    "key": "update:acme/web:1",
                    "kind": "update",
                    "repo": "acme/web",
                    "priority": 30,
                    "estimate": 120.0,
                    "reason": "routine",
                    "attempts": 0,
                    "payload": "{}",
                }
            )
            hub.record_log("Cloning acme/web", repo="acme/web", level="info")
            page.wait_for(
                'getComputedStyle(document.getElementById("live-task-bar")).display !== "none" '
                '&& document.getElementById("pi-status-detail").textContent.includes("Cloning acme/web") '
                '&& document.getElementById("console-output").textContent.includes("Cloning acme/web")',
                desc="active non-Pi job bar and service log",
            )
            non_pi = page.evaluate(
                """(() => ({
                    badge: document.getElementById("pi-status-badge").textContent,
                    meta: document.getElementById("pi-status-meta").textContent,
                    detail: document.getElementById("pi-status-detail").textContent,
                    modeSwitch: getComputedStyle(document.getElementById("wire-mode-switch")).display,
                    piPane: getComputedStyle(document.getElementById("pi-pane")).display,
                    panesMode: document.getElementById("wire-panes").dataset.mode,
                }))()"""
            )
            assert non_pi["badge"] == "update"
            assert "acme/web" in non_pi["meta"]
            assert "Cloning acme/web" in non_pi["detail"]
            assert non_pi["modeSwitch"] == "none"
            assert non_pi["piPane"] == "none"
            assert non_pi["panesMode"] == "logs-only"

            # Wait for the debounced state-triggered refreshActiveView() to finish so its
            # renderConsole() call does not replace the DOM node during Phase 3 delta patching.
            page.wait_for(
                f"performance.getEntriesByType('resource')"
                f'.filter(r => r.name.includes("/api/overview")).length > {overview_before_job}',
                desc="state-triggered overview refresh completion",
            )
            # Yield one macrotask so refreshOverview() -> renderConsole() finishes before Phase 3.
            page.evaluate("new Promise((resolve) => setTimeout(resolve, 20))")

            # 3. Live Pi SSE streaming: item_start, rapid item_delta -> patchPiDeltaDom, XSS, item_end
            hub.record_pi_event(
                {
                    "type": "sadoc_prompt_start",
                    "model": "qwen3-coder",
                    "mode": "edit",
                    "stage": "bump",
                }
            )
            hub.record_pi_event({"type": "turn_start", "stage": "bump"})
            hub.record_pi_event(
                {
                    "type": "message_update",
                    "stage": "bump",
                    "assistantMessageEvent": {"type": "thinking_start", "contentIndex": 0},
                }
            )
            page.wait_for(
                'getComputedStyle(document.getElementById("pi-pane")).display !== "none" '
                '&& getComputedStyle(document.getElementById("wire-mode-switch")).display !== "none" '
                '&& document.getElementById("wire-panes").dataset.mode === "split" '
                '&& Boolean(document.querySelector(".pi-item-thinking .pi-item-body"))',
                desc="Pi stream pane activation and thinking item_start",
            )
            assert "bump · Reasoning" in page.evaluate(
                'document.getElementById("pi-status-badge").textContent'
            )
            assert "qwen3-coder" in page.evaluate(
                'document.getElementById("pi-status-meta").textContent'
            )

            # Tag live DOM node to verify in-place patching by patchPiDeltaDom.
            page.evaluate(
                'document.querySelector(".pi-item-thinking .pi-item-body").__smokePatched = "thinking"'
            )
            hub.record_pi_event(
                {
                    "type": "message_update",
                    "stage": "bump",
                    "assistantMessageEvent": {
                        "type": "thinking_delta",
                        "contentIndex": 0,
                        "delta": "<script>window.__xssThinking = 1;</script> ",
                    },
                }
            )
            hub.record_pi_event(
                {
                    "type": "message_update",
                    "stage": "bump",
                    "assistantMessageEvent": {
                        "type": "thinking_delta",
                        "contentIndex": 0,
                        "delta": "coalesced-part ",
                    },
                }
            )
            page.wait_for(
                'document.querySelector(".pi-item-thinking .pi-item-body")'
                '?.textContent.includes("coalesced-part")',
                desc="first coalesced thinking delta",
            )
            hub.record_pi_event(
                {
                    "type": "message_update",
                    "stage": "bump",
                    "assistantMessageEvent": {
                        "type": "thinking_delta",
                        "contentIndex": 0,
                        "delta": ("B" * 550) + " PATCH_DONE",
                    },
                }
            )
            page.wait_for(
                'document.querySelector(".pi-item-thinking .pi-item-body")'
                '?.textContent.includes("PATCH_DONE")',
                desc="second thinking delta patched in-place",
            )
            thinking_check = page.evaluate(
                """(() => {
                    const body = document.querySelector(".pi-item-thinking .pi-item-body");
                    return {
                        marker: body.__smokePatched,
                        text: body.textContent,
                        scriptCount: document.querySelectorAll("#pi-stream-output script").length,
                        xssRan: window.__xssThinking ?? null,
                    };
                })()"""
            )
            assert thinking_check["marker"] == "thinking"
            assert "<script>window.__xssThinking = 1;</script>" in thinking_check["text"]
            assert thinking_check["scriptCount"] == 0
            assert thinking_check["xssRan"] is None

            hub.record_pi_event(
                {
                    "type": "message_update",
                    "stage": "bump",
                    "assistantMessageEvent": {"type": "thinking_end", "contentIndex": 0},
                }
            )
            page.wait_for(
                'Boolean(document.querySelector(".pi-item-thinking:not(.is-streaming)"))',
                desc="thinking item_end",
            )

            # Tool execution streaming & XSS escaping
            hub.record_pi_event(
                {
                    "type": "tool_execution_start",
                    "stage": "verify",
                    "toolCallId": "tc-1",
                    "toolName": "bash",
                    "displayCommand": "pytest -q",
                    "rpc": True,
                }
            )
            hub.record_pi_event(
                {
                    "type": "tool_execution_update",
                    "stage": "verify",
                    "toolCallId": "tc-1",
                    "toolName": "bash",
                    "output": 'running <img src=x onerror="window.__xssImg=1">\n',
                }
            )
            page.wait_for(
                'document.querySelector(".pi-item-tool .pi-tool-output")'
                '?.textContent.includes("<img src=x")',
                desc="first tool_execution_update rendered",
            )
            page.evaluate(
                'document.querySelector(".pi-item-tool .pi-tool-output").__smokePatched = "tool"'
            )
            hub.record_pi_event(
                {
                    "type": "tool_execution_update",
                    "stage": "verify",
                    "toolCallId": "tc-1",
                    "toolName": "bash",
                    "output": 'running <img src=x onerror="window.__xssImg=1">\n42 passed\n',
                }
            )
            page.wait_for(
                'document.querySelector(".pi-item-tool .pi-tool-output")'
                '?.textContent.includes("42 passed")',
                desc="second tool_execution_update patched in-place",
            )
            tool_check = page.evaluate(
                """(() => {
                    const out = document.querySelector(".pi-item-tool .pi-tool-output");
                    return {
                        marker: out.__smokePatched,
                        text: out.textContent,
                        imgCount: document.querySelectorAll("#pi-stream-output img").length,
                        xssRan: window.__xssImg ?? null,
                    };
                })()"""
            )
            assert tool_check["marker"] == "tool"
            assert '<img src=x onerror="window.__xssImg=1">' in tool_check["text"]
            assert tool_check["imgCount"] == 0
            assert tool_check["xssRan"] is None

            hub.record_pi_event(
                {
                    "type": "tool_execution_end",
                    "stage": "verify",
                    "toolCallId": "tc-1",
                    "toolName": "bash",
                    "output": 'running <img src=x onerror="window.__xssImg=1">\n42 passed\n',
                    "isError": False,
                    "duration_s": 1.4,
                    "rpc": True,
                }
            )
            page.wait_for(
                "Boolean(document.querySelector('.pi-item-tool[data-state=\"ok\"]')) "
                '&& document.querySelector(".pi-item-tool").textContent.includes("1.4s")',
                desc="tool_execution_end",
            )

            # 4. Auto-scroll behavior, live tail badge on truncated text, and prompt_end snapshot
            hub.record_pi_event(
                {
                    "type": "message_update",
                    "stage": "bump",
                    "assistantMessageEvent": {"type": "text_start", "contentIndex": 1},
                }
            )
            lines_payload = "\n".join(f"line-{i:02d}: streaming output" for i in range(60))
            hub.record_pi_event(
                {
                    "type": "message_update",
                    "stage": "bump",
                    "assistantMessageEvent": {
                        "type": "text_delta",
                        "contentIndex": 1,
                        "delta": lines_payload + "\nLINE_END_60",
                    },
                }
            )
            page.wait_for(
                'document.querySelector(".pi-item-text .pi-item-body")'
                '?.textContent.includes("LINE_END_60")',
                desc="multiline assistant text delta",
            )
            scroll_on = page.evaluate(
                """(() => {
                    const el = document.getElementById("pi-stream-output");
                    return {
                        overflows: el.scrollHeight > el.clientHeight,
                        atBottom: Math.abs((el.scrollTop + el.clientHeight) - el.scrollHeight) <= 2,
                    };
                })()"""
            )
            assert scroll_on["overflows"] is True
            assert scroll_on["atBottom"] is True

            page.evaluate('document.getElementById("log-autoscroll-btn").click()')
            assert (
                page.evaluate('document.getElementById("log-autoscroll-btn").textContent')
                == "Auto-scroll: Off"
            )
            page.evaluate('document.getElementById("pi-stream-output").scrollTop = 0')
            hub.record_pi_event(
                {
                    "type": "message_update",
                    "stage": "bump",
                    "assistantMessageEvent": {
                        "type": "text_delta",
                        "contentIndex": 1,
                        "delta": "\nAFTER_SCROLL_OFF",
                    },
                }
            )
            page.wait_for(
                'document.querySelector(".pi-item-text .pi-item-body")'
                '?.textContent.includes("AFTER_SCROLL_OFF")',
                desc="text delta while autoscroll is off",
            )
            assert page.evaluate('document.getElementById("pi-stream-output").scrollTop') == 0

            page.evaluate('document.getElementById("log-autoscroll-btn").click()')
            assert (
                page.evaluate('document.getElementById("log-autoscroll-btn").textContent')
                == "Auto-scroll: On"
            )
            assert (
                page.evaluate(
                    """(() => {
                        const el = document.getElementById("pi-stream-output");
                        return Math.abs((el.scrollTop + el.clientHeight) - el.scrollHeight) <= 2;
                    })()"""
                )
                is True
            )

            # Streaming truncation flips truncated -> true and immediately reveals the tail badge.
            hub.record_pi_event(
                {
                    "type": "message_update",
                    "stage": "bump",
                    "assistantMessageEvent": {
                        "type": "text_delta",
                        "contentIndex": 1,
                        "delta": ("T" * 24100) + "\nTRUNCATED_TAIL_END",
                    },
                }
            )
            page.wait_for(
                'document.querySelector(".pi-item-text .pi-item-body")'
                '?.textContent.includes("TRUNCATED_TAIL_END")',
                desc="truncated text delta",
            )
            trunc_live = page.evaluate(
                """(() => {
                    const card = document.querySelector(".pi-item-text");
                    const metas = [...card.querySelectorAll(".pi-item-meta")].map(m => m.textContent);
                    return {
                        streaming: card.classList.contains("is-streaming"),
                        metas,
                        len: card.querySelector(".pi-item-body").textContent.length,
                    };
                })()"""
            )
            assert trunc_live["streaming"] is True
            assert "tail" in trunc_live["metas"]
            assert trunc_live["len"] <= 24000

            hub.record_pi_event(
                {
                    "type": "message_update",
                    "stage": "bump",
                    "assistantMessageEvent": {"type": "text_end", "contentIndex": 1},
                }
            )
            page.wait_for(
                'Boolean(document.querySelector(".pi-item-text:not(.is-streaming)"))',
                desc="assistant text_end",
            )
            assert "tail" in page.evaluate(
                '[...document.querySelectorAll(".pi-item-text .pi-item-meta")].map(m => m.textContent)'
            )

            hub.record_pi_event(
                {
                    "type": "sadoc_prompt_end",
                    "stage": "bump",
                    "settled": True,
                    "stop_reason": "stop",
                    "duration_s": 3.2,
                    "usage": {"input": 800, "output": 200, "totalTokens": 1000},
                }
            )
            page.wait_for(
                'document.getElementById("pi-status-badge").textContent.includes("Done") '
                '&& document.getElementById("pi-status-meta").textContent.includes("1.0k tok")',
                desc="prompt_end snapshot update",
            )

            # 5. Per-block expand/collapse and #activity-search filtering
            page.evaluate(
                'document.querySelector(".pi-item-thinking [data-toggle-pi-item]").click()'
            )
            collapsed = page.evaluate(
                """(() => {
                    const btn = document.querySelector(".pi-item-thinking [data-toggle-pi-item]");
                    return {
                        expanded: btn.getAttribute("aria-expanded"),
                        chevron: btn.querySelector(".pi-chevron").textContent,
                        hasBody: Boolean(document.querySelector(".pi-item-thinking .pi-item-body")),
                    };
                })()"""
            )
            assert collapsed == {"expanded": "false", "chevron": "▸", "hasBody": False}

            page.evaluate(
                'document.querySelector(".pi-item-thinking [data-toggle-pi-item]").click()'
            )
            reopened = page.evaluate(
                """(() => {
                    const btn = document.querySelector(".pi-item-thinking [data-toggle-pi-item]");
                    const body = document.querySelector(".pi-item-thinking .pi-item-body");
                    return {
                        expanded: btn.getAttribute("aria-expanded"),
                        chevron: btn.querySelector(".pi-chevron").textContent,
                        height: body ? body.offsetHeight : 0,
                    };
                })()"""
            )
            assert reopened["expanded"] == "true"
            assert reopened["chevron"] == "▾"
            assert reopened["height"] > 0

            page.evaluate(
                """(() => {
                    const input = document.getElementById("activity-search");
                    input.value = "pytest -q";
                    input.dispatchEvent(new Event("input", { bubbles: true }));
                })()"""
            )
            page.wait_for(
                'document.querySelectorAll("#pi-stream-output .pi-item-thinking").length === 0 '
                '&& document.querySelectorAll("#pi-stream-output .pi-item-text").length === 0 '
                '&& document.querySelectorAll("#pi-stream-output .pi-item-tool").length === 1',
                desc="activity search filter for tool",
            )
            page.evaluate(
                """(() => {
                    const input = document.getElementById("activity-search");
                    input.value = "";
                    input.dispatchEvent(new Event("input", { bubbles: true }));
                })()"""
            )
            page.wait_for(
                'document.querySelectorAll("#pi-stream-output .pi-item-thinking").length === 1 '
                '&& document.querySelectorAll("#pi-stream-output .pi-item-tool").length === 1 '
                '&& document.querySelectorAll("#pi-stream-output .pi-item-text").length === 1',
                desc="clearing activity search filter",
            )

            # 6. Layout mode switching, Reasoning On/Off, and localStorage persistence across reload
            page.evaluate("document.querySelector('[data-wiremode=\"logs\"]').click()")
            logs_mode = page.evaluate(
                """(() => ({
                    mode: document.getElementById("wire-panes").dataset.mode,
                    piDisplay: getComputedStyle(document.getElementById("pi-pane")).display,
                    logsDisplay: getComputedStyle(document.getElementById("logs-pane")).display,
                    stored: localStorage.getItem("sadoc-wire-mode"),
                }))()"""
            )
            assert logs_mode["mode"] == "logs"
            assert logs_mode["piDisplay"] == "none"
            assert logs_mode["logsDisplay"] != "none"
            assert logs_mode["stored"] == "logs"

            page.evaluate("document.querySelector('[data-wiremode=\"pi\"]').click()")
            pi_mode = page.evaluate(
                """(() => ({
                    mode: document.getElementById("wire-panes").dataset.mode,
                    piDisplay: getComputedStyle(document.getElementById("pi-pane")).display,
                    logsDisplay: getComputedStyle(document.getElementById("logs-pane")).display,
                    stored: localStorage.getItem("sadoc-wire-mode"),
                }))()"""
            )
            assert pi_mode["mode"] == "pi"
            assert pi_mode["piDisplay"] != "none"
            assert pi_mode["logsDisplay"] == "none"
            assert pi_mode["stored"] == "pi"

            page.evaluate('document.getElementById("log-reasoning-btn").click()')
            reasoning_off = page.evaluate(
                """(() => ({
                    label: document.getElementById("log-reasoning-btn").textContent,
                    stored: localStorage.getItem("sadoc-wire-reasoning"),
                    thinkingCount: document.querySelectorAll("#pi-stream-output .pi-item-thinking").length,
                    toolCount: document.querySelectorAll("#pi-stream-output .pi-item-tool").length,
                    textCount: document.querySelectorAll("#pi-stream-output .pi-item-text").length,
                }))()"""
            )
            assert reasoning_off == {
                "label": "Reasoning: Off",
                "stored": "off",
                "thinkingCount": 0,
                "toolCount": 1,
                "textCount": 1,
            }

            page.reload()
            assert page.evaluate('localStorage.getItem("sadoc-wire-mode")') == "pi"
            assert page.evaluate('localStorage.getItem("sadoc-wire-reasoning")') == "off"
            assert (
                page.evaluate('document.getElementById("log-reasoning-btn").textContent')
                == "Reasoning: Off"
            )
            page.evaluate("document.querySelector('.index-tab[data-view=\"logs\"]').click()")
            page.wait_for(
                'getComputedStyle(document.getElementById("pi-pane")).display !== "none"',
                desc="persisted Pi Stream pane after reload",
            )
            reloaded = page.evaluate(
                """(() => ({
                    mode: document.getElementById("wire-panes").dataset.mode,
                    piActive: document.querySelector('[data-wiremode="pi"]').classList.contains("active"),
                    logsDisplay: getComputedStyle(document.getElementById("logs-pane")).display,
                    thinkingCount: document.querySelectorAll("#pi-stream-output .pi-item-thinking").length,
                    toolCount: document.querySelectorAll("#pi-stream-output .pi-item-tool").length,
                    textCount: document.querySelectorAll("#pi-stream-output .pi-item-text").length,
                }))()"""
            )
            assert reloaded == {
                "mode": "pi",
                "piActive": True,
                "logsDisplay": "none",
                "thinkingCount": 0,
                "toolCount": 1,
                "textCount": 1,
            }

            page.evaluate("document.querySelector('[data-wiremode=\"split\"]').click()")
            page.evaluate('document.getElementById("log-reasoning-btn").click()')
            split_restored = page.evaluate(
                """(() => ({
                    mode: document.getElementById("wire-panes").dataset.mode,
                    piDisplay: getComputedStyle(document.getElementById("pi-pane")).display,
                    logsDisplay: getComputedStyle(document.getElementById("logs-pane")).display,
                    logsSubbarDisplay: getComputedStyle(document.getElementById("logs-pane-subbar")).display,
                    storedMode: localStorage.getItem("sadoc-wire-mode"),
                    storedReasoning: localStorage.getItem("sadoc-wire-reasoning"),
                    thinkingCount: document.querySelectorAll("#pi-stream-output .pi-item-thinking").length,
                }))()"""
            )
            assert split_restored["mode"] == "split"
            assert split_restored["piDisplay"] != "none"
            assert split_restored["logsDisplay"] != "none"
            assert split_restored["logsSubbarDisplay"] != "none"
            assert split_restored["storedMode"] == "split"
            assert split_restored["storedReasoning"] == "on"
            assert split_restored["thinkingCount"] == 1

            # 7. seq-gap resync fetching /api/live
            before_live = page.live_request_count()
            with hub._lock:
                hub._flush_pi_deltas_locked()
                hub._pi.apply_event(
                    {
                        "type": "message_update",
                        "stage": "fix",
                        "assistantMessageEvent": {
                            "type": "text_end",
                            "contentIndex": 99,
                            "content": "SEQ_GAP_RESYNC_OK",
                        },
                    },
                    now=time.time(),
                )
                hub._pi_seq += 2
            hub.record_pi_event({"type": "turn_start", "stage": "fix"})
            page.wait_for(
                'document.getElementById("pi-stream-output").textContent.includes("SEQ_GAP_RESYNC_OK")',
                desc="seq-gap resync from /api/live",
            )
            assert page.live_request_count() > before_live

            # 8. reset event & return to idle
            hub.job_started(
                {
                    "key": "scan:acme/api",
                    "kind": "scan",
                    "repo": "acme/api",
                    "priority": 20,
                    "estimate": 30.0,
                    "reason": "scheduled",
                    "attempts": 0,
                    "payload": "{}",
                }
            )
            page.wait_for(
                'getComputedStyle(document.getElementById("pi-pane")).display === "none" '
                '&& document.getElementById("wire-panes").dataset.mode === "logs-only"',
                desc="reset hiding Pi pane on next non-Pi job",
            )
            after_reset = page.evaluate(
                """(() => ({
                    liveBar: getComputedStyle(document.getElementById("live-task-bar")).display,
                    badge: document.getElementById("pi-status-badge").textContent,
                    meta: document.getElementById("pi-status-meta").textContent,
                    modeSwitch: getComputedStyle(document.getElementById("wire-mode-switch")).display,
                    overviewPi: getComputedStyle(document.getElementById("overview-pi-status")).display,
                    piItems: document.querySelectorAll("#pi-stream-output .pi-item").length,
                }))()"""
            )
            assert after_reset["liveBar"] != "none"
            assert after_reset["badge"] == "scan"
            assert "acme/api" in after_reset["meta"]
            assert after_reset["modeSwitch"] == "none"
            assert after_reset["overviewPi"] == "none"
            assert after_reset["piItems"] == 0

            hub.job_finished(
                {"key": "scan:acme/api", "kind": "scan", "repo": "acme/api"},
                status="ok",
                duration=1.0,
            )
            page.wait_for(
                'getComputedStyle(document.getElementById("live-task-bar")).display === "none"',
                desc="live-task-bar hidden on idle",
            )

            # Pump any remaining CDP events before asserting clean JS console/runtime state.
            page.evaluate("undefined")
            assert page.exceptions == []
            assert page.console_errors == []
    finally:
        if proc is not None:
            _close_chromium(proc, page)
        server.stop()
