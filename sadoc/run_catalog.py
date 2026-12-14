"""Shared run templates, repository settings and daily execution records."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from collections import defaultdict

BUILTINS = {"scan": "Dependency scan", "update": "Dependency updates", "monitor": "PR monitoring"}
_BASE = {
    "mode": "report",
    "verification": "",
    "allow_network": None,
    "allow_containers": None,
}
_EXAMPLE = {
    "name": "Check installation instructions",
    "prompt": "Follow the installation steps in the README in a clean checkout. "
    "Report any step that fails. In pull request mode, correct inaccurate instructions.",
    "verification": "Repeat the documented installation in a clean environment and run "
    "the getting-started command, if provided.",
}
RUN_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_templates (
    id TEXT PRIMARY KEY, fields TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_activation (
    id TEXT PRIMARY KEY, fields TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_overrides (
    repo TEXT COLLATE NOCASE NOT NULL, id TEXT NOT NULL, fields TEXT NOT NULL,
    PRIMARY KEY (repo, id)
);
CREATE TABLE IF NOT EXISTS custom_executions (
    repo TEXT COLLATE NOCASE NOT NULL, id TEXT NOT NULL, cycle TEXT NOT NULL,
    started REAL NOT NULL, result TEXT NOT NULL, PRIMARY KEY (repo, id, cycle)
);
CREATE TABLE IF NOT EXISTS custom_previews (
    repo TEXT COLLATE NOCASE NOT NULL, id TEXT NOT NULL, cycle TEXT NOT NULL,
    started REAL NOT NULL, result TEXT NOT NULL, PRIMARY KEY (repo, cycle, id)
);
CREATE INDEX IF NOT EXISTS idx_custom_executions_cycle ON custom_executions(repo,cycle,id);
CREATE INDEX IF NOT EXISTS idx_custom_pr_branch
    ON custom_executions(repo,json_extract(result,'$.branch'))
    WHERE json_extract(result,'$.status')='pr_opened';
CREATE INDEX IF NOT EXISTS idx_custom_pr_url
    ON custom_executions(repo,rtrim(json_extract(result,'$.pr_url'),'/') COLLATE NOCASE)
    WHERE json_extract(result,'$.status')='pr_opened';
"""


_UPSERT_OVERRIDE = """
    INSERT INTO run_overrides(repo,id,fields) VALUES (?1,?2,json_patch('{}',?3))
    ON CONFLICT(repo,id) DO UPDATE SET fields=json_patch(run_overrides.fields,?3)
"""


def _repo_name(repo):
    if not isinstance(repo, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo):
        raise ValueError("Invalid repository")
    return repo.lower()


def _validate(fields, allowed, *, reset=False):
    if not isinstance(fields, dict) or set(fields) - set(allowed):
        raise ValueError("Unsupported run settings")
    for key, value in fields.items():
        if value is None and (reset or key in ("allow_network", "allow_containers")):
            continue
        if key in ("enabled", "allow_network", "allow_containers"):
            valid = isinstance(value, bool)
        elif key == "mode":
            valid = value in ("report", "pr")
        else:
            limit = 160 if key == "name" else 16000
            valid = (
                isinstance(value, str)
                and len(value) <= limit
                and (key == "verification" or bool(value.strip()))
            )
        if not valid:
            raise ValueError(f"Invalid value for {key}")


def _effective_runs(repo, templates, activation, overrides):
    for run_id, fields in templates.items():
        defaults = {**_BASE, **fields}
        builtin = run_id in BUILTINS
        settings = activation.get(run_id, {})
        mode = settings.get("scope_mode", "all" if builtin else "selected")
        active = settings.get("enabled", True)
        run = {"id": run_id, "builtin": builtin, **defaults}
        if repo is None:
            members = sorted(
                member
                for member, override in overrides[run_id].items()
                if override["enabled"] != (mode == "all")
            )
            yield {**run, "enabled": active, "scope": {"mode": mode, "repos": members}}
        else:
            override = overrides[run_id].get(repo, {}).copy()
            included = override.pop("enabled", mode == "all")
            yield {
                **run,
                **override,
                "enabled": active and included,
                "defaults": {**defaults, "enabled": active and mode == "all"},
                "overrides": override,
            }


class RunCatalog:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        for statement in RUN_SCHEMA.strip().split(";"):
            if statement.strip():
                conn.execute(statement)

    def _read_runs(self, repos, *, key=None, cycle=None, dry_run=False):
        """Read shared settings, scoped overrides and cycle claims in one snapshot."""
        templates = {key: {"name": name, "prompt": ""} for key, name in BUILTINS.items()}
        templates["installation-guide"] = _EXAMPLE
        if key is not None:
            templates = {key: templates[key]} if key in templates else {}
        activation = {}
        overrides = defaultdict(dict)
        claimed = set()
        # A repository's enabled field records membership. Definitions need only
        # those rows. For dispatch, constrain overrides and claims to this scope.
        where_repo = "json_type(fields,'$.enabled') IS NOT NULL"
        params = {"key": key, "cycle": cycle}
        if repos is not None:
            repos = list(repos)
            if not repos:
                return
            where_repo = "repo IN (SELECT value FROM json_each(:repos))"
            params["repos"] = json.dumps(repos)
        else:
            repos = [None]
        where_key = "id=:key" if key is not None else "1"
        query = f"""
            SELECT id, 'template', NULL, fields FROM run_templates WHERE {where_key}
            UNION ALL
            SELECT id, 'activation', NULL, fields FROM run_activation WHERE {where_key}
            UNION ALL
            SELECT id, 'override', lower(repo), fields FROM run_overrides WHERE {where_key} AND {where_repo}
        """
        if cycle is not None:
            tables = ("custom_executions", "custom_previews") if dry_run else ("custom_executions",)
            for table in tables:
                query += f"""
                    UNION ALL SELECT id, 'claim', lower(repo), NULL FROM {table}
                    WHERE cycle=:cycle AND {where_repo} AND {where_key}
                """
        for run_id, source, member, raw in self.conn.execute(query, params):
            if source == "template":
                templates[run_id] = json.loads(raw)
            elif source == "activation":
                activation[run_id] = json.loads(raw)
            elif source == "override":
                overrides[run_id][member] = json.loads(raw)
            else:
                claimed.add((member, run_id))
        for repo in repos:
            member = repo.lower() if repo is not None else None
            for run in _effective_runs(member, templates, activation, overrides):
                if (member, run["id"]) not in claimed:
                    yield repo, run

    def _runs(self, *, repo=None, key=None):
        for _, run in self._read_runs([repo] if repo is not None else None, key=key):
            yield run

    def for_cycle_many(self, repos, cycle, *, key=None, dry_run=False):
        """Yield (repository, effective run) in scope order, skipping cycle claims."""
        return self._read_runs(repos, key=key, cycle=cycle, dry_run=dry_run)

    def definitions(self):
        return list(self._runs())

    def list(self, repo):
        latest = {
            key: json.loads(raw)
            for key, raw in self.conn.execute(
                """SELECT e.id,e.result FROM custom_executions e
               WHERE e.repo=? AND e.cycle=(SELECT max(x.cycle) FROM custom_executions x
                 WHERE x.repo=e.repo AND x.id=e.id)""",
                (repo,),
            )
        }
        return [{**run, "result": latest.get(run["id"])} for run in self._runs(repo=repo)]

    def for_cycle(self, repo, cycle, *, key=None, dry_run=False):
        """Yield effective settings, omitting custom runs already claimed in this cycle."""
        for _, run in self.for_cycle_many([repo], cycle, key=key, dry_run=dry_run):
            yield run

    def enabled(self, repo, key):
        return next((run["enabled"] for run in self._runs(repo=repo, key=key)), False)

    def save_template(self, key, fields, *, enabled=None, scope=None, draft_id=None):
        builtin = key in BUILTINS
        _validate(
            fields,
            set()
            if builtin
            else {"name", "prompt", "mode", "verification", "allow_network", "allow_containers"},
        )
        if not builtin and not all(fields.get(k) for k in ("name", "prompt")):
            raise ValueError("A name and prompt are required")
        if key is not None and not any(self._runs(key=key)):
            raise ValueError("Unknown template")
        if enabled is not None and not isinstance(enabled, bool):
            raise ValueError("Invalid value for enabled")
        if scope is not None:
            if (
                not isinstance(scope, dict)
                or set(scope) != {"mode", "repos"}
                or scope["mode"] not in ("all", "selected")
                or not isinstance(scope["repos"], list)
            ):
                raise ValueError("Invalid repository scope")
            members = sorted({_repo_name(repo) for repo in scope["repos"]})
        creating = key is None
        if draft_id is not None and (
            not creating
            or not isinstance(draft_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", draft_id)
        ):
            raise ValueError("Invalid new run identifier")
        if creating:
            key = draft_id or uuid.uuid4().hex
        activation = {}
        if enabled is not None:
            activation["enabled"] = enabled
        if scope is not None:
            activation["scope_mode"] = scope["mode"]
        with self.conn:
            if not builtin:
                # A new editor already uses its future template ID for chat. A stale
                # or repeated create must never overwrite a previously saved run.
                conflict = "DO NOTHING" if creating else "DO UPDATE SET fields=excluded.fields"
                inserted = self.conn.execute(
                    "INSERT INTO run_templates(id,fields) VALUES (?,?) ON CONFLICT(id) " + conflict,
                    (key, json.dumps(fields)),
                )
                if not inserted.rowcount:
                    raise ValueError("This draft was already saved. Open it from the Runs page.")
            if activation:
                self.conn.execute(
                    """INSERT INTO run_activation(id,fields) VALUES (?,?)
                       ON CONFLICT(id) DO UPDATE SET fields=json_patch(run_activation.fields,excluded.fields)""",
                    (key, json.dumps(activation)),
                )
            if scope is not None:
                self.conn.execute(
                    """UPDATE run_overrides SET fields=json_remove(fields,'$.enabled')
                       WHERE id=? AND json_type(fields,'$.enabled') IS NOT NULL""",
                    (key,),
                )
                patch = json.dumps({"enabled": scope["mode"] == "selected"})
                self.conn.executemany(_UPSERT_OVERRIDE, ((repo, key, patch) for repo in members))
                self.conn.execute("DELETE FROM run_overrides WHERE id=? AND fields='{}'", (key,))
        return key

    def set_override(self, repo, key, fields):
        repo = _repo_name(repo)
        if not any(self._runs(repo=repo, key=key)):
            raise ValueError("Unknown run")
        _validate(
            fields, {"enabled"} if key in BUILTINS else {"enabled", *_BASE, "prompt"}, reset=True
        )
        with self.conn:
            self.conn.execute(_UPSERT_OVERRIDE, (repo, key, json.dumps(fields)))

    def claim(self, repo, key, cycle, *, dry_run=False):
        table = "custom_previews" if dry_run else "custom_executions"
        with self.conn:
            cursor = self.conn.execute(
                f"""INSERT OR IGNORE INTO {table}(repo,id,cycle,started,result)
                   VALUES (?,?,?,?,?)""",
                (repo, key, cycle, time.time(), json.dumps({"status": "running", "cycle": cycle})),
            )
        return cursor.rowcount == 1

    def finish(self, repo, key, cycle, result, *, dry_run=False):
        table = "custom_previews" if dry_run else "custom_executions"
        with self.conn:
            self.conn.execute(
                f"UPDATE {table} SET result=? WHERE repo=? AND id=? AND cycle=?",
                (json.dumps({**result, "cycle": cycle}), repo, key, cycle),
            )
