"""The repos one factory serves (ARCHITECTURE.md §8.6, roadmap 3.11).

Either a fixed list (`sf serve --repo a/x --repo a/y`, or `SF_REPOS`), or every repo the
GitHub App's installation covers, re-read every few minutes: a repo added to the
installation is picked up without a restart, and one taken off it stops being polled.
Features, tasks and approvals of a repo that left stay in the database.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from typing import Any

log = logging.getLogger(__name__)

REFRESH_EVERY_S = 600

Lister = Callable[[], Awaitable[list[str]]]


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
    """The current set of served repos, sorted. `fixed` wins over the installation."""

    def __init__(self, *, fixed: Iterable[str] = (), lister: Lister | None = None) -> None:
        self.fixed = sorted(parse_repos(fixed))
        if not self.fixed and lister is None:
            raise ValueError("no repos: pass a fixed list or a way to list the installation's")
        self.lister = lister
        self._current: list[str] = list(self.fixed)

    def __call__(self) -> list[str]:
        return list(self._current)

    def __contains__(self, repo: object) -> bool:
        return repo in self._current

    @property
    def follows_installation(self) -> bool:
        return not self.fixed

    async def refresh(self) -> tuple[list[str], list[str]]:
        """Re-read the installation's repos; returns (added, removed). A fixed list never
        changes."""
        if self.fixed or self.lister is None:
            return [], []
        found = sorted(set(await self.lister()))
        added = [r for r in found if r not in self._current]
        removed = [r for r in self._current if r not in found]
        self._current = found
        for r in added:
            log.info("serving %s", r)
        for r in removed:
            log.warning("%s left the App's installation: no longer polled", r)
        return added, removed


async def supervise(
    repos: Repos,
    run: Callable[[str], Coroutine[Any, Any, None]],
    stop: asyncio.Event,
    *,
    every_s: float = REFRESH_EVERY_S,
    grace_s: float = 30,
) -> None:
    """Keep one `run(repo)` task per served repo: start one for each repo that joins,
    restart one that crashed, cancel the task of a repo that leaves. Once `stop` is set,
    the tasks get `grace_s` to finish their cycle, then they are cancelled."""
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
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=every_s)
    finally:
        tasks = list(running.values())
        try:
            if tasks and stop.is_set():
                await asyncio.wait(tasks, timeout=grace_s)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
