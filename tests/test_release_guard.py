from unittest.mock import Mock

from sadoc import advisories, registry


def test_exact_malware_filter():
    gh = Mock()
    gh.api.return_value = [{"type": "malware", "ghsa_id": "GHSA-abcd-1234-efgh"}]
    targets = [{"ecosystem": "npm", "name": "@scope/pkg", "latest": "1.0.2"}]
    reason = advisories.malware_reason(gh, targets)
    assert "@scope/pkg" in reason and "1.0.2" in reason
    gh.api.assert_called_once_with(
        "advisories",
        type="malware",
        ecosystem="npm",
        affects="@scope/pkg@1.0.2",
        is_withdrawn=False,
        per_page=1,
    )
    gh.api.return_value[0]["type"] = "reviewed"
    assert advisories.malware_reason(gh, targets) is None


def test_target_date_utc(monkeypatch, tmp_path):
    monkeypatch.setattr(registry, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(
        registry, "_fetch", lambda *a, **kw: b'{"time":{"1.0":"2026-03-01T00:10:00+02:00"}}'
    )
    assert registry.release_date("npm", "pkg", "1.0") == "2026-02-28"
    assert registry.release_date("npm", "pkg", "2.0") is None


def test_sweep_uses_saved_group_and_respects_dry_run(tmp_path):
    import json

    from sadoc.cli import cmd_check_malware
    from sadoc.config import Config
    from sadoc.pipeline import Worker
    from sadoc.state import State

    gh = Mock()
    state = State(tmp_path / "state.db")
    targets = [{"ecosystem": "npm", "name": name, "latest": "3.2.1"} for name in ("clean", "bad")]
    state.record_pr(
        "o/r",
        7,
        state="open",
        details={"tier": "A", "branch": "deps/update", "updates": json.dumps(targets)},
    )
    state.record_pr("o/r", 8, state="open")
    gh.pr_status.return_value = "open"
    gh.api.side_effect = lambda _, **kw: (
        [{"type": "malware", "ghsa_id": "GHSA-abcd-1234-efgh"}]
        if kw["affects"] == "bad@3.2.1"
        else []
    )
    worker = Worker(Config(dry_run=True), gh, state)
    assert worker.sweep_malware() == 0
    gh.close_malware_pr.assert_not_called()
    worker.cfg.dry_run = False
    worker.cfg.notify.update(enabled=True, backend="console")
    assert cmd_check_malware(None, worker.cfg, gh, state) == 0
    [notice] = state.recent_notifications()
    assert (notice["kind"], notice["pr_number"]) == ("blocked", 7)
    assert [r["number"] for r in state.open_prs()] == [8]
    assert "bad@3.2.1" in gh.close_malware_pr.call_args.args[-1]
    state.close()


def test_merge_rechecks_after_clean_sweep(tmp_path):
    import json

    from sadoc.config import Config
    from sadoc.pipeline import Worker
    from sadoc.state import State

    gh = Mock()
    state = State(tmp_path / "state.db")
    targets = [{"ecosystem": "crates", "name": "widget", "latest": "3.2.1"}]
    state.record_pr("o/r", 7, state="open", details={"updates": json.dumps(targets)})
    worker = Worker(Config(), gh, state)
    worker.may_auto_merge = Mock(return_value=(True, "checks passed"))
    gh.api.side_effect = [[], [{"type": "malware", "ghsa_id": "GHSA-abcd-1234-efgh"}]]
    gh.pr_status.return_value = "open"
    assert worker.sweep_malware() == 0
    assert "widget@3.2.1" in worker.maybe_auto_merge("o", "r", 7, "A")
    gh.pr_merge.assert_not_called()
    gh.close_malware_pr.assert_called_once()
    state.close()


def test_lookup_failure_does_not_hide_later_confirmed_target():
    gh = Mock()
    gh.api.side_effect = [
        ValueError("lookup failed"),
        [{"ghsa_id": "GHSA-1234-abcd-efgh", "type": "malware"}],
    ]
    targets = [
        {"ecosystem": "npm", "name": name, "latest": "1.0.0"} for name in ("first", "second")
    ]
    assert "second@1.0.0" in advisories.malware_reason(gh, targets)


def test_npm_discovery_caches_only_the_exact_release_date(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "CACHE_DIR", tmp_path)
    fetch = Mock(
        return_value=b'{"dist-tags":{"latest":"1.0"},"time":{"1.0":"2026-03-01T04:00:00Z"}}'
    )
    monkeypatch.setattr(registry, "_fetch", fetch)
    assert registry.npm_latest("@scope/pkg") == "1.0"
    assert registry.release_date("npm", "@scope/pkg", "1.0") == "2026-03-01"
    fetch.assert_called_once()
    assert registry.release_date("npm", "@scope/pkg", "2.0") is None
    fetch.return_value = b'{"time":{"2.0":"2026-04-01T04:00:00Z"}}'
    assert registry.release_date("npm", "@scope/pkg", "2.0") == "2026-04-01"
    assert registry.release_date("npm", "@scope/pkg", "2.0") == "2026-04-01"
    assert fetch.call_count == 3


def test_publish_check_reuses_only_recent_clean_result(monkeypatch):
    gh = Mock()
    gh.api.side_effect = [[], [{"ghsa_id": "GHSA-1234-abcd-efgh", "type": "malware"}]]
    guard = advisories.PublicationCheck(gh, [{"ecosystem": "npm", "name": "pkg", "latest": "1"}])
    monkeypatch.setattr(advisories.time, "monotonic", Mock(side_effect=[10, 24, 25]))
    assert guard.check() is None
    assert guard.check() is None
    gh.api.assert_called_once()
    assert "pkg@1" in guard.check()


def test_sweep_pages_past_closed_rows_and_handles_old_details(tmp_path, monkeypatch):
    from sadoc.config import Config
    from sadoc.pipeline import Worker
    from sadoc.state import State

    state = State(tmp_path / "state.db")
    for repo, number in [("o/b", 1), ("o/a", 2), ("o/a", 1)]:
        state.record_pr(
            repo, number, state="open", details={"tier": "baseline", "branch": "repair"}
        )
    worker = Worker(Config(), Mock(), state)
    assert worker.merge_blocker("o", "a", 1) == "missing recorded update targets"
    assert worker.check_pr_malware("o/a", 1, dry_run=False) is None
    page = state.open_pr_page
    monkeypatch.setattr(state, "open_pr_page", lambda cursor: page(cursor, limit=1))
    seen = []

    def close(repo, number, **kwargs):
        seen.append((repo, number))
        state.record_pr(repo, number, state="closed")

    monkeypatch.setattr(worker, "check_pr_malware", close)
    assert worker.sweep_malware() == 0
    assert seen == [("o/a", 1), ("o/a", 2), ("o/b", 1)]
    state.close()


def test_release_markers_at_elapsed_time_boundaries():
    from datetime import UTC, datetime, timedelta

    from sadoc.pipeline import _release_age_marker

    now = datetime(2026, 3, 10, 0, 30, tzinfo=UTC)
    for hours, marker in [
        (23.99, "🚨 **<24h**"),
        (24, "🟠 **<3d**"),
        (71.99, "🟠 **<3d**"),
        (72, "🟡 <7d"),
        (167.99, "🟡 <7d"),
        (168, ""),
    ]:
        published = now - timedelta(hours=hours)
        assert _release_age_marker(published, now) == marker
    assert _release_age_marker(None, now) == ""


def test_transient_malware_lookup_recovers(monkeypatch):
    from sadoc.gh import GhError

    gh = Mock()
    gh.api.side_effect = [GhError("gh: Server Error (HTTP 502)"), []]
    sleep = Mock()
    monkeypatch.setattr(advisories.time, "sleep", sleep)
    guard = advisories.PublicationCheck(gh, [{"ecosystem": "npm", "name": "pkg", "latest": "3"}])
    assert guard.check() is None
    assert gh.api.call_count == 2
    sleep.assert_called_once()


def test_exhausted_lookup_stays_unverified(monkeypatch):
    import pytest

    from sadoc.gh import GhError

    gh = Mock()
    gh.api.side_effect = GhError("gh: Service Unavailable (HTTP 503)")
    monkeypatch.setattr(advisories.time, "sleep", lambda _: None)
    guard = advisories.PublicationCheck(gh, [{"ecosystem": "npm", "name": "pkg", "latest": "3"}])
    with pytest.raises(advisories.AdvisoryUnavailable, match=r"pkg@3.*HTTP 503"):
        guard.check()
    assert gh.api.call_count == 3
    assert guard.clean_until == 0
    gh.api.side_effect = GhError("gh: Forbidden (HTTP 403)")
    with pytest.raises(GhError, match="403"):
        guard.check()
    assert gh.api.call_count == 4
