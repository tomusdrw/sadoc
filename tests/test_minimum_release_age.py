from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from sadoc import detect, registry
from sadoc.config import ConfigError, parse
from sadoc.detect import Update
from sadoc.pipeline import Worker
from sadoc.state import State


@pytest.mark.parametrize(
    "setting",
    [
        "minimum_release_age_days = -1",
        "minimum_release_age_days = true",
        "minimum_release_age_days = 1.5",
        'exempt_security_fixes = "false"',
    ],
)
@pytest.mark.parametrize("section", ["scope", 'repos."o/r"'])
def test_invalid_policy(setting, section):
    with pytest.raises(ConfigError):
        parse(f"[{section}]\n" + setting)


def test_age_and_first_observation(tmp_path, monkeypatch):
    cfg = parse("[scope]\nminimum_release_age_days = 2\nexempt_security_fixes = false")
    db = tmp_path / "state.db"
    update = Update(
        "o/r",
        "package.json",
        "npm",
        "pkg",
        "deps",
        "runtime",
        "1.0.0",
        "2.0.0",
        "major",
        "^1",
        installed="1.0.0",
    )
    monkeypatch.setattr(detect, "detect_repo", lambda *a, **kw: [update])
    published = Mock(return_value=datetime.fromtimestamp(100, UTC))
    monkeypatch.setattr(registry, "release_time", published)

    def scan(now):
        monkeypatch.setattr("time.time", lambda: now)
        state = State(db)
        try:
            return Worker(cfg, Mock(), state).detect_repo("o", "r", "main")
        finally:
            state.close()

    assert scan(100 + 2 * 86400 - 1) == []
    assert scan(100 + 2 * 86400) == [update]
    published.return_value = None
    update.latest = "3.0.0"
    assert scan(200000) == []
    assert scan(200000 + 2 * 86400) == [update]
    update.latest = "4.0.0"
    assert scan(200000 + 2 * 86400) == []


def test_only_fix_for_affected_install_bypasses_wait(tmp_path, monkeypatch):
    cfg = parse("[scope]\nminimum_release_age_days = 3")
    update = Update(
        "o/r",
        "package.json",
        "npm",
        "pkg",
        "deps",
        "runtime",
        "1.0.0",
        "1.0.2",
        "patch",
        "^1.0.0",
        installed="1.0.0",
    )
    monkeypatch.setattr(detect, "detect_repo", lambda *a, **kw: [update])
    monkeypatch.setattr(registry, "release_time", lambda *a: datetime.now(UTC))
    worker = Worker(cfg, Mock(), State(tmp_path / "state.db"))
    worker.adv_cache.advisories_for = Mock(
        return_value=[{"ghsa": "A", "range": ">= 1.0.0, < 1.0.2", "patched": "1.0.2"}]
    )

    def scan():
        return worker.detect_repo("o", "r", "main")

    assert scan() == [update]
    cfg.exempt_security_fixes = False
    assert scan() == []
    cfg.exempt_security_fixes = True
    update.latest = "1.0.1"
    assert scan() == []
    update.latest = "1.0.3"
    update.installed = "1.0.2"
    assert scan() == []
    update.installed = None
    assert scan() == []
    update.constraint = "1.0.0"
    assert scan() == [update]


def test_action_age_follows_full_release_and_default_skips_lookup(tmp_path, monkeypatch):
    cfg = parse("")
    gh = Mock()
    gh.repo_tree.return_value = [{"type": "blob", "path": ".github/workflows/ci.yml"}]
    gh.file_text.return_value = "    - uses: actions/checkout@v4"
    monkeypatch.setattr(registry, "latest_for", lambda *a, **kw: "v5.1.1")
    published = Mock(return_value=datetime.now(UTC))
    monkeypatch.setattr(registry, "release_time", published)
    worker = Worker(cfg, gh, State(tmp_path / "state.db"))
    assert [u.latest for u in worker.detect_repo("o", "r", "main")] == ["v5"]
    published.assert_not_called()
    cfg.minimum_release_age_days = 2
    assert worker.detect_repo("o", "r", "main") == []
    published.assert_called_once_with("action", "actions/checkout", "v5.1.1")


def test_repo_overrides_resolve_each_setting_independently(tmp_path, monkeypatch):
    cfg = parse("""
        [scope]
        minimum_release_age_days = 3
        exempt_security_fixes = true
        [repos.lib]
        exempt_security_fixes = false
        [repos."one/lib"]
        minimum_release_age_days = 0
        [repos."two/lib"]
        minimum_release_age_days = 7
        [repos."three/lib"]
        exempt_security_fixes = true
    """)
    update = Update(
        "one/lib",
        "package.json",
        "npm",
        "pkg",
        "deps",
        "runtime",
        "1.0.0",
        "1.0.1",
        "patch",
        "1.0.0",
    )
    monkeypatch.setattr(detect, "detect_repo", lambda *a, **kw: [update])
    published = Mock(return_value=datetime.fromtimestamp(100, UTC))
    monkeypatch.setattr(registry, "release_time", published)
    monkeypatch.setattr("time.time", lambda: 101)
    worker = Worker(cfg, Mock(), State(tmp_path / "state.db"))
    worker.adv_cache.advisories_for = Mock(
        return_value=[{"ghsa": "A", "range": "< 1.0.1", "patched": "1.0.1"}]
    )
    assert worker.detect_repo("one", "lib", "main") == [update]
    published.assert_not_called()
    assert worker.detect_repo("two", "lib", "main") == []
    assert worker.detect_repo("three", "lib", "main") == [update]
    assert worker.detect_repo("other", "app", "main") == [update]
    monkeypatch.setattr("time.time", lambda: 100 + 3 * 86400)
    assert worker.detect_repo("other", "lib", "main") == [update]
    assert worker.detect_repo("two", "lib", "main") == []
