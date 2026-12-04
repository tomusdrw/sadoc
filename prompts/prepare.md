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
engine. Install the browser revisions pinned by the project's Playwright package
into PLAYWRIGHT_BROWSERS_PATH (already set to the persistent cache). Missing browser
executables need installation; missing system libraries need a compatible container
image. Prove this before spending minutes on tests that cannot run. Keep browser
package and container-image versions aligned; do not weaken browser sandboxing.
Inspect the last output after a timeout. Split long suites using the project's
supported test sharding, with an isolated database per shard. Never leave a timed
out test running or start a replacement against its database. If you cannot prove
the full local recipe within the budget, return blocked with the exact command,
last useful output, and prerequisite or runtime limit that prevented completion.

## Playwright browser checks

For Playwright suites, use the executable container helper provided at
`$SADOC_PLAYWRIGHT_RUNNER`. From the package directory, first install dependencies
with the project's lockfile-enforcing install command, then run:

```bash
node "$SADOC_PLAYWRIGHT_RUNNER" -- npm test
```

Replace the command after `--` with this project's actual checks and package
manager. Run the already-installed test script directly with `npm test` (or
`npm run <script>`); Playwright images provide Node/npm but do not guarantee
Corepack is installed. Do not use `corepack pnpm` inside the container. The helper
derives the image tag from the installed `playwright` or
`@playwright/test` package. It runs the suite inside that exact version's official
Ubuntu image, as the current non-root user, with the workspace and tool cache
mounted. It launches, renders a page in, and closes Chromium, Firefox and WebKit
before starting the suite. Failed preflight prevents the suite from running.
The helper enables Chromium sandboxing for preflight; the suite keeps its own
browser launch configuration.
Inside the container, PLAYWRIGHT_BROWSERS_PATH is `/ms-playwright`, not the host
cache path. Check that the image's Node version satisfies the project's toolchain
requirements; if not, report the incompatibility instead of substituting versions.

Use this helper for exploration AND the saved recipe. If its container layout
cannot support the project's database/network setup, the saved recipe may run
its own policy-compliant Podman command, but must resolve the image from the
installed package on EVERY replay, after the locked install:

```bash
image=$(node "$SADOC_PLAYWRIGHT_RUNNER" --image-only) || exit
# Use "$image" in the separately validated Podman command.
```

Run the resolver from the package directory whose tests will run. `--image-only`
only resolves the image; it does not run browser/database preflight or tests.
The custom recipe must still demonstrate those prerequisites and all applicable
checks, preserve browser sandboxing, and set PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
inside the container. Never save a literal versioned Playwright image, including
one that happened to work during discovery; such recipes are rejected.
Do not copy libraries out of an older cached browser image, patch browser
binaries, or try host-library overrides. If the matching image cannot run,
report its exact error as blocked.
Do not disable browser sandboxing or change the container security policy.

## PostgreSQL-backed tests

When tests need PostgreSQL, start a fresh container with the version from CI and
the project's test credentials. Register a cleanup trap before creating the
container and private network. Containers that connect to PostgreSQL must join
that network. If rootless container DNS is unavailable, create the network with
`podman network create --disable-dns "$network"` and use the database container's
IP from `podman inspect`. That rootless bridge IP is reachable from peers on the
network, but may be unreachable from the sandbox shell. Run a client that uses
the bridge IP inside a container attached to the private network, including for
non-browser tests. Use the internal database port (usually 5432) for that URL.
For tests that run directly in a network-enabled sandbox shell, publish the
database port on loopback only with `-p 127.0.0.1::5432`. Use `podman port` to
discover the assigned host port and connect to that port on `127.0.0.1`.

Bound database startup and readiness checks. Poll `pg_isready -h 127.0.0.1`
through `podman exec` with a fixed number of attempts and a short timeout for
each command. This checks server startup. Then run an authenticated `SELECT 1`
from the test process's network using its test URL. Set a short connection
timeout on each probe (for example, `PGCONNECT_TIMEOUT=3` with `psql`) and an
outer command timeout so a single stalled probe cannot exhaust the discovery
budget. If startup fails, capture the database container's logs and stop before
running the tests.

For a Playwright suite, the helper can perform the authenticated query:

```bash
# network and database name the disposable resources created by SETUP.
# The URL uses its real test credentials, database name, and internal port.
address=$(podman inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$database")
test -n "$address"
export TEST_DATABASE_URL="postgres://TEST_USER:TEST_PASSWORD@$address:5432/TEST_DB"
node "$SADOC_PLAYWRIGHT_RUNNER" --network "$network" \
  --postgres-env TEST_DATABASE_URL -- npm test
```

The helper uses the project's `pg` package from the same container and URL as
the tests. Each shard needs isolated database state. Put service startup,
readiness checks, and cleanup in the saved recipe. Use `set -e -o pipefail` so
piping test output to tail/tee cannot hide errors.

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

**Prefer a container for anything that needs a service.** A database, a message
broker, a browser with system libraries - anything that would mean installing
software onto the machine or compiling a service from source - belongs in a
container image, not in the cache.

The runtime is the one named by `SADOC_CONTAINER_RUNTIME` (normally `podman`).
It runs rootless, so it needs no privileges, and it has a normal user
namespace, so an image that runs as its own user - a database, nearly all of
them - works as it should. Image layers live under `$SADOC_TOOL_CACHE/containers`, so later runs reuse the
downloads. Containers themselves and their mutable test data are disposable.
Build the image once and run the checks inside fresh containers.

A container must stay inside the workspace: no `--privileged`, no host
network, no host pid/ipc/uts namespace, no extra capabilities, no host
device, and no mounting anything from the host outside the workspace. Those are
blocked. Bind the repository and the cache into the container, and nothing else.

The runtime is reached through a helper. The deployed host-recipes helper only
supports the documented service and browser operations. An "unsupported
operation or unowned resource" error means the helper refused that command.
Use the tool installer above for extracting executables from public OCI images.

Use the exact service versions specified by CI or project documentation. Use
fully qualified image names (for example docker.io/library/postgres:17-alpine),
not short names that require an interactive registry choice. An image pull error
is not permission to substitute a different version.

Database state must be fresh for each independent check run and replay. Use a
unique container name, --rm, and a fresh disposable data directory or volume.
Use a random UUID for names; $$ is not unique across sandbox commands because the
PID namespace is recreated. Do not bind any cached database directory into a
service container. For PostgreSQL, set PGDATA=/var/lib/postgresql/sadoc-data in
the container writable layer (no data bind mount), outside the image's declared
volume, and match CI's POSTGRES_USER,
POSTGRES_PASSWORD and POSTGRES_DB. Changing these variables on an existing data
directory does not recreate users/databases. Never reuse another repo's database
or run independent test shards against the same mutable database. Register an
EXIT/INT/TERM cleanup trap before starting services. The orchestrator also removes
session-owned containers on shutdown, but each recipe must clean up after itself.

Check readiness with a bounded loop and a real authenticated connection to the
expected database, not just an open TCP port. On failure inspect service logs once
and report the unmet prerequisite. If the runtime is unavailable, report blocked;
do not spend the discovery budget compiling a database or installing host libraries.

Either way, the recipe has to be self-contained and repeatable: it creates what
it needs, runs the checks, and cleans up after itself.

Use installed or project-pinned toolchains. You have no root, sudo or systemd
on the machine, and no Docker: the Docker socket is root-equivalent and is
never used. Check SADOC_ALLOW_CONTAINERS before using SADOC_CONTAINER_RUNTIME; the runtime is
only available when containers are enabled. Images may run as a non-root user. Writable locations are the
repository, the package-manager cache and the container runtime's own storage;
scratch HOME is temporary. If a necessary system library or local service
cannot be provided within these constraints, explain it under PREREQUISITES.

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
CI_ONLY: <checks that require CI/production access and why, or NONE>
INPUTS: <JSON array of additional tracked recipe files/directories, or []>
NOTES: <what was verified, or the specific failure and what is needed>
CI_ACTION: <exact owner/action@version from one tracked workflow, or NONE>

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
the failing command and all applicable checks that would follow it. Sadoc can
replay those same commands before and after a proposed project fix.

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

PREREQUISITES is only for requirements that could **not** be met inside the
sandbox - a missing system library, a service you cannot start. If the tools the
build needs were already available, or you installed them, that belongs in SETUP
and in NOTES. Write NONE when nothing is missing; listing the toolchain the
project happens to require marks a working recipe as blocked.
