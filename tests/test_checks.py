"""The factory's own sandbox commands: shown while they run, and a download cache per repo."""

from __future__ import annotations

from pathlib import Path

import httpx

from sf.accounts import UserStore
from sf.agents.runs import CheckStore, Watch
from sf.db import Pool
from sf.orchestrator.tasks import TaskState, TaskStore
from sf.pipelines.delivery.coder import run_command
from sf.sandbox import CACHE_TARGET, DockerSandbox, ExecResult, Mount
from sf.web import create_app
from sf.workspace import RepoMirror, Workspace
from tests.db_fixtures import new_feature
from tests.test_web import PASSWORD, log_in

REPO = "o/r"


class Peeking:
    """A sandbox that looks at the running commands while its own command runs."""

    isolated = True

    def __init__(self, store: CheckStore) -> None:
        self.store = store
        self.seen: list[list[str]] = []
        self.mounts: list[Mount] = []

    async def exec(self, argv: list[str], *, workdir: Path, stdin: bytes | None = None,
                   env: dict[str, str] | None = None, mounts: list[Mount] | None = None,
                   timeout_s: float = 1800, read_only: bool = False,
                   stdout_path: Path | None = None) -> ExecResult:  # fmt: skip
        self.seen.append([f"{c.task} {c.step} {c.command}" for c in await self.store.all()])
        self.mounts = mounts or []
        return ExecResult(0, b"1 passed", b"")


async def test_a_command_is_listed_while_it_runs(pool: Pool, tmp_path: Path) -> None:
    await new_feature(pool, 1)
    store = CheckStore(pool)
    sandbox = Peeking(store)
    ws = Workspace(path=tmp_path, sha="abc", mirror=tmp_path / "m.git", cache=tmp_path / "c")
    watch = Watch(store, REPO, 1, "T1", "tests")
    result = await run_command(sandbox, ws, ["uv", "run", "pytest"], timeout_s=60, watch=watch)
    assert result.exit_code == 0
    assert sandbox.seen == [["T1 tests uv run pytest"]]
    assert await store.all() == []  # gone once it ended
    assert Mount(tmp_path / "c", CACHE_TARGET, read_only=False) in sandbox.mounts
    await run_command(sandbox, ws, ["true"], timeout_s=60)  # no watch: nothing listed
    assert sandbox.seen[-1] == []


async def test_running_commands_are_shown_on_the_pages(pool: Pool) -> None:
    await new_feature(pool, 1)
    await TaskStore(pool).record(REPO, 1, "T1", title="Draws", state=TaskState.IN_PROGRESS,
                                 plan_revision=1)  # fmt: skip
    store = CheckStore(pool)
    await UserStore(pool).create("alexander", PASSWORD)
    app = create_app(pool, repos=[REPO])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        await log_in(client)
        assert "in the sandbox" not in (await client.get("/features/1/tasks/T1")).text
        async with store.running(Watch(store, REPO, 1, "T1", "checks"), "uv run ruff check x.py"):
            task = (await client.get("/features/1/tasks/T1")).text
            line = "Lint and format check in the sandbox: <code>uv run ruff check x.py</code>"
            assert line in task
            assert 'class="step step-running"' in task
            feature = (await client.get("/features/1")).text
            assert "uv run ruff check x.py" in feature  # the task's row
            board = (await client.get("/board")).text
            assert "T1: Lint and format check in the sandbox" in board
        assert "in the sandbox" not in (await client.get("/board")).text
        await store.running(Watch(store, REPO, 1, None, "verification"), "pytest a").__aenter__()
        assert await store.clear() == 1  # what a stop left behind


def test_the_sandbox_keeps_downloads_in_the_cache(tmp_path: Path) -> None:
    cmd = " ".join(DockerSandbox().command(["uv", "run", "pytest"], workdir=tmp_path,
                                           env_names=[], mounts=[], name="sf-run-1"))  # fmt: skip
    assert f"-e UV_PYTHON_INSTALL_DIR={CACHE_TARGET}/uv-python" in cmd
    assert "-e UV_LINK_MODE=copy" in cmd


def test_each_repo_has_its_own_cache(tmp_path: Path) -> None:
    a, b = RepoMirror(tmp_path, "o/a"), RepoMirror(tmp_path, "o/b")
    assert a.cache != b.cache and a.cache.parent == tmp_path / "caches"
    ws = Workspace(path=tmp_path, sha="x", mirror=a.path)
    assert ws.mounts() == [Mount(a.path, a.path, read_only=True)]  # no cache: none mounted
