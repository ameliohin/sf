"""Passkeys (ARCHITECTURE.md §3.4): log in with a WebAuthn credential instead of a password.

A logged-in person adds passkeys on their account page; the login page then offers "Log
in with a passkey", and the browser picks the account (discoverable credentials), so no
username is typed. The server keeps each ceremony's challenge for five minutes, bound to
the session or the pre-login CSRF cookie that asked for it, and uses it once.

The relying party is the UI's host: `web_public_url` when set, else the address the browser
used. Browsers allow passkeys only over HTTPS, or on localhost.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from pydantic import BaseModel
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes
from webauthn.helpers.exceptions import InvalidAuthenticationResponse, InvalidRegistrationResponse
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from sf.accounts import User, UserStore
from sf.db import Pool

RP_NAME = "Software Factory"
CHALLENGE_TTL_S = 300


class PasskeyError(ValueError):
    pass


class Passkey(BaseModel):
    id: int
    user_id: int
    credential_id: bytes
    public_key: bytes
    sign_count: int
    name: str
    created_at: datetime
    last_used_at: datetime | None = None


class PasskeyStore:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def add(self, user: User, *, credential_id: bytes, public_key: bytes,
                  sign_count: int, name: str) -> Passkey:  # fmt: skip
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO passkeys (user_id, credential_id, public_key, sign_count, name)"
                " VALUES (%s, %s, %s, %s, %s) RETURNING *",
                (user.id, credential_id, public_key, sign_count, name),
            )
            row = await cur.fetchone()
        assert row is not None
        return Passkey.model_validate(row)

    async def for_user(self, user: User) -> list[Passkey]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM passkeys WHERE user_id = %s ORDER BY created_at", (user.id,)
            )
            rows = await cur.fetchall()
        return [Passkey.model_validate(r) for r in rows]

    async def by_credential(self, credential_id: bytes) -> Passkey | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM passkeys WHERE credential_id = %s", (credential_id,)
            )
            row = await cur.fetchone()
        return Passkey.model_validate(row) if row else None

    async def used(self, passkey: Passkey, sign_count: int) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE passkeys SET sign_count = %s, last_used_at = now() WHERE id = %s",
                (sign_count, passkey.id),
            )

    async def delete(self, user: User, id: int) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM passkeys WHERE user_id = %s AND id = %s", (user.id, id)
            )
            return cur.rowcount == 1


class Passkeys:
    """The two WebAuthn ceremonies: adding a passkey, and logging in with one."""

    def __init__(self, store: PasskeyStore, users: UserStore, *,
                 clock: Callable[[], float] = time.monotonic) -> None:  # fmt: skip
        self.store, self.users, self.clock = store, users, clock
        self._challenges: dict[str, tuple[bytes, float]] = {}

    def _keep(self, binding: str, challenge: bytes) -> None:
        now = self.clock()
        self._challenges = {k: v for k, v in self._challenges.items() if v[1] > now}
        self._challenges[binding] = (challenge, now + CHALLENGE_TTL_S)

    def _take(self, binding: str) -> bytes:
        found = self._challenges.pop(binding, None)
        if found is None or found[1] <= self.clock():
            raise PasskeyError("the passkey request expired: try again")
        return found[0]

    async def registration_options(self, user: User, binding: str, rp_id: str) -> str:
        existing = await self.store.for_user(user)
        options = generate_registration_options(
            rp_id=rp_id, rp_name=RP_NAME, user_id=str(user.id).encode(),
            user_name=user.username, user_display_name=user.display_name,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.PREFERRED,
            ),
            exclude_credentials=[PublicKeyCredentialDescriptor(id=p.credential_id)
                                 for p in existing],
        )  # fmt: skip
        self._keep(binding, options.challenge)
        return options_to_json(options)

    async def register(self, user: User, binding: str, credential: dict[str, Any], *,
                       rp_id: str, origin: str, name: str) -> Passkey:  # fmt: skip
        challenge = self._take(binding)
        try:
            verified = verify_registration_response(
                credential=credential, expected_challenge=challenge, expected_rp_id=rp_id,
                expected_origin=origin,
            )  # fmt: skip
        except (InvalidRegistrationResponse, ValueError, KeyError, TypeError) as exc:
            raise PasskeyError(f"the browser's passkey wasn't accepted: {exc}") from exc
        if await self.store.by_credential(verified.credential_id):
            raise PasskeyError("this passkey is already registered")
        label = name.strip()[:60] or f"Passkey {len(await self.store.for_user(user)) + 1}"
        return await self.store.add(user, credential_id=verified.credential_id,
                                    public_key=verified.credential_public_key,
                                    sign_count=verified.sign_count, name=label)  # fmt: skip

    def authentication_options(self, binding: str, rp_id: str) -> str:
        options = generate_authentication_options(
            rp_id=rp_id, user_verification=UserVerificationRequirement.PREFERRED
        )
        self._keep(binding, options.challenge)
        return options_to_json(options)

    async def authenticate(self, binding: str, credential: dict[str, Any], *,
                           rp_id: str, origin: str) -> User:  # fmt: skip
        challenge = self._take(binding)
        try:
            raw_id = base64url_to_bytes(credential["rawId"])
        except (KeyError, TypeError, ValueError) as exc:
            raise PasskeyError("not a passkey response") from exc
        passkey = await self.store.by_credential(raw_id)
        if passkey is None:
            raise PasskeyError("this passkey isn't registered here")
        try:
            verified = verify_authentication_response(
                credential=credential, expected_challenge=challenge, expected_rp_id=rp_id,
                expected_origin=origin, credential_public_key=passkey.public_key,
                credential_current_sign_count=passkey.sign_count,
            )  # fmt: skip
        except (InvalidAuthenticationResponse, ValueError, KeyError, TypeError) as exc:
            raise PasskeyError(f"the passkey didn't verify: {exc}") from exc
        await self.store.used(passkey, verified.new_sign_count)
        user = await self.users.by_id(passkey.user_id)
        if user is None or user.disabled:
            raise PasskeyError("this account is disabled")
        return user


def parse_credential(body: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
    """The JSON a page posts: `{"credential": {...}, ...}` → the credential and the rest."""
    try:
        data = json.loads(body or b"{}")
    except json.JSONDecodeError as exc:
        raise PasskeyError("not JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("credential"), dict):
        raise PasskeyError("no credential")
    return data.pop("credential"), data
