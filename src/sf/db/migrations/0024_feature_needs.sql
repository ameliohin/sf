-- Features that need other features (roadmap 5.5, ARCHITECTURE.md §5.9): `needs` are the
-- numbers of the features whose code must be on `main` before this one is planned. A draft
-- with `starts_when_ready_by` set starts by itself, as that person, once they are delivered.
ALTER TABLE features ADD COLUMN needs integer[] NOT NULL DEFAULT '{}';
ALTER TABLE features ADD COLUMN starts_when_ready_by text;
