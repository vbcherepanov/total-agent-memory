-- PostgreSQL twin of migrations/060_orphan_backfill_attempts.sql (same mapping rules as 0001_baseline.sql):
-- ledger of orphan-backfill enqueues; the trigger removes a record's rows when the record is deleted.

CREATE TABLE orphan_backfill_attempts (
    knowledge_id bigint NOT NULL,
    content_hash text NOT NULL,
    model text NOT NULL,
    attempted_at text NOT NULL,
    PRIMARY KEY (knowledge_id, content_hash, model)
);
CREATE INDEX idx_orphan_backfill_attempts_at ON orphan_backfill_attempts (attempted_at);

CREATE FUNCTION tam_orphan_backfill_attempts_cascade() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM orphan_backfill_attempts WHERE knowledge_id = OLD.id;
    RETURN OLD;
END;
$$;
CREATE TRIGGER trg_orphan_backfill_attempts_cascade AFTER DELETE ON knowledge
    FOR EACH ROW EXECUTE FUNCTION tam_orphan_backfill_attempts_cascade();

INSERT INTO migrations (version, description, applied_at)
VALUES ('060', 'orphan backfill attempts', tam_utc_now())
ON CONFLICT(version) DO NOTHING;
