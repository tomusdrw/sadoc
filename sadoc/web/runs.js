/* Scheduled runs, repository overrides, and conversational prompt drafting. All template and model text is operator-controlled. */
(() => {
  "use strict";

  const explanations = {
    scan: "Discover outdated dependencies on the scheduled scan.",
    update: "Apply dependency updates. A queued update can recheck its selected candidate even when scheduled scans are off.",
    monitor: "Follow up on existing pull requests independently of scans and updates.",
  };
  const publicationHelp = {
    report: "Summarizes findings in the run report without opening a pull request.",
    pr: "Opens a pull request when changes are needed.",
  };

  function scopeSummary(scope) {
    const names = scope.repos.join(", ");
    if (scope.mode === "all") return names ? "All in-scope repositories except " + names : "All in-scope repositories";
    return names || "No repositories selected";
  }

  function setupScope(form, scope, repos, esc) {
    const mode = form.elements.namedItem("scopeMode");
    const seg = form.querySelector("[data-scope-seg]");
    const search = form.elements.namedItem("repoSearch");
    const caption = form.querySelector("[data-repo-caption]");
    const count = form.querySelector("[data-repo-count]");
    const chips = form.querySelector("[data-repo-chips]");
    const list = form.querySelector("[data-repo-list]");
    // Keep saved targets visible even if they're outside the current inventory.
    const options = new Map([...scope.repos, ...repos].map(name => [name.toLowerCase(), name]));
    const names = [...options.values()].sort((a, b) => a.localeCompare(b));
    const selected = {all: new Set(), selected: new Set()};
    selected[scope.mode] = new Set(scope.repos.map(name => name.toLowerCase()));
    mode.value = scope.mode;

    function syncSegmented() {
      for (const button of seg.querySelectorAll("[data-scope-mode]")) {
        const isActive = button.dataset.scopeMode === mode.value;
        button.classList.toggle("active", isActive);
        button.setAttribute("aria-pressed", String(isActive));
      }
    }

    function updateSelection() {
      const current = selected[mode.value];
      const chosen = names.filter(name => current.has(name.toLowerCase()));
      count.textContent = chosen.length + (mode.value === "all" ? " excluded" : " selected");
      chips.innerHTML = chosen.map(name =>
        `<span class="run-chip">${esc(name)}<button type="button" class="run-chip-x" data-remove-repo="${esc(name)}" aria-label="${esc("Remove " + name)}">×</button></span>`
      ).join("");
    }

    function filter() {
      const needle = search.value.trim().toLowerCase();
      let matches = 0;
      for (const label of list.children) {
        label.hidden = !label.textContent.toLowerCase().includes(needle);
        if (!label.hidden) ++matches;
      }
      form.querySelector("[data-no-repos]").hidden = matches > 0;
    }

    function render() {
      syncSegmented();
      caption.textContent = mode.value === "all" ? "Target repositories · exclusions" : "Target repositories";
      form.querySelector("[data-all-help]").hidden = mode.value !== "all";
      list.innerHTML = names.map(name =>
        `<label class="run-repository"><input type="checkbox" data-repository value="${esc(name)}"
          ${selected[mode.value].has(name.toLowerCase()) ? "checked" : ""}><span>${esc(name)}</span></label>`
      ).join("");
      filter();
      updateSelection();
    }

    list.onchange = event => {
      const name = event.target.value.toLowerCase();
      if (event.target.checked) selected[mode.value].add(name);
      else selected[mode.value].delete(name);
      updateSelection();
    };
    chips.onclick = event => {
      const btn = event.target.closest("[data-remove-repo]");
      if (!btn) return;
      const target = btn.dataset.removeRepo.toLowerCase();
      selected[mode.value].delete(target);
      for (const checkbox of list.querySelectorAll("[data-repository]")) {
        if (checkbox.value.toLowerCase() === target) checkbox.checked = false;
      }
      updateSelection();
    };
    seg.onclick = event => {
      const btn = event.target.closest("[data-scope-mode]");
      if (!btn || btn.dataset.scopeMode === mode.value) return;
      mode.value = btn.dataset.scopeMode;
      render();
    };
    search.oninput = filter;
    search.onkeydown = event => {
      if (event.key === "Enter") event.preventDefault();
    };
    mode.onchange = render;
    render();
    return () => ({mode: mode.value, repos: names.filter(name => selected[mode.value].has(name.toLowerCase()))});
  }

  function init(root, repo, api, esc, active) {
    let policy;
    let repos;
    let revision = 0;
    let generation = 0;
    let pendingSave;
    let cancelChat = null;
    const post = (action, data) => api("/api/runs/" + action, {
      method: "POST", headers: {"Content-Type": "application/json", "X-Sadoc-Action": "config"},
      body: JSON.stringify(data),
    }, (action === "draft" || action === "chat") ? (10 * 60 + 15) * 1000 : 15000);
    const option = (value, label, selected) =>
      `<option value="${esc(value)}"${selected === value ? " selected" : ""}>${esc(label)}</option>`;

    function resultDetails(result) {
      if (!result) return "";
      const url = /^https?:\/\//i.test(result.pr_url || "") ? result.pr_url : "";
      return `<details class="run-result"><summary>Last run · ${esc(result.cycle)} · ${esc(result.status)}</summary>
        <p>${esc(result.detail)}</p>
        ${result.verification_status ? `<p>Verification · ${esc(result.verification_status)}</p>` : ""}
        ${result.verification_evidence ? `<pre class="code-block">${esc(result.verification_evidence)}</pre>` : ""}
        ${url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">Open pull request ↗</a>` : ""}
      </details>`;
    }

    async function list() {
      const seq = ++revision;
      if (!root.childElementCount) root.textContent = "Loading run settings…";
      try {
        const data = await api(repo ? "/api/runs?" + new URLSearchParams({repo}) : "/api/runs");
        if (!active() || seq !== revision) return;
        policy = data.policy;
        repos = data.repos;
        cancelChat = null;
        root.classList.remove("is-editing");
        root.innerHTML = `<div class="run-list-head"><h3>Scheduled runs</h3>
          ${repo ? '<button type="button" class="tool-btn" data-jump="runs">Manage runs</button>' :
            '<button type="button" class="tool-btn tool-btn-spruce" data-new>New run</button>'}</div>
          <div class="entry-stack">${data.runs.map(run => {
            const description = run.builtin ? explanations[run.id] :
              run.mode === "pr" ? "Pull request when changes are needed" : "Report only";
            return `<section class="entry-item" data-id="${esc(run.id)}">
              <div class="entry-item-head"><strong>${esc(run.name)}</strong>
                <span class="stamp ${run.enabled ? "stamp-ok" : "stamp-muted"}">${run.enabled ? "Enabled" : "Paused"}</span></div>
              <p class="cell-sub">${esc(description)}</p>
              ${repo ? resultDetails(run.result) : `<p class="run-targets">${esc(scopeSummary(run.scope))}</p>`}
              ${!repo || !run.builtin ? `<div class="run-actions">
                <button type="button" class="inline-action" data-edit aria-label="${esc((repo ? "Repository settings for " : "Edit ") + run.name)}">
                ${repo ? "Repository settings" : "Edit run"}</button></div>` : ""}
            </section>`;
          }).join("")}</div>`;
        if (!repo) root.querySelector("[data-new]").onclick = () => edit(null);
        const rows = new Map(data.runs.map(run => [run.id, run]));
        for (const button of root.querySelectorAll("[data-edit]")) {
          button.onclick = () => edit(rows.get(button.closest("[data-id]").dataset.id));
        }
      } catch (error) {
        if (active() && seq === revision) root.textContent = error.message;
      }
    }

    function edit(run) {
      ++revision;
      ++generation;
      let runId = run?.id ?? null;
      const local = Boolean(repo);
      const builtin = Boolean(run?.builtin);
      const defaults = (local ? run.defaults : run) || {name: "", prompt: "", verification: "", mode: "report",
        allow_network: null, allow_containers: null};
      const values = local ? run : defaults;
      const title = local ? "Repository settings" : builtin ? run.name : run ? "Edit run" : "New run";
      const keys = builtin ? [] : ["prompt", "verification", "mode", "allow_network", "allow_containers"];
      const fieldId = key => (local ? "repo-run-" : "run-") + key;
      const inheritToggle = key => local
        ? `<label class="run-inherit"><input type="checkbox" data-inherit="${key}" ${Object.hasOwn(run.overrides, key) ? "" : "checked"}> Use shared value</label>`
        : "";
      const policyChoices = key => {
        const choices = [
          ["", "Operator policy (" + (policy[key] ? "allowed" : "blocked") + ")"],
          ["false", "Block"],
          ["true", "Allow within operator policy"],
        ];
        if (local) choices.shift();
        return choices.map(([v, text]) => option(v, text, String(values[key] ?? ""))).join("");
      };

      const hasVerification = Boolean((values.verification || "").trim()) || (local && Object.hasOwn(run.overrides, "verification"));
      const hasCustomPerms = values.allow_network !== null || values.allow_containers !== null ||
        (local && (Object.hasOwn(run.overrides, "allow_network") || Object.hasOwn(run.overrides, "allow_containers")));
      const enabledChecked = (run?.enabled ?? true);

      root.classList.toggle("is-editing", !local && !builtin);

      const editorFormHtml = `<form class="run-sheet run-form${builtin ? " run-sheet-narrow" : ""}">
        <header class="run-sheet-head">
          <div class="run-sheet-head-left">
            <button type="button" class="run-back-btn" data-cancel>← Runs</button>
            <h3>${esc(title)}</h3>
          </div>
          ${local ? "" : `
            <label class="run-switch">
              <input type="checkbox" name="enabled"${enabledChecked ? " checked" : ""}>
              <span class="run-switch-label" data-enabled-label>${enabledChecked ? "Enabled" : "Paused"}</span>
              <span class="run-switch-track" aria-hidden="true"><span class="run-switch-thumb"></span></span>
            </label>`}
        </header>

        <div class="run-sheet-body">
          ${local ? `<p class="cell-sub run-context-note">${esc(run.name)} · <span class="mono">${esc(repo)}</span></p>` : ""}
          ${builtin ? `<p class="cell-sub run-context-note">${esc(explanations[run.id])}</p>` : ""}

          ${!local && !builtin ? `
            <div class="run-section run-section-first">
              <label class="run-eyebrow" for="run-name">Run name</label>
              <input class="run-name-input" id="run-name" name="name" maxlength="160" placeholder="e.g. Consolidate duplicate helpers" required>
            </div>` : ""}

          ${builtin ? "" : `
            <div class="run-section${local ? " run-section-first" : ""}">
              <div class="run-field-head">
                <label class="run-eyebrow" for="${fieldId("prompt")}">Task and expected outcome</label>
                ${inheritToggle("prompt")}
              </div>
              <textarea class="field-input run-textarea" rows="9" name="prompt" id="${fieldId("prompt")}" maxlength="16000"
                placeholder="Describe the task and expected outcome for the agent…" required></textarea>
            </div>

            <details class="run-disclosure" data-verification-disclosure${hasVerification ? " open" : ""}>
              <summary>
                <span class="run-disclosure-left">
                  <span class="run-chev" aria-hidden="true">▸</span>
                  <span class="run-eyebrow">Verification</span>
                </span>
                <span class="run-meta mono" data-verification-meta>${hasVerification ? "Configured" : "Optional"}</span>
              </summary>
              <div class="run-disclosure-body">
                ${local ? `<div class="run-field-head"><label class="cell-sub" for="${fieldId("verification")}">Verification instructions</label>${inheritToggle("verification")}</div>` : ""}
                <textarea class="field-input run-textarea" rows="3" name="verification" id="${fieldId("verification")}" maxlength="16000"
                  placeholder="Commands or checks the agent should run to verify changes…"></textarea>
              </div>
            </details>`}

          ${local ? "" : `
            <div class="run-section${builtin ? " run-section-first" : ""}" data-scope-section>
              <div class="run-field-head">
                <label class="run-eyebrow" for="run-repo-search" data-repo-caption>Target repositories</label>
                <span class="run-meta mono" data-repo-count></span>
              </div>
              <select class="sr-only" name="scopeMode" tabindex="-1" aria-hidden="true">
                <option value="selected">Selected repositories</option>
                <option value="all">All in-scope repositories</option>
              </select>
              <div class="run-seg" data-scope-seg role="group" aria-label="Repository scope">
                <button type="button" class="run-seg-btn" data-scope-mode="selected">Selected</button>
                <button type="button" class="run-seg-btn" data-scope-mode="all">All in-scope</button>
              </div>
              <p class="cell-sub" data-all-help hidden>Newly discovered in-scope repositories are included automatically.</p>
              <div class="run-chips" data-repo-chips></div>
              <input class="field-input" id="run-repo-search" name="repoSearch" type="search" placeholder="Filter repositories…">
              <div class="run-repositories" data-repo-list></div>
              <p class="cell-sub" data-no-repos>No matching repositories.</p>
            </div>`}

          ${builtin ? "" : `
            <div class="run-section">
              <div class="run-field-head">
                <span class="run-eyebrow">Publication</span>
                ${inheritToggle("mode")}
              </div>
              <select class="sr-only" name="mode" id="${fieldId("mode")}" tabindex="-1" aria-hidden="true">
                ${option("report", "Report only", String(values.mode ?? "report"))}
                ${option("pr", "Pull request when changes are needed", String(values.mode ?? "report"))}
              </select>
              <div class="run-seg" data-pub-seg role="group" aria-label="Publication">
                <button type="button" class="run-seg-btn" data-pub-mode="report">Report only</button>
                <button type="button" class="run-seg-btn" data-pub-mode="pr">Open PR</button>
              </div>
              <p class="cell-sub" data-pub-help></p>
            </div>

            <details class="run-disclosure" data-perms-disclosure${hasCustomPerms ? " open" : ""}>
              <summary>
                <span class="run-disclosure-left">
                  <span class="run-chev" aria-hidden="true">▸</span>
                  <span class="run-eyebrow">Permissions</span>
                </span>
                <span class="run-meta mono" data-perms-meta>Policy defaults</span>
              </summary>
              <div class="run-disclosure-body run-perm-grid">
                <div class="run-field">
                  <div class="run-field-head">
                    <label for="${fieldId("allow_network")}">Network access</label>
                    ${inheritToggle("allow_network")}
                  </div>
                  <select class="field-select" name="allow_network" id="${fieldId("allow_network")}">${policyChoices("allow_network")}</select>
                </div>
                <div class="run-field">
                  <div class="run-field-head">
                    <label for="${fieldId("allow_containers")}">Containers</label>
                    ${inheritToggle("allow_containers")}
                  </div>
                  <select class="field-select" name="allow_containers" id="${fieldId("allow_containers")}">${policyChoices("allow_containers")}</select>
                </div>
              </div>
            </details>`}
        </div>

        <footer class="run-sheet-foot">
          <p class="config-status" role="status" data-save-status></p>
          <div class="run-actions">
            <button type="button" class="tool-btn run-btn-ghost" data-cancel>Cancel</button>
            <button type="submit" class="tool-btn tool-btn-spruce">Save ${local ? "repository settings" : "run"}</button>
          </div>
        </footer>
      </form>`;

      const agentPanelHtml = builtin ? "" : `<section class="run-agent-panel" aria-labelledby="${fieldId("agent-title")}">
        <header class="run-agent-head">
          <h4 class="run-agent-title" id="${fieldId("agent-title")}">Prompt agent</h4>
          <button type="button" class="inline-action" data-chat-clear hidden>Clear</button>
        </header>
        <p class="config-help">Describe the task or ask for refinements. The agent sees your current draft. Keep credentials out of prompts.</p>
        <div class="run-messages" data-chat-messages role="log" aria-label="Conversation">
          <p class="run-messages-empty" data-chat-empty>Paste rough notes or describe what Sadoc should check or change. Iterate over multiple turns and apply the proposed prompt when ready.</p>
        </div>
        <form class="run-chat-form" data-chat-form>
          <label class="sr-only" for="${fieldId("chat-message")}">Message to the prompt agent</label>
          <textarea class="field-input run-chat-input" id="${fieldId("chat-message")}" name="message" rows="3" maxlength="4000"
            placeholder="Describe the task or ask to refine the prompt…"></textarea>
          <div class="run-chat-foot">
            <p class="config-status" role="status" data-chat-status></p>
            <button type="submit" class="tool-btn tool-btn-spruce" data-chat-send disabled>Send</button>
          </div>
        </form>
      </section>`;

      root.innerHTML = builtin
        ? editorFormHtml
        : `<div class="run-editor-layout">${editorFormHtml}${agentPanelHtml}</div>`;

      const form = root.querySelector("form.run-form");
      const input = key => form.elements.namedItem(key);
      const inherit = key => form.querySelector(`[data-inherit="${key}"]`);
      const getScope = local ? null : setupScope(form, run?.scope || {mode: "selected", repos: []}, repos, esc);

      if (!local) {
        const enabledInput = input("enabled");
        const enabledLabel = form.querySelector("[data-enabled-label]");
        enabledInput.onchange = () => {
          enabledLabel.textContent = enabledInput.checked ? "Enabled" : "Paused";
        };
      }
      if (!local && !builtin) input("name").value = defaults.name;

      // Sync publication segmented switch + permissions/verification metadata.
      function syncPublicationUI() {
        if (builtin) return;
        const select = input("mode");
        const seg = form.querySelector("[data-pub-seg]");
        for (const button of seg.querySelectorAll("[data-pub-mode]")) {
          const isActive = button.dataset.pubMode === select.value;
          button.classList.toggle("active", isActive);
          button.setAttribute("aria-pressed", String(isActive));
          button.disabled = select.disabled;
        }
        form.querySelector("[data-pub-help]").textContent = publicationHelp[select.value] || "";
      }

      function syncPermsMeta() {
        if (builtin) return;
        const meta = form.querySelector("[data-perms-meta]");
        if (local) {
          const overrides = ["allow_network", "allow_containers"].filter(k => !inherit(k).checked).length;
          meta.textContent = overrides ? `${overrides} override${overrides > 1 ? "s" : ""}` : "Shared defaults";
        } else {
          const custom = (input("allow_network").value ? 1 : 0) + (input("allow_containers").value ? 1 : 0);
          meta.textContent = custom ? `${custom} custom override${custom > 1 ? "s" : ""}` : "Policy defaults";
        }
      }

      function syncVerificationMeta() {
        if (builtin) return;
        const meta = form.querySelector("[data-verification-meta]");
        if (local && inherit("verification")?.checked) {
          meta.textContent = (defaults.verification || "").trim() ? "Shared" : "Optional";
        } else {
          meta.textContent = input("verification").value.trim() ? "Configured" : "Optional";
        }
      }

      if (!builtin) {
        form.querySelector("[data-pub-seg]").onclick = event => {
          const btn = event.target.closest("[data-pub-mode]");
          const select = input("mode");
          if (!btn || select.disabled || btn.dataset.pubMode === select.value) return;
          select.value = btn.dataset.pubMode;
          syncPublicationUI();
        };
        input("mode").onchange = syncPublicationUI;
        input("allow_network").onchange = syncPermsMeta;
        input("allow_containers").onchange = syncPermsMeta;
        input("verification").oninput = syncVerificationMeta;
      }

      const updateAssistant = builtin ? null : setupChatAssistant(root, form, input, inherit, local, syncVerificationMeta);
      cancelChat = updateAssistant;

      for (const key of keys) {
        const control = input(key);
        const sharedValue = defaults[key] ?? (local ? policy[key] : "");
        control.value = String(values[key] ?? sharedValue);
        const checkbox = inherit(key);
        if (!checkbox) continue;
        control.disabled = checkbox.checked;
        checkbox.onchange = () => {
          control.disabled = checkbox.checked;
          if (checkbox.checked) control.value = String(sharedValue);
          if (key === "mode") syncPublicationUI();
          if (key === "allow_network" || key === "allow_containers") syncPermsMeta();
          if (key === "verification") syncVerificationMeta();
          if (key === "prompt" || key === "verification") updateAssistant();
        };
      }
      syncPublicationUI();
      syncPermsMeta();
      syncVerificationMeta();
      if (updateAssistant) updateAssistant();

      for (const cancel of form.querySelectorAll("[data-cancel]")) {
        cancel.onclick = () => {
          root.replaceChildren();
          list();
        };
      }

      form.onsubmit = async event => {
        event.preventDefault();
        const seq = revision;
        const save = form.querySelector('[type="submit"]');
        if (pendingSave === save) return;
        const fields = {};
        if (!local && !builtin) fields.name = input("name").value;
        for (const key of keys) {
          let value = input(key).value;
          if (key === "allow_network" || key === "allow_containers") {
            value = value === "" ? null : value === "true";
          }
          if (local && inherit(key).checked) value = null;
          if (!local || value !== (run.overrides[key] ?? null)) fields[key] = value;
        }
        pendingSave = save;
        save.disabled = true;
        const saveStatus = form.querySelector("[data-save-status]");
        saveStatus.textContent = "Saving…";
        saveStatus.dataset.error = "false";
        try {
          // A retained editor must use the committed ID and overrides on its next save.
          if (local) {
            await post("override", {repo, id: runId, fields});
            Object.assign(run.overrides, fields);
          } else {
            const result = await post("template", {id: runId, fields, enabled: input("enabled").checked, scope: getScope()});
            runId = result.id;
          }
          if (!active() || !form.isConnected || seq !== revision) return;
          root.replaceChildren();
          await list();
        } catch (error) {
          if (active() && form.isConnected && seq === revision) {
            saveStatus.textContent = error.message;
            saveStatus.dataset.error = "true";
          }
        } finally {
          if (pendingSave === save) pendingSave = null;
          if (active() && form.isConnected) save.disabled = false;
        }
      };
    }

    function setupChatAssistant(container, form, input, inherit, local, syncVerificationMeta) {
      const chatForm = container.querySelector("[data-chat-form]");
      const chatInput = chatForm.elements.namedItem("message");
      const chatSend = chatForm.querySelector("[data-chat-send]");
      const chatStatus = chatForm.querySelector("[data-chat-status]");
      const messagesEl = container.querySelector("[data-chat-messages]");
      const emptyEl = container.querySelector("[data-chat-empty]");
      const clearBtn = container.querySelector("[data-chat-clear]");
      const promptEl = input("prompt");
      const verificationEl = input("verification");
      const verificationDisclosure = form.querySelector("[data-verification-disclosure]");
      const history = [];
      let busy = false;

      function setStatus(text, error = false, isBusy = false) {
        chatStatus.textContent = text;
        chatStatus.dataset.error = String(error);
        chatStatus.dataset.busy = String(isBusy);
      }

      function clearAppliedMarks() {
        for (const button of messagesEl.querySelectorAll("[data-apply]")) {
          button.textContent = "Apply to editor";
        }
      }

      function syncChatControls() {
        const locked = promptEl.disabled && verificationEl.disabled;
        chatInput.disabled = locked;
        chatInput.readOnly = busy;
        chatSend.disabled = busy || locked || !chatInput.value.trim();
        clearBtn.hidden = history.length === 0 || busy;
        for (const button of messagesEl.querySelectorAll("[data-apply]")) {
          button.disabled = busy;
        }
        if (locked && !busy) {
          setStatus("Clear “Use shared value” on Task and expected outcome or Verification to draft repository overrides.");
        } else if (!locked && !busy && chatStatus.textContent.startsWith("Clear “Use shared value”")) {
          setStatus("");
        }
      }

      function appendTurn(label, content, proposal = null) {
        emptyEl.hidden = true;
        // Collapse older proposal previews so the newest stays prominent.
        if (proposal) {
          for (const prev of messagesEl.querySelectorAll("details.run-proposal[open]")) {
            prev.open = false;
          }
        }
        const turn = document.createElement("article");
        turn.className = "config-turn run-turn";
        const heading = document.createElement("strong");
        heading.textContent = label;
        const message = document.createElement("p");
        message.textContent = content;
        turn.append(heading, message);

        if (proposal && (typeof proposal.prompt === "string" || typeof proposal.verification === "string")) {
          const hasPrompt = typeof proposal.prompt === "string";
          const hasVerification = typeof proposal.verification === "string";
          const details = document.createElement("details");
          details.className = "run-proposal";
          details.open = true;
          const summary = document.createElement("summary");
          summary.textContent = hasPrompt && hasVerification
            ? "Review proposed prompt & verification"
            : hasPrompt ? "Review proposed prompt" : "Review proposed verification";
          details.append(summary);

          if (hasPrompt) {
            if (hasVerification) {
              const sub = document.createElement("div");
              sub.className = "run-proposal-label mono";
              sub.textContent = "Task and expected outcome";
              details.append(sub);
            }
            const pre = document.createElement("pre");
            pre.textContent = proposal.prompt;
            details.append(pre);
          }

          if (hasVerification) {
            if (hasPrompt) {
              const sub = document.createElement("div");
              sub.className = "run-proposal-label mono";
              sub.textContent = "Verification";
              details.append(sub);
            }
            if (proposal.verification) {
              const pre = document.createElement("pre");
              pre.textContent = proposal.verification;
              details.append(pre);
            } else {
              const cleared = document.createElement("p");
              cleared.className = "cell-sub";
              cleared.textContent = "Clear verification instructions.";
              details.append(cleared);
            }
          }

          const apply = document.createElement("button");
          apply.className = "tool-btn tool-btn-spruce";
          apply.type = "button";
          apply.dataset.apply = "";
          apply.textContent = "Apply to editor";
          apply.onclick = () => {
            if (busy) return;
            const canApplyPrompt = hasPrompt && !promptEl.disabled;
            const canApplyVerification = hasVerification && !verificationEl.disabled;
            if (!canApplyPrompt && !canApplyVerification) {
              const target = hasPrompt && hasVerification
                ? "Task and expected outcome or Verification"
                : hasPrompt ? "Task and expected outcome" : "Verification";
              setStatus(`Clear “Use shared value” on ${target} before applying.`, true);
              return;
            }
            if (canApplyPrompt) promptEl.value = proposal.prompt;
            if (canApplyVerification) {
              verificationEl.value = proposal.verification;
              if (proposal.verification && verificationDisclosure) verificationDisclosure.open = true;
              syncVerificationMeta();
            }
            clearAppliedMarks();
            apply.textContent = "Applied ✓";
            const skippedPrompt = hasPrompt && !canApplyPrompt;
            const skippedVerification = hasVerification && !canApplyVerification;
            if (skippedVerification) {
              setStatus("Prompt applied. Clear “Use shared value” on Verification to apply verification too.");
            } else if (skippedPrompt) {
              setStatus("Verification applied. Clear “Use shared value” on Task and expected outcome to apply the prompt too.");
            } else {
              setStatus("Proposal applied to editor. Review before saving.");
            }
            (canApplyPrompt ? promptEl : verificationEl).focus();
          };
          details.append(apply);
          turn.append(details);
        }

        messagesEl.append(turn);
        messagesEl.scrollTop = messagesEl.scrollHeight;
      }

      clearBtn.onclick = () => {
        if (busy) return;
        history.length = 0;
        for (const node of [...messagesEl.querySelectorAll(".run-turn")]) node.remove();
        emptyEl.hidden = false;
        setStatus("");
        syncChatControls();
      };

      promptEl.addEventListener("input", clearAppliedMarks);
      verificationEl.addEventListener("input", clearAppliedMarks);

      chatInput.oninput = syncChatControls;
      chatInput.onkeydown = event => {
        if ((event.ctrlKey || event.metaKey) && event.key === "Enter" && !chatSend.disabled) {
          event.preventDefault();
          chatForm.requestSubmit();
        }
      };

      chatForm.onsubmit = async event => {
        event.preventDefault();
        const message = chatInput.value.trim();
        if (busy || (promptEl.disabled && verificationEl.disabled) || !message) return;
        const seq = ++generation;
        busy = true;
        syncChatControls();
        setStatus("The agent is responding…", false, true);
        const requestTurn = {role: "user", content: message};
        const draft = {
          name: !local ? (input("name")?.value || "") : "",
          prompt: promptEl.value,
          verification: verificationEl.value,
        };
        try {
          const data = await post("chat", {
            draft,
            messages: [...history.slice(-10), requestTurn],
          });
          if (!active() || !form.isConnected || seq !== generation) return;
          if (typeof data?.reply !== "string" || !data.reply.trim() ||
              (data.prompt !== null && data.prompt !== undefined && typeof data.prompt !== "string") ||
              (data.verification !== null && data.verification !== undefined && typeof data.verification !== "string")) {
            throw Error("Unexpected agent response.");
          }
          history.push(requestTurn, {role: "assistant", content: data.reply});
          if (history.length > 12) history.splice(0, history.length - 12);
          appendTurn("You", message);
          chatInput.value = "";
          const proposal = (typeof data.prompt === "string" || typeof data.verification === "string")
            ? {prompt: data.prompt ?? null, verification: data.verification ?? null}
            : null;
          appendTurn("Agent", data.reply, proposal);
          setStatus("");
        } catch (error) {
          if (active() && form.isConnected && seq === generation) {
            setStatus(error.message, true);
          }
        } finally {
          if (seq === generation) {
            busy = false;
            if (active() && form.isConnected) syncChatControls();
          }
        }
      };

      return () => {
        ++generation;
        busy = false;
        syncChatControls();
      };
    }

    return {
      refresh() {
        const save = root.querySelector('form.run-form [type="submit"]');
        if (!save) return list();
        save.disabled = pendingSave === save;
      },
      leave() {
        ++revision;
        ++generation;
        if (cancelChat) cancelChat();
        const chatStatus = root.querySelector("[data-chat-status]");
        if (chatStatus) chatStatus.textContent = "";
      },
    };
  }
  window.SadocRuns = {init};
})();
