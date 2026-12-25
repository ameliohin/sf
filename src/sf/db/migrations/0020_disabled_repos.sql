-- Repos an admin turned SF off for (§8.6). The App may still cover them: SF doesn't poll
-- them, and their queued jobs wait until the repo is on again. A row means off.
CREATE TABLE disabled_repos (
    repo         text PRIMARY KEY,
    disabled_by  text NOT NULL,
    disabled_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TRIGGER disabled_repos_notify AFTER INSERT OR UPDATE OR DELETE ON disabled_repos
    FOR EACH ROW EXECUTE FUNCTION sf_notify_change();
