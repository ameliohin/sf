-- Features and their state history (ARCHITECTURE.md §4.1). GitHub labels and the
-- status block mirror `features.state`; the reconciler repairs any drift.
CREATE TABLE features (
    repo           text NOT NULL,
    number         integer NOT NULL,
    title          text NOT NULL,
    state          text NOT NULL,
    started_by     text,
    spec_version   integer,
    plan_revision  integer,
    cost_usd       numeric(10, 4) NOT NULL DEFAULT 0,
    data           jsonb NOT NULL DEFAULT '{}',
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repo, number)
);

CREATE TABLE feature_transitions (
    id          bigserial PRIMARY KEY,
    repo        text NOT NULL,
    number      integer NOT NULL,
    from_state  text,
    to_state    text NOT NULL,
    reason      text NOT NULL DEFAULT '',
    actor       text,
    at          timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (repo, number) REFERENCES features (repo, number) ON DELETE CASCADE
);
CREATE INDEX feature_transitions_feature ON feature_transitions (repo, number, id);
