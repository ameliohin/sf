"""Agent runs for the screens (roadmap 5.3): the ones running now and the ledger's.

A run is addressed by its name, the transcript file's name without `.jsonl`
(`coder-1a2b3c4d5e`): the same while it runs and once the ledger has it. A running agent
has a row in `running_agents` from its start to its record in the ledger; `sf serve`
clears what a crash left behind when it starts.

Transcripts are files under the runs directory. The path comes from the database, never
from a URL, and is read only if it lies in that directory. They are kept
`transcript_days` (90 by default) and then deleted with the daily digest; the ledger row
stays.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from sf.agents.base import AgentRequest
from sf.agents.ledger import run_name
from sf.db import Pool

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Run:
    run: str | None
    at: datetime
    repo: str
    feature: int | None
    task: str | None
    role: str
    backend: str
    model: str | None
    running: bool
    ok: bool = False
    error: str | None = None
    cost_usd: Decimal = Decimal(0)
    duration_s: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    transcript: str | None = None

    @property
    def label(self) -> str:
        return self.role.replace("_", " ")

    @property
    def url(self) -> str | None:
        return f"/runs/{self.run}" if self.run else None


_LEDGER = ("SELECT run, at, repo, feature, task, role, backend, model, false AS running, ok,"
           " error, cost_usd, duration_s, input_tokens, output_tokens, transcript"
           " FROM agent_runs")  # fmt: skip
_RUNNING = ("SELECT run, started_at AS at, repo, feature, task, role, backend, model,"
            " true AS running, transcript FROM running_agents")  # fmt: skip


class RunStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def start(self, request: AgentRequest, backend: str, model: str | None) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO running_agents (repo, feature, task, role, backend, model)"
                " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (request.repo, request.feature, request.task, request.role.value, backend,
                 model),
            )  # fmt: skip
            row = await cur.fetchone()
        assert row is not None
        return int(row["id"])

    async def attach(self, id: int, transcript: Path) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE running_agents SET transcript = %s, run = %s WHERE id = %s",
                (str(transcript), run_name(transcript), id),
            )

    async def finish(self, id: int) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM running_agents WHERE id = %s", (id,))

    async def clear(self) -> int:
        """At startup: no agent of this factory is running yet."""
        async with self.pool.connection() as conn:
            cur = await conn.execute("DELETE FROM running_agents")
            return cur.rowcount

    async def for_feature(
        self,
        repo: str,
        feature: int,
        *,
        task: str | None = None,
        roles: tuple[str, ...] | None = None,
        limit: int = 100,
    ) -> list[Run]:
        """The feature's runs, running ones first, then newest first. `task`: only that
        task's; `roles`: only those roles'."""
        where = " WHERE repo = %(repo)s AND feature = %(feature)s"
        if task is not None:
            where += " AND task = %(task)s"
        if roles is not None:
            where += " AND role = ANY(%(roles)s)"
        args = {"repo": repo, "feature": feature, "task": task, "roles": list(roles or ()),
                "limit": limit}  # fmt: skip
        async with self.pool.connection() as conn:
            cur = await conn.execute(_RUNNING + where + " ORDER BY started_at DESC", args)
            running = await cur.fetchall()
            cur = await conn.execute(_LEDGER + where + " ORDER BY at DESC, id DESC"
                                     " LIMIT %(limit)s", args)  # fmt: skip
            done = await cur.fetchall()
        ended = {r["run"] for r in done}  # recorded, not yet cleared: shown once
        return [Run(**r) for r in running if r["run"] not in ended] + [Run(**r) for r in done]

    async def for_role(self, repo: str, role: str, *, limit: int = 20) -> list[Run]:
        """A role's runs in a repo that belong to no feature (the roadmap agent's): running
        ones first, then newest first."""
        where = " WHERE repo = %(repo)s AND feature IS NULL AND role = %(role)s"
        args = {"repo": repo, "role": role, "limit": limit}
        async with self.pool.connection() as conn:
            cur = await conn.execute(_RUNNING + where + " ORDER BY started_at DESC", args)
            running = await cur.fetchall()
            cur = await conn.execute(_LEDGER + where + " ORDER BY at DESC, id DESC"
                                     " LIMIT %(limit)s", args)  # fmt: skip
            done = await cur.fetchall()
        ended = {r["run"] for r in done}
        return [Run(**r) for r in running if r["run"] not in ended] + [Run(**r) for r in done]

    async def find(self, run: str) -> Run | None:
        """A run by name: in the ledger once it ended, else running."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(_LEDGER + " WHERE run = %s ORDER BY id DESC LIMIT 1",
                                     (run,))  # fmt: skip
            row = await cur.fetchone()
            if row is None:
                cur = await conn.execute(_RUNNING + " WHERE run = %s LIMIT 1", (run,))
                row = await cur.fetchone()
        return Run(**row) if row else None


@dataclass(frozen=True)
class Check:
    """A command the factory runs in the sandbox for a task or a feature, running now."""

    id: int
    started_at: datetime
    repo: str
    feature: int
    task: str | None
    step: str
    command: str


@dataclass(frozen=True)
class Watch:
    """Where a sandbox command's row goes while it runs: which task or feature, and why."""

    store: CheckStore
    repo: str
    feature: int
    task: str | None
    step: str


class CheckStore:
    """The factory's own sandbox commands while they run (`running_checks`)."""

    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    @asynccontextmanager
    async def running(self, watch: Watch, command: str) -> AsyncIterator[None]:
        """The command's row while the block runs. A database hiccup never stops it."""
        id = None
        try:
            async with self.pool.connection() as conn:
                cur = await conn.execute(
                    "INSERT INTO running_checks (repo, feature, task, step, command)"
                    " VALUES (%s, %s, %s, %s, %s) RETURNING id",
                    (watch.repo, watch.feature, watch.task, watch.step, command),
                )  # fmt: skip
                row = await cur.fetchone()
                id = row["id"] if row else None
        except Exception:
            log.exception("could not record the running command %s", command)
        try:
            yield
        finally:
            if id is not None:
                try:
                    async with self.pool.connection() as conn:
                        await conn.execute("DELETE FROM running_checks WHERE id = %s", (id,))
                except Exception:
                    log.exception("could not clear the running command %s", command)

    async def clear(self) -> int:
        """At startup: no command of this factory is running yet."""
        async with self.pool.connection() as conn:
            cur = await conn.execute("DELETE FROM running_checks")
            return cur.rowcount

    async def for_feature(self, repo: str, feature: int, *, task: str | None = None,
                          own: bool = False) -> list[Check]:  # fmt: skip
        """The feature's running commands, oldest first. `task`: only that task's; `own`:
        only the feature's own (its verification), no task's."""
        where = "repo = %s AND feature = %s"
        args: list[object] = [repo, feature]
        if task is not None:
            where += " AND task = %s"
            args.append(task)
        elif own:
            where += " AND task IS NULL"
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT * FROM running_checks WHERE {where} ORDER BY started_at, id", args
            )
            return [Check(**r) for r in await cur.fetchall()]

    async def all(self, repo: str | None = None) -> list[Check]:
        """Every running command, or one repo's, oldest first."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM running_checks WHERE %(repo)s::text IS NULL OR repo = %(repo)s"
                " ORDER BY started_at, id", {"repo": repo},
            )  # fmt: skip
            return [Check(**r) for r in await cur.fetchall()]


def transcript_file(run: Run, runs_dir: Path | None) -> Path | None:
    """The run's transcript, if it still exists and lies in the runs directory."""
    if not run.transcript or runs_dir is None:
        return None
    path = Path(run.transcript)
    try:
        if path.resolve().parent != runs_dir.resolve():
            return None
    except OSError:
        return None
    return path if path.is_file() else None


def purge_transcripts(runs_dir: Path, *, days: int, now: float | None = None) -> int:
    """Delete transcripts (and their stderr) older than `days`."""
    if not runs_dir.is_dir():
        return 0
    cutoff = (now or time.time()) - days * 86400
    removed = 0
    for path in runs_dir.iterdir():
        if path.suffix not in (".jsonl", ".stderr") or not path.is_file():
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += path.suffix == ".jsonl"
        except OSError:
            log.warning("could not delete the old transcript %s", path)
    if removed:
        log.info("deleted %d transcript(s) older than %d days", removed, days)
    return removed
