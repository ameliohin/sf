from __future__ import annotations

from datetime import timedelta

import pytest

from sf.accounts import (
    AccountError,
    SessionStore,
    TeamStore,
    UserStore,
    check_name,
    hash_password,
    verify_password,
)
from sf.db import Pool
from sf.web.security import LoginThrottle, safe_next

PASSWORD = "correct horse battery"


# ---- passwords and names -----------------------------------------------------------


def test_password_hash_round_trip() -> None:
    stored = hash_password(PASSWORD, n=2**10)
    assert stored.startswith("scrypt$1024$8$1$")
    assert verify_password(PASSWORD, stored)
    assert not verify_password(PASSWORD + "!", stored)
    assert hash_password(PASSWORD, n=2**10) != stored  # salted


@pytest.mark.parametrize("stored", ["", "plain", "bcrypt$1$2$3$4$5", "scrypt$x$8$1$AA==$AA=="])
def test_verify_rejects_malformed_hashes(stored: str) -> None:
    assert not verify_password(PASSWORD, stored)


@pytest.mark.parametrize("name", ["", "-x", "a b", "Ünï", "x" * 40, "a/b"])
def test_bad_names(name: str) -> None:
    with pytest.raises(AccountError):
        check_name(name)


def test_names_are_lower_cased() -> None:
    assert check_name("  Alexander ") == "alexander"


# ---- users -------------------------------------------------------------------------


async def test_create_and_authenticate(pool: Pool) -> None:
    users = UserStore(pool)
    assert await users.count() == 0
    user = await users.create("Alexander", PASSWORD, is_admin=True)
    assert (user.username, user.display_name, user.is_admin) == ("alexander", "alexander", True)
    assert await users.authenticate("ALEXANDER", PASSWORD) == user
    assert await users.authenticate("alexander", "wrong password") is None
    assert await users.authenticate("nobody", PASSWORD) is None
    with pytest.raises(AccountError, match="already exists"):
        await users.create("alexander", PASSWORD)
    with pytest.raises(AccountError, match="at least 10"):
        await users.create("bob", "short")


async def test_disabled_user_cannot_log_in_and_loses_sessions(pool: Pool) -> None:
    users, sessions = UserStore(pool), SessionStore(pool)
    user = await users.create("bob", PASSWORD)
    token = await sessions.create(user)
    assert (await sessions.get(token)) is not None
    await users.set_disabled("bob", True)
    assert await users.authenticate("bob", PASSWORD) is None
    assert await sessions.get(token) is None
    await users.set_disabled("bob", False)
    assert await users.authenticate("bob", PASSWORD) is not None
    assert await sessions.get(token) is None  # ended, not just hidden


async def test_password_change_ends_sessions(pool: Pool) -> None:
    users, sessions = UserStore(pool), SessionStore(pool)
    user = await users.create("bob", PASSWORD)
    token = await sessions.create(user)
    await users.set_password("bob", "another long password")
    assert await sessions.get(token) is None
    assert await users.authenticate("bob", "another long password") is not None
    with pytest.raises(AccountError, match="no user"):
        await users.set_password("nobody", "another long password")


async def test_github_login_link(pool: Pool) -> None:
    users, sessions = UserStore(pool), SessionStore(pool)
    bob = await users.create("bob", PASSWORD)
    await users.create("eve", PASSWORD)
    token = await sessions.create(bob)
    await users.set_github("bob", " @Bob-Smith ")
    assert (await users.get("bob")).github_login == "Bob-Smith"  # type: ignore[union-attr]
    assert await sessions.get(token) is not None  # linking doesn't log anyone out
    with pytest.raises(AccountError, match="already linked"):
        await users.set_github("eve", "bob-smith")  # GitHub logins ignore case
    for bad in ("-bob", "a b", "bob_smith", "x" * 40, ""):
        with pytest.raises(AccountError, match="not a GitHub login"):
            await users.set_github("eve", bad)
    await users.set_github("bob", None)
    assert (await users.get("bob")).github_login is None  # type: ignore[union-attr]
    with pytest.raises(AccountError, match="no user"):
        await users.set_github("nobody", "someone")


# ---- sessions ----------------------------------------------------------------------


async def test_session_lookup_and_expiry(pool: Pool) -> None:
    user = await UserStore(pool).create("bob", PASSWORD)
    live = SessionStore(pool)
    token = await live.create(user, user_agent="test", ip="127.0.0.1")
    session = await live.get(token)
    assert session is not None and session.user.username == "bob"
    assert len(session.csrf_token) > 30
    assert await live.get(token + "x") is None
    assert await live.get("") is None

    expired = SessionStore(pool, ttl=timedelta(seconds=-1))
    old = await expired.create(user)
    assert await expired.get(old) is None
    assert await live.purge_expired() == 1
    await live.delete(token)
    assert await live.get(token) is None


async def test_tokens_are_stored_hashed(pool: Pool) -> None:
    user = await UserStore(pool).create("bob", PASSWORD)
    token = await SessionStore(pool).create(user)
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT id FROM sessions")
        row = await cur.fetchone()
    assert row is not None and token.encode() not in bytes(row["id"])


# ---- teams -------------------------------------------------------------------------


async def test_teams(pool: Pool) -> None:
    users, teams = UserStore(pool), TeamStore(pool)
    await users.create("alice", PASSWORD)
    await users.create("bob", PASSWORD)
    await teams.create("Export")
    await teams.create("web")
    await teams.add("export", "bob")
    await teams.add("export", "alice")
    await teams.add("export", "alice")  # already a member: fine
    with pytest.raises(AccountError, match="no team"):
        await teams.add("nope", "bob")
    with pytest.raises(AccountError, match="no user"):
        await teams.add("export", "carol")
    with pytest.raises(AccountError, match="already exists"):
        await teams.create("export")
    listed = {t.name: t.members for t in await teams.list()}
    assert listed == {"export": ["alice", "bob"], "web": []}
    await teams.remove("export", "alice")
    assert {t.name: t.members for t in await teams.list()}["export"] == ["bob"]


# ---- login throttle and redirects --------------------------------------------------


def test_login_throttle_per_user_and_per_ip() -> None:
    now = [0.0]
    throttle = LoginThrottle(per_user=3, per_ip=5, window_s=60, clock=lambda: now[0])
    for _ in range(3):
        assert not throttle.blocked("bob", "1.1.1.1")
        throttle.failure("Bob", "1.1.1.1")
    assert throttle.blocked("bob", "2.2.2.2")  # the username is locked from anywhere
    assert not throttle.blocked("alice", "2.2.2.2")
    throttle.failure("alice", "1.1.1.1")
    throttle.failure("carol", "1.1.1.1")
    assert throttle.blocked("dave", "1.1.1.1")  # the address is locked for anyone
    now[0] = 61
    assert not throttle.blocked("bob", "1.1.1.1")  # the window passed
    throttle.failure("bob", "3.3.3.3")
    throttle.success("bob")
    assert throttle._failures.get(("user", "bob")) is None


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("/features?x=1", "/features?x=1"),
        ("", "/"),
        (None, "/"),
        ("https://evil.example/", "/"),
        ("//evil.example/", "/"),
        ("/\\evil.example", "/"),
        ("features", "/"),
    ],
)
def test_safe_next(target: str | None, expected: str) -> None:
    assert safe_next(target) == expected
