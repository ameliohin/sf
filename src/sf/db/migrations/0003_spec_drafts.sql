-- Spec drafts written by the spec writer (ARCHITECTURE.md §5.1). A valid draft
-- becomes the content of the spec PR; invalid final drafts are kept for diagnosis.
CREATE TABLE spec_drafts (
    id          bigserial PRIMARY KEY,
    repo        text NOT NULL,
    number      integer NOT NULL,
    job_id      bigint NOT NULL UNIQUE,  -- one draft per job: a retried job reuses it
    version     integer NOT NULL,
    path        text NOT NULL,           -- specs/<n>-<slug>/spec.md
    base_sha    text NOT NULL,           -- the commit the writer read
    markdown    text NOT NULL,
    summary     text NOT NULL DEFAULT '',
    valid       boolean NOT NULL,
    issues      jsonb NOT NULL DEFAULT '[]',
    attempts    integer NOT NULL,
    cost_usd    numeric(10, 4) NOT NULL DEFAULT 0,
    transcripts jsonb NOT NULL DEFAULT '[]',
    created_at  timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (repo, number) REFERENCES features (repo, number) ON DELETE CASCADE
);
CREATE INDEX spec_drafts_feature ON spec_drafts (repo, number, id);
