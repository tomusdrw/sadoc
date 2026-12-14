# Design notes

Background and rationale for the parts of sadoc that are not obvious from the
code. Most of this document exists because something was learned the hard way.

---

## 1. Why the model does not have the keys

The obvious design is to give the agent a GitHub token and let it do everything.
The design used here is different:

```
pi (has the model)          →  pi extension  →  bubblewrap
   no GitHub credentials         blocks push        no network
   no cloud credentials          blocks gh pr       read-only FS
                                          │
                                          ▼
orchestrator (has the credentials)     commits, pushes, opens PRs, merges
```

The model can only edit files and run commands inside a sandboxed checkout. The
process that holds the credentials is a plain Python program with no model in the
loop. A confused model cannot push, cannot open a pull request, and cannot merge
anything.

That is the single most important design decision in the project.

---

## 2. Talking to `pi`

`pi` runs as a long-lived subprocess speaking JSONL on stdin/stdout. One instance
is kept per repository for the whole pipeline (bump → migrate → fix CI → answer
reviews) so the model keeps its context and does not have to re-read the repository
at every stage.

Four things about this integration are not in the documentation:

1. **stdin must stay open.** Closing it is pi's documented orderly-shutdown
   signal. `printf '...' | pi --mode rpc` therefore exits before the model has
   even answered. The client has to hold stdin open for the whole session.

2. **Do not re-register the `bash` tool.** A pi extension can create its own
   tool definition, but registering it under the name `bash` *replaces* the
   built-in and the agent ends up unable to execute anything. The working
   approach is to hook `pi.on("tool_call")` and **mutate `event.input.command`
   in place** — pi then executes the mutated string.

3. **The tool-call event shape varies.** `tool_execution_end` may carry a bare
   string, a dict whose `structuredContent` is a dict, or a dict whose
   `structuredContent` is a string. The client has to handle all three.

4. **The model id does not have to match the server.** Any string works as long
   as the endpoint is the only model it serves.

### Reasoning effort

For an endpoint whose chat template supports it, set `reasoning_effort` in
`[model]` and override it in `[models.<task>]`. A task without an override
inherits the global effort. A task table with only `reasoning_effort` uses the
model and endpoint from `[model]`. Leaving both unset lets the server choose its
default (0.9 for Inkling-2-Mini).

Sadoc writes the configured value to `compat.chatTemplateKwargs` in the
session's isolated `models.json`, with `thinkingFormat = "chat-template"`.
Pi's OpenAI completions provider sends it as
`chat_template_kwargs.reasoning_effort`. This requires a pi version that
supports chat-template compatibility (verified with 1.6.0).
Setting an effort enables pi's reasoning support for that session so the
provider applies the chat-template options.
The update pipeline starts a fresh session when the next phase needs a different
effort and keeps earlier turns in the bounded local transcript. It reuses the
session when the effort is the same. The run log records the selected effort
with its repository and task.
The digest lists the distinct task and effort combinations from the last 24 hours.

Run `pytest tests/test_piworker.py -k sends_configured_reasoning_effort` with a
compatible pi on `PATH` to verify the HTTP payload. The test runs a loopback
catcher that replies with SSE, so it needs no model server or GitHub access.

---

## 3. The sandbox

`extensions/sandbox.ts` is a pi extension that wraps every shell command in
`bubblewrap`. The argument order is load-bearing, and getting it wrong fails
*silently* rather than loudly:

```
--ro-bind / /            the filesystem, read-only
--dev /dev               must come AFTER --ro-bind, or /dev/null is read-only
--proc /proc
--tmpfs /tmp             replaces /tmp entirely
--dir <scratch>          the writable HOME
--bind <workspace>       must come AFTER --tmpfs /tmp, or the repo vanishes
--chdir <workspace>      otherwise bubblewrap falls back to $HOME
--unshare-net            no network
```

Two more traps:

- `/bin/sh` is bash in POSIX mode on some systems, where sourcing a missing file
  **aborts the whole script**. Use `bash -c` and guard every `source`.
- The script passed to `sh -c` must be quoted. Unquoted, the *outer* shell splits
  it on `;` and `||` and runs parts of the command **outside** the sandbox.

### Test environments belong in containers

A build recipe usually needs a database, a browser, a message broker. Installing
those onto the machine is slow, needs root, and leaves the machine dirty - and
the next run has to do it all again. So the agent is told to build a container
image for anything that needs a service, and to run the checks inside it.

The runtime is **rootless** (`podman`), and the Docker socket is never used:
the socket is `root:docker`, so reaching the daemon is reaching root. The
container rules live in `sadoc/policy.py` and are handed to the extension in
the environment, so there is one list of them rather than one in Python and one
in TypeScript. A container may not:

- run privileged, or with extra capabilities;
- join the host network, pid, ipc, uts or user namespace;
- use an unconfined seccomp profile, or a host device;
- mount the runtime socket, or any host directory outside the workspace.

The runtime is allowed in *both* the `tool_call` path and the `user_bash` path.
That matters: if the model could not run the runtime while it was working out
how the project builds, it could never discover a containerised recipe in the
first place.

### The runtime runs outside bubblewrap

bubblewrap empties the capability bounding set. `newuidmap` carries its
capability as a file capability, and a file capability is masked by the
bounding set, so inside the sandbox it cannot work:

```
newuidmap: Could not set caps
Error: cannot set up namespace using "/usr/bin/newuidmap": exit status 1
```

Without it, podman falls back to a single id mapping, where every uid in the
image except one is unmapped. An image that runs as its own user - a database,
nearly all of them - cannot start.

So the runtime runs **outside** the sandbox. The sandbox sees a shim in place
of the runtime; the shim hands the request over a unix socket to a helper in
the pi process, and the helper applies the same policy before running
anything. The rest of the recipe stays inside bubblewrap, so the write
protection is unchanged: only the runtime itself is outside it.

The helper is the pi process, so it never holds a credential the model could
reach, and it runs the runtime with the user's own environment and a normal
user namespace.

Images and containers live under the persistent tool cache, so the image is
built once and reused.

Shell commands also redirect `XDG_DATA_HOME`, `PNPM_HOME`, pnpm's store directory,
and `COREPACK_HOME` into the persistent tool cache after loading profiles.
Changing `HOME` alone is insufficient: inherited package-manager paths can still
point at the read-only host home. Installs must populate writable cached storage
and reuse it across commands without granting write access to the user's store.

---

## 4. Detection

Version numbers come from the registry; semver arithmetic is done in code. The
model is never asked what the latest version of something is.

The subtle part is that a **manifest states a constraint** and a **lockfile states
what is installed**, and those are different things:

| Ecosystem | Manifest | Meaning |
|---|---|---|
| Cargo | `bytes = "1.0"` | `>=1.0, <2.0` — already permits `1.12.1` |
| npm | `"react": "^18.3.1"` | `>=18.3.1, <19` |
| npm | `"react": "18.3.1"` | exactly `18.3.1` |
| Go | `require x v1.2.3` | exactly `v1.2.3` |
| Python | `flask>=2.0` | `>=2.0` |

So the detection reads lockfiles and separates two cases:

- the constraint already permits the newest release → **lockfile refresh only**;
- the constraint excludes it → **the manifest has to change**.

Without this the tool rewrites manifests that did not need it, which is both noise
and a (small) risk.

Other details:

- a minor bump on a `0.x` version is breaking (Cargo and npm convention), so it
  is tier B, not tier A;
- a package can appear several times in `package-lock.json`; the hoisted (shallowest)
  entry is the one that counts;
- a lockfile-only update in a project that has no lockfile is a no-op, because the
  package manager would already resolve to the newest compatible version.

---

## 5. Grouping updates into pull requests

Splitting purely by tier produces branches that conflict: a major bump and a
patch bump to the same `package.json` cannot live in two pull requests.

Updates are therefore clustered by **the files they would touch** (the manifest
plus the lockfile its ecosystem implies), using union-find. A cluster becomes one
pull request, and its tier is the highest tier among its members. That keeps the
tiering meaningful — a pull request with a breaking change is never auto-merged —
without producing conflicting branches.

---

## 6. The green loop

```
assess breaking updates → bump → verify locally → (fail) migrate → verify → push → watch CI
                                                   → (fail) fixci → watch CI
                                                   → green → maybe auto-merge
```

Running the test suite **locally** first is what makes this affordable: it is a
fast loop that does not consume CI minutes, and it gives the model a precise error
instead of a CI log.

Before editing a breaking update, the same sandboxed session inspects official
changelogs and migration guides for the exact current-to-target range, including
intermediate breaking releases, then traces affected usages in the repository.
This also applies to breaking 0.x updates and major updates in security groups.
Ordinary patch/minor updates skip the assessment. It is read-only; version choices,
credentials, and auto-merge policy remain with the orchestrator.
During assessment the extension exposes only reading/search and sandboxed shell
tools, mounts the checkout (including `.git`) read-only, and refuses container
helper requests. Shell commands may use temporary scratch space for evidence.
The next bump turn restores normal editing access. A post-assessment HEAD and
dirty-file check still fails closed, recording the changed paths and commits
locally if the invariant is violated.

When `sandbox.allow_network` permits it, the orchestrator fetches public GitHub
Action release notes and supplies them as untrusted evidence for the assessment.
The shell policy scans command text for runtime names, so a GitHub URL containing
`docker/` can trigger the same restriction as a Docker command. Fetching notes
from GitHub's API keeps that restriction in effect and requires no credential.

The PR includes a separate **Major-version impact (before changes)** section with
a concise critical summary and, when detailed per-package notes are present, a
folded `<details>` block containing source links, affected files/symbols, and
migration notes. This is retained even when tests pass. Subsequent migration
fixes are described separately in the work summary. Missing sources or
unusable/unsafe public findings produce an explicit assessment-unavailable
notice. Session errors, including an empty response, stop the attempt before
editing. Raw findings remain in local PR details and logs. Internal environment
or local-testing gaps (such as offline/network limits, CI-only checks, or local
misconfigurations) are kept out of the public PR and sent to the repository
owner in the notification email instead.

When CI still fails, the failed step logs are fetched with `gh run view
--log-failed` and handed to the model, which can see the real compiler output.
The same session is reused, so the model already knows what it changed.

Branch names are deterministic — `deps/<package>-<version>` — so the same
update always proposes the same branch. That keeps reruns from stacking
duplicate branches, but it also means the remote may already hold a branch of
that name: an earlier run that pushed and then died before opening the pull
request, or a pull request that was closed unmerged. Before any work is done
the runner skips a repo that already has an open dependency pull request, and
just before the push it checks the exact branch again. If a push is still
rejected as a non-fast-forward and no pull request refers to the branch, the
runner preserves the leftover branch and pushes the update as `<branch>-2`,
the next free name. App mode records the bot as author and committer on new
commits. Branch ownership checks continue to rely on the pull request and
remote history.

---

## 7. Privacy

Every pull request gets a fixed “Opened by Sadoc.” signature at publication.
Dependency update pull requests also contain:

- a table of the updated packages;
- an optional short note explaining what had to change in the project's own code;
- for breaking updates, a sanitized changelog-based impact assessment;
- a small `<sub>ref 8f2a1c3d</sub>` reference id.

The local SQLite database stores the model, transcript, local verification
output, and tier under that reference ID.

Two layers keep it that way:

1. a dedicated prompt that asks for a reviewer-facing note and explicitly
   forbids mentioning any tool, model or automation;
2. a scrubber that removes such mentions from the prose, and a diff scanner that
   finds them in files the model edited. Comment lines are removed automatically;
   anything in real code blocks the pull request and asks for a human.

The scrubber never damages technical punctuation — `vi.fn()` has to survive it.

### Rendering model text

The status UI shows the stored agent notes and recipe notes as Markdown, because
that is how the model writes them. The renderer, `sadoc/web/markdown.js`, is
written by hand. A library would need a CDN, which the UI's
`script-src 'self'` policy rules out, or a vendored runtime dependency, which
the project does not take. The text comes from the model, so it is untrusted:
the renderer escapes all of it first and only emits its own small set of tags.
Raw HTML stays visible as text, links must be `http(s)` or `mailto`, and images
become links, so showing a note never fetches anything. Emails use the same
approach in Python (`email_template._markdown`).

### Live Wire agent streaming

When a job runs under `sadoc serve`, `PiSession` forwards parsed JSONL RPC
events (`message_update` thinking/text deltas, `tool_execution_*`, compaction,
retry, and lifecycle events) plus synthetic prompt stage markers through
`Worker.pi_event_handler` to `ui.ActivityHub`. Only sanitized display fields
(model name, repo, stage, token usage, concise tool summaries, and bounded text
or output tails) are recorded; `api_key`, `base_url`, and full prompt payloads
never enter the stream.

`LivePiTracker` (`sadoc/live_pi.py`) maintains the active in-memory item ring
(`PI_MAX_ITEMS`, `PI_MAX_TEXT_CHARS`, `PI_MAX_OUTPUT_CHARS`) with monotonic
sequence numbers, while `ActivityHub` (`sadoc/ui.py`) coalesces rapid token
deltas (flushing roughly every 80 ms or at 512 chars) to avoid flooding SSE
clients. New or lagged clients recover full current state from `/api/live` (and
the initial `event: pi` snapshot on `/api/stream`), and the browser UI renders
all live text/tool content HTML-escaped in `Split`, `Pi`, or `Logs` mode with a
persisted reasoning toggle.

To preserve Live Wire state across `sadoc serve` restarts and keep completed
attempts inspectable, `ActivityHub` checkpoints a sanitized, byte-bounded
(`PI_PERSIST_MAX_BYTES`) stream tail into SQLite (`pi_streams`, pruned to
`PI_STREAM_MAX_ROWS` rows and linked to `attempts.id` when inside a pipeline
attempt). Token and tool-output deltas coalesce onto a background checkpoint
timer rather than writing synchronously on every delta, while `sadoc_prompt_end`,
`job_finished`, and `ActivityHub.close()` flush synchronously. Both serialization
and deserialization pass strings through `sanitize.redact_secrets` and field
allowlists so credentials, `api_key`, `base_url`, and full prompt payloads are
never persisted or served. On `sadoc serve` startup, `State.recover_interrupted_pi_streams`
marks any leftover `active=1` stream as `interrupted`, `ActivityHub` hydrates
`/api/live` with the latest stream (tagging responses with an `instance_id` so
reconnecting browsers adopt post-restart snapshots even when `seq` resets), and
operators can inspect saved reasoning and tool timelines per attempt via
`/api/attempts/<id>/pi` (and `/api/live/history`).

---

## 8. Notifications

GitHub does not email you about activity on your own pull requests, so the bot
does it instead. Two backends:

- **Resend** over HTTP — the API is one POST, no dependencies;
- **SMTP** directly, via `smtplib` — no local mail server required, just an
  account and an app password.

Secrets live in an environment variable referenced by name in the config, never
in the config itself. The systemd unit loads them with `EnvironmentFile=`, and the
sandbox scrubs them from the model's environment.

Every alert has a dedupe key, so a reminder is sent at most once a day per pull
request rather than on every run.

Emails that require human review, action, or carry extra internal notes kept out
of the public PR are marked with `[Attention]` in the subject line (and an
`X-Sadoc-Attention: true` header), while purely informative emails (routine
auto-merging PRs, completed merges, handled reviews, clean nightly reports) use
the plain `[Sadoc]` prefix.

---

## 9. GitHub API traps

- **`gh api` silently converts GET to POST** as soon as a field is added. Every
  paginated read has to pass `--method GET` explicitly, or it becomes a POST and
  returns a confusing 422.
- **`--raw-field` sends strings.** GraphQL rejects `"1"` for an `Int` variable,
  so numbers must use `--field`, which types the value.
- **Query parameters must not be duplicated.** An endpoint that already carries
  `?per_page=100` should not be given `per_page` again.

---

## 10. Advisory lookups

The advisory database is queried per package with `affects=`. Indexing a page of
the advisory list is not enough: the list is newest-first, so the roughly 1000
most recent advisories cover recent packages and miss old ones entirely.

The vulnerable version range uses a comparison-list form (`>= 1.0, <= 1.9`), so
the matcher evaluates every comparison rather than only the first.

---

## 11. Project discovery and recipe replay

By default, initial discovery has a two-hour deadline (each repair turn half
of it) and a ten-minute inactivity limit, matching the migration budgets: heavy recipes
install toolchains, build, seed databases and run browser suites, and a hard
kill has landed on fully productive work minutes before the final reply. The
inactivity limit bounds a wedged session without punishing quiet-but-progressing
builds. Discovery retains 15-minute shell limits and at most two
executions of an identical failing shell command. RPC recipe replay retains its
30-minute deadline. GNU `timeout` bounds sandbox execution and the external
container helper, so a hung child cannot keep a command waiting indefinitely.
Each session has its own helper socket and an orchestrator-owned container label.
On close, even after forced pi termination, the orchestrator removes only that
session's labeled containers and anonymous volumes. Image downloads remain cached;
test databases must use fresh disposable state and the project's service versions.
`repo_setup.diagnostics` retains bounded tool timings/output and active commands
on success or failure, locally only. It is separate from user-facing recipe notes.

The optional global `[timeouts]` table overrides the budgets for individual
pi prompts. `prompt_wall_clock` covers the entire turn, including model output
and tool execution. `prompt_inactivity` counts from the last progress event,
such as a text delta, tool update, or compaction event. PR notes use the
separate `note_generation` wall-clock budget and honor an explicit
`prompt_inactivity` too. Each key takes a positive integer in seconds, and
the effective inactivity value must be lower than the effective prompt
wall-clock value. The base values are 1800 seconds for wall clock and 600 for
inactivity. Omitted keys keep each stage's existing limits, including the
900-second note budget and prompts that previously had only a wall-clock limit.

An explicit inactivity override also raises pi's HTTP header and body idle
timeout to at least that many seconds. The provider's millisecond timer limits
`prompt_inactivity` to 2147483 seconds. The preflight `/models` request has its
own 10-second timeout. Sandbox commands and RPC recipe replay have their own
limits. The nightly deadline controls when `run` stops starting repositories,
independently of the per-turn deadlines. The startup log shows the global
values and the local time of the supplied deadline.

`Worker.ensure_build_setup` runs before the dependency-editing session. Pi reads
`prompts/prepare.md`, explores the checkout, and reports setup and verification
commands plus unmet prerequisites and checks requiring CI. This is discovery of
the project's existing process, not permission to pick dependency versions,
repair source, skip failing local tests, or run production operations.

SETUP and VERIFY are shell programs, not prose: their newlines, indentation and
continuations are preserved. Optional fenced bash blocks protect heredocs whose
contents resemble report headers; use a longer fence when the content includes
backticks. Prose fields continue to fold continuation lines into spaces.

Cleanup must precede the final structured reply. A settled nonempty reply with
missing/invalid fields gets one formatting-only recovery, shared across initial
discovery and recipe repair, with a default ten-minute absolute and five-minute
inactivity limit: re-emitting a complete recipe can take minutes on a local
model, and a timeout here discards an otherwise finished discovery. The sandbox extension
removes active tools for this turn and rejects residual calls, so formatting cannot
restart exploration or cleanup. The next ordinary prompt restores the prior tool
set. Only the recovered settled reply is parsed; earlier assistant messages never
substitute for a final report. Another malformed reply, provider error, or timeout
remains a failure. A recovered ready report still requires clean replay.

Playwright checks invoke `node "$SADOC_PLAYWRIGHT_RUNNER"` from the tested
package after a locked dependency install. The runner resolves the installed
version on every replay, rejects conflicting versions, and uses the matching
official Ubuntu image with its bundled browsers. Each requested `--browser`
engine must launch, render and close a page before the suite starts. The
default covers all three engines. Chromium preflight enables its sandbox.
`--postgres-env NAME` probes the test URL with the installed `pg` or `postgres`
client using an authenticated query. Test failures propagate to the recipe.

The host accepts a typed browser request. It chooses the rootless user, resource
names, mount, working directory and Podman options. The registered checkout is
read-only and gets copied to a writable container directory. The relative test
package path is taken from the validated request cwd. Recipes stage any needed
project-pinned executables or package-manager files inside that checkout.
No host cache or credentials are mounted. The default browser network is
isolated. With `--database NAME`, the browser joins the session-owned PostgreSQL
container's user and network namespaces as the unprivileged user. This provides
localhost:5432 in each job without reserving a fixed host port. Shell tests can
use the host transport's `podman port` relay instead. The service operations
accept PostgreSQL 16 and 17 Alpine; each database has a fresh writable layer.

The earlier validated visual build still resolves its base with `--image-only`
and verifies its constrained Containerfile through a separate host operation.
Fixed versioned Playwright image references are rejected in discovery reports
and cannot be replayed from the cache. Other arbitrary image builds and runtime
security profiles remain unsupported. A project test specifically exercising
such a container-engine integration can be delegated to its equivalent mandatory
CI job while its other browser and database checks run locally.

The recipe is evidence only after independent replay. Discovery saves the
original commit, resets to it, removes ignored artifacts and nested fixture
clones, and deinitializes submodules before executing the commands. Final cleanup
restores that same commit again. `Git.clean(include_ignored=True)` is deliberately
destructive and must only be used on the orchestrator's disposable clone. Normal
cleanup retains its less aggressive behavior. Errors during final cleanup are
recorded alongside the primary error, and prevent a successful recipe from being
used; they must not erase the agent's actual failure or bypass SQLite recording.

Before replay, the combined script is checked with `bash -n` inside the sandbox.
Syntax diagnostics, including unterminated-heredoc warnings that Bash reports
with a zero exit code, prevent execution. This does not detect semantic errors
such as invalid export arguments or wrong script names; real replay still decides
whether the recipe works. A successful clean replay is followed by a second
replay in a fresh shell on the same checkout, with the first run’s artifacts
still present. This exercises verification retries after migration.

A failed syntax check or replay gets at most two repairs in the discovery session,
with the exact failed commands and diagnostic output. Reset to the original tree
before requesting repair and again before validating its complete replacement
report. The repair must not change source or weaken checks. A first discovery
that reports a Playwright screenshot mismatch as blocked gets one recovery
attempt when Podman is enabled. The recovery uses the matching Ubuntu image and
the project's runtime setup, then goes through clean and repeat replay before
Sadoc can cache it. A structured `tool_mismatch` report gets one retry within
the discovery budget to reproduce the tool version and invocation from the
project's pin. If the mismatch remains or the tool cannot run, discovery returns
`blocked`. A `fixture_missing` report gets one retry on the clean checkout to
find a tracked input or generate a valid fixture in SETUP. A smoke check's input
must be readable before launch, including when a separate import error would
otherwise mask a missing file. Other explicitly blocked or baseline-failed
reports stop discovery.
`verify_output` retains all attempts,
including the first failure if repair produces an invalid report or an agent error.
Only successful replay and cleanup make the replacement eligible for caching.

SETUP and VERIFY run in one bash shell so exports and directory changes carry
through. Failures in setup must stop verification, including failed `&&` lists
that `bash -e` alone does not catch. Both model tool calls and orchestrator RPC
`bash` commands use bubblewrap, through `tool_call` and `user_bash` respectively.
Never restore the old unsandboxed subprocess fallback. RPC cancellation, absent
exit codes, and rejected commands are failures, regardless of partial output.

`PiSession.prompt` accepts only a settled, nonempty final assistant message with
stop reason `stop`. Earlier tool-call text and failed retries cannot substitute
for that report. Pi may recover internally from a provider error, so wait for the
settled final result rather than rejecting the first failed attempt. Truncation,
empty replies and timeouts must remain actionable errors, not `VERIFY: NONE`.

`repo_setup` stores recipes under `owner/repository`. `buildcache.py` computes a
`recipe-v5` fingerprint from committed input paths, file modes and content, plus
the sandbox network policy. It always includes conventional manifests,
lockfiles, toolchain/hidden configuration, CI, README/contributor documentation,
shell scripts, and scripts/tools/config directories. Enumerating the current tree
also detects new matching files, deletions, renames and changed submodule pointers.
Tracked symlink targets are resolved through Git, never through the host filesystem.

The fingerprint answers one question: *could the build recipe have changed?* A
dependency **version** does not change how a project is built - it changes what
is installed - so the versions are masked out before hashing. A lockfile records
what was resolved, not how to build, so its content is masked out entirely and
only its presence counts. Without this, every pull request Sadoc opens would
invalidate the recipe it had just proved, and the next night would have to work
out how to build the project from scratch: 52 minutes for `website-creator`, and
nothing else that night.

What still invalidates a recipe: a new or removed dependency, a changed script,
a changed toolchain pin (`engines`, the Go directive, a workflow's
`node-version`), a changed CI workflow, a new or removed lockfile, and any
change to the files the agent declared in `INPUTS`.

Masking is never silent. The recipe is always replayed on the real tree before
a pull request is opened, so a recipe that has gone stale fails loudly. A
cached recipe that fails is marked `stale` and thrown away, so a repository
cannot fail the same way for ever.

The discovery report's `INPUTS` field supplements these defaults with a JSON array
of literal relative files/directories for custom scripts and their helpers. The
normalized list is stored as `build_inputs`. `[]` requests just the defaults;
`["."]` explicitly watches everything. A missing declaration (empty database field)
follows the whole tree conservatively. Invalid declarations fail discovery; corrupt
stored declarations trigger rediscovery. Application-source/test changes that do
not touch a recipe input reuse the recipe, while actual checks still run on the
updated checkout. This is a recipe cache, not a cache of passing test results.

Increment the recipe version when changing the contract in a way that invalidates
previous validation. Schema additions belong in `State.MIGRATIONS` so existing
installations retain their history. Old fingerprints and short-name entries are
rediscovered once; short names do not establish ownership. Runtime tool binaries
and production services are not fingerprinted: every update still executes the
recipe, and environment failures remain failures rather than cached success.

Failures are persisted for diagnosis and memoized for the worker's current run,
so multiple update groups do not repeatedly rediscover the same failure. A new
worker retries failures even with the same tree. Successful cached recipes are
used across runs. During dependency editing, verification deliberately uses the
recipe established on the default branch; it must not rediscover a weaker recipe
from the edited branch just because its tree changed.

When discovery reports `baseline_failed`, it supplies each required local
check's exact command, tool version probe, observed version, exit code and
diagnostic. Sadoc compares that inventory to VERIFY and replays each check
after the same setup. Missing checks, different errors and toolchain mismatches
block repair. Two complete passing replays establish a ready recipe. A matching
failure qualifies for reproduction on the default branch before a minimal
project fix. The local setup record retains this evidence for the operator.
Sadoc replays the same setup, build, and test commands on the clean repair
commit. A passing repair gets a separate pull request for human review and
blocks new dependency updates until it is resolved. Sadoc keeps the failed
default-branch recipe out of the verified recipe cache. If reproduction or
repair verification fails, the operator receives a failure alert.

For Node's missing package subpath export error, Sadoc can repair a direct
dependency in a root npm lockfile (version 2 or 3). The orchestrator checks that
the failing package matches the locked version, then selects the highest newer,
stable registry release within the existing caret or tilde range that declares
the exact export for the failing loader. npm resolves that version in the
sandbox. Sadoc checks its integrity against the registry, restores the manifest
and original lockfile constraints, and checks that the other direct dependency
resolutions stayed fixed. The same recipe must pass from the repaired lockfile
before Sadoc can publish the repair. Sadoc checks the manifest and lockfile
after each replay and discards generated build artifacts before publishing.

For an incompatible CI tool, discovery first reproduces the action's pinned
version and invocation. It can identify a failing action with `CI_ACTION` when
that tool itself cannot process a current input. The recipe follows the action
pin in the checked-out workflow, so it can replay on both the base and the
repair. Sadoc validates the reported pin against a tracked workflow and selects
the newer stable release from the registry. The repair uses that exact release
and keeps the original build and check coverage.
If Sadoc cannot select an upgrade, it tries the standard repair with the
existing dependency versions.

Explicit `verify` overrides bypass discovery but still run in the sandbox.
Owner-qualified config keys win over legacy short-name keys. Automatic discovery
and its diagnostics remain local; a recipe's CI-only coverage is not a claim that
those checks passed.

Version 4 invalidates recipes validated before lossless shell parsing and syntax
checks: the previous parser could flatten commands or swallow verification into
a heredoc and incorrectly cache success. Those recipes must be rediscovered once.

Regression coverage lives in `tests/test_build_setup.py`, with real temporary Git
repositories and SQLite but a substituted pi process. `tests/test_piworker.py`
exercises RPC events and, when pi/bwrap are installed, the actual RPC shell sandbox
without a model call. The normal GitHub test matrix does not install pi, so that
smoke test is skipped there. An actual model-driven discovery on a disposable
fixture is an additional manual integration check, not a deterministic unit test.

### Migration time budgets and failure evidence

A migration has a two-hour absolute limit and a ten-minute inactivity limit.
Nonempty model deltas, tool execution events, and compaction boundaries refresh
the inactivity clock; unrelated events and empty deltas do not. Streaming cannot
extend the absolute limit, and partial answers never count as completed turns.
Other prompts retain their existing absolute budgets.

Before migration, the failed verification output is stored locally. On pipeline
session failure, bounded tool history and the last prompt's text/thinking tails,
elapsed time and inactivity are saved in SQLite events before closing pi.
These diagnostics are internal evidence, never pull-request content.

### Nightly monitoring and conflicting pull requests

The nightly runner monitors existing PRs before scanning and creating updates.
It parses HHMM as two hour digits and two minute digits, including overnight
windows. Monitoring visits never-checked PRs first, then those least recently
checked, so a long repair cannot indefinitely starve the same tail of the queue.
Each monitoring outcome is recorded in the local event log.

The dashboard has its own read-only GitHub status check. Its latest observation
lives in `prs.github_state`. Dashboard queries use the `dashboard_prs` view,
which falls back to `prs.state` until an observation is available. The monitor
uses `prs.state` to decide which PRs still need processing. This lets the UI
show a merge immediately while leaving the merge notification and release check
for the worker. Writing a lifecycle state from the worker clears the observation.

Conflicting PRs are repaired before interpreting checks from their old head.
The orchestrator merges the actual base branch into the PR without rewriting
history, recovering shallow ancestry first when necessary. Only conflicted files
are handed to the model, with the original persisted update targets. Missing
targets or an ambiguous version conflict require human review; the model cannot
choose replacement versions.

The orchestrator rejects edits outside the conflict set, leftover markers and
tooling leaks, then runs the validated local recipe. Only a verified tree can be
committed and pushed normally. A dry run or failed attempt resets the disposable
clone to its original PR head. Conflict attempts have a separate bounded counter
from CI repairs; successful conflict repair resets it and awaits CI on the new
commit. Conflicts are handled even if the old head's checks are green or absent.

## 12. Disposable checkout ownership

Every pipeline path that creates a clone holds `Worker.prepare_clone` as a
context manager until all sessions have closed and all Git/GitHub operations
have finished: discovery, updates, doctor, conflict repair and PR monitoring.
Discovery with an explicit `git` borrows its caller's checkout. Removal deletes
the entire clone, including ignored build/install artifacts, and also runs when
cloning fails partway through. A cleanup error is surfaced; if work already
failed, its exception is preserved with the cleanup failure attached and logged.

New clones live only under the reserved `workdir/.sadoc-checkouts/` directory.
An advisory lock on `workdir/.sadoc-work.lock` covers recovery and each checkout's
whole lifetime. It is nonblocking: overlapping jobs get an explicit busy error.
The lock file remains to avoid an inode replacement race. All managed leftovers,
including partial clones without Git metadata, are reclaimed under that lock
before another sequential checkout or before the parallel pool starts. CLI
`run`, `monitor` and `doctor` also recover before
scoping or checking models, so recovery does not depend on revisiting a repository.
A SIGKILL or power loss cannot run `finally`; the next invocation does recovery.

Legacy flat `owner__repo` directories are deleted only when an ordinary, unlinked
`.git/config` records the exact HTTPS GitHub origin Sadoc would have cloned for
that name. Unknown directories, symlinks and `.git` files belonging to worktrees
are not evidence of legacy ownership. Managed child symlinks are unlinked without
following them, and a symlink at the managed root is rejected.

Package caches, installed toolchains and container images remain persistent.
Logs, reports and the SQLite history also have independent lifetimes. Checkout
cleanup provides no global cache eviction or disk quota. Sandbox scratch files
already live on per-command tmpfs; they need no host-directory sweep.

## Parallel dependency updates

With `[run] workers` above one, the dispatcher starts the first eligible group
in priority order whenever a worker becomes available. It holds the workdir lock
until all workers finish and keeps a repository reserved through checkout
cleanup. A busy repository's subsequent groups stay queued. The deadline stops
new assignments, and active workers finish their current groups. The scheduler
keeps queue priority among eligible groups. Worker assignment depends on which
slot becomes free, while `run --json` presents completed results in queue order.

The dispatcher reserves one PR slot per active group under a semaphore. An
attempted GitHub PR submission consumes the slot even if the response is lost.
Groups that finish before submitting a PR return their reservation. Each job
opens its own SQLite connection, using `BEGIN IMMEDIATE` with a 30-second busy
timeout for writes. The coordinator initializes the database before dispatch.
Failures are recorded in the same attempts table that feeds the nightly digest.
Any database change added to the worker path must go through `State.tx()`
to acquire the SQLite writer lock before the transaction touches any data.

Each worker writes pi's model and settings files to its own agent directory
using the model configured for the current task. Podman cleanup filters by the
full session label, which includes the random session ID and the worker suffix.

## Coordinated toolchain proposals

Toolchain scans recognize exact numeric pins in package-manager fields, version
files, CI inputs and simple matrices, official images, tool version managers,
wrapper URLs, and supported bootstrap commands. They preserve the precision
of each pin. For example, a Node guard pinned to major 22 does not need an edit
for a new 22.x patch. An image keeps its variant, and the new tag must exist.

Sadoc updates the installation's matched pins and refreshes its lockfiles
together. It keeps compatibility requirements and older test lanes in place.
A toolchain proposal requires human review even when dependency patch updates
are set to auto-merge. An overlapping open PR reserves its claimed files and
lockfiles until it merges or closes.

A repository can document its release policy, custom literal pins, and tools
that must move together in a tracked `.sadoc-toolchains.toml` file:

```toml
[release-line]
node = "24"

[[pin]]
path = "deploy/bootstrap.cfg"
tool = "yarn"
scope = "."
pattern = '^YARN_RELEASE=(?P<version>[0-9.]+)$'

[[coordinate]]
scope = "."
tools = ["node", "yarn"]
```

The custom pattern must identify one version occurrence. The scope is the
repository-relative directory that owns the installation. Custom mappings can
also mark pins with `role = "compatibility"` or `role = "floating"`. By
default Sadoc follows supported LTS where the publisher distinguishes it and
stable releases elsewhere. A `release-line` restricts target selection to the
listed major or minor line.

Unresolved expressions, ambiguous scopes, integrity-pinned package managers,
and digest-only images can block a proposal. Where possible, declare the
literal version source so Sadoc can resolve and review the full set. The scan
logs the blocker instead of proposing a partial upgrade.

## Continuous scheduling

The service owns one worker and takes an exclusive lock beside the state database
before recovering interrupted claims. Scope refresh supplies an authoritative list
to the queue. Complete the listing before reconciliation: a truncated snapshot
would cancel work for omitted repositories. Scope metadata is written in one
transaction after the network requests finish.

The planner chooses the next scan time within configured bounds. GitHub's
repository-wide push time includes Sadoc's own work. For a repository with
recorded PRs or a configured GitHub App, each scan checks the latest 100
repository events. It skips the App's activity, GitHub's temporary merge queue
refs and the exact PR branches recorded for that repository, including custom
runs. Indexed lookups check each candidate branch or PR number without loading
the repository's full PR history. For merges onto the base
branch it matches the resulting commit against up to 100 recently updated
closed PRs. If the lookup fails or cannot establish an external push, the
planner receives an unknown push age. The 15-minute scope refresh keeps using
GitHub's original timestamp, so filtering cannot remove PR monitoring jobs.

Queue admission uses the configured window, available PR budget, measured cost
and time since a repository last received a turn. Queued groups keep file footprints and toolchain
identities. At execution the worker rebuilds the group against the current branch.
A changed footprint triggers atomic replacement of pending groups while preserving
the next scan deadline. Overlap with an existing PR defers the update.

Keep claim release, completion and retry paths together when adding a job type.
Job-local build discovery state is reset between jobs. The advisory cache spans
jobs for its 24-hour TTL, and a failed lookup can be retried on the next job.

### Instance run definitions and scheduling

The Runs page writes through `RunEditor` in `sadoc/ui_config.py`. Both
schedulers resolve the effective settings through `RunCatalog` in
`sadoc/run_catalog.py`. An all-repositories rule stores exceptions, so a newly
discovered in-scope repository is included automatically. A selected-repositories
rule stores inclusions. The instance enabled flag gates either rule. Saving the
template, flag and repository selection uses one SQLite transaction and preserves
repository-specific prompt, verification and sandbox overrides.

The Configuration and Runs editors post messages to their respective
`/conversation` endpoints. Sadoc validates the input, records the turn in
SQLite, and processes it independently of the HTTP connection. Reopening the
editor loads the most recent 25 turns. Earlier messages and proposals remain
available in pages until the operator clears the conversation. While a turn is
pending, the editor polls for its result. Each new-run editor allocates a run ID
and keeps it across reloads. The first save uses that ID, so a pending reply
stays with its run. Each repository override has its own conversation.

The configuration editor stages the latest TOML proposal when the current
draft still matches the text sent to the agent. Change ranges use zero-based
line numbers in the proposed text. An empty range marks a deletion. **Save**
checks the disk revision and writes the file. **Restart Sadoc** sends that
revision and the running instance ID to `POST /api/config/restart`.

The restart handler validates the saved file under the same lock as **Save**
and blocks further dashboard writes to that file while the restart is pending.
It sends HTTP 202 before waking the service loop. A running job finishes, and
the loop checks for shutdown before claiming another job. After cleanup the
CLI starts again with its original arguments, or exits cleanly for a supervisor
configured as described in [the Nori deployment guide](nori.md#enable-configuration-editing).
If the restart response is lost, the dashboard reads the instance ID and
pending flag again. A new restart request requires another button click.

The run prompt agent uses an isolated, tool-free `PiSession` with the base
model, a scrubbed environment and an empty workspace. The operator chooses
**Apply to editor** to use a proposal and **Save** to commit it. The synchronous
`/api/runs/chat` and single-turn `/api/runs/draft` endpoints remain available.

`RunCatalog.list(repo)` supplies the dashboard with the latest result.
`RunCatalog.for_cycle(repo, cycle)` checks the specific work window when building
the queue and again at dispatch. A cycle uses the opening date of its window,
which can differ from today's date after midnight. An atomic claim in
`sadoc/custom_runs.py` prevents concurrent schedulers from executing the same
repository, run and cycle twice. A preview stores its claim and result separately, so a service restart skips a completed preview while a real run can still claim the same cycle.
