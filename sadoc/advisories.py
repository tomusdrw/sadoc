"""Security advisories, via the GitHub Advisory Database.

A dependency is "security-relevant" when its current version falls inside a
published advisory's vulnerable range. That promotes it to its own PR tier so
security fixes are never blocked behind a risky major bump.
"""

from __future__ import annotations

import random
import re
import time

from . import registry, semver
from .gh import GhError

# GitHub ecosystem names -> ours
ECOSYSTEM_MAP = {
    "npm": "npm",
    "rust": "crates",
    "crates": "crates",
    "pip": "pypi",
    "pypi": "pypi",
    "go": "go",
    "rubygems": "rubygems",
    "maven": "maven",
    "nuget": "nuget",
    "packagist": "packagist",
    "composer": "composer",
    "swift": "swift",
    "actions": "action",
}

_RANGE_PART = re.compile(r"^\s*(>=|<=|=|>|<)?\s*([0-9][^\s,]*)\s*$")


def _normalise_range(text: str) -> list[tuple[str, str]]:
    parts = []
    for chunk in re.split(r",", text or ""):
        chunk = chunk.strip()
        if not chunk:
            continue
        m = _RANGE_PART.match(chunk)
        if not m:
            continue
        op = m.group(1) or "="
        version = m.group(2).lstrip("v")
        parts.append((op, version))
    return parts


def version_in_range(version: str, range_text: str) -> bool:
    """Is `version` inside `range_text`?

    Supports the comparison-list form GitHub uses ("< 1.2.3, >= 1.0.0") and the
    single-comparison form ("< 1.2.3"). An empty or unparsable range is treated
    as "not vulnerable" - we never want to block a repo on a parse failure.
    """
    v = semver.parse(version)
    if v is None:
        return False
    parts = _normalise_range(range_text)
    if not parts:
        return False
    for op, target_text in parts:
        target = semver.parse(target_text)
        if target is None:
            continue
        cmp = semver.compare(v, target)
        ok = {
            "<": cmp < 0,
            "<=": cmp <= 0,
            "=": cmp == 0,
            ">=": cmp >= 0,
            ">": cmp > 0,
        }[op]
        if not ok:
            return False
    return True


class AdvisoryCache:
    """Per-package advisory lookups.

    The list endpoint returns advisories newest-first, so indexing a page of them
    would silently miss advisories for older packages. Querying by `affects`
    targets the package directly, which is both correct and far cheaper.
    """

    def __init__(self, gh):
        self.gh = gh
        self._cache: dict[tuple[str, str], list[dict]] = {}
        self._ts: dict[tuple[str, str], float] = {}

    def advisories_for(self, ecosystem: str, package: str) -> list[dict]:
        """Advisories affecting `package`. Cached per (ecosystem, package) for a day."""
        gh_eco = next((k for k, v in ECOSYSTEM_MAP.items() if v == ecosystem), None)
        if gh_eco is None or not package:
            return []
        key = (gh_eco, package.lower())
        now = time.time()
        if key in self._cache and now - self._ts.get(key, 0) < 86400:
            return self._cache[key]
        try:
            rows = self.gh.api_paginate(
                f"advisories?ecosystem={gh_eco}&affects={package}",
                limit=200,
                per_page=100,
            )
        except Exception:
            # Retry a failed lookup on the next job, even in a long-lived service.
            return []
        out: list[dict] = []
        for row in rows:
            if row.get("withdrawn_at"):
                continue
            for vuln in row.get("vulnerabilities") or []:
                pkg = (vuln.get("package") or {}).get("name")
                vuln_eco = (vuln.get("package") or {}).get("ecosystem")
                if vuln_eco and ECOSYSTEM_MAP.get(vuln_eco) != ecosystem:
                    continue
                if not pkg or pkg.lower() != package.lower():
                    continue
                out.append(
                    {
                        "ghsa": row.get("ghsa_id"),
                        "severity": row.get("severity"),
                        "summary": row.get("summary"),
                        "range": vuln.get("vulnerable_version_range", ""),
                        "patched": vuln.get("first_patched_version"),
                    }
                )
        self._cache[key] = out
        self._ts[key] = now
        return out


def is_vulnerable(current: str, advisories: list[dict]) -> dict | None:
    """Return the first advisory whose vulnerable range contains `current`."""
    for adv in advisories:
        if version_in_range(current, adv.get("range", "")):
            return adv
    return None


def fixes_advisory(current: str, target: str, rows: list[dict]) -> bool:
    """Require a matching vulnerable range and a confirmed patched target."""
    proposed = semver.parse(target)
    if proposed is None:
        return False
    candidates = set()
    blocked = set()
    for row in rows:
        advisory = row.get("ghsa")
        if not advisory:
            continue
        affected = row.get("range") or ""
        parts = [_RANGE_PART.fullmatch(part) for part in affected.split(",")]
        if not all(part and semver.parse(part[2]) for part in parts) or version_in_range(
            target, affected
        ):
            blocked.add(advisory)
            continue
        patched = row.get("patched")
        fixed = semver.parse(patched) if isinstance(patched, str) else None
        if fixed and semver.compare(proposed, fixed) >= 0 and version_in_range(current, affected):
            candidates.add(advisory)
    return bool(candidates - blocked)


_MALWARE_ECOSYSTEMS = {
    "npm": "npm",
    "crates": "rust",
    "pypi": "pip",
    "go": "go",
    "composer": "composer",
    "action": "actions",
}


class AdvisoryUnavailable(GhError):
    """An exact release could not be checked after retrying transient failures."""

    def __init__(self, ecosystem, name, version, status):
        self.target = (ecosystem, name, version)
        super().__init__(
            f"Malware check unavailable for {ecosystem} {name}@{version} "
            f"(HTTP {status} after three attempts)"
        )


def _lookup_malware(gh, ecosystem, name, version):
    # A comma separates multiple targets in the affects query.
    if not re.fullmatch(r"@?[\w./+-]+", name) or not re.fullmatch(r"[\w.+!-]+", version):
        raise ValueError("cannot query an exact advisory target")
    for attempt in range(3):
        try:
            rows = gh.api(
                "advisories",
                type="malware",
                ecosystem=ecosystem,
                affects=f"{name}@{version}",
                is_withdrawn=False,
                per_page=1,
            )
            break
        except GhError as exc:
            status = re.search(r"\(HTTP (502|503|504)\)", str(exc))
            if not status:
                raise
            if attempt == 2:
                raise AdvisoryUnavailable(ecosystem, name, version, status[1]) from exc
            time.sleep(random.uniform(0.5, 1.0) * 2**attempt)
    if not isinstance(rows, list):
        raise ValueError("unexpected malware advisory response")
    for row in rows:
        if row.get("type") != "malware" or row.get("withdrawn_at"):
            continue
        identifier = row.get("ghsa_id", "")
        if not re.fullmatch(r"GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}", identifier):
            raise ValueError("invalid malware advisory identifier")
        return (
            f"Malware advisory for `{name}@{version}`: https://github.com/advisories/{identifier}"
        )
    return None


def malware_reason(gh, targets: list[dict], *, cache=None) -> str | None:
    """Let GitHub match the proposed version using its ecosystem semantics."""
    checked = {} if cache is None else cache
    error = None
    for target in targets:
        try:
            source, name = registry.registry_target(target["ecosystem"], target["name"])
            ecosystem = _MALWARE_ECOSYSTEMS.get(source)
            if not ecosystem:
                continue
            key = ecosystem, name, target["latest"]
            if key not in checked:
                checked[key] = _lookup_malware(gh, *key)
            if checked[key]:
                return checked[key]
        except Exception as exc:
            # One unavailable lookup must not hide a confirmed match later in the group.
            error = exc
    if error is not None:
        raise error
    return None


class PublicationCheck:
    """Share a recent clean result between pushing and opening one PR."""

    def __init__(self, gh, targets):
        self.gh = gh
        self.targets = targets
        self.clean_until = 0.0

    def check(self) -> str | None:
        now = time.monotonic()
        if now < self.clean_until:
            return None
        reason = malware_reason(self.gh, self.targets)
        if reason is None:
            self.clean_until = now + 15
        return reason
