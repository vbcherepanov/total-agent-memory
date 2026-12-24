-- Ledger of orphan-backfill enqueues (src/tools/backfill_orphan_edges.py): which record, in which
-- content version (sha256 of the text) and for which triple model the tool already queued a re-extraction.
-- The tool skips a record that has a row for its current content and model, so the scheduled job
-- stops re-queueing records that were already processed. Additive; the trigger removes a record's rows
-- when the record is deleted.
CREATE TABLE IF NOT EXISTS orphan_backfill_attempts (
    knowledge_id INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    model TEXT NOT NULL,
    attempted_at TEXT NOT NULL,
    PRIMARY KEY (knowledge_id, content_hash, model)
);
CREATE INDEX IF NOT EXISTS idx_orphan_backfill_attempts_at ON orphan_backfill_attempts(attempted_at);

CREATE TRIGGER IF NOT EXISTS trg_orphan_backfill_attempts_cascade
AFTER DELETE ON knowledge
BEGIN
    DELETE FROM orphan_backfill_attempts WHERE knowledge_id = OLD.id;
END;
