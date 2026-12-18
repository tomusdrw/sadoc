"""What Sadoc tells you, and how.

Every alert becomes an email: a subject line in his voice, a body rendered from
blocks, and a plain-text twin for clients that prefer it.

The GitHub side of the identity is handled separately - see `persona.py`.
"""

from __future__ import annotations

import hashlib
import re
import time

from . import email_template as et
from .email_template import Block
from .persona import Persona
from .sanitize import contains_leak, split_internal_details, strip_terminal_sequences

# Alert kinds
CI_FAILED = "ci_failed"
REVIEW_RECEIVED = "review_received"
REVIEW_UNADDRESSED = "review_unaddressed"
READY_TO_MERGE = "ready_to_merge"
REMINDER_REVIEW = "reminder_review"
REMINDER_MERGE = "reminder_merge"
BLOCKED = "blocked"
AUTO_MERGED = "auto_merged"
RELEASE_DUE = "release_due"
UNSUPPORTED_ECOSYSTEM = "unsupported_ecosystem"
FAILURE = "failure"
NIGHTLY_SUMMARY = "nightly_summary"

# Kinds that are worth waking up for, versus a daily digest.
URGENT = {CI_FAILED, REVIEW_UNADDRESSED, BLOCKED, REVIEW_RECEIVED, AUTO_MERGED, FAILURE}

# Accent colour per kind, so the header bar says something at a glance.
_TONES = {
    CI_FAILED: (et.WARN, et.WARN_SOFT),
    REVIEW_UNADDRESSED: (et.WARN, et.WARN_SOFT),
    BLOCKED: (et.DANGER, et.DANGER_SOFT),
    FAILURE: (et.DANGER, et.DANGER_SOFT),
    AUTO_MERGED: (et.OK, et.OK_SOFT),
    READY_TO_MERGE: (et.OK, et.OK_SOFT),
    NIGHTLY_SUMMARY: (et.ACCENT, et.ACCENT_SOFT),
}

_TONE_PALETTE = {
    "ok": (et.OK, et.OK_SOFT),
    "warn": (et.WARN, et.WARN_SOFT),
    "danger": (et.DANGER, et.DANGER_SOFT),
}


class Alert:
    """One thing to tell the human about."""

    def __init__(
        self,
        kind: str,
        subject: str,
        blocks: list[Block],
        *,
        repo: str | None = None,
        pr_number: int | None = None,
        dedupe_key: str = "",
        heading: str = "",
        footer: str = "",
        persona: Persona | None = None,
        failure_context: tuple[str, str] | None = None,
        ci_checks: list[dict] | None = None,
        attention: bool = False,
        tone: str = "",
    ):
        self.kind = kind
        self.subject = subject
        self.blocks = blocks
        self.repo = repo
        self.pr_number = pr_number
        self.dedupe_key = dedupe_key
        self.heading = heading
        self.persona = persona or Persona()
        self.footer = footer or self.persona.signature()
        self.failure_context = failure_context
        self.ci_checks = ci_checks
        self.incident_scope = ""
        self.attention = attention
        self.tone = tone
        self.headers = {
            "X-Sadoc-Kind": kind,
            "X-Sadoc-Attention": "true" if attention else "false",
        }

    # ---------------------------------------------------------------- text
    @property
    def text(self) -> str:
        return et.render_text(self.subject, self.blocks, self.footer)

    @property
    def html(self) -> str:
        default_tone = (et.WARN, et.WARN_SOFT) if self.attention else (et.ACCENT, et.ACCENT_SOFT)
        accent, soft = _TONE_PALETTE.get(self.tone, _TONES.get(self.kind, default_tone))
        return et.render_html(
            self.subject,
            self.blocks,
            heading=self.heading,
            accent=accent,
            accent_soft=soft,
            footer=self.footer,
            preheader=self.blocks[0].value if self.blocks else "",
            accent_label=self.persona.name,
        )

    def insert_after_rows(self, *blocks: Block) -> None:
        """Keep repository and pull request details together above the analysis."""
        index = next(
            (i for i, item in enumerate(self.blocks) if item.kind != "row"), len(self.blocks)
        )
        self.blocks[index:index] = blocks

    def signature(self, extra: str = "") -> str:
        """The footer of the email."""
        parts = [self.persona.tagline]
        if extra:
            parts.append(extra)
        return " &middot; ".join(parts) if parts else ""


def _rows(*pairs) -> list[Block]:
    return [Block(kind="row", label=label, value=value) for label, value in pairs]


def operator_note_blocks(notes: list[str]) -> list[Block]:
    if not notes:
        return []
    return [
        Block(kind="paragraph", value="**Extra notes (kept out of the PR)**"),
        Block(kind="list", items=notes),
    ]


def ci_failed(
    repo: str,
    number: int,
    url: str,
    tier: str,
    detail: str,
    persona: Persona | None = None,
    *,
    checks: list[dict] | None = None,
    repair_note: str = "",
) -> Alert:
    p = persona or Persona()
    blocks = _rows(
        ("Repository", repo),
        ("Pull request", f"#{number}"),
        ("Link", url),
    )
    if detail:
        blocks.append(Block(kind="paragraph", value=detail))
    blocks.append(
        Block(
            kind="note",
            tone="warn",
            value="The checks need your attention.",
        )
    )
    return Alert(
        CI_FAILED,
        p.subject(f"the checks are failing on {repo}", attention=True),
        blocks,
        repo=repo,
        pr_number=number,
        dedupe_key=f"{CI_FAILED}:{repo}#{number}",
        heading="A wrong turning on the road",
        failure_context=(
            "pull request CI",
            detail + (f"\nLast repair report: {repair_note}" if repair_note else ""),
        ),
        ci_checks=checks,
        persona=p,
        attention=True,
    )


def review_received(
    repo: str,
    number: int,
    url: str,
    author: str,
    body: str,
    addressed: bool,
    persona: Persona | None = None,
) -> Alert:
    p = persona or Persona()
    blocks = _rows(
        ("Repository", repo),
        ("Pull request", f"#{number}"),
        ("Link", url),
        ("From", f"@{author}"),
    )
    if body:
        blocks.append(Block(kind="paragraph", value=body[:1500]))
    blocks.append(
        Block(
            kind="note",
            tone="ok" if addressed else "warn",
            value="I have dealt with the comment."
            if addressed
            else "I could not deal with this one - it needs you.",
        )
    )
    attention = not addressed
    subject_text = f"a review on {repo} (handled)" if addressed else f"a review on {repo} needs you"
    return Alert(
        REVIEW_RECEIVED,
        p.subject(subject_text, attention=attention),
        blocks,
        repo=repo,
        pr_number=number,
        dedupe_key=f"{REVIEW_RECEIVED}:{repo}#{number}:{author}",
        heading="Word from the trail",
        persona=p,
        attention=attention,
        tone="ok" if addressed else "warn",
    )


def ready_to_merge(
    repo: str,
    number: int,
    url: str,
    tier: str,
    persona: Persona | None = None,
    *,
    titles: list[str] | None = None,
    notes: str = "",
    operator_notes: list[str] | None = None,
    is_toolchain: bool = False,
) -> Alert:
    p = persona or Persona()
    proposal = (
        "toolchain update"
        if is_toolchain
        else {
            "A": "dependency update",
            "B": "major dependency update",
            "C": "security update",
            "D": "default branch repair",
            "baseline-repair": "baseline build repair",
        }.get(tier, "pull request")
    )
    subject = f"{proposal} ready for review in {repo}"
    blocks = _rows(("Repository", repo), ("Pull request", f"#{number}"), ("Link", url))
    if titles:
        blocks.append(Block(kind="list", items=titles))
    if notes:
        blocks.append(Block(kind="paragraph", value=notes))
    if operator_notes:
        subject += " (extra notes)"
        blocks.extend(operator_note_blocks(operator_notes))
    blocks.append(
        Block(
            kind="note",
            tone="ok",
            value="CI is green. Review this pull request and merge it when ready.",
        )
    )
    return Alert(
        READY_TO_MERGE,
        p.subject(subject, attention=True),
        blocks,
        repo=repo,
        pr_number=number,
        dedupe_key=f"{READY_TO_MERGE}:{repo}#{number}",
        heading="Checks passed. Your review is needed.",
        persona=p,
        attention=True,
        tone="danger" if tier == "C" else "warn" if operator_notes else "ok",
    )


def reminder_review(
    repo: str, number: int, url: str, tier: str, age_hours: int, persona: Persona | None = None
) -> Alert:
    p = persona or Persona()
    blocks = _rows(
        ("Repository", repo),
        ("Pull request", f"#{number}"),
        ("Link", url),
        ("Waiting for", f"{age_hours} hours"),
    )
    blocks.append(
        Block(
            kind="note",
            tone="warn",
            value="Still no word from you. Review it and merge it, or close it if the "
            "update is not wanted.",
        )
    )
    return Alert(
        REMINDER_REVIEW,
        p.subject(f"{repo} is still waiting for your review", attention=True),
        blocks,
        repo=repo,
        pr_number=number,
        dedupe_key=f"{REMINDER_REVIEW}:{repo}#{number}:{int(time.time() // 86400)}",
        heading="A reminder from the trail",
        persona=p,
        attention=True,
    )


def reminder_merge(
    repo: str, number: int, url: str, tier: str, age_hours: int, persona: Persona | None = None
) -> Alert:
    p = persona or Persona()
    blocks = _rows(
        ("Repository", repo),
        ("Pull request", f"#{number}"),
        ("Link", url),
        ("Green for", f"{age_hours} hours"),
    )
    blocks.append(
        Block(
            kind="note",
            tone="warn",
            value="The checks have been green for a while. Merge it or close it.",
        )
    )
    return Alert(
        REMINDER_MERGE,
        p.subject(f"{repo} is green but still unmerged", attention=True),
        blocks,
        repo=repo,
        pr_number=number,
        dedupe_key=f"{REMINDER_MERGE}:{repo}#{number}:{int(time.time() // 86400)}",
        heading="A reminder from the trail",
        persona=p,
        attention=True,
    )


def blocked(repo: str, reason: str, url: str = "", persona: Persona | None = None) -> Alert:
    p = persona or Persona()
    blocks = _rows(("Repository", repo))
    if url:
        blocks.append(Block(kind="row", label="Pull request", value=url))
    blocks.append(Block(kind="paragraph", value=reason))
    blocks.append(
        Block(
            kind="note",
            tone="danger",
            value="I have given up on this one. It needs a hand.",
        )
    )
    return Alert(
        BLOCKED,
        p.subject(f"I have given up on {repo}", attention=True),
        blocks,
        repo=repo,
        dedupe_key=f"{BLOCKED}:{repo}:{int(time.time() // 86400)}",
        heading="Blocked",
        persona=p,
        attention=True,
    )


def merge_blocked(repo: str, number: int, url: str, reason: str, persona: Persona) -> Alert:
    return Alert(
        BLOCKED,
        persona.subject(f"{repo}#{number} needs your help", attention=True),
        [*_rows(("Pull request", url)), Block(kind="paragraph", value=reason)],
        repo=repo,
        pr_number=number,
        dedupe_key=f"{BLOCKED}:{repo}#{number}",
        heading="The pull request is blocked",
        persona=persona,
        attention=True,
    )


def _update_scope(targets: list[dict]) -> str:
    if all(u.get("action") == "lockfile" for u in targets):
        return "It refreshes the lockfile without changing the declared version ranges."
    manifests = {
        u["manifest"] for u in targets if u.get("manifest") and u.get("action") != "lockfile"
    }
    if len(manifests) == 1:
        return f"It changes the version requirements in `{next(iter(manifests))}`."
    if manifests:
        return f"It changes version requirements across {len(manifests)} files."
    return "The pull request lists the full dependency changes."


def _repeats_update(sentence: str, targets: list[dict]) -> bool:
    plain = sentence.replace("`", "").rstrip(".!?")
    for target in targets:
        name = re.escape(target["name"])
        latest = re.escape(target["latest"])
        # A short "widget to 1.2" needs a bump verb. A version elsewhere
        # in the sentence can describe a separate runtime requirement.
        if re.search(
            rf"\b(?:bumps?|updates?|upgrades?) {name} to {latest}(?=$|[\s,;:)])", plain, re.I
        ):
            return True
        if current := target.get("current"):
            change = rf"(?<![\w./@+-]){name} from {re.escape(current)} to {latest}(?=$|[\s,;:)])"
            if re.search(change, plain):
                return True
    return False


def _package_example(name: str, versions: list[tuple[str | None, str]]) -> str:
    changes = list(dict.fromkeys(versions))
    current, latest = changes[0]
    if len(changes) == 1:
        previous = f" from {current}" if current else ""
        return f"`{name}`{previous} to {latest}"
    if all(old and new == latest for old, new in changes):
        sources = (
            f"{current} and {changes[1][0]}" if len(changes) == 2 else f"{len(changes)} versions"
        )
        return f"`{name}` from {sources} to {latest}"
    examples = ", ".join(f"{old or '(unpinned)'} → {new}" for old, new in changes[:2])
    return f"`{name}` ({examples}{', …' if len(changes) > 2 else ''})"


def update_summary(updates: list[dict], review_note: str) -> str:
    """Describe the recorded targets and one consequence of the update."""
    targets = [u for u in updates if u.get("name") and u.get("latest")]
    if not targets:
        return ""
    changes: dict[str, list[tuple[str | None, str]]] = {}
    for target in targets:
        changes.setdefault(target["name"], []).append((target.get("current"), target["latest"]))
    examples = " and ".join(
        _package_example(name, versions) for name, versions in list(changes.items())[:2]
    )
    if len(changes) > 2:
        examples = f"{len(changes)} dependencies, including {examples}"

    # The stored note can fall back to the original update report.
    note, _ = split_internal_details(review_note)
    for sentence in re.split(r"(?<=[.!?])\s+", " ".join(note.split())):
        if not sentence or len(sentence) > 240 or contains_leak(sentence):
            continue
        if _repeats_update(sentence, targets):
            continue
        if not sentence.endswith((".", "!", "?")):
            sentence += "."
        break
    else:
        sentence = _update_scope(targets)
    return f"This PR updates {examples}. {sentence}"


def auto_merged(
    repo: str, number: int, url: str, tier: str, persona: Persona | None = None
) -> Alert:
    p = persona or Persona()
    blocks = _rows(
        ("Repository", repo),
        ("Pull request", f"#{number}"),
        ("Link", url),
    )
    blocks.append(
        Block(
            kind="note",
            tone="ok",
            value=f"Merged automatically under your policy for tier {tier}.",
        )
    )
    return Alert(
        AUTO_MERGED,
        p.subject(f"merged {repo} for you"),
        blocks,
        repo=repo,
        pr_number=number,
        dedupe_key=f"{AUTO_MERGED}:{repo}#{number}",
        heading="Another season on the road",
        persona=p,
        attention=False,
    )


def _truncate_detail(text: str, limit: int = 2400) -> str:
    """Keep the opening summary and final error lines without slicing mid-word."""
    if len(text) <= limit:
        return text
    marker = "\n… [truncated] …\n"
    budget = limit - len(marker)
    head_budget = int(budget * 0.4)
    tail_budget = budget - head_budget
    head = text[:head_budget]
    for sep in ("\n", " "):
        idx = head.rfind(sep)
        if idx >= head_budget // 2:
            head = head[:idx]
            break
    tail = text[-tail_budget:]
    for sep in ("\n", " "):
        idx = tail.find(sep)
        if 0 <= idx <= tail_budget // 2:
            tail = tail[idx + 1 :]
            break
    return head.rstrip() + marker + tail.lstrip()


def failure(
    repo: str,
    stage: str,
    detail: str,
    persona: Persona | None = None,
    *,
    incident: str = "",
    scope: str = "",
    skip_analysis: bool = False,
) -> Alert:
    p = persona or Persona()
    detail = strip_terminal_sequences(detail).strip()
    blocks = _rows(
        ("Repository", repo),
        ("Stage", stage),
    )
    if detail:
        blocks.append(Block(kind="code", value=_truncate_detail(detail)))
    blocks.append(
        Block(
            kind="note",
            tone="danger",
            value="Something went wrong and I could not finish. It needs a hand.",
        )
    )
    resolved_scope = scope or ("build discovery" if stage == "toolchain build discovery" else stage)
    identity = hashlib.sha256((incident or detail).encode()).hexdigest()
    alert = Alert(
        FAILURE,
        p.subject(f"I could not finish {repo}", attention=True),
        blocks,
        repo=repo,
        dedupe_key=f"{FAILURE}:{repo}:{resolved_scope}:{identity}"
        if incident
        else f"{FAILURE}:{repo}:{stage}:{int(time.time() // 86400)}:{identity}",
        heading="Something went wrong",
        persona=p,
        failure_context=(stage, detail[-12000:]) if detail.strip() and not skip_analysis else None,
        attention=True,
    )
    if incident:
        alert.incident_scope = resolved_scope
    return alert


def advisory_deferred(
    repo: str, target: tuple[str, str, str], reason: str, detail: str, persona: Persona
) -> Alert:
    scope = "advisory " + " ".join(target)
    identity = hashlib.sha256(reason.encode()).hexdigest()
    alert = Alert(
        "advisory_deferred",
        persona.subject(f"waiting for the advisory check on {repo}"),
        [*_rows(("Repository", repo)), Block(kind="paragraph", value=detail)],
        repo=repo,
        dedupe_key=f"advisory_deferred:{repo}:{identity}",
        heading="Advisory lookup deferred",
        persona=persona,
        tone="warn",
    )
    alert.incident_scope = scope
    return alert


def unsupported_ecosystem(
    repo: str,
    languages: list[str],
    manifests: list[str],
    note: str = "",
    also_supported: bool = False,
    persona: Persona | None = None,
) -> Alert:
    """A repository uses something Sadoc does not know how to update."""
    p = persona or Persona()
    blocks = _rows(
        ("Repository", repo),
        ("Language", ", ".join(languages)),
        ("Found", ", ".join(f"`{m}`" for m in manifests)),
    )
    if note:
        blocks.append(Block(kind="paragraph", value=note))
    if also_supported:
        blocks.append(
            Block(
                kind="note",
                tone="warn",
                value="These paths are not yet on my maps, so I cannot update these dependencies. "
                "The rest of the repository is still looked after, and nothing is broken by this.",
            )
        )
    else:
        blocks.append(
            Block(
                kind="note",
                tone="warn",
                value="This path is not yet on my maps, so I cannot update this repository. "
                "Nothing is broken by this, but its dependencies will not be looked after yet.",
            )
        )
    return Alert(
        UNSUPPORTED_ECOSYSTEM,
        p.subject(f"I cannot look after {repo} yet"),
        blocks,
        repo=repo,
        dedupe_key=f"{UNSUPPORTED_ECOSYSTEM}:{repo}",
        heading="A tongue beyond my lore",
        footer=p.signature(),
        persona=p,
        attention=False,
    )


def release_due(
    repo: str,
    version: str,
    published: str,
    kinds: list[str],
    note: str,
    persona: Persona | None = None,
) -> Alert:
    """The version has moved on and the project may owe a release."""
    p = persona or Persona()
    blocks = _rows(
        ("Repository", repo),
        ("Version now", version),
        ("Last published", published or "nothing yet"),
        ("What a release means here", ", ".join(kinds) if kinds else "not worked out"),
    )
    if note:
        blocks.append(Block(kind="paragraph", value=note))
    blocks.append(
        Block(
            kind="note",
            tone="warn",
            value="The version has moved past what has been published. A release would "
            "put it out in the world.",
        )
    )
    return Alert(
        RELEASE_DUE,
        p.subject(f"{repo} is ready for a release", attention=True),
        blocks,
        repo=repo,
        dedupe_key=f"{RELEASE_DUE}:{repo}:{version}",
        heading="Ready to be let go",
        footer=p.signature(),
        persona=p,
        attention=True,
    )


def nightly_summary(
    repos: list[str],
    prs_opened: int,
    prs_merged: int,
    failures: list[str],
    persona: Persona | None = None,
) -> Alert:
    p = persona or Persona()
    blocks = _rows(
        ("Repositories with outdated dependencies", str(len(repos))),
        ("Pull requests opened tonight", str(prs_opened)),
        ("Pull requests merged", str(prs_merged)),
    )
    if failures:
        blocks.append(Block(kind="paragraph", value="Needing a hand: " + ", ".join(failures[:10])))
    attention = bool(failures)
    subject_text = (
        f"the night's report ({len(failures)} needing a hand)" if failures else "the night's report"
    )
    return Alert(
        NIGHTLY_SUMMARY,
        p.subject(subject_text, attention=attention),
        blocks,
        dedupe_key=f"{NIGHTLY_SUMMARY}:{time.strftime('%Y-%m-%d')}",
        heading="The night's report",
        persona=p,
        attention=attention,
        tone="warn" if attention else "",
    )
