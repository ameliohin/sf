"""Repository-side GitHub writes: branches, files, pull requests, check runs.

Commits go through the contents API, so they are made (and signed) by the App and
no token ever reaches a git process or a workspace.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from sf.github.client import GitHubClient
from sf.github.errors import GitHubError


@dataclass
class FileChange:
    content: bytes
    mode: str = "100644"  # "100755" executable, "120000" symlink (content = target)


class Repo:
    def __init__(self, gh: GitHubClient, repo: str) -> None:
        self.gh = gh
        self.repo = repo
        self.base = f"/repos/{repo}"

    # ---- branches and files ----------------------------------------------------------

    async def branch_sha(self, branch: str) -> str | None:
        try:
            page = await self.gh.get(f"{self.base}/git/ref/heads/{quote(branch)}")
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        return page.data["object"]["sha"]

    async def create_branch(self, branch: str, sha: str) -> str:
        """Create `branch` at `sha`; an existing branch is left as it is. Returns its head."""
        try:
            await self.gh.post(f"{self.base}/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})
            return sha
        except GitHubError as exc:
            if exc.status != 422:  # 422: it exists
                raise
        head = await self.branch_sha(branch)
        if head is None:
            raise GitHubError(f"branch {branch} neither created nor found")
        return head

    async def file(self, path: str, ref: str) -> tuple[str, str] | None:
        """(text, blob sha) of `path` at `ref`, or None if it doesn't exist there."""
        try:
            page = await self.gh.get(f"{self.base}/contents/{quote(path)}", params={"ref": ref})
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        data = page.data
        if not isinstance(data, dict) or data.get("type") != "file":
            return None
        return base64.b64decode(data["content"]).decode(), data["sha"]

    async def put_file(self, path: str, *, branch: str, text: str, message: str) -> str | None:
        """Commit `text` to `path` on `branch` unless it's already there.

        Returns the new commit's sha, or None when nothing changed.
        """
        current = await self.file(path, branch)
        if current and current[0] == text:
            return None
        body: dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(text.encode()).decode(),
            "branch": branch,
        }
        if current:
            body["sha"] = current[1]
        page = await self.gh.request("PUT", f"{self.base}/contents/{quote(path)}", json=body)
        return page.data["commit"]["sha"]

    # ---- pull requests ---------------------------------------------------------------

    async def commit_files(
        self, branch: str, *, parent: str, files: dict[str, FileChange | None], message: str
    ) -> str:
        """Commit `files` (path → new content, None = delete) on top of `parent` and point
        `branch` at it, creating the branch if needed. Made through the Git Data API, so
        the commit is the App's and verified; no token ever reaches git."""
        base_tree = (await self.gh.get(f"{self.base}/git/commits/{parent}")).data["tree"]["sha"]
        tree: list[dict[str, Any]] = []
        for path, change in sorted(files.items()):
            if change is None:
                tree.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
                continue
            blob = await self.gh.post(
                f"{self.base}/git/blobs",
                {"content": base64.b64encode(change.content).decode(), "encoding": "base64"},
            )
            tree.append({"path": path, "mode": change.mode, "type": "blob", "sha": blob["sha"]})
        new_tree = await self.gh.post(
            f"{self.base}/git/trees", {"base_tree": base_tree, "tree": tree}
        )
        commit = await self.gh.post(
            f"{self.base}/git/commits",
            {"message": message, "tree": new_tree["sha"], "parents": [parent]},
        )
        if await self.branch_sha(branch) is None:
            await self.gh.post(
                f"{self.base}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit["sha"]}
            )
        else:
            await self.gh.request(
                "PATCH", f"{self.base}/git/refs/heads/{quote(branch)}",
                json={"sha": commit["sha"], "force": False},
            )  # fmt: skip
        return commit["sha"]

    async def pull(self, number: int) -> dict[str, Any]:
        return (await self.gh.get(f"{self.base}/pulls/{number}")).data

    async def find_pull(self, head: str, *, state: str = "open") -> dict[str, Any] | None:
        owner = self.repo.split("/")[0]
        pulls = await self.gh.get_all(
            f"{self.base}/pulls", params={"head": f"{owner}:{head}", "state": state}
        )
        return pulls[0] if pulls else None

    async def open_pull(self, *, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        """Open a PR from `head`, or return the one already open."""
        existing = await self.find_pull(head)
        if existing:
            return existing
        try:
            return await self.gh.post(
                f"{self.base}/pulls", {"head": head, "base": base, "title": title, "body": body}
            )
        except GitHubError as exc:
            if exc.status == 422 and (found := await self.find_pull(head)):
                return found  # opened meanwhile
            raise

    async def pull_files(self, number: int) -> list[dict[str, Any]]:
        return await self.gh.get_all(f"{self.base}/pulls/{number}/files")

    # ---- check runs ------------------------------------------------------------------

    async def check_runs(self, sha: str, name: str) -> list[dict[str, Any]]:
        page = await self.gh.get(
            f"{self.base}/commits/{sha}/check-runs", params={"check_name": name}
        )
        return page.data.get("check_runs", [])

    async def all_check_runs(self, sha: str) -> list[dict[str, Any]]:
        """The latest run of every check on a commit."""
        page = await self.gh.get(
            f"{self.base}/commits/{sha}/check-runs", params={"per_page": 100, "filter": "latest"}
        )
        return page.data.get("check_runs", [])

    async def check_annotations(self, run_id: int) -> list[dict[str, Any]]:
        return await self.gh.get_all(f"{self.base}/check-runs/{run_id}/annotations")

    async def job_log(self, job_id: int) -> str:
        """A GitHub Actions job's log (a check run's id is its job's id)."""
        data = await self.gh.download(f"{self.base}/actions/jobs/{job_id}/logs")
        return data.decode(errors="replace")

    # ---- deployments -----------------------------------------------------------------

    async def deployments(self, environment: str, *, per_page: int = 30) -> list[dict[str, Any]]:
        """The newest deployments to an environment, newest first."""
        page = await self.gh.get(
            f"{self.base}/deployments", params={"environment": environment, "per_page": per_page}
        )
        return page.data

    async def deployment_statuses(self, deployment_id: int) -> list[dict[str, Any]]:
        """A deployment's statuses, newest first."""
        page = await self.gh.get(
            f"{self.base}/deployments/{deployment_id}/statuses", params={"per_page": 100}
        )
        return page.data

    async def contains(self, sha: str, commit: str) -> bool:
        """Whether `sha` is `commit` or one of its ancestors."""
        if sha == commit:
            return True
        page = await self.gh.get(f"{self.base}/compare/{sha}...{commit}", params={"per_page": 1})
        return page.data.get("status") in ("identical", "ahead")

    async def report_check_run(
        self,
        *,
        name: str,
        sha: str,
        conclusion: str | None,
        title: str,
        summary: str,
        annotations: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Create the check run on `sha`, or update ours if it exists. No conclusion
        means still waiting (`in_progress`): pending, not failed."""
        output: dict[str, Any] = {"title": title, "summary": summary}
        if annotations:
            output["annotations"] = annotations[:50]  # the API's per-request limit
        body: dict[str, Any] = {"output": output}
        if conclusion is None:
            body["status"] = "in_progress"
        else:
            body |= {"status": "completed", "conclusion": conclusion}
        existing = await self.check_runs(sha, name)
        if existing:
            run = existing[0]
            if (
                run.get("conclusion") == conclusion
                and (run.get("output") or {}).get("summary") == summary
            ):
                return run  # nothing changed
            page = await self.gh.request("PATCH", f"{self.base}/check-runs/{run['id']}", json=body)
            return page.data
        return await self.gh.post(
            f"{self.base}/check-runs", {"name": name, "head_sha": sha, **body}
        )

    async def create_check_run(
        self,
        *,
        name: str,
        sha: str,
        conclusion: str,
        title: str,
        summary: str,
        annotations: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        output: dict[str, Any] = {"title": title, "summary": summary}
        if annotations:
            output["annotations"] = annotations[:50]  # the API's per-request limit
        return await self.gh.post(
            f"{self.base}/check-runs",
            {
                "name": name,
                "head_sha": sha,
                "status": "completed",
                "conclusion": conclusion,
                "output": output,
            },
        )

    # ---- reviews and merging ---------------------------------------------------------

    async def reviews(self, number: int) -> list[dict[str, Any]]:
        return await self.gh.get_all(f"{self.base}/pulls/{number}/reviews")

    async def post_review(
        self, number: int, *, sha: str, body: str, comments: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """A `COMMENT` review pinned to `sha`: as the PR's author the App can't approve
        or request changes; `sf/review` and `sf/approvals` carry the verdict."""
        return await self.gh.post(
            f"{self.base}/pulls/{number}/reviews",
            {"commit_id": sha, "event": "COMMENT", "body": body, "comments": comments},
        )

    async def review_comments(self, number: int, review_id: int) -> list[dict[str, Any]]:
        return await self.gh.get_all(f"{self.base}/pulls/{number}/reviews/{review_id}/comments")

    async def pull_comments(self, number: int) -> list[dict[str, Any]]:
        return await self.gh.get_all(f"{self.base}/pulls/{number}/comments")

    async def reply_to_review_comment(self, number: int, comment_id: int, body: str) -> None:
        await self.gh.post(
            f"{self.base}/pulls/{number}/comments/{comment_id}/replies", {"body": body}
        )

    async def request_reviewers(self, number: int, users: list[str]) -> None:
        if users:
            await self.gh.post(
                f"{self.base}/pulls/{number}/requested_reviewers", {"reviewers": users}
            )

    async def auto_merge_disabled_by(self, number: int) -> str | None:
        """Who last turned auto-merge off, from the PR's timeline (None if nobody).

        When GitHub turns it off itself (the PR was closed, the base changed), the
        event's actor is whoever enabled it: for us, the App."""
        events = await self.gh.get_all(f"{self.base}/issues/{number}/timeline")
        for event in reversed(events):
            if event.get("event") == "auto_merge_disabled":
                return (event.get("actor") or {}).get("login")
        return None

    async def merge(self, number: int, sha: str, method: str = "squash") -> str | None:
        """Merge through the API, which enforces the same rules as the button. Only for
        when auto-merge can't be enabled because the PR is already mergeable. `sha`
        pins the head: a newer push makes the merge fail. Returns an error, or None."""
        try:
            await self.gh.request(
                "PUT", f"{self.base}/pulls/{number}/merge",
                json={"sha": sha, "merge_method": method},
            )  # fmt: skip
        except GitHubError as exc:
            return str(exc)
        return None

    async def enable_auto_merge(self, node_id: str, method: str = "SQUASH") -> str | None:
        """Turn on auto-merge: GitHub merges once every rule passes. SF never merges
        itself (§6.1). Returns an error message, or None on success."""
        data = await self.gh.post(
            "/graphql",
            {
                "query": "mutation($id: ID!, $method: PullRequestMergeMethod!) {"
                " enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: $method})"
                " { pullRequest { number } } }",
                "variables": {"id": node_id, "method": method},
            },
        )
        errors = (data or {}).get("errors")
        return "; ".join(e.get("message", "?") for e in errors) if errors else None
