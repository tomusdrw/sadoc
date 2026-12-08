"""Orchestrator-owned GitHub release assets for local build recipes."""

from __future__ import annotations

import hashlib
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import Config
from .gh import Gh, GhError
from .github_app import GitHubAppError

# Discovery may run inside an update that holds the same checked inputs.
# A parallel worker, or another repository, cannot inherit those mounts.
_current: ContextVar[tuple[str, list, Path] | None] = ContextVar("release_inputs", default=None)


class ReleaseInputError(ValueError):
    """An operator-declared release input could not be staged."""


@contextmanager
def stage(cfg: Config, gh: Gh, repo: str):
    """Supply verified bytes outside the checkout for the lifetime of the recipe."""
    entries = cfg.release_inputs_for(repo)
    if not entries:
        yield None
        return
    active = _current.get()
    if active and active[:2] == (repo, entries):
        yield active[2]
        return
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
        token = _current.set((repo, entries, root))
        try:
            yield root
        finally:
            _current.reset(token)
