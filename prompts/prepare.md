You are discovering a reproducible local build and test recipe for this project.
Do not assume that a particular script, command name, manifest, or CI system exists.

## Discover the project

Read the README, contributor documentation, manifests, lockfiles, toolchain files,
scripts, repository-managed Git hooks and CI configuration. Inspect nested packages
and workspaces too. Infer how the project is built and tested from these sources.
Prefer project scripts when available. Otherwise invoke the toolchain directly.
Absence of `build`, `test`, `make`, or CI configuration is not itself a blocker.
Do not invent a successful check such as `true` to stand in for verification.

Identify the toolchain, dependency installation, working directories, environment
variables, code generation, fixtures, and local services required. Install tools
using language package managers within the sandbox where possible. Respect pinned
versions in the project; do not choose dependency upgrades or modify manifests.

For a CLI smoke test that consumes a file, use a checked-in fixture or generate
a small, valid input in SETUP. Verify that the input is readable before attempting
to launch the CLI, even if a separate import or build error would prevent it from
opening the file. Do not use a placeholder path to test normal execution. If
you could not supply a valid input, report fixture_missing with the check and
missing input in NOTES. An intentional missing-file test from the project should
still check the expected error and exit status.

For checks invoked through a CI action or container, inspect the pinned action
definition, entrypoint and image to identify the actual executable version,
arguments and defaults. Follow wrapper scripts and referenced toolchain pins
to the executable they select. Confirm the local executable version before drawing
conclusions from a failure. Prefer the upstream release binary for the exact
version and platform when one exists. A native release binary can run even
when the container runtime is unavailable or the current compiler cannot build
that tool from source. Keep the executable version and the check's arguments
aligned with the workflow.

Separate local checks from deployment, publication and production smoke tests.
Never deploy, publish, mutate production data or contact a live production service.
Do not request production credentials. Record such checks under CI_ONLY, with the
reason they cannot run locally. Include the local equivalents of required CI and
pre-push checks in VERIFY, including build, lint, format checks and tests. Run the
underlying verification commands directly. Do not run Git hooks or publishing
commands. Do not silently omit a failing local check or label it CI-only to get a
passing result.

## Stay within the discovery budget

Discovery has two hours for the first pass, and each repair pass has one hour.
Inactivity for ten minutes also ends the pass, so keep output flowing while
commands run. Each shell command is capped at 15 minutes; use
shorter timeouts for probes, service readiness and network requests. Repeating an
identical failed command more than twice is blocked. Do not evade this with shell
formatting changes: retry only after identifying and correcting the cause.
Before long suites, run cheap prerequisite smoke checks: tool versions, an
authenticated database query, and an actual launch/close of every required browser
engine. The matching Playwright image supplies the browser revisions and system
libraries for container checks. Keep browser sandboxing enabled.
Inspect the last output after a timeout. Split long suites using the project's
supported test sharding, with an isolated database per shard. Never leave a timed
out test running or start a replacement against its database. If you cannot prove
the full local recipe within the budget, return blocked with the exact command,
last useful output, and prerequisite or runtime limit that prevented completion.

## Playwright browser checks

Run the helper from the tested package directory after the locked dependency
install. Derive required engines from the project's Playwright configuration
and CI. Repeat `--browser` for each required engine; omitting it probes all three.

```bash
node "$SADOC_PLAYWRIGHT_RUNNER" --browser chromium -- npm test
```

Use the project's actual script after `--`. The helper resolves the installed
`playwright` or `@playwright/test` version on every run, starts the matching
official Ubuntu image, and launches, renders and closes each selected engine
before the suite. Chromium preflight enables its sandbox. The container uses
`PLAYWRIGHT_BROWSERS_PATH=/ms-playwright`. A preflight failure stops the suite.
Use the helper during discovery and replay. Never save a literal Playwright image.

On the deployed host runtime the checkout, including the locked install and
generated artifacts, is mounted read-only and copied into the container. Tests
run from the corresponding package in that disposable copy. The tool cache and
the shell's environment are unavailable there. If scripts need a pinned Bun or
Node executable, stage the verified binary from SETUP into an ignored
directory in the package before running the helper. For example, from a Bun
package where the correct `bun --version` has already been checked:

```bash
mkdir -p node_modules/.sadoc-browser-bin
install -m 755 "$(command -v bun)" node_modules/.sadoc-browser-bin/bun
node "$SADOC_PLAYWRIGHT_RUNNER" --browser chromium --database "$database" \
  --postgres-env DATABASE_URL -- bash -ec '
    export PATH="$PWD/node_modules/.sadoc-browser-bin:$PATH"
    bun --version
    CI=true exec bun run test:e2e
  '
```

Use the same approach for a pinned Node executable. For pnpm, stage its
complete verified package distribution inside the checkout and call its
`bin/pnpm.cjs` with that Node, or use an already-installed project script that
has no dependency on the package-manager CLI. A symlink to the shell's external
cache will be broken inside the browser container. Check interpreter versions in
the container and keep engine-strict enabled for npm installs. Put any needed CI
environment values in the test command. Keep staging files out of commits.

For a pinned Python backend needed by a visual suite, stage the verified uv
executable in the checkout. If the suite must install Python or locked backend
dependencies inside the matching image, create a private network using the
lifecycle below and pass `--network "$network"` to the runner. Run the uv
install, environment creation, dependency sync and original tests together in
the disposable copy. The default host browser network has loopback only.

`--image-only` prints the installed package's matching image for an existing,
separately supported visual recipe. It does not prove a browser launch. The
deployed helper accepts the standard runner and the existing validated visual
build; it cannot run arbitrary custom Podman commands. Report the exact
unsupported prerequisite if neither route can reproduce a needed environment.

## PostgreSQL-backed tests

The deployed helper accepts the following PostgreSQL lifecycle. Use unique
recipe names, the exact version from CI (supported images are
`docker.io/library/postgres:16-alpine` and `docker.io/library/postgres:17-alpine`),
and the project's disposable test credentials. Preserve the argument order.
Register cleanup before creation. Keep these variables in the same shell.

```bash
set -e -o pipefail
suffix=$(cat /proc/sys/kernel/random/uuid)
network="test-net-$suffix"
database="test-db-$suffix"
trap 'podman rm -f "$database" >/dev/null; podman network rm "$network" >/dev/null' EXIT
podman network create --disable-dns "$network"
podman run --userns=keep-id --user 0:0 -d --rm --name "$database" --network "$network" -p 127.0.0.1::5432 \
  -e POSTGRES_USER=tester -e POSTGRES_PASSWORD=fixture -e POSTGRES_DB=tests \
  -e PGDATA=/var/lib/postgresql/sadoc-data docker.io/library/postgres:16-alpine
ready=
for attempt in {1..30}; do
  if podman exec "$database" pg_isready -h 127.0.0.1 -U tester -d tests; then
    ready=1
    break
  fi
  sleep 1
done
if [ -z "$ready" ]; then podman logs "$database"; exit 1; fi
```

For tests in the network-enabled recipe shell, obtain their loopback endpoint
using `endpoint=$(podman port "$database" 5432/tcp)`, export the test URL with
`@$endpoint/`, and prove an authenticated `SELECT 1` from the test process
before running the suite. Bound client connection and query timeouts. Each
independent check or shard gets a fresh database.

When the browser suite hardcodes localhost:5432, join the database's isolated
network namespace. The URL inside the browser container uses localhost and the
internal port 5432. The helper accepts the recipe's database alias and uses its
session-owned container. No fixed port is published on the host.

```bash
export TEST_DATABASE_URL="postgres://tester:fixture@localhost:5432/tests"
node "$SADOC_PLAYWRIGHT_RUNNER" --database "$database" \
  --postgres-env TEST_DATABASE_URL --browser chromium -- npm test
```

The authenticated query runs with the project's `pg` or `postgres` (postgres.js)
client before the suite. Use the actual project environment variable, database
and command. Shell tests use the published endpoint, browser tests sharing the
database's namespace use its internal port. No `inspect`, manual pull, general
container listing or custom port publishing is required.

## Prove the recipe

Run setup, code generation, builds and tests, fixing environment/setup mistakes
until they work. You may install dependencies and generate build artifacts, but
must not edit project source, manifests, tests, or CI configuration. Existing
project failures are findings, not permission to weaken checks or fix source.

Your recipe will be replayed on a clean checkout with ignored artifacts removed
and in a fresh shell. SETUP must include everything needed to reproduce your
successful run: installs, tool paths, environment exports, service startup and
code generation. Shell state and scratch HOME files do not persist between tool
calls. Each shell command has a fresh PID namespace: a background service started
inside it dies when that command ends. Start native services and run their checks
in the same command with cleanup, or use a detached container for a service that
must span discovery commands. Do not reuse old service-control scripts or data
from the cache as proof of a working environment. SETUP and VERIFY will run together in one bash shell, starting at the repo
root. Use relative paths. Both commands must work on a clean checkout and when
rerun with artifacts from the previous verification or dependency update. For a
recipe-owned disposable virtual environment, use `uv venv --clear` or reuse a
compatible environment and synchronize its dependencies. Do not depend on files
you manually created during exploration. Clean up any local services you start (use a trap).

Use the versions pinned by the checkout for both installation and tests. If a
runtime is missing, prefer an available package manager or an official versioned
release archive in the tool cache. Do not use pipe-to-shell installers.

When a required executable is missing, read the project's tracked workflow,
toolchain declarations and release documentation for its version and upstream
source. If the official release has a binary, use the tool installer from a
sandbox shell. It accepts a direct HTTPS binary or a selected member of a tar
or zip release with a published SHA-256:

```bash
tool=$(python3 "$SADOC_TOOL_INSTALLER" --name tool \
  --source 'https://upstream.example/releases/v1.2.3/tool.tar.gz' \
  --source-sha256 '<release-sha256>' --member 'tool/bin/tool')
tool_bin=$(mktemp -d)
ln -s -- "$tool" "$tool_bin/tool"
export PATH="$tool_bin:$PATH"
```

If the project publishes its build tool inside a public OCI image, resolve the
documented image to a digest and take the executable from its documented path.
Check the image publishing workflow for owner-derived package names, especially
if the README names an upstream image and the checked-out project is a fork.
Run `python3 "$SADOC_TOOL_INSTALLER" --resolve-image registry.example/owner/builder:tag`
during discovery. Use the digest-pinned reference it prints in the installer
command, and keep that reference fixed in SETUP:

```bash
tool=$(python3 "$SADOC_TOOL_INSTALLER" --name tool \
  --source 'registry.example/owner/builder@sha256:<image-digest>' \
  --member '/usr/local/bin/tool')
tool_bin=$(mktemp -d)
ln -s -- "$tool" "$tool_bin/tool"
export PATH="$tool_bin:$PATH"
```

This copies one regular file from the image without running it or invoking the
host container helper. Run the required build with that executable to prove
compatibility. The installer prints a path whose parent directory is the
executable's SHA-256. Include the same installer call with that value passed as
`--sha256` in SETUP, followed by the temporary symlink and PATH export. This puts
only the verified executable on PATH. On replay the installer checks the cached
file and restores it from the pinned source on a cache miss. Declare any tracked
files used to select the source, version and path under INPUTS. If the supported
source cannot supply a compatible executable, report the unmet prerequisite.

For npm, print `node --version` immediately before `npm ci --engine-strict` in
the package directory, including when the install runs inside a container.
Keep engine checks enabled during discovery and replay.
For pnpm, use the project's CI install command with its tracked build approvals.
Preserve the exit code and diagnostic from the plain frozen install. An
ERR_PNPM_IGNORED_BUILDS failure needs the project to address its policy for the
named build scripts. Keep that failure visible even when browser or database
checks also fail. Only reproduce PNPM_CONFIG_STRICT_DEP_BUILDS=false or its CLI equivalent if
CI explicitly uses it for the install. Keep tracked approvals unchanged.
For Python, when using uv, use `uv python install <pinned-version>` and create
the test environment with `uv venv --clear --python <pinned-version>`. Export
that environment's bin directory on PATH so the version check and tests use it.

**Install into the persistent cache, not into a temporary directory.** The
environment variable `SADOC_TOOL_CACHE` names a directory that survives between
runs and is wiped only by the person who owns the machine. Anything you put in
`/tmp` or in the scratch `HOME` is thrown away, and the next run has to download
and rebuild it all again. So: put downloaded tools in
`$SADOC_TOOL_CACHE/<tool>`, put package-manager caches and stores there (the
package managers already do), and put browser downloads there too. Do not put mutable test database data
in this shared cache. Then a later run finds them already in place.

The cache is yours to use, but it is also where the recipe's setup belongs: if
the recipe installs a tool into `/tmp`, the recipe will have to install it again
every time it is replayed.

Check SADOC_ALLOW_CONTAINERS before using SADOC_CONTAINER_RUNTIME. On the
deployed host helper, use the PostgreSQL and browser operations documented
above. Containers, test databases and browser work directories are disposable.
Arbitrary image builds, host mounts, custom seccomp profiles, and general
container administration are outside that contract. Do not probe Podman with
`podman --version`, `podman version`, `podman ps`, `podman images`, `podman pull`,
or `podman run ... echo`: those commands are intentionally rejected by policy
even when the container runtime is healthy. An "unsupported operation or unowned
resource" or "disabled by policy" error is a refusal of the specific operation,
not evidence that the container runtime is down.

When a tracked, mandatory CI job specifically exercises a container-engine
integration by building project images and applying its own runtime security
profile, record the workflow path, job, step and test command in CI_ONLY. For
example, a renderer integration suite may exercise the image and its seccomp
profile together. Run the other PostgreSQL, unit and Playwright checks locally.
Confirm that the tracked CI
job actually runs the full omitted integration test. If it does not, report the
unsupported operation as a local prerequisite under PREREQUISITES.

Identify the tracked files and directories that define this recipe: configuration,
build/setup/check scripts (including helpers they import), and build instructions.
List them under INPUTS as a JSON array of literal repository-relative paths.
Use a directory to cover future helper scripts, for example "automation/".
Do not list ordinary application source or test cases merely because checks run
against them. Conventional manifests, lockfiles, toolchain settings, CI files,
README/contributor docs, and scripts/tools/config directories are watched anyway;
INPUTS supplements those defaults for custom layouts. Use [] only if the defaults
cover everything. Use ["."] if you cannot narrow the inputs confidently. No globs,
absolute paths, generated artifacts, or paths outside the repository.

## Report

Finish all cleanup and tool calls BEFORE returning the report. Your last settled
assistant reply must contain the complete report, including when blocked. Never
finish with "cleanup confirmed" or "see the report above". Do not claim that an
unrun suite would pass on another host. Report only what you actually proved.

Return exactly these fields. SETUP and VERIFY may contain multiple shell lines:
newlines separate commands and are preserved, along with indentation. Do not
flatten commands into a space-separated list. Use real command names copied from
the project's scripts (punctuation is significant), correctly spaced shell tests
such as `[ ! -x "$tool" ]`, and consistent service credentials and connection URLs.

STATUS: ready | blocked | baseline_failed | tool_mismatch | fixture_missing
SETUP: <reproducible setup shell commands, or NONE>
VERIFY: <local build/test shell commands, or NONE>
PREREQUISITES: <unmet local requirements, or NONE>
BLOCKER_IDS: <space-separated stable identifiers for the primary unmet requirements, or NONE>
CI_ONLY: <checks that require CI/production access and why, or NONE>
INPUTS: <JSON array of additional tracked recipe files/directories, or []>
NOTES: <what was verified, or the specific failure and what is needed>
CI_ACTION: <exact owner/action@version from one tracked workflow, or NONE>
CHECKS: <for baseline_failed, JSON evidence for every required local check as described below>

Prefer fenced bash blocks for SETUP and VERIFY, especially for heredocs whose
contents could look like report fields. For example:

SETUP:
```bash
export PATH="$SADOC_TOOL_CACHE/node/bin:$PATH"
corepack yarn install --immutable
```
VERIFY:
```bash
corepack yarn build
corepack yarn test
```

The commands above only demonstrate formatting; use this project's actual pinned
tools and checks. Choose a longer fence if the shell content contains triple
backticks. Keep the other report fields outside shell blocks.

Use ready when every check that can run locally has passed. Use blocked only when a
check that *can* run locally cannot be run, or does not pass. Use baseline_failed
when a check fails on unchanged project source after setup is complete. Never
report VERIFY: NONE without an explicit status and a useful reason in NOTES.
Use tool_mismatch when the local check failed with a different tool version
or runtime than the one the project pins, and you have not reproduced the
failure with the project's tool. In NOTES, record the command, the local tool,
the expected version or runtime and where it is declared. This requests one
retry on a clean checkout. Use blocked when the matching tool is unavailable
after the retry.
Use fixture_missing for a local smoke check whose required input could not
be supplied. Sadoc retries discovery once on a clean checkout to locate or
generate a valid fixture.

For baseline_failed, preserve the complete SETUP and VERIFY recipe, including
the failing command and all applicable checks that would follow it. Build the
CHECKS inventory from the project's required CI and release checks. Include a
separate object for each lint, test, build and smoke gate. Copy each exact
command block into VERIFY in inventory order, separated by a newline. Each block
inherits SETUP and runs in its own subshell. Include any directory change that
the individual check needs. For each check record its discovery exit code
(null if it did not run), a distinctive literal diagnostic from its output
(empty for success or a silent failure), the actual tool version command and an
exact output line identifying the observed version. Use the same executable,
directory and environment for the version command and the check. For example:

CHECKS: [{"command":"cargo clippy -- -D warnings","exit":101,"diagnostic":"clippy::useless_borrows_in_formatting","version_command":"cargo clippy --version","version":"<exact version line observed>"},{"command":"cargo test","exit":0,"diagnostic":"","version_command":"cargo --version","version":"<exact version line observed>"}]

If the evidence cannot establish the command, toolchain or failure, report
blocked. Sadoc compares each entry to complete independent replays before
accepting the recipe or attempting a project repair.

Set CI_ACTION only when the exact installed tool from that action was run and
the tool itself cannot process a current input, such as a new format in an
advisory database. A mismatch caused by running a different tool version, a
failed installation, and a real audit finding do not qualify. For CI_ACTION,
make SETUP follow the action pin in the tracked workflow on every replay, use
the corresponding upstream executable, and keep the original check and its
coverage in VERIFY. Include the action/tool versions, the failing command and
its error in NOTES. The orchestrator can then select a published action release
for a separate baseline repair. Discovery must leave the checkout unchanged.

A browser, database or system library needed by a local test is a local
prerequisite. Supply it in the allowed container environment or report blocked.
Do not reclassify local failures as CI_ONLY. CI_ONLY is for checks that genuinely
require deployment/production access or CI-specific infrastructure.

VERIFY is run again later, against a tree whose dependencies have just changed,
and against the files the build regenerates. So it must **build and test** the
project. It must not contain a step that asserts the working tree is unmodified,
or that generated files still match the committed copies - for example
`git diff --quiet`, `git status --porcelain` being empty, or a check that
generated bundles are up to date. Those pass on an untouched checkout and fail the
moment a dependency legitimately changes what is generated. Put the steps that
produce those files in SETUP, and leave it at that.

Use the same BLOCKER_IDS on repeated failures. Include the operation and required
version or configuration, for example `postgres:17-alpine`,
`playwright:v1.65.1-noble`, or `release:<tag>/<asset>`. Omit session names,
temporary paths, dependent test failures, and credentials.

PREREQUISITES is only for requirements that could **not** be met inside the
sandbox - a missing system library, a service you cannot start. If the tools the
build needs were already available, or you installed them, that belongs in SETUP
and in NOTES. Write NONE when nothing is missing; listing the toolchain the
project happens to require marks a working recipe as blocked.
