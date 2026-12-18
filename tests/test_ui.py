"""Tests for the ``sadoc serve`` live status UI, API, and SSE stream."""

from __future__ import annotations

import http.client
import json
import socket
import textwrap
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import time as dt_time
from unittest.mock import Mock
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import pytest

from sadoc import cli, service
from sadoc import config as config_mod
from sadoc.config import Config, Service
from sadoc.jobqueue import Queue
from sadoc.state import State
from sadoc.ui import ActivityHub, UIServer


@pytest.fixture(autouse=True)
def _clear_ui_env(monkeypatch):
    monkeypatch.delenv("SADOC_UI_TOKEN", raising=False)
    monkeypatch.delenv("SADOC_UI_UNSAFE_LIVE", raising=False)
    monkeypatch.delenv("SADOC_UI_TRUSTED_PROXIES", raising=False)
    monkeypatch.delenv("SADOC_UI_TRUSTED_PROXY_HOST", raising=False)
    monkeypatch.delenv("SADOC_UI_TRUST_PROXY_AUTH", raising=False)
    monkeypatch.delenv("SADOC_UI_ALLOWED_HOSTS", raising=False)


def _get_json(url: str) -> tuple[int, dict]:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _get_raw(url: str) -> tuple[int, dict[str, str], bytes]:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, dict(resp.headers.items()), resp.read()


def _seed_state(db_path):
    now = time.time()
    state = State(db_path)
    state.record_scope(
        [
            ("acme", "web", "main", 0, 0, "2026-11-28T10:00:00Z", 1, "in scope"),
            ("acme", "api", "main", 0, 0, "2026-11-20T10:00:00Z", 1, "in scope"),
            ("acme", "old-fork", "main", 1, 0, "2024-01-01T00:00:00Z", 0, "fork"),
        ]
    )
    state.conn.execute(
        "UPDATE repos SET last_scan_at=? WHERE owner='acme' AND name='web'", (now - 1800,)
    )
    state.record_dep(
        "acme/web",
        {
            "manifest": "package.json",
            "ecosystem": "npm",
            "name": "vite",
            "section": "devDependencies",
            "kind": "dev",
            "current": "5.4.0",
            "latest": "6.0.0",
            "bump_kind": "major",
            "action": "manifest",
            "installed": "5.4.0",
            "constraint": "^5.4.0",
        },
    )
    state.record_dep(
        "acme/web",
        {
            "manifest": "package.json",
            "ecosystem": "npm",
            "name": "lodash",
            "section": "dependencies",
            "kind": "runtime",
            "current": "4.17.20",
            "latest": "4.17.21",
            "bump_kind": "patch",
            "action": "manifest",
            "installed": "4.17.20",
            "constraint": "^4.17.20",
        },
    )
    state.record_setup(
        "acme/web",
        verify_command="npm test",
        setup_command="npm ci",
        prerequisites="node 22",
        notes="All green locally.",
        status="ok",
        verify_output="PASS 42 tests",
    )
    state.record_pr(
        "acme/web",
        17,
        tier="A",
        title="chore(deps): update 2 dependencies",
        url="https://github.com/acme/web/pull/17",
        branch="sadoc/deps-a",
        state="open",
        checks_state="success",
        mergeable="MERGEABLE",
        review_decision="APPROVED",
        ci_attempts=1,
    )
    state.record_pr(
        "acme/api",
        9,
        tier="B",
        title="feat(deps)!: update major",
        url="https://github.com/acme/api/pull/9",
        branch="sadoc/deps-b",
        state="merged",
        auto_merged=1,
        checks_state="success",
    )
    state.record_pr_details(
        "acme/web",
        17,
        ref_id="ref-17",
        tier="A",
        model="qwen-local",
        base_url="http://secret-host:8080/v1",
        branch="sadoc/deps-a",
        updates=json.dumps(
            [
                {
                    "name": "lodash",
                    "manifest": "package.json",
                    "current": "4.17.20",
                    "latest": "4.17.21",
                }
            ]
        ),
        agent_notes="Updated lodash cleanly.",
        verify_output="npm test -> OK",
        transcript="user: bump deps\nassistant: done",
    )
    state.mark_comment_processed("acme/web", 17, "c-101", "replied with clarification")
    att = state.start_attempt("acme/web", "tier_a", pr_number=17)
    state.end_attempt(att, "pr_opened", "https://github.com/acme/web/pull/17")
    att2 = state.start_attempt("acme/api", "tier_b")
    state.end_attempt(att2, "failed", "tests failed on line 42")
    state.log("opened PR #17", repo="acme/web", level="info")
    state.log("verification failed", repo="acme/api", level="error")
    state.record_notification(
        "k-1", "acme/web", 17, "pr_opened", "[Sadoc] Opened PR #17", sent_id="msg-1", ok=True
    )

    queue = Queue(state.conn)
    queue.sync(["acme/web", "acme/api"], [("acme/web", 17)], now - 120)
    scan = queue.claim(now - 120, None, True)
    queue.scanned(
        scan,
        [
            ("sec", 90, {"touch": ["package.json"], "toolchain": None}),
            ("tool", 50, {"touch": ["mise.toml"], "toolchain": "node"}),
        ],
        now + 3600,
        12.0,
        "updates detected",
    )
    state.conn.execute(
        "CREATE TABLE IF NOT EXISTS service_budget (day TEXT PRIMARY KEY, submissions INTEGER)"
    )
    state.conn.execute("INSERT INTO service_budget VALUES (date('now'), 2)")
    state.conn.commit()
    return state


def test_service_ui_config_defaults_and_validation(tmp_path):
    default_cfg = config_mod.load(tmp_path / "missing.toml")
    assert default_cfg.service.ui is True
    assert default_cfg.service.ui_host == "127.0.0.1"
    assert default_cfg.service.ui_port == 8765

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        textwrap.dedent(
            """
            [service]
            window = "22:00-06:00"
            timezone = "Europe/Warsaw"
            ui = false
            ui_host = "0.0.0.0"
            ui_port = 9100
            """
        )
    )
    cfg = config_mod.load(cfg_path)
    assert cfg.service.ui is False
    assert cfg.service.ui_host == "0.0.0.0"
    assert cfg.service.ui_port == 9100

    for bad in ("ui = 'yes'", "ui_host = ''", "ui_port = -1", "ui_port = 70000", "ui_port = true"):
        cfg_path.write_text(f"[service]\n{bad}\n")
        with pytest.raises(config_mod.ConfigError):
            config_mod.load(cfg_path)


def test_ui_serves_assets_healthz_and_security_headers(tmp_path):
    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    hub = ActivityHub()
    server = UIServer(cfg, tmp_path / "missing.db", hub)
    url = server.start()
    try:
        for path, ctype_prefix in (
            ("/", "text/html"),
            ("/assets/app.css", "text/css"),
            ("/assets/app.js", "application/javascript"),
            ("/assets/markdown.js", "application/javascript"),
            ("/assets/logo.png", "image/png"),
        ):
            status, headers, body = _get_raw(f"{url}{path}")
            assert status == 200
            assert headers["Content-Type"].startswith(ctype_prefix)
            assert headers["X-Content-Type-Options"] == "nosniff"
            assert headers["X-Frame-Options"] == "DENY"
            assert "Content-Security-Policy" in headers
            assert len(body) > 0

        # Empty/missing DB should still return clean JSON across endpoints.
        for endpoint in (
            "/healthz",
            "/api/overview",
            "/api/queue",
            "/api/prs",
            "/api/repos",
            "/api/attempts",
            "/api/events",
            "/api/notifications",
        ):
            status, data = _get_json(f"{url}{endpoint}")
            assert status == 200
            assert isinstance(data, dict)

        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{url}/api/does-not-exist", timeout=5)
        assert exc.value.code == 404
    finally:
        server.stop()


def test_ui_api_projections_for_populated_database(tmp_path, monkeypatch):
    monkeypatch.setenv("SADOC_UI_UNSAFE_LIVE", "1")
    db_path = tmp_path / "state.db"
    state = _seed_state(db_path)
    state.close()

    cfg = Config(
        max_prs_per_night=5,
        service=Service(
            start=dt_time(0, 0),
            end=dt_time(23, 59),
            timezone=ZoneInfo("UTC"),
            ui=True,
            ui_host="127.0.0.1",
            ui_port=0,
        ),
    )
    hub = ActivityHub()
    hub.set_phase("idle")
    hub.record_log("\x1b[32mgreen build\x1b[0m", repo="acme/web", level="info")
    server = UIServer(cfg, db_path, hub)
    url = server.start()
    try:
        _, overview = _get_json(f"{url}/api/overview")
        assert overview["service"]["phase"] == "idle"
        assert overview["service"]["window"] == "00:00-23:59"
        assert overview["counts"]["repos_in_scope"] == 2
        assert overview["counts"]["repos_excluded"] == 1
        assert overview["counts"]["outdated_total"] == 2
        assert overview["counts"]["outdated_major"] == 1
        assert overview["counts"]["outdated_patch"] == 1
        assert overview["counts"]["prs_open"] == 1
        assert overview["counts"]["prs_merged"] == 1
        assert overview["counts"]["prs_auto_merged"] == 1
        assert overview["budget"]["used"] == 2
        assert overview["budget"]["limit"] == 5

        _, queue_data = _get_json(f"{url}/api/queue?kind=update")
        labels = {item["priority_label"] for item in queue_data["items"]}
        assert labels == {"security", "toolchain"}

        _, prs_data = _get_json(f"{url}/api/prs?state=all")
        assert prs_data["counts"]["open"] == 1
        assert prs_data["counts"]["merged"] == 1

        _, pr_detail = _get_json(f"{url}/api/prs/acme/web/17")
        assert pr_detail["pr"]["number"] == 17
        assert pr_detail["details"]["model"] == "qwen-local"
        assert "base_url" not in pr_detail["details"]
        assert pr_detail["details"]["verify_output"] == "npm test -> OK"
        assert pr_detail["details"]["transcript"] == "user: bump deps\nassistant: done"
        assert len(pr_detail["details"]["updates"]) == 1
        assert len(pr_detail["comments"]) == 1

        _, repos_in = _get_json(f"{url}/api/repos?scope=in")
        assert [r["repo"] for r in repos_in["items"]] == ["acme/web", "acme/api"]
        assert repos_in["items"][0]["setup_status"] == "ok"

        _, repos_out = _get_json(f"{url}/api/repos?scope=out")
        assert [r["repo"] for r in repos_out["items"]] == ["acme/old-fork"]

        _, repo_detail = _get_json(f"{url}/api/repos/acme/web")
        assert len(repo_detail["deps"]) == 2
        assert repo_detail["setup"]["verify_command"] == "npm test"
        assert len(repo_detail["prs"]) == 1

        _, logs_data = _get_json(f"{url}/api/logs")
        assert logs_data["items"][0]["message"] == "green build"

        _, attempts_data = _get_json(f"{url}/api/attempts?status=failed")
        assert len(attempts_data["items"]) == 1
        assert attempts_data["items"][0]["repo"] == "acme/api"

        _, events_data = _get_json(f"{url}/api/events?level=error")
        assert len(events_data["items"]) == 1

        _, notifs_data = _get_json(f"{url}/api/notifications")
        assert len(notifs_data["items"]) == 1

        with pytest.raises(urllib.error.HTTPError) as bad_pr:
            urllib.request.urlopen(f"{url}/api/prs/acme/web/notanint", timeout=5)
        assert bad_pr.value.code == 400
    finally:
        server.stop()


def test_sse_stream_delivers_live_events_and_closes_cleanly(tmp_path, monkeypatch):
    monkeypatch.setenv("SADOC_UI_UNSAFE_LIVE", "1")
    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    hub = ActivityHub()
    server = UIServer(cfg, tmp_path / "empty.db", hub)
    url = server.start()
    parsed = urlparse(url)

    received: list[tuple[str, dict]] = []
    ready = threading.Event()

    def reader():
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        conn.request("GET", "/api/stream")
        resp = conn.getresponse()
        assert resp.status == 200
        event_name = ""
        while True:
            raw = resp.readline()
            if not raw:
                break
            line = raw.decode("utf-8").strip()
            if line.startswith("event: "):
                event_name = line[7:]
            elif line.startswith("data: "):
                received.append((event_name, json.loads(line[6:])))
                if len(received) >= 3:
                    ready.set()
        conn.close()

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        time.sleep(0.1)
        hub.job_started(
            {
                "key": "scan:acme/web",
                "kind": "scan",
                "repo": "acme/web",
                "priority": 20,
                "estimate": 30.0,
                "reason": "new repository",
                "attempts": 0,
                "payload": "{}",
            }
        )
        hub.record_log("scanning manifests", repo="acme/web", level="info")
        assert ready.wait(timeout=3)
    finally:
        server.stop()
    thread.join(timeout=3)
    assert not thread.is_alive()

    events = [name for name, _ in received]
    assert "state" in events
    assert "log" in events
    log_payloads = [payload for name, payload in received if name == "log"]
    assert any(
        p["message"] == "scanning manifests" and p["repo"] == "acme/web" for p in log_payloads
    )


def test_serve_runs_ui_captures_logs_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setenv("SADOC_UI_UNSAFE_LIVE", "1")
    cfg = Config(
        state_db=tmp_path / "state.db",
        workdir=tmp_path / "work",
        service=Service(ui=True, ui_host="127.0.0.1", ui_port=0),
    )
    cfg.workdir.mkdir(parents=True, exist_ok=True)

    seen_url: list[str] = []
    started = threading.Event()
    handlers = {}
    worker_holder: list[Mock] = []

    def fake_log(msg, *args, **kwargs):
        if isinstance(msg, str) and msg.startswith("UI listening on "):
            seen_url.append(msg.removeprefix("UI listening on ").strip())
            started.set()

    # Avoid real signal installation in background thread and stop cleanly on demand.
    monkeypatch.setattr(service.signal, "signal", handlers.__setitem__)
    monkeypatch.setattr(service.Service, "tick", lambda self: False)

    rc_holder: list[int] = []

    def run_serve():
        state = State(cfg.state_db)
        try:
            worker = Mock(cfg=cfg, state=state)
            worker.log = fake_log
            worker_holder.append(worker)
            rc_holder.append(service.serve(worker))
        finally:
            state.close()

    t = threading.Thread(target=run_serve, daemon=True)
    t.start()
    try:
        assert started.wait(timeout=5), "UI server did not announce its listening URL"
        url = seen_url[0]
        status, health = _get_json(f"{url}/healthz")
        assert status == 200
        assert health["status"] == "ok"

        worker_holder[0].log("custom pipeline step", repo="acme/web")
        _, logs = _get_json(f"{url}/api/logs")
        assert any(entry["message"] == "custom pipeline step" for entry in logs["items"])
    finally:
        handlers[service.signal.SIGTERM](service.signal.SIGTERM, None)
        t.join(timeout=5)

    assert rc_holder == [0]
    assert worker_holder[0].log is fake_log


def test_serve_returns_error_when_ui_port_is_busy(tmp_path, monkeypatch):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    busy_port = sock.getsockname()[1]
    try:
        cfg = Config(
            state_db=tmp_path / "state.db",
            workdir=tmp_path / "work",
            service=Service(ui=True, ui_host="127.0.0.1", ui_port=busy_port),
        )
        cfg.workdir.mkdir(parents=True, exist_ok=True)
        state = State(cfg.state_db)
        messages: list[str] = []
        worker = Mock(cfg=cfg, state=state)
        worker.log = lambda msg, *a, **kw: messages.append(msg)
        try:
            assert service.serve(worker) == 1
            assert any("could not start UI" in m for m in messages)
        finally:
            state.close()
    finally:
        sock.close()


def test_cli_cmd_serve_forwards_ui_flags(tmp_path, monkeypatch):
    captured = {}

    def fake_serve(worker, *, config_path):
        captured["service"] = worker.cfg.service
        captured["config_path"] = config_path
        return 0

    monkeypatch.setattr(service, "serve", fake_serve)
    cfg = Config(state_db=tmp_path / "state.db")
    state = State(cfg.state_db)
    try:
        config_path = tmp_path / "custom.toml"
        args = Mock(host="0.0.0.0", port=9090, no_ui=False, config=str(config_path))
        assert cli.cmd_serve(args, cfg, Mock(), state) == 0
        assert captured["config_path"] == config_path
        assert captured["service"].ui is True
        assert captured["service"].ui_host == "0.0.0.0"
        assert captured["service"].ui_port == 9090

        args_disabled = Mock(host=None, port=None, no_ui=True, config=None)
        assert cli.cmd_serve(args_disabled, cfg, Mock(), state) == 0
        assert captured["config_path"] == config_mod.DEFAULT_CONFIG
        assert captured["service"].ui is False

        args_bad_port = Mock(host=None, port=70000, no_ui=False)
        assert cli.cmd_serve(args_bad_port, cfg, Mock(), state) == 2

        cfg_untouched = replace(cfg)
        assert cfg_untouched.service.ui_port == 8765
    finally:
        state.close()


def test_ui_rejects_dns_rebinding_host_and_cross_origin(tmp_path):
    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    hub = ActivityHub()
    server = UIServer(cfg, tmp_path / "empty.db", hub)
    url = server.start()
    parsed = urlparse(url)
    try:
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        conn.request("GET", "/api/overview", headers={"Host": f"evil.example:{parsed.port}"})
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        conn.request(
            "GET",
            "/api/overview",
            headers={
                "Host": f"127.0.0.1:{parsed.port}",
                "Origin": "http://evil.example",
            },
        )
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        conn.request("GET", "/api/overview", headers={"Host": f"localhost:{parsed.port}"})
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 200
        conn.close()
    finally:
        server.stop()


def test_hub_set_phase_broadcasts_error_clear_and_enforces_subscriber_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("SADOC_UI_UNSAFE_LIVE", "1")
    hub = ActivityHub(max_subscribers=1)
    sub = hub.subscribe()
    assert sub is not None
    assert hub.subscribe() is None

    hub.set_phase("idle", last_error="temporary error")
    event, snap = sub.get_nowait()
    assert event == "state"
    assert snap["last_error"] == "temporary error"

    # Same phase without last_error clears the error and must broadcast.
    hub.set_phase("idle")
    event2, snap2 = sub.get_nowait()
    assert event2 == "state"
    assert snap2["last_error"] is None

    # HTTP /api/stream returns 503 while subscriber slots are full.
    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    server = UIServer(cfg, tmp_path / "empty.db", hub)
    url = server.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{url}/api/stream", timeout=5)
        assert exc.value.code == 503
    finally:
        hub.unsubscribe(sub)
        server.stop()


def test_service_tick_clears_hub_active_job_even_when_queue_failed_raises(tmp_path):
    state = State(tmp_path / "state.db")
    try:
        worker = Mock(cfg=Config(), state=state)
        worker.log = Mock()
        queue = Mock()
        queue.claim.return_value = {
            "key": "scan:acme/web",
            "kind": "scan",
            "repo": "acme/web",
            "priority": 20,
            "estimate": 10.0,
            "reason": "new",
            "attempts": 0,
            "payload": "{}",
        }
        queue.failed.side_effect = RuntimeError("sqlite locked")
        hub = ActivityHub()
        daemon = service.Service(worker, queue, hub=hub)
        daemon.entries = {"acme/web": {"repo": "acme/web", "pushed_at": ""}}
        daemon.refresh_at = float("inf")
        daemon.sync_prs = False
        daemon.execute = Mock(side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError, match="sqlite locked"):
            daemon.tick()

        snap = hub.snapshot()
        assert snap["active_job"] is None
        assert snap["phase"] == "idle"
        assert snap["last_job"]["status"] == "failed"
    finally:
        state.close()


def test_bounded_sql_lists_preserve_counts_and_deterministic_order(tmp_path):
    db_path = tmp_path / "state.db"
    state = State(db_path)
    ts = time.time()
    for n in (3, 1, 2):
        state.record_pr(
            "acme/web", n, tier="A", title=f"PR {n}", state="open", created_at=ts, updated_at=ts
        )
    state.record_pr(
        "acme/web", 10, tier="A", title="Merged", state="merged", created_at=ts, updated_at=ts
    )
    state.close()

    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    server = UIServer(cfg, db_path, ActivityHub())
    url = server.start()
    try:
        _, page = _get_json(f"{url}/api/prs?state=open&limit=2")
        assert page["counts"] == {"all": 4, "open": 3, "merged": 1, "closed": 0}
        assert page["total"] == 3
        assert [p["number"] for p in page["items"]] == [1, 2]
    finally:
        server.stop()


def test_ui_token_auth_protects_api(tmp_path, monkeypatch):
    monkeypatch.setenv("SADOC_UI_UNSAFE_LIVE", "1")
    from sadoc import piworker

    assert "SADOC_UI_TOKEN" in piworker.SECRET_PATTERNS

    cfg_local = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    server = UIServer(cfg_local, tmp_path / "empty.db", ActivityHub(), auth_token="top-secret")
    url = server.start()
    parsed = urlparse(url)
    try:
        assert b'data-live-mode="token"' in _get_raw(url)[2]
        # Unauthenticated /healthz returns minimal ok without phase/uptime; /api/* is 401.
        status, health = _get_json(f"{url}/healthz")
        assert status == 200
        assert health == {"status": "ok"}

        with pytest.raises(urllib.error.HTTPError) as unauth:
            urllib.request.urlopen(f"{url}/api/overview", timeout=5)
        assert unauth.value.code == 401

        # Bearer token works.
        req = urllib.request.Request(
            f"{url}/api/overview", headers={"Authorization": "Bearer top-secret"}
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200

        # POST /api/auth rejects wrong (including non-ASCII) tokens cleanly with 401.
        for bad_token in ("wrong", "sekret-żółć"):
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
            body_bad = json.dumps({"token": bad_token}).encode()
            conn.request(
                "POST",
                "/api/auth",
                body=body_bad,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body_bad)),
                },
            )
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 401
            conn.close()

        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        body_ok = json.dumps({"token": "top-secret"}).encode()
        conn.request(
            "POST",
            "/api/auth",
            body=body_ok,
            headers={"Content-Type": "application/json", "Content-Length": str(len(body_ok))},
        )
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 200
        set_cookie = resp.getheader("Set-Cookie") or ""
        assert "HttpOnly" in set_cookie
        assert "Secure" in set_cookie
        assert "SameSite=Strict" in set_cookie
        assert "Max-Age=" in set_cookie
        assert "top-secret" not in set_cookie
        cookie_pair = set_cookie.split(";", 1)[0]
        conn.close()

        req_cookie = urllib.request.Request(f"{url}/api/overview", headers={"Cookie": cookie_pair})
        with urllib.request.urlopen(req_cookie, timeout=5) as resp2:
            assert resp2.status == 200

        # Repeated auth failures trigger HTTP 429 rate limiting.
        for attempt in range(6):
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
            body_bad = json.dumps({"token": f"wrong-{attempt}"}).encode()
            conn.request(
                "POST",
                "/api/auth",
                body=body_bad,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body_bad)),
                },
            )
            resp_rl = conn.getresponse()
            resp_rl.read()
            expected_status = 429 if attempt >= 5 else 401
            assert resp_rl.status == expected_status
            if expected_status == 429:
                assert (resp_rl.getheader("Connection") or "").lower() == "close"
            conn.close()
    finally:
        server.stop()


def test_auth_rate_limiter_uses_trusted_proxy_forwarded_for(tmp_path):
    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    server = UIServer(
        cfg,
        tmp_path / "empty.db",
        ActivityHub(),
        auth_token="top-secret",
        trusted_proxies="127.0.0.1/32",
    )
    url = server.start()
    parsed = urlparse(url)
    try:
        # 5 failed attempts from forwarded client 203.0.113.10 trigger 429 for that client only.
        for attempt in range(6):
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
            body = json.dumps({"token": f"bad-{attempt}"}).encode()
            conn.request(
                "POST",
                "/api/auth",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                    "X-Forwarded-For": "198.51.100.99, 203.0.113.10",
                },
            )
            resp = conn.getresponse()
            resp.read()
            assert resp.status == (429 if attempt >= 5 else 401)
            conn.close()

        # A different forwarded client (203.0.113.20) is not locked out and can authenticate.
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        body_ok = json.dumps({"token": "top-secret"}).encode()
        conn.request(
            "POST",
            "/api/auth",
            body=body_ok,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(body_ok)),
                "X-Forwarded-For": "203.0.113.20",
            },
        )
        resp_ok = conn.getresponse()
        resp_ok.read()
        assert resp_ok.status == 200
        conn.close()
    finally:
        server.stop()


def test_events_and_attempts_enforce_bounded_time_window(tmp_path):
    db_path = tmp_path / "state.db"
    state = State(db_path)
    now = time.time()
    old = now - 45 * 86400
    with state.tx() as conn:
        conn.execute(
            "INSERT INTO events (ts, repo, level, message) VALUES (?,?,?,?)",
            (old, "acme/old", "info", "ancient event"),
        )
        conn.execute(
            "INSERT INTO events (ts, repo, level, message) VALUES (?,?,?,?)",
            (now, "acme/new", "info", "recent event"),
        )
        conn.execute(
            "INSERT INTO attempts (repo, stage, attempt, started_at, status) VALUES (?,?,?,?,?)",
            ("acme/old", "tier_a", 1, old, "failed"),
        )
        conn.execute(
            "INSERT INTO attempts (repo, stage, attempt, started_at, status) VALUES (?,?,?,?,?)",
            ("acme/new", "tier_a", 1, now, "failed"),
        )
    state.close()

    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    server = UIServer(cfg, db_path, ActivityHub())
    url = server.start()
    try:
        _, events = _get_json(f"{url}/api/events?days=30")
        assert [e["repo"] for e in events["items"]] == ["acme/new"]
        _, attempts = _get_json(f"{url}/api/attempts?days=30")
        assert [a["repo"] for a in attempts["items"]] == ["acme/new"]
    finally:
        server.stop()


@pytest.mark.parametrize("setting, enabled", [(None, False), ("0", False), ("yes", True)])
def test_tokenless_http_live_previews(tmp_path, monkeypatch, setting, enabled):
    if setting is not None:
        monkeypatch.setenv("SADOC_UI_UNSAFE_LIVE", setting)
    cfg = Config(service=Service(ui=True, ui_host="0.0.0.0", ui_port=0))
    hub = ActivityHub()
    hub.job_started({"key": "scan:r", "repo": "r", "kind": "scan", "priority": 1})
    hub.record_log("current service log")
    submit = Mock()
    server = UIServer(cfg, tmp_path / "empty.db", hub, request_run=submit)
    server.start()
    url = f"http://127.0.0.1:{server.port}"
    try:
        mode = b"unsafe" if enabled else b"disabled"
        for path in ("/", "/index.html"):
            assert b'data-live-mode="' + mode + b'"' in _get_raw(url + path)[2]
        status, overview = _get_json(url + "/api/overview")
        assert status == 200
        assert ("current service log" in json.dumps(overview)) == enabled
        if enabled:
            assert _get_json(url + "/api/logs")[1]["items"][0]["message"] == "current service log"
            assert _get_json(url + "/api/live")[0] == 200
        else:
            for path in (
                "/api/stream",
                "/api/logs",
                "/api/live",
                "/api/live?stream_id=1",
                "/api/live/history",
                "/api/attempts/1/pi",
            ):
                for method in ("GET", "HEAD"):
                    req = urllib.request.Request(url + path, method=method)
                    with pytest.raises(urllib.error.HTTPError) as err:
                        urllib.request.urlopen(req, timeout=5)
                    assert err.value.code == 403
        for path, action in (("/api/run", "run"), ("/api/prs/refresh", "refresh")):
            req = urllib.request.Request(url + path, data=b"{}", headers={"X-Sadoc-Action": action})
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(req, timeout=5)
            assert err.value.code == 403
        submit.assert_not_called()
    finally:
        server.stop()


def test_proxy_host_tracks_replacement_and_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr("sadoc.ui._PROXY_DNS_TTL", 0)
    proxy = "nori.dns.podman."
    monkeypatch.setenv("SADOC_UI_TRUSTED_PROXY_HOST", proxy)
    lookup = socket.getaddrinfo
    addresses = ["127.0.0.1"]
    calls = []

    def resolve(host, port, *args, **kwargs):
        if host != proxy:
            return lookup(host, port, *args, **kwargs)
        calls.append(host)
        if not addresses:
            raise socket.gaierror("proxy unavailable")
        return [lookup(ip, port, *args, **kwargs)[0] for ip in addresses]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    server = UIServer(
        Config(service=Service(ui=True, ui_host="0.0.0.0", ui_port=0)),
        tmp_path / "empty.db",
        ActivityHub(),
        trust_proxy_auth=True,
        trusted_proxies="127.0.0.1/32",  # Previous deployment's IP.
    )
    server.start()
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)

    def request(path, method="GET"):
        conn.request(method, path, headers={"X-Forwarded-For": "127.0.0.2"})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    try:
        assert request("/api/overview")[0] == 200
        for answer in (["127.0.0.2"], [], ["127.0.0.1", "127.0.0.2"]):
            addresses[:] = answer
            assert request("/api/overview")[0] == 401
            assert request("/healthz") == (200, {"status": "ok"})
        calls.clear()
        assert request("/api/run", "POST")[0] == 401
        assert calls == [proxy]  # Rate limiting and authorization share one answer.
        assert request("/api/auth", "POST")[0] == 401
        addresses = ["127.0.0.1"]
        assert request("/api/overview")[0] == 200
    finally:
        conn.close()
        server.stop()


def test_proxy_dns_timeout_bounds_work_and_discards_late_answer(tmp_path, monkeypatch):
    proxy = "nori.dns.podman."
    monkeypatch.setenv("SADOC_UI_TRUSTED_PROXY_HOST", proxy)
    monkeypatch.setattr("sadoc.ui._PROXY_DNS_TIMEOUT", 0.1)
    lookup = socket.getaddrinfo
    release = threading.Event()
    calls = []

    def resolve(host, port, *args, **kwargs):
        if host != proxy:
            return lookup(host, port, *args, **kwargs)
        calls.append(threading.current_thread())
        release.wait(5)
        return lookup("127.0.0.1", port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    server = UIServer(
        Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0)),
        tmp_path / "empty.db",
        ActivityHub(),
        trust_proxy_auth=True,
        trusted_proxies="127.0.0.1/32",
    )
    server.start()
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=2)

    def overview():
        conn.request("GET", "/api/overview")
        response = conn.getresponse()
        response.read()
        return response.status

    try:
        # Even after timeout, a stuck resolver must not spawn more workers.
        assert overview() == 401
        assert overview() == 401
        assert len(calls) == 1
        release.set()
        calls[0].join(timeout=2)
        assert not calls[0].is_alive()
        assert overview() == 401  # The late answer cannot authorize the peer.
        assert len(calls) == 1
        # Expire the negative cache without a real-time sleep.
        clock = Mock(wraps=time)
        clock.monotonic.return_value = time.monotonic() + 10
        monkeypatch.setattr("sadoc.ui.time", clock)
        assert overview() == 200
        assert overview() == 200
        assert len(calls) == 2
    finally:
        release.set()
        conn.close()
        server.stop()


def test_ui_trust_proxy_auth_allows_non_loopback_without_token(tmp_path, monkeypatch):
    monkeypatch.delenv("SADOC_UI_TOKEN", raising=False)
    monkeypatch.delenv("SADOC_UI_TRUST_PROXY_AUTH", raising=False)
    cfg = Config(service=Service(ui=True, ui_host="0.0.0.0", ui_port=0))

    monkeypatch.setenv("SADOC_UI_TRUST_PROXY_AUTH", "1")
    monkeypatch.setenv("SADOC_UI_ALLOWED_HOSTS", "nori-local.tailnet.ts.net, *.ignored.example")
    server = UIServer(cfg, tmp_path / "empty.db", ActivityHub())
    server.start()
    try:
        status, payload = _get_json(f"http://127.0.0.1:{server.port}/api/overview")
        assert status == 200
        assert "worker" in payload or "counts" in payload or isinstance(payload, dict)

        # Explicitly allowed MagicDNS hostname succeeds behind trusted proxy.
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.request("GET", "/api/overview", headers={"Host": "nori-local.tailnet.ts.net:18000"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 200

        # Arbitrary / rebinding hostname is rejected even under trust_proxy_auth.
        for bad_host in ("evil.example:18000", "sub.ignored.example:18000"):
            conn_bad = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
            conn_bad.request("GET", "/api/overview", headers={"Host": bad_host})
            resp_bad = conn_bad.getresponse()
            resp_bad.read()
            conn_bad.close()
            assert resp_bad.status == 403

        # Cross-origin request is still forbidden even for an allowed Host.
        conn2 = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn2.request(
            "GET",
            "/api/overview",
            headers={
                "Host": "nori-local.tailnet.ts.net:18000",
                "Origin": "https://evil.example",
            },
        )
        resp2 = conn2.getresponse()
        resp2.read()
        conn2.close()
        assert resp2.status == 403
    finally:
        server.stop()

    # 3b. SADOC_UI_ALLOWED_HOSTS also applies on specific non-wildcard binds.
    specific_cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    specific_srv = UIServer(
        specific_cfg,
        tmp_path / "empty.db",
        ActivityHub(),
        allowed_hosts="sadoc.internal.ts.net",
    )
    specific_srv.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", specific_srv.port, timeout=5)
        conn.request("GET", "/api/overview", headers={"Host": "sadoc.internal.ts.net:18000"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 200

        conn_bad = http.client.HTTPConnection("127.0.0.1", specific_srv.port, timeout=5)
        conn_bad.request("GET", "/api/overview", headers={"Host": "evil.example:18000"})
        resp_bad = conn_bad.getresponse()
        resp_bad.read()
        conn_bad.close()
        assert resp_bad.status == 403
    finally:
        specific_srv.stop()

    # 3c. When SADOC_UI_TRUSTED_PROXIES is set with trust_proxy_auth, untrusted peers get 401.
    gated_srv = UIServer(
        cfg,
        tmp_path / "empty.db",
        ActivityHub(),
        trust_proxy_auth=True,
        trusted_proxies="10.99.0.0/24",
    )
    gated_srv.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", gated_srv.port, timeout=5)
        conn.request("GET", "/api/overview")
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 401

        conn_hz = http.client.HTTPConnection("127.0.0.1", gated_srv.port, timeout=5)
        conn_hz.request("GET", "/healthz")
        resp_hz = conn_hz.getresponse()
        hz_body = json.loads(resp_hz.read().decode("utf-8"))
        conn_hz.close()
        assert resp_hz.status == 200
        assert hz_body == {"status": "ok"}
    finally:
        gated_srv.stop()

    allowed_peer_srv = UIServer(
        cfg,
        tmp_path / "empty.db",
        ActivityHub(),
        trust_proxy_auth=True,
        trusted_proxies="127.0.0.1/32",
    )
    allowed_peer_srv.start()
    try:
        status_ok, _ = _get_json(f"http://127.0.0.1:{allowed_peer_srv.port}/api/overview")
        assert status_ok == 200
    finally:
        allowed_peer_srv.stop()

    # 4. If SADOC_UI_TOKEN is also set, token auth is still enforced.
    monkeypatch.setenv("SADOC_UI_TRUST_PROXY_AUTH", "true")
    monkeypatch.setenv("SADOC_UI_TOKEN", "still-required")
    server2 = UIServer(cfg, tmp_path / "empty.db", ActivityHub())
    server2.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server2.port, timeout=5)
        conn.request("GET", "/api/overview")
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 401
    finally:
        server2.stop()


def test_run_endpoint_requires_auth_and_explicit_action_header(tmp_path):
    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    submit = Mock(return_value="scan:o/a")
    server = UIServer(
        cfg, tmp_path / "state.db", ActivityHub(), auth_token="secret", request_run=submit
    )
    server.start()
    try:
        for headers, status in [
            ({"X-Sadoc-Action": "run"}, 401),
            ({"Authorization": "Bearer secret"}, 403),
            ({"Authorization": "Bearer secret", "X-Sadoc-Action": "run"}, 202),
        ]:
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
            conn.request(
                "POST", "/api/run", json.dumps({"action": "job", "key": "scan:o/a"}), headers
            )
            resp = conn.getresponse()
            assert resp.status == status
            resp.read()
            conn.close()
        submit.assert_called_once_with("scan:o/a")
    finally:
        server.stop()


def test_ui_static_assets_preserve_palette_bindings_and_accessibility():
    import re
    from pathlib import Path

    from sadoc import email_template

    web_dir = Path(__file__).resolve().parent.parent / "sadoc" / "web"
    html = (web_dir / "index.html").read_text(encoding="utf-8")
    css = (web_dir / "app.css").read_text(encoding="utf-8")
    js = (web_dir / "app.js").read_text(encoding="utf-8")

    # Every static DOM id queried by app.js must exist in index.html.
    html_ids = set(re.findall(r'id="([^"]+)"', html))
    js_ids = set(re.findall(r'\$\("([^"]+)"\)', js))
    assert js_ids - html_ids - {"hero-elapsed"} == set()

    # #view-title must stay outside <footer class="folio-foot"> (hidden <= 720px).
    footer_match = re.search(r'<footer class="folio-foot[^"]*">.*?</footer>', html, re.S)
    assert footer_match is not None
    assert 'id="view-title"' not in footer_match.group(0)
    assert 'id="view-title"' in html
    assert 'data-view="overview" aria-current="page"' in html

    # Shared palette tokens stay aligned with sadoc/email_template.py.
    assert f"--gold-bright: {email_template.GOLD};" in css
    assert f"--parchment-pure: {email_template.PAPER};" in css
    assert "--forest: #244538;" in css
    assert "email_template.py" in css


def test_ui_frontend_shortcuts_and_budget_meter():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    web_dir = Path(__file__).resolve().parent.parent / "sadoc" / "web"
    harness = textwrap.dedent(
        """
        const assert = require("node:assert/strict");
        const fs = require("node:fs");
        const path = require("node:path");
        const vm = require("node:vm");

        const webDir = process.argv[1];
        const html = fs.readFileSync(path.join(webDir, "index.html"), "utf8");
        const js = fs.readFileSync(path.join(webDir, "app.js"), "utf8");
        const configJs = fs.readFileSync(path.join(webDir, "config.js"), "utf8");

        function makeClassList(initial = "") {
          const set = new Set(initial.split(/\\s+/).filter(Boolean));
          return {
            add: (...c) => c.forEach((x) => set.add(x)),
            remove: (...c) => c.forEach((x) => set.delete(x)),
            toggle: (c, force) => {
              const on = force === undefined ? !set.has(c) : Boolean(force);
              if (on) set.add(c);
              else set.delete(c);
              return on;
            },
            contains: (c) => set.has(c),
          };
        }

        function makeEl(tag, attrs = {}) {
          const listeners = {};
          const attrMap = { ...attrs };
          const dataset = {};
          for (const [k, v] of Object.entries(attrs)) {
            if (k.startsWith("data-")) {
              const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
              dataset[camel] = v;
            }
          }
          const el = {
            tagName: tag.toUpperCase(),
            id: attrs.id || "",
            className: attrs.class || "",
            classList: makeClassList(attrs.class || ""),
            dataset,
            style: {},
            textContent: "",
            innerHTML: "",
            value: "",
            children: [],
            append(...children) { this.children.push(...children); },
            replaceChildren(...children) { this.children = children; },
            disabled: false,
            scrollTop: 0,
            scrollLeft: 0,
            scrollHeight: 0,
            focused: false,
            focus() { this.focused = true; },
            scrollIntoView() {},
            addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
            dispatch(ev, obj = {}) { return Promise.all((listeners[ev] || []).map((fn) => fn(obj))); },
            setAttribute(k, v) { attrMap[k] = String(v); },
            getAttribute(k) { return k in attrMap ? attrMap[k] : null; },
            removeAttribute(k) { delete attrMap[k]; },
            querySelector() { return null; },
            querySelectorAll() { return []; },
            closest() { return null; },
          };
          return el;
        }

        const elementsById = new Map();
        const indexTabs = [];
        const views = [];
        for (const match of html.matchAll(/<([a-z0-9]+)([^>]*)>/gi)) {
          const tag = match[1];
          const rawAttrs = match[2];
          const attrs = {};
          for (const am of rawAttrs.matchAll(/([a-z0-9-]+)="([^"]*)"/gi)) {
            attrs[am[1]] = am[2];
          }
          const el = makeEl(tag, attrs);
          if (attrs.id) elementsById.set(attrs.id, el);
          if (el.classList.contains("index-tab")) indexTabs.push(el);
          if (el.classList.contains("view")) views.push(el);
        }

        const docListeners = {};
        const document = {
          hidden: false,
          activeElement: null,
          documentElement: makeEl("html", { "data-theme": "parchment", "data-live-mode": "unsafe", "data-job-actions": "enabled" }),
          body: makeEl("body"),
          createElement: (tag) => makeEl(tag),
          getElementById: (id) => elementsById.get(id) || null,
          querySelector: () => null,
          querySelectorAll: (sel) => {
            if (sel === ".index-tab") return indexTabs;
            if (sel === ".view") return views;
            return [];
          },
          addEventListener(ev, fn) { (docListeners[ev] ||= []).push(fn); },
        };

        let budgetPayload = { day: "2026-12-03", used: 3, limit: 6, remaining: 3 };
        let fetchCount = 0;
        const statusCalls = [];
        let detailReads = 0;
        let prState = "open";
        const configCalls = [];
        const savedTOML = "[run]\\nworkers = 1\\n";
        const invalidTOML = "[run]\\nworkers = 4\\n";
        const fixedTOML = "[run]\\nworkers = 3\\n";
        const configTurns = [];
        const configError = "run.workers must be an integer from 1 to 3";
        let badConfigBody = false;
        let configInstance = "one";
        let diskText = savedTOML;
        let diskRevision = "first";
        let restartPending = false;
        let loseRestartReply = false;
        let configReference = {run: {workers: "Parallel workers."}};
        let hangChat = false;
        const chatTimers = [];
        let hangRefresh = false;

        function makeOverview() {
          return {
            service: {
              phase: "idle",
              started_at: 1000,
              uptime_seconds: 10,
              window: "22:00-06:00",
              timezone: "UTC",
              window_open: true,
              dry_run: false,
              models: { base: { model: "test-model" } },
            },
            active_job: null,
            next_due_at: null,
            budget: budgetPayload,
            counts: { attempts_24h: {} },
            next_jobs: [],
            recent_attempts: [],
            open_prs: [],
          };
        }

        const sandbox = {
          console,
          URLSearchParams,
          AbortController,
          getComputedStyle: () => ({lineHeight: "20px"}),
          setTimeout: (callback, delay) => {
            if (hangChat) chatTimers.push(delay);
            return setTimeout(callback, (hangChat || hangRefresh) ? 1 : delay);
          },
          clearTimeout,
          setInterval: () => 0,
          clearInterval: () => {},
          Date,
          Math,
          Number,
          String,
          Array,
          Object,
          Set,
          JSON,
          encodeURIComponent,
          localStorage: { getItem: () => null, setItem: () => {} },
          EventSource: class { addEventListener() {} close() {} },
          fetch: async (url, options) => {
            fetchCount += 1;
            if (url.startsWith("/api/prs/refresh")) {
              assert.equal(options.method, "POST");
              assert.equal(options.headers["X-Sadoc-Action"], "refresh");
              statusCalls.push(url);
              assert.ok(options.signal);
              if (hangRefresh) return { ok: true, json: () => new Promise((resolve, reject) => {
                options.signal.addEventListener("abort", () => reject(options.signal.reason), { once: true });
              }) };
              if (url.includes("?")) prState = "merged";
              return { ok: true, json: async () => ({ failed: 0, pr: { state: prState } }) };
            }
            if (url === "/api/prs/o/a/7") {
              detailReads++;
              return { ok: true, json: async () => ({ pr: { repo: "o/a", number: 7, state: prState } }) };
            }
            if (url.startsWith("/api/config")) {
              const payload = options.body ? JSON.parse(options.body) : null;
              configCalls.push({ url, payload });
              if (url === "/api/config") {
                if (badConfigBody) {
                  return { ok: true, status: 200, json: async () => { throw new SyntaxError("Invalid JSON"); } };
                }
                return { ok: true, json: async () => ({ text: diskText, revision: diskRevision, writable: true, reference: configReference, can_restart: true, instance: configInstance, restart_pending: restartPending }) };
              }
              if (url === "/api/config/restart") {
                assert.deepEqual(payload, {revision: "second", instance: "one"});
                if (loseRestartReply) throw new TypeError("Connection closed");
                return {ok: true, json: async () => ({restart_pending: true})};
              }
              if (url.endsWith("/conversation") && !payload) return {ok: true, json: async () => ({turns: configTurns})};
              if (url.endsWith("/conversation") && hangChat) {
                assert.ok(options.signal, "the chat request must be abortable");
                return new Promise((resolve, reject) => {
                  options.signal.addEventListener("abort", () => reject(options.signal.reason), { once: true });
                });
              }
              if (url === "/api/config/save" && payload.text === invalidTOML) {
                return { ok: false, status: 422, json: async () => ({ error: configError, location: { line: 2, column: 1 } }) };
              }
              if (url.endsWith("/conversation")) {
                configTurns.push({id: configTurns.length + 1, message: payload.message, draft: payload.text, changes: [[1, 2]],
                  result: {reply: "Use three workers.", text: fixedTOML}});
                return {ok: true, json: async () => ({turns: configTurns})};
              }
              const body = { revision: "second" };
              return { ok: true, json: async () => body };
            }
            const body = url.startsWith("/api/overview")
              ? makeOverview()
              : { summary: {}, counts: {}, items: [] };
            return { ok: true, status: 200, json: async () => body };
          },
          document,
        };
        sandbox.window = sandbox;

        async function run() {
          vm.runInNewContext(fs.readFileSync(path.join(webDir, "chat.js"), "utf8"), sandbox);
          vm.runInNewContext(configJs, sandbox, { filename: "config.js" });
          vm.runInNewContext(js, sandbox, { filename: "app.js" });
          await new Promise((r) => setTimeout(r, 25));

          // 1. Notched budget meter for limit <= 12 (6 slots, 3 filled)
          const meter = elementsById.get("kpi-budget-meter");
          assert.equal(meter.className, "slot-notches");
          assert.equal((meter.innerHTML.match(/class="slot-notch filled"/g) || []).length, 3);
          assert.equal((meter.innerHTML.match(/class="slot-notch"/g) || []).length, 3);

          // 2. Re-render updates notched meter cleanly (5 of 6 filled)
          budgetPayload = { day: "2026-12-03", used: 5, limit: 6, remaining: 1 };
          elementsById.get("refresh-btn").dispatch("click");
          await new Promise((r) => setTimeout(r, 25));
          assert.equal(meter.className, "slot-notches");
          assert.equal((meter.innerHTML.match(/class="slot-notch filled"/g) || []).length, 5);

          // 3. Proportional bar for limit > 12 (5 / 20 -> 25%)
          budgetPayload = { day: "2026-12-03", used: 5, limit: 20, remaining: 15 };
          elementsById.get("refresh-btn").dispatch("click");
          await new Promise((r) => setTimeout(r, 25));
          assert.equal(meter.className, "meter-track");
          assert.match(meter.innerHTML, /width:25%/);

          // 4. Limit 0 renders empty bar without NaN
          budgetPayload = { day: "2026-12-03", used: 0, limit: 0, remaining: 0 };
          elementsById.get("refresh-btn").dispatch("click");
          await new Promise((r) => setTimeout(r, 25));
          assert.equal(meter.className, "meter-track");
          assert.match(meter.innerHTML, /width:0%/);

          // 5. Digit shortcuts 1-5 switch views, update #view-title and aria-current
          const sendKey = (ev) => (docListeners.keydown || []).forEach((fn) => fn({ preventDefault() {}, ...ev }));
          sendKey({ key: "3" });
          await new Promise((r) => setTimeout(r, 25));
          assert.equal(elementsById.get("view-title").textContent, "Pull Requests");
          assert.equal(indexTabs.find((t) => t.dataset.view === "prs").getAttribute("aria-current"), "page");
          assert.equal(indexTabs.find((t) => t.dataset.view === "overview").getAttribute("aria-current"), null);

          assert.deepEqual(statusCalls, Array(3).fill("/api/prs/refresh"));
          const target = { closest: (s) => s === "[data-open-pr]" ? {dataset: {openPr: "o/a", prNum: "7"}} : null };
          await document.body.dispatch("click", { target });
          await new Promise((r) => setTimeout(r, 25));
          assert.equal(statusCalls.at(-1), "/api/prs/refresh?repo=o%2Fa&number=7");
          assert.match(elementsById.get("drawer-body").innerHTML, /merged/);
          const tab = { closest: (s) => s === "[data-dtab]" ? {dataset: {dtab: "verify"}} : null };
          await document.body.dispatch("click", { target: tab });
          sendKey({ key: "r" });
          await new Promise((r) => setTimeout(r, 25));
          assert.equal(detailReads, 1);
          assert.equal(statusCalls.filter(url => url.includes("?")).length, 2);
          assert.match(elementsById.get("drawer-tabs").innerHTML, /active[^>]+data-dtab="verify"/);
          sendKey({ key: "Escape" });

          hangRefresh = true;
          await elementsById.get("refresh-btn").dispatch("click");
          hangRefresh = false;
          assert.equal(elementsById.get("refresh-btn").disabled, false);
          assert.match(elementsById.get("last-sync").textContent, /timed out/);

          // 6. Modifier keys are ignored (Ctrl+1, Meta+2, Alt+4, Ctrl+r)
          const beforeCount = fetchCount;
          sendKey({ key: "1", ctrlKey: true });
          sendKey({ key: "2", metaKey: true });
          sendKey({ key: "4", altKey: true });
          sendKey({ key: "r", ctrlKey: true });
          await new Promise((r) => setTimeout(r, 25));
          assert.equal(elementsById.get("view-title").textContent, "Pull Requests");
          assert.equal(fetchCount, beforeCount);

          // 7. Focused INPUT ignores single-key shortcuts
          document.activeElement = { tagName: "INPUT" };
          sendKey({ key: "1" });
          await new Promise((r) => setTimeout(r, 25));
          assert.equal(elementsById.get("view-title").textContent, "Pull Requests");
          document.activeElement = null;

          // A failed save stages the repair. Only a second save writes it.
          sendKey({ key: "6" });
          await new Promise((r) => setTimeout(r, 25));
          assert.equal(elementsById.get("view-title").textContent, "Configuration");
          const draft = elementsById.get("config-text");
          assert.equal(draft.value, savedTOML);
          const reference = elementsById.get("config-reference-sections").children[0];
          assert.equal(reference.children[0].textContent, "[run]");
          assert.equal(reference.children[1].children[1].textContent, "Parallel workers.");
          const highlight = elementsById.get("config-highlight");
          assert.match(highlight.innerHTML, /toml-table/);
          assert.match(highlight.innerHTML, /toml-key/);
          draft.value = savedTOML + "# <img>";
          await draft.dispatch("input");
          assert.match(highlight.innerHTML, /toml-comment.*&lt;img&gt;/);
          draft.value = invalidTOML;
          await draft.dispatch("input");
          const editor = elementsById.get("config-editor");
          await editor.dispatch("submit", { preventDefault() {} });
          assert.deepEqual(configCalls.map((call) => call.url),
            ["/api/config", "/api/config/conversation", "/api/config/save", "/api/config/conversation"]);
          assert.equal(configCalls[3].payload.repair, true);
          assert.equal(configCalls[3].payload.text, invalidTOML);
          const turns = elementsById.get("config-messages").children;
          assert.ok(turns[0].children[1].textContent.includes(configError));
          assert.equal(turns[1].children[1].textContent, "Use three workers.");
          assert.equal(draft.value, fixedTOML);
          const restart = elementsById.get("config-restart");
          assert.equal(restart.disabled, true);
          assert.match(highlight.innerHTML, /toml-changed.*workers/);
          assert.doesNotMatch(highlight.innerHTML, /toml-error/);
          assert.equal(draft.getAttribute("aria-invalid"), "false");
          assert.equal(elementsById.get("config-save").disabled, false);
          assert.equal(configCalls.length, 4);
          await editor.dispatch("submit", { preventDefault() {} });
          assert.deepEqual(configCalls[4].payload, { text: fixedTOML, revision: "first" });
          assert.doesNotMatch(highlight.innerHTML, /toml-changed/);
          assert.equal(restart.disabled, false);

          badConfigBody = true;
          await elementsById.get("config-reload").dispatch("click");
          assert.equal(draft.value, fixedTOML);
          assert.match(elementsById.get("config-status").textContent, /Unexpected response/);

          badConfigBody = false;
          for (const invalid of [undefined, null, [], "bad", {run: null}, {run: {workers: 3}}]) {
            configReference = invalid;
            await elementsById.get("config-reload").dispatch("click");
            assert.equal(draft.value, savedTOML);
            assert.equal(draft.disabled, false);
            assert.equal(elementsById.get("config-status").textContent, "");
            assert.equal(elementsById.get("config-reference").classList.contains("hidden"), true);
          }
          configReference = {run: {workers: "Parallel workers."}};
          await elementsById.get("config-reload").dispatch("click");
          assert.equal(elementsById.get("config-reference").classList.contains("hidden"), false);

          const input = elementsById.get("config-message");
          const chat = elementsById.get("config-chat");
          input.value = "Use two workers instead.";
          hangChat = true;
          await chat.dispatch("submit", { preventDefault() {} });
          assert.equal(chatTimers[0], 15_000);
          assert.match(elementsById.get("config-chat-status").textContent, /browser timed out after 15 seconds/i);
          assert.equal(input.value, "Use two workers instead.");
          assert.equal(elementsById.get("config-send").disabled, false);
          hangChat = false;
          await chat.dispatch("submit", { preventDefault() {} });
          assert.equal(configCalls.at(-1).payload.message, "Use two workers instead.");
          assert.equal(input.value, "");
          await editor.dispatch("submit", {preventDefault() {}});
          diskText = fixedTOML;
          diskRevision = "second";
          const refreshConfig = async () => {
            await elementsById.get("refresh-btn").dispatch("click");
            await new Promise((resolve) => setTimeout(resolve, 25));
          };
          loseRestartReply = true;
          await restart.dispatch("click");
          assert.equal(configCalls.at(-1).url, "/api/config/restart");
          assert.equal(restart.disabled, true);
          await refreshConfig();
          assert.match(elementsById.get("config-status").textContent, /No restart is pending/);
          assert.equal(restart.disabled, false);

          loseRestartReply = false;
          restartPending = true;
          await restart.dispatch("click");
          await refreshConfig();
          assert.equal(restart.disabled, true);
          assert.equal(draft.value, diskText);
          configInstance = "two";
          restartPending = false;
          diskRevision = "third";
          diskText = "# Changed outside Sadoc";
          await refreshConfig();
          assert.match(elementsById.get("config-status").textContent, /file changed since the restart request/);
          assert.equal(draft.value, diskText);
          assert.equal(restart.disabled, false);
          assert.equal(configCalls.filter(call => call.url === "/api/config/restart").length, 2);
        }

        run().catch((err) => {
          console.error(err);
          process.exit(1);
        });
        """
    )

    result = subprocess.run(
        [node, "-e", harness, str(web_dir)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_run_endpoint_shares_login_failure_limit(tmp_path):
    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    submit = Mock()
    server = UIServer(
        cfg, tmp_path / "state.db", ActivityHub(), auth_token="secret", request_run=submit
    )
    server.start()
    try:
        for path, body in [("/api/auth", {"token": "wrong"})] * 4 + [
            ("/api/run", {"action": "next"}),
            ("/api/run", {"action": "next"}),
        ]:
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
            conn.request("POST", path, json.dumps(body), {"X-Sadoc-Action": "run"})
            response = conn.getresponse()
            response.read()
            conn.close()
            if response.status == 429:
                assert response.getheader("Retry-After")
            else:
                assert response.status == 401
        assert response.status == 429
        submit.assert_not_called()
    finally:
        server.stop()


def test_queue_refresh_tracks_manual_request_and_scope_removal(tmp_path):
    db = tmp_path / "state.db"
    state = State(db)
    try:
        queue = Queue(state.conn)
        queue.sync(["acme/web"], [], 900)
        reader = UIServer(Config(), db, ActivityHub()).reader
        assert not reader.queue_list()["items"][0]["run_requested"]
        assert Queue.request_run(state.conn, "scan:acme/web", 100, True)
        assert reader.queue_list()["items"][0]["run_requested"]
        queue.sync([], [], 101)
        assert reader.queue_list()["items"] == []
        queue.sync(["acme/web"], [], 102)
        assert not reader.queue_list()["items"][0]["run_requested"]
    finally:
        state.close()


def test_refresh_endpoint_requires_auth_and_action_header(tmp_path):
    cfg = Config(service=Service(ui=True, ui_port=0))
    refresh = Mock(return_value={"failed": 0, "pr": {"state": "merged", "status_checked_at": 42}})
    server = UIServer(
        cfg, tmp_path / "state.db", ActivityHub(), auth_token="secret", refresh_prs=refresh
    )
    url = server.start() + "/api/prs/refresh?repo=o%2Fa&number=7"
    request = urllib.request.Request(url, method="POST")
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        assert error.value.code == 401
        request.add_header("Authorization", "Bearer secret")
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        assert error.value.code == 403
        refresh.assert_not_called()
        request.add_header("X-Sadoc-Action", "refresh")
        with urllib.request.urlopen(request) as response:
            assert json.load(response) == refresh.return_value
        refresh.assert_called_once_with("o/a", 7)
        refresh.side_effect = RuntimeError("private diagnostic")
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        assert error.value.code == 500
        assert json.load(error.value) == {"error": "refresh failed"}
    finally:
        server.stop()


def test_activity_hub_records_pi_events_coalesces_deltas_and_protects_secrets():
    hub = ActivityHub()
    sub = hub.subscribe()
    assert sub is not None
    try:
        hub.job_started(
            {
                "key": "update:acme/web:1",
                "kind": "update",
                "repo": "acme/web",
                "priority": 30,
                "estimate": 120.0,
                "reason": "routine",
                "attempts": 0,
                "payload": '{"touch":["package.json"]}',
            }
        )
        assert not hub.pi_snapshot()["has_data"]

        hub.record_pi_event(
            {"type": "sadoc_prompt_start", "model": "qwen3-coder", "mode": "edit", "stage": "bump"}
        )
        hub.record_pi_event({"type": "turn_start", "stage": "bump"})
        hub.record_pi_event(
            {
                "type": "message_update",
                "stage": "bump",
                "assistantMessageEvent": {"type": "thinking_start", "contentIndex": 0},
            }
        )
        hub.record_pi_event(
            {
                "type": "message_update",
                "stage": "bump",
                "assistantMessageEvent": {
                    "type": "thinking_delta",
                    "contentIndex": 0,
                    "delta": "\x1b[33mInspecting\x1b[0m ",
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
                    "delta": "package.json",
                },
            }
        )
        hub.record_pi_event(
            {
                "type": "message_update",
                "stage": "bump",
                "assistantMessageEvent": {"type": "thinking_end", "contentIndex": 0},
            }
        )
        hub.record_pi_event(
            {
                "type": "tool_execution_start",
                "stage": "bump",
                "toolCallId": "t1",
                "toolName": "read",
                "args": {"path": "package.json", "offset": 1, "limit": 50},
            }
        )
        hub.record_pi_event(
            {
                "type": "tool_execution_end",
                "stage": "bump",
                "toolCallId": "t1",
                "toolName": "read",
                "result": {"content": [{"type": "text", "text": "{}"}]},
                "isError": False,
                "duration_s": 0.05,
            }
        )
        hub.record_pi_event(
            {
                "type": "tool_execution_start",
                "stage": "verify",
                "toolCallId": "t2",
                "toolName": "bash",
                "displayCommand": "npm test",
                "args": {"command": "bwrap --ro-bind / / bash -c 'npm test'"},
                "rpc": True,
            }
        )
        hub.record_pi_event(
            {
                "type": "tool_execution_update",
                "stage": "verify",
                "toolCallId": "t2",
                "toolName": "bash",
                "output": "\x1b[32mPASS 10\x1b[0m",
            }
        )
        assert "verify" in hub.snapshot()["active_job"]["step"]
        hub.record_pi_event(
            {
                "type": "tool_execution_end",
                "stage": "verify",
                "toolCallId": "t2",
                "toolName": "bash",
                "output": "\x1b[32mPASS 10\x1b[0m",
                "isError": False,
                "duration_s": 1.2,
                "rpc": True,
            }
        )
        hub.record_pi_event(
            {
                "type": "message_update",
                "stage": "bump",
                "usage": {"input": 100, "output": 42, "totalTokens": 142},
                "assistantMessageEvent": {
                    "type": "text_delta",
                    "contentIndex": 1,
                    "delta": "Updated package.",
                },
            }
        )
        hub.record_pi_event(
            {
                "type": "sadoc_prompt_end",
                "stage": "bump",
                "settled": True,
                "stop_reason": "stop",
                "error": None,
                "duration_s": 2.4,
                "usage": {"input": 100, "output": 42, "totalTokens": 142},
            }
        )

        snap = hub.pi_snapshot()
        assert snap["has_data"] is True
        assert snap["active"] is False
        assert snap["model"] == "qwen3-coder"
        assert snap["turn"] == 1
        assert snap["usage"] == {"input": 100, "output": 42, "totalTokens": 142}
        assert "base_url" not in json.dumps(snap)

        thinking = [it for it in snap["items"] if it["kind"] == "thinking"]
        assert thinking[0]["text"] == "Inspecting package.json"
        tools = [it for it in snap["items"] if it["kind"] == "tool"]
        assert tools[0]["summary"] == "package.json (offset=1 limit=50)"
        assert tools[1]["summary"] == "npm test"
        assert tools[1]["output"] == "PASS 10"
        assert tools[1]["rpc"] is True
        texts = [it for it in snap["items"] if it["kind"] == "text"]
        assert texts[0]["text"] == "Updated package."

        hub.job_finished(
            {"key": "update:acme/web:1", "kind": "update", "repo": "acme/web"},
            status="ok",
            duration=3.0,
        )
        assert hub.pi_snapshot()["job_status"] == "ok"

        # Starting the next job resets the Pi stream and emits reset.
        hub.job_started(
            {
                "key": "scan:acme/api",
                "kind": "scan",
                "repo": "acme/api",
                "priority": 20,
                "estimate": 10.0,
                "reason": "scheduled",
                "attempts": 0,
                "payload": "{}",
            }
        )
        assert not hub.pi_snapshot()["has_data"]

        drained = []
        while not sub.empty():
            drained.append(sub.get_nowait())
        pi_events = [payload for name, payload in drained if name == "pi"]
        assert any(ev["action"] == "reset" for ev in pi_events)
    finally:
        hub.unsubscribe(sub)
        hub.close()


def test_live_endpoint_and_sse_late_join_and_auth(tmp_path):
    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    hub = ActivityHub()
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
        {"type": "sadoc_prompt_start", "model": "qwen-test", "mode": "edit", "stage": "bump"}
    )
    hub.record_pi_event(
        {
            "type": "message_update",
            "stage": "bump",
            "assistantMessageEvent": {
                "type": "thinking_delta",
                "contentIndex": 0,
                "delta": "Already thinking before client connected",
            },
        }
    )
    server = UIServer(cfg, tmp_path / "empty.db", hub, auth_token="top-secret")
    url = server.start()
    parsed = urlparse(url)

    received: list[tuple[str, dict]] = []
    ready = threading.Event()

    def reader():
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        conn.request("GET", "/api/stream", headers={"Authorization": "Bearer top-secret"})
        resp = conn.getresponse()
        assert resp.status == 200
        event_name = ""
        while True:
            raw = resp.readline()
            if not raw:
                break
            line = raw.decode("utf-8").strip()
            if line.startswith("event: "):
                event_name = line[7:]
            elif line.startswith("data: "):
                received.append((event_name, json.loads(line[6:])))
                if any(
                    name == "pi" and payload.get("action") == "item_start"
                    for name, payload in received
                ):
                    ready.set()
        conn.close()

    try:
        with pytest.raises(urllib.error.HTTPError) as unauth:
            urllib.request.urlopen(f"{url}/api/live", timeout=5)
        assert unauth.value.code == 401

        req = urllib.request.Request(
            f"{url}/api/live", headers={"Authorization": "Bearer top-secret"}
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            live = json.load(resp)
        assert live["has_data"] is True
        assert live["items"][0]["kind"] == "status"
        assert live["items"][1]["text"] == "Already thinking before client connected"

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        time.sleep(0.1)
        hub.record_pi_event(
            {
                "type": "tool_execution_start",
                "stage": "bump",
                "toolCallId": "tc-late",
                "toolName": "edit",
                "args": {"path": "package.json"},
            }
        )
        assert ready.wait(timeout=3)
    finally:
        server.stop()
    thread.join(timeout=3)

    pi_msgs = [payload for name, payload in received if name == "pi"]
    assert pi_msgs[0]["action"] == "snapshot"
    assert pi_msgs[0]["state"]["seq"] == pi_msgs[0]["seq"]
    assert pi_msgs[0]["state"]["items"][1]["text"] == "Already thinking before client connected"
    assert any(
        msg["action"] == "item_start" and msg["item"]["tool"] == "edit" for msg in pi_msgs[1:]
    )
    seqs = [msg["seq"] for msg in pi_msgs]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))


def test_service_and_worker_forward_stage_tagged_pi_events(tmp_path, monkeypatch):
    from sadoc.pipeline import Worker
    from sadoc.piworker import TurnResult

    seen_kwargs: list[dict] = []
    recorded: list[dict] = []

    class FakeSession:
        def __init__(self, **kwargs):
            seen_kwargs.append(kwargs)
            self.on_event = kwargs.get("on_event")

        def prompt(self, message, **kwargs):
            assert "stage" not in kwargs
            if self.on_event:
                self.on_event({"type": "sadoc_prompt_start", "model": "m", "mode": "edit"})
            return TurnResult(text="ok", settled=True, stop_reason="stop")

    monkeypatch.setattr("sadoc.pipeline.PiSession", FakeSession)
    state = State(tmp_path / "state.db")
    try:
        worker = Worker(Config(), Mock(), state)
        worker._pi_session(cwd=tmp_path, model=Mock(), agent_dir=tmp_path)
        assert "on_event" not in seen_kwargs[-1]

        worker.pi_event_handler = recorded.append
        s2 = worker._pi_session(cwd=tmp_path, model=Mock(), agent_dir=tmp_path)
        assert "on_event" in seen_kwargs[-1]
        worker._prompt(s2, "bump deps", stage="bump")
        assert recorded == [
            {"type": "sadoc_prompt_start", "model": "m", "mode": "edit", "stage": "bump"}
        ]

        # service.serve binds worker.pi_event_handler to hub.record_pi_event and restores it cleanly.
        cfg = Config(
            state_db=tmp_path / "serve.db",
            workdir=tmp_path / "work",
            service=Service(ui=True, ui_host="127.0.0.1", ui_port=0),
        )
        cfg.workdir.mkdir(parents=True, exist_ok=True)
        handlers = {}
        started = threading.Event()
        bound_handler = []
        worker_holder: list[Worker] = []

        def fake_log(msg, *args, **kwargs):
            if isinstance(msg, str) and msg.startswith("UI listening on "):
                started.set()

        monkeypatch.setattr(service.signal, "signal", handlers.__setitem__)
        monkeypatch.setattr(service.Service, "tick", lambda self: False)

        def run_serve():
            serve_state = State(cfg.state_db)
            try:
                serve_worker = Worker(cfg, Mock(), serve_state, log=fake_log)
                serve_worker.pi_event_handler = None
                worker_holder.append(serve_worker)
                service.serve(serve_worker)
            finally:
                serve_state.close()

        t = threading.Thread(target=run_serve, daemon=True)
        t.start()
        try:
            assert started.wait(timeout=5)
            bound_handler.append(worker_holder[0].pi_event_handler)
        finally:
            if service.signal.SIGTERM in handlers:
                handlers[service.signal.SIGTERM](service.signal.SIGTERM, None)
            t.join(timeout=5)

        assert bound_handler[0] is not None
        assert bound_handler[0].__name__ == "record_pi_event"
        assert worker_holder[0].pi_event_handler is None
    finally:
        state.close()


def test_service_serve_recovers_interrupted_pi_stream_and_hydrates_live_api(tmp_path, monkeypatch):
    monkeypatch.setenv("SADOC_UI_UNSAFE_LIVE", "1")
    from sadoc.live_pi import build_persisted_record
    from sadoc.pipeline import Worker

    db_path = tmp_path / "serve.db"
    st = State(db_path)
    att_id = st.start_attempt("acme/serve", "tier_a")
    st.upsert_pi_stream(
        build_persisted_record(
            {
                "attempt_id": att_id,
                "repo": "acme/serve",
                "kind": "update",
                "stage": "bump",
                "model": "qwen3-coder",
                "status": "thinking",
                "status_detail": "Reasoning…",
                "turn": 1,
                "active": True,
                "started_at": 100.0,
                "updated_at": 110.0,
                "items": [
                    {
                        "id": 1,
                        "kind": "thinking",
                        "ts": 102.0,
                        "turn": 1,
                        "stage": "bump",
                        "text": "Active thought before crash",
                        "streaming": True,
                    }
                ],
            }
        )
    )
    st.close()

    cfg = Config(
        state_db=db_path,
        workdir=tmp_path / "work",
        service=Service(ui=True, ui_host="127.0.0.1", ui_port=0),
    )
    cfg.workdir.mkdir(parents=True, exist_ok=True)
    handlers = {}
    ready = threading.Event()
    ui_urls: list[str] = []

    def fake_log(msg, *args, **kwargs):
        if isinstance(msg, str) and msg.startswith("UI listening on "):
            ui_urls.append(msg.removeprefix("UI listening on ").strip())
            ready.set()

    monkeypatch.setattr(service.signal, "signal", handlers.__setitem__)
    monkeypatch.setattr(service.Service, "tick", lambda self: False)

    def run_serve():
        serve_state = State(cfg.state_db)
        try:
            serve_worker = Worker(cfg, Mock(), serve_state, log=fake_log)
            service.serve(serve_worker)
        finally:
            serve_state.close()

    t = threading.Thread(target=run_serve, daemon=True)
    t.start()
    try:
        assert ready.wait(timeout=5)
        status, live = _get_json(f"{ui_urls[0]}/api/live")
        assert status == 200
        assert live["has_data"] is True
        assert live["restored"] is True
        assert live["active"] is False
        assert live["interrupted"] is True
        assert live["status"] == "interrupted"
        assert live["attempt_id"] == att_id
        assert live["items"][0]["streaming"] is False
    finally:
        if service.signal.SIGTERM in handlers:
            handlers[service.signal.SIGTERM](service.signal.SIGTERM, None)
        t.join(timeout=5)


def test_ui_frontend_live_wire_pi_streaming():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    web_dir = Path(__file__).resolve().parent.parent / "sadoc" / "web"
    harness = textwrap.dedent(
        """
        const assert = require("node:assert/strict");
        const fs = require("node:fs");
        const path = require("node:path");
        const vm = require("node:vm");

        const webDir = process.argv[1];
        const html = fs.readFileSync(path.join(webDir, "index.html"), "utf8");
        const js = fs.readFileSync(path.join(webDir, "app.js"), "utf8");
        const configJs = fs.readFileSync(path.join(webDir, "config.js"), "utf8");

        function makeClassList(initial = "") {
          const set = new Set(initial.split(/\\s+/).filter(Boolean));
          return {
            add: (...c) => c.forEach((x) => set.add(x)),
            remove: (...c) => c.forEach((x) => set.delete(x)),
            toggle: (c, force) => {
              const on = force === undefined ? !set.has(c) : Boolean(force);
              if (on) set.add(c);
              else set.delete(c);
              return on;
            },
            contains: (c) => set.has(c),
          };
        }

        function makeEl(tag, attrs = {}) {
          const listeners = {};
          const attrMap = { ...attrs };
          const dataset = {};
          for (const [k, v] of Object.entries(attrs)) {
            if (k.startsWith("data-")) {
              const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
              dataset[camel] = v;
            }
          }
          return {
            tagName: tag.toUpperCase(),
            id: attrs.id || "",
            className: attrs.class || "",
            classList: makeClassList(attrs.class || ""),
            dataset,
            style: {},
            textContent: "",
            innerHTML: "",
            value: "",
            children: [],
            disabled: false,
            scrollTop: 0,
            scrollHeight: 0,
            focus() {},
            append(...c) { this.children.push(...c); },
            addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
            dispatch(ev, obj = {}) { return Promise.all((listeners[ev] || []).map((fn) => fn(obj))); },
            setAttribute(k, v) { attrMap[k] = String(v); },
            getAttribute(k) { return k in attrMap ? attrMap[k] : null; },
            removeAttribute(k) { delete attrMap[k]; },
            querySelector() { return null; },
            querySelectorAll() { return []; },
            closest() { return null; },
          };
        }

        const elementsById = new Map();
        const indexTabs = [];
        const views = [];
        const wireModeBtns = [];
        for (const match of html.matchAll(/<([a-z0-9]+)([^>]*)>/gi)) {
          const tag = match[1];
          const attrs = {};
          for (const am of match[2].matchAll(/([a-z0-9-]+)="([^"]*)"/gi)) attrs[am[1]] = am[2];
          const el = makeEl(tag, attrs);
          if (attrs.id) elementsById.set(attrs.id, el);
          if (el.classList.contains("index-tab")) indexTabs.push(el);
          if (el.classList.contains("view")) views.push(el);
          if (attrs["data-wiremode"]) wireModeBtns.push(el);
        }

        const document = {
          hidden: false,
          activeElement: null,
          documentElement: makeEl("html", { "data-theme": "parchment", "data-live-mode": "unsafe", "data-job-actions": "enabled" }),
          body: makeEl("body"),
          createElement: (tag) => makeEl(tag),
          getElementById: (id) => elementsById.get(id) || null,
          querySelector: () => null,
          querySelectorAll: (sel) => {
            if (sel === ".index-tab") return indexTabs;
            if (sel === ".view") return views;
            if (sel === "#wire-mode-switch [data-wiremode]") return wireModeBtns;
            return [];
          },
          addEventListener() {},
        };

        let activeEs = null;
        class FakeEventSource {
          constructor(url) {
            this.url = url;
            this.listeners = {};
            activeEs = this;
          }
          addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
          emit(ev, data) {
            (this.listeners[ev] || []).forEach((fn) => fn({ data: JSON.stringify(data) }));
          }
          close() {}
        }

        const sandbox = {
          console,
          URLSearchParams,
          AbortController,
          setTimeout,
          clearTimeout,
          setInterval: () => 0,
          clearInterval: () => {},
          Date,
          Math,
          Number,
          String,
          Array,
          Object,
          Set,
          JSON,
          encodeURIComponent,
          localStorage: (() => {
            const store = new Map();
            return {
              _store: store,
              getItem: (k) => (store.has(k) ? store.get(k) : null),
              setItem: (k, v) => {
                store.set(String(k), String(v));
              },
            };
          })(),
          EventSource: FakeEventSource,
          fetch: async (url) => {
            if (url === "/api/live") {
              sandbox._liveFetchCount += 1;
              const payload = sandbox._liveFetchHandler
                ? await sandbox._liveFetchHandler(sandbox._liveFetchCount)
                : sandbox._livePayload;
              return { ok: true, status: 200, json: async () => payload };
            }
            return {
              ok: true,
              status: 200,
              json: async () => ({
                service: {
                  phase: sandbox._activeJob ? "working" : "idle",
                  started_at: 1000,
                  uptime_seconds: 10,
                  models: { base: { model: "m" } },
                },
                active_job: sandbox._activeJob,
                budget: { day: "2026-12-10", used: 0, limit: 5, remaining: 5 },
                counts: { attempts_24h: {} },
                open_prs: [],
                next_jobs: [],
                recent_attempts: [],
                summary: {},
                items: [],
              }),
            };
          },
          document,
        };
        sandbox.window = sandbox;
        sandbox._activeJob = null;
        sandbox._livePayload = { has_data: false, seq: 0, items: [] };
        sandbox._liveFetchHandler = null;
        sandbox._liveFetchCount = 0;

        async function run() {
          vm.runInNewContext(fs.readFileSync(path.join(webDir, "chat.js"), "utf8"), sandbox);
          vm.runInNewContext(configJs, sandbox, { filename: "config.js" });
          vm.runInNewContext(js, sandbox, { filename: "app.js" });
          await new Promise((r) => setTimeout(r, 25));

          assert.ok(activeEs);
          assert.equal(elementsById.get("overview-pi-status").classList.contains("hidden"), true);
          assert.equal(elementsById.get("live-task-bar").classList.contains("hidden"), true);
          assert.equal(elementsById.get("wire-mode-switch").classList.contains("hidden"), true);
          assert.equal(elementsById.get("pi-pane").classList.contains("hidden"), true);
          assert.equal(elementsById.get("wire-panes").dataset.mode, "logs-only");

          // Jump via data-jump="logs" forces console subtab.
          await document.body.dispatch("click", {
            target: { closest: (s) => s === "[data-jump]" ? { dataset: { jump: "logs" } } : null },
          });
          await new Promise((r) => setTimeout(r, 25));
          assert.equal(elementsById.get("view-title").textContent, "Chronicle");
          assert.equal(elementsById.get("panel-console").classList.contains("hidden"), false);

          // An active non-Pi job shows #live-task-bar immediately while keeping Pi pane hidden.
          sandbox._activeJob = { key: "update:o/r:1", kind: "update", repo: "o/r", started_at: 1000, step: "Cloning repo" };
          activeEs.emit("state", {
            service: { phase: "working", started_at: 1000, uptime_seconds: 12, models: { base: { model: "m" } } },
            active_job: sandbox._activeJob,
            budget: { day: "2026-12-10", used: 0, limit: 5, remaining: 5 },
            counts: { attempts_24h: {} },
            open_prs: [],
            next_jobs: [],
            recent_attempts: [],
            summary: {},
          });
          assert.equal(elementsById.get("live-task-bar").classList.contains("hidden"), false);
          assert.equal(elementsById.get("wire-mode-switch").classList.contains("hidden"), true);
          assert.equal(elementsById.get("pi-pane").classList.contains("hidden"), true);
          assert.equal(elementsById.get("wire-panes").dataset.mode, "logs-only");
          assert.match(elementsById.get("pi-status-detail").textContent, /Cloning repo/);

          // Attach lightweight querySelector stub to #pi-stream-output for patchPiDeltaDom testing.
          const piOut = elementsById.get("pi-stream-output");
          const patchedBodies = new Map();
          const makePatchedChild = () => ({
            textContent: "",
            innerHTML: "",
            classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
            setAttribute() {},
          });
          piOut.querySelector = (sel) => {
            const m = String(sel).match(/(\\d+)/);
            if (!m) return null;
            const id = m[1];
            if (!piOut.innerHTML.includes(id)) return null;
            if (!patchedBodies.has(id)) {
              const card = makePatchedChild();
              const body = makePatchedChild();
              const sub = makePatchedChild();
              card.querySelector = (subSel) => (String(subSel).includes("meta") ? sub : body);
              patchedBodies.set(id, { card, body, sub });
            }
            return patchedBodies.get(id).card;
          };

          // Receive pi snapshot with active reasoning (truncated tail) and bash tool containing HTML XSS chars.
          activeEs.emit("pi", {
            action: "snapshot",
            seq: 5,
            state: {
              has_data: true,
              active: true,
              repo: "o/r",
              stage: "bump",
              model: "qwen3-coder",
              status: "thinking",
              status_detail: "Reasoning…",
              turn: 1,
              started_at: 1000,
              usage: { input: 500, output: 120, totalTokens: 620 },
              seq: 5,
              items: [
                { id: 1, kind: "thinking", ts: 1001, stage: "bump", text: "Check <script>alert(1)</script>", streaming: true, truncated: true },
                { id: 2, kind: "tool", ts: 1002, started_at: 1002, stage: "bump", tool: "bash", summary: "npm test", output: "<img onerror=x>", streaming: true },
              ],
            },
          });

          assert.equal(elementsById.get("overview-pi-status").classList.contains("hidden"), false);
          assert.equal(elementsById.get("live-task-bar").classList.contains("hidden"), false);
          assert.equal(elementsById.get("wire-mode-switch").classList.contains("hidden"), false);
          assert.equal(elementsById.get("wire-panes").dataset.mode, "split");
          assert.match(elementsById.get("pi-status-badge").textContent, /bump · Reasoning/);
          assert.match(elementsById.get("pi-status-meta").textContent, /qwen3-coder/);
          assert.match(piOut.innerHTML, />tail</);
          assert.doesNotMatch(elementsById.get("overview-pi-status").innerHTML, /<script>|<img/);
          assert.doesNotMatch(piOut.innerHTML, /<script>|<img/);
          assert.match(piOut.innerHTML, /&lt;script&gt;alert\\(1\\)&lt;\\/script&gt;/);
          assert.match(piOut.innerHTML, /&lt;img onerror=x&gt;/);

          // Duplicate seq is ignored; newer item_delta patches DOM in-place without refetching /api/live.
          const fetchesBeforeDelta = sandbox._liveFetchCount;
          activeEs.emit("pi", { action: "item_delta", seq: 5, item_id: 1, delta: " DUPE" });
          activeEs.emit("pi", { action: "item_delta", seq: 6, item_id: 1, delta: " NEXT" });
          assert.equal(sandbox._liveFetchCount, fetchesBeforeDelta);
          assert.ok(patchedBodies.has("1"));
          assert.doesNotMatch(patchedBodies.get("1").body.textContent, /DUPE/);
          assert.match(patchedBodies.get("1").body.textContent, /NEXT/);

          // Per-block collapse/expand via [data-toggle-pi-item] toggles aria-expanded and body visibility.
          await document.body.dispatch("click", {
            target: { closest: (s) => s === "[data-toggle-pi-item]" ? { dataset: { togglePiItem: "1" } } : null },
          });
          assert.match(piOut.innerHTML, /data-toggle-pi-item="1"[^>]*aria-expanded="false"/);
          assert.doesNotMatch(piOut.innerHTML, /NEXT/);
          await document.body.dispatch("click", {
            target: { closest: (s) => s === "[data-toggle-pi-item]" ? { dataset: { togglePiItem: "1" } } : null },
          });
          assert.match(piOut.innerHTML, /data-toggle-pi-item="1"[^>]*aria-expanded="true"/);
          assert.match(piOut.innerHTML, /NEXT/);

          // #activity-search filters visible Pi blocks (200 ms debounce).
          elementsById.get("activity-search").value = "npm test";
          await elementsById.get("activity-search").dispatch("input", { target: { value: "npm test" } });
          await new Promise((r) => setTimeout(r, 250));
          assert.doesNotMatch(piOut.innerHTML, /pi-item-thinking/);
          assert.match(piOut.innerHTML, /npm test/);
          elementsById.get("activity-search").value = "";
          await elementsById.get("activity-search").dispatch("input", { target: { value: "" } });
          await new Promise((r) => setTimeout(r, 250));

          // Sequence gap triggers resync via /api/live and adopts the newer snapshot.
          sandbox._livePayload = {
            has_data: true,
            active: true,
            repo: "o/r",
            stage: "fix",
            model: "qwen3-coder",
            status: "tool",
            status_detail: "Running bash",
            turn: 2,
            started_at: 1000,
            usage: { input: 700, output: 150, totalTokens: 850 },
            seq: 9,
            items: [
              { id: 1, kind: "thinking", ts: 1001, stage: "bump", text: "Check NEXT RESYNCED", streaming: false },
              { id: 2, kind: "tool", ts: 1002, started_at: 1002, stage: "fix", tool: "bash", summary: "npm test", output: "ok", streaming: false },
            ],
          };
          const fetchesBeforeGap = sandbox._liveFetchCount;
          activeEs.emit("pi", { action: "item_delta", seq: 9, item_id: 1, delta: " SKIPPED" });
          await new Promise((r) => setTimeout(r, 25));
          assert.ok(sandbox._liveFetchCount > fetchesBeforeGap);
          assert.match(piOut.innerHTML, /RESYNCED/);
          assert.doesNotMatch(piOut.innerHTML, /SKIPPED/);

          // Reasoning toggle hides thinking cards, then shows them again, and persists in localStorage.
          await elementsById.get("log-reasoning-btn").dispatch("click");
          assert.equal(elementsById.get("log-reasoning-btn").textContent, "Reasoning: Off");
          assert.equal(sandbox.localStorage.getItem("sadoc-wire-reasoning"), "off");
          assert.doesNotMatch(piOut.innerHTML, /pi-item-thinking/);
          await elementsById.get("log-reasoning-btn").dispatch("click");
          assert.equal(elementsById.get("log-reasoning-btn").textContent, "Reasoning: On");
          assert.equal(sandbox.localStorage.getItem("sadoc-wire-reasoning"), "on");
          assert.match(piOut.innerHTML, /pi-item-thinking/);

          // Layout mode switch updates panes and persists in localStorage.
          await document.body.dispatch("click", {
            target: { closest: (s) => s === "[data-wiremode]" ? { dataset: { wiremode: "pi" } } : null },
          });
          assert.equal(elementsById.get("wire-panes").dataset.mode, "pi");
          assert.equal(sandbox.localStorage.getItem("sadoc-wire-mode"), "pi");
          assert.equal(elementsById.get("pi-pane").classList.contains("hidden"), false);
          assert.equal(elementsById.get("logs-pane").classList.contains("hidden"), true);

          await document.body.dispatch("click", {
            target: { closest: (s) => s === "[data-wiremode]" ? { dataset: { wiremode: "logs" } } : null },
          });
          assert.equal(elementsById.get("wire-panes").dataset.mode, "logs");
          assert.equal(sandbox.localStorage.getItem("sadoc-wire-mode"), "logs");
          assert.equal(elementsById.get("pi-pane").classList.contains("hidden"), true);
          assert.equal(elementsById.get("logs-pane").classList.contains("hidden"), false);

          // Reset + cleared active_job hides #live-task-bar and #overview-pi-status cleanly.
          sandbox._activeJob = null;
          activeEs.emit("state", {
            service: { phase: "idle", started_at: 1000, uptime_seconds: 20, models: { base: { model: "m" } } },
            active_job: null,
            budget: { day: "2026-12-10", used: 0, limit: 5, remaining: 5 },
            counts: { attempts_24h: {} },
            open_prs: [],
            next_jobs: [],
            recent_attempts: [],
            summary: {},
          });
          activeEs.emit("pi", { action: "reset", seq: 10, state: { has_data: false, seq: 10, items: [] } });
          assert.equal(elementsById.get("overview-pi-status").classList.contains("hidden"), true);
          assert.equal(elementsById.get("live-task-bar").classList.contains("hidden"), true);
          assert.equal(elementsById.get("wire-panes").dataset.mode, "logs-only");

          // Restore split mode so #pi-stream-output renders during resync/restart checks.
          await document.body.dispatch("click", {
            target: { closest: (s) => s === "[data-wiremode]" ? { dataset: { wiremode: "split" } } : null },
          });

          // Thread 2: Stale in-flight /api/live resync must not overwrite newer SSE state.
          sandbox._activeJob = { key: "update:o/r:2", kind: "update", repo: "o/r", started_at: 1000, step: "Bumping" };
          activeEs.emit("pi", {
            action: "snapshot",
            seq: 8,
            state: {
              has_data: true,
              active: true,
              repo: "o/r",
              stage: "bump",
              model: "qwen3-coder",
              status: "text",
              status_detail: "Writing",
              turn: 1,
              started_at: 1000,
              seq: 8,
              items: [{ id: 10, kind: "text", ts: 1010, stage: "bump", text: "BASE_8", streaming: false }],
            },
          });
          let releaseStaleFetch;
          sandbox._liveFetchHandler = () => new Promise((resolve) => { releaseStaleFetch = resolve; });
          activeEs.emit("pi", { action: "item_delta", seq: 10, item_id: 10, delta: " GAP_10" });
          assert.ok(releaseStaleFetch);
          activeEs.emit("pi", {
            action: "snapshot",
            seq: 12,
            state: {
              has_data: true,
              active: true,
              repo: "o/r",
              stage: "bump",
              model: "qwen3-coder",
              status: "text",
              status_detail: "Writing",
              turn: 1,
              started_at: 1000,
              seq: 12,
              items: [{ id: 10, kind: "text", ts: 1012, stage: "bump", text: "LIVE_12", streaming: false }],
            },
          });
          releaseStaleFetch({
            has_data: true,
            active: true,
            seq: 9,
            items: [{ id: 10, kind: "text", ts: 1011, stage: "bump", text: "STALE_9", streaming: false }],
          });
          await new Promise((r) => setTimeout(r, 25));
          assert.match(piOut.innerHTML, /LIVE_12/);
          assert.doesNotMatch(piOut.innerHTML, /STALE_9/);

          // Thread 4: Sequence gap while resync is in flight triggers exactly one trailing resync.
          sandbox._liveFetchCount = 0;
          let releaseFirstGapFetch;
          sandbox._liveFetchHandler = (callNum) => {
            if (callNum === 1) {
              return new Promise((resolve) => { releaseFirstGapFetch = resolve; });
            }
            return {
              has_data: true,
              active: true,
              repo: "o/r",
              stage: "bump",
              model: "qwen3-coder",
              status: "text",
              status_detail: "Synced",
              turn: 1,
              started_at: 1000,
              seq: 15,
              items: [{ id: 10, kind: "text", ts: 1015, stage: "bump", text: "RESYNC_15", streaming: true }],
            };
          };
          activeEs.emit("pi", { action: "item_delta", seq: 14, item_id: 10, delta: " GAP_14" });
          assert.equal(sandbox._liveFetchCount, 1);
          activeEs.emit("pi", { action: "item_delta", seq: 15, item_id: 10, delta: " DROPPED_GAP" });
          releaseFirstGapFetch({
            has_data: true,
            active: true,
            seq: 13,
            items: [{ id: 10, kind: "text", ts: 1013, stage: "bump", text: "RESYNC_13", streaming: true }],
          });
          await new Promise((r) => setTimeout(r, 30));
          assert.equal(sandbox._liveFetchCount, 2);
          assert.match(piOut.innerHTML, /RESYNC_15/);
          assert.doesNotMatch(piOut.innerHTML, /DROPPED_GAP/);
          sandbox._liveFetchHandler = null;

          // Thread 1: item_end pushing an unrecognised id still respects the 80-item cap.
          const eightyItems = Array.from({ length: 80 }, (_, idx) => ({
            id: 101 + idx,
            kind: "status",
            ts: 1100 + idx,
            text: `msg-${idx}`,
          }));
          activeEs.emit("pi", {
            action: "snapshot",
            seq: 16,
            state: { has_data: true, active: true, seq: 16, started_at: 1000, items: eightyItems },
          });
          activeEs.emit("pi", {
            action: "item_end",
            seq: 17,
            item: { id: 999, kind: "tool", ts: 1200, tool: "bash", summary: "late-capped", output: "ok", streaming: false },
          });
          assert.equal(elementsById.get("pi-pane-sub").textContent, "80 items");
          assert.match(piOut.innerHTML, /late-capped/);

          // Thread 3: Lower-seq snapshot after sadoc serve restart is adopted cleanly.
          activeEs.emit("pi", {
            action: "snapshot",
            seq: 2,
            state: {
              has_data: true,
              active: true,
              repo: "o/r",
              stage: "bump",
              model: "qwen3-coder",
              status: "text",
              status_detail: "Restarted",
              turn: 1,
              started_at: 1500,
              seq: 2,
              items: [{ id: 1, kind: "text", ts: 1501, stage: "bump", text: "RESTART_SEQ_2", streaming: true }],
            },
          });
          assert.match(piOut.innerHTML, /RESTART_SEQ_2/);
          activeEs.emit("pi", { action: "item_delta", seq: 3, item_id: 1, delta: " DELTA_3" });
          await document.body.dispatch("click", {
            target: { closest: (s) => s === "[data-toggle-pi-item]" ? { dataset: { togglePiItem: "1" } } : null },
          });
          await document.body.dispatch("click", {
            target: { closest: (s) => s === "[data-toggle-pi-item]" ? { dataset: { togglePiItem: "1" } } : null },
          });
          assert.match(piOut.innerHTML, /RESTART_SEQ_2 DELTA_3/);

          // Restarting sadoc serve into idle clears stale Pi state even without a pi SSE frame.
          sandbox._activeJob = null;
          activeEs.emit("state", {
            service: { phase: "idle", started_at: 2000, uptime_seconds: 1, models: { base: { model: "m" } } },
            started_at: 2000,
            active_job: null,
            budget: { day: "2026-12-10", used: 0, limit: 5, remaining: 5 },
            counts: { attempts_24h: {} },
            open_prs: [],
            next_jobs: [],
            recent_attempts: [],
            summary: {},
          });
          assert.equal(elementsById.get("overview-pi-status").classList.contains("hidden"), true);
          assert.equal(elementsById.get("live-task-bar").classList.contains("hidden"), true);
        }

        run().catch((err) => {
          console.error(err);
          process.exit(1);
        });
        """
    )

    result = subprocess.run(
        [node, "-e", harness, str(web_dir)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_persisted_pi_api_restart_attempt_timeline_and_legacy_db_compat(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-ui-key-999")
    db_path = tmp_path / "state.db"
    st = State(db_path)
    attempt_done = st.start_attempt("acme/web", "tier_a")
    st.end_attempt(attempt_done, "pr_opened", "https://github.com/acme/web/pull/17")
    attempt_crashed = st.start_attempt("acme/api", "tier_b")

    # Persist one completed attempt stream via ActivityHub, and one active crashed stream directly.
    hub1 = ActivityHub(
        db_path=db_path,
        secret_names=["OPENAI_API_KEY"],
        redacted_values=["http://secret-host:8080/v1"],
    )
    try:
        hub1.job_started(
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
        hub1.record_pi_event(
            {
                "type": "sadoc_prompt_start",
                "attempt_id": attempt_done,
                "stage": "bump",
                "model": "qwen3-coder",
                "mode": "edit",
            }
        )
        hub1.record_pi_event(
            {
                "type": "message_update",
                "attempt_id": attempt_done,
                "stage": "bump",
                "assistantMessageEvent": {
                    "type": "thinking_delta",
                    "delta": "Inspecting deps with sk-secret-ui-key-999",
                },
            }
        )
        hub1.record_pi_event(
            {
                "type": "tool_execution_start",
                "attempt_id": attempt_done,
                "stage": "verify",
                "toolCallId": "tc-ui-1",
                "toolName": "bash",
                "args": {"command": "npm test", "api_key": "never-in-summary"},
            }
        )
        hub1.record_pi_event(
            {
                "type": "tool_execution_end",
                "attempt_id": attempt_done,
                "stage": "verify",
                "toolCallId": "tc-ui-1",
                "toolName": "bash",
                "isError": False,
                "output": "PASS at http://secret-host:8080/v1",
                "duration_s": 0.5,
            }
        )
        hub1.record_pi_event(
            {
                "type": "sadoc_prompt_end",
                "attempt_id": attempt_done,
                "stage": "bump",
                "settled": True,
                "stop_reason": "stop",
                "usage": {"input": 100, "output": 40, "totalTokens": 140},
            }
        )
        hub1.job_finished(
            {"key": "update:acme/web:1", "kind": "update", "repo": "acme/web"},
            status="ok",
            duration=2.0,
        )
    finally:
        hub1.close()

    # Simulate an active crashed stream left in SQLite after the completed one.
    from sadoc.live_pi import build_persisted_record

    crashed_id = st.upsert_pi_stream(
        build_persisted_record(
            {
                "attempt_id": attempt_crashed,
                "repo": "acme/api",
                "kind": "update",
                "stage": "migrate",
                "model": "qwen-big",
                "status": "thinking",
                "status_detail": "Reasoning…",
                "turn": 3,
                "active": True,
                "started_at": time.time() - 5,
                "updated_at": time.time(),
                "items": [
                    {
                        "id": 1,
                        "kind": "thinking",
                        "ts": time.time(),
                        "turn": 3,
                        "stage": "migrate",
                        "text": "Partial reasoning before crash",
                        "streaming": True,
                    }
                ],
            }
        )
    )
    # Simulate server startup recovery.
    assert st.recover_interrupted_pi_streams() == 1
    st.close()

    cfg = Config(
        service=Service(ui=True, ui_host="127.0.0.1", ui_port=0),
    )
    cfg.base_model.base_url = "http://secret-host:8080/v1"
    hub2 = ActivityHub(
        db_path=db_path,
        secret_names=["OPENAI_API_KEY"],
        redacted_values=["http://secret-host:8080/v1"],
    )
    server = UIServer(cfg, db_path, hub2, auth_token="top-secret")
    url = server.start()
    parsed = urlparse(url)

    def _auth_get(path: str):
        req = urllib.request.Request(f"{url}{path}", headers={"Authorization": "Bearer top-secret"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.load(resp)

    try:
        # /api/live hydrates interrupted stream cleanly and exposes instance_id.
        status, live = _auth_get("/api/live")
        assert status == 200
        assert live["has_data"] is True
        assert live["restored"] is True
        assert live["active"] is False
        assert live["interrupted"] is True
        assert live["status"] == "interrupted"
        assert live["attempt_id"] == attempt_crashed
        assert live["instance_id"]
        assert live["items"][0]["streaming"] is False

        # /api/stream initial snapshot sends the hydrated stream.
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        conn.request("GET", "/api/stream", headers={"Authorization": "Bearer top-secret"})
        resp = conn.getresponse()
        assert resp.status == 200
        sse_pi = None
        event_name = ""
        for _ in range(30):
            line = resp.readline().decode("utf-8").strip()
            if line.startswith("event: "):
                event_name = line[7:]
            elif line.startswith("data: ") and event_name == "pi":
                sse_pi = json.loads(line[6:])
                break
        conn.close()
        assert sse_pi is not None
        assert sse_pi["action"] == "snapshot"
        assert sse_pi["state"]["attempt_id"] == attempt_crashed
        assert sse_pi["state"]["interrupted"] is True

        # /api/attempts includes summary Pi metadata without payload.
        _, att_list = _auth_get("/api/attempts")
        by_id = {row["id"]: row for row in att_list["items"]}
        assert by_id[attempt_done]["has_pi_stream"] is True
        assert by_id[attempt_done]["pi_model"] == "qwen3-coder"
        assert by_id[attempt_done]["pi_interrupted"] is False
        assert "payload" not in by_id[attempt_done]
        assert by_id[attempt_crashed]["has_pi_stream"] is True
        assert by_id[attempt_crashed]["pi_interrupted"] is True

        # /api/attempts/<id>/pi returns timeline and strips secrets/base_url.
        _, done_stream = _auth_get(f"/api/attempts/{attempt_done}/pi")
        assert done_stream["has_data"] is True
        assert done_stream["attempt_id"] == attempt_done
        assert done_stream["usage"] == {"input": 100, "output": 40, "totalTokens": 140}
        dumped = json.dumps(done_stream)
        assert "sk-secret-ui-key-999" not in dumped
        assert "http://secret-host:8080/v1" not in dumped
        assert "never-in-summary" not in dumped
        assert "base_url" not in dumped
        assert "api_key" not in dumped

        # /api/live/history and /api/live?stream_id=...
        _, hist = _auth_get("/api/live/history?repo=acme")
        assert len(hist["items"]) == 2
        assert "payload" not in hist["items"][0]
        _, by_sid = _auth_get(f"/api/live?stream_id={crashed_id}")
        assert by_sid["stream_id"] == crashed_id

        # Auth and 400/404 handling.
        with pytest.raises(urllib.error.HTTPError) as e401:
            urllib.request.urlopen(f"{url}/api/attempts/{attempt_done}/pi", timeout=5)
        assert e401.value.code == 401
        for bad_path, code in (
            ("/api/attempts/not-an-id/pi", 400),
            ("/api/attempts/999999/pi", 404),
            ("/api/live?stream_id=abc", 400),
            ("/api/live?stream_id=999999", 404),
        ):
            with pytest.raises(urllib.error.HTTPError) as err:
                _auth_get(bad_path)
            assert err.value.code == code
    finally:
        server.stop()

    # Legacy DB without pi_streams table stays compatible across all endpoints.
    legacy_db = tmp_path / "legacy.db"
    legacy_st = State(legacy_db)
    legacy_att = legacy_st.start_attempt("acme/legacy", "tier_a")
    legacy_st.conn.execute("DROP TABLE pi_streams")
    legacy_st.conn.commit()
    legacy_st.close()

    monkeypatch.setenv("SADOC_UI_UNSAFE_LIVE", "1")
    legacy_server = UIServer(cfg, legacy_db, ActivityHub())
    legacy_url = legacy_server.start()
    try:
        _, legacy_att_list = _get_json(f"{legacy_url}/api/attempts")
        assert legacy_att_list["items"][0]["id"] == legacy_att
        assert legacy_att_list["items"][0]["has_pi_stream"] is False
        _, legacy_live = _get_json(f"{legacy_url}/api/live")
        assert legacy_live["has_data"] is False
        _, legacy_hist = _get_json(f"{legacy_url}/api/live/history")
        assert legacy_hist == {"items": []}
        with pytest.raises(urllib.error.HTTPError) as e404:
            urllib.request.urlopen(f"{legacy_url}/api/attempts/{legacy_att}/pi", timeout=5)
        assert e404.value.code == 404
    finally:
        legacy_server.stop()


def test_ui_frontend_persisted_pi_hydration_restart_and_attempt_timeline():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    web_dir = Path(__file__).resolve().parent.parent / "sadoc" / "web"
    harness = textwrap.dedent(
        """
        const assert = require("node:assert/strict");
        const fs = require("node:fs");
        const path = require("node:path");
        const vm = require("node:vm");

        const webDir = process.argv[1];
        const html = fs.readFileSync(path.join(webDir, "index.html"), "utf8");
        const js = fs.readFileSync(path.join(webDir, "app.js"), "utf8");
        const configJs = fs.readFileSync(path.join(webDir, "config.js"), "utf8");

        function makeClassList(initial = "") {
          const set = new Set(initial.split(/\\s+/).filter(Boolean));
          return {
            add: (...c) => c.forEach((x) => set.add(x)),
            remove: (...c) => c.forEach((x) => set.delete(x)),
            toggle: (c, force) => {
              const on = force === undefined ? !set.has(c) : Boolean(force);
              if (on) set.add(c);
              else set.delete(c);
              return on;
            },
            contains: (c) => set.has(c),
          };
        }

        function makeEl(tag, attrs = {}) {
          const listeners = {};
          const attrMap = { ...attrs };
          const dataset = {};
          for (const [k, v] of Object.entries(attrs)) {
            if (k.startsWith("data-")) {
              const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
              dataset[camel] = v;
            }
          }
          return {
            tagName: tag.toUpperCase(),
            id: attrs.id || "",
            className: attrs.class || "",
            classList: makeClassList(attrs.class || ""),
            dataset,
            style: {},
            textContent: "",
            innerHTML: "",
            value: "",
            children: [],
            disabled: false,
            scrollTop: 0,
            scrollHeight: 0,
            focus() {},
            append(...c) { this.children.push(...c); },
            addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
            dispatch(ev, obj = {}) { return Promise.all((listeners[ev] || []).map((fn) => fn(obj))); },
            setAttribute(k, v) { attrMap[k] = String(v); },
            getAttribute(k) { return k in attrMap ? attrMap[k] : null; },
            removeAttribute(k) { delete attrMap[k]; },
            querySelector() { return null; },
            querySelectorAll() { return []; },
            closest() { return null; },
          };
        }

        const elementsById = new Map();
        const indexTabs = [];
        const views = [];
        const wireModeBtns = [];
        const activityTabs = [];
        for (const match of html.matchAll(/<([a-z0-9]+)([^>]*)>/gi)) {
          const tag = match[1];
          const attrs = {};
          for (const am of match[2].matchAll(/([a-z0-9-]+)="([^"]*)"/gi)) attrs[am[1]] = am[2];
          const el = makeEl(tag, attrs);
          if (attrs.id) elementsById.set(attrs.id, el);
          if (el.classList.contains("index-tab")) indexTabs.push(el);
          if (el.classList.contains("view")) views.push(el);
          if (attrs["data-wiremode"]) wireModeBtns.push(el);
          if (attrs["data-atab"]) activityTabs.push(el);
        }

        const document = {
          hidden: false,
          activeElement: null,
          documentElement: makeEl("html", { "data-theme": "parchment", "data-live-mode": "unsafe", "data-job-actions": "enabled" }),
          body: makeEl("body"),
          createElement: (tag) => makeEl(tag),
          getElementById: (id) => elementsById.get(id) || null,
          querySelector: () => null,
          querySelectorAll: (sel) => {
            if (sel === ".index-tab") return indexTabs;
            if (sel === ".view") return views;
            if (sel === "#wire-mode-switch [data-wiremode]") return wireModeBtns;
            if (sel === "#activity-tabs .filter-tab") return activityTabs;
            return [];
          },
          addEventListener() {},
        };

        let activeEs = null;
        class FakeEventSource {
          constructor(url) {
            this.url = url;
            this.listeners = {};
            activeEs = this;
          }
          addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
          emit(ev, data) {
            (this.listeners[ev] || []).forEach((fn) => fn({ data: JSON.stringify(data) }));
          }
          close() {}
        }

        const sandbox = {
          console,
          URLSearchParams,
          AbortController,
          setTimeout,
          clearTimeout,
          setInterval: () => 0,
          clearInterval: () => {},
          Date,
          Math,
          Number,
          String,
          Array,
          Object,
          Set,
          Map,
          JSON,
          encodeURIComponent,
          localStorage: (() => {
            const store = new Map();
            return {
              getItem: (k) => (store.has(k) ? store.get(k) : null),
              setItem: (k, v) => store.set(String(k), String(v)),
            };
          })(),
          EventSource: FakeEventSource,
          fetch: async (url) => {
            if (url === "/api/live") {
              return { ok: true, status: 200, json: async () => sandbox._livePayload };
            }
            if (String(url).startsWith("/api/attempts/7/pi")) {
              sandbox._attemptPiFetches += 1;
              return { ok: true, status: 200, json: async () => sandbox._attempt7Pi };
            }
            if (String(url).startsWith("/api/attempts?")) {
              return { ok: true, status: 200, json: async () => sandbox._attemptsPayload };
            }
            return {
              ok: true,
              status: 200,
              json: async () => ({
                service: { phase: "idle", started_at: 1000, uptime_seconds: 10, models: { base: { model: "m" } } },
                active_job: null,
                budget: { day: "2026-12-10", used: 0, limit: 5, remaining: 5 },
                counts: { attempts_24h: {} },
                open_prs: [],
                next_jobs: [],
                recent_attempts: [],
                summary: {},
                items: [],
              }),
            };
          },
          document,
        };
        sandbox.window = sandbox;
        sandbox._attemptPiFetches = 0;
        sandbox._livePayload = {
          has_data: true,
          active: false,
          restored: true,
          interrupted: true,
          instance_id: "inst-1",
          seq: 12,
          repo: "acme/web",
          stage: "bump",
          model: "qwen3-coder",
          status: "interrupted",
          status_detail: "Interrupted before completion",
          turn: 2,
          started_at: 1000,
          finished_at: 1020,
          elapsed_seconds: 20,
          usage: { input: 200, output: 50, totalTokens: 250 },
          items: [
            { id: 1, kind: "thinking", ts: 1005, stage: "bump", text: "Hydrated <script>alert(1)</script>", streaming: false },
            { id: 2, kind: "tool", ts: 1010, stage: "bump", tool: "bash", summary: "npm test", output: "<img onerror=x>", streaming: false },
          ],
        };
        sandbox._attemptsPayload = {
          items: [
            {
              id: 7,
              repo: "acme/web",
              stage: "tier_a",
              started_at: 900,
              ended_at: 925,
              status: "pr_opened",
              detail: "https://github.com/acme/web/pull/17",
              has_pi_stream: true,
              pi_model: "qwen3-coder",
              pi_items_count: 2,
              pi_interrupted: false,
            },
          ],
        };
        sandbox._attempt7Pi = {
          has_data: true,
          active: false,
          attempt_id: 7,
          repo: "acme/web",
          stage: "bump",
          model: "qwen3-coder",
          status: "done",
          turn: 1,
          elapsed_seconds: 25,
          usage: { input: 100, output: 30, totalTokens: 130 },
          items: [
            { id: 11, kind: "thinking", ts: 901, stage: "bump", text: "Attempt thought <script>xss</script>", streaming: false },
            { id: 12, kind: "tool", ts: 905, stage: "verify", tool: "bash", summary: "pytest -q", output: "<img src=x onerror=y>", is_error: false, duration_s: 1.1, streaming: false },
          ],
        };

        async function run() {
          vm.runInNewContext(fs.readFileSync(path.join(webDir, "chat.js"), "utf8"), sandbox);
          vm.runInNewContext(configJs, sandbox, { filename: "config.js" });
          vm.runInNewContext(js, sandbox, { filename: "app.js" });
          await new Promise((r) => setTimeout(r, 30));

          // Boot hydrated interrupted stream appears on overview rail cleanly & escaped.
          const ovPi = elementsById.get("overview-pi-status");
          assert.equal(ovPi.classList.contains("hidden"), false);
          assert.match(ovPi.innerHTML, /Interrupted/);
          assert.doesNotMatch(ovPi.innerHTML, /<script>|<img/);

          // Switch to Chronicle -> Live Wire to verify restored stream & metadata.
          await document.body.dispatch("click", {
            target: { closest: (s) => s === "[data-jump]" ? { dataset: { jump: "logs" } } : null },
          });
          await new Promise((r) => setTimeout(r, 30));
          assert.equal(elementsById.get("pi-status-dot").dataset.state, "interrupted");
          assert.match(elementsById.get("pi-status-meta").textContent, /restored/);
          assert.match(elementsById.get("pi-stream-output").innerHTML, /&lt;script&gt;alert\\(1\\)&lt;\\/script&gt;/);

          // Server restart with new instance_id and lower seq (1 < 12) replaces live state cleanly.
          activeEs.emit("pi", {
            action: "snapshot",
            seq: 1,
            instance_id: "inst-2",
            state: {
              has_data: true,
              active: true,
              instance_id: "inst-2",
              seq: 1,
              repo: "acme/api",
              stage: "fix",
              model: "qwen-next",
              status: "responding",
              status_detail: "Writing response…",
              turn: 1,
              started_at: 2000,
              items: [{ id: 1, kind: "text", ts: 2001, stage: "fix", text: "POST_RESTART_OK", streaming: true }],
            },
          });
          assert.match(elementsById.get("pi-stream-output").innerHTML, /POST_RESTART_OK/);
          assert.match(elementsById.get("pi-status-meta").textContent, /qwen-next/);

          // Switch to Attempts tab, expand attempt 7, and verify /api/attempts/7/pi timeline.
          await elementsById.get("activity-tabs").dispatch("click", {
            target: { closest: (s) => s === "[data-atab]" ? { dataset: { atab: "attempts" } } : null },
          });
          await new Promise((r) => setTimeout(r, 30));
          const attWrap = elementsById.get("attempts-table-wrap");
          assert.match(attWrap.innerHTML, /Pi · 2/);

          await document.body.dispatch("click", {
            target: { closest: (s) => s === "[data-toggle-attempt]" ? { dataset: { toggleAttempt: "7" } } : null },
          });
          await new Promise((r) => setTimeout(r, 30));
          assert.equal(sandbox._attemptPiFetches, 1);
          assert.match(attWrap.innerHTML, /Persisted Pi Timeline/);
          assert.match(attWrap.innerHTML, /&lt;script&gt;xss&lt;\\/script&gt;/);
          assert.match(attWrap.innerHTML, /&lt;img src=x onerror=y&gt;/);
          assert.doesNotMatch(attWrap.innerHTML, /<script>|<img /);

          // Toggle reasoning card off inside persisted attempt timeline.
          await document.body.dispatch("click", {
            target: {
              closest: (s) => s === "[data-toggle-attempt-pi-item]"
                ? { dataset: { toggleAttemptPiItem: "att-7:11" } }
                : null,
            },
          });
          assert.match(attWrap.innerHTML, /data-toggle-attempt-pi-item="att-7:11"[^>]*aria-expanded="false"/);
          assert.doesNotMatch(attWrap.innerHTML, /&lt;script&gt;xss/);
        }

        run().catch((err) => {
          console.error(err);
          process.exit(1);
        });
        """
    )

    result = subprocess.run(
        [node, "-e", harness, str(web_dir)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
