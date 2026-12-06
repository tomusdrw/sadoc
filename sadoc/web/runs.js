/* Repository run settings. All template and model text is operator-controlled. */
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

  async function mount(root, repo, api, esc, active) {
    let policy;
    const post = (action, data) => api("/api/runs/" + action, {
      method: "POST", headers: {"Content-Type": "application/json", "X-Sadoc-Action": "config"},
      body: JSON.stringify(data),
    }, action === "draft" ? 195000 : 15000);
    const option = (value, label, selected) =>
      `<option value="${esc(value)}"${selected === value ? " selected" : ""}>${esc(label)}</option>`;
    const rows = new Map();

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
      root.textContent = "Loading run settings…";
      try {
        const data = await api("/api/runs?" + new URLSearchParams({repo}));
        if (!active()) return;
        policy = data.policy;
        rows.clear();
        root.innerHTML = `<div class="run-list-head"><h3 class="drawer-section-label">Scheduled runs</h3>
          <button type="button" class="tool-btn" data-new>New shared template</button></div>
          <div class="entry-stack">${data.runs.map(run => {
            rows.set(run.id, run);
            const inherited = run.defaults.enabled ? "on" : "off";
            const selected = String(run.overrides.enabled ?? "");
            return `<section class="entry-item" data-id="${esc(run.id)}">
              <div class="entry-item-head"><strong>${esc(run.name)}</strong>
                <label class="run-activation">Schedule
                  <select class="field-select" data-enabled aria-label="Schedule for ${esc(run.name)}">
                    ${option("", "Inherit (" + inherited + ")", selected)}
                    ${option("true", "On for this repository", selected)}
                    ${option("false", "Off for this repository", selected)}
                  </select>
                </label></div>
              ${run.builtin ? `<p class="cell-sub">${esc(explanations[run.id])}</p>` :
                `<p class="cell-sub">${run.mode === "pr" ? "Pull request when changes are needed" : "Report only"}</p>
                <div class="run-actions">
                  <button type="button" class="inline-action" data-edit="repo">Repository settings</button>
                  <button type="button" class="inline-action" data-edit="shared">Edit shared template</button>
                </div>${resultDetails(run.result)}`}
              <div role="status" class="config-status"></div>
            </section>`;
          }).join("")}</div>`;
        root.querySelector("[data-new]").onclick = () => edit(null, false);
        for (const section of root.querySelectorAll("[data-id]")) {
          const run = rows.get(section.dataset.id);
          const enabled = section.querySelector("[data-enabled]");
          enabled.onchange = async () => {
            enabled.disabled = true;
            const value = enabled.value === "" ? null : enabled.value === "true";
            try {
              await post("override", {repo, id: run.id, fields: {enabled: value}});
              if (value === null) delete run.overrides.enabled;
              else run.overrides.enabled = value;
              section.querySelector('[role="status"]').textContent = "Schedule saved.";
            } catch (error) {
              enabled.value = String(run.overrides.enabled ?? "");
              section.querySelector('[role="status"]').textContent = error.message;
            } finally { enabled.disabled = false; }
          };
          for (const button of section.querySelectorAll("[data-edit]")) {
            button.onclick = () => edit(run, button.dataset.edit === "repo");
          }
        }
      } catch (error) {
        if (active()) root.textContent = error.message;
      }
    }

    function edit(run, local) {
      const defaults = run?.defaults || {name: "", prompt: "", verification: "", mode: "report",
        allow_network: null, allow_containers: null};
      const values = local ? run : defaults;
      const title = local ? "Repository settings" : run ? "Edit shared template" : "New shared template";
      function field(key) {
        let control;
        const value = values[key];
        if (key === "prompt" || key === "verification") {
          control = `<textarea class="field-input" rows="${key === "prompt" ? 8 : 3}"
            name="${key}" id="run-${key}" maxlength="16000"${key === "prompt" ? " required" : ""}></textarea>`;
        } else {
          const choices = key === "mode" ? [["report", "Report only"], ["pr", "Pull request when changes are needed"]] :
            [["", "Use operator policy (" + (policy[key] ? "allowed" : "blocked") + ")"],
             ["false", "Block"], ["true", "Allow within operator policy"]];
          if (local && key !== "mode") choices.shift(); // Inheritance is controlled by the checkbox.
          control = `<select class="field-select" name="${key}" id="run-${key}">
            ${choices.map(([v, text]) => option(v, text, String(value ?? ""))).join("")}</select>`;
        }
        // A missing repository field inherits the shared value. The checkbox
        // allows a reset even when the current local and shared values match.
        return `<div class="run-field"><div class="run-field-head"><label for="run-${key}">${labels[key]}</label>
          ${local ? `<label class="cell-sub"><input type="checkbox" data-inherit="${key}" ${Object.hasOwn(run.overrides, key) ? "" : "checked"}> Use shared value</label>` : ""}
          </div>${control}</div>`;
      }

      root.innerHTML = `<form class="run-form"><h3>${esc(title)}</h3>
        ${local ? `<p class="cell-sub">${esc(run.name)} · ${esc(repo)}</p>` :
        `<label class="run-field">Template name<input class="field-input" name="name" maxlength="160" required></label>
         <p class="cell-sub">${run ? "Changes apply to repositories that inherit these values." : "After saving, switch the schedule on for each repository that should run this task."}</p>`}
        <div class="run-assist"><label class="run-field">Describe the task
          <textarea class="field-input" rows="2" name="description" maxlength="4000"></textarea></label>
          <button type="button" class="tool-btn" data-generate>Generate prompt</button>
          <p role="status" data-draft-status></p>
          <div data-suggestion hidden><pre class="code-block"></pre>
            <button type="button" class="tool-btn" data-apply>Replace prompt with suggestion</button></div>
        </div>
        ${Object.keys(labels).map(field).join("")}
        <div class="run-actions"><button type="submit" class="tool-btn tool-btn-ink">Save ${local ? "repository settings" : "template"}</button>
        <button type="button" class="tool-btn" data-cancel>Cancel</button></div>
        <p class="config-status" role="status" data-save-status></p>
      </form>`;
      const form = root.querySelector("form");
      const input = (key) => form.elements.namedItem(key);
      const inherit = (key) => form.querySelector(`[data-inherit="${key}"]`);
      if (!local) input("name").value = defaults.name;
      for (const key of Object.keys(labels)) {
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
      let generation = 0;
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
      updateAssistant();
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
      form.querySelector("[data-cancel]").onclick = list;
      form.onsubmit = async (event) => {
        event.preventDefault();
        const fields = {};
        if (!local) fields.name = input("name").value;
        for (const key of Object.keys(labels)) {
          let value = input(key).value;
          if (key === "allow_network" || key === "allow_containers") {
            value = value === "" ? null : value === "true";
          }
          if (local && inherit(key).checked) value = null;
          if (!local || value !== (run.overrides[key] ?? null)) fields[key] = value;
        }
        const save = form.querySelector('[type="submit"]');
        save.disabled = true;
        try {
          if (local) await post("override", {repo, id: run.id, fields});
          else await post("template", {id: run?.id ?? null, fields});
          if (active() && form.isConnected) await list();
        } catch (error) {
          form.querySelector("[data-save-status]").textContent = error.message;
          save.disabled = false;
        }
      };
    }
    await list();
  }
  window.SadocRuns = {mount};
})();
