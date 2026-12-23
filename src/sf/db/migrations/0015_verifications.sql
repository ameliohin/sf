-- Feature verification (ARCHITECTURE.md §5.6): one row per verifier job, with the report
-- for every acceptance criterion. A retried job finds its row instead of running again.
CREATE TABLE verifications (
    id           bigserial PRIMARY KEY,
    repo         text NOT NULL,
    feature      integer NOT NULL,
    job_id       bigint NOT NULL UNIQUE,
    sha          text NOT NULL,               -- the commit of main that was checked
    passed       boolean NOT NULL,
    report       jsonb NOT NULL,              -- [{id, title, status, tests, output, ...}]
    cost_usd     numeric(10, 4) NOT NULL DEFAULT 0,
    transcripts  jsonb NOT NULL DEFAULT '[]',
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX verifications_feature ON verifications (repo, feature);
