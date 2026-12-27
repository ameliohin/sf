-- Commands the factory itself runs in the sandbox for a task or a feature: the coder's lint,
-- format and test checks after its agent is done, and the verifier's tests per criterion.
-- They can take minutes with no agent running, so the screens show them while they run.
-- A row lives from the command's start to its end; `sf serve` clears what a crash left.
CREATE TABLE running_checks (
    id          bigserial PRIMARY KEY,
    started_at  timestamptz NOT NULL DEFAULT now(),
    repo        text NOT NULL,
    feature     integer NOT NULL,
    task        text,                   -- NULL: the feature's verification
    step        text NOT NULL,          -- what it is for: checks, tests, verification
    command     text NOT NULL
);
CREATE TRIGGER running_checks_notify AFTER INSERT OR DELETE ON running_checks
    FOR EACH STATEMENT EXECUTE FUNCTION sf_notify_change();
