-- Plan drafts (ARCHITECTURE.md §5.3): one row per `plan.draft` job, like spec_drafts.
CREATE TABLE plan_drafts (
    id           bigserial PRIMARY KEY,
    repo         text NOT NULL,
    number       integer NOT NULL,
    job_id       bigint NOT NULL UNIQUE,
    revision     integer NOT NULL,
    path         text NOT NULL,
    spec_sha     text NOT NULL,             -- the merged spec the plan is built from
    base_sha     text NOT NULL,             -- the commit the plan branch starts from
    markdown     text NOT NULL,
    summary      text NOT NULL,
    valid        boolean NOT NULL,
    issues       jsonb NOT NULL DEFAULT '[]',
    attempts     integer NOT NULL,
    cost_usd     numeric(10, 4) NOT NULL DEFAULT 0,
    transcripts  jsonb NOT NULL DEFAULT '[]',
    pr           integer,                   -- set when revising an open plan PR
    branch       text,
    replies      jsonb NOT NULL DEFAULT '[]',
    created_at   timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (repo, number) REFERENCES features (repo, number) ON DELETE CASCADE
);

-- Task keys ↔ task issues (ARCHITECTURE.md §5.4). The plan never stores issue numbers.
CREATE TABLE tasks (
    repo           text NOT NULL,
    feature        integer NOT NULL,
    key            text NOT NULL,           -- "T1"
    issue_number   integer NOT NULL,
    issue_id       bigint NOT NULL,         -- the REST id, for sub-issue and dependency calls
    state          text NOT NULL,           -- the task state machine (§4.3)
    plan_revision  integer NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repo, feature, key),
    UNIQUE (repo, issue_number),
    FOREIGN KEY (repo, feature) REFERENCES features (repo, number) ON DELETE CASCADE
);

CREATE INDEX features_plan_pr ON features (repo, ((data->'plan_pr'->>'number')::int));
