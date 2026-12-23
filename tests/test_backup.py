"""Postgres backups and a tested restore (roadmap 3.10). The round trip runs the real
pg_dump and pg_restore: from the host, or from the Postgres image in Docker."""

from __future__ import annotations

import shutil
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from sf.accounts import UserStore
from sf.backup import (
    Backup,
    BackupError,
    BackupLog,
    Backups,
    PgTools,
    _split,
    find_backup,
    list_backups,
    prune,
    restore,
)
from sf.db import Pool
from sf.jobs.queue import JobQueue
from sf.orchestrator.feature import FeatureStore
from sf.orchestrator.inbox import Inbox
from sf.orchestrator.notes import NoteStore
from sf.orchestrator.reconciler import reconcile_once
from sf.orchestrator.tasks import TaskStore
from tests.db_fixtures import new_feature

TOOLS = PgTools("auto")
HAS_TOOLS = shutil.which("pg_dump") is not None or shutil.which("docker") is not None
needs_tools = pytest.mark.skipif(not HAS_TOOLS, reason="needs pg_dump or docker")


def test_tools_and_password_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda tool: None if tool == "pg_dump" else "/bin/x")
    cmd = PgTools("auto", "postgres:17").command("pg_dump")
    assert cmd[:2] == ["docker", "run"] and cmd[-2:] == ["postgres:17", "pg_dump"]
    assert "-e" in cmd and "PGPASSWORD" in cmd  # the password comes from the environment
    assert PgTools("local").command("pg_dump") == ["pg_dump"]
    monkeypatch.setattr(shutil, "which", lambda tool: None)
    with pytest.raises(BackupError, match="postgresql-client"):
        PgTools("auto").command("pg_restore")

    url, env = _split("postgresql://sf:s3cret@127.0.0.1:5433/sf")
    assert "s3cret" not in url and env["PGPASSWORD"] == "s3cret"


def fake_dump(directory: Path, stamp: str) -> Path:
    path = directory / f"sf-{stamp}.dump"
    path.write_bytes(b"PGDMP" + stamp.encode())
    return path


def test_listing_and_pruning(tmp_path: Path) -> None:
    for stamp in ("20261220T030000Z", "20261222T030000Z", "20261221T030000Z"):
        fake_dump(tmp_path, stamp)
    (tmp_path / "other.txt").write_text("not a dump")
    names = [b.path.name for b in list_backups(tmp_path)]
    assert names == ["sf-20261222T030000Z.dump", "sf-20261221T030000Z.dump",
                     "sf-20261220T030000Z.dump"]  # fmt: skip
    assert find_backup(tmp_path, None).path.name == names[0]
    assert find_backup(tmp_path, names[2]).path.name == names[2]
    with pytest.raises(BackupError):
        find_backup(tmp_path, "sf-nope.dump")
    assert [p.name for p in prune(tmp_path, 2)] == [names[2]]
    assert len(list_backups(tmp_path)) == 2 and (tmp_path / "other.txt").exists()
    assert list_backups(tmp_path / "missing") == []


def test_a_damaged_dump_is_refused(tmp_path: Path) -> None:
    path = fake_dump(tmp_path, "20261222T030000Z")
    (tmp_path / f"{path.name}.sha256").write_text(f"{'0' * 64}  {path.name}\n")
    with pytest.raises(BackupError, match="doesn't match its checksum"):
        Backup.of(path).check()


@needs_tools
async def test_backup_verify_and_restore_round_trip(
    pool: Pool, database_url: str, tmp_path: Path
) -> None:
    await UserStore(pool).create("alexander", "correct horse battery", is_admin=True)
    await new_feature(pool, 3)
    log = BackupLog(pool)
    stamps = iter([datetime(2026, 12, 22, 3, tzinfo=UTC), datetime(2026, 12, 23, 3, tzinfo=UTC)])
    backups = Backups(TOOLS, database_url, tmp_path, keep=1, log_=log, clock=lambda: next(stamps))

    first = await backups.run()
    assert first["file"] == "sf-20261222T030000Z.dump" and first["removed"] == []
    assert first["counts"]["features"] == 1 and first["counts"]["users"] == 1
    [record] = await log.recent()
    assert record.verified and record.migration and record.error is None
    second = await backups.run()
    assert second["removed"] == ["sf-20261222T030000Z.dump"]  # keep=1
    [only] = list_backups(tmp_path)
    assert oct(only.path.stat().st_mode & 0o777) == "0o600" and len(only.sha256) == 64

    # Restore into a fresh database: everything comes back.
    scratch = f"sf_test_restore_{uuid.uuid4().hex[:6]}"
    async with await psycopg.AsyncConnection.connect(database_url, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(scratch)))
    try:
        target = make_conninfo(database_url, dbname=scratch)
        result = await restore(TOOLS, target, only)
        assert result.counts["features"] == 1 and result.counts["users"] == 1
        # Restoring again over it (--clean) works too: the restore is repeatable.
        assert (await restore(TOOLS, target, only)).counts == result.counts
    finally:
        async with await psycopg.AsyncConnection.connect(database_url, autocommit=True) as admin:
            await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                sql.Identifier(scratch)))  # fmt: skip


async def test_a_failed_backup_is_logged_and_reaches_the_admins(pool: Pool, tmp_path: Path) -> None:
    users, log = UserStore(pool), BackupLog(pool)
    await users.create("alexander", "correct horse battery", is_admin=True)
    admin = await users.get("alexander")
    assert admin
    broken = Backups(PgTools("auto"), "postgresql://sf:x@127.0.0.1:1/nope", tmp_path, 3, log)
    if HAS_TOOLS:
        with pytest.raises(BackupError):
            await broken.run()
    else:
        await log.record(error="pg_dump failed")
    [record] = await log.recent()
    assert record.error and not record.verified and list_backups(tmp_path) == []
    assert not list(tmp_path.glob("*.partial"))

    inbox = Inbox(FeatureStore(pool), TaskStore(pool), NoteStore(pool), users, backups=log)
    [item] = await inbox.for_user(admin)
    assert item.title == "The backup failed" and item.url == "/admin"

    await log.record(file="sf-x.dump", size=10, sha256="a", verified=None)  # a run, unverified
    stale = Inbox(FeatureStore(pool), TaskStore(pool), NoteStore(pool), users, backups=log,
                  clock=lambda: datetime.now(UTC) + timedelta(days=3))  # fmt: skip
    [item] = await stale.for_user(admin)
    assert item.title == "No recent backup"


async def test_the_reconciler_queues_one_backup_a_day(pool: Pool) -> None:
    queue = JobQueue(pool)
    early = datetime(2026, 12, 23, 2).astimezone()
    await reconcile_once(FeatureStore(pool), queue, ["o/r"], window="1", backup_hour=3, now=early)
    assert "backup.daily" not in [j.kind for j in await queue.list()]
    for window in ("2", "3"):
        await reconcile_once(FeatureStore(pool), queue, ["o/r"], window=window, backup_hour=3,
                             now=early.replace(hour=4))  # fmt: skip
    assert [j.payload for j in await queue.list() if j.kind == "backup.daily"] == [
        {"day": early.date().isoformat()}]  # fmt: skip
