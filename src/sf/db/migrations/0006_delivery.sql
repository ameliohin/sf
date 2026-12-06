-- Delivery (ARCHITECTURE.md §4.3): a task's PR, attempts and spend, and one row
-- per coder job so a retried job finds the commit an earlier attempt made.
ALTER TABLE tasks ADD COLUMN attempts integer NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN branch text;
ALTER TABLE tasks ADD COLUMN pr integer;
ALTER TABLE tasks ADD COLUMN cost_usd numeric(10, 4) NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN data jsonb NOT NULL DEFAULT '{}';
CREATE INDEX tasks_pr ON tasks (repo, pr) WHERE pr IS NOT NULL;
CREATE INDEX tasks_state ON tasks (repo, state);

CREATE TABLE task_runs (
    id           bigserial PRIMARY KEY,
    repo         text NOT NULL,
    feature      integer NOT NULL,
    key          text NOT NULL,
    job_id       bigint NOT NULL UNIQUE,
    status       text NOT NULL,             -- done | spec_problem | blocked | failed
    summary      text NOT NULL DEFAULT '',
    base_sha     text NOT NULL,
    commit_sha   text,                      -- the commit SF made, if any
    changed      jsonb NOT NULL DEFAULT '[]',
    tests        jsonb NOT NULL DEFAULT '{}',  -- command, exit code, output tail
    problems     jsonb NOT NULL DEFAULT '[]',  -- why attempts were rejected
    attempts     integer NOT NULL,
    cost_usd     numeric(10, 4) NOT NULL DEFAULT 0,
    transcripts  jsonb NOT NULL DEFAULT '[]',
    created_at   timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (repo, feature, key) REFERENCES tasks (repo, feature, key) ON DELETE CASCADE
);
