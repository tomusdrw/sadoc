/* Pure-SVG time-series and breakdown charts for the Sadoc status UI.
 * Zero external dependencies; theme colors flow from CSS custom properties.
 */
((root) => {
  "use strict";

  const TONE_VAR = {
    ok: "var(--ok)",
    warn: "var(--warn)",
    danger: "var(--danger)",
    info: "var(--info)",
    violet: "var(--violet)",
    ochre: "var(--ochre)",
    spruce: "var(--spruce)",
    muted: "var(--ink-3)",
  };

  const RANGES = [
    { days: 1, label: "24h" },
    { days: 7, label: "7d" },
    { days: 14, label: "14d" },
    { days: 30, label: "30d" },
    { days: 90, label: "90d" },
  ];

  const hiddenSeries = new Set();

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toneColor(tone) {
    return TONE_VAR[tone] || TONE_VAR.spruce;
  }

  function fmtNum(val) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
    const n = Number(val);
    if (Number.isInteger(n)) return String(n);
    return n.toFixed(1);
  }

  function fmtDurShort(sec) {
    const s = Math.max(0, Math.round(Number(sec || 0)));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    const r = s % 60;
    if (m < 60) return r ? `${m}m ${r}s` : `${m}m`;
    const h = Math.floor(m / 60);
    const rm = m % 60;
    return rm ? `${h}h ${rm}m` : `${h}h`;
  }

  function niceTicks(maxVal, targetCount = 4) {
    const raw = Math.max(0, Number(maxVal) || 0);
    if (raw === 0) return { max: 4, ticks: [0, 1, 2, 3, 4] };
    const roughStep = raw / Math.max(1, targetCount);
    const mag = 10 ** Math.floor(Math.log10(roughStep));
    const norm = roughStep / mag;
    let niceNorm = 1;
    if (norm <= 1) niceNorm = 1;
    else if (norm <= 2) niceNorm = 2;
    else if (norm <= 2.5) niceNorm = 2.5;
    else if (norm <= 5) niceNorm = 5;
    else niceNorm = 10;
    const step = Math.max(1, Math.ceil(niceNorm * mag));
    const top = Math.max(step, Math.ceil(raw / step) * step);
    const ticks = [];
    for (let v = 0; v <= top + 1e-9; v += step) {
      ticks.push(Math.round(v));
    }
    if (ticks[ticks.length - 1] < top) ticks.push(top);
    return { max: ticks[ticks.length - 1], ticks };
  }

  function pickXTicks(points, maxTicks = 6) {
    const n = points.length;
    if (n === 0) return [];
    let raw;
    if (n <= maxTicks) {
      raw = points.map((_, i) => i);
    } else {
      const idxs = new Set([0, n - 1]);
      const stride = (n - 1) / (maxTicks - 1);
      for (let k = 1; k < maxTicks - 1; k++) {
        idxs.add(Math.round(k * stride));
      }
      raw = [...idxs].sort((a, b) => a - b);
    }
    // Deduplicate adjacent identical labels (e.g. 6h/12h buckets sharing a calendar date).
    const dedup = [];
    for (const idx of raw) {
      const lbl = points[idx]?.label || "";
      if (dedup.length && (points[dedup[dedup.length - 1]]?.label || "") === lbl) {
        if (idx === n - 1 && dedup.length > 1) {
          dedup[dedup.length - 1] = idx;
        }
        continue;
      }
      dedup.push(idx);
    }
    return dedup;
  }

  function isHidden(chartId, seriesKey) {
    return hiddenSeries.has(`${chartId}:${seriesKey}`);
  }

  function toggleSeries(chartId, seriesKey) {
    const id = `${chartId}:${seriesKey}`;
    if (hiddenSeries.has(id)) hiddenSeries.delete(id);
    else hiddenSeries.add(id);
  }

  function renderTimeSeriesSvg(cfg, width = 540) {
    const W = Math.max(260, Math.round(Number(width) || 540));
    const H = 186;
    const points = cfg.points || [];
    const n = points.length;
    const activeSeries = (cfg.series || []).filter((s) => !isHidden(cfg.id, s.key));
    const stacked = cfg.type === "stackedArea" || cfg.type === "stackedBar";
    const isBar = cfg.type === "stackedBar";

    if (!n) {
      return {
        svg: `<div class="chart-empty mono">No data in selected range.</div>`,
        meta: null,
      };
    }

    // Compute maximum Y across active series, optional overlay, and optional refLine.
    let rawMax = 0;
    const totals = new Array(n).fill(0);
    const validPoint = new Array(n).fill(false);

    for (let i = 0; i < n; i++) {
      const p = points[i];
      if (cfg.requireHasData && !p.has_data) continue;
      let sum = 0;
      let any = false;
      for (const s of activeSeries) {
        const v = p[s.key];
        if (v !== null && v !== undefined && Number.isFinite(Number(v))) {
          const num = Math.max(0, Number(v));
          any = true;
          if (stacked) sum += num;
          else if (num > rawMax) rawMax = num;
        }
      }
      if (cfg.overlay && !isHidden(cfg.id, cfg.overlay.key)) {
        const ov = p[cfg.overlay.key];
        if (ov !== null && ov !== undefined && Number.isFinite(Number(ov))) {
          any = true;
          rawMax = Math.max(rawMax, Math.max(0, Number(ov)));
        }
      }
      if (any) {
        validPoint[i] = true;
        totals[i] = sum;
        if (stacked && sum > rawMax) rawMax = sum;
      }
    }
    if (cfg.refLine && Number.isFinite(Number(cfg.refLine.value))) {
      rawMax = Math.max(rawMax, Number(cfg.refLine.value));
    }

    const { max: yMax, ticks: yTicks } = niceTicks(rawMax, 4);
    const pad = {
      top: 14,
      right: 14,
      bottom: 26,
      left: Math.max(34, String(yMax).length * 7 + 14),
    };
    const plotW = Math.max(80, W - pad.left - pad.right);
    const plotH = H - pad.top - pad.bottom;
    const yAt = (v) => pad.top + plotH - (Math.max(0, v) / yMax) * plotH;
    const xAt = (i) => {
      if (isBar) {
        return pad.left + ((i + 0.5) / n) * plotW;
      }
      if (n === 1) return pad.left + plotW / 2;
      return pad.left + (i / (n - 1)) * plotW;
    };

    const parts = [];
    // Horizontal grid & Y labels
    for (const tv of yTicks) {
      const y = yAt(tv).toFixed(1);
      parts.push(
        `<line class="chart-grid-line" x1="${pad.left}" y1="${y}" x2="${W - pad.right}" y2="${y}" />`
      );
      parts.push(
        `<text class="chart-axis-text" x="${pad.left - 7}" y="${Number(y) + 3.5}" text-anchor="end">${esc(tv)}</text>`
      );
    }

    // X axis labels — cap tick density to plot width and prevent edge collisions.
    const maxXTicks = Math.max(2, Math.min(n <= 14 ? 7 : 6, Math.floor(plotW / 68) + 1));
    const rawXTicks = pickXTicks(points, maxXTicks);
    const xTickIdxs = [];
    const minGapPx = 54;
    for (let k = 0; k < rawXTicks.length; k++) {
      const idx = rawXTicks[k];
      const x = xAt(idx);
      const isLast = k === rawXTicks.length - 1;
      if (xTickIdxs.length) {
        const prevX = xAt(xTickIdxs[xTickIdxs.length - 1]);
        if (x - prevX < minGapPx) {
          if (isLast && xTickIdxs.length > 1) {
            xTickIdxs[xTickIdxs.length - 1] = idx;
          }
          continue;
        }
      }
      xTickIdxs.push(idx);
    }
    for (const idx of xTickIdxs) {
      const x = xAt(idx).toFixed(1);
      const anchor = idx === 0 ? "start" : idx === n - 1 ? "end" : "middle";
      const xText = idx === 0 ? pad.left : idx === n - 1 ? W - pad.right : Number(x);
      parts.push(
        `<text class="chart-axis-text" x="${xText.toFixed(1)}" y="${H - 6}" text-anchor="${anchor}">${esc(points[idx].label || "")}</text>`
      );
    }

    // Data geometry
    if (isBar) {
      const slotW = plotW / n;
      const barW = Math.max(2, Math.min(24, slotW * 0.68));
      for (let i = 0; i < n; i++) {
        if (!validPoint[i]) continue;
        const p = points[i];
        const x = (xAt(i) - barW / 2).toFixed(2);
        let acc = 0;
        for (const s of activeSeries) {
          const val = Math.max(0, Number(p[s.key] || 0));
          if (val <= 0) continue;
          const yTop = yAt(acc + val);
          const yBot = yAt(acc);
          const h = Math.max(1, yBot - yTop);
          parts.push(
            `<rect class="chart-bar" x="${x}" y="${yTop.toFixed(2)}" width="${barW.toFixed(2)}" height="${h.toFixed(2)}" rx="1.2" fill="${toneColor(s.tone)}" />`
          );
          acc += val;
        }
      }
    } else if (cfg.type === "stackedArea") {
      // Split into contiguous valid runs so null gaps break cleanly.
      const runs = [];
      let cur = [];
      for (let i = 0; i < n; i++) {
        if (validPoint[i]) cur.push(i);
        else if (cur.length) {
          runs.push(cur);
          cur = [];
        }
      }
      if (cur.length) runs.push(cur);

      // Compute cumulative stacks per point
      const stacks = activeSeries.map(() => new Array(n).fill(0));
      for (let i = 0; i < n; i++) {
        if (!validPoint[i]) continue;
        let acc = 0;
        for (let si = 0; si < activeSeries.length; si++) {
          const val = Math.max(0, Number(points[i][activeSeries[si].key] || 0));
          acc += val;
          stacks[si][i] = acc;
        }
      }

      for (const run of runs) {
        for (let si = 0; si < activeSeries.length; si++) {
          const color = toneColor(activeSeries[si].tone);
          if (run.length === 1) {
            const idx = run[0];
            const val = Math.max(0, Number(points[idx][activeSeries[si].key] || 0));
            if (val > 0 || si === activeSeries.length - 1) {
              parts.push(
                `<circle class="chart-dot" cx="${xAt(idx).toFixed(1)}" cy="${yAt(stacks[si][idx]).toFixed(1)}" r="3.4" fill="${color}" />`
              );
            }
            continue;
          }
          const topCoords = run.map((idx) => `${xAt(idx).toFixed(1)},${yAt(stacks[si][idx]).toFixed(1)}`);
          const botCoords = [...run]
            .reverse()
            .map((idx) => {
              const prev = si > 0 ? stacks[si - 1][idx] : 0;
              return `${xAt(idx).toFixed(1)},${yAt(prev).toFixed(1)}`;
            });
          const areaD = `M ${topCoords.join(" L ")} L ${botCoords.join(" L ")} Z`;
          const lineD = `M ${topCoords.join(" L ")}`;
          parts.push(`<path class="chart-area" d="${areaD}" fill="${color}" />`);
          parts.push(`<path class="chart-line" d="${lineD}" stroke="${color}" />`);
        }
      }
    } else {
      // Unstacked line (+ subtle area when single series)
      const single = activeSeries.length === 1;
      for (const s of activeSeries) {
        const color = toneColor(s.tone);
        const runs = [];
        let cur = [];
        for (let i = 0; i < n; i++) {
          const v = points[i][s.key];
          const ok = (!cfg.requireHasData || points[i].has_data) && v !== null && v !== undefined && Number.isFinite(Number(v));
          if (ok) cur.push(i);
          else if (cur.length) {
            runs.push(cur);
            cur = [];
          }
        }
        if (cur.length) runs.push(cur);

        for (const run of runs) {
          if (run.length === 1) {
            const idx = run[0];
            parts.push(
              `<circle class="chart-dot" cx="${xAt(idx).toFixed(1)}" cy="${yAt(Number(points[idx][s.key])).toFixed(1)}" r="3.5" fill="${color}" />`
            );
            continue;
          }
          const coords = run.map((idx) => `${xAt(idx).toFixed(1)},${yAt(Number(points[idx][s.key])).toFixed(1)}`);
          if (single) {
            const base = yAt(0).toFixed(1);
            const areaD = `M ${xAt(run[0]).toFixed(1)},${base} L ${coords.join(" L ")} L ${xAt(run[run.length - 1]).toFixed(1)},${base} Z`;
            parts.push(`<path class="chart-area" d="${areaD}" fill="${color}" />`);
          }
          parts.push(`<path class="chart-line" d="M ${coords.join(" L ")}" stroke="${color}" />`);
        }
      }
    }

    // Optional dashed overlay line (e.g. bucket peak queue)
    if (cfg.overlay && !isHidden(cfg.id, cfg.overlay.key)) {
      const ov = cfg.overlay;
      const color = toneColor(ov.tone || "ochre");
      const runs = [];
      let cur = [];
      for (let i = 0; i < n; i++) {
        const v = points[i][ov.key];
        const ok = (!cfg.requireHasData || points[i].has_data) && v !== null && v !== undefined && Number.isFinite(Number(v));
        if (ok) cur.push(i);
        else if (cur.length) {
          runs.push(cur);
          cur = [];
        }
      }
      if (cur.length) runs.push(cur);
      for (const run of runs) {
        if (run.length < 2) continue;
        const coords = run.map((idx) => `${xAt(idx).toFixed(1)},${yAt(Number(points[idx][ov.key])).toFixed(1)}`);
        parts.push(`<path class="chart-line chart-line-dashed" d="M ${coords.join(" L ")}" stroke="${color}" />`);
      }
    }

    // Optional horizontal reference line (e.g. daily PR cap)
    if (cfg.refLine && Number.isFinite(Number(cfg.refLine.value)) && Number(cfg.refLine.value) > 0) {
      const ry = yAt(Number(cfg.refLine.value)).toFixed(1);
      const rc = toneColor(cfg.refLine.tone || "ochre");
      parts.push(
        `<line class="chart-ref-line" x1="${pad.left}" y1="${ry}" x2="${W - pad.right}" y2="${ry}" stroke="${rc}" />`
      );
      if (cfg.refLine.label) {
        parts.push(
          `<text class="chart-ref-label" x="${W - pad.right - 2}" y="${Math.max(10, Number(ry) - 4).toFixed(1)}" text-anchor="end" fill="${rc}">${esc(cfg.refLine.label)}</text>`
        );
      }
    }

    // Crosshair element (updated on hover)
    parts.push(
      `<line class="chart-crosshair hidden" x1="0" y1="${pad.top}" x2="0" y2="${H - pad.bottom}" />`
    );

    const svg = `<svg class="chart-svg" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" data-w="${W}" data-pad-left="${pad.left}" data-pad-right="${pad.right}" role="img" aria-label="${esc(cfg.title || "Chart")}">${parts.join("")}</svg>`;
    return {
      svg,
      meta: { W, H, pad, plotW, isBar, n },
    };
  }

  function renderHorizontalBarHtml(cfg) {
    const items = cfg.items || [];
    if (!items.length) {
      return `<div class="chart-empty mono">${esc(cfg.emptyText || "No job cost estimates recorded yet.")}</div>`;
    }
    const maxVal = Math.max(1, ...items.map((it) => Number(it.value) || 0));
    return `<div class="hbar-list">${items
      .map((it) => {
        const pct = Math.max(2, Math.round(((Number(it.value) || 0) / maxVal) * 100));
        const color = toneColor(it.tone || "spruce");
        return `
          <div class="hbar-row">
            <div class="hbar-label">
              <span class="truncate">${esc(it.label)}</span>
              <span class="hbar-val mono">${esc(it.display || fmtNum(it.value))}</span>
            </div>
            <div class="hbar-track"><div class="hbar-fill" style="width:${pct}%;background:${color}"></div></div>
          </div>`;
      })
      .join("")}</div>`;
  }

  function renderLegend(cfg) {
    const items = [...(cfg.series || [])];
    if (cfg.overlay) items.push({ ...cfg.overlay, dashed: true });
    if (!items.length) return "";
    return `<div class="chart-legend">${items
      .map((s) => {
        const off = isHidden(cfg.id, s.key);
        const cls = `chart-legend-btn${off ? " is-off" : ""}`;
        const swatchCls = s.dashed ? "chart-swatch chart-swatch-dashed" : "chart-swatch";
        return `<button type="button" class="${cls}" data-chart-toggle="${esc(cfg.id)}" data-series-key="${esc(s.key)}" aria-pressed="${off ? "false" : "true"}"><span class="${swatchCls}" style="--swatch:${toneColor(s.tone)}"></span>${esc(s.label)}</button>`;
      })
      .join("")}</div>`;
  }

  function renderCardHtml(cfg, width = 540) {
    const body =
      cfg.type === "horizontalBar"
        ? renderHorizontalBarHtml(cfg)
        : renderTimeSeriesSvg(cfg, width).svg;
    const legend = cfg.type === "horizontalBar" ? "" : renderLegend(cfg);
    const note = cfg.note ? `<div class="chart-note mono">${esc(cfg.note)}</div>` : "";
    return `
      <article class="chart-card" data-chart-id="${esc(cfg.id)}">
        <header class="chart-head">
          <div class="chart-title-wrap">
            <h3 class="chart-title">${esc(cfg.title)}</h3>
            ${cfg.subtitle ? `<span class="chart-sub mono">${esc(cfg.subtitle)}</span>` : ""}
          </div>
          ${legend}
        </header>
        <div class="chart-stage" data-chart-stage="${esc(cfg.id)}">
          ${body}
          <div class="chart-tooltip hidden" role="status"></div>
        </div>
        ${note}
      </article>
    `;
  }

  function renderRangeSwitch(days) {
    return `<div class="chart-range-switch" role="group" aria-label="Time range">${RANGES.map(
      (r) =>
        `<button type="button" class="chart-range-btn${Number(days) === r.days ? " active" : ""}" data-chart-days="${r.days}">${esc(r.label)}</button>`
    ).join("")}</div>`;
  }

  function renderStatPills(stats) {
    if (!stats || !stats.length) return "";
    return `<div class="chart-stat-pills">${stats
      .map(
        (st) =>
          `<span class="chart-stat-pill mono"><span class="chart-stat-k">${esc(st.label)}</span><strong class="chart-stat-v${st.tone ? ` tone-${esc(st.tone)}` : ""}">${esc(st.value)}</strong></span>`
      )
      .join("")}</div>`;
  }

  function formatTooltipHtml(cfg, point) {
    const lines = [];
    const stacked = cfg.type === "stackedArea" || cfg.type === "stackedBar";
    const activeSeries = (cfg.series || []).filter((s) => !isHidden(cfg.id, s.key));
    const missing = cfg.requireHasData && !point.has_data;

    lines.push(`<div class="chart-tt-head mono">${esc(point.full_label || point.label || "")}</div>`);
    if (missing) {
      lines.push(`<div class="chart-tt-empty mono">No snapshot recorded</div>`);
      return lines.join("");
    }
    let total = 0;
    for (const s of activeSeries) {
      const val = point[s.key];
      const num = val === null || val === undefined ? null : Number(val);
      if (num !== null && Number.isFinite(num)) total += num;
      lines.push(
        `<div class="chart-tt-row"><span class="chart-tt-name"><span class="chart-swatch" style="--swatch:${toneColor(s.tone)}"></span>${esc(s.label)}</span><span class="mono">${esc(fmtNum(num))}</span></div>`
      );
    }
    if (stacked && activeSeries.length > 1) {
      lines.push(
        `<div class="chart-tt-row chart-tt-total"><span>Total</span><span class="mono">${esc(fmtNum(total))}</span></div>`
      );
    }
    if (cfg.overlay && !isHidden(cfg.id, cfg.overlay.key)) {
      const ov = point[cfg.overlay.key];
      if (ov !== null && ov !== undefined) {
        lines.push(
          `<div class="chart-tt-row"><span class="chart-tt-name"><span class="chart-swatch chart-swatch-dashed" style="--swatch:${toneColor(cfg.overlay.tone)}"></span>${esc(cfg.overlay.label)}</span><span class="mono">${esc(fmtNum(ov))}</span></div>`
        );
      }
    }
    if (cfg.refLine && Number.isFinite(Number(cfg.refLine.value)) && Number(cfg.refLine.value) > 0) {
      lines.push(
        `<div class="chart-tt-row chart-tt-meta"><span>${esc(cfg.refLine.label || "Limit")}</span><span class="mono">${esc(fmtNum(cfg.refLine.value))}</span></div>`
      );
    }
    return lines.join("");
  }

  function bindInteractivity(container, cards, onRerender, onHoverEnd) {
    const byId = new Map(cards.map((c) => [c.id, c]));

    container.querySelectorAll("[data-chart-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        toggleSeries(btn.dataset.chartToggle, btn.dataset.seriesKey);
        if (typeof onRerender === "function") onRerender();
      });
    });

    container.querySelectorAll("[data-chart-stage]").forEach((stage) => {
      const cfg = byId.get(stage.dataset.chartStage);
      if (!cfg || cfg.type === "horizontalBar") return;
      const svg = stage.querySelector("svg.chart-svg");
      const tooltip = stage.querySelector(".chart-tooltip");
      const crosshair = svg ? svg.querySelector(".chart-crosshair") : null;
      const points = cfg.points || [];
      if (!svg || !tooltip || !points.length) return;

      const W = Number(svg.dataset.w) || 540;
      const padLeft = Number(svg.dataset.padLeft) || 34;
      const padRight = Number(svg.dataset.padRight) || 14;
      const plotW = Math.max(80, W - padLeft - padRight);
      const isBar = cfg.type === "stackedBar";
      const n = points.length;

      function updateAt(clientX) {
        const rect = svg.getBoundingClientRect();
        if (!rect.width) return;
        const relX = ((clientX - rect.left) / rect.width) * W;
        const clamped = Math.max(padLeft, Math.min(W - padRight, relX));
        const frac = (clamped - padLeft) / plotW;
        const idx = isBar
          ? Math.max(0, Math.min(n - 1, Math.floor(frac * n)))
          : n === 1
            ? 0
            : Math.max(0, Math.min(n - 1, Math.round(frac * (n - 1))));
        const xSvg = isBar
          ? padLeft + ((idx + 0.5) / n) * plotW
          : n === 1
            ? padLeft + plotW / 2
            : padLeft + (idx / (n - 1)) * plotW;

        if (crosshair) {
          crosshair.setAttribute("x1", xSvg.toFixed(1));
          crosshair.setAttribute("x2", xSvg.toFixed(1));
          crosshair.classList.remove("hidden");
        }
        tooltip.innerHTML = formatTooltipHtml(cfg, points[idx]);
        tooltip.classList.remove("hidden");

        const px = (xSvg / W) * rect.width;
        const flipLeft = px > rect.width * 0.62;
        tooltip.style.left = flipLeft ? `${Math.max(8, px - tooltip.offsetWidth - 12)}px` : `${Math.min(rect.width - tooltip.offsetWidth - 8, px + 12)}px`;
        tooltip.style.top = "8px";
      }

      stage.addEventListener("pointermove", (ev) => updateAt(ev.clientX));
      stage.addEventListener("pointerleave", () => {
        if (crosshair) crosshair.classList.add("hidden");
        tooltip.classList.add("hidden");
        if (typeof onHoverEnd === "function") onHoverEnd();
      });
    });
  }

  function snapshotWarmupNote(metrics) {
    const n = Number(metrics?.snapshot_count || 0);
    if (n === 0) return "Live reading · periodic snapshots collect every 15m";
    if (n < 4) return `${n} snapshot${n === 1 ? "" : "s"} collected so far (every 15m)`;
    return "";
  }

  function buildViewSpec(view, metrics) {
    const days = Number(metrics?.days || 14);
    const spanLabel = days === 1 ? "24h" : `${days}d`;
    const snaps = metrics?.snapshots || [];
    const activity = metrics?.activity || [];
    const budgetDays = metrics?.budget_days || [];
    const budgetLimit = Number(metrics?.budget_limit || 0);
    const qStats = metrics?.queue_stats || {};
    const warmup = snapshotWarmupNote(metrics);

    if (view === "overview") {
      return {
        eyebrow: "Trends",
        stats: [
          { label: "Queue", value: fmtNum(qStats.current) },
          { label: "Peak", value: fmtNum(qStats.peak) },
          { label: "Avg", value: fmtNum(qStats.avg) },
        ],
        cards: [
          {
            id: "ov-queue",
            title: "Queue Workload Over Time",
            subtitle: `By job kind · ${spanLabel}`,
            type: "stackedArea",
            requireHasData: true,
            points: snaps,
            series: [
              { key: "queue_update", label: "Update", tone: "ok" },
              { key: "queue_monitor", label: "Monitor", tone: "info" },
              { key: "queue_custom", label: "Custom", tone: "violet" },
              { key: "queue_scan", label: "Scan", tone: "muted" },
            ],
            overlay: { key: "queue_peak", label: "Peak", tone: "ochre" },
            note: warmup,
          },
          {
            id: "ov-prs",
            title: "Pull Request Throughput",
            subtitle: `Opened & merged · ${spanLabel}`,
            type: "stackedBar",
            points: activity,
            series: [
              { key: "prs_opened", label: "Opened", tone: "spruce" },
              { key: "prs_merged", label: "Merged", tone: "violet" },
              { key: "prs_closed", label: "Closed", tone: "muted" },
            ],
            refLine: days > 1 && budgetLimit > 0 ? { value: budgetLimit, label: `Daily cap (${budgetLimit})`, tone: "ochre" } : null,
          },
        ],
      };
    }

    if (view === "queue") {
      const delta = qStats.delta;
      const deltaStr = delta === null || delta === undefined ? "—" : delta > 0 ? `+${delta}` : String(delta);
      const deltaTone = delta > 0 ? "warn" : delta < 0 ? "ok" : "";
      return {
        eyebrow: "Queue History",
        stats: [
          { label: "Now", value: fmtNum(qStats.current) },
          { label: "Peak", value: fmtNum(qStats.peak) },
          { label: "Avg", value: fmtNum(qStats.avg) },
          { label: `Δ ${spanLabel}`, value: deltaStr, tone: deltaTone },
        ],
        cards: [
          {
            id: "q-status",
            title: "Queue Depth by Status",
            subtitle: `Backlog trajectory · ${spanLabel}`,
            type: "stackedArea",
            requireHasData: true,
            points: snaps,
            series: [
              { key: "queue_running", label: "Running", tone: "ok" },
              { key: "queue_ready", label: "Ready", tone: "ochre" },
              { key: "queue_retrying", label: "Retrying", tone: "danger" },
              { key: "queue_blocked", label: "Blocked", tone: "violet" },
              { key: "queue_scheduled", label: "Scheduled", tone: "info" },
            ],
            overlay: { key: "queue_peak", label: "Bucket peak", tone: "warn" },
            note: warmup,
          },
          {
            id: "q-kind",
            title: "Queue Volume by Job Kind",
            subtitle: `Work mix · ${spanLabel}`,
            type: "stackedArea",
            requireHasData: true,
            points: snaps,
            series: [
              { key: "queue_update", label: "Update", tone: "ok" },
              { key: "queue_monitor", label: "Monitor", tone: "info" },
              { key: "queue_custom", label: "Custom", tone: "violet" },
              { key: "queue_scan", label: "Scan", tone: "muted" },
            ],
            note: warmup,
          },
        ],
      };
    }

    if (view === "prs") {
      const openedSum = activity.reduce((a, b) => a + Number(b.prs_opened || 0), 0);
      const mergedSum = activity.reduce((a, b) => a + Number(b.prs_merged || 0), 0);
      return {
        eyebrow: "Pull Request Trends",
        stats: [
          { label: `Opened (${spanLabel})`, value: fmtNum(openedSum) },
          { label: `Merged (${spanLabel})`, value: fmtNum(mergedSum), tone: mergedSum > 0 ? "ok" : "" },
        ],
        cards: [
          {
            id: "pr-open",
            title: "Open Pull Requests Over Time",
            subtitle: `Active backlog · ${spanLabel}`,
            type: "line",
            points: snaps,
            series: [{ key: "prs_open_est", label: "Open PRs", tone: "spruce" }],
          },
          {
            id: "pr-flow",
            title: "Daily PR Activity",
            subtitle: `Opened, merged & closed · ${spanLabel}`,
            type: "stackedBar",
            points: activity,
            series: [
              { key: "prs_opened", label: "Opened", tone: "ok" },
              { key: "prs_merged", label: "Merged", tone: "violet" },
              { key: "prs_closed", label: "Closed", tone: "muted" },
            ],
          },
        ],
      };
    }

    if (view === "repos") {
      const latestSnap = [...snaps].reverse().find((s) => s.has_data);
      return {
        eyebrow: "Inventory & Drift",
        stats: latestSnap
          ? [
              { label: "In scope", value: fmtNum(latestSnap.repos_in_scope) },
              { label: "Outdated", value: fmtNum(latestSnap.outdated_total) },
              { label: "Major", value: fmtNum(latestSnap.outdated_major), tone: latestSnap.outdated_major ? "warn" : "" },
            ]
          : [],
        cards: [
          {
            id: "repo-count",
            title: "Tracked Repositories Over Time",
            subtitle: `In scope vs excluded · ${spanLabel}`,
            type: "stackedArea",
            requireHasData: true,
            points: snaps,
            series: [
              { key: "repos_in_scope", label: "In scope", tone: "spruce" },
              { key: "repos_excluded", label: "Excluded", tone: "muted" },
            ],
            note: warmup,
          },
          {
            id: "repo-deps",
            title: "Outdated Dependencies Over Time",
            subtitle: `By semver bump · ${spanLabel}`,
            type: "stackedArea",
            requireHasData: true,
            points: snaps,
            series: [
              { key: "outdated_major", label: "Major", tone: "warn" },
              { key: "outdated_minor", label: "Minor", tone: "info" },
              { key: "outdated_patch", label: "Patch", tone: "ok" },
            ],
            note: warmup,
          },
        ],
      };
    }

    if (view === "logs") {
      const failSum = activity.reduce((a, b) => a + Number(b.attempts_failed || 0), 0);
      const errSum = activity.reduce((a, b) => a + Number(b.events_error || 0), 0);
      return {
        eyebrow: "Chronicle Metrics",
        stats: [
          { label: `Failed runs (${spanLabel})`, value: fmtNum(failSum), tone: failSum > 0 ? "danger" : "ok" },
          { label: `Error events (${spanLabel})`, value: fmtNum(errSum), tone: errSum > 0 ? "danger" : "ok" },
        ],
        cards: [
          {
            id: "log-attempts",
            title: "Attempt Outcomes Over Time",
            subtitle: `Update pipeline runs · ${spanLabel}`,
            type: "stackedBar",
            points: activity,
            series: [
              { key: "attempts_pr_opened", label: "PR opened", tone: "ok" },
              { key: "attempts_deferred", label: "Deferred", tone: "warn" },
              { key: "attempts_skipped", label: "Skipped", tone: "muted" },
              { key: "attempts_failed", label: "Failed", tone: "danger" },
            ],
          },
          {
            id: "log-events",
            title: "Events & Alerts Over Time",
            subtitle: `Log severity & notifications · ${spanLabel}`,
            type: "stackedBar",
            points: activity,
            series: [
              { key: "events_info", label: "Info", tone: "info" },
              { key: "events_warning", label: "Warning", tone: "warn" },
              { key: "events_error", label: "Error", tone: "danger" },
              { key: "notifications_ok", label: "Alerts sent", tone: "violet" },
            ],
          },
        ],
      };
    }

    if (view === "config") {
      const kindTone = { update: "ok", monitor: "info", custom: "violet", scan: "muted" };
      const costItems = (metrics?.costs || []).slice(0, 6).map((c) => ({
        label: `${c.repo} · ${c.kind}`,
        value: c.seconds,
        display: fmtDurShort(c.seconds),
        tone: kindTone[c.kind] || "spruce",
      }));
      const budgetPts = budgetDays.map((d) => ({
        label: d.label,
        full_label: d.day,
        used: d.used,
      }));
      return {
        eyebrow: "Capacity & Pacing",
        stats: [
          { label: "PR cap/day", value: fmtNum(budgetLimit) },
          { label: "Cost entries", value: fmtNum((metrics?.costs || []).length) },
        ],
        cards: [
          {
            id: "cfg-budget",
            title: "Daily PR Budget Usage vs Cap",
            subtitle: `Last ${budgetPts.length}d · max_prs_per_night`,
            type: "stackedBar",
            points: budgetPts,
            series: [{ key: "used", label: "PR submissions", tone: "spruce" }],
            refLine: budgetLimit > 0 ? { value: budgetLimit, label: `Cap (${budgetLimit})`, tone: "ochre" } : null,
          },
          {
            id: "cfg-costs",
            title: "Slowest Learned Job Estimates",
            subtitle: "EMA duration from service_costs",
            type: "horizontalBar",
            items: costItems,
            emptyText: "No learned job durations yet.",
          },
        ],
      };
    }

    if (view === "runs") {
      const customSum = activity.reduce((a, b) => a + Number(b.runs_custom || 0), 0);
      const tierSum = activity.reduce(
        (a, b) => a + Number(b.runs_tier_a || 0) + Number(b.runs_tier_b || 0) + Number(b.runs_tier_c || 0) + Number(b.runs_other || 0),
        0
      );
      return {
        eyebrow: "Run Executions",
        stats: [
          { label: `Update runs (${spanLabel})`, value: fmtNum(tierSum) },
          { label: `Custom runs (${spanLabel})`, value: fmtNum(customSum) },
        ],
        cards: [
          {
            id: "runs-by-type",
            title: "Runs by Tier & Custom",
            subtitle: `Execution mix · ${spanLabel}`,
            type: "stackedBar",
            points: activity,
            series: [
              { key: "runs_tier_a", label: "Tier A", tone: "ok" },
              { key: "runs_tier_b", label: "Tier B · Major", tone: "warn" },
              { key: "runs_tier_c", label: "Tier C · Security", tone: "danger" },
              { key: "runs_custom", label: "Custom", tone: "violet" },
            ],
          },
          {
            id: "runs-outcomes",
            title: "Run Outcomes Over Time",
            subtitle: `Updates & custom runs · ${spanLabel}`,
            type: "stackedBar",
            points: activity,
            series: [
              { key: "attempts_pr_opened", label: "Update PR", tone: "ok" },
              { key: "custom_ok", label: "Custom ok", tone: "info" },
              { key: "attempts_skipped", label: "Skipped", tone: "muted" },
              { key: "attempts_failed", label: "Update failed", tone: "danger" },
              { key: "custom_failed", label: "Custom failed", tone: "warn" },
            ],
          },
        ],
      };
    }

    return null;
  }

  function measureStageWidth(container) {
    const existing = container.querySelector(".chart-stage");
    if (existing && existing.clientWidth > 0) return existing.clientWidth;
    const totalW = container.clientWidth || 0;
    if (totalW <= 0) return 540;
    const twoCol = typeof window === "undefined" ? true : window.innerWidth > 960;
    const colW = twoCol ? totalW / 2 : totalW;
    return Math.max(260, Math.round(colW - 34));
  }

  function renderBand(container, view, metrics, options = {}) {
    if (!container) return;
    const spec = buildViewSpec(view, metrics);
    if (!spec) return;
    const collapsed = Boolean(options.collapsed);
    const days = Number(metrics?.days || 14);
    const stageWidth = collapsed ? 540 : measureStageWidth(container);

    container.innerHTML = `
      <div class="charts-band${collapsed ? " is-collapsed" : ""}">
        <div class="charts-band-bar">
          <div class="charts-band-left">
            <span class="charts-eyebrow mono">${esc(spec.eyebrow)}</span>
            ${renderStatPills(spec.stats)}
          </div>
          <div class="charts-band-controls">
            ${collapsed ? "" : renderRangeSwitch(days)}
            <button type="button" class="inline-action charts-collapse-btn" data-charts-collapse="${esc(view)}" aria-expanded="${collapsed ? "false" : "true"}">${collapsed ? "Show charts" : "Hide charts"}</button>
          </div>
        </div>
        ${collapsed ? "" : `<div class="charts-grid">${spec.cards.map((c) => renderCardHtml(c, stageWidth)).join("")}</div>`}
      </div>
    `;

    container.querySelectorAll("[data-chart-days]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (typeof options.onRangeChange === "function") {
          options.onRangeChange(Number(btn.dataset.chartDays));
        }
      });
    });

    const collapseBtn = container.querySelector("[data-charts-collapse]");
    if (collapseBtn) {
      collapseBtn.addEventListener("click", () => {
        if (typeof options.onToggleCollapse === "function") {
          options.onToggleCollapse(view);
        }
      });
    }

    if (!collapsed) {
      bindInteractivity(
        container,
        spec.cards,
        () => renderBand(container, view, metrics, options),
        options.onHoverEnd
      );
    }
  }

  const api = {
    RANGES,
    niceTicks,
    pickXTicks,
    renderTimeSeriesSvg,
    renderCardHtml,
    buildViewSpec,
    renderBand,
    toggleSeries,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  } else {
    root.SadocCharts = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
