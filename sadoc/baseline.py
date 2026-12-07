"""Compare a reported baseline failure with sandboxed per-check replay evidence."""

from __future__ import annotations

import json
import re
import secrets
import shlex
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Check:
    command: str
    exit: int | None
    diagnostic: str
    version_command: str
    version: str


def checks(raw: str, verify: str) -> list[Check]:
    try:
        records = json.loads(raw)
        if not isinstance(records, list) or not records:
            raise ValueError
        items = [Check(**record) for record in records]
        for item in items:
            if not all(
                isinstance(value, str) and value.strip()
                for value in (item.command, item.version_command, item.version)
            ):
                raise ValueError
            if (
                not isinstance(item.diagnostic, str)
                or "\n" in item.diagnostic
                or "\n" in item.version
            ):
                raise ValueError
            if item.exit is not None and (type(item.exit) is not int or not 0 <= item.exit <= 255):
                raise ValueError
        if not any(item.exit for item in items):
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise ValueError("Incomplete CHECKS evidence for the reported baseline failure.") from exc

    if verify.strip() != "\n".join(item.command for item in items).strip():
        missing = [item.command for item in items if item.command not in verify]
        raise ValueError(
            "VERIFY omitted or changed required checks: "
            + (", ".join(missing) or "the ordered commands differ from CHECKS")
        )
    return items


def verify(items: list[Check]) -> str:
    """The same check isolation and failure semantics for subsequent verification."""
    if len(items) == 1:
        return items[0].command
    return "\n".join("(\n" + item.command + "\n)" for item in items)


def _script(items: list[Check], marker: str) -> str:
    # Each check inherits the same SETUP and runs with normal errexit semantics.
    # Keep one bounded excerpt per check even if a later suite prints megabytes.
    lines = [
        "(",
        "sadoc_log=$(mktemp)",
        """trap 'rm -f -- "$sadoc_log"' EXIT""",
    ]
    limit = max(1, 9000 // len(items))
    for index, item in enumerate(items):
        lines.extend(
            [
                "set +e",
                "(\nset -e -o pipefail\n" + item.version_command + '\n) > "$sadoc_log" 2>&1',
                "sadoc_version_rc=$?",
                "set -e",
                f"printf '%s\\n' 'Check {index + 1} toolchain:'",
                f'tail -c {min(limit, 500)} "$sadoc_log"',
                f'if [ "$sadoc_version_rc" -ne 0 ] || ! grep -Fxq -- {shlex.quote(item.version)} "$sadoc_log"; then',
                f"  printf '\\n%s\\n' '{marker} {index} toolchain'",
                "else",
                "set +e",
                "(\nset -e -o pipefail\n" + item.command + '\n) > "$sadoc_log" 2>&1',
                "sadoc_rc=$?",
                "set -e",
                "sadoc_match=no",
                (
                    f'if grep -Fq -- {shlex.quote(item.diagnostic)} "$sadoc_log"; then sadoc_match=yes; fi'
                    if item.diagnostic
                    else 'if [ ! -s "$sadoc_log" ]; then sadoc_match=yes; fi'
                ),
                f'tail -c {limit} "$sadoc_log"',
                f'''printf '\\n%s %s %s\\n' '{marker} {index}' "$sadoc_rc" "$sadoc_match"''',
                "fi",
            ]
        )
    return "\n".join([*lines, ")"])


def replay(
    items: list[Check],
    run: Callable[[str], tuple[bool, str]],
) -> tuple[str, str, str]:
    """Run the inventory once. Only matching command/exit/diagnostic/tool allow repair."""
    marker = "SADOC_" + secrets.token_hex(12)
    ok, output = run(_script(items, marker))
    failures = []
    differences = []
    for index, item in enumerate(items):
        record = re.search(rf"^{marker} {index} (toolchain|\d+ (?:yes|no))$", output, re.M)
        if record is None:
            differences.append(
                f"missing replay evidence (setup or execution failed): {item.command}"
            )
        elif record[1] == "toolchain":
            differences.append(f"toolchain mismatch: {item.command} (expected {item.version})")
        else:
            code, matched = record[1].split()
            if int(code) != 0:
                if int(code) == item.exit and matched == "yes":
                    failures.append(
                        f"{item.command} (exit {code}): {item.diagnostic or 'no output'}"
                    )
                else:
                    differences.append(
                        f"different exit or diagnostic: {item.command} (exit {code}; "
                        f"expected {item.exit}, {item.diagnostic or 'no output'})"
                    )
    output = output.replace(marker, "Check result (zero-based index, exit and diagnostic match):")
    if differences or not ok:
        return "blocked", "; ".join(differences) or "Incomplete baseline replay", output
    if failures:
        return "baseline_failed", "Reproduced " + "; ".join(failures), output
    return "ok", "All required checks passed.", output
