-- Event log (ARCHITECTURE.md §8.2): one row per event, keyed by its deterministic id.
CREATE TABLE events (
    seq          bigserial PRIMARY KEY,
    id           text NOT NULL UNIQUE,
    kind         text NOT NULL,
    source       text NOT NULL,
    repo         text NOT NULL,
    number       integer,
    actor        text,
    occurred_at  timestamptz NOT NULL,
    received_at  timestamptz NOT NULL DEFAULT now(),
    payload      jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX events_repo_number ON events (repo, number);

-- Poller snapshots (ARCHITECTURE.md §8.5): one JSON document per repo and branch.
CREATE TABLE poll_state (
    repo        text NOT NULL,
    branch      text NOT NULL,
    state       jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repo, branch)
);

-- Job queue (ARCHITECTURE.md §8.2): claimed with FOR UPDATE SKIP LOCKED, held by a lease.
CREATE TYPE job_status AS ENUM ('queued', 'running', 'done', 'dead');

CREATE TABLE jobs (
    id            bigserial PRIMARY KEY,
    kind          text NOT NULL,
    key           text,                      -- idempotency key, e.g. the event id
    payload       jsonb NOT NULL DEFAULT '{}',
    status        job_status NOT NULL DEFAULT 'queued',
    priority      integer NOT NULL DEFAULT 0,
    attempts      integer NOT NULL DEFAULT 0,
    max_attempts  integer NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
    run_after     timestamptz NOT NULL DEFAULT now(),
    locked_by     text,
    locked_until  timestamptz,
    last_error    text,
    result        jsonb,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz
);
-- At most one job per key: re-enqueuing the same key is a no-op.
CREATE UNIQUE INDEX jobs_key ON jobs (key) WHERE key IS NOT NULL;
CREATE INDEX jobs_ready ON jobs (priority DESC, run_after, id) WHERE status = 'queued';
CREATE INDEX jobs_leases ON jobs (locked_until) WHERE status = 'running';
