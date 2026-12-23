-- Live updates and notifications (ARCHITECTURE.md §8.7).

-- Every change to what the UI shows sends a NOTIFY on `sf_changes` with the table's name.
-- Statement-level, so a batch of rows is one notification; Postgres also folds identical
-- notifications within a transaction. Browsers get it over SSE and refresh.
CREATE FUNCTION sf_notify_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('sf_changes', TG_TABLE_NAME);
    RETURN NULL;
END $$;

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['features', 'tasks', 'notes', 'spec_drafts', 'plan_drafts',
                             'approvals', 'review_comments', 'pulls', 'foreign_commits',
                             'repo_status', 'merges']
    LOOP
        IF to_regclass(t) IS NOT NULL THEN
            EXECUTE format('CREATE TRIGGER %I AFTER INSERT OR UPDATE OR DELETE ON %I'
                           ' FOR EACH STATEMENT EXECUTE FUNCTION sf_notify_change()',
                           t || '_notify', t);
        END IF;
    END LOOP;
END $$;

-- What reached a person: an item entering their inbox, or the daily digest. `key` makes
-- both idempotent: an item that leaves and comes back (a new `since`) is a new key.
CREATE TABLE notifications (
    id          bigserial PRIMARY KEY,
    username    text NOT NULL REFERENCES users (username) ON DELETE CASCADE ON UPDATE CASCADE,
    key         text NOT NULL,
    kind        text NOT NULL,            -- waiting | digest
    title       text NOT NULL,
    body        text NOT NULL DEFAULT '', -- Markdown
    url         text NOT NULL DEFAULT '/',
    created_at  timestamptz NOT NULL DEFAULT now(),
    read_at     timestamptz,
    UNIQUE (username, key)
);
CREATE INDEX notifications_unread ON notifications (username, created_at DESC)
    WHERE read_at IS NULL;
CREATE TRIGGER notifications_notify AFTER INSERT OR UPDATE OR DELETE ON notifications
    FOR EACH STATEMENT EXECUTE FUNCTION sf_notify_change();
