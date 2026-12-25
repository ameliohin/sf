-- Agent transcripts on the screens (roadmap 5.3), Telegram (5.4) and reminders (4.5).

-- A run's name is its transcript file's name without `.jsonl` (`coder-1a2b3c4d5e`): the
-- UI's address of the run, the same while it runs and after it is in the ledger.
ALTER TABLE agent_runs ADD COLUMN run text;
UPDATE agent_runs SET run = substring(transcript FROM '([^/]+)\.jsonl$') WHERE transcript IS NOT NULL;
CREATE INDEX agent_runs_run ON agent_runs (run);
CREATE INDEX agent_runs_feature ON agent_runs (repo, feature, task);
CREATE TRIGGER agent_runs_notify AFTER INSERT OR UPDATE OR DELETE ON agent_runs
    FOR EACH STATEMENT EXECUTE FUNCTION sf_notify_change();

-- Agents running now: a row from the start of a run to its record in the ledger, so the
-- screens can show the run and its transcript as it is written. `sf serve` clears what a
-- crash left behind when it starts.
CREATE TABLE running_agents (
    id          bigserial PRIMARY KEY,
    started_at  timestamptz NOT NULL DEFAULT now(),
    repo        text NOT NULL,
    feature     integer,
    task        text,
    role        text NOT NULL,
    backend     text NOT NULL,
    model       text,
    run         text,                   -- set once the backend names its transcript
    transcript  text
);
CREATE TRIGGER running_agents_notify AFTER INSERT OR DELETE ON running_agents
    FOR EACH STATEMENT EXECUTE FUNCTION sf_notify_change();

-- Telegram (5.4): a person links their chat by sending the bot a one-time code from their
-- account page. Notifications then go to that chat too.
CREATE TABLE telegram_links (
    username    text PRIMARY KEY REFERENCES users (username) ON DELETE CASCADE ON UPDATE CASCADE,
    chat_id     bigint,                 -- NULL: a code was made, not used yet
    code        text UNIQUE,            -- NULL once used
    code_until  timestamptz,
    chat_name   text NOT NULL DEFAULT '',
    linked_at   timestamptz,
    error       text                    -- the last delivery failure, shown on the account page
);
CREATE TRIGGER telegram_links_notify AFTER INSERT OR UPDATE OR DELETE ON telegram_links
    FOR EACH STATEMENT EXECUTE FUNCTION sf_notify_change();

-- Which notifications went to Telegram. Only those made after the chat was linked are
-- sent; a failed send is retried on the next pass, up to a day.
ALTER TABLE notifications ADD COLUMN sent_at timestamptz;
ALTER TABLE notifications ADD COLUMN send_error text;
CREATE INDEX notifications_unsent ON notifications (created_at) WHERE sent_at IS NULL;

-- Where the Telegram poller is in the bot's updates.
CREATE TABLE telegram_state (
    id          integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    offset_id   bigint NOT NULL DEFAULT 0,
    bot_name    text NOT NULL DEFAULT ''
);
