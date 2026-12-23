"""Postgres backups and a tested restore (ARCHITECTURE.md §8.6).

The factory database holds the only copy of features, reviews and approvals: GitHub can
no longer rebuild it. Every day `sf serve` dumps it (`pg_dump`, custom format) into
`backup_dir`, then proves the dump works by restoring it into a scratch database and
reading it back. Old dumps beyond `backup_keep` are removed. Point `backup_dir` at storage
off the machine (a mounted volume, or sync it with rclone or restic) so a lost disk doesn't
take the backups with it.

`pg_dump` and `pg_restore` run from the host when installed, else from the Postgres image
in Docker (`pg_image`, the server's major version or newer), over the host network. The
password goes through the environment, never on a command line.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from sf.db import Pool
from sf.jobs.queue import Job

log = logging.getLogger(__name__)

PREFIX, SUFFIX = "sf-", ".dump"
# What a verified restore must read back (a dump of an empty schema would pass otherwise).
CHECKED_TABLES = ("schema_migrations", "users", "features", "tasks", "notes", "approvals",
                  "merges")  # fmt: skip
Mode = Literal["auto", "local", "docker"]


class BackupError(RuntimeError):
    pass


class PgTools:
    """How to run `pg_dump` and `pg_restore`."""

    def __init__(self, mode: Mode = "auto", image: str = "postgres:17") -> None:
        self.mode, self.image = mode, image

    def local(self, tool: str) -> bool:
        return self.mode == "local" or (self.mode == "auto" and shutil.which(tool) is not None)

    def command(self, tool: str) -> list[str]:
        if self.local(tool):
            return [tool]
        if shutil.which("docker") is None:
            raise BackupError(f"neither {tool} nor docker is installed: install the Postgres "
                              "client tools (postgresql-client)")  # fmt: skip
        return ["docker", "run", "--rm", "-i", "--network", "host", "-e", "PGPASSWORD",
                self.image, tool]  # fmt: skip


def _split(url: str) -> tuple[str, dict[str, str]]:
    """The URL without its password, and the environment that carries the password."""
    params = conninfo_to_dict(url)
    password = params.pop("password", None)
    env = dict(os.environ)
    if password is not None:
        env["PGPASSWORD"] = str(password)
    return make_conninfo(**{k: str(v) for k, v in params.items() if v is not None}), env


async def _run(
    tool: str, cmd: list[str], env: dict[str, str], *,
    stdin: Path | None = None, stdout: Path | None = None,
) -> None:  # fmt: skip
    with (open(stdin, "rb") if stdin else open(os.devnull, "rb")) as src, (
        open(stdout, "wb") if stdout else open(os.devnull, "wb")) as dst:  # fmt: skip
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=src, stdout=dst, stderr=asyncio.subprocess.PIPE, env=env
        )
        _, err = await proc.communicate()
    if proc.returncode != 0:
        text = err.decode(errors="replace").strip().splitlines()
        raise BackupError(f"{tool} failed ({proc.returncode}): " + " | ".join(text[-5:]))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class Backup(BaseModel):
    path: Path
    size: int
    sha256: str
    created_at: datetime

    @classmethod
    def of(cls, path: Path) -> Backup:
        side = path.with_name(path.name + ".sha256")
        sha = side.read_text().split()[0] if side.exists() else ""
        stat = path.stat()
        return cls(path=path, size=stat.st_size, sha256=sha,
                   created_at=datetime.fromtimestamp(stat.st_mtime, UTC))  # fmt: skip

    def check(self) -> None:
        """The file is the one that was written (bit rot, a truncated copy)."""
        if self.sha256 and _sha256(self.path) != self.sha256:
            raise BackupError(f"{self.path.name} doesn't match its checksum: don't use it")


def list_backups(directory: Path) -> list[Backup]:
    """Newest first."""
    directory = directory.expanduser()
    if not directory.is_dir():
        return []
    found = [Backup.of(p) for p in directory.glob(f"{PREFIX}*{SUFFIX}")]
    return sorted(found, key=lambda b: b.path.name, reverse=True)


def find_backup(directory: Path, name: str | None) -> Backup:
    """A dump by path or file name; the newest when `name` is None."""
    if name and Path(name).expanduser().is_file():
        return Backup.of(Path(name).expanduser())
    backups = list_backups(directory)
    for b in backups:
        if name is None or b.path.name == name:
            return b
    raise BackupError(f"no backup {name!r} in {directory}" if name else
                      f"no backups in {directory}")  # fmt: skip


async def dump(tools: PgTools, url: str, directory: Path,
               *, now: datetime | None = None) -> Backup:  # fmt: skip
    directory = directory.expanduser()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    final = directory / f"{PREFIX}{stamp}{SUFFIX}"
    partial = final.with_name(final.name + ".partial")
    safe_url, env = _split(url)
    try:
        cmd = [*tools.command("pg_dump"), "--format=custom", "--no-owner", "--no-privileges",
               "--dbname", safe_url]  # fmt: skip
        await _run("pg_dump", cmd, env, stdout=partial)
        if partial.stat().st_size == 0:
            raise BackupError("pg_dump wrote nothing")
        partial.chmod(0o600)
        sha = _sha256(partial)
        partial.rename(final)
    finally:
        partial.unlink(missing_ok=True)
    final.with_name(final.name + ".sha256").write_text(f"{sha}  {final.name}\n")
    return Backup.of(final)


def prune(directory: Path, keep: int) -> list[Path]:
    """Remove all but the newest `keep` dumps (and their checksums)."""
    removed = []
    for b in list_backups(directory)[keep:]:
        b.path.unlink(missing_ok=True)
        b.path.with_name(b.path.name + ".sha256").unlink(missing_ok=True)
        removed.append(b.path)
    return removed


class Verified(BaseModel):
    migration: int | None
    counts: dict[str, int]


async def _restore_into(tools: PgTools, url: str, backup: Backup, *, clean: bool) -> None:
    safe_url, env = _split(url)
    flags = ["--no-owner", "--no-privileges", "--exit-on-error", "--single-transaction"]
    if clean:
        flags += ["--clean", "--if-exists"]
    cmd = [*tools.command("pg_restore"), *flags, "--dbname", safe_url]
    await _run("pg_restore", cmd, env, stdin=backup.path)


async def read_back(url: str) -> Verified:
    async with await psycopg.AsyncConnection.connect(url) as conn:
        cur = await conn.execute("SELECT max(version) FROM schema_migrations")
        row = await cur.fetchone()
        counts = {}
        for table in CHECKED_TABLES:
            cur = await conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            )
            got = await cur.fetchone()
            counts[table] = got[0] if got else 0
    return Verified(migration=row[0] if row else None, counts=counts)


async def verify(tools: PgTools, url: str, backup: Backup) -> Verified:
    """Restore the dump into a scratch database on the same server, read it back, drop it."""
    backup.check()
    scratch = f"sf_restore_check_{uuid.uuid4().hex[:8]}"
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(scratch)))
    try:
        target = make_conninfo(url, dbname=scratch)
        await _restore_into(tools, target, backup, clean=False)
        result = await read_back(target)
    finally:
        async with await psycopg.AsyncConnection.connect(url, autocommit=True) as admin:
            await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                sql.Identifier(scratch)))  # fmt: skip
    if not result.counts.get("schema_migrations"):
        raise BackupError("the restored database has no schema: the dump is empty")
    return result


async def restore(tools: PgTools, url: str, backup: Backup) -> Verified:
    """Replace the database at `url` with the dump. Stop `sf serve` first."""
    backup.check()
    await _restore_into(tools, url, backup, clean=True)
    return await read_back(url)


class BackupRecord(BaseModel):
    id: int
    file: str
    size: int
    sha256: str
    verified: bool
    migration: int | None
    counts: dict[str, int]
    error: str | None
    created_at: datetime


class BackupLog:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def record(
        self, *, file: str = "", size: int = 0, sha256: str = "",
        verified: Verified | None = None, error: str | None = None,
    ) -> None:  # fmt: skip
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO backups (file, size, sha256, verified, migration, counts, error)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (file, size, sha256, verified is not None,
                 verified.migration if verified else None,
                 Jsonb(verified.counts if verified else {}), error),
            )  # fmt: skip

    async def recent(self, *, limit: int = 10) -> list[BackupRecord]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM backups ORDER BY created_at DESC, id DESC LIMIT %s", (limit,)
            )
            rows = await cur.fetchall()
        return [BackupRecord.model_validate(r) for r in rows]

    async def last_good(self) -> BackupRecord | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM backups WHERE verified ORDER BY created_at DESC LIMIT 1"
            )
            row = await cur.fetchone()
        return BackupRecord.model_validate(row) if row else None


class Backups:
    """The daily backup job: dump, verify, prune, log."""

    def __init__(self, tools: PgTools, url: str, directory: Path, keep: int, log_: BackupLog,
                 *, clock: Callable[[], datetime] | None = None) -> None:  # fmt: skip
        self.tools, self.url, self.directory, self.keep = tools, url, directory, keep
        self.log = log_
        self._clock = clock or (lambda: datetime.now(UTC))

    async def run(self, job: Job | None = None) -> dict[str, Any]:
        backup = None
        try:
            backup = await dump(self.tools, self.url, self.directory, now=self._clock())
            verified = await verify(self.tools, self.url, backup)
        except (BackupError, OSError, psycopg.Error) as exc:
            await self.log.record(file=backup.path.name if backup else "",
                                  size=backup.size if backup else 0, error=str(exc))  # fmt: skip
            log.error("backup failed: %s", exc)
            raise
        await self.log.record(file=backup.path.name, size=backup.size, sha256=backup.sha256,
                              verified=verified)  # fmt: skip
        removed = prune(self.directory, self.keep)
        log.info("backup %s (%d bytes) verified: %s", backup.path.name, backup.size,
                 verified.counts)  # fmt: skip
        return {"file": backup.path.name, "size": backup.size, "counts": verified.counts,
                "removed": [p.name for p in removed]}  # fmt: skip
