-- Backups (ARCHITECTURE.md §8.6): the factory database holds the only copy of features,
-- reviews and approvals. Each daily dump is restored into a scratch database to prove it
-- works; this log is what the Admin page and the admins' inbox show.
CREATE TABLE backups (
    id          bigserial PRIMARY KEY,
    file        text NOT NULL,             -- the dump's file name, in backup_dir
    size        bigint NOT NULL DEFAULT 0,
    sha256      text NOT NULL DEFAULT '',
    verified    boolean NOT NULL DEFAULT false,
    migration   integer,                   -- the schema version the restore found
    counts      jsonb NOT NULL DEFAULT '{}',
    error       text,
    created_at  timestamptz NOT NULL DEFAULT now()
);
