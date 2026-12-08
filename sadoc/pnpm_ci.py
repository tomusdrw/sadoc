"""Preserve pnpm's tracked CI build approval policy in discovered recipes."""

import re
from textwrap import dedent

from .gitops import Git, GitError

_SETTING = re.compile(
    r"""(?ix)(?:\b(?:p?npm_config_)?strict[-_]dep[-_]builds|--config\.strict-dep-builds)"""
    r"""\s*(?:=|\s)\s*['"]?(?:false|0)\b|--no-strict-dep-builds\b"""
)
_INSTALL = re.compile(r"(?:^|\s)(?:corepack\s+)?pnpm\s+(?:install|i)\b")
_MESSAGE = (
    "The recipe disables pnpm strict dependency builds. Run the CI frozen install "
    "with the tracked build policy and retain its original exit code and diagnostic."
)


def _mapping(text: str) -> dict[str, str]:
    """Read direct keys from a block mapping in the tracked workflow."""
    text = dedent(text.strip("\n"))
    keys = list(re.finditer(r"""(?m)^["']?([\w.-]+)["']?:[ \t]*""", text))
    return {
        key[1]: text[key.end() : keys[i + 1].start() if i + 1 < len(keys) else None].rstrip()
        for i, key in enumerate(keys)
    }


def _env_override(env: str, inherited: bool) -> bool:
    values = {key.lower(): value for key, value in _mapping(env).items()}
    for key in ("pnpm_config_strict_dep_builds", "npm_config_strict_dep_builds"):
        if key in values:
            return values[key].partition(" #")[0].strip().strip("\"'").lower() in ("false", "0")
    return inherited


def _installs(text: str):
    """Yield the explicit policy applying to each literal pnpm install step."""
    workflow = _mapping(
        "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    )
    default = _env_override(workflow.get("env", ""), False)
    for job in _mapping(workflow.get("jobs", "")).values():
        fields = _mapping(job)
        job_policy = _env_override(fields.get("env", ""), default)
        steps = dedent(fields.get("steps", "").strip("\n"))
        for raw in re.split(r"(?m)^(?=- )", steps):
            step = _mapping("  " + raw[2:]) if raw.startswith("- ") else {}
            step_policy = _env_override(step.get("env", ""), job_policy)
            for line in step.get("run", "").splitlines():
                line = line.partition(" #")[0].strip()
                if _INSTALL.search(line):
                    yield bool(_SETTING.search(line)) or step_policy


def allows_override(git: Git | None, ref: str = "HEAD") -> bool:
    policies = []
    if git is not None:
        try:
            paths = git._run("ls-tree", "-r", "--name-only", "-z", ref, "--", ".github/workflows")
            for path in paths.split("\0"):
                if path.endswith((".yml", ".yaml")):
                    policies.extend(_installs(git._run("show", f"{ref}:{path}")))
        except GitError:
            return False
    return bool(policies) and all(policies)


def validate(git: Git | None, *commands: str | None, ref: str = "HEAD") -> None:
    if any(_SETTING.search(command or "") for command in commands) and not allows_override(
        git, ref
    ):
        raise ValueError(_MESSAGE)
