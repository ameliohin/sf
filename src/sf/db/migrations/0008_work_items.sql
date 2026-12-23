-- Work items owned by the factory (ARCHITECTURE.md §2, §3; roadmap 3.2). Features and
-- tasks no longer mirror GitHub issues. Decided 2026-12-23: start fresh, so the
-- GitHub-era features, tasks and their pending jobs are removed.

-- Feature numbers are the factory's own. They continue after the highest number used
-- so far, so a new feature's `specs/<n>-…` folder never collides with an old one.
CREATE SEQUENCE feature_numbers;
SELECT setval('feature_numbers', COALESCE((SELECT max(number) FROM features), 0) + 1, false);

DELETE FROM jobs
WHERE status IN ('queued', 'running')
  AND split_part(kind, '.', 1) IN ('feature', 'spec', 'plan', 'task', 'pr');
TRUNCATE features, feature_transitions, spec_drafts, plan_drafts, tasks, task_runs;

ALTER TABLE features ADD COLUMN description text NOT NULL DEFAULT '';
ALTER TABLE features ADD COLUMN created_by text;      -- factory username
ALTER TABLE features ADD COLUMN owner text;           -- factory username: the feature_owner role

ALTER TABLE tasks DROP COLUMN issue_number;
ALTER TABLE tasks DROP COLUMN issue_id;
ALTER TABLE tasks ADD COLUMN title text NOT NULL DEFAULT '';

-- Until approvals move into the factory (roadmap 3.7), spec, plan and code approvals are
-- still GitHub PR reviews: this links an account to the GitHub login that reviews.
ALTER TABLE users ADD COLUMN github_login text;
-- GitHub logins are case-insensitive: one account per login, however it is spelled.
CREATE UNIQUE INDEX users_github_login ON users (lower(github_login));

-- What the factory tells people about a feature or one of its tasks (replaces the
-- comments it used to post on issues). `marker` makes posting idempotent.
CREATE TABLE notes (
    id          bigserial PRIMARY KEY,
    repo        text NOT NULL,
    feature     integer NOT NULL,
    task_key    text,                 -- NULL: about the feature as a whole
    kind        text NOT NULL,        -- info | success | warning | question
    body        text NOT NULL,        -- Markdown
    marker      text UNIQUE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (repo, feature) REFERENCES features (repo, number) ON DELETE CASCADE
);
CREATE INDEX notes_feature ON notes (repo, feature, id);
