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


def test_target_date_utc(monkeypatch):
    monkeypatch.setattr(
        registry, "_fetch", lambda *a, **kw: b'{"time":{"1.0":"2026-03-01T00:10:00+02:00"}}'
    )
    assert registry.release_date("npm", "pkg", "1.0") == "2026-02-28"
    assert registry.release_date("npm", "pkg", "2.0") is None


def test_sweep_uses_saved_group_and_respects_dry_run(tmp_path):
    import json

    from sadoc.config import Config
    from sadoc.pipeline import Worker
    from sadoc.state import State

    gh = Mock()
    state = State(tmp_path / "state.db")
    targets = [{"ecosystem": "npm", "name": name, "latest": "3.2.1"} for name in ("clean", "bad")]
    state.record_pr("o/r", 7, state="open", details={"updates": json.dumps(targets)})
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
    assert worker.sweep_malware() == 0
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
