"""Edit the service's TOML file and ask a tool-free model for proposed changes."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from contextlib import closing
from dataclasses import asdict
from functools import partial
from http import HTTPStatus
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4

from . import config
from .config_reference import REFERENCE
from .piworker import (
    SECRET_PATTERNS,
    PiError,
    PiInactivityTimeout,
    PiIncompleteResponse,
    PiModel,
    PiPromptTimeout,
    PiSession,
    is_transient_llm_error,
)
from .run_catalog import RunCatalog
from .sanitize import contains_credentials as _contains_credentials
from .sanitize import redact_secrets

MAX_CONFIG_BYTES = 64 * 1024
MAX_CHAT_MESSAGES = 12
MAX_MESSAGE_CHARS = 4000
# JSON escaping can take up to six bytes per byte of draft or conversation text.
MAX_REQUEST_BYTES = 6 * (MAX_CONFIG_BYTES + MAX_CHAT_MESSAGES * MAX_MESSAGE_CHARS * 4) + 4096
_MAX_COMPLETION_BYTES = 512 * 1024
_CONFIG_MODEL_TIMEOUT_MINUTES = 15
_INSTRUCTIONS = """You help the operator edit Sadoc's TOML configuration.
Reply in the user's language. Return a JSON object with "reply" (brief explanation)
and "text" (the complete proposed TOML, or null if discussing or asking a question).
The latest draft is authoritative. Preserve its comments and unrelated settings.
For validation repairs, make the smallest change that addresses the reported error.
For a change request, propose the edited TOML and explain what changed.
Use recognized settings. Keep credentials in the environment. When proposing an
override, ask for any missing repository or command needed to make the edit.
For questions, explain the effective setting using the reference and the current draft.
Return null for text when no edit was requested. Examples and defaults in the reference
are documentation, separate from the operator's draft. Use [models.config] to select
the configuration agent's model, or [models.<task>] for other tasks such as bump or fixci.
The operator reviews proposals in the editor and saves them separately.
Configuration reference:
""" + json.dumps(REFERENCE, ensure_ascii=False)


class EditorError(Exception):
    def __init__(self, status: HTTPStatus, message: str, *, location: dict[str, int] | None = None):
        super().__init__(message)
        self.status = status
        self.location = location


def _error_location(text: str, error: str) -> dict[str, int] | None:
    if error.startswith("invalid TOML:"):
        if match := re.search(r"\(at line (\d+), column (\d+)\)$", error):
            return {"line": int(match[1]), "column": int(match[2])}
        if error.endswith("(at end of document)"):
            lines = text.split("\n")
            return {"line": len(lines), "column": len(lines[-1]) + 1}
        return None

    setting = error.removeprefix("Unknown configuration setting: ")
    if match := re.match(r"\[([^\]]+)\] ([\w-]+)", setting):
        setting = f"{match[1]}.{match[2]}"
    elif match := re.search(r"\b[\w-]+(?:\.[\w/-]+)+\b", setting):
        setting = match[0]
    else:
        setting = setting.partition(" ")[0]
    section = ""
    for line, source in enumerate(text.split("\n"), 1):
        if match := re.match(r"\s*\[\[?([^\]]+)\]", source):
            section = re.sub(r"\s*\.\s*", ".", match[1].strip()).replace('"', "").replace("'", "")
            if section == setting:
                return {"line": line, "column": source.index("[") + 1}
        elif match := re.match(r"""\s*(["']?)([\w./-]+)\1\s*=""", source):
            key = f"{section}.{match[2]}" if section else match[2]
            if key == setting:
                return {"line": line, "column": match.start(2) + 1}
    return None


def _unknown_settings(text: str) -> set[str]:
    try:
        raw = tomllib.loads(text)
    except (ValueError, RecursionError):
        return set()
    unknown = raw.keys() - set(REFERENCE["top level"]) - REFERENCE.keys() - {"models", "repos"}
    for section, values in raw.items():
        if not isinstance(values, dict):
            continue
        if section in ("models", "repos"):
            pattern = "models.<task>" if section == "models" else 'repos."owner/name"'
            keys = set(REFERENCE[pattern])
            for name, table in values.items():
                if isinstance(table, dict):
                    unknown.update(f"{section}.{name}.{key}" for key in table.keys() - keys)
        elif section in REFERENCE and section != "top level":
            unknown.update(f"{section}.{key}" for key in values.keys() - set(REFERENCE[section]))
    return unknown


def _validation_error(text: str, previous: str) -> str | None:
    try:
        config.parse(text)
    except config.ConfigError as exc:
        return str(exc)
    if unknown := _unknown_settings(text) - _unknown_settings(previous):
        return f"Unknown configuration setting: {min(unknown)}"
    return None


def _draft_bytes(text: object) -> bytes:
    if isinstance(text, str):
        try:
            raw = text.encode("utf-8")
        except UnicodeEncodeError:
            pass
        else:
            if len(raw) <= MAX_CONFIG_BYTES:
                return raw
    raise EditorError(HTTPStatus.BAD_REQUEST, "Expected a UTF-8 TOML draft up to 64 KiB.")


def _revision(path: Path, raw: bytes | None) -> str:
    digest = hashlib.sha256(os.fsencode(path) + b"\0")
    if raw is not None:
        digest.update(b"\1" + raw)
    return digest.hexdigest()


def _strip_json_fences(content: str) -> str:
    content = content.strip()
    if content.startswith("```") and content.endswith("```"):
        header, sep, body = content.partition("\n")
        if sep and header.strip().lower() in ("```", "```json"):
            return body[:-3].strip()
    return content


def _validate_chat_messages(history: object, *, require_user: bool) -> list[dict[str, str]]:
    if not isinstance(history, list) or len(history) > MAX_CHAT_MESSAGES:
        raise EditorError(HTTPStatus.BAD_REQUEST, "Invalid conversation.")
    turns: list[dict[str, str]] = []
    for turn in history:
        if (
            not isinstance(turn, dict)
            or turn.get("role") not in ("user", "assistant")
            or not isinstance(turn.get("content"), str)
            or not turn["content"].strip()
            or len(turn["content"]) > MAX_MESSAGE_CHARS
        ):
            raise EditorError(HTTPStatus.BAD_REQUEST, "Invalid conversation message.")
        turns.append({"role": turn["role"], "content": turn["content"]})
    if require_user and (not turns or turns[-1]["role"] != "user"):
        raise EditorError(HTTPStatus.BAD_REQUEST, "A user message is required.")
    return turns


class ConfigEditor:
    def __init__(self, path: Path, cfg: config.Config, *, request_restart=None):
        self.path = path.absolute()
        self.model = cfg.model_for("config")
        self.secret_names = set(SECRET_PATTERNS).union(cfg.notify_secret_names())
        self.save_lock = Lock()
        self.chat_lock = Lock()
        self.request_restart = request_restart
        self.instance = uuid4().hex
        self.restart_pending = False

    @staticmethod
    def _read_bytes(path: Path) -> bytes | None:
        try:
            with path.open("rb") as source:
                raw = source.read(MAX_CONFIG_BYTES + 1)
        except FileNotFoundError:
            return None
        if len(raw) > MAX_CONFIG_BYTES:
            raise EditorError(HTTPStatus.CONFLICT, "The configuration exceeds 64 KiB.")
        return raw

    @staticmethod
    def _writable(path: Path) -> bool:
        return os.access(path.parent, os.W_OK) and (not path.exists() or os.access(path, os.W_OK))

    def read(self) -> dict:
        path = self.path.resolve()
        raw = self._read_bytes(path)
        try:
            text = (raw or b"").decode("utf-8")
        except UnicodeDecodeError:
            raise EditorError(HTTPStatus.CONFLICT, "The configuration must be UTF-8.") from None
        return {
            "text": text,
            "revision": _revision(path, raw),
            "writable": self._writable(path),
            "can_restart": self.request_restart is not None,
            "instance": self.instance,
            "restart_pending": self.restart_pending,
            "reference": REFERENCE,
        }

    def save(self, body: dict) -> dict:
        text = body.get("text")
        raw = _draft_bytes(text)
        revision = body.get("revision")
        if not isinstance(revision, str):
            raise EditorError(HTTPStatus.BAD_REQUEST, "Missing configuration revision.")
        with self.save_lock:
            if self.restart_pending:
                raise EditorError(HTTPStatus.CONFLICT, "Wait for Sadoc to restart before saving.")
            path = self.path.resolve()
            previous = self._read_bytes(path)
            if revision != _revision(path, previous):
                raise EditorError(
                    HTTPStatus.CONFLICT,
                    "The file changed on disk. Copy your draft before reloading the saved file.",
                )
            if error := _validation_error(
                text, (previous or b"").decode("utf-8", errors="replace")
            ):
                raise EditorError(
                    HTTPStatus.UNPROCESSABLE_ENTITY, error, location=_error_location(text, error)
                )
            if not self._writable(path):
                raise EditorError(HTTPStatus.FORBIDDEN, "The configuration file is read-only.")
            if previous != raw:
                self._replace(path, raw, previous)
        return {"revision": _revision(path, raw)}

    def prepare_restart(self, body):
        if self.request_restart is None:
            raise EditorError(HTTPStatus.SERVICE_UNAVAILABLE, "Restart Sadoc with its launcher.")
        with self.save_lock:
            saved = self.read()
            if body.get("instance") != self.instance or body.get("revision") != saved["revision"]:
                raise EditorError(
                    HTTPStatus.CONFLICT, "Reload the saved configuration before restarting."
                )
            try:
                config.parse(saved["text"])
            except config.ConfigError as exc:
                raise EditorError(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc)) from exc
            self.restart_pending = True

    def _replace(self, path: Path, raw: bytes, previous: bytes | None) -> None:
        temporary = None
        try:
            with NamedTemporaryFile(dir=path.parent, prefix=".config-", delete=False) as out:
                temporary = Path(out.name)
                out.write(raw)
                out.flush()
                if previous is not None:
                    os.fchmod(out.fileno(), stat.S_IMODE(path.stat().st_mode) & 0o777)
                os.fsync(out.fileno())
            if self.path.resolve() != path or previous != self._read_bytes(path):
                raise EditorError(HTTPStatus.CONFLICT, "The configuration changed during save.")
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def chat(self, body: dict) -> dict:
        return self.prepare_chat(body)()

    def prepare_chat(self, body: dict):
        text = body.get("text")
        _draft_bytes(text)
        history = body.get("messages")
        repair = body.get("repair", False)
        if type(repair) is not bool:
            raise EditorError(HTTPStatus.BAD_REQUEST, "Invalid conversation.")
        turns = _validate_chat_messages(history, require_user=not repair)
        messages = [{"role": "system", "content": _INSTRUCTIONS}, *turns]

        previous = (self._read_bytes(self.path.resolve()) or b"").decode("utf-8", errors="replace")
        error = _validation_error(text, previous)
        if repair and not error:
            raise EditorError(HTTPStatus.BAD_REQUEST, "The draft is already valid.")
        # Check the unencoded fields as well, so JSON escaping cannot hide a pasted secret.
        if _contains_credentials(text, self.secret_names) or any(
            _contains_credentials(m["content"], self.secret_names) for m in messages[1:]
        ):
            raise EditorError(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                "Remove credentials from the draft and conversation before contacting the agent.",
            )
        instruction = messages.pop()["content"] if history and history[-1]["role"] == "user" else ""
        messages.append(
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "request": instruction,
                        "draft": text,
                        "validation_error": error,
                        "repair": repair,
                    }
                ),
            }
        )
        return partial(self._finish_chat, messages, previous, text, repair)

    def _finish_chat(self, messages, previous, text, repair):
        if not self.chat_lock.acquire(blocking=False):
            raise EditorError(HTTPStatus.CONFLICT, "The configuration agent is already responding.")
        try:
            reply, proposal = self._complete(messages)
        finally:
            self.chat_lock.release()

        if proposal is not None:
            try:
                _draft_bytes(proposal)
                error = _validation_error(proposal, previous)
            except EditorError as exc:
                error = str(exc)
            if error:
                raise EditorError(
                    HTTPStatus.BAD_GATEWAY, f"The agent proposed invalid configuration. {error}"
                )
        elif repair:
            raise EditorError(HTTPStatus.BAD_GATEWAY, "The agent did not propose a repair.")
        return {"reply": reply, "text": proposal if proposal != text else None}

    def _complete(self, messages: list[dict]) -> tuple[str, str | None]:
        # urlopen only limits socket inactivity. A killable process also bounds DNS,
        # redirects and responses that keep sending bytes past the chat deadline.
        try:
            result = subprocess.run(
                [sys.executable, "-m", "sadoc.ui_config"],
                cwd=Path(__file__).resolve().parent.parent,
                input=json.dumps({"model": asdict(self.model), "messages": messages}).encode(),
                capture_output=True,
                timeout=_CONFIG_MODEL_TIMEOUT_MINUTES * 60,
                check=True,
            )
        except subprocess.TimeoutExpired:
            raise _config_model_timeout() from None
        except subprocess.CalledProcessError as exc:
            diagnostic = redact_secrets(
                (exc.stderr or b"").decode(errors="replace"), secret_names=self.secret_names
            )
            logging.getLogger(__name__).error(
                "Configuration agent exited with code %s: %s", exc.returncode, diagnostic[-4096:]
            )
            raise EditorError(
                HTTPStatus.BAD_GATEWAY, "The configuration agent request failed."
            ) from None
        except OSError:
            logging.getLogger(__name__).exception("Could not start the configuration agent")
            raise EditorError(
                HTTPStatus.BAD_GATEWAY, "The configuration agent request failed."
            ) from None
        try:
            answer = json.loads(result.stdout)
            if not isinstance(answer, dict):
                raise ValueError("invalid agent response")
            if "error" in answer:
                status, message = answer["status"], answer["error"]
                if type(status) is not int or status not in (502, 504):
                    raise ValueError("invalid agent status")
                if not isinstance(message, str) or not message.strip():
                    raise ValueError("invalid agent error")
                raise EditorError(HTTPStatus(status), message)
            return _completion_fields(answer)
        except (ValueError, KeyError, TypeError, RecursionError):
            raise EditorError(
                HTTPStatus.BAD_GATEWAY, "The configuration agent returned an unreadable response."
            ) from None


def _completion_fields(answer: dict) -> tuple[str, str | None]:
    reply, proposal = answer["reply"], answer["text"]
    if not isinstance(reply, str) or not reply.strip():
        raise ValueError("empty reply")
    if proposal is not None and not isinstance(proposal, str):
        raise ValueError("invalid proposal")
    return reply.strip()[:MAX_MESSAGE_CHARS], proposal


def _config_model_timeout() -> EditorError:
    return EditorError(
        HTTPStatus.GATEWAY_TIMEOUT,
        f"Sadoc timed out waiting for the model (limit: {_CONFIG_MODEL_TIMEOUT_MINUTES} minutes). Try again.",
    )


def _request_completion(model: config.ModelSpec, messages: list[dict]) -> tuple[str, str | None]:
    payload = {"model": model.model, "messages": messages, "max_tokens": model.max_tokens}
    if model.reasoning_effort is not None:
        payload["chat_template_kwargs"] = {"reasoning_effort": model.reasoning_effort}
    try:
        base = model.base_url.rstrip("/")
        if not base.endswith("/v1"):
            base += "/v1"
        url = urlsplit(base)
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
            raise ValueError("invalid model URL")
        request = urllib.request.Request(
            f"{base}/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(
            request, timeout=_CONFIG_MODEL_TIMEOUT_MINUTES * 60
        ) as response:
            raw = response.read(_MAX_COMPLETION_BYTES + 1)
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in (HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.GATEWAY_TIMEOUT):
            raise EditorError(
                HTTPStatus.GATEWAY_TIMEOUT,
                f"The model endpoint reported a timeout (HTTP {exc.code}). Try again.",
            ) from None
        raise EditorError(
            HTTPStatus.BAD_GATEWAY, f"The model endpoint returned HTTP {exc.code}."
        ) from None
    except (AttributeError, OSError, HTTPException, ValueError) as exc:
        cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(cause, TimeoutError):
            raise _config_model_timeout() from None
        raise EditorError(HTTPStatus.BAD_GATEWAY, "Could not reach the configured model.") from None
    try:
        if len(raw) > _MAX_COMPLETION_BYTES:
            raise ValueError("oversized completion")
        content = _strip_json_fences(json.loads(raw)["choices"][0]["message"]["content"])
        return _completion_fields(json.loads(content))
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
        raise EditorError(
            HTTPStatus.BAD_GATEWAY, "The model returned an unreadable response. Try again."
        ) from None


_DRAFT_TIMEOUT_MINUTES = 10
_DRAFT_IDLE_SECONDS = 60
_RUN_DRAFT_INSTRUCTIONS = """Draft a recurring repository task for an operator.
Return a concise, editable prompt in the language of the description. Organize
it into Task and Expected outcome sections with headings in that language.
Preserve the operator's intent. Include a Verification section only when the
request needs one. Immediately before that section put the exact standalone
line <!-- verification -->, even when the heading is in another language.
Do not perform the task or decide publication, scheduling or sandbox settings."""

_RUN_CHAT_INSTRUCTIONS = """You help the operator draft and refine a recurring repository task for Sadoc.
Reply in the user's language. Return ONLY a JSON object with:
- "reply": brief conversational response, explanation of changes, or clarifying question
- "prompt": the complete proposed "Task and expected outcome" prompt (string), or null if discussing or asking a question
- "verification": the complete proposed optional verification instructions (string), or null if unchanged or not needed
The latest draft in the request is authoritative. Preserve the operator's intent and manual edits.
When proposing a prompt, organize it concisely into Task and Expected outcome sections with headings in the user's language.
Put verification instructions in the "verification" field rather than inside "prompt". Return "" for "verification" only if asked to clear it.
Do not perform the task or decide publication, repository scope, scheduling or sandbox settings.
The operator reviews proposals in the conversation and applies them to the form separately."""


class RunEditor:
    def __init__(self, path: Path, cfg: config.Config):
        self.path = path
        self.cfg = cfg
        self.draft_lock = Lock()
        self.secret_names = set(SECRET_PATTERNS).union(cfg.notify_secret_names())

    def handle(self, action: str, body: dict) -> dict:
        if action == "draft":
            return self._draft(body.get("description"))
        if action == "run_chat":
            return self.prepare_chat(body)()
        key = body.get("id")
        if key is not None and not isinstance(key, str):
            raise EditorError(HTTPStatus.BAD_REQUEST, "Invalid run identifier.")
        with closing(sqlite3.connect(self.path, timeout=5)) as conn:
            catalog = RunCatalog(conn)
            policy = {
                "allow_network": self.cfg.allow_network,
                "allow_containers": self.cfg.allow_containers,
            }
            repo = body.get("repo")
            if action == "list" and not repo:
                rows = conn.execute(
                    "SELECT owner || '/' || name FROM repos WHERE in_scope=1 "
                    "ORDER BY owner COLLATE NOCASE, name COLLATE NOCASE"
                )
                return {
                    "runs": catalog.definitions(),
                    "repos": [r[0] for r in rows],
                    "policy": policy,
                }
            if action != "template":
                if not isinstance(repo, str) or repo.count("/") != 1:
                    raise EditorError(HTTPStatus.BAD_REQUEST, "A repository is required.")
                repository = conn.execute(
                    "SELECT in_scope FROM repos WHERE owner=? AND name=?", repo.split("/")
                ).fetchone()
                if repository is None:
                    raise EditorError(HTTPStatus.NOT_FOUND, "Repository not found.")
                if action == "list":
                    runs = catalog.list(repo)
                    if not repository[0]:
                        for run in runs:
                            run["enabled"] = False
                    return {"runs": runs, "policy": policy}
            try:
                fields = body.get("fields")
                if isinstance(fields, dict) and any(
                    isinstance(value, str) and _contains_credentials(value, self.secret_names)
                    for value in fields.values()
                ):
                    raise EditorError(
                        HTTPStatus.UNPROCESSABLE_ENTITY, "Remove credentials from the run settings."
                    )
                if action == "template":
                    if type(body.get("enabled")) is not bool or not isinstance(
                        body.get("scope"), dict
                    ):
                        raise ValueError("Choose a schedule and repository scope for this run.")
                    return {
                        "id": catalog.save_template(
                            key,
                            fields,
                            enabled=body["enabled"],
                            scope=body["scope"],
                            draft_id=body.get("draft_id"),
                        )
                    }
                if isinstance(fields, dict) and "enabled" in fields:
                    raise ValueError("Edit the run’s repository scope on the Runs page.")
                catalog.set_override(repo, key, fields)
            except ValueError as exc:
                raise EditorError(HTTPStatus.BAD_REQUEST, str(exc)) from None
        return {"id": key}

    def _run_pi(self, instructions: str, message: str, *, busy_message: str):
        if not self.draft_lock.acquire(blocking=False):
            raise EditorError(HTTPStatus.CONFLICT, busy_message)
        try:
            with TemporaryDirectory(prefix="sadoc-draft-") as directory:
                root = Path(directory)
                workspace = root / "workspace"
                workspace.mkdir()
                with PiSession(
                    workspace,
                    PiModel.from_spec(self.cfg.base_model),
                    root / "agent",
                    allow_network=False,
                    allow_containers=False,
                    scrub_env=True,
                    extra_secrets=self.cfg.notify_secret_names(),
                    timeout_s=_DRAFT_TIMEOUT_MINUTES * 60,
                    extra_args=[
                        "--no-tools",
                        "--no-mcp",
                        "--no-skills",
                        "--no-context-files",
                        "--no-prompt-templates",
                        "--system-prompt",
                        instructions,
                    ],
                ) as session:
                    return session.prompt(
                        message, report_only=True, idle_timeout=_DRAFT_IDLE_SECONDS
                    )
        except PiInactivityTimeout:
            raise EditorError(
                HTTPStatus.GATEWAY_TIMEOUT,
                f"The model reported no progress for {_DRAFT_IDLE_SECONDS} seconds. Try again in a moment.",
            ) from None
        except PiPromptTimeout:
            raise EditorError(
                HTTPStatus.GATEWAY_TIMEOUT,
                f"Draft generation reached the {_DRAFT_TIMEOUT_MINUTES}-minute time limit. "
                "Try again with a more focused description.",
            ) from None
        except PiIncompleteResponse:
            raise EditorError(
                HTTPStatus.BAD_GATEWAY, "The model did not return a complete prompt. Try again."
            ) from None
        except PiError as exc:
            if is_transient_llm_error(exc):
                raise EditorError(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    "The model service is temporarily unavailable. Try again in a moment.",
                ) from None
            raise EditorError(
                HTTPStatus.BAD_GATEWAY,
                "Pi failed to generate a draft. Check the model configuration.",
            ) from None
        except OSError as exc:
            message = (
                "Sadoc could not find the pi executable. Check the worker installation."
                if isinstance(exc, FileNotFoundError) and exc.filename == "pi"
                else "Sadoc could not run the draft session. Check the worker installation and permissions."
            )
            raise EditorError(HTTPStatus.BAD_GATEWAY, message) from None
        finally:
            self.draft_lock.release()

    def _draft(self, description: object) -> dict:
        if (
            not isinstance(description, str)
            or not len(description.strip()) > 0
            or len(description) > MAX_MESSAGE_CHARS
        ):
            raise EditorError(HTTPStatus.BAD_REQUEST, "Describe the task in 1 to 4000 characters.")
        if _contains_credentials(description, self.secret_names):
            raise EditorError(
                HTTPStatus.UNPROCESSABLE_ENTITY, "Remove credentials from the description."
            )
        result = self._run_pi(
            _RUN_DRAFT_INSTRUCTIONS,
            description,
            busy_message="A draft is already being generated. Try again after it finishes.",
        )
        prompt = result.text.strip()
        if len(prompt) > 16000:
            raise EditorError(
                HTTPStatus.BAD_GATEWAY,
                "The generated prompt exceeded 16000 characters. Try again with a narrower task.",
            )
        return {"prompt": prompt}

    def prepare_chat(self, body: dict):
        raw_draft = body.get("draft")
        if not isinstance(raw_draft, dict) or set(raw_draft) - {"name", "prompt", "verification"}:
            raise EditorError(HTTPStatus.BAD_REQUEST, "Invalid run draft.")
        draft = {}
        for key, limit in (("name", 160), ("prompt", 16000), ("verification", 16000)):
            value = raw_draft.get(key, "")
            if not isinstance(value, str) or len(value) > limit:
                raise EditorError(HTTPStatus.BAD_REQUEST, "Invalid run draft.")
            draft[key] = value

        turns = _validate_chat_messages(body.get("messages"), require_user=True)

        if any(_contains_credentials(value, self.secret_names) for value in draft.values()) or any(
            _contains_credentials(turn["content"], self.secret_names) for turn in turns
        ):
            raise EditorError(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                "Remove credentials from the draft and conversation before contacting the agent.",
            )

        payload = json.dumps(
            {
                "draft": draft,
                "conversation": turns[:-1],
                "request": turns[-1]["content"],
            },
            ensure_ascii=False,
        )
        return partial(self._finish_chat, payload, draft)

    def _finish_chat(self, payload, draft):
        result = self._run_pi(
            _RUN_CHAT_INSTRUCTIONS,
            payload,
            busy_message="The run prompt agent is already responding. Try again after it finishes.",
        )
        if result.stop_reason != "stop":
            raise EditorError(HTTPStatus.BAD_GATEWAY, "The model returned an incomplete response.")
        try:
            response = json.loads(_strip_json_fences(result.text))
            if not isinstance(response, dict):
                raise ValueError("expected JSON object")
            reply = response["reply"]
            proposed_prompt = response.get("prompt")
            proposed_verification = response.get("verification")
            if not isinstance(reply, str) or not reply.strip():
                raise ValueError("empty reply")
            if proposed_prompt is not None:
                if not isinstance(proposed_prompt, str) or len(proposed_prompt) > 16000:
                    raise ValueError("invalid prompt proposal")
                proposed_prompt = proposed_prompt.strip() or None
            if proposed_verification is not None:
                if not isinstance(proposed_verification, str) or len(proposed_verification) > 16000:
                    raise ValueError("invalid verification proposal")
                proposed_verification = proposed_verification.strip()
        except (ValueError, KeyError, TypeError, RecursionError):
            raise EditorError(
                HTTPStatus.BAD_GATEWAY, "The model returned an unreadable response. Try again."
            ) from None
        return {
            "reply": reply.strip()[:MAX_MESSAGE_CHARS],
            "prompt": proposed_prompt if proposed_prompt != draft["prompt"].strip() else None,
            "verification": (
                proposed_verification
                if proposed_verification != draft["verification"].strip()
                else None
            ),
        }


if __name__ == "__main__":
    request = json.load(sys.stdin.buffer)
    try:
        reply, proposal = _request_completion(
            config.ModelSpec(**request["model"]), request["messages"]
        )
        answer = {"reply": reply, "text": proposal}
    except EditorError as error:
        answer = {"error": str(error), "status": error.status}
    sys.stdout.buffer.write(json.dumps(answer).encode())
