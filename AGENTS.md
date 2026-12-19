# AGENTS.md

Guidance for coding agents working on this repository.

## What this is

`sadoc` is a nightly dependency-update agent for a user's own GitHub
repositories. It detects outdated dependencies deterministically, uses a local
model to apply the updates and fix what breaks, opens pull requests, drives CI
to green, and answers review comments.

## Layout

```
sadoc/          the package
  cli.py           argument parsing and the subcommands
  config.py        config.toml -> Config
  state.py         SQLite persistence
  detect.py        scope resolution and detection orchestration
  manifests.py     manifest parsers, one per ecosystem
  lockfiles.py     lockfile parsers
  registry.py      version lookups against the registries
  advisories.py    the GitHub Advisory Database
  semver.py        version parsing and constraint semantics
  buildcache.py    build-input fingerprints for discovered recipes
  pipeline.py      the green loop, the CI loop, the review loop, auto-merge
  piworker.py      the pi RPC client
  live_pi.py       bounded in-memory Pi stream tracker for Live Wire
  gitops.py        git wrapper
  gh.py            gh CLI wrapper (REST + GraphQL)
  notify.py        email backends
  alerts.py        what gets emailed and when
  sanitize.py      the privacy scrubber
  report.py        the markdown digest
  web/             the `sadoc serve` status UI (served by ui.py, no build step)
bin/               entry points
extensions/        the pi extension that sandboxes the model
prompts/           the prompts sent to the model
tests/             pytest suite
docs/design.md     why things are the way they are
```

## Rules

1. **The model never holds a credential that can change anything on GitHub.**
   The orchestrator owns `git push`, `gh pr create` and `gh pr merge`. Do not
   add credentials to the model's environment or to `PiSession`.

2. **Never let the model pick a version.** Versions come from `registry.py` and
   semver arithmetic is done in `semver.py`. The model only edits files.

3. **The project has no runtime dependencies.** The standard library only. Do
   not add an import of a third-party package to `sadoc/` — `pyyaml` was
   removed for exactly this reason.

4. **Keep pull requests free of internal detail.** Any text that will be
   published goes through `sanitize.scrub_text`, and `sanitize.contains_leak`
   is checked before it is used. PR-prose internal/local-testing caveats are
   separated via `sanitize.split_internal_details` and routed to operator emails
   (kept separate from `LEAK_MARKERS` so `scan_diff` never flags repo code).
   `tests/test_sanitize.py` guards this.

5. **A manifest states a constraint; a lockfile states what is installed.**
   They are different things, and confusing them causes the tool to rewrite
   manifests that did not need it. See `docs/design.md` §4.

6. **`gh api` converts GET to POST when a field is added.** Always pass
   `--method` explicitly. This is in `gh.py` already; do not remove it.

7. **Group pull requests by the files they touch**, not by tier alone. See
   `pipeline.group_updates` and `tests/test_grouping.py`.

8. **Tests are the contract.** `pytest` must pass on every supported Python
   version. `ruff check .` must be clean.

9. **Use a pull request for every change to `main`.** Push your topic branch
   and open a PR against `main`. The branch must be up to date with `main`
   and pass the required GitHub Actions checks: pytest on Python 3.11–3.13,
   Ruff, shell checks, and the CLI smoke test. If the PR is still open,
   report its URL and current check status. Sadoc's nightly self-update
   picks up changes after they are merged into `origin/main`.

10. **Keep project-specific build prerequisites out of Sadoc's Dockerfile.**
    Resolve them in the project's build recipe using its existing CI or release
    tooling and Sadoc's persistent tool cache. Prefer versioned, verifiable
    upstream artifacts and shared provisioning mechanisms that work within the
    existing sandbox. A missing tool does not justify requiring the target
    project to add a Dockerfile for Sadoc.

## Working on the code

```bash
pip install -e '.[dev]'
pytest
ruff check .
ruff format .
```

Run the CLI against a real repository only when you have `gh` authenticated and
the local model running. `sadoc --dry-run run` is the safe way to try the
pipeline end to end.

## Things that look wrong but are not

- Do nowych zadań z szablonu używaj `Worker._load_prompt()` w `pipeline.py`.
  Podstawia wartości przed dołączeniem globalnych reguł. Jeśli ponawiasz
  zadanie w pętli, zachowaj sam wynik `_render_template()` i wywołuj
  `with_agent_rules()` raz na próbę, jak w `_discover_on_checkout()`.
  Dodanie reguł w `PiSession` objęłoby też szkice i diagnozy e-mail.
  Zobacz `tests/test_agent_rules.py` i `tests/test_build_setup.py`.
- `piworker.py` holds stdin open on purpose. Closing it is pi's shutdown signal.
- `extensions/sandbox.ts` does not re-register the `bash` tool. It mutates the
  command in a `tool_call` hook instead. RPC `bash` bypasses that hook and needs
  the separate `user_bash` handler. Both paths must stay sandboxed.
- Discovery cleanup removes ignored files, nested clones, and submodule working
  trees. It is only for Sadoc's disposable clone, never a user's working copy.
  See `docs/design.md` §11 for recipe caching and replay invariants.
- The worker and host recipe helper deploy separately. Wire constants live in
  `sadoc/recipe_protocol.py`. For an incompatible change, update the protocol,
  check the matching and mismatched handshakes in `tests/test_recipe_transport.py`,
  and document the host rollout in `docs/nori.md`.
- The bubblewrap argument order in `extensions/sandbox.ts` is load-bearing.
- `semver.classify` treats a minor bump on a `0.x` version as breaking.
- The container rules live in `sadoc/policy.py`, not in the extension. The
  extension reads them from `SADOC_CONTAINER_POLICY`. Do not add a rule to
  either place: add it to `sadoc/policy.py` and it travels to both.
- Docker is never an allowed runtime, even if the config asks for it. Its
  socket is root-equivalent.
- The container runtime runs **outside** bubblewrap, reached through a shim
  and a unix socket. It has to: bubblewrap empties the capability bounding
  set, so `newuidmap` cannot work inside it and an image that runs as its own
  user cannot start. The helper applies the same policy before running
  anything. Do not "simplify" this by running the runtime inside the sandbox.

- `sadoc/web/markdown.js` is a hand-written Markdown renderer, not a library.
  The UI's CSP is `script-src 'self'` and the project has no runtime
  dependencies. It renders model-written notes, so it escapes all source text
  first and emits only its own tags; `tests/test_ui_markdown.py` holds that
  contract. Emails have a separate Python renderer, `email_template._markdown`.
- `sadoc/web/charts.js` is a hand-written SVG chart module for the same
  no-dependencies / `script-src 'self'` reason. Live queue/repo/dep tables only
  hold current state, so `service.py` records periodic `metrics_snapshots` rows
  via `state.read_metrics_snapshot` (shared with `ui.py`'s `/api/metrics`),
  while timestamped tables (`prs`, `attempts`, `events`, `notifications`,
  `service_budget`, `custom_executions`) are aggregated directly.
  `tests/test_ui_charts.py` holds this contract.
- `sadoc/live_pi.py` tracks a bounded in-memory tail of live `pi` RPC events
  (`LivePiTracker`) for Live Wire while excluding `api_key`, `base_url`, and
  full prompt payloads. `ActivityHub` in `sadoc/ui.py` coalesces
  high-frequency deltas before emitting `pi` SSE events, checkpoints bounded
  stream snapshots (`PI_PERSIST_MAX_BYTES`, `PI_STREAM_MAX_ROWS`) into the
  `pi_streams` SQLite table (`sadoc/state.py`) linked to `attempts`, recovers
  interrupted runs and hydrates `/api/live` across `sadoc serve` restarts, and
  exposes per-attempt timelines via `/api/attempts/<id>/pi`.
  `tests/test_live_pi.py` and `tests/test_ui.py` hold this contract.

`docs/design.md` explains each of these.
