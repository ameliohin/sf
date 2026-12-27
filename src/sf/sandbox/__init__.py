"""Where agent processes run (ARCHITECTURE.md §9.3).

`DockerSandbox` is the real one. `LocalSandbox` runs on the host with no isolation:
it exists for development and refuses shell access.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

# Host variables a local process needs; everything else is withheld.
_LOCAL_PASSTHROUGH = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "USER", "XDG_CONFIG_HOME")


# What the docker CLI itself needs to find the daemon.
_DOCKER_PASSTHROUGH = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG")

# Where a repo's download cache is mounted in the docker sandbox (`Workspace.mounts`):
# the home folder is a fresh tmpfs each run, so without it every test or check command
# downloads its Python and packages again. Tools that keep their downloads elsewhere are
# pointed into it; uv copies from it, since it is on another filesystem than the work tree.
CACHE_TARGET = Path("/home/agent/.cache")
_CACHE_ENV = {
    "UV_PYTHON_INSTALL_DIR": f"{CACHE_TARGET}/uv-python",
    "UV_LINK_MODE": "copy",
    "npm_config_cache": f"{CACHE_TARGET}/npm",
    "npm_config_store_dir": f"{CACHE_TARGET}/pnpm-store",
}


@dataclass
class ExecResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False


class SandboxError(RuntimeError):
    pass


@dataclass
class Mount:
    host: Path
    target: Path
    read_only: bool = True


class Sandbox(Protocol):
    isolated: bool
    """True when the process can't touch the host beyond the mounted workspace."""

    async def exec(
        self,
        argv: list[str],
        *,
        workdir: Path,
        stdin: bytes | None = None,
        env: dict[str, str] | None = None,
        mounts: list[Mount] | None = None,
        timeout_s: float = 1800,
        read_only: bool = False,
        stdout_path: Path | None = None,
    ) -> ExecResult: ...

    """`read_only`: the workspace is mounted read-only (where the sandbox can enforce it).
    `stdout_path`: the output is also written there as it comes (a transcript to watch)."""


async def _communicate(
    proc: asyncio.subprocess.Process,
    stdin: bytes | None,
    timeout_s: float,
    stdout_path: Path | None = None,
) -> tuple[bytes, bytes, bool]:
    if stdout_path is not None:
        return await _stream(proc, stdin, timeout_s, stdout_path)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout_s)
        return out, err, False
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        out, err = await proc.communicate()
        return out, err, True


async def _stream(
    proc: asyncio.subprocess.Process, stdin: bytes | None, timeout_s: float, path: Path
) -> tuple[bytes, bytes, bool]:
    """Like `communicate`, writing stdout to `path` as it arrives."""
    assert proc.stdin and proc.stdout and proc.stderr

    async def feed() -> None:
        assert proc.stdin
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            if stdin:
                proc.stdin.write(stdin)
                await proc.stdin.drain()
            proc.stdin.close()

    async def pump() -> bytes:
        assert proc.stdout
        chunks = []
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as out:
            while chunk := await proc.stdout.read(65536):
                chunks.append(chunk)
                out.write(chunk)
                out.flush()
        return b"".join(chunks)

    async def run() -> tuple[bytes, bytes]:
        assert proc.stderr
        _, out, err = await asyncio.gather(feed(), pump(), proc.stderr.read())
        await proc.wait()
        return out, err

    task = asyncio.ensure_future(run())
    try:
        out, err = await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
        return out, err, False
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        out, err = await task
        return out, err, True


class LocalSandbox:
    isolated = False

    async def exec(
        self,
        argv: list[str],
        *,
        workdir: Path,
        stdin: bytes | None = None,
        env: dict[str, str] | None = None,
        mounts: list[Mount] | None = None,
        timeout_s: float = 1800,
        read_only: bool = False,
        stdout_path: Path | None = None,
    ) -> ExecResult:
        base = {k: v for k, v in os.environ.items() if k in _LOCAL_PASSTHROUGH}
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=workdir,
            env={**base, **(env or {})},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err, timed_out = await _communicate(proc, stdin, timeout_s, stdout_path)
        return ExecResult(proc.returncode or 0, out, err, timed_out)


@dataclass
class DockerSandbox:
    image: str = "sf-agent:latest"
    memory: str = "4g"
    cpus: str = "2"
    pids_limit: int = 512
    network: str = "bridge"  # agents need the model API; an egress allowlist comes later
    docker: str = "docker"
    extra_args: list[str] = field(default_factory=list)
    isolated: bool = True

    WORKDIR = Path("/work")

    def command(
        self,
        argv: list[str],
        *,
        workdir: Path,
        env_names: list[str],
        mounts: list[Mount],
        name: str,
        read_only: bool = False,
    ) -> list[str]:
        """The `docker run` command line. Secret values never appear in it: `-e NAME`
        without a value makes docker copy the variable from its own environment."""
        cmd = [
            self.docker, "run", "--rm", "-i", "--name", name,
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", str(self.pids_limit), "--memory", self.memory, "--cpus", self.cpus,
            "--network", self.network,
            "--tmpfs", f"/home/agent:rw,exec,uid={os.getuid()},gid={os.getgid()}",
            "--tmpfs", "/tmp:rw,exec",
            "-v", f"{workdir}:{self.WORKDIR}:{'ro' if read_only else 'rw'}",
            "-w", str(self.WORKDIR),
        ]  # fmt: skip
        for m in mounts:
            cmd += ["-v", f"{m.host}:{m.target}:{'ro' if m.read_only else 'rw'}"]
        for key, value in _CACHE_ENV.items():  # not secrets: plain values are fine here
            cmd += ["-e", f"{key}={value}"]
        for env_name in env_names:
            cmd += ["-e", env_name]
        return [*cmd, *self.extra_args, self.image, *argv]

    async def exec(
        self,
        argv: list[str],
        *,
        workdir: Path,
        stdin: bytes | None = None,
        env: dict[str, str] | None = None,
        mounts: list[Mount] | None = None,
        timeout_s: float = 1800,
        read_only: bool = False,
        stdout_path: Path | None = None,
    ) -> ExecResult:
        env = env or {}
        name = f"sf-run-{uuid.uuid4().hex[:12]}"
        cmd = self.command(
            argv, workdir=workdir, env_names=sorted(env), mounts=mounts or [], name=name,
            read_only=read_only,
        )  # fmt: skip
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            env={**{k: v for k, v in os.environ.items() if k in _DOCKER_PASSTHROUGH}, **env},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err, timed_out = await _communicate(proc, stdin, timeout_s, stdout_path)
        if timed_out:  # killing the docker CLI doesn't stop the container
            killer = await asyncio.create_subprocess_exec(
                self.docker, "kill", name,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )  # fmt: skip
            await killer.wait()
        return ExecResult(proc.returncode or 0, out, err, timed_out)
