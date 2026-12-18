(() => {
  "use strict";

  const tokenPattern = new RegExp([
    /^(?<table>[ \t]*\[\[?[^\n\]]+\]\]?)/,
    /^(?<key>[ \t]*(?:"(?:\\.|[^"\\\n])*"|'[^'\n]*'|[\w-]+)(?:[ \t]*\.[ \t]*(?:"(?:\\.|[^"\\\n])*"|'[^'\n]*'|[\w-]+))*(?=[ \t]*=))/,
    /(?<comment>#[^\n]*)/,
    /(?<string>"""(?:\\[\s\S]|[^"\\]|"(?!""))*(?:"""|(?![\s\S]))|'''[\s\S]*?(?:'''|(?![\s\S]))|"(?:\\.|[^"\\\n])*"?|'[^'\n]*'?)/,
    /(?<literal>\b(?:true|false|inf|nan|\d[\w.+:-]*)\b)/,
  ].map((pattern) => pattern.source).join("|"), "gm");

  function escapeText(text) {
    return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function highlightedToml(text, errorLine, changes) {
    let markup = "";
    let offset = 0;
    for (const token of text.matchAll(tokenPattern)) {
      markup += escapeText(text.slice(offset, token.index));
      const kind = Object.keys(token.groups).find((key) => token.groups[key] !== undefined);
      markup += token[0].split("\n")
        .map((line) => `<span class="toml-${kind}">${escapeText(line)}</span>`).join("\n");
      offset = token.index + token[0].length;
    }
    markup += escapeText(text.slice(offset));
    const lines = markup.split("\n");
    for (const [start, end] of changes) {
      if (start === end) {
        const index = Math.min(start, lines.length - 1);
        const edge = start === lines.length ? "after" : "before";
        lines[index] = `<span class="toml-deleted-${edge}">${lines[index] || " "}</span>`;
      } else {
        for (let i = start; i < end; i++) {
          lines[i] = `<span class="toml-changed">${lines[i] || " "}</span>`;
        }
      }
    }
    if (errorLine > 0 && errorLine <= lines.length) {
      lines[errorLine - 1] = `<span class="toml-error">${lines[errorLine - 1] || " "}</span>`;
    }
    return lines.join("\n") + "\u200b";
  }

  function initConfigEditor(onUnauthorized) {
    const $ = (id) => document.getElementById(id);
    const editor = $("config-text");
    const highlight = $("config-highlight");
    const input = $("config-message");
    const conversation = $("config-messages");
    let chatBusy = true;
    let revision = null;
    let savedText = "";
    let changes = [];
    let lastProposalId = null;
    let preserveCrlf = false;
    let writable = false;
    let instance = null;
    let canRestart = false;
    let restartPending = false;
    let busy = false;

    function syncHighlightScroll() {
      highlight.style.transform = `translate(${-editor.scrollLeft}px, ${-editor.scrollTop}px)`;
    }

    function paint(diagnostic = null) {
      highlight.innerHTML = highlightedToml(editor.value, diagnostic?.line, changes);
      editor.setAttribute("aria-invalid", String(diagnostic !== null));
      syncHighlightScroll();
    }

    function syncControls() {
      const loaded = revision !== null;
      editor.disabled = !loaded || restartPending;
      input.disabled = !loaded || restartPending;
      input.readOnly = busy || chatBusy;
      $("config-chat-clear").disabled = busy || chatBusy || restartPending;
      $("config-save").disabled = busy || restartPending || !writable || editor.value === savedText;
      $("config-restart").disabled = busy || chatBusy || restartPending || !canRestart || editor.value !== savedText;
      $("config-send").disabled = busy || chatBusy || restartPending || !loaded || !input.value.trim();
      $("config-reload").disabled = busy || restartPending;
    }

    function status(id, message, error = false) {
      const output = $(id);
      output.textContent = message;
      output.dataset.error = String(error);
    }

    function showRestartPending() {
      $("config-help").textContent = "If you changed the dashboard address, reconnect at the new address.";
      status("config-status", "Restart requested. Waiting for current work to finish and Sadoc to reconnect.");
    }

    async function request(path, body) {
      const controller = new AbortController();
      const options = { cache: "no-store", signal: controller.signal };
      if (body !== undefined) {
        options.method = "POST";
        options.headers = { "Content-Type": "application/json", "X-Sadoc-Action": "config" };
        options.body = JSON.stringify(body);
      }
      // Conversation requests return snapshots while the model runs on the server.
      const timer = setTimeout(() => controller.abort(), 15_000);
      try {
        const response = await fetch(path, options);
        if (response.status === 401) onUnauthorized(response);
        const data = await response.json().catch((error) => {
          if (controller.signal.aborted) throw error;
          if (response.ok) throw new Error(`Unexpected response body (HTTP ${response.status}).`);
          return null;
        });
        if (!response.ok) {
          throw Object.assign(new Error(data?.error || `Request failed (HTTP ${response.status}).`), {
            status: response.status,
            location: data?.location,
          });
        }
        return data;
      } catch (error) {
        if (controller.signal.aborted) {
          throw new Error("The browser timed out after 15 seconds waiting for Sadoc to respond.");
        }
        throw error;
      } finally {
        clearTimeout(timer);
      }
    }

    function isRecord(value) {
      return value !== null && typeof value === "object" && !Array.isArray(value);
    }

    function showReference(reference) {
      const container = $("config-reference-sections");
      container.textContent = "";
      const sections = isRecord(reference) ? Object.entries(reference) : [];
      const available = sections.length > 0 && sections.every(([, settings]) =>
        isRecord(settings) && Object.values(settings).every((description) => typeof description === "string")
      );
      $("config-reference").classList.toggle("hidden", !available);
      if (!available) return;

      for (const [section, settings] of sections) {
        const group = document.createElement("details");
        const heading = document.createElement("summary");
        heading.textContent = section === "top level" ? "Top level" : `[${section}]`;
        const list = document.createElement("dl");
        for (const [key, description] of Object.entries(settings)) {
          const term = document.createElement("dt");
          term.textContent = key;
          const definition = document.createElement("dd");
          definition.textContent = description;
          list.append(term, definition);
        }
        group.append(heading, list);
        container.append(group);
      }
    }

    function displayFile(data) {
      showReference(data.reference);
      revision = data.revision;
      editor.value = data.text;
      changes = [];
      paint();
      savedText = editor.value;
      preserveCrlf = data.text.includes("\r\n") && !data.text.replace(/\r\n/g, "").includes("\n");
      writable = data.writable;
    }

    async function load(force = false) {
      if (busy) return;
      if (revision !== null && !force && !restartPending) return chat.refresh();
      if (editor.value !== savedText && !window.confirm("Discard your draft and reload from disk?")) return;
      busy = true;
      if (force) editor.readOnly = true;
      syncControls();
      if (!restartPending) status("config-status", "Loading configuration…");
      try {
        const data = await request("/api/config");
        if (typeof data?.text !== "string" || typeof data.revision !== "string" || typeof data.writable !== "boolean") {
          throw new Error("Unexpected configuration response.");
        }
        const wasWaiting = restartPending;
        const restarted = wasWaiting && instance !== data.instance;
        const fileChanged = revision !== data.revision;
        instance = data.instance;
        canRestart = data.can_restart === true;
        restartPending = data.restart_pending === true;
        if (!restartPending || revision === null) displayFile(data);
        if (restartPending) {
          showRestartPending();
          return;
        }
        $("config-help").textContent = canRestart ? "Save your changes, then restart to apply them."
          : "Restart the service with its launcher. In a terminal, press Ctrl+C and rerun your sadoc serve command.";
        if (restarted) {
          status("config-status", fileChanged ? "Sadoc restarted. The file changed since the restart request."
            : "Sadoc restarted and is back online.");
        } else if (wasWaiting) {
          status("config-status", "Sadoc is still running. No restart is pending. You can try again.");
        } else {
          status("config-status", writable ? "" : "The configuration file is read-only.");
        }
        await chat.refresh();
      } catch (error) {
        status("config-status", error.message, true);
      } finally {
        editor.readOnly = false;
        busy = false;
        syncControls();
      }
    }

    function showProposal(turn) {
      editor.value = turn.result.text;
      changes = turn.changes ?? [];
      paint();
      if (changes.length) {
        const lineHeight = parseFloat(window.getComputedStyle(editor).lineHeight);
        editor.scrollTop = Math.max(0, (changes[0][0] - 2) * lineHeight);
        editor.scrollLeft = 0;
        syncHighlightScroll();
        $("config-editor").scrollIntoView({block: "nearest"});
      }
      let note = writable ? "Proposal in editor. Review and save." : "Proposal in read-only configuration.";
      if (changes.some(([start, end]) => start === end)) note += " Dashed lines mark deletions.";
      status("config-status", note);
      syncControls();
    }

    function appendTurn(label, content, proposal) {
      const turn = document.createElement("article");
      turn.className = "config-turn";
      const heading = document.createElement("strong");
      heading.textContent = label;
      const message = document.createElement("p");
      message.textContent = content;
      turn.append(heading, message);
      if (proposal) {
        const details = document.createElement("details");
        const summary = document.createElement("summary");
        summary.textContent = "Proposal details";
        const preview = document.createElement("pre");
        preview.textContent = proposal.result.text;
        const apply = document.createElement("button");
        apply.className = "tool-btn";
        apply.type = "button";
        apply.textContent = "Apply to editor";
        apply.addEventListener("click", () => {
          if (editor.value === proposal.result.text.replace(/\r\n?/g, "\n")) {
            editor.focus();
            return;
          }
          if (busy || chatBusy || restartPending || editor.value !== proposal.draft.replace(/\r\n?/g, "\n")) {
            status("config-chat-status", "The draft has changed. Ask the agent to update its proposal.", true);
            return;
          }
          showProposal(proposal);
          status("config-chat-status", "");
          editor.focus();
        });
        details.append(summary, preview, apply);
        turn.append(details);
      }
      conversation.append(turn);
    }

    function draftText(draft) {
      return preserveCrlf ? draft.replace(/\n/g, "\r\n") : draft;
    }

    const chat = window.SadocChat.connect({
      request: (body, query) => {
        const params = new URLSearchParams(query).toString();
        return request("/api/config/conversation" + (params ? "?" + params : ""), body);
      },
      earlier: $("config-chat-earlier"),
      log: conversation,
      attached: () => true,
      controls: locked => { chatBusy = locked; syncControls(); },
      status: (text, error) => status("config-chat-status", text, error),
      render: turns => {
        conversation.replaceChildren();
        $("config-chat-clear").hidden = !turns.length;
        const latest = turns.at(-1);
        if (!restartPending && typeof latest?.result?.text === "string" && latest.id !== lastProposalId) {
          lastProposalId = latest.id;
          if (editor.value === latest.draft.replace(/\r\n?/g, "\n")) {
            showProposal(latest);
          } else if (editor.value !== latest.result.text.replace(/\r\n?/g, "\n")) {
            status("config-status", "This proposal is for a different draft. Ask the agent to update it.");
          }
        }
        for (const turn of turns) {
          appendTurn("You", turn.message);
          if (turn.error) appendTurn("Error", turn.error);
          if (turn.result) {
            appendTurn("Agent", turn.result.reply, typeof turn.result.text === "string" ? turn : null);
          }
        }
      },
    });

    async function ask(draft, message, repair) {
      if (await chat.refresh({text: draftText(draft), message, repair}) && !repair) input.value = "";
    }

    $("config-restart").addEventListener("click", async () => {
      if ($("config-restart").disabled) return;
      busy = true;
      restartPending = true;
      syncControls();
      status("config-status", "Requesting restart…");
      try {
        await request("/api/config/restart", {revision, instance});
        showRestartPending();
      } catch (error) {
        // A dropped connection can mean the service already stopped. The next refresh checks.
        restartPending = !error.status || error.status >= 500;
        status("config-status", restartPending ? "Restart response unavailable. Checking whether Sadoc restarted."
          : error.message, true);
      } finally {
        busy = false;
        syncControls();
      }
    });

    $("config-chat-clear").addEventListener("click", () => chat.refresh({clear: true}));
    window.SadocChat.keyboard(input, $("config-chat"), $("config-send"));

    $("config-editor").addEventListener("submit", async (event) => {
      event.preventDefault();
      if (busy || !writable || editor.value === savedText) return;
      const draft = editor.value;
      busy = true;
      syncControls();
      paint();
      status("config-status", "Saving…");
      try {
        const data = await request("/api/config/save", { text: draftText(draft), revision });
        if (typeof data?.revision !== "string") throw new Error("Unexpected save response.");
        revision = data.revision;
        savedText = draft;
        if (editor.value === draft) {
          changes = [];
          paint();
          status("config-status", "Saved to disk.");
        } else if (!changes.length) {
          status("config-status", "Saved. The editor contains further edits.");
        }
      } catch (error) {
        const location = error.location;
        const diagnostic = location ? `Line ${location.line} · ${error.message}` : error.message;
        status("config-status", diagnostic, true);
        if (error.status === 422) {
          if (editor.value === draft) paint(location ?? {});
          if (chatBusy) {
            status("config-status", diagnostic + " Automatic repair could not start. Save again when the conversation is ready.", true);
          } else {
            await ask(draft, "Propose a repair for the configuration that failed validation. " + error.message, true);
          }
        }
      } finally {
        busy = false;
        syncControls();
      }
    });

    $("config-chat").addEventListener("submit", async (event) => {
      event.preventDefault();
      const message = input.value.trim();
      if (busy || chatBusy || revision === null || !message) return;
      busy = true;
      syncControls();
      try {
        await ask(editor.value, message, false);
      } finally {
        busy = false;
        syncControls();
      }
    });

    editor.addEventListener("input", () => {
      if (changes.length || editor.getAttribute("aria-invalid") === "true") status("config-status", "");
      changes = [];
      paint();
      syncControls();
    });
    editor.addEventListener("scroll", syncHighlightScroll);
    input.addEventListener("input", syncControls);
    $("config-reload").addEventListener("click", () => load(true));
    return load;
  }

  window.SadocConfigEditor = { init: initConfigEditor };
})();
