"""Shared run templates, repository settings and daily execution records."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid

BUILTINS = {"scan": "Dependency scan", "update": "Dependency updates", "monitor": "PR monitoring"}
_BASE = {
    "enabled": False,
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
CREATE TABLE IF NOT EXISTS run_overrides (
    repo TEXT COLLATE NOCASE NOT NULL, id TEXT NOT NULL, fields TEXT NOT NULL,
    PRIMARY KEY (repo, id)
);
CREATE TABLE IF NOT EXISTS custom_executions (
    repo TEXT COLLATE NOCASE NOT NULL, id TEXT NOT NULL, cycle TEXT NOT NULL,
    started REAL NOT NULL, result TEXT NOT NULL, PRIMARY KEY (repo, id, cycle)
);
"""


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


class RunCatalog:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        for statement in RUN_SCHEMA.strip().split(";"):
            if statement.strip():
                conn.execute(statement)

    def _templates(self):
        templates = {
            key: {"name": name, "prompt": "", "enabled": True} for key, name in BUILTINS.items()
        }
        templates["installation-guide"] = _EXAMPLE
        for key, raw in self.conn.execute("SELECT id, fields FROM run_templates ORDER BY rowid"):
            templates[key] = json.loads(raw)
        return templates

    def list(self, repo):
        overrides = {
            key: json.loads(raw)
            for key, raw in self.conn.execute(
                "SELECT id, fields FROM run_overrides WHERE repo=?", (repo,)
            )
        }
        latest = {
            key: json.loads(raw)
            for key, raw in self.conn.execute(
                """SELECT e.id,e.result FROM custom_executions e
               WHERE e.repo=? AND e.cycle=(SELECT max(x.cycle) FROM custom_executions x
                 WHERE x.repo=e.repo AND x.id=e.id)""",
                (repo,),
            )
        }
        result = []
        for key, fields in self._templates().items():
            defaults = {**_BASE, **fields}
            override = overrides.get(key, {})
            result.append(
                {
                    **defaults,
                    **override,
                    "id": key,
                    "builtin": key in BUILTINS,
                    "defaults": defaults,
                    "overrides": override,
                    "result": latest.get(key),
                }
            )
        return result

    def enabled(self, repo, key):
        row = self.conn.execute(
            "SELECT fields FROM run_overrides WHERE repo=? AND id=?", (repo, key)
        ).fetchone()
        return (json.loads(row[0]) if row else {}).get("enabled", key in BUILTINS)

    def save_template(self, key, fields):
        _validate(
            fields, {"name", "prompt", "mode", "verification", "allow_network", "allow_containers"}
        )
        if not all(fields.get(k) for k in ("name", "prompt")):
            raise ValueError("A name and prompt are required")
        if key is not None and (key in BUILTINS or key not in self._templates()):
            raise ValueError("Unknown or built-in template")
        if key is None:
            key = uuid.uuid4().hex
        with self.conn:
            self.conn.execute(
                """INSERT INTO run_templates(id,fields) VALUES (?,?)
                   ON CONFLICT(id) DO UPDATE SET fields=excluded.fields""",
                (key, json.dumps(fields)),
            )
        return key

    def set_override(self, repo, key, fields):
        if not isinstance(repo, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo):
            raise ValueError("Invalid repository")
        if key not in self._templates():
            raise ValueError("Unknown run")
        _validate(fields, {"enabled"} if key in BUILTINS else {*_BASE, "prompt"}, reset=True)
        with self.conn:
            self.conn.execute(
                """INSERT INTO run_overrides(repo,id,fields) VALUES (?,?,json_patch('{}',?))
                   ON CONFLICT(repo,id) DO UPDATE SET fields=json_patch(run_overrides.fields,?)""",
                (repo, key, json.dumps(fields), json.dumps(fields)),
            )

    def claim(self, repo, key, cycle):
        with self.conn:
            cursor = self.conn.execute(
                """INSERT OR IGNORE INTO custom_executions(repo,id,cycle,started,result)
                   VALUES (?,?,?,?,?)""",
                (repo, key, cycle, time.time(), json.dumps({"status": "running", "cycle": cycle})),
            )
        return cursor.rowcount == 1

    def finish(self, repo, key, cycle, result):
        with self.conn:
            self.conn.execute(
                "UPDATE custom_executions SET result=? WHERE repo=? AND id=? AND cycle=?",
                (json.dumps({**result, "cycle": cycle}), repo, key, cycle),
            )
