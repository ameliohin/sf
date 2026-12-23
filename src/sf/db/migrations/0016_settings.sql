-- Factory settings (ARCHITECTURE.md §9.1, roadmap 5.6): operational settings that admins
-- edit in the UI: models and routing per role, the fallback order, the coder limit,
-- workers, the digest hour. Every save is a new version; the newest of each scope is in
-- force. Scope '' is the whole factory, 'owner/name' a repo's overrides of some roles.
CREATE TABLE settings_versions (
    id      bigserial PRIMARY KEY,
    scope   text NOT NULL DEFAULT '',
    data    jsonb NOT NULL,
    author  text NOT NULL,              -- a username, or `sf` for what the server wrote
    note    text NOT NULL DEFAULT '',
    at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX settings_versions_scope ON settings_versions (scope, id DESC);

-- `sf serve` applies a new version at once: it listens like the UI does (0011).
CREATE TRIGGER settings_versions_notify AFTER INSERT OR UPDATE OR DELETE ON settings_versions
    FOR EACH STATEMENT EXECUTE FUNCTION sf_notify_change();

-- Which model each run used, so spending can be compared by model. NULL: the backend's
-- default, or a run from before this column.
ALTER TABLE agent_runs ADD COLUMN model text;
