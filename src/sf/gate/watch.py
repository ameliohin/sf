"""Watching `main` (ARCHITECTURE.md §6.6, §8.4).

Every commit on `main` must be one SF merged itself, after a passing gate on the same
head. Anything else is a **foreign commit**: it is recorded, raised to the admins, and SF
stops merging into the repo until an admin acknowledges it. With `main_protection:
ruleset`, the watch also checks that GitHub still enforces the ruleset: if it disappears
(a plan downgrade, a deleted ruleset), merging stops too. SF never silently drops to
unprotected mode.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

import yaml
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from sf.db import Pool
from sf.github.errors import GitHubError
from sf.github.repo import Repo
from sf.jobs.queue import Job

from .keeper import CHECK_NAME
from .store import MergeLog

log = logging.getLogger(__name__)

CONFIG_PATH = ".factory/config.yaml"
Protection = Literal["ruleset", "unprotected"]


class ForeignCommit(BaseModel):
    repo: str
    sha: str
    message: str
    author: str | None
    seen_at: datetime
    acknowledged_by: str | None = None
    acknowledged_at: datetime | None = None


class ForeignCommitStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def record(self, repo: str, sha: str, *, message: str, author: str | None) -> bool:
        """Record a foreign commit; False if it was already known."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO foreign_commits (repo, sha, message, author) VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (repo, sha) DO NOTHING RETURNING sha",
                (repo, sha, message, author),
            )
            return await cur.fetchone() is not None

    async def unacknowledged(self, repo: str | None = None) -> list[ForeignCommit]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM foreign_commits WHERE acknowledged_at IS NULL"
                " AND (%(repo)s::text IS NULL OR repo = %(repo)s) ORDER BY seen_at",
                {"repo": repo},
            )
            rows = await cur.fetchall()
        return [ForeignCommit.model_validate(r) for r in rows]

    async def recent(self, *, limit: int = 50) -> list[ForeignCommit]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM foreign_commits ORDER BY seen_at DESC LIMIT %s", (limit,)
            )
            rows = await cur.fetchall()
        return [ForeignCommit.model_validate(r) for r in rows]

    async def acknowledge(self, repo: str, sha: str, *, by: str) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE foreign_commits SET acknowledged_by = %s, acknowledged_at = now()"
                " WHERE repo = %s AND sha = %s AND acknowledged_at IS NULL RETURNING sha",
                (by, repo, sha),
            )
            return await cur.fetchone() is not None


def main_protection(config_text: str | None) -> Protection:
    """`main_protection` from `.factory/config.yaml` on main; `ruleset` unless the repo
    explicitly opted out. Only that key is read: the rest is the routing config's."""
    try:
        data = yaml.safe_load(config_text or "") or {}
    except yaml.YAMLError:
        return "ruleset"
    return "unprotected" if isinstance(data, dict) and data.get(
        "main_protection") == "unprotected" else "ruleset"  # fmt: skip


def ruleset_problems(rules: list[dict[str, Any]]) -> list[str]:
    """What's missing from the rules GitHub enforces on `main` (§6.6). [] when complete."""
    by_type: dict[str, list[dict[str, Any]]] = {}
    for rule in rules:
        by_type.setdefault(rule.get("type", ""), []).append(rule)
    problems = []
    prs = by_type.get("pull_request", [])
    if not prs:
        problems.append("pull requests aren't required")
    elif any((r.get("parameters") or {}).get("required_approving_review_count", 0) for r in prs):
        problems.append("GitHub requires approving reviews: approvals live in the factory, so "
                        "set required approvals to 0")  # fmt: skip
    checks = {c.get("context")
              for r in by_type.get("required_status_checks", [])
              for c in (r.get("parameters") or {}).get("required_status_checks", [])}  # fmt: skip
    if CHECK_NAME not in checks:
        problems.append(f"the status check `{CHECK_NAME}` isn't required")
    if not checks - {CHECK_NAME, "sf/validate", "sf/review"}:
        problems.append("no CI check is required")
    if "non_fast_forward" not in by_type:
        problems.append("force pushes aren't blocked")
    if "deletion" not in by_type:
        problems.append("deleting the branch isn't blocked")
    return problems


class Protected(BaseModel):
    mode: Protection
    problems: list[str] = []  # in ruleset mode: what GitHub no longer enforces
    checked_at: datetime | None = None


class StatusStore:
    """The last protection status per repo, for the UI (which never asks GitHub)."""

    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def save(self, repo: str, status: Protected) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO repo_status (repo, protection, problems) VALUES (%s, %s, %s)"
                " ON CONFLICT (repo) DO UPDATE SET protection = EXCLUDED.protection,"
                " problems = EXCLUDED.problems, checked_at = now()",
                (repo, status.mode, Jsonb(status.problems)),
            )

    async def all(self) -> dict[str, Protected]:
        """Every repo's latest status, by repo."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT repo, protection AS mode, problems, checked_at FROM repo_status"
                " ORDER BY repo"
            )
            rows = await cur.fetchall()
        return {r["repo"]: Protected.model_validate(r) for r in rows}

    async def get(self, repo: str | None = None) -> Protected | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT protection AS mode, problems, checked_at FROM repo_status"
                " WHERE %(repo)s::text IS NULL OR repo = %(repo)s"
                " ORDER BY checked_at DESC LIMIT 1",
                {"repo": repo},
            )
            row = await cur.fetchone()
        return Protected.model_validate(row) if row else None


class MainWatch:
    def __init__(
        self,
        repos: Callable[[str], Repo],
        merges: MergeLog,
        foreign: ForeignCommitStore,
        *,
        clock: Callable[[], datetime] | None = None,
        grace_s: float = 5.0,
        statuses: StatusStore | None = None,
    ) -> None:
        self.statuses = statuses
        self.repos = repos
        self.merges = merges
        self.foreign = foreign
        self.grace_s = grace_s  # SF logs its merge right after GitHub makes it
        self.status: dict[str, Protected] = {}
        self._clock = clock or (lambda: datetime.now().astimezone())

    async def protection(self, repo_name: str) -> Protected:
        """How `main` is protected right now: the mode from the config on main, and in
        ruleset mode what the enforced rules lack."""
        repo = self.repos(repo_name)
        found = await repo.file(CONFIG_PATH, "main")
        mode = main_protection(found[0] if found else None)
        problems: list[str] = []
        if mode == "ruleset":
            try:
                problems = ruleset_problems(await repo.branch_rules("main"))
            except GitHubError as exc:
                problems = [f"couldn't read the rules on main: {exc}"]
        status = Protected(mode=mode, problems=problems, checked_at=self._clock())
        self.status[repo_name] = status
        if self.statuses is not None:
            await self.statuses.save(repo_name, status)
        return status

    async def guard(self, repo_name: str) -> str | None:
        """Why SF must not merge into the repo now, or None (the gatekeeper's guard)."""
        pending = await self.foreign.unacknowledged(repo_name)
        if pending:
            n = len(pending)
            return (f"{n} foreign commit{'s' if n > 1 else ''} on main: an admin must "
                    "acknowledge them first")  # fmt: skip
        status = self.status.get(repo_name) or await self.protection(repo_name)
        if status.mode == "ruleset" and status.problems:
            return "main isn't protected as required: " + "; ".join(status.problems)
        return None

    async def watch(self, job: Job) -> dict[str, Any]:
        """`main.watch`: check the commits a push to main brought against the merge log."""
        p = job.payload
        repo = self.repos(p["repo"])
        before, after = p.get("before"), p.get("after")
        if not after:
            return {"ignored": "no commit"}
        commits = await repo.compare(before, after) if before else [await repo.commit(after)]
        foreign = []
        for c in commits:
            if await self.merges.by_merge_sha(p["repo"], c["sha"]):
                continue
            if self.grace_s:  # SF's own merge may be logging right now
                await asyncio.sleep(self.grace_s)
                if await self.merges.by_merge_sha(p["repo"], c["sha"]):
                    continue
            message = (c.get("commit") or {}).get("message", "").split("\n", 1)[0]
            author = (c.get("author") or {}).get("login") or (
                (c.get("commit") or {}).get("author") or {}).get("name")  # fmt: skip
            if await self.foreign.record(p["repo"], c["sha"], message=message, author=author):
                log.warning("foreign commit on main: %s %s (%s)", c["sha"][:7], message, author)
            foreign.append(c["sha"])
        await self.protection(p["repo"])
        return {"commits": len(commits), "foreign": foreign}

    async def protection_job(self, job: Job) -> dict[str, Any]:
        """`main.protection`: the reconciler's periodic look at how main is protected."""
        status = await self.protection(job.payload["repo"])
        if status.problems:
            log.warning("main isn't protected as required: %s", "; ".join(status.problems))
        return status.model_dump(mode="json")
