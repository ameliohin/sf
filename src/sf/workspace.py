"""Working copies for agent runs. SF owns git: agents only see a checked-out tree.

Each repo has a bare mirror under `state_dir/repos/`. A run gets a fresh
`git clone --shared` of it (objects are borrowed from the mirror, so it is cheap)
checked out at one commit. The mirror is mounted read-only into the sandbox at the
same path, so git inside the sandbox still works.

Fetching authenticates with the installation token through `GIT_CONFIG_*`
variables: the token never lands in a URL, a config file or a command line.
"""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from sf.sandbox import CACHE_TARGET, Mount


class GitError(RuntimeError):
    pass


async def git(*args: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=cwd,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise GitError(f"git {args[0]} failed: {err.decode(errors='replace').strip()}")
    return out.decode()


async def changed_files(path: Path) -> list[str]:
    """Files changed in a working tree, from git: never trusted from the agent."""
    out = await git("status", "--porcelain=v1", "-z", "--untracked-files=all", cwd=path)
    files = []
    entries = iter(out.split("\0"))
    for entry in entries:
        if not entry:
            continue
        status, name = entry[:2], entry[3:]
        files.append(name)
        if "R" in status or "C" in status:
            next(entries, None)  # the rename source follows
    return sorted(files)


def _auth_env(token: str | None) -> dict[str, str]:
    if not token:
        return {}
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
    }


@dataclass
class Workspace:
    path: Path
    sha: str
    mirror: Path
    cache: Path | None = None
    """The repo's download cache (uv, npm, pip …), kept between runs. One per repo, so a
    run can only leave things there for later runs of the same repo."""

    def mounts(self) -> list[Mount]:
        """The mirror, read-only at the same path, so the clone's alternates resolve; the
        repo's download cache, writable."""
        mounts = [Mount(self.mirror, self.mirror, read_only=True)]
        if self.cache is not None:
            mounts.append(Mount(self.cache, CACHE_TARGET, read_only=False))
        return mounts

    async def changed_files(self) -> list[str]:
        return await changed_files(self.path)


class RepoMirror:
    def __init__(
        self,
        root: Path,
        repo: str,
        *,
        token: Callable[[], Awaitable[str | None]] | None = None,
        remote_url: str | None = None,
    ) -> None:
        self.repo = repo
        self.path = root / "repos" / f"{repo.replace('/', '__')}.git"
        self.cache = root / "caches" / repo.replace("/", "__")
        self.remote_url = remote_url or f"https://github.com/{repo}.git"
        self._token = token
        self._lock = asyncio.Lock()

    async def sync(self) -> None:
        """Create the mirror if needed, then fetch every branch."""
        async with self._lock:
            env = _auth_env(await self._token() if self._token else None)
            if not (self.path / "HEAD").exists():
                self.path.parent.mkdir(parents=True, exist_ok=True)
                await git("init", "--bare", "--quiet", str(self.path))
                await git("remote", "add", "origin", self.remote_url, cwd=self.path)
            await git(
                "fetch", "--quiet", "--prune", "origin",
                "+refs/heads/*:refs/heads/*", cwd=self.path, env=env,
            )  # fmt: skip

    async def show(self, ref: str, path: str) -> str | None:
        """A file's text at `ref` in the mirror (no fetch), or None if it isn't there."""
        try:
            return await git("show", f"{ref}:{path}", cwd=self.path)
        except GitError:
            return None

    async def resolve(self, ref: str) -> str:
        return (await git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=self.path)).strip()

    @asynccontextmanager
    async def checkout(self, ref: str = "main", *, fetch: bool = True) -> AsyncIterator[Workspace]:
        """A fresh working copy at `ref`, removed afterwards."""
        if fetch:
            await self.sync()
        sha = await self.resolve(ref)
        tmp = Path(tempfile.mkdtemp(prefix="sf-ws-"))
        path = tmp / "repo"
        try:
            await git("clone", "--quiet", "--shared", "--no-checkout", str(self.path), str(path))
            await git("checkout", "--quiet", "--detach", sha, cwd=path)
            self.cache.mkdir(parents=True, exist_ok=True)
            yield Workspace(path=path, sha=sha, mirror=self.path, cache=self.cache)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class Mirrors(dict[str, "RepoMirror"]):
    """One mirror per repo, made on first use: the factory serves every repo its App's
    installation covers (§8.6), and a repo can join while it runs."""

    def __init__(self, root: Path, *, token: Callable[[], Awaitable[str | None]] | None = None):
        super().__init__()
        self.root, self.token = root, token

    def __missing__(self, repo: str) -> RepoMirror:
        mirror = self[repo] = RepoMirror(self.root, repo, token=self.token)
        return mirror
