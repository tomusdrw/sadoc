"""Durable conversations for the operator's configuration and run editors."""

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from difflib import SequenceMatcher
from http import HTTPStatus
from threading import Lock, Thread

from .ui_config import EditorError

CHAT_PAGE_SIZE = 25
CHAT_SCHEMA = """
CREATE TABLE IF NOT EXISTS editor_chat (
    id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, message TEXT NOT NULL,
    draft TEXT, result TEXT, error TEXT
);
CREATE INDEX IF NOT EXISTS idx_editor_chat_scope ON editor_chat(scope,id);
"""


def run_chat_scope(key, repo):
    if not re.fullmatch(r"[\w-]{1,160}", key) or (
        repo and not re.fullmatch(r"[\w.-]{1,100}/[\w.-]{1,100}", repo)
    ):
        raise EditorError(HTTPStatus.BAD_REQUEST, "Invalid run conversation.")
    return f"repo:{repo.lower()}:{key}" if repo else "run:" + key


def _changed_lines(draft, proposal):
    # Textarea line numbers include the empty line after a trailing newline.
    before = re.split(r"\r\n|\r|\n", draft)
    after = re.split(r"\r\n|\r|\n", proposal)
    matcher = SequenceMatcher(None, before, after)
    changes = []
    for tag, i, j, start, end in matcher.get_opcodes():
        if tag == "replace" and matcher.bpopular:
            # Diff the gap between anchors again. Number occurrences within this gap so
            # repeated lines can match without comparing every blank with every other blank.
            gap = SequenceMatcher(None, _occurrences(before[i:j]), _occurrences(after[start:end]))
            changes.extend(
                [start + lo, start + hi] for op, _, _, lo, hi in gap.get_opcodes() if op != "equal"
            )
        elif tag != "equal":
            changes.append([start, end])
    return changes


def _occurrences(lines):
    seen = Counter()
    result = []
    for line in lines:
        seen[line] += 1
        result.append((line, seen[line]))
    return result


class EditorChats:
    def __init__(self, path):
        self.path = path
        self.ready = False
        self.lock = Lock()

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as conn:
            conn.row_factory = sqlite3.Row
            with self.lock:
                if not self.ready:
                    conn.executescript(CHAT_SCHEMA)
                    with conn:
                        conn.execute(
                            "UPDATE editor_chat SET error='Sadoc restarted before the agent finished.' "
                            "WHERE result IS NULL AND error IS NULL"
                        )
                    self.ready = True
            with conn:
                yield conn

    def read(self, scope, known="", before=0):
        with self._connect() as conn:
            conn.execute("BEGIN")
            last = conn.execute(
                "SELECT id, result IS NOT NULL OR error IS NOT NULL AS finished FROM editor_chat "
                "WHERE scope=? ORDER BY id DESC LIMIT 1",
                (scope,),
            ).fetchone()
            version = f"{last['id']}.{last['finished']}" if last else "empty"
            if not before and version == known:
                return {"unchanged": True}
            end = last["id"] if last else 0
            if before:
                end = min(end, max(0, before - 1))
            rows = conn.execute(
                "SELECT id,message,draft,result,error FROM editor_chat WHERE scope=? AND id<=? "
                "ORDER BY id DESC LIMIT ?",
                (scope, end, CHAT_PAGE_SIZE + 1),
            ).fetchall()
        turns = []
        for row in reversed(rows[:CHAT_PAGE_SIZE]):
            result = json.loads(row["result"]) if row["result"] else None
            turn = {**row, "result": result}
            if scope == "config" and result and isinstance(result.get("text"), str):
                turn["changes"] = _changed_lines(row["draft"], result["text"])
            turns.append(turn)
        return {"version": version, "has_earlier": len(rows) > CHAT_PAGE_SIZE, "turns": turns}

    def submit(self, scope, editor, body):
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM editor_chat WHERE scope=? AND result IS NULL AND error IS NULL",
                (scope,),
            ).fetchone():
                raise EditorError(HTTPStatus.CONFLICT, "The agent is already responding.")
            latest = conn.execute(
                "SELECT coalesce(MAX(id), 0) FROM editor_chat WHERE scope=?", (scope,)
            ).fetchone()
            if body.get("after", 0) != latest[0]:
                raise EditorError(
                    HTTPStatus.CONFLICT, "The conversation changed. Review the latest messages."
                )
            if body.get("clear") is True:
                conn.execute("DELETE FROM editor_chat WHERE scope=?", (scope,))
                return {"turns": []}
            rows = conn.execute(
                "SELECT message, result FROM editor_chat WHERE scope=? AND result IS NOT NULL "
                "ORDER BY id DESC LIMIT 5",
                (scope,),
            ).fetchall()
            messages = []
            for row in reversed(rows):
                messages.extend(
                    [
                        {"role": "user", "content": row["message"]},
                        {"role": "assistant", "content": json.loads(row["result"])["reply"]},
                    ]
                )
            message = body.get("message")
            messages.append({"role": "user", "content": message})
            # Validate the draft and messages, including credentials, before storing anything.
            complete = editor.prepare_chat({**body, "messages": messages})
            turn = conn.execute(
                "INSERT INTO editor_chat(scope,message,draft) VALUES(?,?,?)",
                (scope, message, body.get("text") if scope == "config" else None),
            ).lastrowid
        Thread(target=self._finish, args=(turn, complete), daemon=True).start()
        return self.read(scope)

    def _finish(self, turn, complete):
        result = error = None
        try:
            result = json.dumps(complete())
        except EditorError as exc:
            error = str(exc)
        except Exception:
            error = "The agent could not finish this request."
        with self._connect() as conn:
            conn.execute(
                "UPDATE editor_chat SET result=?, error=? WHERE id=? AND error IS NULL",
                (result, error, turn),
            )
