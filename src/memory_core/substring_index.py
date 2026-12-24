"""Substring search over `knowledge`: the trigram index and the predicates built on it.

SQLite: `knowledge_trigram`, an external-content FTS5 table with the trigram tokenizer
(migration 061; needs SQLite 3.34). The migration creates it empty; `backfill` indexes the rows
that existed then, in the background, in short transactions (see memory_core.fts_schema for how
the triggers and the backfill share the rowid space). PostgreSQL: GIN `gin_trgm_ops` indexes on
`knowledge.content/context/tags` (needs the pg_trgm extension, workspace migration 0024), built
without blocking writers by tam_db.pg_schema.ensure_trigram_indexes.
A term of fewer than MIN_TERM_CHARS characters has no trigram: it is never sent to the
index, and callers use the plain LIKE scan for it.

Case. SQLite's trigram tokenizer folds case with its Unicode folding (Latin and Cyrillic
alike); PostgreSQL's ILIKE folds with the database's character classification (Unicode
for a UTF-8 database with a Unicode-aware locale or the builtin C.UTF-8 provider).
Both are therefore case-insensitive for Cyrillic. `term_predicate(verify=True)` adds the
LIKE test on top of the index, so its result set equals the LIKE scan it replaces.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
import uuid
from functools import lru_cache

from memory_core.fts_schema import TRIGRAM_TRIGGERS, create_knowledge_trigram, drop_knowledge_trigram

LOG = logging.getLogger(__name__)

TRIGRAM_TABLE = "knowledge_trigram"
STATE_TABLE = "knowledge_trigram_state"
# Rows indexed per backfill transaction, and the pause between two of them: a batch holds the
# write lock for a few tens of milliseconds, the pause lets hooks and the daemon write.
BACKFILL_BATCH_ROWS = 200
BACKFILL_PAUSE_SECONDS = 0.05
# A backfill lease that is not renewed within this time (the process died) can be taken over.
BACKFILL_LEASE_SECONDS = 60.0
# While another process holds the lease, retry this often, this many times (a little past the lease).
BACKFILL_BUSY_WAIT_SECONDS = 5.0
BACKFILL_BUSY_RETRIES = int(BACKFILL_LEASE_SECONDS / BACKFILL_BUSY_WAIT_SECONDS) + 2
TEXT_COLUMNS = ("content", "context", "tags")
MIN_TERM_CHARS = 3
SQLITE_MIN_VERSION = (3, 34, 0)
PG_INDEX_NAMES = ("idx_knowledge_content_trgm", "idx_knowledge_context_trgm", "idx_knowledge_tags_trgm")
LIKE_ESCAPE = "\\"
# A term matching this many rows or more is common: the LIKE scan stops at its LIMIT sooner than the index
# can list its matches, so term_predicate keeps the scan for it.
INDEXED_MATCH_ROWS = 2000
# First line of a migration that builds the trigram index; the runner skips its body without support.
TRIGRAM_MIGRATION_MARKER = "-- requires: fts5-trigram"

_STRIP = "\"'`()[]{}<>,;:!?*"
_CAMEL = re.compile(r"[a-zа-яё][A-ZА-ЯЁ]")
_DIGIT_AND_LETTER = re.compile(r"(?=.*\d)(?=.*[^\W\d_])")
_INNER_JOINER = re.compile(r"[^\W_][-./\\][^\W_]|::|_")


def looks_like_identifier(token: str) -> bool:
    """Whether `token` reads as an identifier, path, flag or code, not as a plain word.

    True for `_` or `::`, a `-`, `.`, `/` or `\\` between two letters/digits, camelCase,
    and letters mixed with digits (`ERR_42`, `utf8mb4`, `--no-verify`).
    """
    if len(token) < MIN_TERM_CHARS:
        return False
    return bool(_INNER_JOINER.search(token) or _CAMEL.search(token) or _DIGIT_AND_LETTER.search(token))


def query_tokens(query: str) -> list[str]:
    """Whitespace-separated tokens of `query` without surrounding quotes/brackets/punctuation."""
    tokens = []
    for raw in query.split():
        token = raw.strip(_STRIP).rstrip(".")
        if token:
            tokens.append(token)
    return tokens


def substring_terms(query: str, *, fill: bool, max_terms: int) -> list[str]:
    """Terms of `query` for the substring tier, at most `max_terms`, in query order, deduplicated.

    The identifier-like tokens of 3+ characters when there are any; otherwise, only when
    `fill` is set (the word tiers came up short), every token of 3+ characters.
    """
    seen: set[str] = set()
    identifiers: list[str] = []
    words: list[str] = []
    for token in query_tokens(query):
        key = token.lower()
        if len(token) < MIN_TERM_CHARS or key in seen:
            continue
        seen.add(key)
        (identifiers if looks_like_identifier(token) else words).append(token)
    chosen = identifiers or (words if fill else [])
    return chosen[:max_terms]


@lru_cache(maxsize=1)
def trigram_supported() -> bool:
    """Whether this SQLite can create an FTS5 table with the trigram tokenizer."""
    if sqlite3.sqlite_version_info < SQLITE_MIN_VERSION:
        return False
    probe = sqlite3.connect(":memory:")
    try:
        probe.execute("CREATE VIRTUAL TABLE probe USING fts5(x, tokenize='trigram')")
    except sqlite3.Error:
        return False
    finally:
        probe.close()
    return True


def _pg_ready(db) -> bool:
    rows = db.execute_native(
        "SELECT count(*) FROM pg_class c JOIN pg_index x ON x.indexrelid = c.oid "
        "WHERE c.relnamespace = current_schema()::regnamespace AND c.relname = ANY(%s) "
        "AND x.indisvalid AND x.indisready",
        (list(PG_INDEX_NAMES),)).fetchone()
    return rows[0] == len(PG_INDEX_NAMES)


def _pg_has_extension(db) -> bool:
    return db.execute_native("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'").fetchone() is not None


def _sqlite_ready(db) -> bool:
    return trigram_supported() and db.execute(
        "SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (TRIGRAM_TABLE,)).fetchone() is not None


def available(db, *, is_postgres: bool) -> bool:
    """Whether the substring index exists and can be used on this connection (it may still be filling)."""
    try:
        return _pg_ready(db) if is_postgres else _sqlite_ready(db)
    except Exception:
        return False


def unavailable_reason(db, *, is_postgres: bool) -> str | None:
    """Why the substring tier is off on this store, or None when it is usable."""
    if available(db, is_postgres=is_postgres):
        return None
    if is_postgres:
        if _pg_has_extension(db):
            return "the pg_trgm indexes are not built yet (the server builds them in the background)"
        return "pg_trgm indexes are missing: the extension is not installed or CREATE EXTENSION was not permitted"
    if not trigram_supported():
        return f"SQLite {sqlite3.sqlite_version} has no FTS5 trigram tokenizer (needs 3.34 or newer)"
    return f"{TRIGRAM_TABLE} is missing; run memory_rebuild_fts"


def progress(db: sqlite3.Connection) -> tuple[int, int] | None:
    """`(indexed, total)` rows of `knowledge` in the SQLite index, or None without a state row."""
    state = db.execute(f"SELECT high_water, ceiling FROM {STATE_TABLE} WHERE id = 1").fetchone()
    if state is None:
        return None
    total = db.execute("SELECT count(*) FROM knowledge").fetchone()[0]
    pending = db.execute("SELECT count(*) FROM knowledge WHERE id > ? AND id <= ?", (state[0], state[1])).fetchone()[0]
    return total - pending, total


def is_complete(db, *, is_postgres: bool = False) -> bool:
    """Whether the index covers every row, i.e. its results equal a LIKE scan (SQLite: backfill done)."""
    if is_postgres:
        return available(db, is_postgres=True)
    try:
        if not _sqlite_ready(db):
            return False
        row = db.execute(f"SELECT high_water >= ceiling FROM {STATE_TABLE} WHERE id = 1").fetchone()
    except sqlite3.Error:
        return False
    return bool(row and row[0])


def status(db, *, is_postgres: bool, error: str | None = None) -> dict:
    """The `memory_stats.substring_search` payload for a store whose switch is on."""
    reason = unavailable_reason(db, is_postgres=is_postgres)
    if error is not None:
        reason = error
    if reason is not None:
        return {"enabled": False, "reason": reason}
    payload: dict = {"enabled": True, "reason": None, "complete": True}
    if not is_postgres:
        counts = progress(db)
        if counts is not None:
            payload.update(indexed=counts[0], total=counts[1], complete=counts[0] >= counts[1])
    return payload


def _triggers_present(db: sqlite3.Connection) -> bool:
    names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    return set(TRIGRAM_TRIGGERS) <= names


def _index_usable(db: sqlite3.Connection) -> bool:
    """The table, its state row and its triggers exist and the table answers a query."""
    if not _sqlite_ready(db) or db.execute(f"SELECT 1 FROM {STATE_TABLE} WHERE id = 1").fetchone() is None:
        return False
    if not _triggers_present(db):
        return False
    db.execute(f"SELECT rowid FROM {TRIGRAM_TABLE} WHERE {TRIGRAM_TABLE} MATCH ? LIMIT 1",
               (match_phrase("abc"),)).fetchall()
    return True


def ensure_index(db: sqlite3.Connection) -> bool:
    """Make `knowledge_trigram` usable and save-safe without indexing any row; True when it is.

    Creates it empty (the backfill fills it) when it, its state or its triggers are missing, and
    when it does not answer a query. A failing AFTER trigger aborts the write that fired it, so
    when the index cannot be made usable the triggers are dropped: saves must survive it. Its
    state goes with them, so `is_complete` is False and callers keep the LIKE scan. The error is
    re-raised for the caller to report.
    """
    if not trigram_supported():
        return False
    try:
        if _index_usable(db):
            return True
    except sqlite3.Error as error:
        LOG.warning("substring index is unusable (%s); recreating it", error)
    try:
        create_knowledge_trigram(db)
        return True
    except sqlite3.Error:
        db.rollback()
        try:
            for trigger in TRIGRAM_TRIGGERS:
                db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            db.execute(f"DROP TABLE IF EXISTS {STATE_TABLE}")
            db.commit()
        except sqlite3.Error:
            db.rollback()
        raise


def drop_index(db: sqlite3.Connection) -> None:
    """Remove the SQLite substring index entirely (triggers first)."""
    drop_knowledge_trigram(db)
    db.commit()


def backfill_step(db: sqlite3.Connection, token: str, *, batch_rows: int = BACKFILL_BATCH_ROWS,
                  lease_seconds: float = BACKFILL_LEASE_SECONDS) -> str:
    """Index the next batch of old rows in one short transaction.

    Returns "more" (call again), "done" (every row is indexed) or "busy" (another process holds
    the lease). The lease claim, the inserts and the new high-water mark commit together, so a
    crash at any point leaves a consistent state to resume from.
    """
    db.execute("BEGIN IMMEDIATE")
    try:
        now = time.time()
        claimed = db.execute(
            f"UPDATE {STATE_TABLE} SET lease_token = ?, lease_until = ? "
            "WHERE id = 1 AND (lease_token IS NULL OR lease_token = ? OR lease_until < ?)",
            (token, now + lease_seconds, token, now)).rowcount
        if not claimed:
            db.rollback()
            return "busy" if db.execute(f"SELECT 1 FROM {STATE_TABLE} WHERE id = 1").fetchone() else "done"
        high_water, ceiling = db.execute(f"SELECT high_water, ceiling FROM {STATE_TABLE} WHERE id = 1").fetchone()
        if high_water >= ceiling:
            db.execute(f"UPDATE {STATE_TABLE} SET lease_token = NULL, lease_until = 0 WHERE id = 1")
            db.commit()
            return "done"
        upper = db.execute("SELECT MAX(id) FROM (SELECT id FROM knowledge WHERE id > ? AND id <= ? "
                           "ORDER BY id LIMIT ?)", (high_water, ceiling, batch_rows)).fetchone()[0]
        upper = ceiling if upper is None else upper
        db.execute(f"INSERT INTO {TRIGRAM_TABLE}(rowid, content, context, tags) "
                   "SELECT id, content, context, tags FROM knowledge WHERE id > ? AND id <= ?",
                   (high_water, upper))
        finished = upper >= ceiling
        db.execute(f"UPDATE {STATE_TABLE} SET high_water = ?, lease_token = ?, lease_until = ? WHERE id = 1",
                   (upper, None if finished else token, 0 if finished else now + lease_seconds))
        db.commit()
        return "done" if finished else "more"
    except BaseException:
        db.rollback()
        raise


def backfill(db: sqlite3.Connection, *, stop: threading.Event | None = None,
             batch_rows: int = BACKFILL_BATCH_ROWS, pause: float = BACKFILL_PAUSE_SECONDS,
             busy_wait: float = BACKFILL_BUSY_WAIT_SECONDS, busy_retries: int = BACKFILL_BUSY_RETRIES) -> str:
    """Run `backfill_step` until the index is complete; returns "done", "busy" or "stopped".

    Resumable: progress is the high-water mark in the state table, so a later call (after a
    restart) continues where this one stopped. Only one process runs at a time (lease); while
    another holds it this waits, so a lease left by a dead process is taken over once it expires.
    """
    token = uuid.uuid4().hex
    stop = stop or threading.Event()
    busy = 0
    while True:
        if stop.is_set():
            return "stopped"
        result = backfill_step(db, token, batch_rows=batch_rows)
        if result == "more":
            busy = 0
            stop.wait(pause)
        elif result == "busy" and busy < busy_retries:
            busy += 1
            stop.wait(busy_wait)
        else:
            return result


def match_phrase(term: str, columns: tuple[str, ...] = TEXT_COLUMNS) -> str:
    """FTS5 MATCH text for `term` as one literal phrase restricted to `columns`.

    The term is always a quoted string, so operators, `*`, `:` and `^` in it are text.
    """
    return "{" + " ".join(columns) + "} : \"" + term.replace('"', '""') + "\""


def like_pattern(term: str) -> str:
    """`%term%` with LIKE metacharacters escaped; pair with `ESCAPE '\\'`."""
    escaped = term.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2).replace("%", LIKE_ESCAPE + "%").replace("_", LIKE_ESCAPE + "_")
    return f"%{escaped}%"


def like_predicate(term: str, alias: str = "k", columns: tuple[str, ...] = TEXT_COLUMNS) -> tuple[str, list[str]]:
    """`(a.content LIKE ? ESCAPE '\\' OR ...)` and its parameters: the scan the index replaces."""
    prefix = f"{alias}." if alias else ""
    clause = " OR ".join(f"{prefix}{column} LIKE ? ESCAPE '{LIKE_ESCAPE}'" for column in columns)
    return f"({clause})", [like_pattern(term)] * len(columns)


def match_all(terms: list[str], columns: tuple[str, ...] = TEXT_COLUMNS) -> str:
    """FTS5 MATCH text requiring every term (each a literal phrase) in the `columns`."""
    return " AND ".join(match_phrase(term, columns) for term in terms)


def candidate_source(terms: list[str], *, is_postgres: bool,
                     columns: tuple[str, ...] = TEXT_COLUMNS) -> tuple[str, list[str], list[str], str]:
    """`(FROM, conditions, parameters, ORDER BY)` listing `knowledge k` rows that contain every term.

    SQLite streams the index's rowids newest first, so a LIMIT ends the scan early however common the
    terms are. PostgreSQL filters `knowledge` with the LIKE tests its GIN indexes serve. The caller
    adds its own conditions on `k` and selects `k.*`. The SQLite form matches by trigram only (case
    folded, no LIKE test): that is the recall tier's semantics.
    """
    if is_postgres:
        conditions, params = [], []
        for term in terms:
            clause, clause_params = like_predicate(term, "k", columns)
            conditions.append(clause)
            params.extend(clause_params)
        return "knowledge k", conditions, params, "k.id DESC"
    return (f"{TRIGRAM_TABLE} t JOIN knowledge k ON k.id = t.rowid",
            [f"t.{TRIGRAM_TABLE} MATCH ?"], [match_all(terms, columns)], "t.rowid DESC")


def term_predicate(db, term: str, *, is_postgres: bool, alias: str = "k",
                   columns: tuple[str, ...] = TEXT_COLUMNS, verify: bool = True) -> tuple[str, list[str]]:
    """SQL predicate (and parameters) selecting `knowledge` rows that contain `term` as text.

    With the trigram index, a term of 3+ characters and fewer than INDEXED_MATCH_ROWS matches, the
    rows come from the index and, when `verify`, are confirmed by the LIKE test, so the result equals
    the LIKE scan. On PostgreSQL the LIKE test itself is what the GIN indexes serve. Otherwise the
    LIKE scan, also while the SQLite backfill is incomplete (the index would miss rows).
    """
    like_sql, like_params = like_predicate(term, alias, columns)
    if is_postgres or len(term) < MIN_TERM_CHARS or not is_complete(db):
        return like_sql, like_params
    prefix = f"{alias}." if alias else ""
    probe = db.execute(f"SELECT count(*) FROM (SELECT 1 FROM {TRIGRAM_TABLE} WHERE {TRIGRAM_TABLE} MATCH ? LIMIT ?)",
                       (match_phrase(term, columns), INDEXED_MATCH_ROWS)).fetchone()[0]
    if probe >= INDEXED_MATCH_ROWS:
        return like_sql, like_params
    indexed = f"{prefix}id IN (SELECT rowid FROM {TRIGRAM_TABLE} WHERE {TRIGRAM_TABLE} MATCH ?)"
    if not verify:
        return indexed, [match_phrase(term, columns)]
    return f"({indexed} AND {like_sql})", [match_phrase(term, columns), *like_params]
