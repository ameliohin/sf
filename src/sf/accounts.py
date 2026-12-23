"""Factory accounts (ARCHITECTURE.md §3.4): users, teams, passwords and web sessions.

Passwords are hashed with scrypt from the standard library. Hashing takes tens of
milliseconds on purpose, so the async helpers run it in a thread.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta
from typing import Literal

from psycopg import AsyncConnection, sql
from psycopg.errors import UniqueViolation
from psycopg.rows import DictRow
from pydantic import BaseModel

from sf.db import Pool

NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,38}$")
MIN_PASSWORD = 10

# scrypt cost: 128 * n * r bytes = 32 MiB of memory per hash.
_N, _R, _P, _DKLEN = 2**15, 8, 1, 32
_MAXMEM = 64 * 1024 * 1024


class AccountError(ValueError):
    """A bad username, password or team operation, with a message for the person."""


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def hash_password(password: str, *, n: int = _N) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=n, r=_R, p=_P, dklen=_DKLEN, maxmem=_MAXMEM
    )
    return f"scrypt${n}${_R}${_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(
            password.encode(),
            salt=base64.b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
            maxmem=_MAXMEM,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# Verified when the username doesn't exist, so a login takes the same time either way.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def check_name(name: str, what: str = "username") -> str:
    name = name.strip().lower()
    if not NAME.match(name):
        raise AccountError(
            f"{what} must be 1 to 39 characters: lower-case letters, digits, '-' or '_',"
            " starting with a letter or digit"
        )
    return name


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise AccountError(f"password must be at least {MIN_PASSWORD} characters")


class User(BaseModel):
    id: int
    username: str
    display_name: str
    is_admin: bool
    disabled: bool
    created_at: datetime
    # Their GitHub login: a pull request they open is theirs, so they can't approve it.
    github_login: str | None = None


_USER_COLUMNS = "id, username, display_name, is_admin, disabled, created_at, github_login"
GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")


class UserStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def count(self) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT count(*) AS n FROM users")
            row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def create(
        self,
        username: str,
        password: str,
        *,
        display_name: str | None = None,
        is_admin: bool = False,
    ) -> User:
        username = check_name(username)
        check_password(password)
        password_hash = await asyncio.to_thread(hash_password, password)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO users (username, display_name, password_hash, is_admin)"
                f" VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING {_USER_COLUMNS}",
                (username, (display_name or username).strip(), password_hash, is_admin),
            )
            row = await cur.fetchone()
        if row is None:
            raise AccountError(f"user {username!r} already exists")
        return User.model_validate(row)

    async def get(self, username: str) -> User | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE username = %s",
                (username.strip().lower(),),
            )
            row = await cur.fetchone()
        return User.model_validate(row) if row else None

    async def by_id(self, id: int) -> User | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(f"SELECT {_USER_COLUMNS} FROM users WHERE id = %s", (id,))
            row = await cur.fetchone()
        return User.model_validate(row) if row else None

    async def list(self) -> list[User]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(f"SELECT {_USER_COLUMNS} FROM users ORDER BY username")
            rows = await cur.fetchall()
        return [User.model_validate(row) for row in rows]

    async def authenticate(self, username: str, password: str) -> User | None:
        """The active user with this password, or None. Takes the same time whether or not
        the user exists."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT {_USER_COLUMNS}, password_hash FROM users WHERE username = %s",
                (username.strip().lower(),),
            )
            row = await cur.fetchone()
        stored = row["password_hash"] if row else _DUMMY_HASH
        ok = await asyncio.to_thread(verify_password, password, stored)
        if not ok or row is None or row["disabled"]:
            return None
        return User.model_validate(row)

    async def set_password(self, username: str, password: str) -> None:
        """Changes the password and ends every session of the user."""
        check_password(password)
        password_hash = await asyncio.to_thread(hash_password, password)
        await self._update(username, "password_hash", password_hash)

    async def set_disabled(self, username: str, disabled: bool) -> None:
        """Disabling a user also ends their sessions."""
        await self._update(username, "disabled", disabled)

    async def set_admin(self, username: str, is_admin: bool) -> None:
        await self._update(username, "is_admin", is_admin, end_sessions=False)

    async def set_github(self, username: str, login: str | None) -> None:
        """Link the account to a GitHub login (None unlinks it)."""
        if login is not None:
            login = login.strip().removeprefix("@")
            if not GITHUB_LOGIN.match(login):
                raise AccountError(f"{login!r} is not a GitHub login")
        try:
            await self._update(username, "github_login", login, end_sessions=False)
        except UniqueViolation:
            raise AccountError(f"another account is already linked to {login}") from None

    async def _update(
        self,
        username: str,
        column: Literal["password_hash", "disabled", "is_admin", "github_login"],
        value: object,
        *,
        end_sessions: bool = True,
    ) -> None:
        query = sql.SQL(
            "UPDATE users SET {} = %s, updated_at = now() WHERE username = %s RETURNING id"
        ).format(sql.Identifier(column))
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(query, (value, username.strip().lower()))
            row = await cur.fetchone()
            if row is None:
                raise AccountError(f"no user {username!r}")
            if end_sessions:
                await conn.execute("DELETE FROM sessions WHERE user_id = %s", (row["id"],))


class Team(BaseModel):
    name: str
    members: list[str]


class TeamStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def create(self, name: str) -> None:
        name = check_name(name, "team name")
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO teams (name) VALUES (%s) ON CONFLICT DO NOTHING RETURNING id",
                (name,),
            )
            if await cur.fetchone() is None:
                raise AccountError(f"team {name!r} already exists")

    async def add(self, team: str, username: str) -> None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO team_members (team_id, user_id)"
                " SELECT t.id, u.id FROM teams t, users u WHERE t.name = %s AND u.username = %s"
                " ON CONFLICT DO NOTHING RETURNING team_id",
                (team.strip().lower(), username.strip().lower()),
            )
            if await cur.fetchone() is None:
                await self._explain(conn, team, username)

    async def remove(self, team: str, username: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "DELETE FROM team_members m USING teams t, users u"
                " WHERE m.team_id = t.id AND m.user_id = u.id AND t.name = %s"
                " AND u.username = %s",
                (team.strip().lower(), username.strip().lower()),
            )

    async def list(self) -> list[Team]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT t.name, coalesce(array_agg(u.username ORDER BY u.username)"
                " FILTER (WHERE u.id IS NOT NULL), '{}') AS members"
                " FROM teams t LEFT JOIN team_members m ON m.team_id = t.id"
                " LEFT JOIN users u ON u.id = m.user_id GROUP BY t.name ORDER BY t.name"
            )
            rows = await cur.fetchall()
        return [Team.model_validate(row) for row in rows]

    @staticmethod
    async def _explain(conn: AsyncConnection[DictRow], team: str, username: str) -> None:
        """Called when an insert matched nothing: either the pair exists, or a name is wrong."""
        cur = await conn.execute(
            "SELECT (SELECT id FROM teams WHERE name = %s) AS team,"
            " (SELECT id FROM users WHERE username = %s) AS member",
            (team.strip().lower(), username.strip().lower()),
        )
        row = await cur.fetchone()
        assert row is not None
        if row["team"] is None:
            raise AccountError(f"no team {team!r}")
        if row["member"] is None:
            raise AccountError(f"no user {username!r}")
        # Both exist: the user was already a member, which is fine.


class Session(BaseModel):
    user: User
    csrf_token: str
    expires_at: datetime


def _token_id(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class SessionStore:
    """Server-side sessions. `create` returns the cookie token; the database keeps its hash."""

    TOUCH_EVERY = timedelta(minutes=5)

    def __init__(self, pool: Pool, *, ttl: timedelta = timedelta(days=30)) -> None:
        self.pool = pool
        self.ttl = ttl

    async def create(self, user: User, *, user_agent: str = "", ip: str = "") -> str:
        token = secrets.token_urlsafe(32)
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO sessions (id, user_id, csrf_token, expires_at, user_agent, ip)"
                " VALUES (%s, %s, %s, now() + %s, %s, %s)",
                (_token_id(token), user.id, secrets.token_urlsafe(32), self.ttl,
                 user_agent[:300], ip[:100]),
            )  # fmt: skip
        return token

    async def get(self, token: str) -> Session | None:
        """The live session for this cookie token. Expired sessions and disabled users count
        as no session."""
        if not token or len(token) > 200:
            return None
        token_id = _token_id(token)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT s.csrf_token, s.expires_at, s.last_seen_at,"
                f" {', '.join(f'u.{c}' for c in _USER_COLUMNS.split(', '))}"
                " FROM sessions s JOIN users u ON u.id = s.user_id"
                " WHERE s.id = %s AND s.expires_at > now() AND NOT u.disabled",
                (token_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            await conn.execute(
                "UPDATE sessions SET last_seen_at = now()"
                " WHERE id = %s AND last_seen_at < now() - %s",
                (token_id, self.TOUCH_EVERY),
            )
        user = User.model_validate(row)
        return Session(user=user, csrf_token=row["csrf_token"], expires_at=row["expires_at"])

    async def delete(self, token: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM sessions WHERE id = %s", (_token_id(token),))

    async def purge_expired(self) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute("DELETE FROM sessions WHERE expires_at <= now()")
        return cur.rowcount
