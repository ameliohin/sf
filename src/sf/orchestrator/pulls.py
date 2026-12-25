"""Pull requests people opened (ARCHITECTURE.md §6.1): not a spec, plan or task PR.

They go through the same code gate as the agents' work, reviewed on their own screen in
the factory, with one difference: no spec or plan gate came before them, so a human
approval is always required. When the gate passes and CI is green, SF merges, pinned to
the approved head, like every other change.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb
from pydantic import BaseModel

from sf.db import Pool
from sf.gate.evaluator import Verdict
from sf.gate.keeper import Gatekeeper
from sf.gate.store import AccountDirectory, Item, SnapshotStore
from sf.github.repo import Repo
from sf.jobs.queue import Job
from sf.orchestrator.inbox import pull_url

log = logging.getLogger(__name__)

CI_OK = ("success", "neutral", "skipped")


class Pull(BaseModel):
    repo: str
    number: int
    title: str
    author: str | None
    url: str
    head_sha: str
    head_ref: str
    state: str
    data: dict[str, Any]
    opened_at: datetime
    updated_at: datetime

    @property
    def item(self) -> Item:
        return Item(repo=self.repo, gate="code", pr=self.number)


class PullStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def upsert(self, repo: str, pr: dict[str, Any]) -> Pull:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO pulls (repo, number, title, author, url, head_sha, head_ref, state)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, 'open')"
                " ON CONFLICT (repo, number) DO UPDATE SET title = EXCLUDED.title,"
                " url = EXCLUDED.url, head_sha = EXCLUDED.head_sha,"
                " head_ref = EXCLUDED.head_ref, state = 'open', updated_at = now()"
                " RETURNING *",
                (repo, pr["number"], pr.get("title") or "", (pr.get("user") or {}).get("login"),
                 pr.get("html_url") or "", pr["head"]["sha"], pr["head"].get("ref") or ""),
            )  # fmt: skip
            row = await cur.fetchone()
        assert row is not None
        return Pull.model_validate(row)

    async def get(self, repo: str, number: int) -> Pull | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM pulls WHERE repo = %s AND number = %s", (repo, number)
            )
            row = await cur.fetchone()
        return Pull.model_validate(row) if row else None

    async def with_number(self, number: int) -> list[Pull]:
        """Every repo's pull request with this number (old links had no repo in them)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM pulls WHERE number = %s ORDER BY repo", (number,)
            )
            rows = await cur.fetchall()
        return [Pull.model_validate(r) for r in rows]

    async def recent(self, *, repo: str | None = None, limit: int = 50) -> list[Pull]:
        """Open pulls first, then the latest merged or closed ones; of one repo or all."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM pulls WHERE %s::text IS NULL OR repo = %s"
                " ORDER BY (state = 'open') DESC, updated_at DESC LIMIT %s",
                (repo, repo, limit),
            )
            rows = await cur.fetchall()
        return [Pull.model_validate(r) for r in rows]

    async def open(self) -> list[Pull]:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM pulls WHERE state = 'open' ORDER BY number")
            rows = await cur.fetchall()
        return [Pull.model_validate(r) for r in rows]

    async def update(self, pull: Pull, *, state: str | None = None, **data: Any) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE pulls SET state = COALESCE(%s, state), data = data || %s,"
                " updated_at = now() WHERE repo = %s AND number = %s",
                (state, Jsonb(data), pull.repo, pull.number),
            )


def packages_of(files: list[dict[str, Any]]) -> list[str]:
    """The package directories a change touches, as the owners' globs see them: the
    first two path segments (`apps/web`), or `.` for top-level files."""
    paths = [f["filename"] for f in files] + [
        f["previous_filename"] for f in files if f.get("previous_filename")
    ]
    return sorted({"/".join(p.split("/")[:2]) if "/" in p else "." for p in paths}) or ["."]


def gate_data(verdict: Verdict, head: str) -> dict[str, Any]:
    """What the screens and the inbox need from a verdict."""
    waiting = verdict.waiting
    return {"sha": head, "approved": verdict.approved, "title": verdict.title(),
            "summary": verdict.summary(), "waiting": [r.label for r in waiting],
            "waiting_people": sorted({p for r in waiting for p in r.people}),
            "changes_requested": verdict.changes_requested}  # fmt: skip


class PullFlow:
    def __init__(
        self,
        pulls: PullStore,
        repos: Callable[[str], Repo],
        gatekeeper: Gatekeeper,
        snapshots: SnapshotStore,
        directory: Callable[[], AccountDirectory],
        ui_url: str | None = None,
    ) -> None:
        self.pulls = pulls
        self.repos = repos
        self.gatekeeper = gatekeeper
        self.snapshots = snapshots
        self.directory = directory
        self.ui_url = ui_url

    def page_url(self, repo: str, number: int) -> str | None:
        return f"{self.ui_url.rstrip('/')}{pull_url(repo, number)}" if self.ui_url else None

    async def author(self, login: str | None) -> str | None:
        """The factory user behind a GitHub login: they never approve their own change."""
        if not login:
            return None
        found = sorted(await self.directory().members(f"@{login}"))
        return found[0] if found else None

    async def review(self, job: Job) -> dict[str, Any]:
        """`pr.review` on a person's PR: snapshot it, evaluate the gate on the head commit,
        and merge when it passes and CI is green."""
        p = job.payload
        repo = self.repos(p["repo"])
        pr = await repo.pull(p["number"])
        if pr.get("state") != "open":
            return {"ignored": "closed"}
        if (pr.get("base") or {}).get("ref") not in (None, "main"):
            return {"ignored": "not into main"}
        pull = await self.pulls.upsert(p["repo"], pr)
        head = pull.head_sha
        files = await repo.pull_files(pull.number)
        runs = await repo.all_check_runs(head)
        await self.snapshots.save(pull.repo, pull.number, head, files=files, checks=[
            {"name": r["name"], "status": r.get("status"), "conclusion": r.get("conclusion"),
             "url": r.get("html_url") or r.get("details_url")} for r in runs
        ])  # fmt: skip
        verdict, _ = await self.gatekeeper.code_verdict(
            pull.item, head_sha=head, feature_owner=None,
            # A PR the factory opened for someone (the policy editor) is theirs.
            author=pull.data.get("opened_by") or await self.author(pull.author),
            packages=packages_of(files), files=files,
            agent="none", always_human=True,
        )  # fmt: skip
        await self.pulls.update(pull, gate=gate_data(verdict, head))
        theirs = [r for r in runs if not r["name"].startswith("sf/")]
        ci_done = all(r.get("status") == "completed" for r in theirs)
        ci_ok = ci_done and all(r.get("conclusion") in CI_OK for r in theirs)
        if not (verdict.approved and ci_ok):
            await self.gatekeeper.report(
                pull.repo, head, verdict, url=self.page_url(pull.repo, pull.number)
            )
            waiting = None if not verdict.approved else ("CI failed" if ci_done else "CI pending")
            return {"gate": verdict.title()} | ({"waiting": waiting} if waiting else {})
        url = self.page_url(pull.repo, pull.number)
        outcome = await self.gatekeeper.merge(pull.repo, pr, verdict, kind="pull", url=url)
        if not outcome.merged:
            await self.pulls.update(pull, merge=outcome.blocked or outcome.error)
            return {"gate": verdict.title(), "waiting": outcome.blocked or outcome.error}
        await self.pulls.update(pull, state="merged", merge_sha=outcome.merge_sha)
        return {"gate": verdict.title(), "merged": outcome.merge_sha}

    async def closed(self, job: Job) -> dict[str, Any]:
        """`pr.closed`: record how a person's PR ended."""
        p = job.payload
        pull = await self.pulls.get(p["repo"], p["number"])
        if pull is None:
            return {"ignored": "not a tracked pull request"}
        if pull.state == "merged":
            return {"ignored": "already merged"}
        state = "merged" if p.get("merged") else "closed"
        await self.pulls.update(pull, state=state)
        return {"state": state}
