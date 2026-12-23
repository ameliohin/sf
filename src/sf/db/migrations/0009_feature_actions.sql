-- Feature actions and conversation in the factory UI (ARCHITECTURE.md §3.3; roadmap 3.3).

-- Pause stops new steps (no new agent runs or tasks); work already running finishes its
-- current step. Not a state: a feature is paused in whatever state it is in.
ALTER TABLE features ADD COLUMN paused_at timestamptz;
ALTER TABLE features ADD COLUMN paused_by text;

-- People write notes too: answers to the factory's questions and comments on a feature.
-- `author` is a factory username; NULL means the factory wrote it.
ALTER TABLE notes ADD COLUMN author text;
ALTER TABLE notes ADD COLUMN reply_to bigint REFERENCES notes (id) ON DELETE SET NULL;

-- A collapsible attachment under a note (the last draft, open feedback): shown folded,
-- rendered as Markdown like the body.
ALTER TABLE notes ADD COLUMN details_title text;
ALTER TABLE notes ADD COLUMN details text;
