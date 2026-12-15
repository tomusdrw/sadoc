"""Orchestrator-owned GitHub release assets for local build recipes."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import Config, ConfigError, validate_release_inputs, validate_release_repo
from .gh import Gh, GhError
from .github_app import GitHubAppError


@dataclass
class _Snapshot:
    cfg: Config
    repo: str
    entries: list[dict]
    root: Path | None = None


# Pin one snapshot across cache lookup, nested discovery and verification.
_current: ContextVar[_Snapshot | None] = ContextVar("release_inputs", default=None)


class ReleaseInputError(ValueError):
    """A release input could not be resolved or staged."""


def auto_enabled(cfg: Config, repo: str, checkout: Path | None) -> bool:
    settings = cfg.repos.get(repo, {})
    enabled = settings.get("auto_release_inputs", "release_inputs" not in settings)
    if not enabled or checkout is None:
        return False
    owner = repo.partition("/")[0].casefold()
    if not owner or owner not in {name.casefold() for name in (cfg.owner, *cfg.owners)}:
        return False
    # The checkout is only a hint to avoid API calls on unrelated projects.
    return (checkout / "help/publication.json").is_file()


def _discover(gh: Gh, repo: str) -> list[dict]:
    """Read immutable blobs from a single GitHub default-branch tree."""
    validate_release_repo(repo)
    owner, name = repo.split("/")
    if gh.repo_info(owner, name)["full_name"].casefold() != repo.casefold():
        raise ReleaseInputError(f"release input repository no longer matches {repo}")
    # Without a ref the commits endpoint selects the repository's default
    # branch. Pin the tree by SHA so a tag, PR or later push cannot redirect it.
    commits = gh.api(f"repos/{repo}/commits", per_page=1)
    if not commits or not re.fullmatch("[0-9a-f]{40}", commits[0]["sha"]):
        raise ReleaseInputError(f"cannot resolve default branch for release inputs in {repo}")
    tree = gh.api(f"repos/{repo}/git/trees/{commits[0]['sha']}?recursive=1")
    if tree["truncated"] is not False:
        raise ReleaseInputError(f"cannot discover release inputs for {repo}: truncated tree")
    paths = {item["path"]: item for item in tree["tree"]}

    def document(path: str) -> dict:
        item = paths[path]
        sha = item["sha"]
        if (
            item["mode"] not in ("100644", "100755")
            or item["size"] > 1024 * 1024
            or not re.fullmatch("[0-9a-f]{40}", sha)
        ):
            raise ReleaseInputError(f"invalid release input manifest {repo}:{path}")
        blob = gh.api(f"repos/{repo}/git/blobs/{sha}")
        if blob["encoding"] != "base64":
            raise ReleaseInputError(f"cannot decode release input manifest {repo}:{path}")
        try:
            return json.loads(base64.b64decode(blob["content"]))
        except (ValueError, RecursionError):
            raise ReleaseInputError(f"invalid release input JSON in {repo}:{path}") from None

    index = "help/publication.json"
    if index not in paths or "package.json" not in paths:
        return []
    # Only use the script name as a marker. Never run project code with GitHub access.
    marker = document("package.json").get("scripts", {}).get("help:release-inputs")
    if not isinstance(marker, str) or not marker.strip():
        return []
    extra = [path for path in paths if re.fullmatch(r"src/lib/help/[^/]+-publication\.json", path)]
    if len(extra) > 64:
        raise ReleaseInputError(f"too many release input manifests for {repo}")
    guides = list(document(index)["guides"].values())
    guides.extend(document(path) for path in extra)
    entries = []
    for guide in guides:
        if guide["status"] == "draft":
            continue
        bundle = guide["bundle"]
        if guide["status"] != "published" or set(bundle) != {"assetName", "releaseTag", "sha256"}:
            raise ReleaseInputError(f"invalid published release input for {repo}")
        entries.append(
            {"tag": bundle["releaseTag"], "asset": bundle["assetName"], "sha256": bundle["sha256"]}
        )
    if len(entries) > 128:
        raise ReleaseInputError(f"too many release inputs for {repo}")
    validate_release_inputs(repo, entries)
    return sorted(entries, key=lambda pin: pin["asset"])


@contextmanager
def resolve(cfg: Config, gh: Gh, repo: str, checkout: Path | None):
    active = _current.get()
    if active and active.cfg is cfg and active.repo == repo:
        yield active
        return
    entries = cfg.release_inputs_for(repo)
    if auto_enabled(cfg, repo, checkout):
        try:
            entries = _discover(gh, repo)
        except ReleaseInputError:
            raise
        except (GhError, GitHubAppError, OSError, subprocess.SubprocessError):
            raise ReleaseInputError(f"could not fetch release input manifests for {repo}") from None
        except ConfigError as exc:
            raise ReleaseInputError(f"invalid release inputs for {repo}: {exc}") from None
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ReleaseInputError(
                f"could not validate release input manifests for {repo}"
            ) from None
    snapshot = _Snapshot(cfg, repo, entries)
    token = _current.set(snapshot)
    try:
        yield snapshot
    finally:
        _current.reset(token)


@contextmanager
def stage(cfg: Config, gh: Gh, repo: str, checkout: Path | None = None):
    """Supply verified bytes outside the checkout for the lifetime of the recipe."""
    with resolve(cfg, gh, repo, checkout) as snapshot:
        if not snapshot.entries or snapshot.root is not None:
            yield snapshot.root
            return
        with _download(gh, repo, snapshot.entries) as root:
            snapshot.root = root
            try:
                yield root
            finally:
                snapshot.root = None


@contextmanager
def _download(gh: Gh, repo: str, entries: list[dict]):
    # The shell's /tmp is masked. Only this directory is explicitly mounted,
    # read-only, and the shared writable tool cache never holds the downloads.
    with TemporaryDirectory(prefix="sadoc-release-inputs-", dir="/tmp") as directory:
        root = Path(directory)
        for entry in entries:
            asset = entry["asset"]
            target = root / asset
            source = f"{repo}@{entry['tag']}/{asset}"
            try:
                gh.run(
                    "release",
                    "download",
                    entry["tag"],
                    "--repo",
                    f"github.com/{repo}",
                    "--pattern",
                    asset,
                    "--output",
                    str(target),
                )
                with target.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
            except (GhError, GitHubAppError, OSError, subprocess.SubprocessError):
                # gh diagnostics may contain a private signed download URL.
                raise ReleaseInputError(f"could not download release input {source}") from None
            if digest != entry["sha256"]:
                raise ReleaseInputError(
                    f"release input SHA-256 mismatch for {source} (expected {entry['sha256']})"
                )
        yield root
