import sqlite3

import pytest

from sadoc.run_catalog import RunCatalog


@pytest.fixture
def catalog():
    return RunCatalog(sqlite3.connect(":memory:"))


def get(catalog, repo, key):
    return next(run for run in catalog.list(repo) if run["id"] == key)


def test_defaults_and_repo_isolation(catalog):
    assert catalog.enabled("owner/a", "scan")
    catalog.set_override("owner/a", "scan", {"enabled": False})
    assert not catalog.enabled("owner/a", "scan")
    assert catalog.enabled("owner/b", "scan")
    with pytest.raises(ValueError):
        catalog.set_override("owner/a", "scan", {"prompt": "change built-in"})
    catalog.set_override("owner/a", "scan", {"enabled": None})
    assert catalog.enabled("owner/a", "scan")


def test_custom_inheritance_and_reset(catalog):
    key = catalog.save_template(None, {"name": "Docs", "prompt": "Check docs"})
    assert not catalog.enabled("owner/a", key)
    catalog.set_override("owner/a", key, {"enabled": True, "prompt": "Check CLI help"})
    catalog.save_template(key, {"name": "Manual", "prompt": "Check examples"})
    assert get(catalog, "owner/a", key)["prompt"] == "Check CLI help"
    catalog.set_override("owner/a", key, {"prompt": None})
    run = get(catalog, "owner/a", key)
    assert run["prompt"] == "Check examples" and run["enabled"]
    assert run["mode"] == "report"


def test_claim_and_result(catalog):
    key = catalog.save_template(None, {"name": "Docs", "prompt": "Check docs"})
    assert catalog.claim("owner/a", key, "2026-01-01")
    assert not catalog.claim("owner/a", key, "2026-01-01")
    catalog.finish("owner/a", key, "2026-01-01", {"status": "reported"})
    assert get(catalog, "owner/a", key)["result"]["status"] == "reported"
    assert catalog.claim("owner/a", key, "2026-01-02")


@pytest.mark.parametrize("fields", [{"enabled": 1}, {"mode": "push"}, {"prompt": "  "}, {"foo": 1}])
def test_bad_override(catalog, fields):
    with pytest.raises(ValueError):
        catalog.set_override("o/r", "installation-guide", fields)


def test_schedulers_share_claim_and_partial_settings(tmp_path):
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as a, sqlite3.connect(path) as b:
        first, second = RunCatalog(a), RunCatalog(b)
        key = first.save_template(None, {"name": "Readme", "prompt": "Check commands"})
        first.set_override("Owner/Repo", key, {"enabled": True})
        second.set_override("owner/repo", key, {"allow_network": False})
        assert first.claim("Owner/Repo", key, "2026-01-01")
        assert not second.claim("owner/repo", key, "2026-01-01")
        settings = get(second, "Owner/Repo", key)
        assert settings["enabled"] and settings["allow_network"] is False


def definition(catalog, key):
    return next(run for run in catalog.definitions() if run["id"] == key)


def test_scope_and_global_switch_apply_to_existing_and_future_repos(catalog):
    fields = {"name": "Readme", "prompt": "Check commands"}
    scope = {"mode": "all", "repos": ["O/Excluded", "o/excluded"]}
    key = catalog.save_template(None, fields, enabled=True, scope=scope)
    assert definition(catalog, key)["scope"] == {"mode": "all", "repos": ["o/excluded"]}
    for repo, expected in (("O/Excluded", False), ("o/future", True)):
        assert get(catalog, repo, key)["enabled"] is expected
        assert catalog.enabled(repo, key) is expected

    catalog.save_template(key, fields, enabled=False)
    assert not get(catalog, "o/future", key)["enabled"]
    assert not catalog.enabled("o/future", key)
    catalog.save_template(key, fields, enabled=True)
    assert catalog.enabled("o/future", key)
    assert not catalog.enabled("o/excluded", key)


def test_preexisting_repository_choices_become_scope_and_can_be_replaced(catalog):
    catalog.conn.executemany(
        "INSERT INTO run_overrides VALUES (?,?,?)",
        [
            ("O/One", "installation-guide", '{"enabled":true,"mode":"pr"}'),
            ("o/two", "installation-guide", '{"enabled":false}'),
            ("O/One", "scan", '{"enabled":false}'),
            ("o/two", "scan", '{"enabled":true}'),
        ],
    )
    catalog.conn.commit()
    catalog = RunCatalog(catalog.conn)
    assert definition(catalog, "installation-guide")["enabled"] is True
    assert definition(catalog, "installation-guide")["scope"] == {
        "mode": "selected",
        "repos": ["o/one"],
    }
    assert definition(catalog, "scan")["scope"] == {"mode": "all", "repos": ["o/one"]}

    catalog.save_template("scan", {}, scope={"mode": "selected", "repos": ["O/One"]})
    fields = {"name": "Guide", "prompt": "Check it"}
    catalog.save_template("installation-guide", fields, scope={"mode": "all", "repos": ["o/one"]})
    for key, expected in (("installation-guide", False), ("scan", True)):
        assert catalog.enabled("O/One", key) is expected
        assert get(catalog, "O/One", key)["enabled"] is expected
        assert catalog.enabled("o/future", key) is not expected
    assert get(catalog, "o/one", "installation-guide")["mode"] == "pr"


@pytest.mark.parametrize(
    "scope",
    [
        {"mode": "unknown", "repos": []},
        {"mode": "all", "repos": "o/one"},
        {"mode": "selected", "repos": [1]},
        {"mode": "all", "repos": ["bad"]},
    ],
)
def test_bad_scope_leaves_settings_unchanged(catalog, scope):
    key = catalog.save_template(None, {"name": "Old", "prompt": "Original"})
    with pytest.raises(ValueError):
        catalog.save_template(key, {"name": "New", "prompt": "Changed"}, enabled=False, scope=scope)
    run = definition(catalog, key)
    assert run["name"] == "Old"
    assert run["scope"] == {"mode": "selected", "repos": []}
    assert run["enabled"]


def test_edit_example_replaces_its_optional_settings(catalog):
    catalog.save_template("installation-guide", {"name": "Docs", "prompt": "Review instructions"})
    assert definition(catalog, "installation-guide")["verification"] == ""
