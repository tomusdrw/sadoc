/* Scheduled runs and repository overrides. All template and model text is operator-controlled. */
(() => {
  "use strict";

  const explanations = {
    scan: "Discover outdated dependencies on the scheduled scan.",
    update: "Apply dependency updates. A queued update can recheck its selected candidate even when scheduled scans are off.",
    monitor: "Follow up on existing pull requests independently of scans and updates.",
  };
  const labels = {
    prompt: "Task and expected outcome", verification: "Verification (optional)",
    mode: "Publication", allow_network: "Network access", allow_containers: "Containers",
  };

  function scopeSummary(scope) {
    const names = scope.repos.join(", ");
    if (scope.mode === "all") return names ? "All in-scope repositories except " + names : "All in-scope repositories";
    return names || "No repositories selected";
  }

  function setupScope(form, scope, repos, esc) {
    const mode = form.elements.namedItem("scopeMode");
    const search = form.elements.namedItem("repoSearch");
    const caption = form.querySelector("[data-repo-caption]");
    const count = form.querySelector("[data-repo-count]");
    const list = form.querySelector("[data-repo-list]");
    // Keep saved targets visible even if they're outside the current inventory.
    const options = new Map([...scope.repos, ...repos].map(name => [name.toLowerCase(), name]));
    const names = [...options.values()].sort((a, b) => a.localeCompare(b));
    const selected = {all: new Set(), selected: new Set()};
    selected[scope.mode] = new Set(scope.repos.map(name => name.toLowerCase()));
    mode.value = scope.mode;
    function updateCount() {
      const n = selected[mode.value].size;
      count.textContent = n + (mode.value === "all" ? " excluded" : " selected");
    }
    function render() {
      caption.textContent = mode.value === "all" ? "Exclude repositories" : "Include repositories";
      form.querySelector("[data-all-help]").hidden = mode.value !== "all";
      list.innerHTML = names.map(name =>
        `<label class="run-repository"><input type="checkbox" data-repository value="${esc(name)}"
          ${selected[mode.value].has(name.toLowerCase()) ? "checked" : ""}> ${esc(name)}</label>`
      ).join("");
      filter();
      updateCount();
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
    list.onchange = event => {
      const name = event.target.value.toLowerCase();
      if (event.target.checked) selected[mode.value].add(name);
      else selected[mode.value].delete(name);
      updateCount();
    };
    search.oninput = filter;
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
    const post = (action, data) => api("/api/runs/" + action, {
      method: "POST", headers: {"Content-Type": "application/json", "X-Sadoc-Action": "config"},
      body: JSON.stringify(data),
    }, action === "draft" ? (10 * 60 + 15) * 1000 : 15000);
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
        root.innerHTML = `<div class="run-list-head"><h3>Scheduled runs</h3>
          ${repo ? '<button type="button" class="tool-btn" data-jump="runs">Manage runs</button>' :
            '<button type="button" class="tool-btn tool-btn-ink" data-new>New run</button>'}</div>
          <div class="entry-stack">${data.runs.map(run => {
            const description = run.builtin ? explanations[run.id] :
              run.mode === "pr" ? "Pull request when changes are needed" : "Report only";
            return `<section class="entry-item" data-id="${esc(run.id)}">
              <div class="entry-item-head"><strong>${esc(run.name)}</strong>
                <span class="mono">${run.enabled ? "Enabled" : "Off"}</span></div>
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
      let runId = run?.id ?? null;
      const local = Boolean(repo);
      const defaults = (local ? run.defaults : run) || {name: "", prompt: "", verification: "", mode: "report",
        allow_network: null, allow_containers: null};
      const values = local ? run : defaults;
      const title = local ? "Repository settings" : run?.builtin ? run.name : run ? "Edit run" : "New run";
      const keys = run?.builtin ? [] : Object.keys(labels);
      const fieldId = key => (local ? "repo-run-" : "run-") + key;
      function field(key) {
        let control;
        const value = values[key];
        if (key === "prompt" || key === "verification") {
          control = `<textarea class="field-input" rows="${key === "prompt" ? 8 : 3}"
            name="${key}" id="${fieldId(key)}" maxlength="16000"${key === "prompt" ? " required" : ""}></textarea>`;
        } else {
          const choices = key === "mode" ? [["report", "Report only"], ["pr", "Pull request when changes are needed"]] :
            [["", "Use operator policy (" + (policy[key] ? "allowed" : "blocked") + ")"],
             ["false", "Block"], ["true", "Allow within operator policy"]];
          if (local && key !== "mode") choices.shift(); // Inheritance is controlled by the checkbox.
          control = `<select class="field-select" name="${key}" id="${fieldId(key)}">
            ${choices.map(([v, text]) => option(v, text, String(value ?? ""))).join("")}</select>`;
        }
        // A missing repository field inherits the shared value. The checkbox
        // allows a reset even when the current local and shared values match.
        return `<div class="run-field"><div class="run-field-head"><label for="${fieldId(key)}">${labels[key]}</label>
          ${local ? `<label class="cell-sub"><input type="checkbox" data-inherit="${key}" ${Object.hasOwn(run.overrides, key) ? "" : "checked"}> Use shared value</label>` : ""}
          </div>${control}</div>`;
      }

      root.innerHTML = `<form class="run-form"><h3>${esc(title)}</h3>
        ${local ? `<p class="cell-sub">${esc(run.name)} · ${esc(repo)}</p>` : `
          ${run?.builtin ? `<p class="cell-sub">${esc(explanations[run.id])}</p>` :
            '<label class="run-field">Run name<input class="field-input" name="name" maxlength="160" required></label>'}
          <fieldset class="run-scope"><legend>Schedule</legend>
            <label><input type="checkbox" name="enabled" ${(run?.enabled ?? true) ? "checked" : ""}> Enabled</label>
            <label class="run-field">Repository scope<select class="field-select" name="scopeMode">
              <option value="selected">Selected repositories</option><option value="all">All in-scope repositories</option>
            </select></label>
            <p class="cell-sub" data-all-help hidden>Newly discovered in-scope repositories are included automatically.</p>
            <div class="run-field"><div class="run-field-head"><label for="run-repo-search" data-repo-caption></label>
              <span class="cell-sub" data-repo-count></span></div>
              <input class="field-input" id="run-repo-search" name="repoSearch" type="search" placeholder="Find a repository">
              <div class="run-repositories" data-repo-list></div><p class="cell-sub" data-no-repos>No matching repositories.</p>
            </div>
          </fieldset>`}
        ${run?.builtin ? "" : `
        <div class="run-assist"><label class="run-field">Describe the task
          <textarea class="field-input" rows="2" name="description" maxlength="4000"></textarea></label>
          <button type="button" class="tool-btn" data-generate>Generate prompt</button>
          <p role="status" data-draft-status></p>
          <div data-suggestion hidden><pre class="code-block"></pre>
            <button type="button" class="tool-btn" data-apply>Replace prompt with suggestion</button></div>
        </div>
        ${keys.map(field).join("")}`}
        <div class="run-actions"><button type="submit" class="tool-btn tool-btn-ink">Save ${local ? "repository settings" : "run"}</button>
        <button type="button" class="tool-btn" data-cancel>Cancel</button></div>
        <p class="config-status" role="status" data-save-status></p>
      </form>`;
      const form = root.querySelector("form");
      const input = (key) => form.elements.namedItem(key);
      const inherit = (key) => form.querySelector(`[data-inherit="${key}"]`);
      const getScope = local ? null : setupScope(form, run?.scope || {mode: "selected", repos: []}, repos, esc);
      if (!local && !run?.builtin) input("name").value = defaults.name;
      const updateAssistant = run?.builtin ? null : setupAssistant(form, input);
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
          if (key === "prompt") updateAssistant();
        };
      }
      if (updateAssistant) updateAssistant();
      form.querySelector("[data-cancel]").onclick = () => {
        root.replaceChildren();
        list();
      };
      form.onsubmit = async (event) => {
        event.preventDefault();
        const seq = revision;
        const save = form.querySelector('[type="submit"]');
        if (pendingSave === save) return;
        const fields = {};
        if (!local && !run?.builtin) fields.name = input("name").value;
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
          if (active() && form.isConnected && seq === revision) form.querySelector("[data-save-status]").textContent = error.message;
        } finally {
          if (pendingSave === save) pendingSave = null;
          if (active() && form.isConnected) save.disabled = false;
        }
      };
    }

    function setupAssistant(form, input) {
      let promptRevision = 0;
      const prompt = input("prompt");
      const suggest = form.querySelector("[data-suggestion]");
      const draftStatus = form.querySelector("[data-draft-status]");
      const generate = form.querySelector("[data-generate]");
      const updateAssistant = () => {
        ++generation;
        generate.disabled = prompt.disabled;
        suggest.hidden = true;
        draftStatus.textContent = prompt.disabled ? "Clear “Use shared value” to draft a repository prompt." : "";
      };
      prompt.oninput = () => { ++promptRevision; };
      generate.onclick = async () => {
        const description = input("description").value.trim();
        const seq = ++generation;
        suggest.hidden = true;
        if (!description) { draftStatus.textContent = "Describe the task first."; return; }
        const original = prompt.value;
        const revision = promptRevision;
        draftStatus.textContent = "Generating prompt…";
        try {
          const draft = await post("draft", {description});
          if (!active() || !form.isConnected || seq !== generation) return;
          if (typeof draft.prompt !== "string" || !draft.prompt.trim()) throw Error("The model returned an empty prompt.");
          if (!original && !prompt.value && revision === promptRevision) {
            prompt.value = draft.prompt;
            draftStatus.textContent = "Draft ready to edit.";
          } else {
            suggest.querySelector("pre").textContent = draft.prompt;
            suggest.hidden = false;
            draftStatus.textContent = "Review the suggested prompt.";
            suggest.querySelector("[data-apply]").onclick = () => {
              prompt.value = draft.prompt;
              ++promptRevision;
              suggest.hidden = true;
              draftStatus.textContent = "Draft ready to edit.";
            };
          }
        } catch (error) {
          if (active() && form.isConnected && seq === generation) draftStatus.textContent = error.message;
        }
      };
      return updateAssistant;
    }

    return {
      refresh() {
        const save = root.querySelector('form [type="submit"]');
        if (!save) return list();
        save.disabled = pendingSave === save;
      },
      leave() {
        ++revision;
        ++generation;
        const draftStatus = root.querySelector("[data-draft-status]");
        if (draftStatus) draftStatus.textContent = "";
      },
    };
  }
  window.SadocRuns = {init};
})();
