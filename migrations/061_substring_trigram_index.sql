-- requires: fts5-trigram
-- Substring search: a second full-text index, over the same text as knowledge_fts, whose
-- tokenizer cuts text into overlapping 3-character pieces. A term of 3+ characters then
-- matches wherever it occurs inside a word, identifier, path or error code
-- (`set_wired` finds `set_wired_limit`, `сохран` finds `сохранить`), case-insensitively.
-- knowledge_fts and its ranking are untouched.
--
-- Indexed: content, context, tags - the columns substring searches look in. Not indexed:
-- fts_project (a project token is no text; scoped searches filter on knowledge.project).
-- External content: the index holds postings only, the text stays in knowledge.
--
-- The trigram tokenizer needs SQLite 3.34. Where it is missing, the runner records this
-- migration without running it (the marker on the first line) and the substring tier is
-- off; Store start-up builds the index once a newer SQLite is in use.
--
-- The migration only creates the empty index, its triggers and a small progress table, so it
-- takes milliseconds on a store of any size. Rows that exist now are indexed in the background
-- by the server (memory_core/substring_index.py backfill): bounded batches, each its own short
-- transaction, progress kept in knowledge_trigram_state.high_water. Until it reaches `ceiling`
-- (the largest id now) the triggers skip rows in (high_water, ceiling] - the backfill reads
-- them - and index every row above it. Do not add a 'rebuild' here: on a large store it holds
-- the write lock for tens of seconds.
-- Keep this DDL identical to memory_core/fts_schema.py (tests/test_fts_schema.py).

CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_trigram USING fts5(
    content, context, tags, content='knowledge', content_rowid='id', tokenize='trigram'
);
CREATE TABLE IF NOT EXISTS knowledge_trigram_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    high_water INTEGER NOT NULL DEFAULT 0,
    ceiling INTEGER NOT NULL DEFAULT 0,
    lease_token TEXT,
    lease_until REAL NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO knowledge_trigram_state(id, high_water, ceiling)
SELECT 1, 0, COALESCE(MAX(id), 0) FROM knowledge;
CREATE TRIGGER IF NOT EXISTS k_trg_i AFTER INSERT ON knowledge
WHEN NOT EXISTS (SELECT 1 FROM knowledge_trigram_state WHERE new.id > high_water AND new.id <= ceiling) BEGIN
    INSERT INTO knowledge_trigram(rowid, content, context, tags)
    VALUES (new.id, new.content, new.context, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS k_trg_u AFTER UPDATE OF content, context, tags ON knowledge
WHEN NOT EXISTS (SELECT 1 FROM knowledge_trigram_state WHERE old.id > high_water AND old.id <= ceiling) BEGIN
    INSERT INTO knowledge_trigram(knowledge_trigram, rowid, content, context, tags)
    VALUES ('delete', old.id, old.content, old.context, old.tags);
    INSERT INTO knowledge_trigram(rowid, content, context, tags)
    VALUES (new.id, new.content, new.context, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS k_trg_d AFTER DELETE ON knowledge
WHEN NOT EXISTS (SELECT 1 FROM knowledge_trigram_state WHERE old.id > high_water AND old.id <= ceiling) BEGIN
    INSERT INTO knowledge_trigram(knowledge_trigram, rowid, content, context, tags)
    VALUES ('delete', old.id, old.content, old.context, old.tags);
END;
