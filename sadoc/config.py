"""Configuration loading for sadoc."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from datetime import time
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Everything sadoc owns lives under one root: the configuration, the secrets,
# the state database, the logs, the reports, the repository checkouts and the
# tool caches. One folder to inspect, back up or wipe, rather than a piece in
# .config, a piece in .local/share and a piece in .cache.
HOME = Path.home() / ".sadoc"
DEFAULT_CONFIG = HOME / "config.toml"
DEFAULT_RULES_FILE = "~/.config/agents/AGENTS.md"
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROMPT_WALL_CLOCK = 1800
DEFAULT_PROMPT_INACTIVITY = 600
# Pi's provider request timer takes a signed 32-bit millisecond delay.
MAX_PROMPT_INACTIVITY = (2**31 - 1) // 1000


class ConfigError(Exception):
    """The configuration says something that cannot be honoured."""


@dataclass(frozen=True)
class Service:
    start: time | None = None
    end: time | None = None
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))
    min_interval_hours: int = 12
    max_interval_hours: int = 720
    reminder_time: time | None = None
    ui: bool = True
    ui_host: str = "127.0.0.1"
    ui_port: int = 8765


def _service_from(data: object) -> Service:
    if not isinstance(data, dict):
        raise ConfigError("service must be a TOML table")
    try:
        zone = ZoneInfo(data.get("timezone", "UTC"))
    except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
        raise ConfigError("service.timezone must name an IANA time zone, e.g. UTC") from exc

    start = end = None
    window = data.get("window", "24/7")
    if window != "24/7":
        if not isinstance(window, str) or not re.fullmatch(
            r"[0-2][0-9]:[0-5][0-9]-[0-2][0-9]:[0-5][0-9]", window
        ):
            raise ConfigError('service.window must be "24/7" or "HH:MM-HH:MM"')
        try:
            start, end = (time.fromisoformat(value) for value in window.split("-"))
        except ValueError as exc:
            raise ConfigError("invalid clock time in service.window") from exc
        if start == end:
            raise ConfigError('service.window needs distinct times; use "24/7" for all day')

    minimum = data.get("min_interval_hours", Service.min_interval_hours)
    maximum = data.get("max_interval_hours", Service.max_interval_hours)
    if type(minimum) is not int or type(maximum) is not int or not 1 <= minimum <= maximum:
        raise ConfigError(
            "service interval bounds must be positive whole hours, minimum <= maximum"
        )
    reminder = None
    if "reminder_time" in data:
        value = data["reminder_time"]
        if not isinstance(value, str) or not re.fullmatch(
            r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value
        ):
            raise ConfigError('service.reminder_time must be a local time in "HH:MM" format')
        reminder = time.fromisoformat(value)
    ui = data.get("ui", Service.ui)
    if type(ui) is not bool:
        raise ConfigError("service.ui must be a boolean")
    ui_host = data.get("ui_host", Service.ui_host)
    if not isinstance(ui_host, str) or not ui_host.strip():
        raise ConfigError("service.ui_host must be a non-empty string")
    ui_port = data.get("ui_port", Service.ui_port)
    if type(ui_port) is not int or not 0 <= ui_port <= 65535:
        raise ConfigError("service.ui_port must be an integer from 0 to 65535")
    return Service(start, end, zone, minimum, maximum, reminder, ui, ui_host.strip(), ui_port)


@dataclass
class ModelSpec:
    provider: str = "local"
    model: str = "local-model"
    base_url: str = "http://127.0.0.1:8080/v1"
    context: int = 262144
    max_tokens: int = 16384
    reasoning: bool = True
    reasoning_effort: int | float | str | None = None


@dataclass(frozen=True)
class Timeouts:
    # Omitted overrides let each prompt keep its existing budget.
    prompt_wall_clock: int | None = None
    prompt_inactivity: int | None = None
    note_generation: int = 900

    @property
    def wall_clock(self) -> int:
        return self.prompt_wall_clock or DEFAULT_PROMPT_WALL_CLOCK

    @property
    def inactivity(self) -> int:
        return self.prompt_inactivity or DEFAULT_PROMPT_INACTIVITY


@dataclass
class Config:
    owner: str = ""
    github_app_id: int | None = None
    owners: list[str] = field(default_factory=list)
    state_db: Path = HOME / "state.db"
    workdir: Path = HOME / "work"
    agent_dir: Path = HOME / "pi-agent"
    report_dir: Path = HOME / "reports"
    rules_file: str = DEFAULT_RULES_FILE

    # schedule
    window_start: str = "01:00"
    window_end: str = "07:00"
    max_prs_per_night: int = 5
    max_attempts: int = 3
    max_repos_per_night: int = 0  # 0 = unlimited (bounded by max_prs_per_night)

    run_workers: int = 1
    run_require_slots: bool = False

    # scope
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    skip_forks: bool = True
    minimum_release_age_days: int = 0
    exempt_security_fixes: bool = True
    max_inactive_days: int = 365
    min_outdated_count: int = 1

    # merge
    auto_merge_tiers: list[str] = field(default_factory=lambda: ["A"])
    require_checks: bool = True
    require_no_review_requests: bool = True
    require_no_unresolved_threads: bool = True

    # sandbox
    allow_network: bool = True
    scrub_env: bool = True

    # behaviour
    dry_run: bool = False
    tier_b_major: bool = True
    tier_c_security: bool = True

    # notifications
    notify: dict = field(
        default_factory=lambda: {
            "enabled": False,
            "backend": "none",
            "review_reminder_hours": 24,
            "merge_reminder_hours": 48,
        }
    )

    # the voice Sadoc writes in
    persona: dict = field(default_factory=dict)

    # rootless containers, for test environments that would otherwise be
    # installed onto the machine
    allow_containers: bool = False
    container_runtime: str = "podman"

    # stop Dependabot competing with this tool in the repositories it handles
    disable_dependabot: bool = True

    models: dict[str, ModelSpec] = field(default_factory=dict)
    default_model: ModelSpec = field(default_factory=ModelSpec)

    # per-repo overrides: {"repo": {"verify": "...", "skip": bool, ...}}
    repos: dict[str, dict] = field(default_factory=dict)
    timeouts: Timeouts = field(default_factory=Timeouts)
    service: Service = field(default_factory=Service)

    @property
    def base_model(self) -> ModelSpec:
        return self.models.get("base", self.default_model)

    def release_inputs_for(self, repo: str) -> list[dict]:
        overrides = self.repos.get(repo, {})
        if "release_inputs" not in overrides:
            return []
        values = overrides["release_inputs"]
        validate_release_inputs(repo, values)
        return values

    def model_for(self, task: str) -> ModelSpec:
        return self.models.get(task, self.base_model)

    def notify_secret_names(self) -> list[str]:
        """Environment variables configured to hold notification credentials."""
        notify = self.notify or {}
        names = [notify.get("resend_api_key_env"), notify.get("smtp_password_env")]
        return [name for name in names if name]

    @property
    def discovery_model(self) -> ModelSpec:
        return self.models.get("prepare") or self.model_for("bump")


def validate_release_repo(repo: str) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_.-]+", repo) or repo.split("/")[
        -1
    ] in (".", ".."):
        raise ConfigError(
            f"repos.{repo}.release_inputs requires an owner-qualified repository name"
        )


def validate_release_inputs(repo: str, values: object) -> None:
    validate_release_repo(repo)
    setting = f"repos.{repo}.release_inputs"
    if not isinstance(values, list):
        raise ConfigError(f"{setting} must be an array of tables")
    assets = set()
    for entry in values:
        if not isinstance(entry, dict) or set(entry) != {"tag", "asset", "sha256"}:
            raise ConfigError(f"{setting} entries require exactly tag, asset and sha256")
        for key in ("tag", "asset"):
            if not isinstance(entry[key], str) or not re.fullmatch(
                r"[a-zA-Z0-9_][a-zA-Z0-9_.+-]*", entry[key]
            ):
                raise ConfigError(f"{setting}.{key} requires a literal release name")
        if not isinstance(entry["sha256"], str) or not re.fullmatch(
            "[0-9a-f]{64}", entry["sha256"]
        ):
            raise ConfigError(f"{setting}.sha256 requires 64 lowercase hexadecimal digits")
        if entry["asset"] in assets:
            raise ConfigError(f"{setting} has duplicate asset name {entry['asset']}")
        assets.add(entry["asset"])


def _model_from(
    data: dict, section: str, default_effort: int | float | str | None = None
) -> ModelSpec:
    if not isinstance(data, dict):
        raise ConfigError(f"{section} must be a table")
    provider = data.get("provider", "local")
    model = data.get("model", "local-model")
    base_url = data.get("base_url", "http://127.0.0.1:8080/v1")
    for key, value in (("provider", provider), ("model", model)):
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{section}.{key} must be a non-empty string")
    try:
        if not isinstance(base_url, str):
            raise ValueError
        url = urlsplit(base_url)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or url.port == 0
        ):
            raise ValueError
    except ValueError:
        raise ConfigError(
            f"{section}.base_url must be an HTTP(S) URL without credentials"
        ) from None
    effort = data.get("reasoning_effort", default_effort)
    levels = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
    if effort is not None and not (
        (type(effort) in (int, float) and 0 <= effort <= 0.99) or effort in levels
    ):
        raise ConfigError(
            f"[{section}] reasoning_effort must be a number from 0 to 0.99 "
            f"or one of: {', '.join(levels)}"
        )
    return ModelSpec(
        provider=provider,
        model=model,
        base_url=base_url,
        context=int(data.get("context", 262144)),
        max_tokens=int(data.get("max_tokens", 16384)),
        reasoning=bool(data.get("reasoning", True)),
        reasoning_effort=effort,
    )


def _timeouts_from(data: object) -> Timeouts:
    if not isinstance(data, dict):
        raise ConfigError("timeouts must be a TOML table")
    values = {}
    for key in ("prompt_wall_clock", "prompt_inactivity", "note_generation"):
        if key in data:
            value = data[key]
            if type(value) is not int or value <= 0:
                raise ConfigError(f"timeouts.{key} must be a positive integer (seconds)")
            values[key] = value
    limits = Timeouts(**values)
    if limits.inactivity > MAX_PROMPT_INACTIVITY:
        raise ConfigError(f"timeouts.prompt_inactivity must be at most {MAX_PROMPT_INACTIVITY}s")
    if limits.inactivity >= limits.wall_clock:
        raise ConfigError("timeouts.prompt_inactivity must be less than timeouts.prompt_wall_clock")
    return limits


def _strings(data: object, key: str) -> list[str]:
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise ConfigError(f"{key} must be an array of strings")
    return data


def _notify_from(data: dict) -> dict:
    notify = dict(data)
    for key in (
        "backend",
        "from",
        "resend_api_key_env",
        "smtp_host",
        "smtp_user",
        "smtp_password_env",
    ):
        if key in data and not isinstance(data[key], str):
            raise ConfigError(f"notify.{key} must be a string")
    if data.get("backend", "").lower() not in ("", "none", "console", "smtp", "resend"):
        raise ConfigError("notify.backend must be 'none', 'console', 'smtp' or 'resend'")
    if "to" in data and not isinstance(data["to"], str):
        _strings(data["to"], "notify.to")
    if "smtp_port" in data:
        port = data["smtp_port"]
        if isinstance(port, str) and re.fullmatch(r"0*[0-9]{1,5}", port):
            port = int(port.lstrip("0") or "0")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ConfigError("notify.smtp_port must be an integer from 1 to 65535")
        notify["smtp_port"] = port
    notify.setdefault("enabled", False)
    notify.setdefault("backend", "none")
    notify.setdefault("review_reminder_hours", 24)
    notify.setdefault("merge_reminder_hours", 48)
    # Env overrides, handy for testing without sending real mail.
    override = os.environ.get("SADOC_NOTIFY_BACKEND")
    if override:
        notify["backend"] = override
    if os.environ.get("SADOC_NOTIFY_ENABLED") in ("0", "false", "no"):
        notify["enabled"] = False
    return notify


def load(path: str | Path | None = None) -> Config:
    path = Path(path) if path else DEFAULT_CONFIG
    try:
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return Config()
    except UnicodeDecodeError as exc:
        raise ConfigError("configuration must be UTF-8") from exc
    cfg = parse(text)
    if cfg.rules_file:
        cfg.rules_file = str(path.absolute().parent / os.path.expanduser(cfg.rules_file))
    return cfg


def parse(text: str) -> Config:
    """Validate a TOML draft using the same loader as the service."""
    try:
        raw = tomllib.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ConfigError(f"invalid TOML: {exc}") from exc
    try:
        return _from_raw(raw)
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(f"invalid configuration value: {exc}") from exc


def _validate_release_policy(settings: dict, section: str) -> None:
    if "minimum_release_age_days" in settings:
        age = settings["minimum_release_age_days"]
        if type(age) is not int or age < 0:
            raise ConfigError(f"{section}.minimum_release_age_days must be a nonnegative integer")
    if "exempt_security_fixes" in settings and type(settings["exempt_security_fixes"]) is not bool:
        raise ConfigError(f"{section}.exempt_security_fixes must be a boolean")


def _from_raw(raw: dict) -> Config:
    cfg = Config()
    for section in (
        "agent",
        "github",
        "schedule",
        "scope",
        "merge",
        "sandbox",
        "behaviour",
        "persona",
        "notify",
        "model",
        "models",
        "repos",
    ):
        if section in raw and not isinstance(raw[section], dict):
            raise ConfigError(f"{section} must be a table")

    cfg.timeouts = _timeouts_from(raw.get("timeouts", {}))
    cfg.service = _service_from(raw.get("service", {}))
    cfg.owner = raw.get("owner", cfg.owner)
    if not isinstance(cfg.owner, str):
        raise ConfigError("owner must be a string")
    cfg.owners = _strings(raw.get("owners", []), "owners")
    github = raw.get("github", {})
    mode = github.get("mode", "gh")
    if mode not in ("gh", "app"):
        raise ConfigError("github.mode must be 'gh' or 'app'")
    if mode == "app":
        app_id = github.get("app_id")
        if type(app_id) is not int or app_id <= 0:
            raise ConfigError("github.app_id must be a positive integer")
        if not cfg.owner or any(owner.lower() != cfg.owner.lower() for owner in cfg.owners):
            raise ConfigError("GitHub App mode requires one owner")
        cfg.github_app_id = app_id

    cfg.dry_run = bool(raw.get("dry_run", os.environ.get("SADOC_DRY_RUN") == "1"))

    for key in ("state_db", "workdir", "agent_dir", "report_dir"):
        if key in raw:
            setattr(cfg, key, Path(os.path.expanduser(raw[key])))

    rules_file = raw.get("agent", {}).get("rules_file", cfg.rules_file)
    if not isinstance(rules_file, str):
        raise ConfigError("agent.rules_file must be a string")
    cfg.rules_file = rules_file if rules_file.strip() else ""

    sched = raw.get("schedule", {})
    cfg.window_start = sched.get("window", "01:00-07:00").split("-")[0]
    cfg.window_end = sched.get("window", "01:00-07:00").split("-")[-1]
    cfg.max_prs_per_night = int(sched.get("max_prs_per_night", cfg.max_prs_per_night))
    cfg.max_attempts = int(sched.get("max_attempts", cfg.max_attempts))
    cfg.max_repos_per_night = int(sched.get("max_repos_per_night", 0))

    run = raw.get("run", {})
    if not isinstance(run, dict):
        raise ConfigError("run must be a table")
    workers = run.get("workers", cfg.run_workers)
    if type(workers) is not int or not 1 <= workers <= 3:
        raise ConfigError("run.workers must be an integer from 1 to 3")
    require_slots = run.get("require_slots", cfg.run_require_slots)
    if type(require_slots) is not bool:
        raise ConfigError("run.require_slots must be a boolean")
    cfg.run_workers = workers
    cfg.run_require_slots = require_slots

    scope = raw.get("scope", {})
    cfg.include = _strings(scope.get("include", []), "scope.include")
    cfg.exclude = _strings(scope.get("exclude", []), "scope.exclude")
    cfg.skip_forks = bool(scope.get("skip_forks", True))
    cfg.max_inactive_days = int(scope.get("max_inactive_days", cfg.max_inactive_days))
    cfg.min_outdated_count = int(scope.get("min_outdated_count", 1))

    _validate_release_policy(scope, "scope")
    cfg.minimum_release_age_days = scope.get(
        "minimum_release_age_days", cfg.minimum_release_age_days
    )
    cfg.exempt_security_fixes = scope.get("exempt_security_fixes", cfg.exempt_security_fixes)

    merge = raw.get("merge", {})
    cfg.auto_merge_tiers = _strings(
        merge.get("auto_merge_tier", cfg.auto_merge_tiers), "merge.auto_merge_tier"
    )
    cfg.require_checks = bool(merge.get("require_checks", True))
    cfg.require_no_review_requests = bool(merge.get("require_no_review_requests", True))
    cfg.require_no_unresolved_threads = bool(merge.get("require_no_unresolved_threads", True))

    sandbox = raw.get("sandbox", {})
    cfg.allow_network = bool(sandbox.get("allow_network", True))
    cfg.scrub_env = bool(sandbox.get("scrub_env", True))
    # Rootless containers, for test environments that would otherwise be
    # installed onto the machine. These live under [sandbox] with the rest of
    # the sandbox settings, but the top level is accepted too.
    cfg.allow_containers = bool(sandbox.get("allow_containers", raw.get("allow_containers", False)))
    runtime = str(sandbox.get("container_runtime", raw.get("container_runtime", "podman")))
    if runtime.lower() == "docker":
        # The Docker socket is root-equivalent: reaching the daemon is reaching
        # root. Sadoc only ever uses a rootless runtime.
        raise ConfigError(
            "container_runtime must not be 'docker'; use a rootless runtime such as podman"
        )
    cfg.container_runtime = runtime

    behaviour = raw.get("behaviour", {})
    cfg.tier_b_major = bool(behaviour.get("tier_b_major", True))
    cfg.tier_c_security = bool(behaviour.get("tier_c_security", True))

    cfg.persona = dict(raw.get("persona", {}) or {})
    cfg.disable_dependabot = bool(raw.get("disable_dependabot", True))

    cfg.notify = _notify_from(raw.get("notify", {}))

    model_raw = raw.get("model", {})
    cfg.default_model = _model_from(model_raw, "model")
    for name, spec in (raw.get("models") or {}).items():
        model = _model_from(spec, f"models.{name}", cfg.default_model.reasoning_effort)
        if spec.keys() == {"reasoning_effort"}:
            model = replace(cfg.default_model, reasoning_effort=model.reasoning_effort)
        cfg.models[name] = model
    cfg.models.setdefault("base", cfg.default_model)

    cfg.repos = raw.get("repos", {}) or {}
    for name, overrides in cfg.repos.items():
        if not isinstance(overrides, dict):
            raise ConfigError(f"repos.{name} must be a table")
        _validate_release_policy(overrides, f"repos.{name}")
        priority = overrides.get("priority", 0)
        if type(priority) is not int or not -10 <= priority <= 10:
            raise ConfigError(f"repos.{name}.priority must be an integer from -10 to 10")
        if "verify" in overrides and not isinstance(overrides["verify"], str):
            raise ConfigError(f"repos.{name}.verify must be a string")
        if "auto_release_inputs" in overrides:
            if not isinstance(overrides["auto_release_inputs"], bool):
                raise ConfigError(f"repos.{name}.auto_release_inputs must be a boolean")
            validate_release_repo(name)
        cfg.release_inputs_for(name)
        if "hold_major" in overrides:
            _strings(overrides["hold_major"], f"repos.{name}.hold_major")
    return cfg
