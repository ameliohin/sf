-- Live-update triggers fire per changed row, not per statement. A statement trigger fired
-- even for an UPDATE that matched no rows: a page marking its notifications read on every
-- render then woke every open page, which reloaded, rendered and marked again, several
-- times a second. NOTIFY merges identical payloads within a transaction, so bulk changes
-- still send one event per table.
DO $$
DECLARE r record;
BEGIN
    FOR r IN
        SELECT t.tgname, c.relname, pg_get_triggerdef(t.oid) AS def
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_proc p ON p.oid = t.tgfoid
        WHERE p.proname = 'sf_notify_change' AND NOT t.tgisinternal
          AND (t.tgtype & 1) = 0  -- statement level
    LOOP
        EXECUTE format('DROP TRIGGER %I ON %I', r.tgname, r.relname);
        EXECUTE replace(r.def, 'FOR EACH STATEMENT', 'FOR EACH ROW');
    END LOOP;
END $$;
