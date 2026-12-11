"""Tests for metrics snapshots, /api/metrics aggregation, and the SVG chart renderer."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sadoc import service
from sadoc.config import Config, Service
from sadoc.jobqueue import Queue
from sadoc.run_catalog import RunCatalog
from sadoc.state import State
from sadoc.ui import ActivityHub, StateReader, UIServer, _count_open_at_cutoffs

WEB = Path(__file__).resolve().parents[1] / "sadoc/web"
CHARTS_JS = WEB / "charts.js"


def _get_json(url: str) -> tuple[int, dict]:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _get_text(url: str) -> tuple[int, str, dict[str, str]]:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, resp.read().decode("utf-8"), dict(resp.headers.items())


def _seed_metrics_db(db_path: Path, now: float) -> None:
    state = State(db_path)
    state.record_scope(
        [
            ("acme", "web", "main", 0, 0, "2026-11-28T10:00:00Z", 1, "in scope"),
            ("acme", "api", "main", 0, 0, "2026-11-20T10:00:00Z", 1, "in scope"),
            ("acme", "old-fork", "main", 1, 0, "2024-01-01T00:00:00Z", 0, "fork"),
        ]
    )
    state.record_dep(
        "acme/web",
        {
            "manifest": "package.json",
            "ecosystem": "npm",
            "name": "vite",
            "current": "5.4.0",
            "latest": "6.0.0",
            "bump_kind": "major",
        },
    )
    state.record_dep(
        "acme/web",
        {
            "manifest": "package.json",
            "ecosystem": "npm",
            "name": "lodash",
            "current": "4.17.20",
            "latest": "4.17.21",
            "bump_kind": "patch",
        },
    )
    # Open PR created 3 days ago, merged PR created 5 days ago and merged 2 days ago
    state.record_pr(
        "acme/web",
        17,
        tier="A",
        title="chore(deps): update lodash",
        url="https://github.com/acme/web/pull/17",
        branch="sadoc/deps-a",
        state="open",
        created_at=now - 3 * 86400,
        updated_at=now - 3600,
    )
    state.record_pr(
        "acme/api",
        9,
        tier="B",
        title="feat(deps)!: major bump",
        url="https://github.com/acme/api/pull/9",
        branch="sadoc/deps-b",
        state="merged",
        created_at=now - 5 * 86400,
        updated_at=now - 2 * 86400,
    )
    with state.tx() as conn:
        conn.execute(
            "INSERT INTO attempts (repo, pr_number, stage, attempt, started_at, ended_at, status, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("acme/web", 17, "tier_a", 1, now - 3 * 86400, now - 3 * 86400 + 60, "pr_opened", "ok"),
        )
        conn.execute(
            "INSERT INTO attempts (repo, pr_number, stage, attempt, started_at, ended_at, status, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "acme/api",
                None,
                "tier_b",
                1,
                now - 86400,
                now - 86400 + 120,
                "failed",
                "tests failed",
            ),
        )
        conn.execute(
            "INSERT INTO events (ts, repo, level, message) VALUES (?, ?, ?, ?)",
            (now - 3600, "acme/web", "info", "scan complete"),
        )
        conn.execute(
            "INSERT INTO events (ts, repo, level, message) VALUES (?, ?, ?, ?)",
            (now - 7200, "acme/api", "error", "build failed"),
        )
        conn.execute(
            "INSERT INTO notifications (dedupe_key, ts, repo, pr_number, kind, subject, ok) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("n-1", now - 3600, "acme/web", 17, "pr_opened", "Opened #17", 1),
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS service_budget (day TEXT PRIMARY KEY, submissions INTEGER)"
        )
        conn.execute(
            "INSERT INTO service_budget (day, submissions) VALUES (date(?, 'unixepoch'), 3)",
            (now - 86400,),
        )

    catalog = RunCatalog(state.conn)
    with state.tx() as conn:
        conn.execute(
            "INSERT INTO custom_executions (repo, id, cycle, started, result) VALUES (?, ?, ?, ?, ?)",
            (
                "acme/web",
                "installation-guide",
                "2026-12-08",
                now - 86400,
                json.dumps({"status": "reported", "detail": "checked"}),
            ),
        )
    assert catalog is not None

    queue = Queue(state.conn)
    queue.sync(["acme/web", "acme/api"], [("acme/web", 17)], now - 600)
    with state.tx() as conn:
        conn.execute(
            "INSERT INTO service_costs (repo, kind, seconds) VALUES (?, ?, ?)",
            ("acme/web", "update", 420.0),
        )
        conn.execute(
            "INSERT INTO service_costs (repo, kind, seconds) VALUES (?, ?, ?)",
            ("acme/api", "scan", 75.5),
        )
        # Insert historical snapshots over past 3 days showing queue draining from 10 -> 6 -> 3
        for offset_days, q_tot, q_upd, q_mon, q_rdy, q_sch in [
            (3, 10, 6, 2, 7, 3),
            (2, 6, 3, 2, 4, 2),
            (1, 4, 2, 1, 2, 2),
        ]:
            conn.execute(
                "INSERT INTO metrics_snapshots ("
                "ts, queue_total, queue_running, queue_ready, queue_overdue, queue_scheduled, "
                "queue_retrying, queue_blocked, queue_update, queue_monitor, queue_custom, queue_scan, "
                "prs_open, prs_merged, prs_closed, repos_in_scope, repos_excluded, "
                "outdated_total, outdated_major, outdated_minor, outdated_patch"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    now - offset_days * 86400,
                    q_tot,
                    0,
                    q_rdy,
                    1,
                    q_sch,
                    0,
                    0,
                    q_upd,
                    q_mon,
                    0,
                    q_tot - q_upd - q_mon,
                    2,
                    1,
                    0,
                    2,
                    1,
                    5,
                    2,
                    2,
                    1,
                ),
            )
    state.close()


def test_record_metrics_snapshot_and_retention(tmp_path):
    now = 1_765_000_000.0
    state = State(tmp_path / "state.db")
    state.record_scope(
        [
            ("acme", "web", "main", 0, 0, "", 1, "in scope"),
            ("acme", "old", "main", 1, 0, "", 0, "fork"),
        ]
    )
    state.record_dep(
        "acme/web",
        {
            "manifest": "package.json",
            "ecosystem": "npm",
            "name": "vite",
            "current": "5.0.0",
            "latest": "6.0.0",
            "bump_kind": "major",
        },
    )
    state.record_pr("acme/web", 1, state="open")
    state.record_pr("acme/web", 2, state="merged")

    # Works even before service_jobs exists.
    snap0 = state.record_metrics_snapshot(now - 200 * 86400, retention_days=0)
    assert snap0["queue_total"] == 0
    assert snap0["repos_in_scope"] == 1
    assert snap0["repos_excluded"] == 1
    assert snap0["prs_open"] == 1
    assert snap0["prs_merged"] == 1
    assert snap0["outdated_major"] == 1

    queue = Queue(state.conn)
    queue.sync(["acme/web"], [("acme/web", 1)], now - 120)
    claimed = queue.claim(now - 60, None, True)
    assert claimed is not None

    snap1 = state.record_metrics_snapshot(now, retention_days=180)
    assert snap1["queue_total"] == 2
    assert snap1["queue_running"] == 1
    assert snap1["queue_ready"] == 1
    assert snap1["queue_scan"] == 1
    assert snap1["queue_monitor"] == 1
    # Old 200-day snapshot pruned by 180-day retention.
    rows = state.conn.execute("SELECT ts FROM metrics_snapshots ORDER BY ts").fetchall()
    assert len(rows) == 1
    assert rows[0]["ts"] == pytest.approx(now)
    assert state.latest_metrics_snapshot_ts() == pytest.approx(now)
    state.close()


def test_service_tick_records_snapshots_throttled(tmp_path, monkeypatch):
    state = State(tmp_path / "state.db")
    worker = SimpleNamespace(cfg=Config(), state=state, gh=Mock(), log=Mock())
    queue = Queue(state.conn)
    queue.sync(["o/a"], [], 1000.0)
    daemon = service.Service(worker, queue)
    monkeypatch.setattr(service.planner, "remaining_window", lambda cfg, now: 0)

    clock = [2000.0]
    monkeypatch.setattr(service.time, "time", lambda: clock[0])

    assert not daemon.tick()
    assert state.conn.execute("SELECT COUNT(*) FROM metrics_snapshots").fetchone()[0] == 1

    # Next tick 60s later does not create another snapshot.
    clock[0] += 60.0
    assert not daemon.tick()
    assert state.conn.execute("SELECT COUNT(*) FROM metrics_snapshots").fetchone()[0] == 1

    # After SNAPSHOT_INTERVAL, another snapshot is recorded even while sleeping.
    clock[0] += service.SNAPSHOT_INTERVAL
    assert not daemon.tick()
    assert state.conn.execute("SELECT COUNT(*) FROM metrics_snapshots").fetchone()[0] == 2
    state.close()


def test_service_tolerates_mock_state_without_crashing_snapshot():
    worker = SimpleNamespace(cfg=Config(), state=Mock(), gh=Mock(), log=Mock())
    worker.state.conn = Mock()
    daemon = service.Service(worker, Mock())
    assert daemon._last_snapshot_at == 0.0
    daemon._maybe_snapshot(10_000.0)  # Should be a safe no-op, not raise TypeError.


def test_metrics_api_endpoint_and_static_assets(tmp_path, monkeypatch):
    monkeypatch.delenv("SADOC_UI_TOKEN", raising=False)
    now = time.time()
    db_path = tmp_path / "state.db"
    _seed_metrics_db(db_path, now)

    cfg = Config(
        max_prs_per_night=5,
        service=Service(ui=True, ui_host="127.0.0.1", ui_port=0),
    )
    hub = ActivityHub()
    server = UIServer(cfg, db_path, hub)
    url = server.start()
    try:
        # Static HTML & charts.js asset checks
        status, html, _ = _get_text(f"{url}/")
        assert status == 200
        assert "/assets/charts.js" in html
        for slot in (
            "charts-overview",
            "charts-queue",
            "charts-prs",
            "charts-repos",
            "charts-logs",
            "charts-config",
            "charts-runs",
        ):
            assert f'id="{slot}"' in html

        status, js, headers = _get_text(f"{url}/assets/charts.js")
        assert status == 200
        assert "application/javascript" in headers.get("Content-Type", "")
        assert "SadocCharts" in js

        # Default 14-day metrics payload
        status, data = _get_json(f"{url}/api/metrics?days=14")
        assert status == 200
        assert data["days"] == 14
        assert data["budget_limit"] == 5
        assert data["snapshot_count"] == 3
        assert len(data["snapshots"]) == 28  # 14d * 2 (12h buckets)
        assert len(data["activity"]) == 14
        assert len(data["budget_days"]) == 14
        assert data["queue_stats"]["peak"] == 10
        assert data["queue_stats"]["current"] == 3  # 2 scans + 1 monitor synced
        assert data["queue_stats"]["delta"] == 3 - 10
        assert len(data["costs"]) == 2
        assert data["costs"][0]["repo"] == "acme/web"

        # Verify activity aggregation from existing timestamped tables
        assert sum(b["prs_opened"] for b in data["activity"]) == 2
        assert sum(b["prs_merged"] for b in data["activity"]) == 1
        assert sum(b["attempts_pr_opened"] for b in data["activity"]) == 1
        assert sum(b["attempts_failed"] for b in data["activity"]) == 1
        assert sum(b["runs_tier_a"] for b in data["activity"]) == 1
        assert sum(b["runs_tier_b"] for b in data["activity"]) == 1
        assert sum(b["runs_custom"] for b in data["activity"]) == 1
        assert sum(b["custom_ok"] for b in data["activity"]) == 1
        assert sum(b["events_info"] for b in data["activity"]) == 1
        assert sum(b["events_error"] for b in data["activity"]) == 1
        assert sum(b["notifications_ok"] for b in data["activity"]) == 1

        # 24h range uses 24 hourly buckets, budget_days still spans at least 7d
        status, d1 = _get_json(f"{url}/api/metrics?days=1")
        assert status == 200
        assert len(d1["snapshots"]) == 24
        assert len(d1["activity"]) == 24
        assert len(d1["budget_days"]) == 7

        # 30d range uses 30 daily buckets
        status, d30 = _get_json(f"{url}/api/metrics?days=30")
        assert status == 200
        assert len(d30["snapshots"]) == 30
        assert len(d30["activity"]) == 30

        # Invalid and out-of-range days params are clamped cleanly
        status, d_zero = _get_json(f"{url}/api/metrics?days=0")
        assert status == 200
        assert d_zero["days"] == 1
        status, d_huge = _get_json(f"{url}/api/metrics?days=9999")
        assert status == 200
        assert d_huge["days"] == 365
        status, d_bad = _get_json(f"{url}/api/metrics?days=abc")
        assert status == 200
        assert d_bad["days"] == 14
    finally:
        server.stop()


def test_metrics_api_handles_legacy_db_without_snapshots_table(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE repos (owner TEXT, name TEXT, in_scope INTEGER, scope_reason TEXT, last_scan_at REAL)"
    )
    conn.execute("INSERT INTO repos VALUES ('acme', 'app', 1, 'ok', 0)")
    conn.commit()
    conn.close()

    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    hub = ActivityHub()
    server = UIServer(cfg, db_path, hub)
    url = server.start()
    try:
        status, data = _get_json(f"{url}/api/metrics?days=7")
        assert status == 200
        assert data["snapshot_count"] == 0
        assert len(data["snapshots"]) == 28  # 7d * 4 (6h buckets)
        # Final bucket carries the live fallback snapshot
        populated = [b for b in data["snapshots"] if b["has_data"]]
        assert len(populated) == 1
        assert populated[0]["repos_in_scope"] == 1
    finally:
        server.stop()


def test_metrics_api_requires_auth_when_token_set(tmp_path):
    db_path = tmp_path / "state.db"
    State(db_path).close()
    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    hub = ActivityHub()
    server = UIServer(cfg, db_path, hub, auth_token="secret-token")
    url = server.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{url}/api/metrics", timeout=5)
        assert exc.value.code == 401
    finally:
        server.stop()


def test_charts_js_renders_all_tabs_and_escapes_html():
    if not shutil.which("node"):
        pytest.skip("Node is needed to test charts.js")

    runner = """
const charts = require(process.argv[1]);
const sampleMetrics = {
  days: 7,
  snapshot_count: 5,
  budget_limit: 4,
  queue_stats: { current: 5, peak: 9, avg: 6.5, delta: -3, samples: 5 },
  snapshots: [
    { ts: 1, label: "Dec 06", full_label: "Dec 06, 00:00", has_data: false, prs_open_est: 2 },
    { ts: 2, label: "Dec 07", full_label: "Dec 07, 00:00", has_data: true, queue_total: 8, queue_peak: 9, queue_running: 1, queue_ready: 3, queue_scheduled: 3, queue_retrying: 1, queue_blocked: 0, queue_update: 4, queue_monitor: 2, queue_custom: 1, queue_scan: 1, prs_open: 2, prs_open_est: 2, repos_in_scope: 10, repos_excluded: 2, outdated_major: 2, outdated_minor: 4, outdated_patch: 3, outdated_total: 9 },
    { ts: 3, label: "Dec 08", full_label: "Dec 08, 00:00", has_data: true, queue_total: 5, queue_peak: 6, queue_running: 0, queue_ready: 2, queue_scheduled: 3, queue_retrying: 0, queue_blocked: 0, queue_update: 2, queue_monitor: 2, queue_custom: 0, queue_scan: 1, prs_open: 3, prs_open_est: 3, repos_in_scope: 11, repos_excluded: 2, outdated_major: 1, outdated_minor: 3, outdated_patch: 2, outdated_total: 6 },
  ],
  activity: [
    { label: "Dec 06", full_label: "2026-12-06", prs_opened: 2, prs_merged: 1, prs_closed: 0, attempts_pr_opened: 2, attempts_failed: 1, attempts_deferred: 0, attempts_skipped: 1, runs_tier_a: 2, runs_tier_b: 1, runs_tier_c: 0, runs_other: 0, runs_custom: 1, custom_ok: 1, custom_failed: 0, events_info: 5, events_warning: 1, events_error: 1, notifications_ok: 2 },
    { label: "Dec 07", full_label: "2026-12-07", prs_opened: 1, prs_merged: 2, prs_closed: 0, attempts_pr_opened: 1, attempts_failed: 0, attempts_deferred: 1, attempts_skipped: 0, runs_tier_a: 1, runs_tier_b: 0, runs_tier_c: 1, runs_other: 0, runs_custom: 0, custom_ok: 0, custom_failed: 0, events_info: 3, events_warning: 0, events_error: 0, notifications_ok: 1 },
  ],
  budget_days: [
    { day: "2026-12-06", label: "Dec 06", used: 2 },
    { day: "2026-12-07", label: "Dec 07", used: 4 },
  ],
  costs: [
    { repo: "acme/<script>alert(1)</script>", kind: "update", seconds: 320 },
  ],
};

const views = ["overview", "queue", "prs", "repos", "logs", "config", "runs"];
const out = {};
for (const v of views) {
  const spec = charts.buildViewSpec(v, sampleMetrics);
  out[v] = {
    cardCount: spec.cards.length,
    html: spec.cards.map((c) => charts.renderCardHtml(c)).join(""),
  };
}
const singlePoint = charts.renderTimeSeriesSvg({
  id: "warmup",
  title: "Warmup",
  type: "stackedArea",
  requireHasData: true,
  points: [
    { label: "Day 1", has_data: false },
    { label: "Day 2", has_data: true, a: 4 },
  ],
  series: [{ key: "a", label: "A", tone: "ok" }],
});
out.singlePointSvg = singlePoint.svg;
out.wideChart = charts.renderTimeSeriesSvg({
  id: "wide",
  title: "Wide",
  type: "stackedBar",
  points: [
    { label: "Dec 06", a: 100000 },
    { label: "Dec 06", a: 50000 },
    { label: "Dec 07", a: 25000 },
    { label: "Dec 07", a: 10000 },
  ],
  series: [{ key: "a", label: "A", tone: "spruce" }],
}, 720);
out.dedupTicks = charts.pickXTicks([
  { label: "Dec 06" },
  { label: "Dec 06" },
  { label: "Dec 07" },
  { label: "Dec 07" },
], 6);
out.ticksZero = charts.niceTicks(0);
out.ticksBig = charts.niceTicks(37);
process.stdout.write(JSON.stringify(out));
"""
    proc = subprocess.run(
        ["node", "-e", runner, str(CHARTS_JS)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    res = json.loads(proc.stdout)
    for view in ("overview", "queue", "prs", "repos", "logs", "config", "runs"):
        assert res[view]["cardCount"] == 2
        html = res[view]["html"]
        assert "NaN" not in html
        assert "<script>" not in html
        assert 'preserveAspectRatio="none"' not in html
        if view != "config":
            assert "<svg" in html
    # XSS in repo cost label is escaped
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in res["config"]["html"]
    # Single-point warmup draws a circle marker instead of empty SVG
    assert "<circle" in res["singlePointSvg"]
    # Custom width & dynamic left padding for large values (100000)
    assert 'viewBox="0 0 720 186"' in res["wideChart"]["svg"]
    assert res["wideChart"]["meta"]["pad"]["left"] >= 50
    # Consecutive identical X labels are deduplicated
    assert res["dedupTicks"] == [0, 3]
    assert res["ticksZero"]["ticks"][0] == 0
    assert res["ticksBig"]["max"] >= 37


def test_count_open_at_cutoffs_matches_bruteforce_and_preserves_old_open_prs(tmp_path):
    cutoffs = [100.0, 200.0, 300.0, 400.0, 500.0]
    prs = [
        (50.0, 60.0, "open"),  # opened before window, still open
        (100.0, 300.0, "merged"),  # created exactly at cutoff[0], merged at cutoff[2]
        (150.0, 250.0, "closed"),  # opened and closed inside window
        (250.0, 200.0, "merged"),  # skewed updated <= created
        (0.0, 500.0, "open"),  # invalid created_at == 0
        (50.0, 80.0, "merged"),  # closed before window
        (600.0, 700.0, "open"),  # created after window
    ]
    expected = [
        sum(1 for created, updated, st in prs if 0 < created <= c and (st == "open" or updated > c))
        for c in cutoffs
    ]
    assert _count_open_at_cutoffs(prs, cutoffs) == expected

    # Verify StateReader.metrics_history SQL filter keeps old still-open PRs and
    # PRs merged inside the window, while skipping old already-merged PRs.
    now = time.time()
    db_path = tmp_path / "prs.db"
    state = State(db_path)
    state.record_pr(
        "acme/web",
        1,
        state="open",
        created_at=now - 60 * 86400,
        updated_at=now - 50 * 86400,
    )
    state.record_pr(
        "acme/web",
        2,
        state="merged",
        created_at=now - 60 * 86400,
        updated_at=now - 40 * 86400,
    )
    state.record_pr(
        "acme/web",
        3,
        state="merged",
        created_at=now - 30 * 86400,
        updated_at=now - 3 * 86400,
    )
    state.close()

    cfg = Config(service=Service(ui=True, ui_host="127.0.0.1", ui_port=0))
    data = StateReader(db_path, cfg, ActivityHub()).metrics_history(days=14)
    # Day 0 (14d ago): PR #1 (still open) + PR #3 (merged 3d ago) => 2 open; PR #2 excluded.
    assert data["activity"][0]["prs_open_est"] == 2
    # Final day (today): PR #1 still open, PR #3 already merged => 1 open.
    assert data["activity"][-1]["prs_open_est"] == 1
    assert sum(b["prs_merged"] for b in data["activity"]) == 1


def test_app_range_change_reverts_and_logs_on_fetch_failure():
    if not shutil.which("node"):
        pytest.skip("Node is needed to test app.js range-change error handling")

    runner = """
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const webDir = process.argv[1];
const html = fs.readFileSync(path.join(webDir, "index.html"), "utf8");
const configJs = fs.readFileSync(path.join(webDir, "config.js"), "utf8");
const appJs = fs.readFileSync(path.join(webDir, "app.js"), "utf8");

function makeClassList(initial = "") {
  const set = new Set(initial.split(/\\s+/).filter(Boolean));
  return {
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    toggle: (c, force) => {
      const on = force === undefined ? !set.has(c) : Boolean(force);
      if (on) set.add(c); else set.delete(c);
      return on;
    },
    contains: (c) => set.has(c),
  };
}
function makeEl(tag, attrs = {}) {
  const listeners = {};
  return {
    tagName: tag.toUpperCase(),
    id: attrs.id || "",
    className: attrs.class || "",
    classList: makeClassList(attrs.class || ""),
    dataset: {},
    style: {},
    textContent: "",
    innerHTML: "",
    value: "",
    disabled: false,
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    setAttribute() {},
    getAttribute() { return null; },
    removeAttribute() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
  };
}
const elementsById = new Map();
for (const m of html.matchAll(/<([a-z0-9]+)([^>]*)>/gi)) {
  const attrs = {};
  for (const am of m[2].matchAll(/([a-z0-9-]+)="([^"]*)"/gi)) attrs[am[1]] = am[2];
  if (attrs.id) elementsById.set(attrs.id, makeEl(m[1], attrs));
}
const document = {
  hidden: false,
  activeElement: null,
  documentElement: makeEl("html", { "data-theme": "parchment" }),
  body: makeEl("body"),
  createElement: (tag) => makeEl(tag),
  getElementById: (id) => elementsById.get(id) || null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
};

const stored = new Map();
const errors = [];
const fetchedMetricsUrls = [];
let capturedOpts = null;
let renderCount = 0;

let unhandled = null;
process.on("unhandledRejection", (err) => { unhandled = err; });

const sandbox = {
  console: { ...console, error: (...args) => errors.push(args) },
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
  localStorage: {
    getItem: (k) => (stored.has(k) ? stored.get(k) : null),
    setItem: (k, v) => stored.set(k, String(v)),
  },
  EventSource: class { addEventListener() {} close() {} },
  SadocCharts: {
    renderBand: (_slot, _view, _metrics, opts) => {
      renderCount += 1;
      capturedOpts = opts;
    },
  },
  fetch: async (url) => {
    if (url.startsWith("/api/metrics")) {
      fetchedMetricsUrls.push(url);
      if (url.includes("days=30")) {
        return { ok: false, status: 503, json: async () => ({ error: "db busy" }) };
      }
      return { ok: true, status: 200, json: async () => ({ days: 14, snapshots: [], activity: [] }) };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        service: { phase: "idle", started_at: 1, uptime_seconds: 1, models: { base: { model: "m" } } },
        budget: { day: "2026-12-09", used: 0, limit: 5, remaining: 5 },
        counts: { attempts_24h: {} },
        open_prs: [],
        next_jobs: [],
        recent_attempts: [],
      }),
    };
  },
  document,
};
sandbox.window = sandbox;

(async () => {
  vm.runInNewContext(fs.readFileSync(path.join(webDir, "chat.js"), "utf8"), sandbox);
  vm.runInNewContext(configJs, sandbox, { filename: "config.js" });
  vm.runInNewContext(appJs, sandbox, { filename: "app.js" });
  await new Promise((r) => setTimeout(r, 30));
  assert.ok(capturedOpts && typeof capturedOpts.onRangeChange === "function");
  const rendersBefore = renderCount;

  // Trigger a range change to 30d that fails with HTTP 503.
  capturedOpts.onRangeChange(30);
  await new Promise((r) => setTimeout(r, 40));

  assert.equal(unhandled, null, "unhandled promise rejection occurred");
  assert.equal(stored.get("sadoc-chart-days"), undefined, "failed range should not be persisted");
  assert.ok(renderCount > rendersBefore, "charts should re-render on revert");
  assert.ok(errors.length >= 1, "failure should be logged via console.error");
  assert.equal(errors[0][1].days, 30);
  assert.match(elementsById.get("last-sync").textContent, /db busy/);

  // Clicking 30d again retries (proving state.chartDays reverted back to 14).
  const callsBefore = fetchedMetricsUrls.length;
  capturedOpts.onRangeChange(30);
  await new Promise((r) => setTimeout(r, 40));
  assert.equal(fetchedMetricsUrls.length, callsBefore + 1);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        ["node", "-e", runner, str(WEB)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
