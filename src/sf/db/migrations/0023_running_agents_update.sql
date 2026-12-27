-- A running agent's row gets its transcript just after it starts (an UPDATE): pages showing
-- it reload then too, so the link to watch the run appears without waiting for its end.
DROP TRIGGER running_agents_notify ON running_agents;
CREATE TRIGGER running_agents_notify AFTER INSERT OR UPDATE OR DELETE ON running_agents
    FOR EACH ROW EXECUTE FUNCTION sf_notify_change();
