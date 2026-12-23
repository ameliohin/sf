"""Passkeys (roadmap 3.1): both WebAuthn ceremonies end to end, against a software
authenticator (an EC P-256 key with "none" attestation) standing in for the browser."""

from __future__ import annotations

import hashlib
import json
import os
import struct
from typing import Any

import cbor2
import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import bytes_to_base64url as b64

from sf.accounts import UserStore
from sf.db import Pool
from sf.passkeys import PasskeyStore
from tests.test_feature_actions import client
from tests.test_web import PASSWORD, csrf_from, log_in

__all__ = ["client"]
RP_ID, ORIGIN = "testserver", "http://testserver"


class SoftKey:
    """A passkey: a key pair on a device, with a signature counter."""

    def __init__(self, origin: str = ORIGIN, rp_id: str = RP_ID) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id, self.count = os.urandom(16), 0
        self.origin, self.rp_id = origin, rp_id
        self.user_handle = b""

    def _client(self, kind: str, challenge: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin,
                           "crossOrigin": False}).encode()  # fmt: skip

    def create(self, options: dict[str, Any]) -> dict[str, Any]:
        self.user_handle = options["user"]["id"].encode()
        numbers = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"),
                            -3: numbers.y.to_bytes(32, "big")})  # fmt: skip
        flags = bytes([0x45])  # user present, user verified, attested credential data
        cred = struct.pack(">H", len(self.credential_id)) + self.credential_id
        auth = hashlib.sha256(self.rp_id.encode()).digest() + flags + bytes(4 + 16) + cred + cose
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return {"id": b64(self.credential_id), "rawId": b64(self.credential_id),
                "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": b64(self._client("webauthn.create",
                                                                 options["challenge"])),
                             "attestationObject": b64(attestation),
                             "transports": ["internal"]}}  # fmt: skip

    def get(self, options: dict[str, Any]) -> dict[str, Any]:
        self.count += 1
        client_data = self._client("webauthn.get", options["challenge"])
        auth = (hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x05])
                + struct.pack(">I", self.count))  # fmt: skip
        signature = self.key.sign(auth + hashlib.sha256(client_data).digest(),
                                  ec.ECDSA(hashes.SHA256()))  # fmt: skip
        return {"id": b64(self.credential_id), "rawId": b64(self.credential_id),
                "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": b64(client_data),
                             "authenticatorData": b64(auth), "signature": b64(signature),
                             "userHandle": b64(self.user_handle)}}  # fmt: skip


async def add_passkey(client: httpx.AsyncClient, key: SoftKey, name: str = "Laptop") -> Any:
    csrf = csrf_from((await client.get("/account")).text)
    headers = {"X-CSRF-Token": csrf}
    options = (await client.post("/account/passkeys/options", headers=headers)).json()
    assert options["rp"] == {"id": RP_ID, "name": "Software Factory"}
    assert options["authenticatorSelection"]["residentKey"] == "required"
    credential = key.create(options)
    response = await client.post("/account/passkeys", headers=headers,
                                 json={"credential": credential, "name": name})  # fmt: skip
    return response, credential, headers


async def passkey_login(client: httpx.AsyncClient, key: SoftKey, next: str = "/") -> Any:
    csrf = csrf_from((await client.get("/login")).text)
    headers = {"X-CSRF-Token": csrf}
    options = (await client.post("/login/passkey/options", headers=headers)).json()
    assert options["rpId"] == RP_ID and options.get("allowCredentials", []) == []
    return await client.post("/login/passkey", headers=headers,
                             json={"credential": key.get(options), "next": next})  # fmt: skip


async def log_out(client: httpx.AsyncClient) -> None:
    csrf = csrf_from((await client.get("/")).text)
    await client.post("/logout", data={"csrf_token": csrf})


async def test_add_a_passkey_then_log_in_with_it(pool: Pool, client: httpx.AsyncClient) -> None:
    users = UserStore(pool)
    await users.create("alexander", PASSWORD, display_name="Alexander")
    await log_in(client, "alexander")
    key = SoftKey()
    added, credential, headers = await add_passkey(client, key)
    assert added.status_code == 200 and added.json() == {"redirect": "/account?added=1"}
    page = (await client.get("/account?added=1")).text
    assert "Laptop" in page and "Passkey added" in page
    # The challenge is used once: the same response can't add it again.
    again = await client.post("/account/passkeys", headers=headers,
                              json={"credential": credential})  # fmt: skip
    assert again.status_code == 400 and "expired" in again.json()["error"]

    await log_out(client)
    assert (await client.get("/")).status_code == 303
    login = await passkey_login(client, key, next="/board")
    assert login.status_code == 200 and login.json() == {"redirect": "/board"}
    assert "Alexander" in (await client.get("/")).text  # logged in
    user = await users.get("alexander")
    assert user
    [stored] = await PasskeyStore(pool).for_user(user)
    assert stored.sign_count == 1 and stored.last_used_at is not None

    # Off-site `next` is refused, like the password login.
    await log_out(client)
    assert (await passkey_login(client, key, next="//evil.test")).json() == {"redirect": "/"}

    page = (await client.get("/account")).text
    removed = await client.post(f"/account/passkeys/{stored.id}/delete",
                                data={"csrf_token": csrf_from(page)})  # fmt: skip
    assert removed.status_code == 303 and await PasskeyStore(pool).for_user(user) == []
    await log_out(client)
    gone = await passkey_login(client, key)
    assert gone.status_code == 400 and "isn't registered" in gone.json()["error"]


async def test_bad_passkeys_are_refused(pool: Pool, client: httpx.AsyncClient) -> None:
    users = UserStore(pool)
    await users.create("alexander", PASSWORD)
    await log_in(client, "alexander")
    key = SoftKey()
    await add_passkey(client, key)
    phishing = SoftKey(origin="https://evil.test")
    phishing.key, phishing.credential_id = key.key, key.credential_id
    await log_out(client)

    wrong_origin = await passkey_login(client, phishing)
    assert wrong_origin.status_code == 400 and "didn't verify" in wrong_origin.json()["error"]
    stranger = await passkey_login(client, SoftKey())
    assert stranger.status_code == 400

    csrf = csrf_from((await client.get("/login")).text)
    no_csrf = await client.post("/login/passkey/options")
    assert no_csrf.status_code == 403
    no_challenge = await client.post("/login/passkey", headers={"X-CSRF-Token": csrf},
                                     json={"credential": key.get({"challenge": "x"})})  # fmt: skip
    assert no_challenge.status_code == 400 and "expired" in no_challenge.json()["error"]

    await users.set_disabled("alexander", True)
    disabled = await passkey_login(client, key)
    assert disabled.status_code == 400 and "disabled" in disabled.json()["error"]


async def test_adding_needs_a_session(client: httpx.AsyncClient) -> None:
    assert (await client.post("/account/passkeys/options")).status_code in (303, 401)
    assert (await client.get("/account")).status_code == 303
