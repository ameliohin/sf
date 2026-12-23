-- Passkeys (ARCHITECTURE.md §3.4): WebAuthn credentials, a login without a password.
-- Discoverable credentials: the browser offers the account, no username typed.
CREATE TABLE passkeys (
    id             bigserial PRIMARY KEY,
    user_id        bigint NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    credential_id  bytea NOT NULL UNIQUE,
    public_key     bytea NOT NULL,          -- COSE
    sign_count     bigint NOT NULL DEFAULT 0,
    name           text NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    last_used_at   timestamptz
);
CREATE INDEX passkeys_user ON passkeys (user_id);
