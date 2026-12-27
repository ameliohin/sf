"""Fixtures for tests that need Postgres.

A fresh database is created for the session on the server at SF_TEST_DATABASE_URL
(default: the docker-compose one) and dropped afterwards. Tests skip when the server
is unreachable, unless SF_REQUIRE_DB=1 (set in CI), where they fail instead.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from sf.db import Pool, migrate, open_pool
from sf.orchestrator.feature import Feature, FeatureStore

ADMIN_URL = os.environ.get("SF_TEST_DATABASE_URL", "postgresql://sf:sf@127.0.0.1:5433/sf")


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    name = f"sf_test_{uuid.uuid4().hex[:8]}"
    try:
        admin = psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        if os.environ.get("SF_REQUIRE_DB") == "1":
            raise
        pytest.skip(f"Postgres not available ({exc}); run `docker compose up -d`")
    with admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = make_conninfo(ADMIN_URL, dbname=name)
    yield url
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
async def pool(database_url: str) -> AsyncIterator[Pool]:
    pool = await open_pool(database_url, max_size=12)
    await migrate(pool)
    async with pool.connection() as conn:
        await conn.execute(
            "TRUNCATE events, poll_state, jobs, features, feature_transitions, spec_drafts,"
            " plan_drafts, tasks, task_runs, notes, sessions, team_members, teams, users,"
            " approvals, review_comments, merges, code_snapshots, pulls, foreign_commits,"
            " notifications, repo_status, backups, passkeys, agent_runs, settings_versions,"
            " budget_holds, verifications, running_agents, running_checks, telegram_links,"
            " telegram_state, critiques, disabled_repos, roadmap_versions, roadmap_messages"
            " RESTART IDENTITY"
        )
        await conn.execute("ALTER SEQUENCE feature_numbers RESTART WITH 1")
    yield pool
    await pool.close()


async def new_feature(
    pool: Pool,
    number: int,
    title: str = "Tags",
    description: str = "Users want tags.",
    *,
    repo: str = "o/r",
    created_by: str = "alexander",
    started: bool = True,
) -> Feature:
    """A feature with a chosen number (tests pin spec paths like `specs/3-…`), started
    unless `started=False`."""
    async with pool.connection() as conn:
        await conn.execute("SELECT setval('feature_numbers', %s, false)", (number,))
    store = FeatureStore(pool)
    feature = await store.new(repo, title, description, created_by=created_by)
    assert feature.number == number
    return await store.start(feature, actor=created_by) if started else feature
