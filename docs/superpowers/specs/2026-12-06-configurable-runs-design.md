# Configurable repository runs

## Intent

Operators can see and control the work Sadoc schedules for each repository. An operator can add a recurring task by describing the work in ordinary language. The first example checks the installation instructions in the README.

## Approaches

A separate prompt per repository makes one-off tasks easy but duplicates shared instructions. Shared templates with repository overrides support reuse while keeping activation, results and sandbox settings specific to each repository. Use the latter approach, as agreed. Both manual editing and assisted drafting use the same form.

## Repository controls

Show built-in and custom runs with their effective enabled state in the repository panel. Built-ins retain their current defaults and deterministic behavior. Expose existing scheduling units such as scanning, updating and monitoring with labels explaining their dependencies. Disabling a unit stops future dispatches for that repository, including already queued work, and lets active work finish. Apply the same effective configuration in service and nightly execution. The scan switch controls scheduled discovery. An enabled update may still recheck its selected candidate. The monitor switch controls follow-up on existing PRs independently. Enable a new custom template explicitly for each target repository.

## Custom templates and execution

Store shared definitions and repository overrides in operator-controlled configuration, with stable IDs independent of display names. Show inherited values and allow resetting an override. The form accepts a name and a prompt with sections for the task, expected outcome and optional verification. A separate setting selects report only (default) or a pull request when changes are needed. An example template walks through README installation, fixes inaccurate steps in PR mode and repeats the corrected instructions in a clean sandbox.

Execute enabled custom runs once per nightly cycle in disposable repository workspaces. Record results per repository and template, including errors and verification outcomes. Apply sandbox overrides within the operator's policy. Use existing credential isolation and have the orchestrator own any publication. Preserve existing scrubbing, leak checks and deterministic version selection. Empty diffs produce reports. For requested verification, require a recorded pass with evidence from the verification step before publishing. Failed, missing or inconclusive results withhold the PR. Track outstanding PRs per repository/template to avoid duplicate publication on retry.

## Assisted drafting

Place a short description input and a generate action next to the manual prompt editor. Send that description to a fresh pi RPC session through PiSession using Config.base_model. Give it drafting instructions to produce only editable prompt text in the language of the description, organized by task, expected outcome and optional verification. Preserve operator intent and omit verification when unnecessary. The session needs an empty temporary working directory and no tools or repository access. Use existing protected UI request handling and bound the generation time and input size.

Return a draft to the form. Preserve the current editor contents on failure or if they changed during generation. Fill an empty editor directly. For an existing prompt, show the suggestion for explicit replacement. Discard stale responses after navigation or a newer request. Let the operator inspect and edit the result before saving. Generating only fills the prompt. The operator controls the name, enabled state, repository, sandbox and publication mode independently.

## Acceptance

Verify existing installations retain current scheduling defaults. Exercise independent activation and overrides for two repositories, disabling queued jobs, retrying publication, successful and failed verification, and reports with empty diffs. Exercise generation through the form with the configured base model and pi, including errors, manual edits and saving. Generation alone must have no scheduling or publication side effects.
