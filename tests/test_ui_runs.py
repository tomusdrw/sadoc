"""Authenticated repository controls and tool-free, side-effect-free drafting."""

import json
import os
import urllib.error
import urllib.request

import pytest

from sadoc import piworker
from sadoc.config import Config, ModelSpec, Service
from sadoc.state import State
from sadoc.ui import ActivityHub, UIServer


def call(url, path, body=None, *, auth=True, header=True):
    headers = {"Authorization": "Bearer test-runs"} if auth else {}
    if header:
        headers["X-Sadoc-Action"] = "config"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url + "/api/runs" + path, data=data, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=7)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.status, json.load(response)


@pytest.fixture
def ui(tmp_path):
    db = tmp_path / "state.db"
    state = State(db)
    state.record_scope(
        [("a", n, "main", 0, 0, "", int(n != "archived"), "") for n in ("one", "two", "archived")]
    )
    state.close()
    cfg = Config(service=Service(ui_port=0), models={"base": ModelSpec(model="drafting-base")})
    server = UIServer(cfg, db, ActivityHub(), auth_token="test-runs")
    try:
        yield server.start()
    finally:
        server.stop()


def test_save_run_with_instance_scope(ui):
    fields = {"name": "Readme check", "prompt": "Try installing from the README."}
    body = {"enabled": True, "scope": {"mode": "all", "repos": ["a/two"]}, "fields": fields}
    assert call(ui, "", auth=False)[0] == 401
    assert call(ui, "/template", body, header=False)[0] == 403
    assert call(ui, "/template", {"fields": fields})[0] == 400
    status, saved = call(ui, "/template", body)
    assert status == 200
    key = saved["id"]
    status, catalog = call(ui, "")
    assert status == 200
    assert catalog["repos"] == ["a/one", "a/two"]
    definition = next(run for run in catalog["runs"] if run["id"] == key)
    assert definition["scope"] == body["scope"]
    for repo, enabled in (("one", True), ("two", False), ("archived", False)):
        status, data = call(ui, "?repo=a/" + repo)
        assert status == 200
        assert next(run for run in data["runs"] if run["id"] == key)["enabled"] is enabled
    override = {"id": key, "repo": "a/one", "fields": {"enabled": False}}
    assert call(ui, "/override", override)[0] == 400
    update = {**body, "id": "scan", "fields": {}, "scope": {"mode": "selected", "repos": ["a/two"]}}
    assert call(ui, "/template", update)[0] == 200
    assert (
        next(r for r in call(ui, "?repo=a/one")[1]["runs"] if r["id"] == "scan")["enabled"] is False
    )
    assert (
        next(r for r in call(ui, "?repo=a/two")[1]["runs"] if r["id"] == "scan")["enabled"] is True
    )


def test_generate_uses_an_isolated_base_pi_session(ui, tmp_path, monkeypatch):
    trace = tmp_path / "request.json"
    executable = tmp_path / "pi"
    executable.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
request = json.loads(sys.stdin.readline())
Path(os.environ["DRAFT_TEST_TRACE"]).write_text(json.dumps({
    "args": sys.argv[1:], "files": os.listdir("."), "request": request,
    "model": json.loads((Path(os.environ["PI_CODING_AGENT_DIR"]) / "models.json").read_text()),
    "has_token": "GH_TOKEN" in os.environ,
}))
print(json.dumps({"type": "message_end", "message": {"role":"assistant", "stopReason":"stop",
    "content":[{"type":"text","text":"Tarea: instalar según el README."}]}}), flush=True)
print('{"type":"agent_settled"}', flush=True)
sys.stdin.read()
"""
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("DRAFT_TEST_TRACE", str(trace))
    monkeypatch.setenv("GH_TOKEN", "test-token-secret")
    _, before = call(ui, "?repo=a/one")
    for body, expected in (
        ({"description": ""}, 400),
        ({"description": "x" * 4001}, 400),
        ({"description": "test-token-secret"}, 422),
    ):
        assert call(ui, "/draft", body)[0] == expected
    for endpoint, body in (
        ("/template", {"fields": {"name": "example", "prompt": "test-token-secret"}}),
        (
            "/override",
            {
                "repo": "a/one",
                "id": "installation-guide",
                "fields": {"verification": "test-token-secret"},
            },
        ),
    ):
        assert call(ui, endpoint, body)[0] == 422
    assert not trace.exists()
    description = "Comprueba la instalación."
    assert call(ui, "/draft", {"description": description}, auth=False)[0] == 401
    assert call(ui, "/draft", {"description": description}, header=False)[0] == 403
    assert call(ui, "/draft", {"description": description}) == (
        200,
        {"prompt": "Tarea: instalar según el README."},
    )
    request = json.loads(trace.read_text())
    assert request["files"] == []
    assert request["has_token"] is False
    assert description in request["request"]["message"]
    assert {"--no-tools", "--no-mcp", "--no-skills", "--no-context-files"} <= set(request["args"])
    assert "drafting-base" in request["args"]
    assert call(ui, "?repo=a/one")[1] == before
    executable.unlink()
    monkeypatch.setenv("PATH", str(tmp_path))
    status, data = call(ui, "/draft", {"description": description})
    assert status == 502
    assert "pi executable" in data["error"]


@pytest.mark.parametrize(
    ("exception", "detail", "status", "reason", "retry"),
    [
        (piworker.PiPromptTimeout, "internal", 504, "10-minute", True),
        (piworker.PiInactivityTimeout, "internal", 504, "60 seconds", True),
        (piworker.PiError, "503 service unavailable", 503, "model service", True),
        (piworker.PiIncompleteResponse, "internal", 502, "complete prompt", True),
        (piworker.PiError, "unknown error", 502, "model configuration", False),
    ],
)
def test_draft_explains_failures(ui, monkeypatch, exception, detail, status, reason, retry):
    def fail(*args):
        raise exception(detail + " /private/operator-data")

    monkeypatch.setattr(piworker.PiSession, "start", fail)
    for _ in range(2):
        code, data = call(ui, "/draft", {"description": "Check the README."})
        assert code == status
        assert reason in data["error"]
        assert ("try again" in data["error"].lower()) == retry
        assert "/private" not in data["error"]


def test_run_form_preserves_edits_and_saves_only_on_submit(tmp_path):
    import shutil
    import subprocess
    from pathlib import Path

    browser = shutil.which("google-chrome") or shutil.which("chromium")
    if not browser:
        pytest.skip("Chromium is required for the browser form test")
    js = Path(__file__).resolve().parents[1] / "sadoc/web/runs.js"
    html = tmp_path / "test.html"
    html.write_text(
        f'<main></main><output id="result">incomplete</output><script src="{js.as_uri()}"></script>'
        + """
<script>
(async () => {
    const assert = (condition, message) => {if (!condition) throw Error(message)};
    const root = document.querySelector("main");
    const calls = [], pending = [];
    let delaySave = false;
    let active = true;
    const api = async (path, opts) => {
        if (!opts) {
            assert(path === "/api/runs", "global editor requested a repository");
            return {
                runs: [{id:"scan", name:"Dependency scan", builtin:true, enabled:true,
                        scope:{mode:"all", repos:["org/two"]}}],
                repos: ["org/one", "org/two"], policy: {allow_network:true, allow_containers:false}
            };
        }
        calls.push([path, JSON.parse(opts.body)]);
        if (path.endsWith("draft") || delaySave) return await new Promise((ok, fail) => pending.push({ok,fail}));
        return {id: "saved"};
    };
    const {refresh, leave} = window.SadocRuns.init(root, null, api, String, () => active);
    await refresh();
    root.querySelector('[data-new]').click();
    const el = (name) => root.querySelector('[name="'+name+'"]');
    // Dispatch a real DOM event and await its async handler, even when a test
    // deliberately resolves the mocked HTTP response after another action.
    function dispatch(element, property, action) {
        const handler = element[property];
        let completion;
        element[property] = function(event) {
            completion = handler.call(this, event);
            return completion;
        };
        try { action(); } finally { element[property] = handler; }
        assert(completion instanceof Promise, property + " did not start");
        return completion;
    }
    function generate() {
        const button = root.querySelector('[data-generate]');
        return dispatch(button, "onclick", () => button.click());
    }
    function submit(button) {
        const form = root.querySelector("form");
        return dispatch(form, "onsubmit", () => button ? button.click() : form.requestSubmit());
    }
    el("description").value = "Check instructions";
    el("name").value = "Docs";
    el("scopeMode").value = "selected";
    el("scopeMode").dispatchEvent(new Event("change"));
    root.querySelector('[data-repository][value="org/one"]').click();
    el("repoSearch").value = "two";
    el("repoSearch").dispatchEvent(new Event("input"));
    assert(root.querySelector('[data-repository][value="org/one"]').closest("label").hidden,
           "search did not filter the repository list");
    root.querySelector('[data-repository][value="org/two"]').click();
    el("enabled").checked = false;
    await refresh();
    assert(el("name").value === "Docs", "background refresh discarded edits");
    let request = generate();
    pending.shift().ok({prompt:"generated"});
    await request;
    assert(el("prompt").value === "generated", "empty editor should accept draft");
    request = generate();
    el("prompt").value = "edited by hand";
    el("prompt").dispatchEvent(new Event("input"));
    pending.shift().ok({prompt:"suggestion"});
    await request;
    assert(el("prompt").value === "edited by hand", "manual edits overwritten");
    root.querySelector('[data-apply]').click();
    assert(el("prompt").value === "suggestion", "explicit replacement failed");
    request = generate();
    pending.shift().fail(new Error("pi unavailable"));
    await request;
    assert(el("prompt").value === "suggestion" && root.textContent.includes("pi unavailable"), "failure lost draft");
    const olderRequest = generate();
    const newerRequest = generate();
    const older = pending.shift(), newer = pending.shift();
    newer.ok({prompt:"newest"});
    await newerRequest;
    older.ok({prompt:"stale"});
    await olderRequest;
    root.querySelector('[data-apply]').click();
    assert(el("prompt").value === "newest", "stale response used");
    request = generate();
    active = false;
    leave();
    active = true;
    await refresh();
    pending.shift().ok({prompt:"left page"});
    await request;
    assert(!root.textContent.includes("left page"), "navigation accepted stale draft");
    assert(calls.every(([path]) => path.endsWith("draft")), "generation wrote to catalog");
    delaySave = true;
    request = submit();
    const [url, body] = calls.at(-1);
    assert(url.endsWith("template") && body.fields.prompt === "newest" && body.fields.name === "Docs" &&
        body.fields.mode === "report" && !("enabled" in body.fields) && body.enabled === false &&
        body.scope.mode === "selected" && body.scope.repos.join() === "org/one,org/two", "wrong save");
    active = false;
    leave();
    active = true;
    await refresh();
    el("prompt").value = "edited after returning";
    pending.shift().ok({id:"created"});
    await request;
    assert(el("prompt")?.value === "edited after returning", "previous save discarded the resumed editor");
    const save = root.querySelector('[type="submit"]');
    assert(!save.disabled, "previous save left the editor disabled");
    request = submit(save);
    assert(calls.at(-1)[1].id === "created", "resaving would create a duplicate run");
    active = false;
    leave();
    pending.shift().fail(new Error("previous save failed"));
    await request;
    active = true;
    await refresh();
    assert(!root.textContent.includes("previous save failed") && !save.disabled, "stale failure on return");
    delaySave = false;
    await submit(save);
    assert(calls.at(-1)[1].fields.prompt === "edited after returning", "resumed editor did not save edits");
    root.querySelector('[data-id="scan"] [data-edit]').click();
    assert(el("scopeMode").value === "all" && el("enabled").checked &&
        root.querySelector('[data-repository][value="org/two"]').checked, "lost built-in scope");
    root.querySelector('[data-repository][value="org/one"]').click();
    await submit();
    const [builtInUrl, builtIn] = calls.at(-1);
    assert(builtInUrl.endsWith("template") && builtIn.id === "scan" && builtIn.enabled &&
        Object.keys(builtIn.fields).length === 0 && builtIn.scope.mode === "all" &&
        builtIn.scope.repos.join() === "org/one,org/two", "wrong built-in exceptions");
    document.querySelector("output").textContent = "passed";
})().catch(err => document.querySelector("output").textContent = String(err));
</script>
"""
    )
    result = subprocess.run(
        [
            browser,
            "--headless",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--disable-background-networking",
            "--dump-dom",
            f"--user-data-dir={tmp_path / 'profile'}",
            html.as_uri(),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    assert '<output id="result">passed</output>' in result.stdout, result.stdout[:4000]


def test_custom_jobs_counted_and_searchable_in_queue(tmp_path):
    import time

    from sadoc.jobqueue import Queue
    from sadoc.ui import StateReader

    db = tmp_path / "state.db"
    state = State(db)
    Queue(state.conn).sync(["a/one"], [], time.time(), custom={("a/one", "docs"): "report"})
    state.close()
    reader = StateReader(db, Config(), ActivityHub())
    queue = reader.queue_list(query="custom")
    assert [job["kind"] for job in queue["items"]] == ["custom"]
    assert queue["summary"]["by_kind"]["custom"] == 1
    assert reader.overview()["counts"]["queue_by_kind"]["custom"] == 1
