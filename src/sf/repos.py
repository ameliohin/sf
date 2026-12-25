"""The repos one factory serves (ARCHITECTURE.md §8.6, roadmap 3.11).

Either a fixed list (`sf serve --repo a/x --repo a/y`, or `SF_REPOS`), or every repo the
GitHub App's installation covers, re-read every few minutes: a repo added to the
installation is picked up without a restart, and one taken off it stops being polled.
Features, tasks and approvals of a repo that left stay in the database.

An admin can also turn SF off for a repo the App covers (`disabled_repos`): it is then
served like one that left, and its queued jobs wait (`JobQueue.claim`) until it is on.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from datetime import datetime
from typing import Any

from pydantic import BaseModel

from sf.db import Pool

log = logging.getLogger(__name__)

REFRESH_EVERY_S = 600

Lister = Callable[[], Awaitable[list[str]]]
Disabled = Callable[[], Awaitable[set[str]]]


def parse_repos(values: Iterable[str]) -> list[str]:
    """`owner/name` entries from flags or a comma-separated setting, deduplicated."""
    out: list[str] = []
    for value in values:
        for part in value.split(","):
            name = part.strip()
            if not name:
                continue
            if name.count("/") != 1 or name.startswith("/") or name.endswith("/"):
                raise ValueError(f"not a repo (owner/name): {name!r}")
            if name.lower() not in (r.lower() for r in out):
                out.append(name)
    return out


class Repos:
    """The current set of served repos, sorted. `fixed` wins over the installation; a
    repo an admin turned off (`disabled`) isn't served."""

    def __init__(
        self,
        *,
        fixed: Iterable[str] = (),
        lister: Lister | None = None,
        disabled: Disabled | None = None,
    ) -> None:
        self.fixed = sorted(parse_repos(fixed))
        if not self.fixed and lister is None:
            raise ValueError("no repos: pass a fixed list or a way to list the installation's")
        self.lister = lister
        self.disabled = disabled
        self._installed: list[str] = list(self.fixed)
        self._current: list[str] = list(self.fixed)

    def __call__(self) -> list[str]:
        return list(self._current)

    def installed(self) -> list[str]:
        """Every repo SF could serve: the served ones and those turned off."""
        return list(self._installed)

    def __contains__(self, repo: object) -> bool:
        return repo in self._current

    @property
    def follows_installation(self) -> bool:
        return not self.fixed

    async def refresh(self) -> tuple[list[str], list[str]]:
        """Re-read the installation's repos and those turned off; returns (added, removed).
        A fixed list changes only by repos turned off or on."""
        if self.fixed or self.lister is None:
            found = list(self.fixed)
        else:
            found = sorted(set(await self.lister()))
        off = await self.disabled() if self.disabled else set()
        served = [r for r in found if r not in off]
        added = [r for r in served if r not in self._current]
        removed = [r for r in self._current if r not in served]
        self._installed, self._current = found, served
        for r in added:
            log.info("serving %s", r)
        for r in removed:
            if r in found:
                log.warning("SF is off for %s: no longer polled, its jobs wait", r)
            else:
                log.warning("%s left the App's installation: no longer polled", r)
        return added, removed


class DisabledRepo(BaseModel):
    repo: str
    disabled_by: str
    disabled_at: datetime


class DisabledRepos:
    """The repos an admin turned SF off for."""

    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def names(self) -> set[str]:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT repo FROM disabled_repos")
            return {r["repo"] for r in await cur.fetchall()}

    async def all(self) -> dict[str, DisabledRepo]:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM disabled_repos ORDER BY repo")
            return {r["repo"]: DisabledRepo.model_validate(r) for r in await cur.fetchall()}

    async def disable(self, repo: str, *, by: str) -> bool:
        """Turn SF off for `repo`; False if it was off already. Its protection status
        goes too: nobody needs to fix a repo SF doesn't serve, and the check runs again
        once it is on."""
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "INSERT INTO disabled_repos (repo, disabled_by) VALUES (%s, %s)"
                " ON CONFLICT (repo) DO NOTHING",
                (repo, by),
            )
            if cur.rowcount:
                await conn.execute("DELETE FROM repo_status WHERE repo = %s", (repo,))
            return cur.rowcount > 0

    async def enable(self, repo: str) -> bool:
        """Turn SF on again for `repo`; False if it wasn't off."""
        async with self.pool.connection() as conn:
            cur = await conn.execute("DELETE FROM disabled_repos WHERE repo = %s", (repo,))
            return cur.rowcount > 0


async def supervise(
    repos: Repos,
    run: Callable[[str], Coroutine[Any, Any, None]],
    stop: asyncio.Event,
    *,
    every_s: float = REFRESH_EVERY_S,
    grace_s: float = 30,
    wake: asyncio.Event | None = None,
) -> None:
    """Keep one `run(repo)` task per served repo: start one for each repo that joins,
    restart one that crashed, cancel the task of a repo that leaves. `wake` re-reads the
    repos at once (a repo turned off or on). Once `stop` is set, the tasks get `grace_s`
    to finish their cycle, then they are cancelled."""
    running: dict[str, asyncio.Task[None]] = {}
    try:
        while not stop.is_set():
            try:
                await repos.refresh()
            except Exception:  # GitHub down: keep serving the repos already known
                log.exception("couldn't list the installation's repos")
            for repo in repos():
                task = running.get(repo)
                if task is None or task.done():
                    if task is not None and not task.cancelled() and task.exception():
                        log.error("%s: %r, restarting", repo, task.exception())
                    running[repo] = asyncio.create_task(run(repo), name=f"poll:{repo}")
            for repo in [r for r in running if r not in repos]:
                running.pop(repo).cancel()
            await _sleep(stop, wake, every_s)
    finally:
        tasks = list(running.values())
        try:
            if tasks and stop.is_set():
                await asyncio.wait(tasks, timeout=grace_s)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def _sleep(stop: asyncio.Event, wake: asyncio.Event | None, seconds: float) -> None:
    """Until `stop` or `wake` is set, or `seconds` pass. Clears `wake`."""
    waits = [asyncio.create_task(stop.wait())]
    if wake is not None:
        waits.append(asyncio.create_task(wake.wait()))
    try:
        await asyncio.wait(waits, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waits:
            w.cancel()
        if wake is not None:
            wake.clear()
