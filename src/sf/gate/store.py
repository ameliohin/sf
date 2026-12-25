"""Where reviews live (ARCHITECTURE.md §3.3, §6.1): the approvals log, review threads, the
merge log and code snapshots, plus the directory that resolves policy members to people.

A review item is one of: a feature's spec or plan (gate `spec`/`plan`, by feature), a
task's code change (gate `code`, by feature and task key), or a pull request a person
opened (gate `code`, by PR number, no feature).
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any, LiteralString

from psycopg.types.json import Jsonb
from pydantic import BaseModel

from sf.accounts import TeamStore, UserStore
from sf.db import Pool
from sf.gate.evaluator import FACTORY_ADMINS, Approval, GateKind


def content_hash(text: str) -> str:
    """The subject of a spec or plan approval: exactly the bytes that get committed."""
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


class Item(BaseModel):
    """Which review an approval or a thread belongs to."""

    repo: str
    gate: GateKind
    feature: int | None = None
    task_key: str | None = None
    pr: int | None = None

    def where(self) -> tuple[LiteralString, list[Any]]:
        """SQL matching this item (IS NOT DISTINCT FROM: NULLs compare equal)."""
        return (
            "repo = %s AND gate = %s AND feature IS NOT DISTINCT FROM %s"
            " AND task_key IS NOT DISTINCT FROM %s AND pr IS NOT DISTINCT FROM %s",
            [self.repo, self.gate, self.feature, self.task_key, self.pr],
        )


class ApprovalRecord(Approval):
    id: int
    revision: int | None = None


class ApprovalStore:
    """The append-only approvals log. Nothing is ever updated or deleted."""

    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def record(
        self,
        item: Item,
        *,
        subject: str,
        username: str,
        verdict: str,
        body: str = "",
        revision: int | None = None,
    ) -> ApprovalRecord:
        if verdict not in ("approve", "request_changes", "withdraw"):
            raise ValueError(f"unknown verdict {verdict!r}")
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO approvals (repo, feature, task_key, pr, gate, subject, revision,"
                " username, verdict, body) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                " RETURNING id, subject, revision, username, verdict, body, created_at",
                (item.repo, item.feature, item.task_key, item.pr, item.gate, subject, revision,
                 username, verdict, body.strip()),
            )  # fmt: skip
            row = await cur.fetchone()
        assert row is not None
        return ApprovalRecord.model_validate(row)

    async def for_item(self, item: Item) -> list[ApprovalRecord]:
        """The item's whole log, oldest first (every subject: the screens show history)."""
        where, params = item.where()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, subject, revision, username, verdict, body, created_at"
                f" FROM approvals WHERE {where} ORDER BY id",
                params,
            )
            rows = await cur.fetchall()
        return [ApprovalRecord.model_validate(r) for r in rows]


class Comment(BaseModel):
    id: int
    subject: str
    revision: int | None
    anchor: str
    author: str | None  # None: an agent
    body: str
    parent: int | None
    resolved_at: datetime | None
    resolved_by: str | None
    created_at: datetime


class Thread(BaseModel):
    root: Comment
    replies: list[Comment] = []

    @property
    def open(self) -> bool:
        return self.root.resolved_at is None


_COMMENT = (
    "id, subject, revision, anchor, author, body, parent, resolved_at, resolved_by, created_at"
)


class ThreadStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def comment(
        self,
        item: Item,
        body: str,
        *,
        subject: str,
        author: str | None,
        anchor: str = "",
        revision: int | None = None,
        parent: int | None = None,
    ) -> Comment:
        body = body.strip()
        if not body:
            raise ValueError("an empty comment")
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO review_comments (repo, feature, task_key, pr, gate, subject,"
                " revision, anchor, author, body, parent)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                f" RETURNING {_COMMENT}",
                (item.repo, item.feature, item.task_key, item.pr, item.gate, subject, revision,
                 anchor.strip(), author, body, parent),
            )  # fmt: skip
            row = await cur.fetchone()
        assert row is not None
        return Comment.model_validate(row)

    async def threads(self, item: Item) -> list[Thread]:
        where, params = item.where()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT {_COMMENT} FROM review_comments WHERE {where} ORDER BY id",
                params,
            )
            rows = await cur.fetchall()
        comments = [Comment.model_validate(r) for r in rows]
        threads = {c.id: Thread(root=c) for c in comments if c.parent is None}
        for c in comments:
            if c.parent is not None and c.parent in threads:
                threads[c.parent].replies.append(c)
        return list(threads.values())

    async def open_threads(self, item: Item) -> list[Thread]:
        return [t for t in await self.threads(item) if t.open]

    async def set_resolved(self, item: Item, thread: int, *, by: str | None) -> bool:
        """Resolve (by a person) or reopen (by=None) a thread of this item."""
        where, params = item.where()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE review_comments SET resolved_at = CASE WHEN %s::text IS NULL THEN NULL"
                " ELSE now() END, resolved_by = %s"
                f" WHERE id = %s AND parent IS NULL AND {where} RETURNING id",
                [by, by, thread, *params],
            )
            return await cur.fetchone() is not None


class Merge(BaseModel):
    repo: str
    pr: int
    kind: str
    feature: int | None
    task_key: str | None
    head_sha: str
    merge_sha: str
    approvers: list[str]
    gate: str
    merged_at: datetime


class MergeLog:
    """Every change SF merged into main (§6.1). The reconciler checks main against it."""

    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def record(
        self, repo: str, pr: int, *, kind: str, head_sha: str, merge_sha: str,
        approvers: list[str], gate: str = "", feature: int | None = None,
        task_key: str | None = None,
    ) -> None:  # fmt: skip
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO merges (repo, pr, kind, feature, task_key, head_sha, merge_sha,"
                " approvers, gate) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (repo, merge_sha) DO NOTHING",
                (repo, pr, kind, feature, task_key, head_sha, merge_sha, Jsonb(approvers), gate),
            )

    async def by_merge_sha(self, repo: str, sha: str) -> Merge | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM merges WHERE repo = %s AND merge_sha = %s", (repo, sha)
            )
            row = await cur.fetchone()
        return Merge.model_validate(row) if row else None

    async def recent(self, repo: str | None = None, *, limit: int = 50) -> list[Merge]:
        """The latest merges of one repo, or of every repo (None)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM merges WHERE %s::text IS NULL OR repo = %s"
                " ORDER BY id DESC LIMIT %s",
                (repo, repo, limit),
            )
            rows = await cur.fetchall()
        return [Merge.model_validate(r) for r in rows]


class Snapshot(BaseModel):
    repo: str
    pr: int
    head_sha: str
    files: list[dict[str, Any]]
    checks: list[dict[str, Any]]
    updated_at: datetime


class SnapshotStore:
    """A PR's files and CI results per head commit, so the UI never waits on GitHub."""

    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def save(
        self, repo: str, pr: int, head_sha: str, *, files: list[dict[str, Any]] | None = None,
        checks: list[dict[str, Any]] | None = None,
    ) -> None:  # fmt: skip
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO code_snapshots (repo, pr, head_sha, files, checks)"
                " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (repo, pr, head_sha) DO UPDATE SET"
                " files = CASE WHEN %s THEN EXCLUDED.files ELSE code_snapshots.files END,"
                " checks = CASE WHEN %s THEN EXCLUDED.checks ELSE code_snapshots.checks END,"
                " updated_at = now()",
                (repo, pr, head_sha, Jsonb(files or []), Jsonb(checks or []),
                 files is not None, checks is not None),
            )  # fmt: skip

    async def get(self, repo: str, pr: int, head_sha: str) -> Snapshot | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM code_snapshots WHERE repo = %s AND pr = %s AND head_sha = %s",
                (repo, pr, head_sha),
            )
            row = await cur.fetchone()
        return Snapshot.model_validate(row) if row else None


class AccountDirectory:
    """Policy members → active factory users (§6.2): `name`, `team:name`, or `@login`
    (the user linked to that GitHub login, for policies from before §3.4)."""

    def __init__(self, users: UserStore, teams: TeamStore) -> None:
        self.users, self.teams = users, teams
        self._cache: dict[str, set[str]] | None = None

    async def members(self, member: str) -> set[str]:
        if self._cache is None:
            self._cache = await self._load()
        return self._cache.get(member.lower() if not member.startswith("@") else
                               "@" + member[1:].lower(), set())  # fmt: skip

    async def _load(self) -> dict[str, set[str]]:
        table: dict[str, set[str]] = {}
        active = [u for u in await self.users.list() if not u.disabled]
        names = {u.username for u in active}
        for u in active:
            table[u.username] = {u.username}
            if u.github_login:
                table["@" + u.github_login.lower()] = {u.username}
        for team in await self.teams.list():
            table[f"team:{team.name}"] = {m for m in team.members if m in names}
        table[FACTORY_ADMINS] = {u.username for u in active if u.is_admin}
        return table
