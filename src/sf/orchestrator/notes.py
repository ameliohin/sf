"""The conversation on a feature (ARCHITECTURE.md §3.3).

The factory posts notes: progress, results and questions. People post comments and
answers. The UI shows both on the feature page. A `marker` makes the factory's posting
idempotent, so a retried job never repeats a note.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from sf.db import Pool

NoteKind = Literal["info", "success", "warning", "question", "comment"]
"""`comment` is written by a person; the other kinds by the factory."""

_COLUMNS = (
    "id, repo, feature, task_key, kind, body, author, reply_to, details_title, details, created_at"
)


class Note(BaseModel):
    id: int
    repo: str
    feature: int
    task_key: str | None
    kind: NoteKind
    body: str
    created_at: datetime
    author: str | None = None  # factory username; None: the factory
    reply_to: int | None = None
    details_title: str | None = None  # a folded attachment under the body
    details: str | None = None


class NoteStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def post(
        self,
        repo: str,
        feature: int,
        body: str,
        *,
        kind: NoteKind = "info",
        task_key: str | None = None,
        marker: str | None = None,
        details: tuple[str, str] | None = None,
    ) -> bool:
        """The factory adds a note. With a marker, only once: returns False if it was
        already posted. `details` is a (title, Markdown) attachment shown folded."""
        title, text = details or (None, None)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO notes (repo, feature, task_key, kind, body, marker, details_title,"
                " details) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (marker) DO NOTHING RETURNING id",
                (repo, feature, task_key, kind, body.strip(), marker, title, text),
            )
            return await cur.fetchone() is not None

    async def say(
        self, repo: str, feature: int, body: str, *, author: str, reply_to: int | None = None
    ) -> Note:
        """A person comments on the feature, or answers one of the factory's notes."""
        body = body.strip()
        if not body:
            raise ValueError("an empty comment")
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"INSERT INTO notes (repo, feature, kind, body, author, reply_to)"
                f" VALUES (%s, %s, 'comment', %s, %s, %s) RETURNING {_COLUMNS}",
                (repo, feature, body, author, reply_to),
            )
            row = await cur.fetchone()
        assert row is not None
        return Note.model_validate(row)

    async def for_feature(self, repo: str, feature: int) -> list[Note]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT {_COLUMNS} FROM notes WHERE repo = %s AND feature = %s ORDER BY id",
                (repo, feature),
            )
            rows = await cur.fetchall()
        return [Note.model_validate(r) for r in rows]

    async def comments(self, repo: str, feature: int) -> list[Note]:
        """What people said on the feature, oldest first: agents read it as discussion."""
        return [n for n in await self.for_feature(repo, feature) if n.kind == "comment"]
