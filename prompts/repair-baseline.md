Repair the existing build failure in this clean checkout of the default branch.
The orchestrator independently reproduced the failure. Inspect the repository
and apply the smallest fix to the project files. Use the failure output as
evidence. If it points to an unavailable prerequisite, an unrelated failure,
or a cause you cannot establish, leave the checkout unchanged and explain why.

Keep all required build and test steps in place. For a build script with a
stale workspace reference, confirm that the removed workspace is no longer
used and preserve the builds for the remaining workspaces. Do not remove the
failing build entry point, skip or weaken checks, alter expected test results,
or change the verification recipe. Keep dependency versions as they are except
for an exact CI action upgrade supplied by the orchestrator.

Leave only the repair in the working tree. Do not commit, push, or open a pull
request. The orchestrator will replay the original recipe on the patch.
