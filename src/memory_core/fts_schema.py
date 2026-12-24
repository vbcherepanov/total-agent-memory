"""The full-text index over `knowledge`, shared by migrations, repair and rebuild.

`knowledge_fts` is an external-content FTS5 table over content, context,
tags and `fts_project`. `fts_project` is a generated column of `knowledge`
(migration 035) holding one token per project, "p" + the hex of its UTF-8
bytes, so a project-scoped search can AND that token into MATCH and let FTS5
intersect doclists instead of ranking every match in the store. The token
cannot collide with a word, and scoped ranking gives the column weight 0.

The update trigger fires only when an indexed column changes; recall
counters and status updates no longer re-index the row.
"""

from __future__ import annotations

import sqlite3

KNOWLEDGE_FTS_DDL = """
CREATE VIRTUAL TABLE knowledge_fts USING fts5(
    content, context, tags, fts_project, content='knowledge', content_rowid='id'
);
CREATE TRIGGER k_fts_i AFTER INSERT ON knowledge BEGIN
    INSERT INTO knowledge_fts(rowid, content, context, tags, fts_project)
    VALUES (new.id, new.content, new.context, new.tags, new.fts_project);
END;
CREATE TRIGGER k_fts_u AFTER UPDATE OF content, context, tags, project ON knowledge BEGIN
    INSERT INTO knowledge_fts(knowledge_fts, rowid, content, context, tags, fts_project)
    VALUES ('delete', old.id, old.content, old.context, old.tags, old.fts_project);
    INSERT INTO knowledge_fts(rowid, content, context, tags, fts_project)
    VALUES (new.id, new.content, new.context, new.tags, new.fts_project);
END;
CREATE TRIGGER k_fts_d AFTER DELETE ON knowledge BEGIN
    INSERT INTO knowledge_fts(knowledge_fts, rowid, content, context, tags, fts_project)
    VALUES ('delete', old.id, old.content, old.context, old.tags, old.fts_project);
END;
"""

# bm25() weights for (content, context, tags, fts_project).
SCOPED_BM25_WEIGHTS = "1.0, 1.0, 1.0, 0.0"


# Substring index: FTS5's trigram tokenizer over the same text columns (migration 061).
# It is external-content, so it stores trigram postings only, never a second copy of the text.
# It has no `fts_project` column: a trigram of the token would index every project twice;
# a scoped search filters by `knowledge.project` after the lookup instead.
#
# Existing rows are indexed in the background, never inside the migration. knowledge_trigram_state
# holds the progress: rows with id in (high_water, ceiling] are not indexed yet and the backfill
# will read them, so the triggers leave them alone (an FTS5 'delete' of a posting that was never
# added, or a second insert of one rowid, corrupts an external-content index). Rows above the
# ceiling are new and go through the triggers; rows up to high_water are indexed. The ceiling is
# the largest id at creation time; ids are AUTOINCREMENT, so a new row never lands below it.
# lease_token/lease_until let one process at a time run the backfill.
KNOWLEDGE_TRIGRAM_DDL = """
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
"""

TRIGRAM_TRIGGERS = ("k_trg_i", "k_trg_u", "k_trg_d")
# Tables FTS5 keeps behind a virtual table, as `<table>_<suffix>`.
FTS5_SHADOW_SUFFIXES = ("data", "idx", "docsize", "config", "content")


def project_token(project: str) -> str:
    """The `fts_project` token of `project`; matches SQL `'p' || lower(hex(project))`."""
    return "p" + project.encode("utf-8").hex()


def scoped_match(terms: str, project: str) -> str:
    """MATCH expression: `terms` in the text columns, restricted to `project`."""
    return f"{{content context tags}} : ({terms}) AND fts_project : {project_token(project)}"


def recreate_knowledge_fts(db: sqlite3.Connection) -> None:
    """Drop and rebuild `knowledge_fts` and its triggers from `knowledge`."""
    db.execute("DROP TRIGGER IF EXISTS k_fts_i")
    db.execute("DROP TRIGGER IF EXISTS k_fts_u")
    db.execute("DROP TRIGGER IF EXISTS k_fts_d")
    db.execute("DROP TABLE IF EXISTS knowledge_fts")
    db.executescript(KNOWLEDGE_FTS_DDL)
    db.execute("INSERT INTO knowledge_fts(knowledge_fts) VALUES('rebuild')")
    db.commit()


def _drop_virtual_table(db: sqlite3.Connection, name: str) -> None:
    """Drop the FTS5 table `name`, also when its shadow tables are damaged.

    DROP TABLE opens the virtual table first, so on a table whose constructor fails it raises
    "vtable constructor failed" (every damage before SQLite 3.47, a damaged `_config` after it).
    Then the table's schema row is deleted directly, which leaves its shadow tables as ordinary
    tables that DROP TABLE removes. Commits when it takes that path.
    """
    try:
        db.execute(f"DROP TABLE IF EXISTS {name}")
        return
    except sqlite3.Error:
        db.commit()
    db.execute("PRAGMA writable_schema = ON")
    try:
        db.execute("DELETE FROM sqlite_master WHERE type = 'table' AND name = ?", (name,))
        db.commit()
    finally:
        db.execute("PRAGMA writable_schema = RESET")
    for suffix in FTS5_SHADOW_SUFFIXES:
        db.execute(f"DROP TABLE IF EXISTS {name}_{suffix}")
    db.commit()


def drop_knowledge_trigram(db: sqlite3.Connection) -> None:
    """Drop the substring index with its triggers and state; tolerates any part being gone or damaged."""
    for trigger in TRIGRAM_TRIGGERS:
        db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    _drop_virtual_table(db, "knowledge_trigram")
    db.execute("DROP TABLE IF EXISTS knowledge_trigram_state")


def create_knowledge_trigram(db: sqlite3.Connection) -> None:
    """Create an empty `knowledge_trigram`, its triggers and a state that marks every current row unindexed.

    Cheap whatever the size of `knowledge`: rows are indexed later by memory_core.substring_index.backfill.
    Needs an SQLite with the trigram tokenizer; see memory_core.substring_index.trigram_supported.
    """
    drop_knowledge_trigram(db)
    db.executescript(KNOWLEDGE_TRIGRAM_DDL)
    db.commit()


def recreate_knowledge_trigram(db: sqlite3.Connection) -> None:
    """Drop and rebuild `knowledge_trigram` synchronously from `knowledge` (the explicit rebuild tool)."""
    create_knowledge_trigram(db)
    db.execute("INSERT INTO knowledge_trigram(knowledge_trigram) VALUES('rebuild')")
    db.execute("UPDATE knowledge_trigram_state SET high_water = ceiling")
    db.commit()
