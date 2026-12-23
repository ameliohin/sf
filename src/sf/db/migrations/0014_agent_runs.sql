-- The cost ledger (ARCHITECTURE.md §8.6): one row per agent run, failed runs included,
-- so spending can be summed by day and by repo. Feature and task totals stay as they are.
CREATE TABLE agent_runs (
    id             bigserial PRIMARY KEY,
    at             timestamptz NOT NULL DEFAULT now(),
    repo           text NOT NULL,
    feature        integer,                  -- NULL: a run for no feature
    task           text,                     -- the task key, e.g. T2
    role           text NOT NULL,
    backend        text NOT NULL,
    ok             boolean NOT NULL,
    error          text,
    input_tokens   bigint NOT NULL DEFAULT 0,
    output_tokens  bigint NOT NULL DEFAULT 0,
    cost_usd       numeric(10, 4) NOT NULL DEFAULT 0,  -- as the backend reports it
    duration_s     real NOT NULL DEFAULT 0,
    transcript     text
);
CREATE INDEX agent_runs_repo_at ON agent_runs (repo, at);
CREATE INDEX agent_runs_at ON agent_runs (at);

-- A repo whose daily budget is used up: written when the scheduler or planning holds work
-- back, so the UI can say why nothing starts. Only today's row means anything.
CREATE TABLE budget_holds (
    repo       text PRIMARY KEY,
    day        date NOT NULL,
    spent_usd  numeric(10, 4) NOT NULL,
    limit_usd  numeric(10, 4) NOT NULL,
    at         timestamptz NOT NULL DEFAULT now()
);
