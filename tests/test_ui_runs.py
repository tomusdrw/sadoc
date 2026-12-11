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


def test_run_chat_uses_isolated_pi_session_with_history_and_proposals(ui, tmp_path, monkeypatch):
    trace = tmp_path / "chat-request.json"
    response_file = tmp_path / "chat-response.txt"
    executable = tmp_path / "pi"
    executable.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
request = json.loads(sys.stdin.readline())
Path(os.environ["CHAT_TEST_TRACE"]).write_text(json.dumps({
    "args": sys.argv[1:], "files": os.listdir("."), "request": request,
    "has_token": "GH_TOKEN" in os.environ,
}))
text = Path(os.environ["CHAT_TEST_RESPONSE"]).read_text()
print(json.dumps({"type": "message_end", "message": {"role":"assistant", "stopReason":"stop",
    "content":[{"type":"text","text":text}]}}), flush=True)
print('{"type":"agent_settled"}', flush=True)
sys.stdin.read()
"""
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CHAT_TEST_TRACE", str(trace))
    monkeypatch.setenv("CHAT_TEST_RESPONSE", str(response_file))
    monkeypatch.setenv("GH_TOKEN", "test-token-secret")

    draft = {"name": "DRY check", "prompt": "Find duplicates.", "verification": ""}
    history = [
        {"role": "user", "content": "Help me refine this."},
        {"role": "assistant", "content": "Should it also run tests?"},
        {"role": "user", "content": "Yes, run pytest after refactoring."},
    ]
    for body, expected in (
        ({"draft": "bad", "messages": history}, 400),
        ({"draft": {"unknown": "x"}, "messages": history}, 400),
        ({"draft": draft, "messages": []}, 400),
        ({"draft": draft, "messages": [{"role": "assistant", "content": "hi"}]}, 400),
        ({"draft": {**draft, "prompt": "test-token-secret"}, "messages": history}, 422),
        ({"draft": draft, "messages": [{"role": "user", "content": "use test-token-secret"}]}, 422),
    ):
        assert call(ui, "/chat", body)[0] == expected
    assert not trace.exists()

    assert call(ui, "/chat", {"draft": draft, "messages": history}, auth=False)[0] == 401
    assert call(ui, "/chat", {"draft": draft, "messages": history}, header=False)[0] == 403

    response_file.write_text(
        "```json\n"
        + json.dumps(
            {
                "reply": "Added a verification step for pytest.",
                "prompt": "## Task\nDeduplicate shared helpers.\n\n## Expected outcome\nClean refactor.",
                "verification": "Run pytest and verify all tests pass.",
            }
        )
        + "\n```"
    )
    status, data = call(ui, "/chat", {"draft": draft, "messages": history})
    assert status == 200
    assert data == {
        "reply": "Added a verification step for pytest.",
        "prompt": "## Task\nDeduplicate shared helpers.\n\n## Expected outcome\nClean refactor.",
        "verification": "Run pytest and verify all tests pass.",
    }
    captured = json.loads(trace.read_text())
    assert captured["files"] == []
    assert captured["has_token"] is False
    assert {"--no-tools", "--no-mcp", "--no-skills", "--no-context-files"} <= set(captured["args"])
    assert "drafting-base" in captured["args"]
    raw_message = captured["request"]["message"]
    sent_payload = json.loads(raw_message.removeprefix("[SADOC_REPORT_ONLY]\n"))
    assert sent_payload["draft"] == draft
    assert sent_payload["conversation"] == history[:-1]
    assert sent_payload["request"] == history[-1]["content"]

    # Unchanged proposals and blank prompt strings are normalized to null.
    response_file.write_text(
        json.dumps(
            {"reply": "Looks good already.", "prompt": "Find duplicates.", "verification": ""}
        )
    )
    assert call(ui, "/chat", {"draft": draft, "messages": history}) == (
        200,
        {"reply": "Looks good already.", "prompt": None, "verification": None},
    )

    response_file.write_text(
        "```JSON\r\n"
        + json.dumps({"reply": "Just clarifying.", "prompt": "   ", "verification": None})
        + "\r\n```"
    )
    assert call(ui, "/chat", {"draft": draft, "messages": history}) == (
        200,
        {"reply": "Just clarifying.", "prompt": None, "verification": None},
    )

    # Unreadable model output fails with 502.
    response_file.write_text("not json at all")
    assert call(ui, "/chat", {"draft": draft, "messages": history})[0] == 502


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
        f'<main></main><output id="result">incomplete</output><script src="{js.with_name("chat.js").as_uri()}"></script>'
        f'<script src="{js.as_uri()}"></script>'
        + """
<script>
(async () => {
    const assert = (condition, message) => {if (!condition) throw Error(message)};
    delete URLSearchParams.prototype.size;
    const root = document.querySelector("main");
    const calls = [], pending = [];
    let turns = [];
    let delaySave = false;
    let active = true;
    const api = async (path, opts) => {
        function page() {
            const before = new URL(path, "http://localhost").searchParams.get("before");
            const rows = before ? turns.filter(turn => turn.id < Number(before)) : turns;
            return {turns: rows.slice(-1), has_earlier: rows.length > 1};
        }
        if (path.includes("/conversation") && !opts) return page();
        if (!opts) {
            assert(path === "/api/runs", "global editor requested a repository");
            return {
                runs: [{id:"scan", name:"Dependency scan", builtin:true, enabled:true,
                        scope:{mode:"all", repos:["org/two"]}}],
                repos: ["org/one", "org/two"], policy: {allow_network:true, allow_containers:false}
            };
        }
        calls.push([path, JSON.parse(opts.body)]);
        if (path.includes("/conversation?")) {
            const {message, clear} = JSON.parse(opts.body);
            if (clear) turns = [];
            else {
                const result = await new Promise((ok, fail) => pending.push({ok,fail}));
                turns.push({id: turns.length + 1, message, result});
            }
            return page();
        }
        if (delaySave) return await new Promise((ok, fail) => pending.push({ok,fail}));
        return {id: "saved"};
    };
    const {refresh, leave} = window.SadocRuns.init(root, null, api, String, () => active);
    await refresh();
    root.querySelector('[data-new]').click();
    assert(root.querySelector(".run-editor-layout") && root.querySelector(".run-agent-panel"),
           "missing two-column editor + prompt agent layout");
    await refresh();
    const form = root.querySelector("form.run-form");
    const chatForm = root.querySelector("[data-chat-form]");
    const el = (name) => form.elements.namedItem(name);
    const chatInput = chatForm.elements.namedItem("message");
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
    function sendChat(text) {
        chatInput.value = text;
        chatInput.dispatchEvent(new Event("input"));
        const newline = new KeyboardEvent("keydown", {key:"Enter", shiftKey:true, cancelable:true});
        assert(chatInput.dispatchEvent(newline), "Shift+Enter should insert a newline");
        return dispatch(chatForm, "onsubmit", () => {
            chatInput.dispatchEvent(new KeyboardEvent("keydown", {key:"Enter", cancelable:true}));
        });
    }
    function submit(button) {
        return dispatch(form, "onsubmit", () => button ? button.click() : form.requestSubmit());
    }
    el("name").value = "Docs";
    root.querySelector('[data-scope-mode="selected"]').click();
    root.querySelector('[data-repository][value="org/one"]').click();
    el("repoSearch").value = "two";
    el("repoSearch").dispatchEvent(new Event("input"));
    const enterEvent = new KeyboardEvent("keydown", {key: "Enter", cancelable: true});
    el("repoSearch").dispatchEvent(enterEvent);
    assert(enterEvent.defaultPrevented, "Enter in repo search did not prevent form submit");
    assert(root.querySelector('[data-repository][value="org/one"]').closest("label").hidden,
           "search did not filter the repository list");
    root.querySelector('[data-repository][value="org/two"]').click();
    assert(root.querySelectorAll("[data-remove-repo]").length === 2, "selected repo chips missing");
    el("enabled").checked = false;
    el("enabled").dispatchEvent(new Event("change"));
    await refresh();
    assert(el("name").value === "Docs", "background refresh discarded edits");

    // First conversational turn: proposes prompt + verification without overwriting editor.
    let request = sendChat("Check instructions and run tests");
    pending.shift().ok({reply: "Drafted a prompt and verification.", prompt: "generated", verification: "pytest"});
    await request;
    assert(el("prompt").value === "", "chat silently overwrote editor before apply");
    assert(calls.at(-1)[0].includes("/conversation?") && calls.at(-1)[1].draft.name === "Docs", "chat payload missing draft");
    const firstApply = root.querySelector("[data-apply]");
    firstApply.click();
    assert(firstApply.textContent === "Applied ✓", "applied mark missing");
    assert(el("prompt").value === "generated" && el("verification").value === "pytest", "apply failed");
    assert(root.querySelector("[data-verification-disclosure]").open, "verification disclosure did not open");

    // Second turn: sees manual edit + conversation history, preserves manual edit until applied.
    el("prompt").value = "edited by hand";
    el("prompt").dispatchEvent(new Event("input"));
    assert(firstApply.textContent === "Apply to editor", "manual edit did not clear applied mark");
    request = sendChat("Make it stricter");
    const [, secondChat] = calls.at(-1);
    assert(secondChat.draft.prompt === "edited by hand" && secondChat.after === 1,
           "follow-up turn missing history or latest draft");
    pending.shift().ok({reply: "Tightened wording.", prompt: "suggestion", verification: null});
    await request;
    assert(el("prompt").value === "edited by hand", "manual edits overwritten");
    const earlier = root.querySelector("[data-chat-earlier]");
    assert(!earlier.hidden && root.querySelectorAll("[data-apply]").length === 1, "initial page is unbounded");
    await dispatch(earlier, "onclick", () => earlier.click());
    assert(earlier.hidden, "oldest page offered another page");
    const applyButtons = root.querySelectorAll("[data-apply]");
    assert(applyButtons.length === 2, "missing second turn proposal");
    applyButtons[1].click();
    assert(el("prompt").value === "suggestion" && el("verification").value === "pytest",
           "explicit replacement failed or clobbered verification");

    // Chat error preserves draft and conversation.
    request = sendChat("One more tweak");
    pending.shift().fail(new Error("pi unavailable"));
    await request;
    assert(el("prompt").value === "suggestion" && root.textContent.includes("pi unavailable"),
           "failure lost draft");

    // A turn continues when the operator switches views.
    request = sendChat("Refine while navigating");
    active = false;
    leave();
    active = true;
    await refresh();
    assert(chatInput.readOnly, "a second turn could start while the first was pending");
    pending.shift().ok({reply: "left page", prompt: "left page", verification: null});
    await request;
    assert(root.textContent.includes("left page") && !chatInput.readOnly, "navigation lost the reply");
    assert(calls.every(([path]) => path.includes("/conversation?")), "chat wrote to catalog");

    const clear = root.querySelector('[data-chat-clear]');
    await dispatch(clear, "onclick", () => clear.click());
    assert(root.querySelectorAll(".run-turn").length === 0 && !root.querySelector("[data-chat-empty]").hidden,
           "clear did not reset conversation");

    // Save flow + mid-save navigation + resubmit with committed ID.
    delaySave = true;
    request = submit();
    const [url, body] = calls.at(-1);
    const draftId = new URL(calls[0][0], "http://localhost").searchParams.get("id");
    assert(/^[a-f0-9]{32}$/.test(draftId) && draftId === body.draft_id, "saving switched conversations");
    assert(url.endsWith("template") && body.fields.prompt === "suggestion" &&
        body.fields.verification === "pytest" && body.fields.name === "Docs" &&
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
    const save = form.querySelector('[type="submit"]');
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

    // Built-in run editor omits the prompt agent panel and preserves scope.
    root.querySelector('[data-id="scan"] [data-edit]').click();
    assert(!root.querySelector(".run-agent-panel"), "built-in run should not render prompt agent");
    const scanForm = root.querySelector("form.run-form");
    assert(scanForm.elements.namedItem("scopeMode").value === "all" && scanForm.elements.namedItem("enabled").checked &&
        root.querySelector('[data-repository][value="org/two"]').checked, "lost built-in scope");
    root.querySelector('[data-repository][value="org/one"]').click();
    await dispatch(scanForm, "onsubmit", () => scanForm.requestSubmit());
    const [builtInUrl, builtIn] = calls.at(-1);
    assert(builtInUrl.endsWith("template") && builtIn.id === "scan" && builtIn.enabled &&
        Object.keys(builtIn.fields).length === 0 && builtIn.scope.mode === "all" &&
        builtIn.scope.repos.join() === "org/one,org/two", "wrong built-in exceptions");

    // Repository-local override mode: shared lock, verification-only unlock + partial apply.
    const localRoot = document.createElement("section");
    document.body.append(localRoot);
    const localCalls = [];
    const localApi = async (path, opts) => {
        if (path.includes("conversation?") && !opts) return {turns: []};
        if (!opts) {
            return {
                runs: [{
                    id: "docs", name: "Docs", builtin: false, enabled: true,
                    prompt: "shared prompt", verification: "", mode: "report",
                    allow_network: null, allow_containers: null,
                    defaults: {prompt: "shared prompt", verification: "", mode: "report", allow_network: null, allow_containers: null},
                    overrides: {},
                }],
                policy: {allow_network: true, allow_containers: false},
            };
        }
        localCalls.push([path, JSON.parse(opts.body)]);
        if (path.includes("conversation?")) return {turns: [{id: 1, message: "Add pytest verification",
          result: {reply: "Suggested both.", prompt: "new prompt", verification: "pytest -q"}}]};
        return {id: "docs"};
    };
    const localUi = window.SadocRuns.init(localRoot, "org/one", localApi, String, () => true);
    await localUi.refresh();
    localRoot.querySelector('[data-edit]').click();
    await localUi.refresh();
    const localForm = localRoot.querySelector("form.run-form");
    const localChatForm = localRoot.querySelector("[data-chat-form]");
    const localChatInput = localChatForm.elements.namedItem("message");
    assert(localChatInput.disabled && localRoot.querySelector('[data-pub-mode="pr"]').disabled,
           "shared fields should start locked in repo override mode");
    const inheritVerification = localRoot.querySelector('[data-inherit="verification"]');
    inheritVerification.checked = false;
    inheritVerification.dispatchEvent(new Event("change"));
    assert(!localChatInput.disabled, "unlocking verification did not enable prompt agent");
    localChatInput.value = "Add pytest verification";
    localChatInput.dispatchEvent(new Event("input"));
    await dispatch(localChatForm, "onsubmit", () => localChatForm.requestSubmit());
    localRoot.querySelector("[data-apply]").click();
    assert(localForm.elements.namedItem("prompt").value === "shared prompt" &&
        localForm.elements.namedItem("verification").value === "pytest -q",
        "partial apply did not respect shared prompt lock");
    await dispatch(localForm, "onsubmit", () => localForm.requestSubmit());
    const [overrideUrl, overrideBody] = localCalls.at(-1);
    assert(overrideUrl.endsWith("override") && overrideBody.repo === "org/one" &&
        overrideBody.fields.verification === "pytest -q" && !("prompt" in overrideBody.fields),
        "wrong repository override payload");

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


def test_new_run_keeps_pending_conversation_when_saved(ui, monkeypatch):
    import threading
    import time
    from types import SimpleNamespace

    from sadoc.ui_config import RunEditor

    release = threading.Event()
    calls = []

    def respond(self, instructions, payload, **kwargs):
        calls.append(json.loads(payload))
        assert release.wait(5)
        return SimpleNamespace(stop_reason="stop", text='{"reply":"Ready","prompt":"Run tests"}')

    monkeypatch.setattr(RunEditor, "_run_pi", respond)
    draft_id = "1" * 32
    endpoint = "/conversation?id=" + draft_id
    other = "/conversation?id=" + "2" * 32
    body = {"message": "Draft the task", "draft": {}}
    assert call(ui, endpoint, auth=False)[0] == 401
    assert call(ui, endpoint, body, header=False)[0] == 403
    try:
        status, pending = call(ui, endpoint, body)
        assert status == 200
        turn = pending["turns"][0]
        assert turn["message"] == body["message"] and turn["error"] is turn["result"] is None
        assert call(ui, endpoint, body)[0] == 409
        assert call(ui, endpoint, {"clear": True, "after": turn["id"]})[0] == 409
        assert call(ui, other)[1]["turns"] == []
        assert call(ui, other, {**body, "message": "A separate draft"})[0] == 200
        template = {
            "draft_id": draft_id,
            "fields": {"name": "Docs", "prompt": "Check docs"},
            "enabled": False,
            "scope": {"mode": "all", "repos": []},
        }
        _, saved = call(ui, "/template", template)
        assert call(ui, "/template", template)[0] == 400
        assert call(ui, "/template", {**template, "draft_id": "scan"})[0] == 400
        assert saved["id"] == draft_id
        saved_path = "/conversation?id=" + saved["id"]
        assert call(ui, other)[1]["turns"][0]["message"] == "A separate draft"
        assert call(ui, saved_path + "&repo=a/one")[1]["turns"] == []
        assert call(ui, saved_path)[1] == pending
        assert call(ui, saved_path + "&known=" + pending["version"])[1] == {"unchanged": True}
    finally:
        release.set()

    def completed():
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            turns = call(ui, saved_path)[1]["turns"]
            if turns[-1]["result"]:
                return turns
            time.sleep(0.01)
        pytest.fail("No reply in the saved run's conversation")

    assert completed()[0]["result"]["prompt"] == "Run tests"
    assert call(ui, saved_path, {"clear": True})[0] == 409
    assert call(ui, saved_path, {**body, "message": "Next", "after": turn["id"]})[0] == 200
    latest = completed()[-1]["id"]
    assert calls[-1]["conversation"] == [
        {"role": "user", "content": "Draft the task"},
        {"role": "assistant", "content": "Ready"},
    ]
    assert call(ui, saved_path, {"clear": True, "after": latest}) == (200, {"turns": []})
    assert call(ui, saved_path)[1]["turns"] == []


def test_new_run_tabs_have_independent_conversations_after_reload(ui):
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
        pytest.skip("Chromium is required for the new-run tab isolation test")
    with TemporaryDirectory(prefix="sd-runs-", dir=_short_temp_base()) as profile:
        proc, page = _launch_chromium_page(browser, Path(profile))
        try:
            page.navigate(ui)
            page.evaluate(
                'fetch("/api/auth", {method:"POST", headers:{"Content-Type":"application/json"},'
                'body:JSON.stringify({token:"test-runs"})})'
            )
            page.navigate(ui)

            def open_new(tab):
                doc = f"{tab}.document"
                page.wait_for(
                    f'{doc}.querySelector("#last-sync")?.textContent.startsWith("Synced")'
                )
                page.evaluate(f"""{doc}.querySelector('.index-tab[data-view="runs"]').click()""")
                page.wait_for(f'Boolean({doc}.querySelector("[data-new]"))')
                page.evaluate(f'{doc}.querySelector("[data-new]").click()')
                return page.wait_for(f"{tab}.history.state?.sadocRunDraft")

            first = open_new("window")
            page._send_cmd(
                "Runtime.evaluate",
                {
                    "expression": "window.other = window.open(location.href); void 0",
                    "userGesture": True,
                },
            )
            assert open_new("window.other") != first
            page.reload()
            assert open_new("window") == first
            assert page.exceptions == []
        finally:
            _close_chromium(proc, page)
