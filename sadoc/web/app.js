(() => {
  "use strict";

  function loadChartDays() {
    const raw = Number(localStorage.getItem("sadoc-chart-days"));
    return [1, 7, 14, 30, 90].includes(raw) ? raw : 14;
  }

  function loadCollapsedCharts() {
    try {
      const parsed = JSON.parse(localStorage.getItem("sadoc-charts-collapsed") || "[]");
      return new Set(Array.isArray(parsed) ? parsed : []);
    } catch {
      return new Set();
    }
  }

  function loadWireReasoning() {
    return localStorage.getItem("sadoc-wire-reasoning") !== "off";
  }

  function loadWireMode() {
    const raw = localStorage.getItem("sadoc-wire-mode");
    return ["split", "pi", "logs"].includes(raw) ? raw : "split";
  }

  const liveMode = document.documentElement.dataset.liveMode;
  const livePreviews = liveMode === "unsafe" || liveMode === "token";
  const jobActions = document.documentElement.dataset.jobActions === "enabled";
  const METRICS_POLL_TTL_MS = 30000;

  const state = {
    view: "overview",
    overview: null,
    metrics: null,
    metricsFetchedAt: 0,
    chartDays: loadChartDays(),
    collapsedCharts: loadCollapsedCharts(),
    pendingChartsRender: false,
    queue: null,
    prs: null,
    repos: null,
    events: null,
    attempts: null,
    notifications: null,
    logs: [],
    lastLogSeq: 0,
    autoscroll: true,
    pi: null,
    showReasoning: loadWireReasoning(),
    wireMode: loadWireMode(),
    toggledPiItems: new Set(),
    piResyncing: false,
    piResyncPending: false,
    sseReconnecting: false,
    attemptPiStreams: new Map(),
    toggledAttemptPiItems: new Set(),
    drawerExpandedAttemptPi: new Set(),
    filters: {
      queueStatus: "all",
      queueKind: "all",
      queueSearch: "",
      prState: "open",
      prSearch: "",
      repoScope: "in",
      repoSort: "outdated",
      repoSearch: "",
      activityTab: "console",
      logLevel: "all",
      attemptStatus: "all",
      activitySearch: "",
    },
    expandedAttempts: new Set(),
    drawer: null,
    eventSource: null,
    authRequired: false,
    refreshTimer: null,
    lastSyncAt: null,
  };

  const $ = (id) => document.getElementById(id);
  let runsView;
  const loadConfig = window.SadocConfigEditor.init(handleUnauthorized);

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // Agent notes are Markdown written by the model. markdown.js escapes all of
  // it and emits only its own tags; without it, fall back to plain text.
  function proseBox(text) {
    const md = window.SadocMarkdown;
    return md
      ? `<div class="prose-box md">${md.render(text)}</div>`
      : `<div class="prose-box">${esc(text)}</div>`;
  }

  function safeUrl(url) {
    if (typeof url !== "string") return "";
    return /^https?:\/\//i.test(url) ? url : "";
  }

  function fmtDuration(sec) {
    if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return "—";
    const s = Math.max(0, Math.round(Number(sec)));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    const r = s % 60;
    if (m < 60) return r ? `${m}m ${r}s` : `${m}m`;
    const h = Math.floor(m / 60);
    const rm = m % 60;
    if (h < 24) return rm ? `${h}h ${rm}m` : `${h}h`;
    const d = Math.floor(h / 24);
    const rh = h % 24;
    return rh ? `${d}d ${rh}h` : `${d}d`;
  }

  function fmtRelative(epochSec) {
    if (!epochSec) return "—";
    const diff = epochSec - Date.now() / 1000;
    const abs = Math.abs(diff);
    if (abs < 45) return diff >= 0 ? "now" : "just now";
    const span = fmtDuration(abs);
    return diff >= 0 ? `in ${span}` : `${span} ago`;
  }

  function fmtClock(epochSec) {
    if (!epochSec) return "—";
    const d = new Date(epochSec * 1000);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  }

  function fmtDateTime(epochSec) {
    if (!epochSec) return "—";
    const d = new Date(epochSec * 1000);
    return d.toLocaleString([], {
      month: "short",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  }

  function stamp(text, tone = "muted") {
    return `<span class="stamp stamp-${tone}">${esc(text)}</span>`;
  }

  function tierStamp(tier) {
    const t = String(tier || "?").toUpperCase();
    const map = {
      A: ["Tier A", "ok"],
      B: ["Tier B · Major", "warn"],
      C: ["Tier C · Security", "danger"],
      D: ["Tier D · Doctor", "violet"],
    };
    const [label, tone] = map[t] || [`Tier ${t}`, "muted"];
    return stamp(label, tone);
  }

  function kindStamp(kind, priorityLabel) {
    if (kind === "custom") return stamp("custom", "violet");
    if (kind === "monitor") return stamp("monitor", "info");
    if (kind === "scan") return stamp("scan", "muted");
    if (priorityLabel === "security") return stamp("security", "danger");
    if (priorityLabel === "toolchain") return stamp("toolchain", "violet");
    if (priorityLabel === "major") return stamp("major", "warn");
    return stamp("update", "ok");
  }

  function jobStatusStamp(status) {
    const map = {
      running: ["running", "ok"],
      overdue: ["overdue", "warn"],
      ready: ["ready", "ochre"],
      scheduled: ["scheduled", "muted"],
      retrying: ["retrying", "danger"],
      blocked: ["blocked", "violet"],
    };
    const [label, tone] = map[status] || [status || "unknown", "muted"];
    return stamp(label, tone);
  }

  function ciStamp(ci) {
    const raw = String(ci || "").toLowerCase();
    if (!raw) return stamp("CI pending", "muted");
    if (["success", "pass", "green"].includes(raw)) return stamp("CI pass", "ok");
    if (["failure", "fail", "error", "red"].includes(raw)) return stamp("CI fail", "danger");
    return stamp(`CI ${ci}`, "warn");
  }

  function attemptStamp(status) {
    const map = {
      pr_opened: ["PR opened", "ok"],
      running: ["running", "info"],
      failed: ["failed", "danger"],
      skipped: ["skipped", "muted"],
      deferred: ["deferred", "warn"],
      "dry-run": ["dry-run", "ochre"],
    };
    const [label, tone] = map[status] || [status || "unknown", "muted"];
    return stamp(label, tone);
  }

  function setupStamp(status) {
    if (!status) return stamp("none", "muted");
    if (status === "ok") return stamp("recipe ok", "ok");
    if (status === "stale") return stamp("stale", "warn");
    return stamp(status, "danger");
  }

  function repoButton(repo) {
    return `<button class="repo-link" data-open-repo="${esc(repo)}" type="button">${esc(repo)}</button>`;
  }

  function payloadChips(payload) {
    if (!payload || typeof payload !== "object") return "";
    const parts = [];
    if (payload.number !== undefined) {
      parts.push(`<span class="payload-chip">PR #${esc(payload.number)}</span>`);
    }
    if (payload.toolchain) {
      parts.push(`<span class="payload-chip">toolchain:${esc(payload.toolchain)}</span>`);
    }
    if (Array.isArray(payload.touch)) {
      payload.touch.slice(0, 4).forEach((f) => {
        parts.push(`<span class="payload-chip">${esc(f)}</span>`);
      });
      if (payload.touch.length > 4) {
        parts.push(`<span class="payload-chip">+${payload.touch.length - 4} more</span>`);
      }
    }
    return parts.length ? `<div class="payload-chips">${parts.join("")}</div>` : "";
  }

  // ---- THEME ----
  function initTheme() {
    const saved = localStorage.getItem("sadoc-theme") || "parchment";
    applyTheme(saved === "light" ? "parchment" : saved);
    $("theme-toggle").addEventListener("click", () => {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "parchment" : "dark";
      localStorage.setItem("sadoc-theme", next);
      applyTheme(next);
    });
  }

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    const isDark = theme === "dark";
    const lbl = $("theme-label");
    if (lbl) lbl.textContent = isDark ? "Day" : "Night";
  }

  // ---- API ----
  const reqSeq = {
    overview: 0,
    metrics: 0,
    queue: 0,
    prs: 0,
    repos: 0,
    events: 0,
    attempts: 0,
    notifications: 0,
    drawer: 0,
    live: 0,
  };

  const tokenTitle = $("auth-title").textContent;

  function setAuthPanel(tokenMode) {
    $("auth-form").classList.toggle("hidden", !tokenMode);
    $("auth-proxy").classList.toggle("hidden", tokenMode);
    if (tokenMode) $("auth-title").textContent = tokenTitle;
  }

  function handleUnauthorized(response) {
    // The API sends JSON. Nori returns a plain 401 to fetch and serves its
    // login form only on a full page navigation.
    const fromSadoc = response.headers.get("Content-Type")?.includes("application/json");
    if (fromSadoc && liveMode === "token") {
      showAuthGate();
      return;
    }
    $("auth-title").textContent = fromSadoc ? "Untrusted proxy" : "Session expired";
    $("auth-description").textContent = fromSadoc
      ? "Open the dashboard through the configured proxy. If you already did, check the trusted proxy host or IP address on the worker."
      : "Reload the dashboard to sign in through your proxy. Unsaved changes will be lost.";
    $("auth-reload").textContent = fromSadoc ? "Reload dashboard" : "Sign in again";
    showAuthGate("", false);
  }

  function showAuthGate(message = "", tokenMode = true) {
    setAuthPanel(tokenMode);
    state.authRequired = true;
    $("conn-indicator").dataset.state = "disabled";
    $("conn-label").textContent = "Paused";
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    const errEl = $("auth-error");
    if (message) {
      errEl.textContent = message;
      errEl.classList.remove("hidden");
    } else {
      errEl.classList.add("hidden");
    }
    $("auth-backdrop").classList.remove("hidden");
    document.querySelector(".page-frame").inert = true;
    $("detail-drawer").inert = true;
    $(tokenMode ? "auth-token-input" : "auth-reload").focus();
  }

  function hideAuthGate() {
    state.authRequired = false;
    document.querySelector(".page-frame").inert = false;
    $("detail-drawer").inert = false;
    $("auth-backdrop").classList.add("hidden");
    setAuthPanel(true);
    $("auth-error").classList.add("hidden");
    $("auth-token-input").value = "";
  }

  async function apiJson(path, options = {}, timeoutMs = 15000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(new Error(`Request timed out after ${timeoutMs}ms`)), timeoutMs);
    try {
      const resp = await fetch(path, { cache: "no-store", ...options, signal: controller.signal });
      if (resp.status === 401) {
        handleUnauthorized(resp);
        throw new Error("Authentication required");
      }
      if (!resp.ok) {
        const error = await resp.json().catch(() => ({}));
        throw Object.assign(new Error(error.error || `HTTP ${resp.status}`), {status: resp.status});
      }
      return await resp.json();
    } finally {
      clearTimeout(timer);
    }
  }

  async function syncPrStatus(repo, number) {
    const query = repo ? "?" + new URLSearchParams({ repo, number }) : "";
    const { failed, skipped, more, busy, pr } = await apiJson("/api/prs/refresh" + query, {
      method: "POST",
      headers: { "X-Sadoc-Action": "refresh" },
    }, repo ? 15000 : 65000);
    if (busy) throw new Error("A pull request refresh is already running.");
    const remaining = skipped || more ? "Additional pull requests will be checked on the next refresh." : "";
    if (failed) throw new Error([`Could not check ${failed} pull request(s) on GitHub.`, remaining].filter(Boolean).join(" "));
    return repo ? pr : remaining;
  }

  async function manualRefresh() {
    const button = $("refresh-btn");
    if (button.disabled) return;
    if (!jobActions) {
      if (state.drawer?.type === "pr") {
        const { repo, number } = state.drawer.data.pr;
        return openPrDrawer(repo, number);
      }
      return refreshActiveView({ forceMetrics: true });
    }
    if (state.drawer?.type === "pr") {
      return refreshDrawerStatus(state.drawer);
    }
    if (!["overview", "prs"].includes(state.view)) return refreshActiveView({ forceMetrics: true });
    button.disabled = true;
    button.textContent = "Checking GitHub…";
    let notice;
    try {
      notice = await syncPrStatus();
    } catch (err) {
      notice = err.message;
    } finally {
      button.disabled = false;
      button.textContent = "Refresh";
    }
    await refreshActiveView({ forceMetrics: true });
    if (notice) $("last-sync").textContent = notice;
  }

  async function refreshOverview() {
    const token = ++reqSeq.overview;
    const data = await apiJson("/api/overview");
    if (token !== reqSeq.overview) return;
    state.overview = data;
    state.lastSyncAt = Date.now() / 1000;
    renderChrome(data);
    renderOverview(data);
  }

  function normalizePiState(raw) {
    const src = raw && typeof raw === "object" ? raw : {};
    const items = Array.isArray(src.items) ? src.items : [];
    const activeTools = Array.isArray(src.active_tools) ? src.active_tools : [];
    const hasData = src.has_data !== undefined
      ? Boolean(src.has_data)
      : Boolean(items.length || src.active || src.model || src.stage || src.turn || src.interrupted);
    return {
      has_data: hasData,
      active: Boolean(src.active),
      attempt_id: src.attempt_id ?? null,
      stream_id: src.stream_id ?? null,
      instance_id: src.instance_id || null,
      restored: Boolean(src.restored),
      interrupted: Boolean(src.interrupted),
      job_key: src.job_key || null,
      repo: src.repo || null,
      kind: src.kind || null,
      stage: src.stage || "",
      model: src.model || "",
      mode: src.mode || "",
      status: src.status || "idle",
      status_detail: src.status_detail || "",
      turn: Number(src.turn || 0),
      started_at: src.started_at ?? null,
      updated_at: src.updated_at ?? null,
      finished_at: src.finished_at ?? null,
      elapsed_seconds: src.elapsed_seconds ?? null,
      job_status: src.job_status || null,
      usage: src.usage && typeof src.usage === "object" ? src.usage : {},
      active_tools: activeTools,
      seq: Number(src.seq || 0),
      items,
    };
  }

  async function refreshLive({ force = false } = {}) {
    if (!livePreviews) return;
    const token = ++reqSeq.live;
    try {
      const data = normalizePiState(await apiJson("/api/live"));
      if (token !== reqSeq.live) return;
      const instanceChanged = Boolean(
        data.instance_id && state.pi?.instance_id && data.instance_id !== state.pi.instance_id
      );
      if (!state.pi || instanceChanged || data.seq >= (state.pi.seq || 0)) {
        state.pi = data;
        renderLivePi();
      } else if (force) {
        renderLivePi();
      }
    } catch (err) {
      if (err && err.message !== "Authentication required") {
        console.warn("Live Pi refresh failed:", err.message || err);
      }
    }
  }

  function resyncLivePi() {
    if (state.piResyncing) {
      state.piResyncPending = true;
      return;
    }
    state.piResyncing = true;
    state.piResyncPending = false;
    refreshLive({ force: true }).finally(() => {
      state.piResyncing = false;
      if (state.piResyncPending) {
        state.piResyncPending = false;
        resyncLivePi();
      }
    });
  }

  function renderActiveCharts({ force = false } = {}) {
    if (!window.SadocCharts || !state.metrics) return;
    const slot = $(`charts-${state.view}`);
    if (!slot) return;
    if (!force && slot.querySelector(".chart-stage:hover")) {
      state.pendingChartsRender = true;
      return;
    }
    state.pendingChartsRender = false;
    window.SadocCharts.renderBand(slot, state.view, state.metrics, {
      collapsed: state.collapsedCharts.has(state.view),
      onRangeChange: (nextDays) => {
        if (nextDays === state.chartDays) return;
        const prevDays = state.chartDays;
        state.chartDays = nextDays;
        refreshMetrics({ force: true, days: nextDays })
          .then((applied) => {
            if (applied) {
              localStorage.setItem("sadoc-chart-days", String(nextDays));
            }
          })
          .catch((err) => {
            const msg = err && err.message ? err.message : String(err);
            console.error("Chart range change refresh failed", {
              days: nextDays,
              message: msg,
            });
            if (state.chartDays === nextDays) {
              state.chartDays = prevDays;
              renderActiveCharts({ force: true });
              if (msg !== "Authentication required") {
                const syncEl = $("last-sync");
                if (syncEl) syncEl.textContent = `Charts error: ${msg}`;
              }
            }
          });
      },
      onToggleCollapse: (view) => {
        if (state.collapsedCharts.has(view)) state.collapsedCharts.delete(view);
        else state.collapsedCharts.add(view);
        localStorage.setItem("sadoc-charts-collapsed", JSON.stringify([...state.collapsedCharts]));
        renderActiveCharts({ force: true });
      },
      onHoverEnd: () => {
        if (state.pendingChartsRender) renderActiveCharts({ force: true });
      },
    });
  }

  async function refreshMetrics({ force = false, days = state.chartDays } = {}) {
    if (
      !force &&
      state.metrics &&
      state.metrics.days === days &&
      Date.now() - state.metricsFetchedAt < METRICS_POLL_TTL_MS
    ) {
      return false;
    }
    const token = ++reqSeq.metrics;
    const params = new URLSearchParams({ days: String(days) });
    const data = await apiJson(`/api/metrics?${params}`);
    if (token !== reqSeq.metrics) return false;
    state.metrics = data;
    state.metricsFetchedAt = Date.now();
    renderActiveCharts({ force });
    return true;
  }

  async function refreshActiveView({ forceMetrics = false } = {}) {
    if (state.authRequired) return;
    try {
      const metricsTask = refreshMetrics({ force: forceMetrics }).catch((err) => {
        console.error("Background metrics refresh failed", {
          days: state.chartDays,
          message: err && err.message ? err.message : String(err),
        });
      });
      await refreshOverview();
      if (state.view === "queue") await refreshQueue();
      else if (state.view === "prs") await refreshPrs();
      else if (state.view === "repos") await refreshRepos();
      else if (state.view === "logs") await refreshActivitySubtab();
      else if (state.view === "config") await loadConfig();
      else if (state.view === "runs") {
        runsView ??= window.SadocRuns.init($("run-catalog"), null, apiJson, esc, () => state.view === "runs");
        await runsView.refresh();
      }
      await metricsTask;
      if (state.lastSyncAt) {
        $("last-sync").textContent = `Synced ${fmtClock(state.lastSyncAt)}`;
      }
    } catch (err) {
      $("last-sync").textContent = `Sync error: ${err.message}`;
    }
  }

  async function refreshQueue() {
    const token = ++reqSeq.queue;
    const f = state.filters;
    const params = new URLSearchParams({
      status: f.queueStatus,
      kind: f.queueKind,
      q: f.queueSearch,
      limit: "250",
    });
    const data = await apiJson(`/api/queue?${params}`);
    if (token !== reqSeq.queue) return;
    state.queue = data;
    renderQueue(data);
  }

  async function refreshPrs() {
    const token = ++reqSeq.prs;
    const f = state.filters;
    const params = new URLSearchParams({
      state: f.prState,
      q: f.prSearch,
      limit: "150",
    });
    const data = await apiJson(`/api/prs?${params}`);
    if (token !== reqSeq.prs) return;
    state.prs = data;
    renderPrs(data);
  }

  async function refreshRepos() {
    const token = ++reqSeq.repos;
    const f = state.filters;
    const params = new URLSearchParams({
      scope: f.repoScope,
      q: f.repoSearch,
    });
    const data = await apiJson(`/api/repos?${params}`);
    if (token !== reqSeq.repos) return;
    state.repos = data;
    renderRepos(data);
  }

  async function refreshActivitySubtab() {
    const tab = state.filters.activityTab;
    if (tab === "console") {
      renderConsole();
      return;
    }
    if (tab === "events") {
      const token = ++reqSeq.events;
      const params = new URLSearchParams({
        level: state.filters.logLevel,
        repo: state.filters.activitySearch,
        limit: "200",
      });
      const data = await apiJson(`/api/events?${params}`);
      if (token !== reqSeq.events) return;
      state.events = data;
      renderEvents(state.events);
    } else if (tab === "attempts") {
      const token = ++reqSeq.attempts;
      const params = new URLSearchParams({
        status: state.filters.attemptStatus,
        repo: state.filters.activitySearch,
        limit: "120",
      });
      const data = await apiJson(`/api/attempts?${params}`);
      if (token !== reqSeq.attempts) return;
      state.attempts = data;
      renderAttempts(state.attempts);
    } else if (tab === "notifications") {
      const token = ++reqSeq.notifications;
      const data = await apiJson("/api/notifications?limit=120");
      if (token !== reqSeq.notifications) return;
      state.notifications = data;
      renderNotifications(state.notifications);
    }
  }

  // ---- RENDER CHROME ----
  function renderChrome(data) {
    const svc = data.service || {};
    $("brand-name").textContent = svc.persona_name || "Sadoc";
    $("brand-tagline").textContent = svc.persona_tagline || "reading the signs, and the stars";
    $("dry-run-badge").classList.toggle("hidden", !svc.dry_run);

    const phase = svc.phase || "idle";
    const labels = {
      starting: "Starting",
      refreshing: "Refreshing scope",
      working: "Working",
      idle: "Standing watch",
      sleeping: "Window closed",
      stopping: "Stopping",
    };
    $("service-pill").dataset.phase = phase;
    $("service-phase-label").textContent = labels[phase] || phase;
    $("service-uptime").textContent = fmtDuration(svc.uptime_seconds);

    $("meta-window").textContent = svc.window || "24/7";
    $("meta-tz").textContent = svc.timezone || "UTC";
    const baseModel = svc.models?.base?.model || "—";
    $("meta-model").textContent = baseModel;
    $("meta-model").title = baseModel;

    const c = data.counts || {};
    $("nav-count-queue").textContent = c.queue_total ?? 0;
    $("nav-count-prs").textContent = c.prs_open ?? 0;
    $("nav-count-repos").textContent = c.repos_in_scope ?? 0;
    $("nav-count-logs").textContent = state.logs.length;

    const subMap = {
      overview: svc.window_open
        ? `Window open · ${svc.window} ${svc.timezone}`
        : `Window closed · ${svc.window} ${svc.timezone}`,
      queue: `${c.queue_ready ?? 0} ready · ${c.queue_scheduled ?? 0} scheduled`,
      prs: `${c.prs_open ?? 0} open · ${c.prs_merged ?? 0} merged`,
      repos: `${c.repos_in_scope ?? 0} in scope · ${c.repos_excluded ?? 0} excluded`,
      logs: state.pi && state.pi.has_data && isPiActiveStatus(state.pi)
        ? `Pi: ${piStatusLabel(state.pi.status)} · ${state.logs.length} log lines`
        : `${state.logs.length} buffered lines`,
    };
    $("topbar-sub").textContent = subMap[state.view] || "";
  }

  function updateLogsTopbarSub() {
    if (state.view !== "logs") return;
    $("topbar-sub").textContent = state.pi && state.pi.has_data && isPiActiveStatus(state.pi)
      ? `Pi: ${piStatusLabel(state.pi.status)} · ${state.logs.length} log lines`
      : `${state.logs.length} buffered lines`;
  }

  // ---- RENDER OVERVIEW ----
  function renderBudgetMeter(used, limit) {
    const track = $("kpi-budget-meter");
    if (!track) return;
    if (limit > 0 && limit <= 12) {
      track.className = "slot-notches";
      let html = "";
      for (let i = 0; i < limit; i++) {
        html += `<span class="slot-notch${i < used ? " filled" : ""}"></span>`;
      }
      track.innerHTML = html;
    } else {
      track.className = "meter-track";
      const pct = limit > 0 ? Math.min(100, Math.round((used / limit) * 100)) : 0;
      track.innerHTML = `<div class="meter-fill" style="width:${pct}%"></div>`;
    }
  }

  function renderOverview(data) {
    renderDispatch(data);
    const c = data.counts || {};
    const b = data.budget || { used: 0, limit: 0, remaining: 0, day: "—" };

    // 01: Daily PR Budget
    $("kpi-budget-day").textContent = b.day;
    $("kpi-budget-val").textContent = `${b.used} / ${b.limit}`;
    renderBudgetMeter(b.used, b.limit);
    $("kpi-budget-foot").textContent = b.remaining > 0
      ? `${b.remaining} slot${b.remaining === 1 ? "" : "s"} left today`
      : "Cap reached — monitoring & scans continue";

    // 02: Open PRs
    $("kpi-prs-val").textContent = c.prs_open ?? 0;
    $("kpi-prs-merged").textContent = `${c.prs_merged ?? 0} merged (${c.prs_auto_merged ?? 0} auto)`;
    const prTotal = Math.max(1, c.prs_open || 0);
    $("kpi-prs-bar").innerHTML = c.prs_open
      ? `<span style="width:${(c.prs_ci_green / prTotal) * 100}%;background:var(--ok)"></span>
         <span style="width:${(c.prs_ci_pending / prTotal) * 100}%;background:var(--warn)"></span>
         <span style="width:${(c.prs_ci_red / prTotal) * 100}%;background:var(--danger)"></span>`
      : "";
    $("kpi-prs-foot").innerHTML =
      `<span>${c.prs_ci_green ?? 0} pass</span><span>${c.prs_ci_pending ?? 0} pending</span><span>${c.prs_ci_red ?? 0} fail</span>`;

    // 03: Outdated Packages
    $("kpi-deps-val").textContent = c.outdated_total ?? 0;
    $("kpi-deps-repos").textContent = `${c.repos_in_scope ?? 0} repos`;
    const depTotal = Math.max(1, c.outdated_total || 0);
    $("kpi-deps-bar").innerHTML = c.outdated_total
      ? `<span style="width:${(c.outdated_major / depTotal) * 100}%;background:var(--warn)"></span>
         <span style="width:${(c.outdated_minor / depTotal) * 100}%;background:var(--info)"></span>
         <span style="width:${(c.outdated_patch / depTotal) * 100}%;background:var(--ok)"></span>`
      : "";
    $("kpi-deps-foot").innerHTML =
      `<span>${c.outdated_major ?? 0} major</span><span>${c.outdated_minor ?? 0} minor</span><span>${c.outdated_patch ?? 0} patch</span>`;

    // 04: Queue & 24h Runs
    $("kpi-queue-val").textContent = c.queue_total ?? 0;
    const att = c.attempts_24h || {};
    $("kpi-queue-24h").textContent = `${att.total ?? 0} runs (24h)`;
    const qTotal = Math.max(1, c.queue_total || 0);
    $("kpi-queue-bar").innerHTML = c.queue_total
      ? `<span style="width:${((c.queue_running || 0) / qTotal) * 100}%;background:var(--ok)"></span>
         <span style="width:${((c.queue_ready || 0) / qTotal) * 100}%;background:var(--ochre)"></span>
         <span style="width:${((c.queue_scheduled || 0) / qTotal) * 100}%;background:var(--info)"></span>`
      : "";
    $("kpi-queue-foot").innerHTML =
      `<span>${c.queue_ready ?? 0} ready</span><span>${c.queue_overdue ?? 0} overdue</span><span>${att.failed ?? 0} failed</span>`;

    // Overview Open PRs
    const prs = data.open_prs || [];
    $("overview-prs").innerHTML = prs.length
      ? prs.map((p) => `
          <div class="ledger-row clickable" data-open-pr="${esc(p.repo)}" data-pr-num="${esc(p.number)}" role="button" tabindex="0">
            <div class="ledger-row-main">
              <div class="ledger-row-title">
                <span class="mono row-pr-num">#${esc(p.number)}</span>
                <span class="truncate">${esc(p.title || "(untitled)")}</span>
              </div>
              <div class="ledger-row-sub">${esc(p.repo)} · updated ${esc(fmtRelative(p.updated_at || p.created_at))}</div>
            </div>
            <div class="ledger-row-right">${tierStamp(p.tier)}${ciStamp(p.checks_state)}</div>
          </div>
        `).join("")
      : `<div class="empty-state">No open pull requests tracked.</div>`;

    // Overview Queue list
    const nextJobs = data.next_jobs || [];
    $("overview-queue").innerHTML = nextJobs.length
      ? nextJobs.map((j) => `
          <div class="ledger-row clickable" data-open-repo="${esc(j.repo)}" role="button" tabindex="0">
            <div class="ledger-row-main">
              <div class="ledger-row-title">
                <span class="row-tag-col">${kindStamp(j.kind, j.priority_label)}</span>
                <span class="truncate">${esc(j.repo)}</span>
                ${jobStatusStamp(j.status)}
              </div>
              <div class="ledger-row-sub">${esc(j.reason || "scheduled")} · est ${esc(fmtDuration(j.estimate))}</div>
            </div>
            <div class="ledger-row-right mono">${esc(j.status === "running" ? fmtDuration(j.elapsed_seconds) : fmtRelative(j.due))}</div>
          </div>
        `).join("")
      : `<div class="empty-state">Queue is clear.</div>`;

    // Overview Recent Runs
    const attempts = data.recent_attempts || [];
    $("overview-attempts").innerHTML = attempts.length
      ? attempts.slice(0, 8).map((a) => {
          const dur = a.ended_at && a.started_at ? fmtDuration(a.ended_at - a.started_at) : "running";
          return `
            <div class="ledger-row clickable" data-open-repo="${esc(a.repo || "")}" role="button" tabindex="0">
              <div class="ledger-row-main">
                <div class="ledger-row-title">
                  <span class="row-tag-col">${attemptStamp(a.status)}</span>
                  <span class="truncate">${esc(a.repo || "—")}</span>
                  ${stamp(a.stage || "—", "muted")}
                </div>
                <div class="ledger-row-sub">${esc((a.detail || "").split("\n")[0] || fmtDateTime(a.started_at))}</div>
              </div>
              <div class="ledger-row-right mono">${esc(dur)}</div>
            </div>
          `;
        }).join("")
      : `<div class="empty-state">No runs recorded yet.</div>`;

    renderOverviewLogs();
  }

  function renderDispatch(data) {
    const band = $("hero-card");
    const svc = data.service || {};
    const active = data.active_job;
    const last = svc.last_job;

    band.dataset.active = active ? "true" : "false";
    band.dataset.error = !active && svc.last_error ? "true" : "false";

    if (active) {
      const elapsed = active.started_at
        ? Math.max(0, Date.now() / 1000 - active.started_at)
        : (active.elapsed_seconds || 0);
      const est = active.estimate || 0;
      const pct = est > 0 ? Math.min(96, Math.max(6, Math.round((elapsed / est) * 100))) : 22;
      band.innerHTML = `
        <div class="dispatch-active-top">
          <div style="min-width:0;flex:1">
            <div class="dispatch-kicker">Active job</div>
            <h2 class="dispatch-active-title">
              ${kindStamp(active.kind, active.priority_label)}
              ${repoButton(active.repo)}
              ${active.attempts ? stamp(`attempt #${active.attempts + 1}`, "warn") : ""}
            </h2>
            <p class="dispatch-step mono">${esc(active.step || active.reason || "Running…")}</p>
            ${payloadChips(active.payload)}
          </div>
          <div>
            <button class="tool-btn tool-btn-on-dark" data-jump="logs" type="button">Open live wire →</button>
          </div>
        </div>
        <div class="dispatch-progress">
          <div class="dispatch-track"><div class="dispatch-fill" style="width:${pct}%"></div></div>
          <div class="dispatch-progress-meta mono">
            <span>Elapsed <strong id="hero-elapsed">${esc(fmtDuration(elapsed))}</strong></span>
            <span>Estimated ${esc(est ? fmtDuration(est) : "learning")}</span>
          </div>
        </div>
      `;
      return;
    }

    const phase = svc.phase || "idle";
    let kicker = "Standing watch";
    let summary = data.next_due_at
      ? `Next job due ${fmtRelative(data.next_due_at)} (${fmtDateTime(data.next_due_at)}).`
      : "No upcoming jobs scheduled.";

    if (phase === "sleeping") {
      kicker = "Window closed";
      summary = `Paused outside ${svc.window} (${svc.timezone}).`;
    } else if (phase === "refreshing") {
      kicker = "Refreshing";
      summary = "Syncing repositories and open pull requests from GitHub.";
    }

    const lastHtml = last
      ? `<span>Last: <strong>${esc(last.kind)}</strong> ${repoButton(last.repo)} ${stamp(last.status, { ok: "ok", deferred: "warn", failed: "danger" }[last.status] || "muted")} <span class="mono">${esc(fmtDuration(last.duration_seconds))} · ${esc(fmtRelative(last.finished_at))}</span></span>`
      : `<span class="mono">${svc.last_refresh_at ? `Last scope sync ${esc(fmtRelative(svc.last_refresh_at))}` : "Awaiting first scope sync"}</span>`;

    const bodyHtml = svc.last_error
      ? `<span class="dispatch-error-text mono">Error: ${esc(svc.last_error)}</span>`
      : `<span class="dispatch-summary">${esc(summary)}</span>`;

    band.innerHTML = `
      <div class="dispatch-idle">
        <div class="dispatch-idle-main">
          <span class="dispatch-kicker">${esc(kicker)}</span>
          ${bodyHtml}
        </div>
        <div class="dispatch-idle-meta">
          ${lastHtml}
          <button class="inline-action" data-jump="queue" type="button">Inspect queue →</button>
        </div>
      </div>
    `;
  }

  // ---- RENDER QUEUE ----
  function renderQueue(data) {
    const s = data.summary || {};
    document.querySelectorAll("#queue-status-chips [data-count]").forEach((el) => {
      el.textContent = s[el.dataset.count] ?? 0;
    });
    const items = data.items || [];
    if (!items.length) {
      $("queue-table-wrap").innerHTML = `<div class="empty-state">No queued jobs match the current filters.</div>`;
      return;
    }
    $("queue-table-wrap").innerHTML = `
      <table class="data-table">
        <thead>
          <tr>
            <th>Status</th>
            <th>Kind</th>
            <th>Repository &amp; Target</th>
            <th class="num">Score</th>
            <th>Due</th>
            <th class="num">Est.</th>
            <th>Reason</th>
            <th>Actions</th>
          </tr>
        </thead>
        <tbody>
          ${items.map((j) => `
            <tr class="clickable" data-open-repo="${esc(j.repo)}">
              <td>${jobStatusStamp(j.status)}</td>
              <td>${kindStamp(j.kind, j.priority_label)}</td>
              <td>
                <div>${repoButton(j.repo)}</div>
                ${payloadChips(j.payload)}
              </td>
              <td class="mono num" title="base ${j.priority} + repo ${j.repo_priority}">${esc(j.score.toFixed(1))}</td>
              <td>
                <div class="mono">${esc(j.status === "running" ? `running ${fmtDuration(j.elapsed_seconds)}` : fmtRelative(j.due))}</div>
                <div class="cell-sub mono">${esc(fmtDateTime(j.due))}</div>
              </td>
              <td class="mono num">${esc(fmtDuration(j.estimate))}</td>
              <td>
                <div>${esc(j.reason)}</div>
                ${j.attempts ? `<div class="cell-sub">${esc(j.attempts)} failed attempt${j.attempts === 1 ? "" : "s"}</div>` : ""}
              </td>
              <td>${j.status === "running" ? "" : j.run_requested ? "Requested" : `<button type="button" class="tool-btn" data-run="job" data-key="${esc(j.key)}">Run now</button>`}</td>
            </tr>
          `).join("")}
        </tbody>
      </table>
    `;
  }

  // ---- RENDER PRS ----
  function renderPrs(data) {
    const c = data.counts || {};
    document.querySelectorAll("#pr-state-chips [data-count]").forEach((el) => {
      el.textContent = c[el.dataset.count] ?? 0;
    });
    const items = data.items || [];
    if (!items.length) {
      $("prs-table-wrap").innerHTML = `<div class="empty-state">No pull requests match the current filters.</div>`;
      return;
    }
    $("prs-table-wrap").innerHTML = `
      <table class="data-table">
        <thead>
          <tr>
            <th>Pull Request</th>
            <th>Tier</th>
            <th>Checks &amp; Review</th>
            <th>State</th>
            <th class="num">Updated</th>
            <th class="num"></th>
          </tr>
        </thead>
        <tbody>
          ${items.map((p) => {
            const url = safeUrl(p.url);
            const stateTone = p.state === "open" ? "ok" : p.state === "merged" ? "violet" : "muted";
            return `
              <tr class="clickable" data-open-pr="${esc(p.repo)}" data-pr-num="${esc(p.number)}" role="button" tabindex="0">
                <td>
                  <div class="cell-row">
                    <span class="mono">#${esc(p.number)}</span>
                    <strong>${esc(p.title || "(untitled)")}</strong>
                  </div>
                  <div class="cell-sub">
                    ${esc(p.repo)} · <span class="mono">${esc(p.branch || "")}</span>
                    ${p.has_details ? " · transcript" : ""}
                  </div>
                </td>
                <td>${tierStamp(p.tier)}</td>
                <td>
                  <div class="cell-row">
                    ${ciStamp(p.checks_state)}
                    ${p.review_decision ? stamp(p.review_decision, "info") : ""}
                    ${p.mergeable && p.mergeable !== "MERGEABLE" ? stamp(p.mergeable, "warn") : ""}
                    ${p.ci_attempts ? stamp(`CI fixes: ${p.ci_attempts}`, "muted") : ""}
                  </div>
                </td>
                <td>
                  ${stamp(p.auto_merged ? "auto-merged" : (p.state || "open"), stateTone)}
                </td>
                <td class="mono num">${esc(fmtRelative(p.updated_at || p.created_at))}</td>
                <td class="num" style="white-space:nowrap">
                  ${url ? `<a class="ext-link" href="${esc(url)}" target="_blank" rel="noopener noreferrer" data-stop="1">GitHub ↗</a>` : ""}
                </td>
              </tr>
            `;
          }).join("")}
        </tbody>
      </table>
    `;
  }

  // ---- RENDER REPOS ----
  function renderRepos(data) {
    const c = data.counts || {};
    document.querySelectorAll("#repo-scope-chips [data-count]").forEach((el) => {
      el.textContent = c[el.dataset.count] ?? 0;
    });
    const items = [...(data.items || [])];
    const sortBy = state.filters.repoSort;
    if (sortBy === "name") {
      items.sort((a, b) => a.repo.localeCompare(b.repo));
    } else if (sortBy === "scanned") {
      items.sort((a, b) => (b.last_scan_at || 0) - (a.last_scan_at || 0));
    }
    if (!items.length) {
      $("repos-table-wrap").innerHTML = `<div class="empty-state">No repositories match the current filters.</div>`;
      return;
    }
    $("repos-table-wrap").innerHTML = `
      <table class="data-table">
        <thead>
          <tr>
            <th>Repository</th>
            <th>Outdated</th>
            <th class="num">Open PRs</th>
            <th>Build Recipe</th>
            <th class="num">Last Scan</th>
            <th class="num">Scope / Next Job</th>
            <th>Actions</th>
          </tr>
        </thead>
        <tbody>
          ${items.map((r) => `
            <tr class="clickable" data-open-repo="${esc(r.repo)}">
              <td>
                <div class="cell-row">
                  ${r.is_running ? '<span class="running-sq" aria-label="Running"></span>' : ""}
                  ${repoButton(r.repo)}
                </div>
                <div class="cell-sub mono">${esc(r.default_branch || "—")} ${r.pushed_at ? `· pushed ${esc(r.pushed_at.slice(0, 10))}` : ""}</div>
              </td>
              <td>
                ${r.outdated_total
                  ? `<div class="cell-row">
                      ${r.major ? stamp(`${r.major} major`, "warn") : ""}
                      ${r.minor ? stamp(`${r.minor} minor`, "info") : ""}
                      ${r.patch ? stamp(`${r.patch} patch`, "ok") : ""}
                     </div>`
                  : `<span class="cell-sub">Up to date</span>`}
              </td>
              <td class="mono num">${r.open_prs ? stamp(`${r.open_prs} open`, "ochre") : "0"}</td>
              <td>${setupStamp(r.setup_status)}</td>
              <td class="mono num">${esc(r.last_scan_at ? fmtRelative(r.last_scan_at) : "never")}</td>
              <td class="num">
                ${r.in_scope
                  ? `<span class="mono">${r.next_due ? `next ${esc(fmtRelative(r.next_due))}` : "—"}</span>`
                  : `<span class="cell-sub">${esc(r.scope_reason || "excluded")}</span>`}
              </td>
              <td>${r.in_scope ? `<button type="button" class="tool-btn" data-run="job" data-key="scan:${esc(r.repo)}">Scan now</button>` : ""}</td>
            </tr>
          `).join("")}
        </tbody>
      </table>
    `;
  }

  // ---- RENDER LOGS & CHRONICLE ----
  function formatLogLine(entry) {
    const lvl = (entry.level || "info").toLowerCase();
    const repoTag = entry.repo ? `<span class="log-repo">${esc(entry.repo)}</span>` : "";
    return `
      <div class="log-line">
        <span class="log-ts">${esc(fmtClock(entry.ts))}</span>
        <span class="log-lvl ${esc(lvl)}">${esc(lvl)}</span>
        <span class="log-msg">${repoTag}${esc(entry.message)}</span>
      </div>
    `;
  }

  function renderOverviewLogs() {
    if (!livePreviews) return;
    renderOverviewPi();
    const el = $("overview-logs");
    const tail = state.logs.slice(-40);
    if (!tail.length) {
      el.innerHTML = `<div class="empty-state">Waiting for live service output…</div>`;
      return;
    }
    el.innerHTML = tail.map(formatLogLine).join("");
    el.scrollTop = el.scrollHeight;
  }

  function fmtTokens(usage) {
    if (!usage || typeof usage !== "object") return "";
    const total = usage.totalTokens || ((usage.input || 0) + (usage.output || 0));
    if (!total) return "";
    return total >= 1000 ? `${(total / 1000).toFixed(1)}k tok` : `${total} tok`;
  }

  function piStatusLabel(status) {
    const map = {
      idle: "Idle",
      waiting: "Waiting",
      thinking: "Reasoning",
      responding: "Responding",
      tool: "Running tool",
      compacting: "Compacting",
      retrying: "Retrying",
      interrupted: "Interrupted",
      done: "Done",
      error: "Error",
    };
    return map[status] || status || "Idle";
  }

  function isPiActiveStatus(pi) {
    return Boolean(
      pi && (pi.active || ["waiting", "thinking", "responding", "tool", "compacting", "retrying"].includes(pi.status))
    );
  }

  function latestPiPreview(pi) {
    const items = pi?.items || [];
    for (let i = items.length - 1; i >= 0; i--) {
      const it = items[i];
      if (it.kind === "tool") {
        const out = (it.output || "").trim();
        if (out) {
          const lines = out.split("\n").slice(-3).join("\n");
          return `${it.tool || "tool"}: ${it.summary || ""}\n${lines}`;
        }
        return `${it.tool || "tool"}: ${it.summary || "running…"}`;
      }
      if (it.kind === "thinking" || it.kind === "text") {
        const txt = (it.text || "").trim();
        if (txt) {
          const lines = txt.split("\n").slice(-3).join("\n");
          return `${it.kind === "thinking" ? "Thinking" : "Assistant"}: ${lines}`;
        }
      }
      if (it.kind === "error" && it.text) {
        return `Error: ${it.text}`;
      }
    }
    return pi?.status_detail || "";
  }

  function renderOverviewPi() {
    const box = $("overview-pi-status");
    const hint = $("overview-wire-hint");
    const pi = state.pi;
    const show = Boolean(pi && pi.has_data && (pi.active || pi.interrupted || state.overview?.active_job));
    box.classList.toggle("hidden", !show);
    if (!show) {
      hint.textContent = "tail · 40 lines";
      box.innerHTML = "";
      return;
    }
    const status = pi.status || "idle";
    const label = piStatusLabel(status);
    const stageText = pi.stage ? `${pi.stage} · ` : "";
    const preview = latestPiPreview(pi);
    const dotState = (status === "interrupted" || pi.interrupted)
      ? "interrupted"
      : (isPiActiveStatus(pi) ? status : (status === "error" ? "error" : "done"));
    hint.textContent = `${stageText}${label}`;
    box.innerHTML = `
      <div class="wire-pi-preview-head">
        <span class="wire-live-dot" data-state="${esc(dotState)}" aria-hidden="true"></span>
        <span class="wire-pi-preview-stage mono">${esc(pi.stage || "pi")}</span>
        <span class="wire-pi-preview-state mono">${esc(label)}</span>
        ${pi.model ? `<span class="wire-pi-preview-model mono truncate">${esc(pi.model)}</span>` : ""}
      </div>
      <div class="wire-pi-preview-tail mono">${esc(preview || pi.status_detail || "Active…")}</div>
    `;
  }

  function renderLiveTaskBar() {
    const bar = $("live-task-bar");
    const panes = $("wire-panes");
    const piPane = $("pi-pane");
    const logsPane = $("logs-pane");
    const logsSubbar = $("logs-pane-subbar");
    const modeSwitch = $("wire-mode-switch");
    const pi = state.pi;
    const hasPi = Boolean(pi && pi.has_data);
    const activeJob = state.overview?.active_job || null;
    const showBar = hasPi || Boolean(activeJob);

    bar.classList.toggle("hidden", !showBar);
    modeSwitch.classList.toggle("hidden", !hasPi);
    piPane.classList.toggle("hidden", !hasPi);

    if (!hasPi) {
      panes.dataset.mode = "logs-only";
      logsPane.classList.remove("hidden");
      logsSubbar.classList.add("hidden");
      if (activeJob) {
        $("pi-status-dot").dataset.state = "waiting";
        $("pi-status-badge").textContent = activeJob.kind || "working";
        $("pi-status-detail").textContent = activeJob.step || activeJob.reason || "Running…";
        $("pi-status-meta").textContent = activeJob.repo || "";
        const elapsed = activeJob.started_at
          ? Math.max(0, Date.now() / 1000 - activeJob.started_at)
          : activeJob.elapsed_seconds;
        $("pi-elapsed").textContent = elapsed !== null && elapsed !== undefined ? fmtDuration(elapsed) : "";
      }
      return;
    }

    const mode = state.wireMode || "split";
    panes.dataset.mode = mode;
    piPane.classList.toggle("hidden", mode === "logs");
    logsPane.classList.toggle("hidden", mode === "pi");
    logsSubbar.classList.toggle("hidden", mode !== "split");

    document.querySelectorAll("#wire-mode-switch [data-wiremode]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.wiremode === mode);
    });

    const status = pi.status || "idle";
    $("pi-status-dot").dataset.state = (status === "interrupted" || pi.interrupted)
      ? "interrupted"
      : (isPiActiveStatus(pi) ? status : (status === "error" ? "error" : "done"));
    const badgeParts = [pi.stage, piStatusLabel(status)].filter(Boolean);
    $("pi-status-badge").textContent = badgeParts.join(" · ");
    $("pi-status-detail").textContent = pi.status_detail || "";

    const metaParts = [];
    if (pi.repo) metaParts.push(pi.repo);
    if (pi.model) metaParts.push(pi.model);
    if (pi.turn) metaParts.push(`turn ${pi.turn}`);
    const tok = fmtTokens(pi.usage);
    if (tok) metaParts.push(tok);
    if (pi.restored && !pi.active) metaParts.push("restored");
    $("pi-status-meta").textContent = metaParts.join(" · ");

    const elapsed = pi.active && pi.started_at
      ? Math.max(0, Date.now() / 1000 - pi.started_at)
      : pi.elapsed_seconds;
    $("pi-elapsed").textContent = elapsed !== null && elapsed !== undefined ? fmtDuration(elapsed) : "";

    const itemCount = (pi.items || []).length;
    $("pi-pane-sub").textContent = `${itemCount} item${itemCount === 1 ? "" : "s"}`;
    $("logs-pane-sub").textContent = `${state.logs.length} lines`;
  }

  function isPiItemExpanded(
    item,
    isLatest,
    { toggledSet = state.toggledPiItems, toggleKeyPrefix = "" } = {}
  ) {
    const toggleKey = toggleKeyPrefix ? `${toggleKeyPrefix}:${item.id}` : item.id;
    const hasToggle = toggledSet.has(toggleKey);
    let def = true;
    if (item.kind === "tool") {
      const lines = item.output ? item.output.split("\n").length : 0;
      def = Boolean(
        item.streaming ||
        item.is_error ||
        isLatest ||
        (["bash", "shell", "rpc_bash"].includes((item.tool || "").toLowerCase()) && lines > 0 && lines <= 12)
      );
    }
    return hasToggle ? !def : def;
  }

  function formatPiItem(it, isLatest, opts = {}) {
    const {
      toggledSet = state.toggledPiItems,
      toggleAttr = "data-toggle-pi-item",
      toggleKeyPrefix = "",
    } = opts;
    const toggleVal = toggleKeyPrefix ? `${toggleKeyPrefix}:${it.id}` : it.id;
    if (it.kind === "status") {
      return `
        <div class="pi-item pi-item-status" data-pi-item="${esc(it.id)}">
          <span class="pi-status-line">${esc(it.text || "")}</span>
          <span class="pi-item-ts">${esc(fmtClock(it.ts))}</span>
        </div>
      `;
    }
    if (it.kind === "error") {
      return `
        <div class="pi-item pi-item-error" data-pi-item="${esc(it.id)}">
          <div class="pi-item-head">
            <span class="pi-tool-state error">error</span>
            ${it.stage ? `<span class="pi-stage-tag">${esc(it.stage)}</span>` : ""}
            <span class="pi-item-ts">${esc(fmtClock(it.ts))}</span>
          </div>
          <pre class="pi-item-body">${esc(it.text || "")}</pre>
        </div>
      `;
    }
    const expanded = isPiItemExpanded(it, isLatest, { toggledSet, toggleKeyPrefix });
    if (it.kind === "tool") {
      const tone = it.streaming ? "running" : (it.is_error ? "error" : "ok");
      const hasOut = Boolean(it.output && it.output.length);
      const outLines = hasOut ? it.output.split("\n").length : 0;
      const durText = it.streaming && it.started_at
        ? `<span class="pi-item-meta" data-tool-started="${esc(it.started_at)}">${esc(fmtDuration(Math.max(0, Date.now() / 1000 - it.started_at)))}</span>`
        : (it.duration_s !== null && it.duration_s !== undefined
          ? `<span class="pi-item-meta">${esc(Number(it.duration_s).toFixed(1))}s</span>`
          : "");
      const stateBadge = it.streaming
        ? `<span class="pi-tool-state running">running</span>`
        : (it.is_error ? `<span class="pi-tool-state error">error</span>` : `<span class="pi-tool-state ok">ok</span>`);
      return `
        <div class="pi-item pi-item-tool" data-state="${esc(tone)}" data-pi-item="${esc(it.id)}">
          <button class="pi-item-head" ${toggleAttr}="${esc(toggleVal)}" type="button" aria-expanded="${expanded ? "true" : "false"}">
            <span class="pi-tool-name">${esc(it.tool || "tool")}</span>
            ${it.rpc ? `<span class="pi-stage-tag">recipe</span>` : ""}
            ${it.stage ? `<span class="pi-stage-tag">${esc(it.stage)}</span>` : ""}
            ${stateBadge}
            ${durText}
            ${!expanded && hasOut ? `<span class="pi-item-meta">${outLines} ln</span>` : ""}
            <span class="pi-item-ts">${esc(fmtClock(it.ts))}</span>
            <span class="pi-chevron">${expanded ? "▾" : "▸"}</span>
          </button>
          ${it.summary ? `<div class="pi-tool-cmd">${esc(it.summary)}</div>` : ""}
          ${expanded && hasOut ? `<pre class="pi-tool-output">${esc(it.output)}</pre>` : ""}
        </div>
      `;
    }
    const isThinking = it.kind === "thinking";
    const lines = it.text ? it.text.split("\n").length : 0;
    return `
      <div class="pi-item ${isThinking ? "pi-item-thinking" : "pi-item-text"}${it.streaming ? " is-streaming" : ""}" data-pi-item="${esc(it.id)}">
        <button class="pi-item-head" ${toggleAttr}="${esc(toggleVal)}" type="button" aria-expanded="${expanded ? "true" : "false"}">
          <span class="pi-item-kind">${isThinking ? "Reasoning" : "Assistant"}</span>
          ${it.stage ? `<span class="pi-stage-tag">${esc(it.stage)}</span>` : ""}
          ${it.truncated ? `<span class="pi-item-meta">tail</span>` : ""}
          ${it.streaming ? `<span class="pi-live-pill">streaming</span>` : `<span class="pi-item-meta">${lines} ln</span>`}
          <span class="pi-item-ts">${esc(fmtClock(it.ts))}</span>
          <span class="pi-chevron">${expanded ? "▾" : "▸"}</span>
        </button>
        ${expanded ? `<pre class="pi-item-body">${esc(it.text || "")}</pre>` : ""}
      </div>
    `;
  }

  function renderPiStream() {
    const el = $("pi-stream-output");
    const pi = state.pi;
    if (!pi || !pi.has_data) {
      el.innerHTML = `<div class="empty-state">No active Pi session output yet.</div>`;
      return;
    }
    const q = state.filters.activitySearch.trim().toLowerCase();
    const items = (pi.items || []).filter((it) => {
      if (it.kind === "thinking" && !state.showReasoning) return false;
      if (q) {
        const hay = `${it.stage || ""} ${it.tool || ""} ${it.summary || ""} ${it.text || ""} ${it.output || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
    if (!items.length) {
      const msg = !state.showReasoning && (pi.items || []).some((it) => it.kind === "thinking")
        ? "Reasoning is hidden and no other Pi events match the current filter."
        : "Waiting for Pi output…";
      el.innerHTML = `<div class="empty-state">${esc(msg)}</div>`;
      return;
    }
    const latestId = items[items.length - 1].id;
    el.innerHTML = items.map((it) => formatPiItem(it, it.id === latestId)).join("");
    if (state.autoscroll) el.scrollTop = el.scrollHeight;
  }

  function renderLivePi() {
    renderOverviewPi();
    if (state.view === "logs" && state.filters.activityTab === "console") {
      renderLiveTaskBar();
      renderPiStream();
      updateLogsTopbarSub();
    }
  }

  function renderConsole() {
    if (!livePreviews) return;
    const el = $("console-output");
    const lvl = state.filters.logLevel;
    const q = state.filters.activitySearch.trim().toLowerCase();
    const filtered = state.logs.filter((e) => {
      if (lvl !== "all" && (e.level || "info").toLowerCase() !== lvl) return false;
      if (q && !(`${e.repo || ""} ${e.message || ""}`).toLowerCase().includes(q)) return false;
      return true;
    });
    if (!filtered.length) {
      el.innerHTML = `<div class="empty-state">No live log lines match the current filter.</div>`;
    } else {
      el.innerHTML = filtered.map(formatLogLine).join("");
      if (state.autoscroll) el.scrollTop = el.scrollHeight;
    }
    renderLiveTaskBar();
    renderPiStream();
  }

  function renderEvents(data) {
    const items = data.items || [];
    if (!items.length) {
      $("events-table-wrap").innerHTML = `<div class="empty-state">No persisted events match the filter.</div>`;
      return;
    }
    $("events-table-wrap").innerHTML = `
      <table class="data-table">
        <thead><tr><th>Time</th><th>Level</th><th>Repository</th><th>Message</th></tr></thead>
        <tbody>
          ${items.map((e) => {
            const lvl = (e.level || "info").toLowerCase();
            const tone = lvl === "error" ? "danger" : lvl === "warning" ? "warn" : "info";
            return `
              <tr>
                <td class="mono" style="white-space:nowrap">${esc(fmtDateTime(e.ts))}</td>
                <td>${stamp(lvl, tone)}</td>
                <td>${e.repo ? repoButton(e.repo) : "—"}</td>
                <td class="mono" style="font-size:12px;overflow-wrap:anywhere">${esc(e.message)}</td>
              </tr>
            `;
          }).join("")}
        </tbody>
      </table>
    `;
  }

  async function loadAttemptPiStream(attemptId, { force = false } = {}) {
    const id = Number(attemptId);
    if (!id) return;
    const existing = state.attemptPiStreams.get(id);
    if (existing?.loading) return;
    if (existing?.data && !force) return;
    state.attemptPiStreams.set(id, { loading: true, error: null, data: existing?.data || null });
    if (state.attemptPiStreams.size > 30) {
      const oldestKey = state.attemptPiStreams.keys().next().value;
      if (oldestKey !== undefined && oldestKey !== id) state.attemptPiStreams.delete(oldestKey);
    }
    try {
      const raw = await apiJson(`/api/attempts/${encodeURIComponent(id)}/pi`);
      state.attemptPiStreams.set(id, { loading: false, error: null, data: normalizePiState(raw) });
    } catch (err) {
      state.attemptPiStreams.set(id, {
        loading: false,
        error: err?.message || "Could not load Pi timeline.",
        data: null,
      });
    }
    if (state.view === "logs" && state.filters.activityTab === "attempts" && state.attempts) {
      renderAttempts(state.attempts);
    }
    if (state.drawer?.type === "pr") renderPrDrawer();
    else if (state.drawer?.type === "repo") renderRepoDrawer();
  }

  function renderPersistedPiTimeline(attemptId, scopeKey) {
    const entry = state.attemptPiStreams.get(Number(attemptId));
    if (!entry || entry.loading) {
      return `<div class="attempt-pi-box"><div class="attempt-pi-empty">Loading Pi timeline…</div></div>`;
    }
    if (entry.error) {
      return `<div class="attempt-pi-box"><div class="attempt-pi-empty">${esc(entry.error)}</div></div>`;
    }
    const pi = entry.data;
    if (!pi || !pi.has_data) {
      return `<div class="attempt-pi-box"><div class="attempt-pi-empty">No Pi stream items saved for this attempt.</div></div>`;
    }
    const items = (pi.items || []).filter((it) => it.kind !== "thinking" || state.showReasoning);
    const meta = [];
    if (pi.stage) meta.push(pi.stage);
    if (pi.status) meta.push(piStatusLabel(pi.status));
    if (pi.model) meta.push(pi.model);
    if (pi.turn) meta.push(`turn ${pi.turn}`);
    const tok = fmtTokens(pi.usage);
    if (tok) meta.push(tok);
    if (pi.elapsed_seconds !== null && pi.elapsed_seconds !== undefined) {
      meta.push(fmtDuration(pi.elapsed_seconds));
    }
    const dotState = pi.interrupted ? "interrupted" : (pi.status === "error" ? "error" : "done");
    const latestId = items.length ? items[items.length - 1].id : null;
    const body = items.length
      ? items.map((it) => formatPiItem(it, it.id === latestId, {
          toggledSet: state.toggledAttemptPiItems,
          toggleAttr: "data-toggle-attempt-pi-item",
          toggleKeyPrefix: scopeKey,
        })).join("")
      : `<div class="attempt-pi-empty">Reasoning is hidden and no other Pi events were recorded.</div>`;
    return `
      <div class="attempt-pi-box" data-attempt-pi="${esc(attemptId)}">
        <div class="attempt-pi-head">
          <span class="wire-live-dot" data-state="${esc(dotState)}" aria-hidden="true"></span>
          <span class="wire-pane-title">Persisted Pi Timeline</span>
          <span class="wire-live-meta mono">${esc(meta.join(" · "))}</span>
        </div>
        <div class="attempt-pi-items">${body}</div>
      </div>
    `;
  }

  function renderAttempts(data) {
    const items = data.items || [];
    if (!items.length) {
      $("attempts-table-wrap").innerHTML = `<div class="empty-state">No pipeline attempts recorded.</div>`;
      return;
    }
    $("attempts-table-wrap").innerHTML = `
      <table class="data-table">
        <thead><tr><th>Status</th><th>Repository</th><th>Stage</th><th class="num">Duration</th><th>Started</th><th>Detail</th></tr></thead>
        <tbody>
          ${items.map((a) => {
            const dur = a.ended_at && a.started_at ? fmtDuration(a.ended_at - a.started_at) : "running";
            const expanded = state.expandedAttempts.has(a.id);
            const firstLine = (a.detail || "").split("\n")[0];
            const piTag = a.has_pi_stream
              ? ` ${stamp(a.pi_interrupted ? "Pi · interrupted" : `Pi · ${a.pi_items_count || 0}`, a.pi_interrupted ? "warn" : "info")}`
              : "";
            return `
              <tr class="clickable" data-toggle-attempt="${esc(a.id)}" role="button" tabindex="0">
                <td>${attemptStamp(a.status)}</td>
                <td>${a.repo ? repoButton(a.repo) : "—"}</td>
                <td>${stamp(a.stage || "—", "muted")}${piTag}</td>
                <td class="mono num">${esc(dur)}</td>
                <td class="mono" style="white-space:nowrap">${esc(fmtDateTime(a.started_at))}</td>
                <td class="truncate" style="max-width:340px">${esc(firstLine || (a.has_pi_stream && a.pi_model ? a.pi_model : "—"))}</td>
              </tr>
              ${expanded && (a.detail || a.has_pi_stream) ? `
                <tr class="detail-row">
                  <td colspan="6">
                    ${a.detail ? `<pre class="code-block">${esc(a.detail)}</pre>` : ""}
                    ${a.has_pi_stream ? renderPersistedPiTimeline(a.id, `att-${a.id}`) : ""}
                  </td>
                </tr>
              ` : ""}
            `;
          }).join("")}
        </tbody>
      </table>
    `;
  }

  function renderNotifications(data) {
    const items = data.items || [];
    if (!items.length) {
      $("notifications-table-wrap").innerHTML = `<div class="empty-state">No notifications sent yet.</div>`;
      return;
    }
    $("notifications-table-wrap").innerHTML = `
      <table class="data-table">
        <thead><tr><th>Time</th><th>Status</th><th>Kind</th><th>Repository</th><th>Subject</th></tr></thead>
        <tbody>
          ${items.map((n) => `
            <tr>
              <td class="mono" style="white-space:nowrap">${esc(fmtDateTime(n.ts))}</td>
              <td>${n.ok ? stamp("sent", "ok") : stamp("failed", "danger")}</td>
              <td>${stamp(n.kind || "alert", "muted")}</td>
              <td>${n.repo ? repoButton(n.repo) : "—"}${n.pr_number ? ` <span class="mono">#${esc(n.pr_number)}</span>` : ""}</td>
              <td>${esc(n.subject || "")}${n.occurrences > 1 ? `<div class="cell-sub">${esc(n.occurrences)} occurrences · last seen ${esc(fmtDateTime(n.last_seen))}</div>` : ""}</td>
            </tr>
          `).join("")}
        </tbody>
      </table>
    `;
  }

  // ---- FOLIO DOSSIER DRAWER ----
  function closeDrawer() {
    reqSeq.drawer += 1;
    state.drawer = null;
    $("drawer-backdrop").classList.add("hidden");
    $("detail-drawer").classList.add("hidden");
  }

  function openDrawerShell(eyebrow, title, extUrl = "") {
    state.drawer = null;
    $("drawer-eyebrow").textContent = eyebrow;
    $("drawer-title").textContent = title;
    const link = $("drawer-ext-link");
    const safe = safeUrl(extUrl);
    if (safe) {
      link.href = safe;
      link.classList.remove("hidden");
    } else {
      link.classList.add("hidden");
    }
    $("drawer-tabs").innerHTML = "";
    $("drawer-body").innerHTML = `<div class="empty-state">Loading details…</div>`;
    $("drawer-backdrop").classList.remove("hidden");
    $("detail-drawer").classList.remove("hidden");
  }

  async function openPrDrawer(repo, number) {
    const token = ++reqSeq.drawer;
    openDrawerShell(`Pull Request · ${repo}`, `#${number}`);
    try {
      const [owner, name] = repo.split("/");
      const path = `/api/prs/${encodeURIComponent(owner)}/${encodeURIComponent(name)}/${encodeURIComponent(number)}`;
      const data = await apiJson(path);
      if (token !== reqSeq.drawer) return;
      state.drawer = { type: "pr", data, tab: "summary" };
      $("drawer-title").textContent = `#${data.pr.number} ${data.pr.title || ""}`;
      const link = $("drawer-ext-link");
      const safe = safeUrl(data.pr.url);
      if (safe) {
        link.href = safe;
        link.classList.remove("hidden");
      }
      if (jobActions) await refreshDrawerStatus(state.drawer);
      else renderPrDrawer();
    } catch (err) {
      if (token !== reqSeq.drawer) return;
      $("drawer-body").innerHTML = `<div class="empty-state">Could not load PR details: ${esc(err.message)}</div>`;
    }
  }

  async function refreshDrawerStatus(drawer) {
    if (drawer.checking) return;
    drawer.checking = true;
    drawer.syncNote = "Checking GitHub…";
    renderPrDrawer();
    const pr = drawer.data.pr;
    try {
      const status = await syncPrStatus(pr.repo, pr.number);
      if (state.drawer !== drawer) return;
      Object.assign(pr, status);
      drawer.syncNote = pr.status_checked_at ? `Checked ${fmtClock(pr.status_checked_at)}` : "";
      refreshActiveView();
    } catch {
      drawer.syncNote = "Could not refresh from GitHub. Showing saved status.";
    } finally {
      drawer.checking = false;
      if (state.drawer === drawer) renderPrDrawer();
    }
  }

  function renderPrDrawer() {
    const { data, tab } = state.drawer;
    const pr = data.pr;
    const d = data.details;
    const tabs = [
      { id: "summary", label: "Summary & Packages" },
      { id: "verify", label: "Verify Output" },
      { id: "transcript", label: "Agent Transcript" },
      { id: "activity", label: `Comments & Runs (${(data.comments || []).length + (data.attempts || []).length})` },
    ];
    $("drawer-tabs").innerHTML = tabs.map((t) =>
      `<button class="drawer-tab ${tab === t.id ? "active" : ""}" data-dtab="${t.id}" type="button">${esc(t.label)}</button>`
    ).join("");

    if (tab === "summary") {
      const updates = Array.isArray(d?.updates) ? d.updates : [];
      $("drawer-body").innerHTML = `
        <dl class="spec-list">
          <div class="spec-row"><dt class="spec-key">Status</dt><dd class="spec-val">${stamp(pr.state)} ${tierStamp(pr.tier)} ${ciStamp(pr.checks_state)} ${esc(state.drawer.syncNote || "")}</dd></div>
          <div class="spec-row"><dt class="spec-key">Branch</dt><dd class="spec-val mono">${esc(pr.branch || "—")}</dd></div>
          <div class="spec-row"><dt class="spec-key">Model</dt><dd class="spec-val mono">${esc(d?.model || "not recorded")}</dd></div>
          <div class="spec-row"><dt class="spec-key">Ref / Mergeable</dt><dd class="spec-val mono">${esc(d?.ref_id || "—")} · ${esc(pr.mergeable || "?")}</dd></div>
        </dl>
        ${d?.agent_notes ? `<div><h3 class="drawer-section-label">Agent Notes</h3>${proseBox(d.agent_notes)}</div>` : ""}
        <div>
          <h3 class="drawer-section-label">Updated Packages (${updates.length})</h3>
          ${updates.length ? `
            <div class="table-sheet"><table class="data-table">
              <thead><tr><th>Package</th><th>Manifest</th><th>Change</th></tr></thead>
              <tbody>
                ${updates.map((u) => {
                  const text = typeof u === "string" ? u : `${u.name || ""}`;
                  const manifest = typeof u === "object" ? (u.manifest || "") : "";
                  const change = typeof u === "object" ? `${u.current || "?"} → ${u.latest || "?"}` : "";
                  return `<tr><td class="mono">${esc(text)}</td><td class="mono">${esc(manifest)}</td><td class="mono">${esc(change)}</td></tr>`;
                }).join("")}
              </tbody>
            </table></div>
          ` : `<div class="empty-state">No package metadata stored for this PR.</div>`}
        </div>
      `;
    } else if (tab === "verify") {
      $("drawer-body").innerHTML = d?.verify_output
        ? `<h3 class="drawer-section-label">Local Verification Output</h3><pre class="code-block">${esc(d.verify_output)}</pre>`
        : `<div class="empty-state">No verification output stored for this PR.</div>`;
    } else if (tab === "transcript") {
      $("drawer-body").innerHTML = d?.transcript
        ? `<h3 class="drawer-section-label">Agent Transcript</h3><pre class="code-block">${esc(d.transcript)}</pre>`
        : `<div class="empty-state">No agent transcript stored for this PR.</div>`;
    } else {
      const comments = data.comments || [];
      const attempts = data.attempts || [];
      $("drawer-body").innerHTML = `
        <div>
          <h3 class="drawer-section-label">Processed Review Comments (${comments.length})</h3>
          ${comments.length ? `<div class="entry-stack">${comments.map((c) => `
            <div class="entry-item">
              <div class="cell-sub mono">Comment ${esc(c.comment_id)} · ${esc(fmtDateTime(c.processed_at || c.created_at))}</div>
              <div>${esc(c.outcome || "processed")}</div>
            </div>
          `).join("")}</div>` : `<div class="empty-state">No review comments handled yet.</div>`}
        </div>
        <div>
          <h3 class="drawer-section-label">Related Runs (${attempts.length})</h3>
          ${attempts.length ? `<div class="entry-stack">${attempts.map((a) => `
            <div class="entry-item">
              <div class="entry-item-head">
                <div class="cell-row">${attemptStamp(a.status)} <span class="cell-sub mono">${esc(a.stage)} · ${esc(fmtDateTime(a.started_at))}</span></div>
                ${a.has_pi_stream ? `<button class="inline-action" data-toggle-drawer-attempt-pi="${esc(a.id)}" type="button">${state.drawerExpandedAttemptPi.has(a.id) ? "Hide Pi timeline" : "Inspect Pi timeline →"}</button>` : ""}
              </div>
              <div class="mono" style="font-size:12px">${esc(a.detail || "—")}</div>
              ${a.has_pi_stream && state.drawerExpandedAttemptPi.has(a.id) ? renderPersistedPiTimeline(a.id, `drawer-${a.id}`) : ""}
            </div>
          `).join("")}</div>` : `<div class="empty-state">No related runs recorded.</div>`}
        </div>
      `;
    }
  }

  async function openRepoDrawer(repo) {
    if (!repo || !repo.includes("/")) return;
    const token = ++reqSeq.drawer;
    openDrawerShell("Repository", repo, `https://github.com/${repo}`);
    try {
      const [owner, name] = repo.split("/");
      const data = await apiJson(`/api/repos/${encodeURIComponent(owner)}/${encodeURIComponent(name)}`);
      if (token !== reqSeq.drawer) return;
      state.drawer = { type: "repo", data, tab: "deps" };
      renderRepoDrawer();
    } catch (err) {
      if (token !== reqSeq.drawer) return;
      $("drawer-body").innerHTML = `<div class="empty-state">Could not load repository details: ${esc(err.message)}</div>`;
    }
  }

  function renderRepoDrawer() {
    const { data, tab } = state.drawer;
    const r = data.repo;
    const deps = data.deps || [];
    const setup = data.setup;
    const jobs = data.jobs || [];
    const prs = data.prs || [];
    const attempts = data.attempts || [];
    const events = data.events || [];

    const tabs = [
      { id: "deps", label: `Outdated (${deps.length})` },
      { id: "runs", label: "Scheduled runs" },
      { id: "setup", label: "Build Recipe" },
      { id: "work", label: `Queue & PRs (${jobs.length + prs.length})` },
      { id: "history", label: `History (${attempts.length})` },
    ];
    $("drawer-tabs").innerHTML = tabs.map((t) =>
      `<button class="drawer-tab ${tab === t.id ? "active" : ""}" data-dtab="${t.id}" type="button">${esc(t.label)}</button>`
    ).join("");

    if (tab === "deps") {
      $("drawer-body").innerHTML = `
        <dl class="spec-list">
          <div class="spec-row"><dt class="spec-key">Scope</dt><dd class="spec-val">${r.in_scope ? stamp("in scope", "ok") : stamp("excluded", "muted")} ${esc(r.scope_reason || "")}</dd></div>
          <div class="spec-row"><dt class="spec-key">Branch / Scan</dt><dd class="spec-val mono">${esc(r.default_branch || "—")} · ${esc(r.last_scan_at ? fmtRelative(r.last_scan_at) : "never scanned")}</dd></div>
        </dl>
        <div>
          <h3 class="drawer-section-label">Outdated Dependencies (${deps.length})</h3>
          ${deps.length ? `
            <div class="table-sheet"><table class="data-table">
              <thead><tr><th>Package</th><th>Manifest</th><th>Version</th><th>Kind</th></tr></thead>
              <tbody>
                ${deps.map((d) => {
                  const tone = d.bump_kind === "major" ? "warn" : d.bump_kind === "minor" ? "info" : "ok";
                  return `
                    <tr>
                      <td>
                        <div class="mono" style="font-weight:500">${esc(d.name)}</div>
                        <div class="cell-sub">${esc(d.ecosystem)} · ${esc(d.action || "manifest")}</div>
                      </td>
                      <td class="mono" style="font-size:12px">${esc(d.manifest)}</td>
                      <td class="mono" style="font-size:12px">${esc(d.current || "?")} → <strong>${esc(d.latest || "?")}</strong></td>
                      <td>${stamp(d.bump_kind || "update", tone)}</td>
                    </tr>
                  `;
                }).join("")}
              </tbody>
            </table></div>
          ` : `<div class="empty-state">No outdated dependencies detected.</div>`}
        </div>
      `;
    } else if (tab === "runs") {
      const drawer = state.drawer;
      const root = document.createElement("section");
      $("drawer-body").replaceChildren(root);
      const repoRuns = window.SadocRuns.init(root, r.repo, apiJson, esc,
        () => root.isConnected && state.drawer === drawer && drawer.tab === "runs");
      repoRuns.refresh();
    } else if (tab === "setup") {
      $("drawer-body").innerHTML = setup ? `
        <dl class="spec-list">
          <div class="spec-row"><dt class="spec-key">Status</dt><dd class="spec-val">${setupStamp(setup.status)}</dd></div>
          <div class="spec-row"><dt class="spec-key">Updated</dt><dd class="spec-val mono">${esc(fmtDateTime(setup.updated_at))}</dd></div>
        </dl>
        ${setup.setup_command ? `<div><h3 class="drawer-section-label">Setup Command</h3><pre class="code-block">${esc(setup.setup_command)}</pre></div>` : ""}
        ${setup.verify_command ? `<div><h3 class="drawer-section-label">Verify Command</h3><pre class="code-block">${esc(setup.verify_command)}</pre></div>` : ""}
        ${setup.notes ? `<div><h3 class="drawer-section-label">Notes</h3>${proseBox(setup.notes)}</div>` : ""}
        ${setup.diagnostics ? `<div><h3 class="drawer-section-label">Diagnostics</h3><pre class="code-block">${esc(setup.diagnostics)}</pre></div>` : ""}
        ${setup.verify_output ? `<div><h3 class="drawer-section-label">Last Verify Output</h3><pre class="code-block">${esc(setup.verify_output)}</pre></div>` : ""}
      ` : `<div class="empty-state">No build recipe discovered yet for this repository.</div>`;
    } else if (tab === "work") {
      $("drawer-body").innerHTML = `
        <div>
          <h3 class="drawer-section-label">Queued Jobs (${jobs.length})</h3>
          ${jobs.length ? `<div class="entry-stack">${jobs.map((j) => `
            <div class="entry-item">
              <div class="entry-item-head">
                <div class="cell-row">${kindStamp(j.kind, j.priority_label)} ${jobStatusStamp(j.status)}</div>
                <span class="mono cell-sub">due ${esc(fmtRelative(j.due))} · est ${esc(fmtDuration(j.estimate))}</span>
              </div>
              <div class="cell-sub">${esc(j.reason)}</div>
              ${payloadChips(j.payload)}
            </div>
          `).join("")}</div>` : `<div class="empty-state">No jobs queued for this repository.</div>`}
        </div>
        <div>
          <h3 class="drawer-section-label">Pull Requests (${prs.length})</h3>
          ${prs.length ? `<div class="entry-stack">${prs.map((p) => `
            <div class="entry-item clickable" data-open-pr="${esc(p.repo)}" data-pr-num="${esc(p.number)}" role="button" tabindex="0">
              <div class="entry-item-head">
                <div class="cell-row">${tierStamp(p.tier)} <strong class="mono">#${esc(p.number)}</strong> <span>${esc(p.title || "")}</span></div>
                ${ciStamp(p.checks_state)}
              </div>
            </div>
          `).join("")}</div>` : `<div class="empty-state">No pull requests recorded for this repository.</div>`}
        </div>
      `;
    } else {
      $("drawer-body").innerHTML = `
        <div>
          <h3 class="drawer-section-label">Recent Runs (${attempts.length})</h3>
          ${attempts.length ? `<div class="entry-stack">${attempts.map((a) => `
            <div class="entry-item">
              <div class="entry-item-head">
                <div class="cell-row">${attemptStamp(a.status)} <span class="cell-sub mono">${esc(a.stage)} · ${esc(fmtDateTime(a.started_at))}</span></div>
                ${a.has_pi_stream ? `<button class="inline-action" data-toggle-drawer-attempt-pi="${esc(a.id)}" type="button">${state.drawerExpandedAttemptPi.has(a.id) ? "Hide Pi timeline" : "Inspect Pi timeline →"}</button>` : ""}
              </div>
              <div class="mono" style="font-size:12px">${esc(a.detail || "—")}</div>
              ${a.has_pi_stream && state.drawerExpandedAttemptPi.has(a.id) ? renderPersistedPiTimeline(a.id, `drawer-${a.id}`) : ""}
            </div>
          `).join("")}</div>` : `<div class="empty-state">No runs yet.</div>`}
        </div>
        <div>
          <h3 class="drawer-section-label">Recent Events (${events.length})</h3>
          ${events.length ? `<div class="entry-stack">${events.map((e) => `
            <div class="entry-item">
              <div class="cell-sub mono">${esc(fmtDateTime(e.ts))} · ${esc(e.level || "info")}</div>
              <div class="mono" style="font-size:12px">${esc(e.message)}</div>
            </div>
          `).join("")}</div>` : `<div class="empty-state">No events recorded.</div>`}
        </div>
      `;
    }
  }

  function syncActiveStepFromPi() {
    const pi = state.pi;
    if (!pi || !pi.status_detail) return;
    if (state.overview && state.overview.active_job) {
      const prefix = pi.stage ? `[${pi.stage}] ` : "";
      const step = `${prefix}${pi.status_detail.split("\n")[0]}`.slice(0, 200);
      state.overview.active_job.step = step;
      const stepEl = document.querySelector(".dispatch-step");
      if (stepEl) stepEl.textContent = step;
    }
  }

  function patchPiDeltaDom(item) {
    renderOverviewPi();
    renderLiveTaskBar();
    if (state.view !== "logs" || state.filters.activityTab !== "console") return;
    if (state.filters.activitySearch.trim()) {
      renderPiStream();
      return;
    }
    if (item.kind === "thinking" && !state.showReasoning) return;
    const container = $("pi-stream-output");
    const itemEl = container && typeof container.querySelector === "function"
      ? container.querySelector(`[data-pi-item="${item.id}"]`)
      : null;
    if (!itemEl) {
      renderPiStream();
      return;
    }
    if (item.kind === "tool") {
      const outEl = itemEl.querySelector(".pi-tool-output");
      if (!outEl) {
        renderPiStream();
        return;
      }
      outEl.textContent = item.output || "";
      if (state.autoscroll) outEl.scrollTop = outEl.scrollHeight;
    } else {
      const bodyEl = itemEl.querySelector(".pi-item-body");
      if (!bodyEl) {
        renderPiStream();
        return;
      }
      bodyEl.textContent = item.text || "";
    }
    if (state.autoscroll) container.scrollTop = container.scrollHeight;
  }

  function applyPiEvent(evData) {
    if (!evData || typeof evData !== "object") return;
    const action = evData.action || "";
    const incomingSeq = Number(evData.seq || 0);
    const isFullReplace = action === "snapshot" || action === "reset";
    if (!isFullReplace && incomingSeq && state.pi && incomingSeq <= (state.pi.seq || 0)) return;

    if (action === "reset") {
      reqSeq.live += 1;
      state.piResyncPending = false;
      state.sseReconnecting = false;
      state.toggledPiItems.clear();
      state.pi = normalizePiState(evData.state);
      if (incomingSeq) state.pi.seq = Math.max(state.pi.seq, incomingSeq);
      renderLivePi();
      syncActiveStepFromPi();
      return;
    }
    if (action === "snapshot") {
      const incomingInstance = evData.state?.instance_id || evData.instance_id || null;
      const instanceChanged = Boolean(
        incomingInstance && state.pi?.instance_id && incomingInstance !== state.pi.instance_id
      );
      reqSeq.live += 1;
      state.piResyncPending = false;
      state.sseReconnecting = false;
      if (instanceChanged) state.toggledPiItems.clear();
      state.pi = normalizePiState(evData.state);
      if (incomingSeq) state.pi.seq = Math.max(state.pi.seq, incomingSeq);
      renderLivePi();
      syncActiveStepFromPi();
      return;
    }

    if (!state.pi) state.pi = normalizePiState(null);
    const prevSeq = state.pi.seq || 0;
    if (incomingSeq && prevSeq && incomingSeq > prevSeq + 1) {
      resyncLivePi();
      return;
    }

    let deltaTarget = null;
    if (action === "item_delta") {
      deltaTarget = state.pi.items.find((it) => it.id === evData.item_id) || null;
      if (!deltaTarget) {
        resyncLivePi();
        return;
      }
    }

    if (evData.header && typeof evData.header === "object") {
      Object.assign(state.pi, evData.header);
    }
    if (incomingSeq) state.pi.seq = incomingSeq;
    state.pi.has_data = true;

    if (action === "status") {
      renderOverviewPi();
      if (state.view === "logs" && state.filters.activityTab === "console") {
        renderLiveTaskBar();
        updateLogsTopbarSub();
      }
      syncActiveStepFromPi();
      return;
    }

    if (action === "item_start" && evData.item) {
      const idx = state.pi.items.findIndex((it) => it.id === evData.item.id);
      if (idx >= 0) state.pi.items[idx] = evData.item;
      else state.pi.items.push(evData.item);
      if (state.pi.items.length > 80) state.pi.items.splice(0, state.pi.items.length - 80);
      renderLivePi();
      syncActiveStepFromPi();
      return;
    }

    if (action === "item_end" && evData.item) {
      const idx = state.pi.items.findIndex((it) => it.id === evData.item.id);
      if (idx >= 0) state.pi.items[idx] = evData.item;
      else state.pi.items.push(evData.item);
      if (state.pi.items.length > 80) state.pi.items.splice(0, state.pi.items.length - 80);
      renderLivePi();
      syncActiveStepFromPi();
      return;
    }

    if (action === "item_delta" && deltaTarget) {
      const wasTruncated = Boolean(deltaTarget.truncated);
      if (evData.delta) {
        const combined = (deltaTarget.text || "") + evData.delta;
        if (combined.length > 24000) {
          deltaTarget.text = combined.slice(-24000);
          deltaTarget.truncated = true;
        } else {
          deltaTarget.text = combined;
        }
      }
      if (evData.truncated) deltaTarget.truncated = true;
      if (evData.output !== undefined) deltaTarget.output = evData.output;
      if (!wasTruncated && deltaTarget.truncated) renderLivePi();
      else patchPiDeltaDom(deltaTarget);
      syncActiveStepFromPi();
    }
  }

  // ---- SSE LIVE STREAM ----
  function recordStreamError(kind, err) {
    const detail = err && err.message ? `${err.name || "Error"}: ${err.message}` : "invalid event payload";
    console.warn(`SSE ${kind} message dropped:`, detail);
    state.logs.push({
      ts: Date.now() / 1000,
      level: "error",
      message: `SSE ${kind} message dropped (${detail})`,
    });
    if (state.logs.length > 600) state.logs.splice(0, state.logs.length - 600);
    $("nav-count-logs").textContent = state.logs.length;
    renderOverviewLogs();
    if (state.view === "logs" && state.filters.activityTab === "console") {
      renderConsole();
    }
  }

  function connectSSE() {
    if (state.authRequired) return;
    if (state.eventSource) state.eventSource.close();
    const conn = $("conn-indicator");
    if (!livePreviews) {
      conn.dataset.state = "disabled";
      $("conn-label").textContent = "Live previews off";
      return;
    }
    conn.dataset.state = "connecting";
    $("conn-label").textContent = "Connecting";

    const es = new EventSource(`/api/stream?since=${state.lastLogSeq}`);
    state.eventSource = es;

    es.onopen = () => {
      conn.dataset.state = "live";
      $("conn-label").textContent = "Live";
    };

    es.addEventListener("state", (ev) => {
      try {
        const snap = JSON.parse(ev.data);
        if (state.overview) {
          const prevStarted = state.overview.service?.started_at;
          const nextStarted = snap.started_at;
          const restarted = Boolean(prevStarted && nextStarted && nextStarted !== prevStarted);
          state.overview.service = { ...state.overview.service, ...snap };
          state.overview.active_job = snap.active_job;
          if (restarted) {
            reqSeq.live += 1;
            state.piResyncPending = false;
            state.sseReconnecting = false;
            state.lastLogSeq = 0;
            state.toggledPiItems.clear();
            state.attemptPiStreams.clear();
            state.pi = normalizePiState(null);
          }
          renderChrome(state.overview);
          renderDispatch(state.overview);
          if (restarted) renderLivePi();
          else renderOverviewPi();
          if (state.view === "logs" && state.filters.activityTab === "console" && !restarted) {
            renderLiveTaskBar();
          }
        }
        scheduleRefresh(350);
      } catch (err) {
        recordStreamError("state", err);
      }
    });

    es.addEventListener("log", (ev) => {
      try {
        const entry = JSON.parse(ev.data);
        if (entry.seq && entry.seq <= state.lastLogSeq) return;
        state.lastLogSeq = Math.max(state.lastLogSeq, entry.seq || 0);
        state.logs.push(entry);
        if (state.logs.length > 600) state.logs.splice(0, state.logs.length - 600);
        $("nav-count-logs").textContent = state.logs.length;
        if (state.overview && state.overview.active_job && entry.message) {
          state.overview.active_job.step = entry.message.split("\n")[0].slice(0, 200);
          const stepEl = document.querySelector(".dispatch-step");
          if (stepEl && state.overview.active_job) stepEl.textContent = state.overview.active_job.step;
        }
        renderOverviewLogs();
        if (state.view === "logs" && state.filters.activityTab === "console") {
          renderConsole();
        }
      } catch (err) {
        recordStreamError("log", err);
      }
    });

    es.addEventListener("pi", (ev) => {
      try {
        applyPiEvent(JSON.parse(ev.data));
      } catch (err) {
        recordStreamError("pi", err);
      }
    });

    es.onerror = () => {
      state.sseReconnecting = true;
      conn.dataset.state = "reconnecting";
      $("conn-label").textContent = "Reconnecting…";
    };
  }

  function debounce(fn, ms = 200) {
    let timer = null;
    return () => {
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => {
        timer = null;
        fn();
      }, ms);
    };
  }

  let debounceTimer = null;
  function scheduleRefresh(ms = 400) {
    if (debounceTimer) clearTimeout(debounceTimer);
    debounceTimer = setTimeout(() => {
      debounceTimer = null;
      refreshActiveView({ forceMetrics: true });
    }, ms);
  }

  // ---- VIEW SWITCHING & EVENTS ----
  const VIEW_ORDER = ["overview", "queue", "prs", "repos", "logs", "config", "runs"];
  const VIEW_TITLES = {
    overview: "Ledger",
    queue: "Queue",
    prs: "Pull Requests",
    repos: "Repositories",
    logs: "Chronicle",
    config: "Configuration",
    runs: "Runs",
  };

  function switchView(view, subtab = null) {
    if (state.view !== view) {
      closeDrawer();
      if (state.view === "runs") runsView?.leave();
    }
    state.view = view;
    document.querySelectorAll(".index-tab").forEach((b) => {
      const isActive = b.dataset.view === view;
      b.classList.toggle("active", isActive);
      if (isActive) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });
    document.querySelectorAll(".view").forEach((s) =>
      s.classList.toggle("active", s.id === `view-${view}`)
    );
    const titleEl = $("view-title");
    if (titleEl) titleEl.textContent = VIEW_TITLES[view] || view;
    if (view === "logs" && subtab) setActivityTab(subtab);
    renderActiveCharts({ force: true });
    refreshActiveView();
  }

  function setActivityTab(tab) {
    state.filters.activityTab = tab;
    document.querySelectorAll("#activity-tabs .filter-tab").forEach((b) =>
      b.classList.toggle("active", b.dataset.atab === tab)
    );
    ["console", "events", "attempts", "notifications"].forEach((t) => {
      $(`panel-${t}`).classList.toggle("hidden", t !== tab);
    });
    $("log-level-filter").classList.toggle("hidden", !["console", "events"].includes(tab));
    $("attempt-status-filter").classList.toggle("hidden", tab !== "attempts");
    $("log-reasoning-btn").classList.toggle("hidden", tab !== "console");
    $("log-autoscroll-btn").classList.toggle("hidden", tab !== "console");
    $("activity-search").classList.toggle("hidden", tab === "notifications");
    refreshActivitySubtab();
  }

  function bindEvents() {
    document.querySelectorAll(".index-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    $("refresh-btn").addEventListener("click", manualRefresh);
    $("drawer-close").addEventListener("click", closeDrawer);
    $("drawer-backdrop").addEventListener("click", closeDrawer);

    $("auth-reload").addEventListener("click", () => window.location.reload());
    const authForm = $("auth-form");
    if (authForm) {
      let authPending = false;
      let authSeq = 0;
      const tokenInput = $("auth-token-input");
      const submitBtn = authForm.querySelector('button[type="submit"]');
      authForm.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        if (authPending) return;
        const token = tokenInput.value.trim();
        if (!token) return;
        authPending = true;
        const seq = ++authSeq;
        tokenInput.disabled = true;
        if (submitBtn) submitBtn.disabled = true;
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(new Error("Auth timed out")), 15000);
        try {
          const resp = await fetch("/api/auth", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ token }),
            signal: controller.signal,
          });
          if (seq !== authSeq) return;
          if (!resp.ok) {
            if (resp.status === 401 && !resp.headers.get("Content-Type")?.includes("application/json")) {
              handleUnauthorized(resp);
            } else if (resp.status === 401 || resp.status === 403) {
              showAuthGate("Invalid access token.");
            } else if (resp.status === 429) {
              showAuthGate("Too many failed attempts. Wait a minute and try again.");
            } else {
              showAuthGate(`Sign-in failed: server returned HTTP ${resp.status}.`);
            }
            return;
          }
          hideAuthGate();
          await Promise.all([refreshActiveView(), refreshLive()]);
          connectSSE();
        } catch (err) {
          if (seq !== authSeq) return;
          showAuthGate(`Sign-in failed: ${err.message}`);
        } finally {
          clearTimeout(timer);
          authPending = false;
          tokenInput.disabled = false;
          if (submitBtn) submitBtn.disabled = false;
        }
      });
    }

    const latestRun = new WeakMap();
    async function requestRun(button) {
      const action = button.dataset.run;
      const status = $(button.closest("#view-queue") ? "queue-run-status" : "repo-run-status");
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 15000);
      latestRun.set(status, controller);
      button.disabled = true;
      status.textContent = "Requesting run…";
      try {
        const response = await fetch("/api/run", {
          method: "POST",
          signal: controller.signal,
          headers: { "Content-Type": "application/json", "X-Sadoc-Action": "run" },
          body: JSON.stringify({ action, key: button.dataset.key }),
        });
        if (response.status === 401) {
          handleUnauthorized(response);
          throw new Error("Authentication required");
        }
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Request failed");
        if (latestRun.get(status) === controller) {
          status.textContent = `Request accepted · ${result.queued}`;
        }
      } catch (error) {
        if (latestRun.get(status) === controller) {
          status.textContent = controller.signal.aborted ? "Request timed out. Check the queue for its status." : error.message;
        }
      } finally {
        clearTimeout(timer);
        button.disabled = false;
      }
    }

    function activateElement(target) {
      const run = target.closest("[data-run]");
      if (run) {
        requestRun(run);
        return;
      }
      if (target.closest("[data-stop]")) return;

      const jump = target.closest("[data-jump]");
      if (jump) {
        const dest = jump.dataset.jump;
        if (dest === "attempts") switchView("logs", "attempts");
        else if (dest === "logs") switchView("logs", "console");
        else switchView(dest);
        return;
      }

      const wireBtn = target.closest("[data-wiremode]");
      if (wireBtn) {
        state.wireMode = wireBtn.dataset.wiremode || "split";
        localStorage.setItem("sadoc-wire-mode", state.wireMode);
        renderLiveTaskBar();
        return;
      }

      const piToggle = target.closest("[data-toggle-pi-item]");
      if (piToggle) {
        const itemId = Number(piToggle.dataset.togglePiItem);
        if (state.toggledPiItems.has(itemId)) state.toggledPiItems.delete(itemId);
        else state.toggledPiItems.add(itemId);
        renderPiStream();
        return;
      }

      const attPiToggle = target.closest("[data-toggle-attempt-pi-item]");
      if (attPiToggle) {
        const toggleKey = attPiToggle.dataset.toggleAttemptPiItem || "";
        if (toggleKey) {
          if (state.toggledAttemptPiItems.has(toggleKey)) state.toggledAttemptPiItems.delete(toggleKey);
          else state.toggledAttemptPiItems.add(toggleKey);
          if (state.view === "logs" && state.filters.activityTab === "attempts" && state.attempts) {
            renderAttempts(state.attempts);
          }
          if (state.drawer?.type === "pr") renderPrDrawer();
          else if (state.drawer?.type === "repo") renderRepoDrawer();
        }
        return;
      }

      const drawerPiBtn = target.closest("[data-toggle-drawer-attempt-pi]");
      if (drawerPiBtn) {
        const id = Number(drawerPiBtn.dataset.toggleDrawerAttemptPi);
        if (id) {
          if (state.drawerExpandedAttemptPi.has(id)) {
            state.drawerExpandedAttemptPi.delete(id);
          } else {
            state.drawerExpandedAttemptPi.add(id);
            loadAttemptPiStream(id);
          }
          if (state.drawer?.type === "pr") renderPrDrawer();
          else if (state.drawer?.type === "repo") renderRepoDrawer();
        }
        return;
      }

      const dtab = target.closest("[data-dtab]");
      if (dtab && state.drawer) {
        state.drawer.tab = dtab.dataset.dtab;
        if (state.drawer.type === "pr") renderPrDrawer();
        else renderRepoDrawer();
        return;
      }

      const prEl = target.closest("[data-open-pr]");
      if (prEl) {
        openPrDrawer(prEl.dataset.openPr, Number(prEl.dataset.prNum));
        return;
      }

      const repoEl = target.closest("[data-open-repo]");
      if (repoEl && repoEl.dataset.openRepo) {
        openRepoDrawer(repoEl.dataset.openRepo);
        return;
      }

      const attEl = target.closest("[data-toggle-attempt]");
      if (attEl) {
        const id = Number(attEl.dataset.toggleAttempt);
        if (state.expandedAttempts.has(id)) {
          state.expandedAttempts.delete(id);
        } else {
          state.expandedAttempts.add(id);
          const attempt = (state.attempts?.items || []).find((row) => row.id === id);
          if (attempt?.has_pi_stream) {
            loadAttemptPiStream(id, { force: attempt.status === "running" });
          }
        }
        if (state.attempts) renderAttempts(state.attempts);
      }
    }

    document.body.addEventListener("click", (ev) => activateElement(ev.target));
    document.body.addEventListener("keydown", (ev) => {
      if (ev.key !== "Enter" && ev.key !== " ") return;
      const interactive = ev.target.closest('.clickable[role="button"]');
      if (!interactive || ev.target !== interactive) return;
      ev.preventDefault();
      activateElement(interactive);
    });

    const debouncedQueue = debounce(refreshQueue, 200);
    const debouncedPrs = debounce(refreshPrs, 200);
    const debouncedRepos = debounce(refreshRepos, 200);
    const debouncedActivity = debounce(refreshActivitySubtab, 200);
    const debouncedChartsResize = debounce(() => renderActiveCharts({ force: true }), 150);
    if (typeof window.addEventListener === "function") {
      window.addEventListener("resize", debouncedChartsResize);
    }

    // Queue filters
    $("queue-status-chips").addEventListener("click", (ev) => {
      const chip = ev.target.closest("[data-qstatus]");
      if (!chip) return;
      state.filters.queueStatus = chip.dataset.qstatus;
      $("queue-status-chips").querySelectorAll(".filter-tab").forEach((c) => c.classList.toggle("active", c === chip));
      refreshQueue();
    });
    $("queue-kind-seg").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-qkind]");
      if (!btn) return;
      state.filters.queueKind = btn.dataset.qkind;
      $("queue-kind-seg").querySelectorAll(".kind-btn").forEach((b) => b.classList.toggle("active", b === btn));
      refreshQueue();
    });
    $("queue-search").addEventListener("input", (ev) => {
      state.filters.queueSearch = ev.target.value;
      debouncedQueue();
    });

    // PR filters
    $("pr-state-chips").addEventListener("click", (ev) => {
      const chip = ev.target.closest("[data-prstate]");
      if (!chip) return;
      state.filters.prState = chip.dataset.prstate;
      $("pr-state-chips").querySelectorAll(".filter-tab").forEach((c) => c.classList.toggle("active", c === chip));
      refreshPrs();
    });
    $("pr-search").addEventListener("input", (ev) => {
      state.filters.prSearch = ev.target.value;
      debouncedPrs();
    });

    // Repo filters
    $("repo-scope-chips").addEventListener("click", (ev) => {
      const chip = ev.target.closest("[data-rscope]");
      if (!chip) return;
      state.filters.repoScope = chip.dataset.rscope;
      $("repo-scope-chips").querySelectorAll(".filter-tab").forEach((c) => c.classList.toggle("active", c === chip));
      refreshRepos();
    });
    $("repo-sort").addEventListener("change", (ev) => {
      state.filters.repoSort = ev.target.value;
      if (state.repos) renderRepos(state.repos);
    });
    $("repo-search").addEventListener("input", (ev) => {
      state.filters.repoSearch = ev.target.value;
      debouncedRepos();
    });

    // Chronicle filters
    $("activity-tabs").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-atab]");
      if (btn) setActivityTab(btn.dataset.atab);
    });
    $("log-level-filter").addEventListener("change", (ev) => {
      state.filters.logLevel = ev.target.value;
      refreshActivitySubtab();
    });
    $("attempt-status-filter").addEventListener("change", (ev) => {
      state.filters.attemptStatus = ev.target.value;
      refreshActivitySubtab();
    });
    $("activity-search").addEventListener("input", (ev) => {
      state.filters.activitySearch = ev.target.value;
      debouncedActivity();
    });
    $("log-reasoning-btn").addEventListener("click", () => {
      state.showReasoning = !state.showReasoning;
      localStorage.setItem("sadoc-wire-reasoning", state.showReasoning ? "on" : "off");
      $("log-reasoning-btn").textContent = `Reasoning: ${state.showReasoning ? "On" : "Off"}`;
      renderPiStream();
    });
    $("log-autoscroll-btn").addEventListener("click", () => {
      state.autoscroll = !state.autoscroll;
      $("log-autoscroll-btn").textContent = `Auto-scroll: ${state.autoscroll ? "On" : "Off"}`;
      if (state.autoscroll) renderConsole();
    });

    // Keyboard shortcuts
    document.addEventListener("keydown", (ev) => {
      if (state.authRequired) return;
      if (ev.key === "Escape") {
        closeDrawer();
        return;
      }
      if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
      if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
      if (ev.key === "/") {
        ev.preventDefault();
        const searchMap = { queue: "queue-search", prs: "pr-search", repos: "repo-search", logs: "activity-search" };
        const el = $(searchMap[state.view]);
        if (el && !el.classList.contains("hidden")) el.focus();
      } else if (ev.key === "r") {
        manualRefresh();
      } else if (ev.key >= "1" && ev.key <= "7") {
        const nextView = VIEW_ORDER[Number(ev.key) - 1];
        if (nextView) switchView(nextView);
      }
    });
  }

  // Live 1s elapsed timer tick for active job & uptime
  function startTicker() {
    setInterval(() => {
      const active = state.overview?.active_job;
      if (active && active.started_at) {
        const el = $("hero-elapsed");
        if (el) el.textContent = fmtDuration(Date.now() / 1000 - active.started_at);
      }
      const started = state.overview?.service?.started_at;
      if (started) {
        $("service-uptime").textContent = fmtDuration(Date.now() / 1000 - started);
      }
      const pi = state.pi;
      if (pi && pi.active && pi.started_at) {
        const piEl = $("pi-elapsed");
        if (piEl) piEl.textContent = fmtDuration(Date.now() / 1000 - pi.started_at);
      } else if ((!pi || !pi.has_data) && active && active.started_at) {
        const piEl = $("pi-elapsed");
        if (piEl) piEl.textContent = fmtDuration(Date.now() / 1000 - active.started_at);
      }
      document.querySelectorAll("[data-tool-started]").forEach((el) => {
        const toolStarted = Number(el.dataset.toolStarted);
        if (toolStarted) el.textContent = fmtDuration(Date.now() / 1000 - toolStarted);
      });
    }, 1000);

    state.refreshTimer = setInterval(() => {
      if (!document.hidden) refreshActiveView();
    }, 10000);
  }

  async function boot() {
    initTheme();
    $("log-reasoning-btn").textContent = `Reasoning: ${state.showReasoning ? "On" : "Off"}`;
    bindEvents();
    await Promise.all([refreshActiveView(), refreshLive()]);
    connectSSE();
    startTicker();
  }

  boot();
})();
