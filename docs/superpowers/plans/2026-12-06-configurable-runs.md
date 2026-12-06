# Configurable repository runs implementation plan

**Goal:** Enable shared prompt templates, repository-specific scheduling and assisted drafting.

**Architecture:** Keep operator definitions, repository overrides and execution records in the existing SQLite state directory. Resolve effective definitions through one interface shared by the UI and both schedulers.

**Tech stack:** Python standard library, pi RPC, SQLite, existing browser JavaScript.

**Spec:** docs/superpowers/specs/2026-12-06-configurable-runs-design.md

## Constraints and review focus

Preserve legacy defaults, deny sandbox elevation, avoid duplicate publication, gate PRs on requested verification, and preserve manual edits during draft generation.

- [x] Implement the catalog in sadoc/run_catalog.py with tests for inheritance, activation, isolation and reset.
- [x] Integrate the catalog in service, queue and CLI entry points. Test disabled and already queued work and once-per-cycle custom runs.
- [x] Execute custom runs through PiSession in a disposable checkout, store reports and implement checked PR publication. Test verification and retry paths.
- [x] Add protected repository controls, an editor and a draft endpoint backed by tool-free pi. Test validation, conflicts and generation.
- [x] Verify pytest, Ruff, shell and CLI entry points, push the branch and open a PR.
