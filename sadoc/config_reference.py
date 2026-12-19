"""Operator-facing TOML reference shared by the configuration editor and its agent."""

_MODEL = {
    "provider": 'Provider identifier. The default is "local".',
    "model": 'Model identifier served by the endpoint. The default is "local-model".',
    "base_url": 'OpenAI-compatible HTTP(S) endpoint, such as "http://127.0.0.1:8080/v1". Keep credentials out of the URL.',
    "context": "Model context window in tokens. Default 262144.",
    "max_tokens": "Maximum output tokens per response. Default 16384.",
    "reasoning": "Enable reasoning for this model. Default true.",
    "reasoning_effort": 'Optional number from 0 to 0.99 or one of "none", "minimal", "low", "medium", "high", "xhigh", "max". Requires endpoint support. Omit to use the server default unless inherited from [model].',
}

REFERENCE = {
    "top level": {
        "owners": 'Accounts to scan, e.g. ["my-org"]. An empty list scans the authenticated account.',
        "owner": 'Restrict eligibility to one owner. Default "" allows all listed owners.',
        "state_db": 'SQLite database path. Default "~/.sadoc/state.db".',
        "workdir": 'Directory for disposable checkouts. Default "~/.sadoc/work".',
        "agent_dir": 'Pi agent directory. Default "~/.sadoc/pi-agent".',
        "report_dir": 'Digest output directory. Default "~/.sadoc/reports".',
        "dry_run": "Enable dry-run mode. Defaults to false unless SADOC_DRY_RUN=1.",
        "disable_dependabot": "Disable competing Dependabot updates on managed repositories. Default true.",
        "allow_containers": "Legacy top-level alias for sandbox.allow_containers. The sandbox setting takes precedence.",
        "container_runtime": "Legacy top-level alias for sandbox.container_runtime. The sandbox setting takes precedence.",
    },
    "github": {
        "mode": 'Use "gh" (default) for the existing GitHub CLI login or "app" for a GitHub App installation.',
        "app_id": "Positive integer GitHub App ID. App mode also requires a single non-empty owner.",
    },
    "schedule": {
        "window": 'Nightly run window in local time. Default "01:00-07:00".',
        "max_prs_per_night": "Maximum pull requests per night. Default 5.",
        "max_attempts": "Maximum attempts to fix a failure. Default 3.",
        "max_repos_per_night": "Maximum repositories per nightly run. Default 0 leaves the PR budget as the limit.",
    },
    "service": {
        "window": 'Persistent scheduler hours in service.timezone. Use "24/7" (default) or a daily range such as "22:00-06:00".',
        "timezone": 'IANA time zone for the service schedule and reminders. Default "UTC".',
        "reminder_time": 'Optional daily reminder sweep, e.g. "09:00", including outside the work window.',
        "min_interval_hours": "Shortest planned scan interval, in whole hours. Minimum 1, default 12.",
        "max_interval_hours": "Longest planned scan interval, in whole hours. Must be at least min_interval_hours. Default 720.",
        "ui": "Serve the status UI alongside the scheduler. Default true.",
        "ui_host": 'Bind address. Default "127.0.0.1". Live previews require SADOC_UI_TOKEN or SADOC_UI_UNSAFE_LIVE=1 in the service environment.',
        "ui_port": "UI port from 0 to 65535. Default 8765. Use 0 for an OS-assigned port.",
    },
    "timeouts": {
        "prompt_wall_clock": "Total Pi prompt time limit in seconds. Omit to keep the built-in limit for each prompt.",
        "prompt_inactivity": "Seconds a prompt may go without activity. Must be positive and shorter than prompt_wall_clock.",
        "note_generation": "Time limit for generating a note in seconds. Default 900.",
    },
    "run": {
        "workers": "Parallel workers for sadoc run. Integer from 1 to 3, default 1.",
        "require_slots": "With multiple workers, abort if model capacity is unknown or insufficient. Default false.",
    },
    "scope": {
        "include": 'Repository names to include despite fork, owner, or inactivity filters. Example ["my-fork"].',
        "exclude": "Repository names to exclude. Takes precedence over include. Defaults to an empty list.",
        "skip_forks": "Skip forks unless explicitly included. Default true.",
        "max_inactive_days": "Skip repositories with no push for this many days. Default 365. Use 0 to disable the check.",
        "min_outdated_count": "Minimum number of eligible outdated dependencies before scheduling updates. Default 1.",
        "minimum_release_age_days": "Wait this many full days before reporting or proposing a release. Default 0. If its publication time is unknown, count from the first recorded observation of that version.",
        "exempt_security_fixes": "Allow an early update when a confirmed advisory affects the installed version or an exact pin and the proposed version fixes it. Default true. Set false to apply the wait to fixes too.",
    },
    "merge": {
        "auto_merge_tier": 'Tiers eligible for automatic merging. Default ["A"] for patch/minor updates. Use [] to disable automatic merging.',
        "require_checks": "Require successful checks before auto-merge. Default true.",
        "require_no_review_requests": "Wait for outstanding review requests before auto-merge. Default true.",
        "require_no_unresolved_threads": "Require review conversations to be resolved before auto-merge. Default true.",
    },
    "sandbox": {
        "allow_network": "Allow network access for operations such as installing dependencies. Default true.",
        "scrub_env": "Scrub the worker environment. Default true. Keep service credentials in environment variables.",
        "allow_containers": "Permit policy-controlled rootless containers for builds and tests. Default false.",
        "container_runtime": 'Rootless runtime command. Default "podman". Docker is rejected.',
    },
    "behaviour": {
        "tier_b_major": "Process tier B breaking updates. Default true.",
        "tier_c_security": "Process tier C security updates. Default true.",
    },
    "agent": {
        "rules_file": (
            "Reguły dla zadań w repozytorium, z wyłączeniem szkiców i diagnoz do e-maili. "
            'Domyślnie "~/.config/agents/AGENTS.md". Ścieżki względne liczymy od katalogu konfiguracji. '
            'Pusty ciąg "" lub same białe znaki wyłączają reguły. Pliki powyżej 16 KiB są pomijane.'
        ),
    },
    "model": _MODEL,
    "models.<task>": _MODEL,
    "notify": {
        "enabled": "Enable notifications. Default false.",
        "backend": 'Delivery backend. Choose "none" (default), "console", "smtp", or "resend".',
        "from": "Sender email address. Resend requires a verified sender domain.",
        "to": "Recipient email address or list of addresses.",
        "review_reminder_hours": "Hours before a pull request review reminder. Default 24.",
        "merge_reminder_hours": "Hours before a merge reminder. Default 48.",
        "resend_api_key_env": 'Name of the environment variable holding the Resend key. Default "RESEND_API_KEY".',
        "smtp_host": 'SMTP server hostname. Default "smtp.gmail.com".',
        "smtp_port": "SMTP port, 1 to 65535. Default 587.",
        "smtp_user": "Username for SMTP authentication.",
        "smtp_password_env": 'Name of the environment variable holding the SMTP password. Default "SMTP_PASSWORD".',
        "smtp_starttls": "Request STARTTLS when connecting to SMTP. Default true.",
    },
    "persona": {
        "name": 'Display name in correspondence. Default "Sadoc".',
        "tagline": "Tagline used in the email signature.",
        "subject_prefix": 'Prefix for email subjects. Default "[Sadoc]".',
        "attention_tag": 'Tag for email subjects requiring attention. Default "[Attention]".',
        "pr_flourish": "Include a closing line in PR descriptions. Default true.",
        "pr_flourishes": "List of closing lines to choose from when pr_flourish is enabled.",
        "comment_signoff": "Sign-off appended to GitHub comments.",
    },
    'repos."owner/name"': {
        "verify": "Shell command to set up and verify this repository. Omit to use recipe discovery.",
        "priority": "Queue priority adjustment, from -10 to 10. Default 0.",
        "hold_major": 'Defer breaking upgrades for the listed dependencies. Example ["npm:typescript"].',
        "minimum_release_age_days": "Override the release wait for this repository. Use 0 for immediate updates. Each age-policy setting inherits independently from the owner-qualified entry, then the bare repository name, then [scope].",
        "exempt_security_fixes": "Override the security exemption for this repository. For example, false makes security fixes wait too. Omit to inherit the exemption independently of the age.",
        "auto_release_inputs": "Discover published help bundles from the GitHub default branch for configured owners. Enabled when release_inputs is absent. Set true to replace fixed pins with discovered pins for supported projects.",
        "release_inputs": 'Array of tables under [[repos."owner/name".release_inputs]]. Each entry requires tag, asset (literal release filename), and sha256 (64 lowercase hexadecimal digits). Verified assets are available under $SADOC_RELEASE_INPUTS.',
    },
}
