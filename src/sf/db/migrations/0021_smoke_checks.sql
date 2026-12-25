-- Smoke checks (§5.6): the spec's HTTP checks against each environment the feature
-- deployed to, run with the verification. [{id, title, env, status, request, url, code, ...}]
ALTER TABLE verifications ADD COLUMN smoke jsonb NOT NULL DEFAULT '[]';
