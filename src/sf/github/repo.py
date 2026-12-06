"""Repository-side GitHub writes: branches, files, pull requests, check runs.

Commits go through the contents API, so they are made (and signed) by the App and
no token ever reaches a git process or a workspace.
"""

from __future__ import annotations

import base64
from typing import Any
from urllib.parse import quote

from sf.github.client import GitHubClient
from sf.github.errors import GitHubError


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

    async def create_check_run(
        self,
        *,
        name: str,
        sha: str,
        conclusion: str,
        title: str,
        summary: str,
        text: str | None = None,
        annotations: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        output: dict[str, Any] = {"title": title, "summary": summary}
        if text:
            output["text"] = text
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
