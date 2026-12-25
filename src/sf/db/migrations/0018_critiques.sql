-- Spec and plan critics (roadmap 1.6, 1.8): one row per critic run on a revision. A retried
-- job finds its row instead of running (and paying) again. `error`: the critic failed and
-- the revision went to people without a critique.
CREATE TABLE critiques (
    id              bigserial PRIMARY KEY,
    repo            text NOT NULL,
    feature         integer NOT NULL,
    kind            text NOT NULL,              -- spec | plan
    draft_id        bigint NOT NULL,            -- the revision reviewed
    job_id          bigint NOT NULL UNIQUE,
    round           integer NOT NULL,           -- 1: the first critique of this review
    backend         text NOT NULL DEFAULT '',
    writer_backend  text,
    summary         text NOT NULL DEFAULT '',
    findings        jsonb NOT NULL DEFAULT '[]', -- [{severity, ref, problem, fix}]
    cost_usd        numeric(10, 4) NOT NULL DEFAULT 0,
    error           text,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX critiques_draft ON critiques (kind, draft_id);
CREATE TRIGGER critiques_notify AFTER INSERT OR UPDATE OR DELETE ON critiques
    FOR EACH STATEMENT EXECUTE FUNCTION sf_notify_change();
