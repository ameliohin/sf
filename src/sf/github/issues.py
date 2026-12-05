"""Issue-side GitHub writes: labels, the status block, permission checks (ARCHITECTURE.md §3)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from sf.github.client import GitHubClient
from sf.github.errors import GitHubError

STATUS_START = "<!-- sf:status -->"
STATUS_END = "<!-- /sf:status -->"
_STATUS_BLOCK = re.compile(re.escape(STATUS_START) + r".*?" + re.escape(STATUS_END), re.DOTALL)

STATE_PREFIX = "sf:state/"
LABEL_COLORS = {
    "sf:feature": ("0e8a16", "Software Factory: feature to plan"),
    "sf:task": ("1d76db", "Software Factory: task to deliver"),
    "sf:human": ("fbca04", "Software Factory: waiting on a human"),
    "sf:paused": ("d93f0b", "Software Factory won't act until removed"),
    "sf:risk/low": ("c2e0c6", "Software Factory: low risk"),
    "sf:risk/high": ("b60205", "Software Factory: high risk"),
}
STATE_COLOR = "c5def5"
WRITE_PERMISSIONS = frozenset({"admin", "maintain", "write"})


def replace_status_block(body: str | None, block: str) -> str:
    """Put `block` (with markers) in place of the existing one, or append it."""
    body = body or ""
    if _STATUS_BLOCK.search(body):
        return _STATUS_BLOCK.sub(lambda _: block, body, count=1)
    return f"{body.rstrip()}\n\n{block}\n" if body.strip() else f"{block}\n"


class Issues:
    def __init__(self, gh: GitHubClient, repo: str) -> None:
        self.gh = gh
        self.repo = repo
        self._known_labels: set[str] | None = None

    async def get(self, number: int) -> dict[str, Any]:
        return (await self.gh.get(f"/repos/{self.repo}/issues/{number}")).data

    async def ensure_label(self, name: str) -> None:
        if self._known_labels is None:
            labels = await self.gh.get_all(f"/repos/{self.repo}/labels")
            self._known_labels = {label["name"] for label in labels}
        if name in self._known_labels:
            return
        color, description = LABEL_COLORS.get(name, (STATE_COLOR, "Software Factory state"))
        try:
            await self.gh.post(
                f"/repos/{self.repo}/labels",
                {"name": name, "color": color, "description": description},
            )
        except GitHubError as exc:
            if exc.status != 422:  # 422: created meanwhile
                raise
        self._known_labels.add(name)

    async def add_labels(self, issue: dict[str, Any], labels: list[str]) -> None:
        current = {lbl["name"] for lbl in issue.get("labels", [])}
        missing = [label for label in labels if label not in current]
        for label in missing:
            await self.ensure_label(label)
        if missing:
            await self.gh.post(
                f"/repos/{self.repo}/issues/{issue['number']}/labels", {"labels": missing}
            )

    async def remove_label(self, issue: dict[str, Any], label: str) -> None:
        if label not in {lbl["name"] for lbl in issue.get("labels", [])}:
            return
        try:
            await self.gh.request(
                "DELETE",
                f"/repos/{self.repo}/issues/{issue['number']}/labels/{quote(label, safe='')}",
            )
        except GitHubError as exc:
            if exc.status != 404:
                raise

    async def set_state_label(self, issue: dict[str, Any], label: str) -> None:
        """Make `label` the only `sf:state/*` label on the issue."""
        number = issue["number"]
        current = {lbl["name"] for lbl in issue.get("labels", [])}
        for stale in sorted(n for n in current if n.startswith(STATE_PREFIX) and n != label):
            try:
                await self.gh.request(
                    "DELETE", f"/repos/{self.repo}/issues/{number}/labels/{quote(stale, safe='')}"
                )
            except GitHubError as exc:
                if exc.status != 404:
                    raise
        if label not in current:
            await self.ensure_label(label)
            await self.gh.post(f"/repos/{self.repo}/issues/{number}/labels", {"labels": [label]})

    async def set_status_block(self, issue: dict[str, Any], block: str) -> bool:
        """Rewrite the status block if it changed. Returns True when the body was updated."""
        body = issue.get("body") or ""
        new_body = replace_status_block(body, block)
        if new_body == body:
            return False
        await self.gh.request(
            "PATCH", f"/repos/{self.repo}/issues/{issue['number']}", json={"body": new_body}
        )
        return True

    async def comment(self, number: int, body: str) -> dict[str, Any]:
        return await self.gh.post(f"/repos/{self.repo}/issues/{number}/comments", {"body": body})

    async def can_write(self, user: str) -> bool:
        if user.endswith("[bot]"):
            return False
        try:
            data = (await self.gh.get(f"/repos/{self.repo}/collaborators/{user}/permission")).data
        except GitHubError as exc:
            if exc.status == 404:
                return False
            raise
        return data.get("permission") in WRITE_PERMISSIONS

    async def labeled_by(self, number: int, label: str) -> str | None:
        """Who added `label` most recently, from the issue's events."""
        events = await self.gh.get_all(f"/repos/{self.repo}/issues/{number}/events")
        for event in reversed(events):
            if event.get("event") == "labeled" and event.get("label", {}).get("name") == label:
                return (event.get("actor") or {}).get("login")
        return None
