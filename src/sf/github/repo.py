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

WRITE_PERMISSIONS = frozenset({"admin", "maintain", "write"})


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

    async def close_pull(self, number: int, comment: str) -> None:
        """Close a PR the factory gave up on, saying why. Already closed: nothing to do."""
        if (await self.pull(number))["state"] != "open":
            return
        await self.gh.post(f"{self.base}/issues/{number}/comments", {"body": comment})
        await self.gh.request("PATCH", f"{self.base}/pulls/{number}", json={"state": "closed"})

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

    async def compare(self, base: str, head: str) -> list[dict[str, Any]]:
        """The commits on `head` that aren't on `base`, oldest first (up to 250)."""
        page = await self.gh.get(f"{self.base}/compare/{base}...{head}")
        return list(page.data.get("commits", []))

    async def commit(self, sha: str) -> dict[str, Any]:
        return (await self.gh.get(f"{self.base}/commits/{sha}")).data

    async def branch_rules(self, branch: str) -> list[dict[str, Any]]:
        """The ruleset rules GitHub enforces on a branch ([] when none apply, or when the
        plan doesn't enforce rulesets on this repo)."""
        return await self.gh.get_all(f"{self.base}/rules/branches/{branch}")

    async def merge(self, number: int, sha: str, method: str = "squash") -> str | None:
        """Like `merge_at`, returning only the error (None when merged)."""
        return (await self.merge_at(number, sha, method))[1]

    async def merge_at(
        self, number: int, sha: str, method: str = "squash"
    ) -> tuple[str | None, str | None]:
        """Merge through the API, pinned to `sha`: a newer push makes the merge fail, so
        only what the gate approved can land (§6.1). GitHub still enforces the ruleset
        (CI and `sf/gate`). Returns (the merge commit, None) or (None, the error)."""
        try:
            page = await self.gh.request(
                "PUT", f"{self.base}/pulls/{number}/merge",
                json={"sha": sha, "merge_method": method},
            )  # fmt: skip
        except GitHubError as exc:
            return None, str(exc)
        return (page.data or {}).get("sha"), None
