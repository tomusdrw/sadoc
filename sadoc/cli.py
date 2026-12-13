#!/usr/bin/env python3
"""Command line interface for sadoc.

Usage:
    sadoc scan                 discover repos, detect outdated dependencies
    sadoc scope                show which repos are in scope and why
    sadoc run [--repo NAME]    run the pipeline (bump -> verify -> PR)
    sadoc monitor              watch existing PRs: CI + reviews + mergeability
    sadoc remind               email about pull requests left unattended
    sadoc report               print a summary of the current state
    sadoc status               show the queue and open pull requests
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from copy import copy
from dataclasses import replace
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Lock

if __package__ in (None, ""):  # running as a script
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sadoc import alerts as alerts_mod  # noqa: E402
from sadoc import config as config_mod  # noqa: E402
from sadoc import detect, ecosystems, pipeline, planner, release_check, workspaces  # noqa: E402
from sadoc.config import ModelSpec  # noqa: E402
from sadoc.gh import Gh, GhError  # noqa: E402
from sadoc.github_app import GitHubApp, GitHubAppError, protect_key_descriptor  # noqa: E402
from sadoc.notify import ConsoleBackend, Notifier, NotifyError, NullBackend, build_backend  # noqa: E402
from sadoc.piworker import PiError, container_runtime_command  # noqa: E402
from sadoc.run_catalog import RunCatalog  # noqa: E402
from sadoc.service import RestartRequested  # noqa: E402
from sadoc.state import State  # noqa: E402


def _log(msg: str, repo: str | None = None, level: str = "info", data: dict | None = None) -> None:
    prefix = f"[{time.strftime('%H:%M:%S')}]"
    if repo:
        prefix += f" ({repo})"
    if level not in ("info",):
        prefix += f" [{level}]"
    print(f"{prefix} {msg}", flush=True)


def _make_notifier(cfg, state, dry_run: bool, *, log=None):
    """Build the notifier. Returns None when notifications are off."""
    ncfg = cfg.notify
    if not ncfg.get("enabled", False):
        return None
    backend_name = ncfg.get("backend", "none")
    if dry_run and backend_name in ("resend", "smtp"):
        backend_name = "console"
    try:
        backend = build_backend({**ncfg, "backend": backend_name})
        if log is not None and isinstance(backend, ConsoleBackend):
            backend = ConsoleBackend(write=log)
    except NotifyError as exc:
        (log or _log)(f"notifications disabled: {exc}")
        return None
    to = ncfg.get("to") or []
    if isinstance(to, str):
        to = [to]
    return Notifier(backend, state=state, dry_run=dry_run, to=to, from_addr=ncfg.get("from"))


def name_of(entry: dict) -> str:
    return entry["name"]


def _report_unsupported(worker, gh, owner: str, name: str, repo: str, state, args) -> None:
    """Tell the human when a repository uses an ecosystem Sadoc cannot update."""
    try:
        branch = gh.default_branch(owner, name)
        tree = gh.repo_tree(owner, name, branch)
    except Exception:  # noqa: BLE001
        return
    paths = [e.get("path", "") for e in tree]
    hits = ecosystems.unsupported(paths)
    if not hits:
        return
    supported = [h for h in ecosystems.detect(paths) if h.supported]
    languages = sorted({h.ecosystem.label for h in hits})
    manifests = sorted({h.manifest for h in hits})
    _log(f"  {repo}: {', '.join(languages)} is not supported yet")
    worker.notify(
        alerts_mod.unsupported_ecosystem(
            repo,
            languages,
            manifests,
            ecosystems.describe(hits),
            also_supported=bool(supported),
            persona=worker.persona,
        )
    )


def _model_reachable(base_url: str) -> bool:
    """Is the model endpoint answering?

    A model that is not running makes every repository fail, and one email per
    repository. It is much better to say so once.
    """
    import urllib.error
    import urllib.request

    url = base_url.rstrip("/")
    if not url.endswith("/v1"):
        url += "/v1"
    try:
        with urllib.request.urlopen(f"{url}/models", timeout=10) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _check_models(cfg, models=None) -> bool:
    """Every model the run might use must be reachable."""
    if models is None:
        models = [cfg.model_for(task) for task in ("bump", "migrate", "prepare", "fixci", "review")]
    seen: dict[str, ModelSpec] = {}
    for model in models:
        seen[model.base_url] = model
    for base_url, model in seen.items():
        if not _model_reachable(base_url):
            _log(f"the model {model.model} at {base_url} is not answering")
            _log("start it, or point the config at one that is running")
            return False
    return True


def _model_slots(base_url: str) -> int | None:
    import urllib.request

    url = base_url.rstrip("/").removesuffix("/v1")
    try:
        with urllib.request.urlopen(f"{url}/props", timeout=10) as response:
            props = json.load(response)
    except (HTTPException, OSError, ValueError):
        return None
    slots = props.get("total_slots") if isinstance(props, dict) else None
    return slots if type(slots) is int and slots > 0 else None


def _check_model_slots(cfg, models) -> bool:
    seen = set()
    ready = True
    for model in models:
        endpoint = model.base_url.rstrip("/").removesuffix("/v1")
        if endpoint in seen:
            continue
        seen.add(endpoint)
        slots = _model_slots(endpoint)
        if slots is not None and slots >= cfg.run_workers:
            continue
        detail = (
            "the server did not report its slot count"
            if slots is None
            else f"the server has {slots} slot(s)"
        )
        _log(
            f"{endpoint}: run.workers={cfg.run_workers}, {detail}",
            level="error" if cfg.run_require_slots else "warning",
        )
        ready = False
    return ready or not cfg.run_require_slots


# ------------------------------------------------------------------- scan
def cmd_scan(args, cfg, gh, state) -> int:
    _log("resolving scope ...")
    scoped = detect.resolve_scope(cfg, gh, state)
    _log(f"{len(scoped)} repos in scope")
    worker = pipeline.Worker(
        cfg, gh, state, log=_log, notifier=_make_notifier(cfg, state, cfg.dry_run)
    )

    catalog = RunCatalog(state.conn)
    total = 0
    for entry in scoped:
        if not catalog.enabled(entry["repo"], "scan"):
            continue
        owner, name = entry["owner"], name_of(entry)
        repo = entry["repo"]
        # Say so when a repository uses something Sadoc cannot update, rather
        # than passing over it in silence.
        _report_unsupported(worker, gh, owner, name, repo, state, args)
        try:
            branch = gh.default_branch(owner, name)
            updates = pipeline.Worker(cfg, gh, state, log=_log).detect_repo(owner, name, branch)
        except GhError as exc:
            if gh.is_unusable_repository(exc):
                # An empty repository, or one that has been deleted since it
                # was listed, is not a problem - there is nothing to look after.
                _log(f"  {repo}: nothing to look after, skipping")
                state.log("nothing to look after, skipped", repo=repo)
                continue
            _log(f"  {repo}: scan failed: {exc}")
            state.log(f"scan failed: {exc}", repo=repo, level="error")
            worker.notify(alerts_mod.failure(repo, "detection", str(exc)))
            continue
        seen = set()
        for u in updates:
            state.record_dep(repo, u.as_dict())
            seen.add((u.manifest, u.name))
        state.clear_missing_deps(repo, seen)
        state.conn.execute(
            "UPDATE repos SET last_scan_at=? WHERE owner=? AND name=?", (time.time(), owner, name)
        )
        state.conn.commit()
        total += len(updates)
        marker = ""
        if updates:
            kinds = {}
            for u in updates:
                kinds[u.bump_kind] = kinds.get(u.bump_kind, 0) + 1
            marker = "  " + ", ".join(f"{v} {k}" for k, v in sorted(kinds.items()))
        _log(f"  {repo}: {len(updates)} outdated{marker}")
    _log(f"total outdated dependencies: {total}")
    return 0


# ------------------------------------------------------------------ scope
def cmd_scope(args, cfg, gh, state) -> int:
    detect.resolve_scope(cfg, gh, state)
    rows = state.conn.execute(
        "SELECT owner,name,is_fork,is_archived,in_scope,scope_reason,pushed_at "
        "FROM repos ORDER BY in_scope DESC, name"
    ).fetchall()
    in_scope = [r for r in rows if r["in_scope"]]
    out = [r for r in rows if not r["in_scope"]]
    _log(f"in scope: {len(in_scope)}   excluded: {len(out)}")
    for r in in_scope:
        _log(f"  IN  {r['owner']}/{r['name']}  (pushed {r['pushed_at'][:10]})")
    if args.verbose:
        for r in out:
            _log(f"  OUT {r['owner']}/{r['name']}  - {r['scope_reason']}")
    return 0


# -------------------------------------------------------------------- run
def _run_group(worker, entry, group, log, *, before_publish=None):
    owner, name, repo = entry["owner"], entry["name"], entry["repo"]
    if not RunCatalog(worker.state.conn).enabled(repo, "update"):
        return None
    try:
        existing = worker.overlapping_pr(owner, name, group)
    except Exception as exc:  # noqa: BLE001
        detail = f"{repo}: could not verify open PR file overlap ({exc})"
        if worker._job_progress is not None:
            raise RuntimeError(detail) from exc
        log(detail)
        return None
    if existing:
        log(f"{repo}: skipping group, PR #{existing.get('number')} reserves its files")
        return None
    log(
        f"--- {repo} tier {group.tier}: {len(group.updates)} updates "
        f"({', '.join(group.manifests[:4])})"
    )
    result = worker.process_repo(
        owner, name, group.tier, group.updates, group=group, before_publish=before_publish
    )
    log(f"    -> {result.status} {result.detail or result.pr_url}")
    return result


def _run_pool(coordinator, candidates, budget, deadline):
    cfg = coordinator.cfg
    jobs = [
        (f"{entry['owner']}/{entry['name']}".casefold(), entry, group)
        for _, entry, groups in candidates
        for group in groups
        if (group.tier != pipeline.TIER_B or cfg.tier_b_major)
        and (group.tier != pipeline.TIER_C or cfg.tier_c_security)
    ]
    if not jobs:
        return [], 0

    # A reservation is held from dispatch until the group returns. A submitted
    # PR consumes it even when GitHub's response is lost or CI follow-up fails.
    submitted = 0
    reservations = BoundedSemaphore(max(0, budget))
    pending = dict(enumerate(jobs))
    available = set(range(1, cfg.run_workers + 1))
    active_repos = set()
    running = {}
    results = {}
    log_lock = Lock()

    def worker_log(slot, msg, *args, **kwargs):
        with log_lock:
            for line in msg.splitlines() or [""]:
                _log(f"[w{slot}] {line}", *args, **kwargs)

    def execute(slot, entry, group, progress):
        def log(msg, *args, **kwargs):
            worker_log(slot, msg, *args, **kwargs)

        with closing(State(coordinator.state.path, worker=True)) as state:
            # Keep the recipe cache for the entire run. Its entries are
            # repository-scoped and only one job owns a repository at a time.
            worker = copy(coordinator)
            worker.cfg = replace(cfg, agent_dir=Path(agent_root) / f"w{slot}")
            worker.state = state
            worker.log = log
            worker.notifier = _make_notifier(cfg, state, cfg.dry_run, log=log)
            worker._pool_checkout = checkout
            worker._session_suffix = f"w{slot}"
            worker._job_progress = progress
            return _run_group(worker, entry, group, log)

    cfg.agent_dir.mkdir(parents=True, exist_ok=True)
    with (
        workspaces.pool_checkouts(cfg.workdir) as checkout,
        TemporaryDirectory(prefix="pool-", dir=cfg.agent_dir) as agent_root,
        ThreadPoolExecutor(max_workers=cfg.run_workers) as pool,
    ):
        while pending or running:
            past_deadline = deadline and time.time() >= deadline
            if available and not past_deadline:
                index = next(
                    (index for index, (repo, _, _) in pending.items() if repo not in active_repos),
                    None,
                )
                if index is not None and reservations.acquire(blocking=False):
                    repo, entry, group = pending.pop(index)
                    slot = min(available)
                    available.remove(slot)
                    active_repos.add(repo)
                    progress = pipeline.JobProgress()
                    future = pool.submit(execute, slot, entry, group, progress)
                    running[future] = (slot, index, repo, progress)
                    continue
            if not running:
                _log(
                    "past the deadline for tonight, stopping"
                    if past_deadline
                    else "PR budget reached, stopping"
                )
                break
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in sorted(finished, key=lambda f: running[f][0]):
                slot, index, repo, progress = running.pop(future)
                available.add(slot)
                active_repos.remove(repo)
                if progress.pr_submitted:
                    submitted += 1
                else:
                    reservations.release()
                try:
                    result = future.result()
                except Exception as exc:  # noqa: BLE001
                    _, entry, group = jobs[index]
                    detail = f"{type(exc).__name__}: {exc}"[:500]
                    worker_log(slot, f"    -> failed {detail}", repo=entry["repo"], level="error")
                    result = pipeline.JobResult(
                        entry["repo"], group.tier, "failed", pr_url=progress.pr_url, detail=detail
                    )
                    try:
                        with closing(State(coordinator.state.path, worker=True)) as state:
                            attempt = progress.attempt_id
                            if attempt is None:
                                attempt = state.start_attempt(
                                    result.repo, f"tier_{result.tier.lower()}"
                                )
                            state.end_attempt(attempt, "failed", detail)
                    except Exception as db_error:  # noqa: BLE001
                        worker_log(
                            slot, f"could not record failed attempt: {db_error}", level="error"
                        )
                if result is not None:
                    results[index] = result
    return [results[index] for index in sorted(results)], submitted


def cmd_run(args, cfg, gh, state) -> int:
    cycle = planner.custom_cycle(cfg, datetime.now(cfg.service.timezone).timestamp(), nightly=True)
    deadline = getattr(args, "deadline", None)
    try:
        deadline_label = time.strftime("%H:%M", time.localtime(deadline)) if deadline else "none"
    except (OverflowError, OSError, ValueError):
        deadline_label = str(deadline)
    limits = cfg.timeouts
    _log(
        f"limits: wall={limits.wall_clock}s inactivity={limits.inactivity}s "
        f"note={limits.note_generation}s deadline={deadline_label}"
    )
    worker = pipeline.Worker(
        cfg, gh, state, log=_log, notifier=_make_notifier(cfg, state, cfg.dry_run)
    )
    scoped = detect.resolve_scope(cfg, gh, state)
    if args.repo:
        scoped = [s for s in scoped if s["name"] == args.repo]
        if not scoped:
            _log(f"repo '{args.repo}' is not in scope")
            return 1

    catalog = RunCatalog(state.conn)
    candidates = _update_candidates(worker, scoped, catalog)
    budget = args.max_prs if args.max_prs is not None else cfg.max_prs_per_night
    if cfg.run_workers > 1:
        budget = min(budget, 5)
    results, submitted, opened = [], 0, 0
    ready = True
    if candidates or not scoped:
        ready = _update_models_ready(worker)
        if ready and cfg.run_workers > 1:
            try:
                results, submitted = _run_pool(worker, candidates, budget, deadline)
            except (OSError, workspaces.WorkspaceError) as exc:
                _log(f"parallel run failed; PR submission count unknown: {exc}", level="error")
                # Cleanup can fail after publication, leaving the remaining budget unknown.
                submitted = budget
                ready = False
                opened = None
            else:
                opened = sum(
                    result.status == "pr_opened" or bool(result.pr_url) for result in results
                )
        elif ready:
            results, submitted, opened = _run_sequential(worker, candidates, budget, deadline)

    custom_results, custom_ready = _run_custom(
        worker, scoped, catalog, cycle, budget - submitted, deadline
    )
    if opened is not None:
        opened += sum(result["status"] == "pr_opened" for result in custom_results)
    _report_run(args, opened, [r.__dict__ for r in results] + custom_results)
    return 0 if ready and custom_ready else 1


def _update_candidates(worker, scoped, catalog):
    state, gh = worker.state, worker.gh
    # Rank: security first, then how much is outdated, then staleness.
    candidates = []
    for entry in scoped:
        repo = entry["repo"]
        if not catalog.enabled(repo, "update"):
            continue
        known = None
        if not catalog.enabled(repo, "scan"):
            known = {(r["manifest"], r["name"]) for r in state.outdated_deps(repo)}
            if not known:
                continue
        try:
            updates = worker.detect_repo(
                entry["owner"], entry["name"], gh.default_branch(entry["owner"], entry["name"])
            )
        except Exception as exc:  # noqa: BLE001
            detail = f"{type(exc).__name__}: {exc}"
            if gh.is_unusable_repository(exc):
                _log(f"{entry['repo']}: nothing to look after, skipping")
                state.log("nothing to look after, skipped", repo=entry["repo"])
                continue
            _log(f"{entry['repo']}: scan failed: {detail}")
            state.log(f"scan failed: {detail}", repo=entry["repo"], level="error")
            worker.notify(alerts_mod.failure(entry["repo"], "detection", detail))
            continue
        if known is not None:
            updates = [u for u in updates if (u.manifest, u.name) in known]
        if not updates:
            continue
        groups = worker.build_groups(updates)
        priority = sum(
            len(g.updates)
            * (10 if g.tier == pipeline.TIER_C else 3 if g.tier == pipeline.TIER_B else 1)
            for g in groups
        )
        candidates.append((priority, entry, groups))
    candidates.sort(key=lambda x: -x[0])
    _log(f"{len(candidates)} repos have outdated dependencies")

    return candidates


def _update_models_ready(worker):
    cfg = worker.cfg
    models = None
    if cfg.run_workers > 1:
        models = [cfg.model_for("bump"), cfg.model_for("migrate"), cfg.discovery_model]
        slot_models = models
        if (
            worker.notifier
            and not cfg.dry_run
            and not isinstance(worker.notifier.backend, NullBackend)
        ):
            slot_models = [*models, cfg.model_for("diagnose")]
        if not _check_model_slots(cfg, slot_models):
            _log("not starting: the model slot requirement is not met")
            return False
    ready = _check_models(cfg) if models is None else _check_models(cfg, models)
    if not ready:
        _log("not starting: the model is not answering")
    return ready


def _run_sequential(worker, candidates, budget, deadline):
    cfg = worker.cfg
    submitted = 0

    def reserve():
        nonlocal submitted
        submitted += 1

    opened = 0
    results = []
    for priority, entry, groups in candidates:
        if submitted >= budget:
            _log("PR budget reached, stopping")
            break
        if deadline and time.time() >= deadline:
            _log("past the deadline for tonight, stopping")
            break
        repo = entry["repo"]
        _log(f"{repo}: priority {priority}, {len(groups)} group(s)")
        for group in groups:
            if submitted >= budget:
                break
            if group.tier == pipeline.TIER_B and not cfg.tier_b_major:
                continue
            if group.tier == pipeline.TIER_C and not cfg.tier_c_security:
                continue
            res = _run_group(worker, entry, group, _log, before_publish=reserve)
            if res is None:
                continue
            results.append(res)
            if res.status == "pr_opened":
                opened += 1
    return results, submitted, opened


def _run_custom(worker, scoped, catalog, cycle, budget, deadline):
    from sadoc.custom_runs import execute

    results = []
    checked_model = False

    def reserve():
        nonlocal budget
        if budget <= 0:
            raise RuntimeError("nightly pull request budget exhausted")
        budget -= 1

    entries = {entry["repo"]: entry for entry in scoped}
    dry_run = worker.cfg.dry_run
    for repo, candidate in catalog.for_cycle_many(entries, cycle, dry_run=dry_run):
        if candidate["builtin"] or not candidate["enabled"]:
            continue
        if deadline and time.time() >= deadline:
            return results, True
        # Earlier work can outlive a settings edit. Load the effective
        # prompt, activation and mode together at the point of dispatch.
        run = next(catalog.for_cycle(repo, cycle, key=candidate["id"], dry_run=dry_run), None)
        if not run or not run["enabled"]:
            continue
        if run["mode"] == "pr" and not dry_run and budget <= 0:
            continue
        if not checked_model:
            if not _check_models(worker.cfg, [worker.cfg.base_model]):
                return results, False
            checked_model = True
        result = execute(worker, entries[repo], run, cycle, before_publish=reserve)
        results.append({**result, "repo": repo, "run_id": run["id"]})
        _log(f"{run['name']}: {result['status']}", repo=repo)
    return results, True


def _report_run(args, opened, results):
    if opened is not None:
        _log(f"opened {opened} PR(s)")
    if args.json:
        print(json.dumps(results, indent=2, default=str))
    return 0


def cmd_check_malware(args, cfg, gh, state) -> int:
    worker = pipeline.Worker(cfg, gh, state, notifier=_make_notifier(cfg, state, cfg.dry_run))
    return int(bool(worker.sweep_malware()))


# ---------------------------------------------------------------- monitor
def cmd_monitor(args, cfg, gh, state) -> int:
    worker = pipeline.Worker(
        cfg, gh, state, log=_log, notifier=_make_notifier(cfg, state, cfg.dry_run)
    )
    prs = state.open_prs()
    if not prs:
        _log("no open PRs tracked")
        return 0
    deadline = getattr(args, "deadline", None)
    catalog = RunCatalog(state.conn)
    for row in prs:
        if not catalog.enabled(row["repo"], "monitor"):
            continue
        if deadline and time.time() >= deadline:
            _log("past the deadline, stopping the monitor pass")
            break
        repo = row["repo"]
        owner, _, name = repo.partition("/")
        number = row["number"]
        _log(f"--- {repo}#{number} (tier {row['tier']})")
        try:
            note = worker.monitor_pr(row)
            _log(f"    {note}")
            state.log(f"monitor #{number}: {note}", repo=repo)
        except Exception as exc:  # noqa: BLE001
            _log(f"    monitor failed: {type(exc).__name__}: {exc}")
            state.log(f"monitor failed: {exc}", repo=repo, level="error")
        if args.json:
            print(json.dumps({"repo": repo, "number": number}, default=str))
    return 0


# ---------------------------------------------------------------- remind
def cmd_remind(args, cfg, gh, state) -> int:
    """Email about pull requests that have been left unattended."""
    worker = pipeline.Worker(
        cfg, gh, state, log=_log, notifier=_make_notifier(cfg, state, cfg.dry_run)
    )
    if not worker.notifier:
        _log("notifications are not enabled - see [notify] in the config")
        return 1
    review_h = int(cfg.notify.get("review_reminder_hours", 24))
    merge_h = int(cfg.notify.get("merge_reminder_hours", 48))
    _log(f"sweeping reminders (review after {review_h}h, merge after {merge_h}h)")
    sent = worker.sweep_reminders(review_after_h=review_h, merge_after_h=merge_h)
    if sent:
        _log(f"sent {len(sent)} reminder(s): {', '.join(sent)}")
    else:
        _log("nothing to remind about")
    return 0


# ----------------------------------------------------------------- report
def cmd_report(args, cfg, gh, state) -> int:
    from sadoc import report as report_mod

    text = report_mod.build(state, note=getattr(args, "note", "") or "")
    if getattr(args, "out", None):
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
        latest = cfg.report_dir / "latest.md"
        latest.parent.mkdir(parents=True, exist_ok=True)
        latest.write_text(text)
        _log(f"report written to {out}")
    else:
        print(text)
    return 0


# ---------------------------------------------------------------- doctor
def cmd_doctor(args, cfg, gh, state) -> int:
    """Look at the default branch of every repository, and fix what is broken."""
    worker = pipeline.Worker(
        cfg, gh, state, log=_log, notifier=_make_notifier(cfg, state, cfg.dry_run)
    )
    scoped = detect.resolve_scope(cfg, gh, state)
    if args.repo:
        scoped = [s for s in scoped if s["name"] == args.repo]
        if not scoped:
            _log(f"repo '{args.repo}' is not in scope")
            return 1
    broken = 0
    for entry in scoped:
        result = worker.doctor_repo(entry["owner"], entry["name"])
        if result["state"] in ("fixable", "transient", "agent_failed"):
            broken += 1
            _log(f"  {entry['repo']}: {result['state']} - {result['detail']}")
            if result.get("pr"):
                _log(f"    {result['pr']}")
        elif result["state"] == "already_open":
            _log(f"  {entry['repo']}: a fix is already open ({result['pr']})")
        if args.json:
            print(json.dumps(result, default=str))
    _log(f"{broken} repository branch(es) need attention")
    return 0


# -------------------------------------------------------------- releases
def cmd_releases(args, cfg, gh, state) -> int:
    """Report which repositories owe a release."""
    worker = pipeline.Worker(
        cfg, gh, state, log=_log, notifier=_make_notifier(cfg, state, cfg.dry_run)
    )
    scoped = detect.resolve_scope(cfg, gh, state)
    if args.repo:
        scoped = [s for s in scoped if s["name"] == args.repo]
    due = 0
    for entry in scoped:
        owner, name = entry["owner"], entry["name"]
        try:
            branch = gh.default_branch(owner, name)
            status = release_check.check(gh, owner, name, branch)
        except Exception as exc:  # noqa: BLE001
            _log(f"  {owner}/{name}: could not check - {exc}")
            continue
        if status.due:
            due += 1
            _log(f"  {owner}/{name}: a release is due - {status.summary()}")
            _log(f"    {status.note}")
            if args.notify:
                worker.notify(
                    alerts_mod.release_due(
                        f"{owner}/{name}",
                        status.packages[0][1] if status.packages else "",
                        status.published,
                        status.kinds,
                        status.note,
                        persona=worker.persona,
                    )
                )
        elif args.verbose:
            _log(f"  {owner}/{name}: {status.summary()} ({status.kinds or 'no release process'})")
        if args.json:
            print(
                json.dumps(
                    {
                        "repo": f"{owner}/{name}",
                        "due": status.due,
                        "version": status.version,
                        "published": status.published,
                        "kinds": status.kinds,
                        "note": status.note,
                    },
                    default=str,
                )
            )
    _log(f"{due} repository/ies owe a release")
    return 0


# ------------------------------------------------------------- selfupdate
def cmd_selfupdate(args, cfg, gh, state) -> int:
    """Bring Sadoc up to date from the latest main branch.

    Exit codes: 0 - already up to date, 10 - updated, 1 - could not update.
    """
    from sadoc import selfupdate

    root = Path(__file__).resolve().parent.parent
    result = selfupdate.update(root, branch=args.branch)
    _log(result.message)
    if not result.ok:
        return 1
    return 10 if result.changed else 0


# ----------------------------------------------------------------- status
def cmd_serve(args, cfg, gh, state) -> int:
    from sadoc.service import serve

    svc = cfg.service
    if getattr(args, "no_ui", False):
        svc = replace(svc, ui=False)
    if getattr(args, "host", None) is not None:
        host = args.host.strip()
        if not host:
            _log("--host must be a non-empty address", level="error")
            return 2
        svc = replace(svc, ui_host=host)
    if getattr(args, "port", None) is not None:
        if not 0 <= args.port <= 65535:
            _log("--port must be between 0 and 65535", level="error")
            return 2
        svc = replace(svc, ui_port=args.port)
    if svc != cfg.service:
        cfg = replace(cfg, service=svc)

    notifier = _make_notifier(cfg, state, cfg.dry_run)
    path = Path(args.config) if args.config else config_mod.DEFAULT_CONFIG
    return serve(pipeline.Worker(cfg, gh, state, log=_log, notifier=notifier), config_path=path)


def cmd_status(args, cfg, gh, state) -> int:
    from sadoc.jobqueue import Queue

    now = time.time()
    if not 1 <= args.queue_page <= 2**31:
        _log("--queue-page must be a positive page number")
        return 2
    jobs = Queue(state.conn).status(now, args.queue_page, after=args.queue_after)
    for job in jobs:
        due = datetime.fromtimestamp(job["due"], cfg.service.timezone).strftime("%Y-%m-%d %H:%M %Z")
        late = max(0, int((now - job["due"]) / 60))
        status = "running" if job["claimed"] is not None else "queued"
        _log(
            f"{job['repo']} {job['kind']} {status}, due {due}, overdue {late}m, "
            f"estimate {job['estimate']:.0f}s {job['reason']}"
        )
    if (
        jobs
        and state.conn.execute(
            "SELECT 1 FROM service_jobs WHERE key > ? LIMIT 1", (jobs[-1]["key"],)
        ).fetchone()
    ):
        _log(f"Continue with status --queue-after {shlex.quote(jobs[-1]['key'])}")
    rows = state.conn.execute(
        "SELECT repo, COUNT(*) n FROM deps WHERE bump_kind IS NOT NULL "
        "GROUP BY repo ORDER BY n DESC"
    ).fetchall()
    _log("outdated dependencies per repo:")
    for r in rows:
        _log(f"  {r['repo']}: {r['n']}")
    prs = state.open_prs()
    _log(f"open PRs: {len(prs)}")
    for p in prs:
        _log(f"  {p['repo']}#{p['number']} [{p['tier']}] {p['title']} -> {p['url']}")
    return 0


def main() -> int:
    try:
        protect_key_descriptor()
    except GitHubAppError as exc:
        _log(str(exc), level="error")
        return 1

    parser = argparse.ArgumentParser(
        prog="sadoc",
        description="Sadoc - a nightly dependency update agent for your own GitHub repositories.",
        epilog="Run 'sadoc <command> --help' for command specific options.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument("--config", default=None)
    parser.add_argument("--db", default=None)
    parser.add_argument("--dry-run", action="store_true", help="never push or open PRs")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="detect outdated dependencies")
    p_scan.set_defaults(func=cmd_scan)

    p_scope = sub.add_parser("scope", help="show scope decisions")
    p_scope.add_argument("--verbose", action="store_true")
    p_scope.set_defaults(func=cmd_scope)

    p_serve = sub.add_parser("serve", help="process the persistent work queue and serve the UI")
    p_serve.add_argument(
        "--host",
        default=None,
        help="address to bind the status UI (overrides [service].ui_host)",
    )
    p_serve.add_argument(
        "--port",
        type=int,
        default=None,
        help="port for the status UI, 0 for an ephemeral port (overrides [service].ui_port)",
    )
    p_serve.add_argument(
        "--no-ui",
        action="store_true",
        help="run the service queue without starting the web UI",
    )
    p_serve.set_defaults(func=cmd_serve)

    p_run = sub.add_parser("run", help="run the pipeline")
    p_run.add_argument("--repo", default=None)
    p_run.add_argument("--max-prs", type=int, default=None)
    p_run.add_argument(
        "--deadline",
        type=float,
        default=None,
        help="epoch seconds after which no new repository is started",
    )
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=cmd_run)

    guard = sub.add_parser(
        "check-malware", help="check tracked update targets for confirmed malware"
    )
    guard.set_defaults(func=cmd_check_malware)

    p_mon = sub.add_parser("monitor", help="watch open PRs")
    p_mon.add_argument("--json", action="store_true")
    p_mon.add_argument(
        "--deadline",
        type=float,
        default=None,
        help="epoch seconds after which no further PR is examined",
    )
    p_mon.set_defaults(func=cmd_monitor)

    p_rem = sub.add_parser("remind", help="email about unattended PRs")
    p_rem.add_argument("--json", action="store_true")
    p_rem.set_defaults(func=cmd_remind)

    p_doc = sub.add_parser("doctor", help="check the default branch and fix what is broken")
    p_doc.add_argument("--repo", default=None)
    p_doc.add_argument("--json", action="store_true")
    p_doc.set_defaults(func=cmd_doctor)

    p_rel = sub.add_parser("releases", help="report which repositories owe a release")
    p_rel.add_argument("--repo", default=None)
    p_rel.add_argument("--notify", action="store_true", help="send the nudge by email")
    p_rel.add_argument("--verbose", action="store_true")
    p_rel.add_argument("--json", action="store_true")
    p_rel.set_defaults(func=cmd_releases)

    p_up = sub.add_parser("selfupdate", help="update Sadoc from the latest main branch")
    p_up.add_argument("--branch", default="main")
    p_up.set_defaults(func=cmd_selfupdate)

    p_rep = sub.add_parser("report", help="write a markdown digest")
    p_rep.add_argument("--out", default=None)
    p_rep.add_argument("--note", default="", help="a line to put at the top of the digest")
    p_rep.set_defaults(func=cmd_report)

    p_status = sub.add_parser("status", help="queue and PR status")
    paging = p_status.add_mutually_exclusive_group()
    paging.add_argument(
        "--queue-after", default="", metavar="KEY", help="continue after this job key"
    )
    paging.add_argument("--queue-page", type=int, default=1, help="page of 100 jobs (default: 1)")
    p_status.set_defaults(func=cmd_status)

    args = parser.parse_args()

    try:
        cfg = config_mod.load(args.config)
    except config_mod.ConfigError as exc:
        _log(f"the configuration is wrong: {exc}")
        return 1
    if args.db:
        cfg.state_db = Path(args.db)
    if args.dry_run:
        cfg.dry_run = True

    cfg.state_db.parent.mkdir(parents=True, exist_ok=True)
    cfg.workdir.mkdir(parents=True, exist_ok=True)
    cfg.report_dir.mkdir(parents=True, exist_ok=True)

    try:
        if (
            cfg.github_app_id
            and cfg.allow_containers
            and args.command in {"run", "monitor", "doctor", "remind", "serve"}
            and os.environ.get("SADOC_HOST_RECIPES") != "1"
            and len(container_runtime_command(cfg.container_runtime)) == 1
        ):
            raise PiError("GitHub App jobs with containers require SADOC_PODMAN_USER")
        app = (
            GitHubApp(cfg.github_app_id, cfg.owner, require_protected_key=cfg.allow_containers)
            if cfg.github_app_id
            else None
        )
        gh = Gh(app=app) if app else Gh()
    except (GhError, GitHubAppError, PiError) as exc:
        _log(str(exc))
        return 1
    state = State(cfg.state_db)
    try:
        if args.command in ("run", "monitor", "doctor"):
            try:
                workspaces.recover(cfg.workdir)
            except (OSError, workspaces.WorkspaceError) as exc:
                _log(f"could not clean disposable checkouts: {exc}", level="error")
                return 1
        return args.func(args, cfg, gh, state)
    except RestartRequested:
        pass
    except GitHubAppError as exc:
        _log(str(exc), level="error")
        return 1
    finally:
        state.close()
    try:
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
    except OSError as exc:
        _log(f"could not restart Sadoc: {exc}", level="error")
        return 1


if __name__ == "__main__":
    sys.exit(main())
