(() => {
  "use strict";

  function initConfigEditor(onUnauthorized) {
    const $ = (id) => document.getElementById(id);
    const editor = $("config-text");
    const input = $("config-message");
    const conversation = $("config-messages");
    const history = [];
    let revision = null;
    let savedText = "";
    let preserveCrlf = false;
    let writable = false;
    let busy = false;

    function syncControls() {
      const loaded = revision !== null;
      editor.disabled = !loaded;
      input.disabled = !loaded;
      $("config-save").disabled = busy || !writable || editor.value === savedText;
      $("config-send").disabled = busy || !loaded || !input.value.trim();
      $("config-reload").disabled = busy;
    }

    function status(id, message, error = false) {
      const output = $(id);
      output.textContent = message;
      output.dataset.error = String(error);
    }

    async function request(path, body) {
      const options = { cache: "no-store" };
      if (body !== undefined) {
        options.method = "POST";
        options.headers = { "Content-Type": "application/json", "X-Sadoc-Action": "config" };
        options.body = JSON.stringify(body);
      }
      const response = await fetch(path, options);
      if (response.status === 401) onUnauthorized();
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw Object.assign(new Error(data.error || `Request failed (HTTP ${response.status}).`), {
          status: response.status,
        });
      }
      return data;
    }

    async function load(force = false) {
      if (busy || (revision !== null && !force)) return;
      if (editor.value !== savedText && !window.confirm("Discard your draft and reload from disk?")) return;
      busy = true;
      if (force) editor.readOnly = true;
      syncControls();
      status("config-status", "Loading configuration…");
      try {
        const data = await request("/api/config");
        revision = data.revision;
        editor.value = data.text;
        savedText = editor.value;
        preserveCrlf = data.text.includes("\r\n") && !data.text.replace(/\r\n/g, "").includes("\n");
        writable = data.writable;
        status("config-status", writable ? "" : "The configuration file is read-only.");
      } catch (error) {
        status("config-status", error.message, true);
      } finally {
        editor.readOnly = false;
        busy = false;
        syncControls();
      }
    }

    function appendTurn(label, content, proposal, draft) {
      const turn = document.createElement("article");
      turn.className = "config-turn";
      const heading = document.createElement("strong");
      heading.textContent = label;
      const message = document.createElement("p");
      message.textContent = content;
      turn.append(heading, message);
      if (typeof proposal === "string") {
        const details = document.createElement("details");
        const summary = document.createElement("summary");
        summary.textContent = "Review proposed TOML";
        const preview = document.createElement("pre");
        preview.textContent = proposal;
        const apply = document.createElement("button");
        apply.className = "tool-btn";
        apply.type = "button";
        apply.textContent = "Apply to editor";
        apply.addEventListener("click", () => {
          if (busy || editor.value !== draft) {
            status("config-chat-status", "The draft has changed. Ask the agent to update its proposal.", true);
            return;
          }
          editor.value = proposal;
          status("config-status", "Proposal in editor. Review it before saving.");
          status("config-chat-status", "");
          syncControls();
          editor.focus();
        });
        details.append(summary, preview, apply);
        turn.append(details);
      }
      conversation.append(turn);
      conversation.scrollTop = conversation.scrollHeight;
    }

    function draftText(draft) {
      return preserveCrlf ? draft.replace(/\n/g, "\r\n") : draft;
    }

    async function ask(draft, message, repair) {
      const requestTurn = {
        role: "user",
        content: repair ? "Propose a repair for the configuration that failed validation." : message,
      };
      status("config-chat-status", repair ? "The agent is preparing a repair…" : "The agent is responding…");
      try {
        const data = await request("/api/config/chat", {
          text: draftText(draft),
          messages: [...history.slice(-10), requestTurn],
          repair,
        });
        history.push(requestTurn, { role: "assistant", content: data.reply });
        if (history.length > 12) history.splice(0, history.length - 12);
        appendTurn("Agent", data.reply, data.text, draft);
        status("config-chat-status", "");
      } catch (error) {
        appendTurn("Agent", error.message);
        status("config-chat-status", "You can try again.", true);
      }
    }

    $("config-editor").addEventListener("submit", async (event) => {
      event.preventDefault();
      if (busy || !writable || editor.value === savedText) return;
      const draft = editor.value;
      busy = true;
      syncControls();
      status("config-status", "Saving…");
      try {
        const data = await request("/api/config/save", { text: draftText(draft), revision });
        revision = data.revision;
        savedText = draft;
        status("config-status", "Saved to disk.");
      } catch (error) {
        status("config-status", error.message, true);
        if (error.status === 422) {
          appendTurn("Validation", error.message);
          await ask(draft, "", true);
        }
      } finally {
        busy = false;
        syncControls();
      }
    });

    $("config-chat").addEventListener("submit", async (event) => {
      event.preventDefault();
      const message = input.value.trim();
      if (busy || revision === null || !message) return;
      busy = true;
      input.value = "";
      appendTurn("You", message);
      syncControls();
      try {
        await ask(editor.value, message, false);
      } finally {
        busy = false;
        syncControls();
      }
    });

    editor.addEventListener("input", syncControls);
    input.addEventListener("input", syncControls);
    $("config-reload").addEventListener("click", () => load(true));
    return load;
  }

  window.SadocConfigEditor = { init: initConfigEditor };
})();
