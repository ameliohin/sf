-- What a feature or task is doing now (roadmap 7.1): a job's start, since `updated_at`
-- moves with every heartbeat, and a NOTIFY when a job is queued, starts or ends, so the
-- screens' step lines follow the queue. The frequent notification scans are left out.
ALTER TABLE jobs ADD COLUMN started_at timestamptz;
CREATE TRIGGER jobs_notify AFTER INSERT OR UPDATE OF status ON jobs
    FOR EACH ROW WHEN (NEW.kind <> 'notify.scan') EXECUTE FUNCTION sf_notify_change();
