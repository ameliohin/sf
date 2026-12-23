-- Reviews, approvals and merges in the factory (ARCHITECTURE.md §3.3, §6.1; roadmap
-- 3.4-3.7). GitHub PR reviews no longer count for anything.

-- The approvals log: append-only. Each record says who decided what about exactly which
-- content: a spec or plan revision's content hash, or a code change's head commit SHA.
-- A person's latest record for a subject is their word on it; a new revision or a new
-- push is a new subject, so older approvals never cover it.
CREATE TABLE approvals (
    id          bigserial PRIMARY KEY,
    repo        text NOT NULL,
    feature     integer,              -- NULL: a pull request a person opened (no feature)
    task_key    text,                 -- code reviews of a task
    pr          integer,              -- code reviews: the PR
    gate        text NOT NULL,        -- spec | plan | code
    subject     text NOT NULL,        -- sha256:<content hash> or a commit SHA
    revision    bigint,               -- spec and plan: the draft (revision) id
    username    text NOT NULL,        -- a factory user, or sf:code_reviewer (the agent)
    verdict     text NOT NULL,        -- approve | request_changes | withdraw
    body        text NOT NULL DEFAULT '',
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX approvals_subject ON approvals (repo, gate, subject, id);
CREATE INDEX approvals_feature ON approvals (repo, feature, id);

-- Review threads: comments anchored to a spec section or AC, a plan task, or a diff
-- line. Requesting changes sends every open thread to the agent; it replies in each.
CREATE TABLE review_comments (
    id           bigserial PRIMARY KEY,
    repo         text NOT NULL,
    feature      integer,
    task_key     text,
    pr           integer,
    gate         text NOT NULL,       -- spec | plan | code
    subject      text NOT NULL,       -- what it was written on (hash or SHA)
    revision     bigint,
    anchor       text NOT NULL DEFAULT '',  -- "AC-2", "## Behavior", "T3", "path:line", ""
    author       text,                -- factory user; NULL: an agent
    body         text NOT NULL,
    parent       bigint REFERENCES review_comments (id) ON DELETE CASCADE,
    resolved_at  timestamptz,
    resolved_by  text,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX review_comments_item ON review_comments (repo, gate, feature, task_key, pr, id);

-- Human edits are revisions too (§3.3): the person who wrote one, NULL for the agent.
ALTER TABLE spec_drafts ADD COLUMN author text;
ALTER TABLE plan_drafts ADD COLUMN author text;

-- The merge log: every change SF merged into main, pinned to the SHA the gate passed on.
-- The reconciler checks each new commit on main against it (§8.4).
CREATE TABLE merges (
    id          bigserial PRIMARY KEY,
    repo        text NOT NULL,
    pr          integer NOT NULL,
    kind        text NOT NULL,        -- spec | plan | task | pull
    feature     integer,
    task_key    text,
    head_sha    text NOT NULL,        -- what the gate approved
    merge_sha   text NOT NULL,        -- the commit that landed on main
    approvers   jsonb NOT NULL DEFAULT '[]',
    gate        text NOT NULL DEFAULT '',  -- the gate's summary at merge time
    merged_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (repo, merge_sha)
);

-- What the task screen shows without asking GitHub: the PR's files (with patches) and
-- CI results on each head commit SF looked at.
CREATE TABLE code_snapshots (
    repo        text NOT NULL,
    pr          integer NOT NULL,
    head_sha    text NOT NULL,
    files       jsonb NOT NULL DEFAULT '[]',
    checks      jsonb NOT NULL DEFAULT '[]',
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repo, pr, head_sha)
);

-- Pull requests people opened (§6.1): not a spec, plan or task. They go through the code
-- gate in the factory like the agents' work, with a human always required.
CREATE TABLE pulls (
    repo        text NOT NULL,
    number      integer NOT NULL,
    title       text NOT NULL DEFAULT '',
    author      text,                 -- the GitHub login
    url         text NOT NULL DEFAULT '',
    head_sha    text NOT NULL,
    head_ref    text NOT NULL DEFAULT '',
    state       text NOT NULL DEFAULT 'open',  -- open | merged | closed
    data        jsonb NOT NULL DEFAULT '{}',   -- the gate's last word, the merge
    opened_at   timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repo, number)
);

-- Commits on main that didn't come through the merge path (§8.4). Merging stops until
-- an admin acknowledges each one.
CREATE TABLE foreign_commits (
    repo            text NOT NULL,
    sha             text NOT NULL,
    message         text NOT NULL DEFAULT '',
    author          text,
    seen_at         timestamptz NOT NULL DEFAULT now(),
    acknowledged_by text,
    acknowledged_at timestamptz,
    PRIMARY KEY (repo, sha)
);
CREATE INDEX foreign_commits_open ON foreign_commits (repo) WHERE acknowledged_at IS NULL;

-- How main is protected, as the watch last saw it (§6.6): the UI shows it without GitHub.
CREATE TABLE repo_status (
    repo        text PRIMARY KEY,
    protection  text NOT NULL,             -- ruleset | unprotected
    problems    jsonb NOT NULL DEFAULT '[]',
    checked_at  timestamptz NOT NULL DEFAULT now()
);
