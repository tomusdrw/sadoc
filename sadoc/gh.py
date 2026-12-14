"""Thin, typed wrapper around the `gh` CLI.

Everything goes through `gh api` / `gh <cmd> --json` so we get structured data
without re-implementing GitHub's REST surface.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from urllib.parse import quote

from . import sanitize
from .github_app import GitHubApp

_PR_SIGNATURE = "Opened by [Sadoc](https://github.com/tomusdrw/sadoc)."


class GhError(RuntimeError):
    pass


# The API says this when a repository has no commits at all.
_EMPTY_REPO_MARKERS = (
    "Git Repository is empty",
    "This repository is empty",
)


def is_empty_repository(error: Exception) -> bool:
    """Is this error just an empty repository?

    An empty repository is not a failure - there is simply nothing in it to
    look after. It should not be reported as a problem.
    """
    text = str(error)
    return any(marker in text for marker in _EMPTY_REPO_MARKERS)


def is_missing_repository(error: Exception) -> bool:
    """Is this error just a repository that is not there any more?

    A repository can be deleted or renamed between listing it and asking about
    it. That is not a failure either.
    """
    text = str(error)
    return "HTTP 404" in text or '"Not Found"' in text


def is_unusable_repository(error: Exception) -> bool:
    """Empty, gone, or otherwise nothing to work with."""
    return is_empty_repository(error) or is_missing_repository(error)


@dataclass
class Gh:
    binary: str = "gh"
    app: GitHubApp | None = None

    def __post_init__(self) -> None:
        if shutil.which(self.binary) is None:
            raise GhError(f"{self.binary} not found on PATH")

    # ---------------------------------------------------------------- raw
    def _invoke(self, args: list[str], **kwargs) -> subprocess.CompletedProcess:
        if self.app:
            env = {**os.environ, "GH_TOKEN": self.app.token(), "GH_HOST": "github.com"}
            env.pop("GH_DEBUG", None)
            kwargs["env"] = env
        return subprocess.run([self.binary, *args], capture_output=True, text=True, **kwargs)

    def run(self, *args: str, check: bool = True, timeout: int = 300) -> str:
        proc = self._invoke(list(args), timeout=timeout)
        if check and proc.returncode != 0:
            raise GhError(
                f"gh {' '.join(args)} -> exit {proc.returncode}\n"
                f"stdout: {proc.stdout[:2000]}\nstderr: {proc.stderr[:2000]}"
            )
        return proc.stdout

    def run_status(self, *args: str, timeout: int = 120) -> tuple[int, str]:
        """Run a gh command and report the exit code instead of raising."""
        proc = self._invoke(list(args), timeout=timeout)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")

    def api(
        self,
        endpoint: str,
        method: str = "GET",
        check: bool = True,
        *,
        timeout: int | None = None,
        **params,
    ) -> object:
        """Call the GitHub REST or GraphQL API. `params` become query params for
        GET and body fields otherwise.

        Numbers and booleans use `gh api --field` so they are typed correctly
        (GraphQL rejects `"1"` for an Int variable); everything else uses
        `--raw-field` so strings stay strings.
        """
        args = ["api", endpoint]
        # `gh api` silently switches GET -> POST as soon as a field is added, so
        # the method has to be stated explicitly for reads.
        args += ["--method", method.upper()]
        for key, value in params.items():
            if value is None:
                continue
            if isinstance(value, bool):
                args += ["--field", f"{key}={str(value).lower()}"]
            elif isinstance(value, (int, float)):
                args += ["--field", f"{key}={value}"]
            elif isinstance(value, (list, dict)):
                args += ["--raw-field", f"{key}={json.dumps(value)}"]
            else:
                args += ["--raw-field", f"{key}={value}"]
        options = {} if timeout is None else {"timeout": timeout}
        out = self.run(*args, check=check, **options)
        if not out.strip():
            return {}
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return out

    def api_paginate(self, endpoint: str, limit: int = 1000, **params) -> list:
        """GET a list endpoint, following pagination up to `limit` items."""
        items: list = []
        page = 1
        while len(items) < limit:
            params = dict(params)
            params["per_page"] = min(100, limit - len(items))
            params["page"] = page
            batch = self.api(endpoint, **params)
            if not isinstance(batch, list) or not batch:
                break
            items.extend(batch)
            if len(batch) < params["per_page"]:
                break
            page += 1
        return items[:limit]

    def api_json(self, endpoint: str, **params) -> object:
        """GET with Accept: application/vnd.github+json (needed for some previews)."""
        out = self.run(
            "api",
            endpoint,
            "-H",
            "Accept: application/vnd.github+json",
            *[f"{k}={v}" for k, v in params.items() if v is not None],
        )
        return json.loads(out) if out.strip() else {}

    @cached_property
    def app_commit_identity(self) -> tuple[str, str]:
        """Resolve the bot account's Git author and committer identity."""
        if self.app is None:
            raise GhError("a GitHub App installation is required for the bot identity")
        login = self.app.bot_login()
        user = self.api(f"users/{quote(login, safe='')}")
        user_id = user.get("id") if isinstance(user, dict) else None
        if type(user_id) is not int or user_id <= 0 or user.get("login") != login:
            raise GhError("GitHub did not return the expected bot account")
        return login, f"{user_id}+{login}@users.noreply.github.com"

    # ------------------------------------------------------------- repos
    def my_repos(self, limit: int | None = 500, owner: str | None = None) -> list[dict]:
        """Repos visible to the authenticated user, or an owner's repos."""
        if self.app:
            if owner and owner.casefold() != self.app.owner.casefold():
                return []
            repos = []
            page = 1
            while limit is None or len(repos) < limit:
                batch = self.api("installation/repositories", per_page=100, page=page)
                for repo in batch["repositories"]:
                    repos.append(
                        {
                            "name": repo["name"],
                            "owner": repo["owner"],
                            "isArchived": repo["archived"],
                            "isFork": repo["fork"],
                            "pushedAt": repo["pushed_at"],
                            "defaultBranchRef": {"name": repo["default_branch"]},
                        }
                    )
                if len(batch["repositories"]) < 100:
                    break
                page += 1
            return repos[:limit]
        args = ["repo", "list"]
        if owner:
            args.append(owner)
        args += [
            "--json",
            "name,isArchived,isFork,visibility,pushedAt,updatedAt,"
            "defaultBranchRef,primaryLanguage,owner,url",
        ]
        batch_limit = 500 if limit is None else limit
        while True:
            repos = json.loads(self.run(*args, "--limit", str(batch_limit)))
            if limit is not None or len(repos) < batch_limit:
                return repos
            batch_limit *= 2

    def repo_info(self, owner: str, repo: str) -> dict:
        return self.api(f"repos/{owner}/{repo}")

    def latest_external_push(self, repo: str, is_tracked: Callable[[str | int], bool]) -> str:
        """Find the newest non-Sadoc activity in a bounded, newest-first window."""
        bot = self.app.bot_login() if self.app else None
        activities = self.api(f"repos/{repo}/activity", per_page=100, timeout=12)
        merges = None
        for event in activities:
            if bot and (event.get("actor") or {}).get("login") == bot:
                continue
            ref = event["ref"]
            # GitHub stages queued merges on temporary refs. Count the actual
            # base-branch merge below when it belongs to someone else's PR.
            if ref.startswith("refs/heads/gh-readonly-queue/"):
                continue
            if ref.startswith("refs/heads/") and is_tracked(ref.removeprefix("refs/heads/")):
                continue
            if event["activity_type"] in {"pr_merge", "merge_queue_merge"}:
                # The event names the base branch, even for a human merging our PR.
                # Resolve all recent merges in one request, including squash merges.
                if merges is None:
                    pulls = self.api(
                        f"repos/{repo}/pulls",
                        state="closed",
                        sort="updated",
                        direction="desc",
                        per_page=100,
                        timeout=12,
                    )
                    merges = {
                        pr["merge_commit_sha"]: pr
                        for pr in pulls
                        if pr.get("merged_at") and pr.get("merge_commit_sha")
                    }
                pr = merges.get(event["after"])
                if pr is None:
                    return ""
                if is_tracked(pr["number"]) or (bot and (pr.get("user") or {}).get("login") == bot):
                    continue
            return event["timestamp"]
        return ""

    def repo_tree(self, owner: str, repo: str, branch: str) -> list[dict]:
        """The files in a repository at a branch.

        The branch is resolved to a commit first: the tree endpoint does not
        always resolve a branch name on its own. An empty repository has no tree
        at all, which is not an error - there is simply nothing in it.
        """
        sha = branch
        try:
            commit = self.api(f"repos/{owner}/{repo}/commits/{branch}")
            if isinstance(commit, dict) and commit.get("sha"):
                sha = commit["sha"]
        except Exception as exc:  # noqa: BLE001
            if is_unusable_repository(exc):
                return []
            # The commit lookup fails on some repositories that do have
            # content; the tree endpoint is the better judge.
        try:
            data = self.api(f"repos/{owner}/{repo}/git/trees/{sha}?recursive=1")
        except Exception as exc:  # noqa: BLE001
            if is_unusable_repository(exc):
                return []
            raise
        return data.get("tree", []) if isinstance(data, dict) else []

    def file_text(self, owner: str, repo: str, path: str, ref: str | None = None) -> str:
        endpoint = f"repos/{owner}/{repo}/contents/{path}"
        if ref:
            endpoint += f"?ref={ref}"
        data = self.api(endpoint)
        if not isinstance(data, dict) or "content" not in data:
            raise GhError(f"cannot read {owner}/{repo}:{path}")
        import base64

        return base64.b64decode(data["content"]).decode("utf-8", "replace")

    def default_branch(self, owner: str, repo: str) -> str:
        info = self.repo_info(owner, repo)
        return info.get("default_branch") or "main"

    # -------------------------------------------------------------- prs
    def open_pr(
        self,
        owner: str,
        repo: str,
        title: str,
        body: str,
        head: str,
        base: str,
        draft: bool = False,
        labels: list[str] | None = None,
    ) -> dict:
        title = sanitize.scrub_text(title)
        body = sanitize.scrub_text(body, preserve_formatting=True)
        if sanitize.contains_leak(title) or sanitize.contains_leak(body):
            raise GhError("pull request text contains internal detail")
        body = f"{body}\n\n{_PR_SIGNATURE}" if body else _PR_SIGNATURE
        if self.app:
            pr = self.api(
                f"repos/{owner}/{repo}/pulls",
                method="POST",
                title=title,
                body=body,
                head=head,
                base=base,
                draft=draft,
            )
            if labels:
                self.add_labels(owner, repo, pr["number"], labels)
            return {"url": pr["html_url"], "raw": json.dumps(pr)}

        args = [
            "pr",
            "create",
            "--repo",
            f"{owner}/{repo}",
            "--title",
            title,
            "--body",
            body,
            "--head",
            head,
            "--base",
            base,
        ]
        if draft:
            args.append("--draft")
        for label in labels or []:
            args += ["--label", label]
        out = self.run(*args, timeout=180)
        url = next((line.strip() for line in out.splitlines() if "http" in line), "")
        return {"url": url, "raw": out}

    def pr_status(self, owner: str, repo: str, number: int) -> str:
        state = (
            self.run(
                "pr",
                "view",
                str(number),
                "--repo",
                f"{owner}/{repo}",
                "--json",
                "state",
                "--jq",
                ".state",
                timeout=12,
            )
            .strip()
            .lower()
        )
        if state not in {"open", "merged", "closed"}:
            raise GhError("unexpected pull request state")
        return state

    def pr_view(self, owner: str, repo: str, number: int) -> dict:
        out = self.run(
            "pr",
            "view",
            str(number),
            "--repo",
            f"{owner}/{repo}",
            "--json",
            "number,title,url,state,isDraft,mergeable,mergeStateStatus,"
            "reviewDecision,statusCheckRollup,headRefName,headRefOid,baseRefName,"
            "labels,author,createdAt,updatedAt",
        )
        return json.loads(out)

    def pr_list(self, owner: str, repo: str, state: str = "open") -> list[dict]:
        out = self.run(
            "pr",
            "list",
            "--repo",
            f"{owner}/{repo}",
            "--state",
            state,
            "--limit",
            "100",
            "--json",
            "number,title,url,headRefName,isDraft,labels,mergeable,createdAt",
        )
        return json.loads(out)

    def pr_checks(self, owner: str, repo: str, number: int) -> list[dict]:
        out = self.run(
            "pr",
            "checks",
            str(number),
            "--repo",
            f"{owner}/{repo}",
            "--json",
            "name,state,bucket,link,workflow",
            check=False,
        )
        try:
            return json.loads(out or "[]")
        except json.JSONDecodeError:
            return []

    def pr_checks_for_commit(self, owner: str, repo: str, sha: str) -> list[dict]:
        """The checks that ran for one specific commit.

        `gh pr checks` reports the checks of the *pull request*, which after a
        new push still include the previous (failed) run. Reading those would
        make the bot act on stale results.
        """
        commit = f"repos/{owner}/{repo}/commits/{sha}"
        runs = self.run(
            "api",
            f"{commit}/check-runs?per_page=100",
            "--method",
            "GET",
            "--paginate",
            "--jq",
            ".check_runs[] | @json",
        )
        out = []
        for line in runs.splitlines():
            run = json.loads(line)
            conclusion = (run.get("conclusion") or "").lower()
            status = (run.get("status") or "").lower()
            if conclusion == "success":
                bucket = "pass"
            elif conclusion in (
                "failure",
                "timed_out",
                "action_required",
                "startup_failure",
                "stale",
            ):
                bucket = "fail"
            elif conclusion == "cancelled":
                bucket = "cancel"
            elif conclusion in ("skipped", "neutral"):
                bucket = "skipping"
            else:
                bucket = "pending"
            out.append(
                {
                    "name": run.get("name"),
                    "bucket": bucket,
                    "link": run.get("details_url"),
                    "workflow": (run.get("app") or {}).get("slug"),
                    "state": conclusion or status,
                }
            )
        # Commit statuses (for example an external CI provider) are separate
        # from check runs. The combined endpoint returns the latest per context.
        statuses = self.run(
            "api",
            f"{commit}/status?per_page=100",
            "--method",
            "GET",
            "--paginate",
            "--jq",
            ".statuses[] | @json",
        )
        for line in statuses.splitlines():
            context = json.loads(line)
            state = context.get("state")
            out.append(
                {
                    "name": context.get("context"),
                    "bucket": {"success": "pass", "failure": "fail", "error": "fail"}.get(
                        state, "pending"
                    ),
                    "link": context.get("target_url"),
                    "state": state,
                }
            )
        return out

    def pr_checks_watch(
        self, owner: str, repo: str, number: int, interval: int = 20, fail_fast: bool = True
    ) -> tuple[int, str]:
        args = [
            "pr",
            "checks",
            str(number),
            "--repo",
            f"{owner}/{repo}",
            "--watch",
            "--interval",
            str(interval),
        ]
        if fail_fast:
            args.append("--fail-fast")
        proc = self._invoke(args)
        return proc.returncode, (proc.stdout + proc.stderr)

    def close_malware_pr(self, owner, repo, number, reason):
        body = sanitize.scrub_text(reason)
        if sanitize.contains_leak(body):
            raise GhError("pull request comment contains internal detail")
        self.run("pr", "close", str(number), "--repo", f"{owner}/{repo}", "--comment", body)

    def pr_merge(
        self, owner: str, repo: str, number: int, method: str = "squash", delete_branch: bool = True
    ) -> str:
        """Merge a pull request.

        `gh pr merge` takes a strategy flag (-s/--squash, -m/--merge,
        -r/--rebase), not a --merge-method option.
        """
        flag = {"squash": "--squash", "merge": "--merge", "rebase": "--rebase"}.get(
            method, "--squash"
        )
        args = ["pr", "merge", str(number), "--repo", f"{owner}/{repo}", flag]
        if delete_branch:
            args.append("--delete-branch")
        return self.run(*args, timeout=300)

    # ---------------------------------------------------------- reviews
    def pr_review_comments(self, owner: str, repo: str, number: int) -> list[dict]:
        return self.api_paginate(f"repos/{owner}/{repo}/pulls/{number}/comments")

    def pr_issue_comments(self, owner: str, repo: str, number: int) -> list[dict]:
        return self.api_paginate(f"repos/{owner}/{repo}/issues/{number}/comments")

    def pr_comment(self, owner: str, repo: str, number: int, body: str) -> dict:
        """Post a comment on a pull request."""
        return self.api(f"repos/{owner}/{repo}/issues/{number}/comments", method="POST", body=body)

    def comment_reaction(
        self, owner: str, repo: str, comment_id: int, kind: str, content: str = "+1"
    ) -> dict:
        """React to an inline review comment or a top-level issue comment."""
        resource = {"inline": "pulls", "issue": "issues"}[kind]
        return self.api(
            f"repos/{owner}/{repo}/{resource}/comments/{comment_id}/reactions",
            method="POST",
            content=content,
        )

    def pr_reviews(self, owner: str, repo: str, number: int) -> list[dict]:
        return self.api_paginate(f"repos/{owner}/{repo}/pulls/{number}/reviews")

    def pr_review_threads(self, owner: str, repo: str, number: int) -> list[dict]:
        """GraphQL review threads with resolution state (needed to know whether
        a comment is still outstanding)."""
        query = """
        query($owner:String!, $repo:String!, $number:Int!) {
          repository(owner:$owner, name:$repo) {
            pullRequest(number:$number) {
              reviewThreads(first:100) {
                nodes {
                  id isResolved isOutdated
                  comments(first:20) { nodes { body path line author { login } } }
                }
              }
            }
          }
        }"""
        data = self.api(
            "graphql",
            method="POST",
            query=query,
            owner=owner,
            repo=repo,
            number=number,
        )
        try:
            nodes = data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
        except (KeyError, TypeError):
            return []
        return nodes

    def resolve_review_thread(self, owner: str, repo: str, thread_id: str) -> bool:
        mutation = """
        mutation($threadId:ID!) {
          resolveReviewThread(input:{threadId:$threadId}) {
            thread { id isResolved }
          }
        }"""
        data = self.api("graphql", method="POST", query=mutation, threadId=thread_id)
        thread = (data.get("data") or {}).get("resolveReviewThread") or {}
        return bool((thread.get("thread") or {}).get("isResolved"))

    def add_labels(self, owner: str, repo: str, number: int, labels: list[str]) -> None:
        if not labels:
            return
        # The endpoint wants an array, so the body has to be JSON.
        payload = json.dumps({"labels": list(labels)})
        proc = self._invoke(
            [
                "api",
                f"repos/{owner}/{repo}/issues/{number}/labels",
                "--method",
                "POST",
                "--input",
                "-",
            ],
            input=payload,
            timeout=60,
        )
        if proc.returncode != 0:
            raise GhError(f"could not add labels: {proc.stderr.strip()[:300]}")

    def create_label(
        self, owner: str, repo: str, name: str, color: str = "ededed", description: str = ""
    ) -> None:
        self.api(
            f"repos/{owner}/{repo}/labels",
            method="POST",
            check=False,
            name=name,
            color=color,
            description=description,
        )

    # ------------------------------------------------------------- runs
    def latest_run(
        self, owner: str, repo: str, branch: str, workflow: str | None = None
    ) -> dict | None:
        """The most recent workflow run on a branch, optionally for one workflow."""
        args = ["run", "list", "--repo", f"{owner}/{repo}", "--branch", branch, "--limit", "10"]
        if workflow:
            args += ["--workflow", workflow]
        args += [
            "--json",
            "databaseId,conclusion,status,workflowName,headBranch,url,createdAt",
        ]
        out = self.run(*args, check=False)
        try:
            runs = json.loads(out or "[]")
        except json.JSONDecodeError:
            return None
        if not runs:
            return None
        # Only a completed run tells us anything.
        for run in runs:
            if run.get("status") == "completed":
                return run
        return runs[0]

    def run_jobs(self, owner: str, repo: str, run_id: str) -> list[dict]:
        """The jobs of a workflow run, with their conclusions."""
        data = self.api(f"repos/{owner}/{repo}/actions/runs/{run_id}/jobs")
        if not isinstance(data, dict):
            return []
        return data.get("jobs", [])

    def _read_logs(self, args: list[str]) -> str:
        """A stalled log fetch must leave other runs and jobs available."""
        try:
            proc = self._invoke(args, timeout=120)
        except subprocess.TimeoutExpired:
            return ""
        if proc.returncode != 0:
            return ""
        return proc.stdout or ""

    def run_logs_failed(self, owner: str, repo: str, run_id: str, max_bytes: int = 40000) -> str:
        out = self._read_logs(["run", "view", run_id, "--repo", f"{owner}/{repo}", "--log-failed"])
        if len(out) > max_bytes:
            out = "...(truncated)...\n" + out[-max_bytes:]
        return out

    @staticmethod
    def failed_check_ids(checks: list[dict], *, jobs: bool = False) -> list[str]:
        """Distinct Actions IDs from the failed checks on a single revision."""
        pattern = r"/jobs?/(\d+)" if jobs else r"/runs/(\d+)"
        ids = []
        for check in checks:
            if check.get("bucket") in ("fail", "cancel"):
                match = re.search(pattern + r"(?=[/?#]|$)", check.get("link") or "")
                if match and match[1] not in ids:
                    ids.append(match[1])
        return ids

    def failed_job_ids(self, owner: str, repo: str, number: int) -> list[str]:
        """The ids of the failed jobs on a pull request."""
        return self.failed_check_ids(self.pr_checks(owner, repo, number), jobs=True)

    def job_logs(self, owner: str, repo: str, job_id: str) -> str:
        """The logs of a single job."""
        logs = self._read_logs(
            [
                "api",
                f"repos/{owner}/{repo}/actions/jobs/{job_id}/logs",
                "--allow-escape-sequences",
            ]
        )
        # Strip the ANSI escape sequences GitHub puts in the log.
        return re.sub(r"\x1b\[[0-9;]*m", "", logs)

    # ---------------------------------------------------------- workflow
    def action_latest_release(self, owner: str, repo: str) -> str | None:
        data = self.api(f"repos/{owner}/{repo}/releases/latest", check=False)
        if isinstance(data, dict) and data.get("tag_name"):
            return data["tag_name"]
        return None

    def rate_limit(self) -> dict:
        return self.api("rate_limit")
