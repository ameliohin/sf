-- Revisions after review: a draft written for an open spec PR goes onto that PR's
-- branch, with one reply per review comment.
ALTER TABLE spec_drafts ADD COLUMN pr integer;           -- the spec PR being revised
ALTER TABLE spec_drafts ADD COLUMN branch text;          -- its branch
ALTER TABLE spec_drafts ADD COLUMN replies jsonb NOT NULL DEFAULT '[]';
CREATE INDEX features_spec_pr ON features (repo, ((data->'spec_pr'->>'number')::int));
