"""Security advisory range matching."""

from __future__ import annotations

from sadoc import advisories


def test_version_in_comparison_range():
    assert advisories.version_in_range("4.17.21", ">= 4.0.0, <= 4.17.23")
    assert not advisories.version_in_range("4.18.0", ">= 4.0.0, <= 4.17.23")


def test_version_in_exact_range():
    assert advisories.version_in_range("4.17.23", "= 4.17.23")
    assert not advisories.version_in_range("4.17.22", "= 4.17.23")


def test_version_in_single_comparison():
    assert advisories.version_in_range("1.2.3", "< 1.2.4")
    assert not advisories.version_in_range("1.2.4", "< 1.2.4")


def test_unparsable_version_is_not_vulnerable():
    assert not advisories.version_in_range("not-a-version", "< 1.2.4")


def test_empty_range_is_not_vulnerable():
    assert not advisories.version_in_range("1.0.0", "")


def test_is_vulnerable_picks_the_matching_advisory():
    advisories_list = [
        {"ghsa": "GHSA-a", "range": ">= 2.0.0, < 2.5.0"},
        {"ghsa": "GHSA-b", "range": "< 1.9.0"},
    ]
    assert advisories.is_vulnerable("2.1.0", advisories_list)["ghsa"] == "GHSA-a"
    assert advisories.is_vulnerable("1.8.0", advisories_list)["ghsa"] == "GHSA-b"
    assert advisories.is_vulnerable("3.0.0", advisories_list) is None


def test_ecosystem_mapping():
    assert advisories.ECOSYSTEM_MAP["pip"] == "pypi"
    assert advisories.ECOSYSTEM_MAP["crates"] == "crates"


def test_security_exemption_checks_all_ranges_of_the_same_advisory():
    affected = {"ghsa": "A", "range": "< 1.0.2", "patched": "1.0.2"}
    target_affected = {"ghsa": "A", "range": ">= 2.0.0, < 2.0.3", "patched": "2.0.3"}
    assert not advisories.fixes_advisory("1.0.0", "2.0.1", [affected, target_affected])
    assert advisories.fixes_advisory("1.0.0", "2.0.3", [affected, target_affected])
    assert not advisories.fixes_advisory("1.0.0", "2.0.1", [{**affected, "patched": None}])
    assert not advisories.fixes_advisory("1.0.0", "2.0.1", [{**affected, "range": "< 2, ???"}])
