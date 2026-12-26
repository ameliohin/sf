-- A repo's roadmap (roadmap Phase 6, ARCHITECTURE.md §5.8): milestones of features, shaped
-- in a chat with the roadmap agent and converted into feature requests one milestone at a time.

-- Every accepted change and every conversion is a new version of the whole roadmap, so the
-- history is the versions. `version` is 1, 2, … per repo: a save names the version it
-- started from and loses to another made meanwhile (the primary key).
CREATE TABLE roadmap_versions (
    repo        text NOT NULL,
    version     integer NOT NULL CHECK (version > 0),
    data        jsonb NOT NULL,           -- {milestones: [...], next_id}
    author      text,                     -- who accepted the change or converted
    summary     text NOT NULL DEFAULT '',
    message_id  bigint,                   -- the proposal it came from, if any
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repo, version)
);

-- The conversation: a person's message (`author` set) or the agent's reply (`author` NULL),
-- which may carry a proposed change made against `base_version`.
CREATE TABLE roadmap_messages (
    id            bigserial PRIMARY KEY,
    repo          text NOT NULL,
    author        text,
    body          text NOT NULL,
    proposal      jsonb,
    base_version  integer NOT NULL DEFAULT 0,
    status        text,                   -- a proposal: open | accepted | rejected | stale | superseded
    failed        boolean NOT NULL DEFAULT false,
    job_id        bigint UNIQUE,
    backend       text,
    cost_usd      numeric(10, 4) NOT NULL DEFAULT 0,
    decided_by    text,
    decided_at    timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX roadmap_messages_repo ON roadmap_messages (repo, id);

CREATE TRIGGER roadmap_versions_notify AFTER INSERT OR UPDATE OR DELETE ON roadmap_versions
    FOR EACH ROW EXECUTE FUNCTION sf_notify_change();
CREATE TRIGGER roadmap_messages_notify AFTER INSERT OR UPDATE OR DELETE ON roadmap_messages
    FOR EACH ROW EXECUTE FUNCTION sf_notify_change();
