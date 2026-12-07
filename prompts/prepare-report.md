Your last settled reply was not a usable structured discovery report. Reformat
the existing findings into a complete replacement report. All tools are disabled
for this turn. Do not repeat exploration, builds, tests or cleanup. Do not refer
to "the report above"; only this new final reply will be parsed.

Return these uppercase fields, with SETUP and VERIFY in fenced bash blocks when
needed. Keep all fields outside those blocks:

STATUS: ready | blocked | baseline_failed | tool_mismatch | fixture_missing
SETUP: <the reproducible setup already established, or NONE>
VERIFY: <the actual local build/test commands already established, or NONE>
PREREQUISITES: <unmet local requirements, or NONE>
BLOCKER_IDS: <stable operation:version or release:tag/asset identifiers for unmet requirements, or NONE>
CI_ONLY: <checks genuinely requiring CI/production access, or NONE>
INPUTS: <JSON array of tracked recipe input paths, or ["."] if uncertain>
NOTES: <what was verified and any unresolved failures>
CI_ACTION: <exact workflow action pin for an established tool incompatibility, or NONE>
CHECKS: <for baseline_failed, the complete ordered JSON check inventory>

For baseline_failed, preserve one object per required check with the exact
command, exit (null if unrun), literal diagnostic, version_command and observed
version line. VERIFY must contain the same command blocks in order. Report
blocked if the existing findings do not establish this evidence. Preserve any
failure of CI's plain pnpm frozen install and its build approval policy.

Preserve failures and missing prerequisites. Keep tool_mismatch only when the
findings identify a mismatch between the local tool and the project's pin.
Never invent a successful command,
drop applicable checks, or move a local test to CI_ONLY to obtain ready. If you
cannot reconstruct a complete recipe from existing evidence, report blocked and
explain why. A ready report will still be independently replayed on a clean tree.
