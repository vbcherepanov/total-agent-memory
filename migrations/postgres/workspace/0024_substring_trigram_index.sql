-- PostgreSQL twin of migrations/061_substring_trigram_index.sql (same mapping rules as 0001_baseline.sql):
-- substring search runs on GIN trigram indexes over the text columns of knowledge
-- (`content LIKE '%part%'` is translated to ILIKE and served by the index). The twin of
-- knowledge_trigram's triggers is the index itself: GIN maintains it on every write.
--
-- This migration only installs the pg_trgm extension (TAM's provisioner installs it when the
-- server allows; this tries once more and otherwise changes nothing, and substring search stays
-- off). It does NOT build the indexes: the runner applies a migration in one transaction, where
-- CREATE INDEX CONCURRENTLY is not allowed and a plain CREATE INDEX blocks every writer of
-- knowledge until the build ends (minutes on a large store). The server builds
-- idx_knowledge_{content,context,tags}_trgm afterwards with CREATE INDEX CONCURRENTLY from a
-- background connection (tam_db.pg_schema.ensure_trigram_indexes); until they are valid the
-- tier reports "not built yet" and stays off. To do it by hand, install pg_trgm in schema
-- extensions and run those three statements outside a transaction.

DO $$
BEGIN
    CREATE EXTENSION IF NOT EXISTS pg_trgm SCHEMA extensions;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'pg_trgm is not available (%): substring search stays off', SQLERRM;
END
$$;

INSERT INTO migrations (version, description, applied_at)
VALUES ('061', 'substring trigram index', tam_utc_now())
ON CONFLICT(version) DO NOTHING;
