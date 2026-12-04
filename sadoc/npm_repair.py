"""Lockfile-only recovery of a missing export from a direct npm dependency."""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

from . import manifests, registry
from .gitops import Git
from .piworker import PiError

_MANIFEST = "package.json"
_LOCKFILE = "package-lock.json"
_PACKAGE = r"(?:@[a-z0-9._-]+/)?[a-z0-9][a-z0-9._-]*"
_SAVE_FLAGS = {
    "dependencies": "--save-prod",
    "devDependencies": "--save-dev",
    "optionalDependencies": "--save-optional",
}


def _read_object(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{path.name} must be a regular file")
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must be a JSON object")
    return data


@dataclass(frozen=True)
class NpmRepair:
    dependency: manifests.Dep
    release: registry.NpmRelease
    lock_version: int

    def command(self, root: Path) -> str:
        return shlex.join(
            [
                "npm",
                "install",
                "--prefix",
                str(root),
                "--package-lock-only",
                f"--lockfile-version={self.lock_version}",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                "--save",
                "--save-exact",
                _SAVE_FLAGS[self.dependency.section],
                "--",
                f"{self.dependency.name}@{self.release.version}",
            ]
        )

    def keep_lockfile(self, git: Git, base: str) -> None:
        """Check npm's output, revert its temporary manifest pin and keep the lock."""
        try:
            manifest = json.loads(git._run("show", f"{base}:{_MANIFEST}"))
            original = json.loads(git._run("show", f"{base}:{_LOCKFILE}"))
            section, name = self.dependency.section, self.dependency.name
            expected_manifest = {
                **manifest,
                section: {**manifest[section], name: self.release.version},
            }
            if _read_object(git.path / _MANIFEST) != expected_manifest:
                raise ValueError("npm did not apply only the selected temporary manifest pin")
            lock = _read_object(git.path / _LOCKFILE)
            packages = lock["packages"]
            original_packages = original["packages"]
            if lock["lockfileVersion"] != self.lock_version:
                raise ValueError("npm changed the lockfile format")
            root = packages[""]
            if root[section][name] != self.release.version:
                raise ValueError("npm did not record the selected pin in the lockfile root")
            root[section][name] = manifest[section][name]
            if root != original_packages[""]:
                raise ValueError("npm changed the lockfile root declarations")
            selected = packages[f"node_modules/{name}"]
            if selected["version"] != self.release.version:
                raise ValueError("npm did not lock the selected release")
            if selected.get("integrity") != self.release.integrity:
                raise ValueError("the locked release does not match the registry integrity")
            for other in manifests.parse_package_json(json.dumps(manifest), _MANIFEST):
                if other.name == name:
                    continue
                entry = f"node_modules/{other.name}"
                before = original_packages.get(entry, {})
                after = packages.get(entry, {})
                if any(
                    before.get(key) != after.get(key)
                    for key in ("version", "resolved", "integrity")
                ):
                    raise ValueError(
                        f"npm changed the resolution of direct dependency {other.name}"
                    )
            changed = git._run("diff", "--name-only", base)
            if set(changed.splitlines()) != {_MANIFEST, _LOCKFILE}:
                raise ValueError("npm made unexpected tracked changes")
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            raise PiError(f"could not validate the npm lockfile repair: {exc}") from exc

        git.clean(include_ignored=True, ref=base)
        (git.path / _LOCKFILE).write_text(json.dumps(lock, indent=2, ensure_ascii=False) + "\n")


def inputs_changed(git: Git) -> bool:
    return bool(
        git._run("status", "--porcelain", "--untracked-files=no", "--", _MANIFEST, _LOCKFILE)
    )


def select(git: Git, failure: str) -> NpmRepair | None:
    """Match Node's replayed error to the root npm lockfile and direct dependency."""
    root = re.escape(str(git.path.resolve()))
    errors = set(
        re.findall(
            r"^Error \[ERR_PACKAGE_PATH_NOT_EXPORTED\]: Package subpath '(\./[^'\n]+)'"
            rf' is not defined by "exports" in {root}/node_modules/({_PACKAGE})/package\.json'
            r"( imported from [^\n]+)?$",
            failure,
            flags=re.M,
        )
    )
    if len(errors) != 1:
        return None
    subpath, name, importer = errors.pop()
    try:
        manifest_path = git.path / _MANIFEST
        lock_path = git.path / _LOCKFILE
        manifest = _read_object(manifest_path)
        lock = _read_object(lock_path)
        lock_version = lock["lockfileVersion"]
        if (
            lock_version not in (2, 3)
            or "workspaces" in manifest
            or (git.path / "npm-shrinkwrap.json").exists()
            or set(git._run("ls-files", "--", _MANIFEST, _LOCKFILE).splitlines())
            != {_LOCKFILE, _MANIFEST}
            or inputs_changed(git)
        ):
            return None
        matches = [
            dep
            for dep in manifests.parse_package_json(json.dumps(manifest), _MANIFEST)
            if dep.name == name
        ]
        if len(matches) != 1 or matches[0].section not in _SAVE_FLAGS:
            return None
        dependency = matches[0]
        packages = lock["packages"]
        entry = packages[f"node_modules/{name}"]
        current = entry["version"]
        if (
            not isinstance(current, str)
            or entry.get("link")
            or entry.get("name", name) != name
            or packages[""][dependency.section][name] != dependency.constraint
        ):
            return None
        installed_path = git.path.resolve() / "node_modules" / name / _MANIFEST
        if installed_path.resolve() != installed_path:
            return None
        installed = _read_object(installed_path)
        if installed.get("name") != name or installed.get("version") != current:
            return None
    except (ValueError, OSError, KeyError, TypeError, AttributeError, RuntimeError):
        return None
    target = registry.npm_subpath_upgrade(
        name, current, dependency.constraint, subpath, "import" if importer else "require"
    )
    return NpmRepair(dependency, target, lock_version) if target else None
