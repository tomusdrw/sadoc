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
