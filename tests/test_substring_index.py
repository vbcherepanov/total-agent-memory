"""Substring search: the trigram index, the identifier detector and the `substring` recall tier."""

from __future__ import annotations

import random
import sqlite3
import sys
from pathlib import Path

import pytest

from tests.pg_store_support import store_backend  # noqa: F401 — fixture

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import config  # noqa: E402
from memory_core import substring_index  # noqa: E402

T0 = "2026-01-01T00:00:00Z"
T1 = "2026-01-01T01:00:00Z"
T2 = "2026-01-01T02:00:00Z"


# ─── pure functions ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("token, expected", [
    ("set_wired_limit", True),
    ("src/memory_core/retrieval.py", True),
    ("memory_core.retrieval", True),
    ("Recall::search", True),
    ("--no-verify", True),
    ("cross-lingual", True),
    ("getUserName", True),
    ("ERR_42", True),
    ("utf8mb4", True),
    ("E1234", True),
    ("2026-12-23", True),
    ("C:\\tmp\\x", True),
    ("сохран_память", True),
    ("saved", False),
    ("Saved", False),
    ("сохранить", False),
    ("Сохранить", False),
    ("ab", False),
    ("a_", False),
    ("end.", False),
    ("word,", False),
    ("42", False),
    ("", False),
])
def test_identifier_detector(token, expected):
    assert substring_index.looks_like_identifier(token) is expected


@pytest.mark.parametrize("query, fill, expected", [
    ("fix set_wired_limit crash", False, ["set_wired_limit"]),
    ("fix set_wired_limit crash", True, ["set_wired_limit"]),
    ("сохран память", False, []),
    ("сохран память", True, ["сохран", "память"]),
    ('see "src/a.py" and (utils/b.py)', False, ["src/a.py", "utils/b.py"]),
    ("to be or ab", True, []),
    ("Alpha alpha ALPHA", True, ["Alpha"]),
    ("one two three four five six", True, ["one", "two", "three", "four"]),
])
def test_substring_terms(query, fill, expected):
    assert substring_index.substring_terms(query, fill=fill, max_terms=4) == expected


@pytest.mark.parametrize("term, pattern", [
    ("abc", "%abc%"), ("50%", "%50\\%%"), ("a_b", "%a\\_b%"), ("a\\b", "%a\\\\b%"),
])
def test_like_pattern_escapes_metacharacters(term, pattern):
    assert substring_index.like_pattern(term) == pattern


@pytest.mark.parametrize("term", ['a"b', 'x" OR "y', "NEAR(a b)", "ab*c", "^abc", "col:abc", "a AND b", "'quoted'"])
def test_match_phrase_is_one_literal_phrase(term):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE VIRTUAL TABLE t USING fts5(content, tokenize='trigram')")
    db.execute("INSERT INTO t(rowid, content) VALUES (1, ?)", (f"before {term} after",))
    db.execute("INSERT INTO t(rowid, content) VALUES (2, 'unrelated text here')")
    rows = db.execute("SELECT rowid FROM t WHERE t MATCH ?", (substring_index.match_phrase(term, ("content",)),))
    assert [row[0] for row in rows] == [1]


def test_settings(monkeypatch):
    assert config.get_substring_search_enabled() is True
    assert config.DEFAULT_RECALL_TIER_WEIGHTS["substring"] < config.DEFAULT_RECALL_TIER_WEIGHTS["fuzzy"]
    monkeypatch.setenv("MEMORY_SUBSTRING_SEARCH", "off")
    assert config.get_substring_search_enabled() is False
    monkeypatch.setenv("MEMORY_SUBSTRING_MAX_TERMS", "2")
    assert config.get_substring_max_terms() == 2


# ─── stores ──────────────────────────────────────────────────────────────────

@pytest.fixture
def stack(store_backend, monkeypatch, tmp_path):  # noqa: F811 — pytest fixture injection
    import server

    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    instance = server.Store(database=store_backend, background_queues=False)
    instance._embed_mode = "none"
    if instance.is_postgres:
        from tam_db.pg_schema import ensure_trigram_indexes
        ensure_trigram_indexes(instance.db)
    monkeypatch.setattr(server, "store", instance)
    monkeypatch.setattr(server, "recall", server.Recall(instance))
    monkeypatch.setattr(server, "SID", "substring-test")
    monkeypatch.setattr(server, "_v5_modules", {})
    clock = [T1]
    monkeypatch.setattr(server, "utc_now", lambda: clock[0])

    def save(content, project="p", tags=None, context=""):
        return instance.save_knowledge("substring-test", content, "fact", project, tags or [], context,
                                       skip_dedup=True, skip_quality=True)[0]

    yield server, save, clock
    instance.db.close()


@pytest.fixture
def sqlite_store(tmp_path, monkeypatch):
    import server

    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    instance = server.Store(background_queues=False)
    instance._embed_mode = "none"
    yield instance
    instance.db.close()


def _ids(result):
    return {hit["id"] for group in result["results"].values() for hit in group}


def _hits(result):
    return [hit for group in result["results"].values() for hit in group]


def _search(server, query, **kwargs):
    kwargs.setdefault("limit", 10)
    kwargs.setdefault("project", "p")
    return server.recall.search(query, record_usage=False, _explain=True, **kwargs)


# ─── the recall tier, on SQLite and PostgreSQL ───────────────────────────────

def test_part_of_an_identifier_is_found(stack):
    server, save, _ = stack
    target = save("Raised the limit with set_wired_limit on the Mac Studio")
    save("Unrelated note about backups")
    result = _search(server, "ired_lim")
    assert target in _ids(result)
    hit = next(hit for hit in _hits(result) if hit["id"] == target)
    assert "substring" in hit["via"]
    assert "substring" in result["_explain"]["tiers_used"]


def test_path_fragment_and_error_code_are_found(stack):
    server, save, _ = stack
    path_record = save("The crash is in src/memory_core/retrieval.py near the merge")
    code_record = save("Deploy failed with ERR_CONN_RESET_4421 on staging")
    assert path_record in _ids(_search(server, "core/retriev"))
    assert code_record in _ids(_search(server, "RESET_44"))


@pytest.mark.parametrize("query", ["сохран", "Сохран", "СОХРАН", "хранить", "Latin"])
def test_matching_ignores_case_in_cyrillic_and_latin(stack, query):
    server, save, _ = stack
    cyrillic = save("Сохранить заметку в память проекта")
    latin = save("Platinum is a LATINIZED word")
    result = _search(server, query, tier_weights={"fts": 0, "fuzzy": 0, "semantic": 0, "graph": 0})
    expected = {"Latin": latin}.get(query, cyrillic)
    assert expected in _ids(result)


def test_context_and_tags_are_searched(stack):
    server, save, _ = stack
    in_context = save("plain text", context="see the rebuild_everything_script output")
    in_tags = save("other plain text", tags=["kubectl-rollout-undo"])
    assert in_context in _ids(_search(server, "build_everything"))
    assert in_tags in _ids(_search(server, "ctl-rollout"))


def test_short_terms_never_reach_the_tier(stack):
    server, save, _ = stack
    save("xx_yy ab marker")
    for query in ("ab", "_y", "x_"):
        assert "substring" not in _search(server, query)["_explain"]["tiers_used"]


def test_word_tiers_that_fill_the_limit_leave_the_tier_off(stack):
    server, save, _ = stack
    for number in range(3):
        save(f"billing database owner number {number}")
    result = _search(server, "billing database", limit=2)
    assert "substring" not in result["_explain"]["tiers_used"]
    assert all("substring" not in hit["via"] for hit in _hits(result))


def test_shortfall_runs_the_tier_for_plain_words(stack):
    server, save, _ = stack
    target = save("Сохранить заметку про миграцию")
    result = _search(server, "сохран", limit=5)
    assert target in _ids(result)
    assert "substring" in result["_explain"]["tiers_used"]


def test_switches_turn_the_tier_off(stack, monkeypatch):
    server, save, _ = stack
    target = save("Raised the limit with set_wired_limit")
    assert target in _ids(_search(server, "ired_lim"))
    assert "substring" not in _search(server, "ired_lim", tier_weights={"substring": 0})["_explain"]["tiers_used"]
    monkeypatch.setenv("MEMORY_SUBSTRING_SEARCH", "off")
    result = _search(server, "ired_lim")
    assert "substring" not in result["_explain"]["tiers_used"]
    assert all("substring" not in hit["via"] for hit in _hits(result))


def test_project_status_and_excluded_tags_filter_like_the_other_tiers(stack):
    server, save, _ = stack
    mine = save("alpha_beta_gamma setting in my project")
    save("alpha_beta_gamma setting in another project", project="other")
    gone = save("alpha_beta_gamma was removed")
    auto = save("alpha_beta_gamma autosave", tags=["turn-autosave"])
    server.store.delete_knowledge(gone)
    ids = _ids(_search(server, "lpha_beta_gam"))
    assert ids == {mine}
    assert auto in _ids(_search(server, "lpha_beta_gam", include_auto=True))


def test_as_of_searches_the_state_at_that_instant(stack):
    server, save, clock = stack
    early = save("legacy_flag_name is documented here")
    clock[0] = T2
    late = save("legacy_flag_name is also in later notes")
    assert _ids(_search(server, "gacy_flag_na", as_of=T1)) == {early}
    assert _ids(_search(server, "gacy_flag_na", as_of=T2)) == {early, late}
    assert _ids(_search(server, "gacy_flag_na", as_of=T0)) == set()


def test_operator_characters_in_the_query_are_literal(stack):
    server, save, _ = stack
    target = save('flag --a"b OR c* is odd')
    assert target in _ids(_search(server, 'a"b'))


@pytest.mark.parametrize("detail", ["full", "summary"])
def test_results_name_where_the_record_came_from(stack, detail):
    server, save, _ = stack
    target = save("Raised the limit with set_wired_limit")
    server.store.db.execute("UPDATE knowledge SET source='auto-extract' WHERE id=?", (target,))
    server.store.db.commit()
    result = server.recall.search("set_wired_limit", project="p", detail=detail, record_usage=False)
    assert [hit["source"] for hit in _hits(result) if hit["id"] == target] == ["auto-extract"]


def test_compact_detail_does_not_carry_source(stack):
    server, save, _ = stack
    save("Raised the limit with set_wired_limit")
    result = server.recall.search("set_wired_limit", project="p", detail="compact", record_usage=False)
    assert _hits(result)
    assert all("source" not in hit for hit in _hits(result))


def test_default_source_is_explicit(stack):
    server, save, _ = stack
    target = save("Raised the limit with set_wired_limit")
    result = server.recall.search("set_wired_limit", project="p", detail="full", record_usage=False)
    assert [hit["source"] for hit in _hits(result) if hit["id"] == target] == ["explicit"]


# ─── PostgreSQL without pg_trgm ──────────────────────────────────────────────

def test_postgres_without_pg_trgm_reports_and_degrades(stack, pg_database):
    server, save, _ = stack
    if not server.store.is_postgres:
        pytest.skip("PostgreSQL only")
    import psycopg

    target = save("Raised the limit with set_wired_limit")
    with psycopg.connect(pg_database.url, autocommit=True) as admin:
        admin.execute("DROP EXTENSION pg_trgm CASCADE")
    reason = substring_index.unavailable_reason(server.store.db, is_postgres=True)
    assert reason and "pg_trgm" in reason
    result = _search(server, "ired_lim")
    assert "substring" not in result["_explain"]["tiers_used"]
    assert all("substring" not in hit["via"] for hit in _hits(result))
    assert target > 0
    assert server.recall._substring_status() == {"enabled": False, "reason": reason}


def test_postgres_uses_the_trigram_indexes(stack):
    server, save, _ = stack
    if not server.store.is_postgres:
        pytest.skip("PostgreSQL only")
    for number in range(300):
        save(f"filler record number {number} about nothing in particular")
    sql_text, params = substring_index.term_predicate(server.store.db, "ired_lim", is_postgres=True)
    server.store.db.execute_native("SET enable_seqscan = off")
    plan = "\n".join(row[0] for row in server.store.db.execute_native(
        "EXPLAIN SELECT id FROM knowledge k WHERE " + sql_text.replace("?", "%s"),
        params).fetchall())
    assert "trgm" in plan


# ─── SQLite index lifecycle ──────────────────────────────────────────────────

def _trigram_objects(db):
    return sorted(tuple(row) for row in db.execute(
        "SELECT name, sql FROM sqlite_master WHERE name IN ('knowledge_trigram', 'k_trg_i', 'k_trg_u', 'k_trg_d')"))


def _matching(db, term, columns=substring_index.TEXT_COLUMNS):
    return [row[0] for row in db.execute(
        "SELECT rowid FROM knowledge_trigram WHERE knowledge_trigram MATCH ? ORDER BY rowid",
        (substring_index.match_phrase(term, columns),))]


def test_migration_and_module_ddl_match(sqlite_store):
    from memory_core.fts_schema import recreate_knowledge_trigram

    migrated = _trigram_objects(sqlite_store.db)
    assert [name for name, _ in migrated] == ["k_trg_d", "k_trg_i", "k_trg_u", "knowledge_trigram"]
    recreate_knowledge_trigram(sqlite_store.db)
    assert _trigram_objects(sqlite_store.db) == migrated


def test_migration_is_recorded_and_the_index_is_external_content(sqlite_store):
    db = sqlite_store.db
    assert db.execute("SELECT description FROM migrations WHERE version='061'").fetchone()[0] \
        == "substring trigram index"
    sql = db.execute("SELECT sql FROM sqlite_master WHERE name='knowledge_trigram'").fetchone()[0]
    assert "content='knowledge'" in sql and "trigram" in sql
    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_trigram_content'").fetchone()


def test_backfill_indexes_rows_that_existed_before(tmp_path, monkeypatch):
    import server

    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    first = server.Store(background_queues=False)
    first.db.execute("INSERT INTO knowledge(session_id,content,project,type,status,created_at,last_confirmed) "
                     "VALUES ('s','historic_record_alpha','p','fact','active','2026-01-01','2026-01-01')")
    first.db.commit()
    for trigger in ("k_trg_i", "k_trg_u", "k_trg_d"):
        first.db.execute(f"DROP TRIGGER {trigger}")
    first.db.execute("DROP TABLE knowledge_trigram")
    first.db.execute("DROP TABLE knowledge_trigram_state")
    first.db.execute("DELETE FROM migrations WHERE version='061'")
    first.db.commit()
    first.db.close()
    second = server.Store(background_queues=False)
    try:
        assert _matching(second.db, "toric_record") == []  # start-up indexes nothing
        assert substring_index.backfill(second.db) == "done"
        assert _matching(second.db, "toric_record") == [1]
    finally:
        second.db.close()


def test_triggers_keep_the_index_in_step(sqlite_store):
    db = sqlite_store.db
    kid = db.execute("INSERT INTO knowledge(session_id,content,context,tags,project,type,status,created_at,"
                     "last_confirmed) VALUES ('s','deploy_runs_nightly','ctx_alpha','[\"tag_one\"]','p','fact',"
                     "'active','2026-01-01','2026-01-01')").lastrowid
    db.commit()
    assert _matching(db, "ploy_runs") == [kid] and _matching(db, "x_alpha") == [kid] and _matching(db, "g_one") == [kid]
    db.execute("UPDATE knowledge SET content='deploy_runs_hourly' WHERE id=?", (kid,))
    assert _matching(db, "nightly") == [] and _matching(db, "hourly") == [kid]
    db.execute("UPDATE knowledge SET recall_count=5 WHERE id=?", (kid,))
    assert _matching(db, "hourly") == [kid]
    db.execute("DELETE FROM knowledge WHERE id=?", (kid,))
    assert _matching(db, "hourly") == [] and _matching(db, "x_alpha") == []


@pytest.mark.parametrize("stored, query", [
    ("Сохранить заметку", "сохран"), ("сохранить заметку", "СОХРАН"), ("Сохранить заметку", "ЗАМЕТ"),
    ("SetWiredLimit", "setwired"), ("setwiredlimit", "WIREDLIM"),
])
def test_trigram_tokenizer_folds_case_in_both_scripts(sqlite_store, stored, query):
    db = sqlite_store.db
    kid = db.execute("INSERT INTO knowledge(session_id,content,project,type,status,created_at,last_confirmed) "
                     "VALUES ('s',?,'p','fact','active','2026-01-01','2026-01-01')", (stored,)).lastrowid
    assert _matching(db, query) == [kid]


def test_old_sqlite_records_the_migration_and_turns_the_tier_off(tmp_path, monkeypatch):
    import server

    monkeypatch.setattr(substring_index, "trigram_supported", lambda: False)
    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    store = server.Store(background_queues=False)
    try:
        db = store.db
        assert db.execute("SELECT version FROM migrations WHERE version='061'").fetchone()
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_trigram'").fetchone()
        reason = substring_index.unavailable_reason(db, is_postgres=False)
        assert "3.34" in reason
        status = server.Recall(store)._substring_status()
        assert status["enabled"] is False and status["reason"] == reason
        term_sql, _ = substring_index.term_predicate(db, "abcdef", is_postgres=False)
        assert "knowledge_trigram" not in term_sql
        store._embed_mode = "none"
        kid = store.save_knowledge("s", "one_two_three", "fact", "p", [], "", skip_dedup=True, skip_quality=True)[0]
        result = server.Recall(store).search("ne_two_thr", project="p", record_usage=False, _explain=True)
        assert kid >= 1 and "substring" not in result["_explain"]["tiers_used"]
    finally:
        store.db.close()


def test_a_later_start_on_a_newer_sqlite_builds_the_missing_index(tmp_path, monkeypatch):
    import server

    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    with monkeypatch.context() as old:
        old.setattr(substring_index, "trigram_supported", lambda: False)
        first = server.Store(background_queues=False)
        first.db.execute("INSERT INTO knowledge(session_id,content,project,type,status,created_at,last_confirmed) "
                         "VALUES ('s','built_later_record','p','fact','active','2026-01-01','2026-01-01')")
        first.db.commit()
        first.db.close()
    second = server.Store(background_queues=False)
    try:
        assert substring_index.unavailable_reason(second.db, is_postgres=False) is None
        assert substring_index.backfill(second.db) == "done"
        assert _matching(second.db, "ilt_later") == [1]
    finally:
        second.db.close()


def test_rebuild_tool_and_stats_cover_the_new_index(sqlite_store, monkeypatch):
    import asyncio
    import json

    import server

    monkeypatch.setattr(server, "store", sqlite_store)
    monkeypatch.setattr(server, "recall", server.Recall(sqlite_store))
    monkeypatch.setattr(server, "_v5_modules", {})
    db = sqlite_store.db
    kid = db.execute("INSERT INTO knowledge(session_id,content,project,type,status,created_at,last_confirmed) "
                     "VALUES ('s','rebuild_me_please','p','fact','active','2026-01-01','2026-01-01')").lastrowid
    db.commit()
    db.execute("INSERT INTO knowledge_trigram(knowledge_trigram) VALUES('delete-all')")
    assert _matching(db, "build_me") == []
    content, is_error = asyncio.run(server._call_tool_impl("memory_rebuild_fts", {}))
    payload = json.loads(content[0].text)
    assert not is_error and payload["rebuilt"] is True and payload["substring_rows"] == 1
    assert _matching(db, "build_me") == [kid]
    stats = server.recall.stats()
    assert stats["substring_search"] == {"enabled": True, "reason": None, "indexed": 1, "total": 1, "complete": True}


def test_maintenance_covers_the_index(sqlite_store):
    from memory_core.fts_maintenance import maintain_fts

    assert maintain_fts(sqlite_store.db, optimize=True) >= 3


# ─── background backfill, resilience ─────────────────────────────────────────

def _raw_rows(db, count, prefix="old_row"):
    db.executemany("INSERT INTO knowledge(session_id,content,project,type,status,created_at,last_confirmed) "
                   "VALUES ('s',?,'p','fact','active','2026-01-01','2026-01-01')",
                   [(f"{prefix}_{number}_payload",) for number in range(count)])
    db.commit()


def _predated_store(tmp_path, monkeypatch, rows):
    """A store whose trigram index was created after `rows` records existed (migration 061 re-run)."""
    import server

    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    from memory_core.fts_schema import drop_knowledge_trigram

    store = server.Store(background_queues=False)
    _raw_rows(store.db, rows)
    drop_knowledge_trigram(store.db)
    store.db.execute("DELETE FROM migrations WHERE version='061'")
    store.db.commit()
    store.db.close()
    return server.Store(background_queues=False)


def _integrity_ok(db):
    try:
        db.execute("INSERT INTO knowledge_trigram(knowledge_trigram, rank) VALUES('integrity-check', 1)")
    except sqlite3.DatabaseError:
        return False
    return True


def _pending(db):
    return db.execute("SELECT high_water, ceiling FROM knowledge_trigram_state").fetchone()


def test_migration_indexes_no_row_whatever_the_store_size(tmp_path, monkeypatch):
    store = _predated_store(tmp_path, monkeypatch, 3000)
    try:
        assert store.db.execute("SELECT version FROM migrations WHERE version='061'").fetchone()
        assert store.db.execute("SELECT count(*) FROM knowledge_trigram_docsize").fetchone()[0] == 0
        assert tuple(_pending(store.db)) == (0, 3000)
        assert substring_index.is_complete(store.db) is False
    finally:
        store.db.close()
    migration = (Path(__file__).parent.parent / "migrations" / "061_substring_trigram_index.sql").read_text(encoding="utf-8")
    assert "'rebuild'" not in migration.split("CREATE VIRTUAL TABLE")[1]


def test_backfill_runs_in_bounded_batches_and_resumes_after_a_restart(tmp_path, monkeypatch):
    import server

    store = _predated_store(tmp_path, monkeypatch, 35)
    db = store.db
    assert substring_index.backfill_step(db, "first", batch_rows=10) == "more"
    assert substring_index.backfill_step(db, "first", batch_rows=10) == "more"
    assert _pending(db)[0] == 20
    assert _matching(db, "old_row_5_pay") == [6] and _matching(db, "old_row_25_pay") == []
    assert substring_index.status(db, is_postgres=False) == {
        "enabled": True, "reason": None, "indexed": 20, "total": 35, "complete": False}
    db.close()
    restarted = server.Store(background_queues=False)  # a new process: lease of the first one is its own
    try:
        assert _pending(restarted.db)[0] == 20
        restarted.db.execute("UPDATE knowledge_trigram_state SET lease_until = 0")
        restarted.db.commit()
        assert substring_index.backfill(restarted.db, batch_rows=10, pause=0) == "done"
        assert _matching(restarted.db, "old_row_25_pay") == [26]
        assert len(_matching(restarted.db, "payload")) == 35
        assert _integrity_ok(restarted.db)
        assert substring_index.is_complete(restarted.db)
    finally:
        restarted.db.close()


def test_rows_written_during_the_backfill_are_indexed_exactly_once(tmp_path, monkeypatch):
    store = _predated_store(tmp_path, monkeypatch, 30)
    db = store.db
    substring_index.backfill_step(db, "t", batch_rows=10)  # ids 1..10 indexed, 11..30 pending
    fresh = db.execute("INSERT INTO knowledge(session_id,content,project,type,status,created_at,last_confirmed) "
                       "VALUES ('s','written_during_backfill','p','fact','active','2026-01-01','2026-01-01')").lastrowid
    db.execute("UPDATE knowledge SET content='edited_pending_row' WHERE id=15")      # not indexed yet
    db.execute("UPDATE knowledge SET content='edited_indexed_row' WHERE id=3")       # already indexed
    db.execute("DELETE FROM knowledge WHERE id=20")                                  # not indexed yet
    db.execute("DELETE FROM knowledge WHERE id=4")                                   # already indexed
    db.commit()
    assert fresh == 31 and _matching(db, "written_during") == [31]
    db.execute("UPDATE knowledge_trigram_state SET lease_until = 0")  # the first runner is gone
    db.commit()
    assert substring_index.backfill(db, batch_rows=7, pause=0) == "done"
    assert _matching(db, "written_during") == [31]
    assert _matching(db, "edited_pending") == [15] and _matching(db, "edited_indexed") == [3]
    assert _matching(db, "old_row_19_pay") == [] and _matching(db, "old_row_3_pay") == []
    assert len(_matching(db, "payload")) == 26 and _integrity_ok(db)
    db.close()


def test_a_second_process_does_not_backfill_while_the_lease_is_held(tmp_path, monkeypatch):
    store = _predated_store(tmp_path, monkeypatch, 30)
    other = sqlite3.connect(store.db_path)
    try:
        assert substring_index.backfill_step(store.db, "daemon", batch_rows=10) == "more"
        assert substring_index.backfill_step(other, "mcp", batch_rows=10) == "busy"
        assert _pending(store.db)[0] == 10
        store.db.execute("UPDATE knowledge_trigram_state SET lease_until = 0")  # the holder died
        store.db.commit()
        assert substring_index.backfill_step(other, "mcp", batch_rows=10) == "more"
        assert substring_index.backfill_step(store.db, "daemon", batch_rows=10) == "busy"
        assert _pending(store.db)[0] == 20
    finally:
        other.close()
        store.db.close()


def test_a_lease_left_by_a_dead_process_is_taken_over_when_it_expires(tmp_path, monkeypatch):
    import time

    store = _predated_store(tmp_path, monkeypatch, 15)
    try:
        assert substring_index.backfill_step(store.db, "dead", batch_rows=5) == "more"
        store.db.execute("UPDATE knowledge_trigram_state SET lease_until = ?", (time.time() + 0.3,))
        store.db.commit()
        assert substring_index.backfill(store.db, pause=0, busy_wait=0.1, busy_retries=20) == "done"
        assert substring_index.backfill(store.db, pause=0, busy_wait=0, busy_retries=0) == "done"
        assert substring_index.is_complete(store.db) and _integrity_ok(store.db)
    finally:
        store.db.close()


def test_only_background_stores_start_the_backfill(tmp_path, monkeypatch):
    store = _predated_store(tmp_path, monkeypatch, 12)
    try:
        assert store._start_substring_background() is None  # background_queues=False: a CLI-style opener
        assert substring_index.is_complete(store.db) is False
        store.background_queues = True
        thread = store._start_substring_background()
        thread.join(timeout=30)
        assert not thread.is_alive() and substring_index.is_complete(store.db)
        assert store._start_substring_background() is None
        assert store.substring_error is None
    finally:
        store.db.close()


def test_incomplete_index_is_on_for_recall_but_callers_scan_with_like(tmp_path, monkeypatch):
    import dashboard
    from file_context import FileContextGuard
    from total_agent_memory import lookup

    store = _predated_store(tmp_path, monkeypatch, 20)
    db = store.db
    db.execute("UPDATE knowledge SET content='Never edit src/app/widget.py blindly' WHERE id=7")
    db.commit()
    assert substring_index.available(db, is_postgres=False)
    sql_text, _ = substring_index.term_predicate(db, "ow_row_3", is_postgres=False)
    assert "knowledge_trigram" not in sql_text
    assert _via_predicate(db, "ld_row_3_") == _reference_like(db, "ld_row_3_") == {4}
    assert [row["id"] for row in dashboard.api_knowledge(db, search="ld_row_3_")["items"]] == [4]
    statements = []
    db.set_trace_callback(statements.append)
    warnings = FileContextGuard(db).get_file_warnings("/repo/src/app/widget.py")
    lookup_sql, _ = lookup._substring_predicate(db, "ld_row_3_")
    db.set_trace_callback(None)
    assert len(warnings["warnings"]) == 1 and "knowledge_trigram" not in lookup_sql
    assert not any("knowledge_trigram MATCH" in statement for statement in statements)
    substring_index.backfill(db, pause=0)
    assert "knowledge_trigram" in substring_index.term_predicate(db, "ld_row_3_", is_postgres=False)[0]
    db.close()


def test_stats_report_progress(tmp_path, monkeypatch):
    import server

    store = _predated_store(tmp_path, monkeypatch, 25)
    try:
        substring_index.backfill_step(store.db, "s", batch_rows=10)
        assert server.Recall(store)._substring_status() == {
            "enabled": True, "reason": None, "indexed": 10, "total": 25, "complete": False}
    finally:
        store.db.close()


def _save_works(server, store):
    kid = store.save_knowledge("s", "saved_with_a_broken_index", "fact", "p", [], "", skip_dedup=True,
                               skip_quality=True)[0]
    return store.db.execute("SELECT content FROM knowledge WHERE id=?", (kid,)).fetchone()[0]


@pytest.mark.parametrize("damage", ["dropped_table", "dropped_state", "emptied_shadow_table", "emptied_config_table"])
def test_a_broken_index_never_blocks_saves(tmp_path, monkeypatch, damage):
    import server

    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    first = server.Store(background_queues=False)
    _raw_rows(first.db, 5)
    if damage == "dropped_table":
        first.db.execute("DROP TABLE knowledge_trigram")
    elif damage == "dropped_state":
        first.db.execute("DROP TABLE knowledge_trigram_state")
    elif damage == "emptied_shadow_table":
        first.db.execute("DELETE FROM knowledge_trigram_data")
    else:  # no SQLite can open, hence DROP, the table after this
        first.db.execute("DELETE FROM knowledge_trigram_config")
    first.db.commit()
    first.db.close()
    fresh = sqlite3.connect(tmp_path / "memory.db")
    with pytest.raises(sqlite3.Error):  # the hazard: a broken index fails the write that fires its trigger
        fresh.execute("INSERT INTO knowledge(session_id,content,project,type,status,created_at,last_confirmed) "
                      "VALUES ('s','hazard_row','p','fact','active','2026-01-01','2026-01-01')")
        fresh.execute("SELECT rowid FROM knowledge_trigram WHERE knowledge_trigram MATCH 'abc'").fetchall()
    fresh.close()
    second = server.Store(background_queues=False)
    second._embed_mode = "none"
    try:
        assert _save_works(server, second) == "saved_with_a_broken_index"
        assert substring_index.is_complete(second.db) is False  # recreated empty, filled later
        substring_index.backfill(second.db, pause=0)
        assert len(_matching(second.db, "with_a_broken")) == 1 and _integrity_ok(second.db)
    finally:
        second.db.close()


def test_when_the_index_cannot_be_created_triggers_go_and_saves_survive(tmp_path, monkeypatch):
    import server

    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    first = server.Store(background_queues=False)
    first.db.execute("DROP TABLE knowledge_trigram")
    first.db.commit()
    first.db.close()

    def disk_full(db):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(substring_index, "create_knowledge_trigram", disk_full)
    second = server.Store(background_queues=False)
    second._embed_mode = "none"
    try:
        assert "disk is full" in second.substring_error
        assert not second.db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name LIKE 'k_trg_%'").fetchone()
        assert _save_works(server, second) == "saved_with_a_broken_index"
        status = server.Recall(second)._substring_status()
        assert status["enabled"] is False and "disk is full" in status["reason"]
        assert second._start_substring_background() is None
    finally:
        second.db.close()


def test_a_failed_migration_does_not_stop_the_server(tmp_path, monkeypatch):
    import server
    from memory_core import schema_migration

    real_apply = schema_migration.MigrationRunner.apply

    def apply(self, migration):
        if migration.version == "061" and migration.script != "SELECT 1;":
            raise schema_migration.MigrationFailed("Migration 061 failed: database or disk is full")
        return real_apply(self, migration)

    monkeypatch.setattr(schema_migration.MigrationRunner, "apply", apply)
    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    store = server.Store(background_queues=False)
    store._embed_mode = "none"
    try:
        assert store.db.execute("SELECT version FROM migrations WHERE version='061'").fetchone()
        assert _save_works(server, store) == "saved_with_a_broken_index"
        assert substring_index.available(store.db, is_postgres=False)  # start-up created it empty after all
    finally:
        store.db.close()


# ─── the LIKE scans it replaces ──────────────────────────────────────────────

SPECIAL_ROWS = [
    "discount 50% off today", "snake_case_name here", "snakeXcaseXname lookalike", "it's a \"quoted\" word",
    "NEAR(a b) AND OR NOT * ^ : - ( )", "back\\slash path C:\\tmp\\x", "100%_done", "plain text row",
    "Сохранить заметку", "сохранить заметку про Память", "Mixed CASE Identifier", "mixed case identifier",
]
SPECIAL_TERMS = ["50%", "0% o", "e_c", "snake_case", "'s a", '"quoted"', "NEAR(", "AND OR", "* ^", "\\slash",
                 "C:\\t", "%_d", "100%", "ase_n", "case", "CASE", "Сохран", "сохран", "аметк", "ident"]


def _reference_like(db, term):
    pattern = substring_index.like_pattern(term)
    return {row[0] for row in db.execute(
        "SELECT id FROM knowledge WHERE content LIKE ? ESCAPE '\\' OR context LIKE ? ESCAPE '\\' "
        "OR tags LIKE ? ESCAPE '\\'", (pattern, pattern, pattern))}


def _via_predicate(db, term):
    sql_text, params = substring_index.term_predicate(db, term, is_postgres=False, alias="k")
    return {row[0] for row in db.execute(f"SELECT k.id FROM knowledge k WHERE {sql_text}", params)}


def test_index_backed_predicate_equals_the_like_scan(sqlite_store):
    db = sqlite_store.db
    rng = random.Random(20260101)
    alphabet = "abcdeXYZ_%'\" *-:\\сохран"
    rows = list(SPECIAL_ROWS) + ["".join(rng.choice(alphabet) for _ in range(rng.randint(5, 40)))
                                 for _ in range(300)]
    for number, text in enumerate(rows):
        db.execute("INSERT INTO knowledge(session_id,content,context,tags,project,type,status,created_at,"
                   "last_confirmed) VALUES ('s',?,?,?,'p','fact','active','2026-01-01','2026-01-01')",
                   (text, rows[(number * 7) % len(rows)][:15], '["' + rows[(number * 3) % len(rows)][:10] + '"]'))
    db.commit()
    terms = list(SPECIAL_TERMS)
    for text in rows:
        start = rng.randrange(0, max(1, len(text) - 3))
        terms.append(text[start:start + rng.randint(3, 8)])
    checked = 0
    for term in terms:
        if len(term) < substring_index.MIN_TERM_CHARS:
            continue
        assert _via_predicate(db, term) == _reference_like(db, term), repr(term)
        checked += 1
    assert checked > 200
    sql_text, _ = substring_index.term_predicate(db, "abcdef", is_postgres=False)
    assert "knowledge_trigram" in sql_text


def test_common_terms_keep_the_scan(sqlite_store, monkeypatch):
    db = sqlite_store.db
    for number in range(4):
        db.execute("INSERT INTO knowledge(session_id,content,project,type,status,created_at,last_confirmed) "
                   "VALUES ('s',?,'p','fact','active','2026-01-01','2026-01-01')", (f"common_term row {number}",))
    db.commit()
    assert "knowledge_trigram" in substring_index.term_predicate(db, "mon_ter", is_postgres=False)[0]
    monkeypatch.setattr(substring_index, "INDEXED_MATCH_ROWS", 3)
    sql_text, _ = substring_index.term_predicate(db, "mon_ter", is_postgres=False)
    assert "knowledge_trigram" not in sql_text
    assert _via_predicate(db, "mon_ter") == _reference_like(db, "mon_ter") == {1, 2, 3, 4}


def test_every_term_of_a_query_must_occur(stack):
    server, save, _ = stack
    both = save("call set_wired_limit then flush_all_pages")
    save("call set_wired_limit only")
    save("flush_all_pages only")
    result = _search(server, "et_wired_lim ush_all_pa")
    assert [hit["id"] for hit in _hits(result) if "substring" in hit["via"]] == [both]


def test_short_terms_fall_back_to_the_like_scan(sqlite_store):
    db = sqlite_store.db
    db.execute("INSERT INTO knowledge(session_id,content,project,type,status,created_at,last_confirmed) "
               "VALUES ('s','a%b ab','p','fact','active','2026-01-01','2026-01-01')")
    db.commit()
    sql_text, _ = substring_index.term_predicate(db, "a%", is_postgres=False)
    assert "knowledge_trigram" not in sql_text
    assert _via_predicate(db, "a%") == {1}
    assert _via_predicate(db, "%b") == {1} and _via_predicate(db, "zz") == set()


def test_dashboard_search_uses_the_index_and_treats_wildcards_as_text(sqlite_store):
    import dashboard

    db = sqlite_store.db
    for text in ("flag --set_wired_limit documented", "set wired limit with spaces", "ratio is 50% here"):
        db.execute("INSERT INTO knowledge(session_id,content,project,type,status,created_at,last_confirmed) "
                   "VALUES ('s',?,'p','fact','active','2026-01-01','2026-01-01')", (text,))
    db.commit()
    assert [row["id"] for row in dashboard.api_knowledge(db, search="ired_lim")["items"]] == [1]
    assert [row["id"] for row in dashboard.api_knowledge(db, search="50%")["items"]] == [3]
    assert dashboard.api_knowledge(db, search="%%%")["total"] == 0


def test_file_context_scan_uses_the_index(sqlite_store):
    from file_context import FileContextGuard

    db = sqlite_store.db
    db.execute("INSERT INTO knowledge(session_id,content,project,type,status,created_at,last_confirmed) "
               "VALUES ('s','Never edit src/memory_core/retrieval.py without a test','p','fact','active',"
               "'2026-01-01','2026-01-01')")
    db.commit()
    statements = []
    db.set_trace_callback(statements.append)
    warnings = FileContextGuard(db).get_file_warnings("/repo/src/memory_core/retrieval.py")
    db.set_trace_callback(None)
    assert any("knowledge_trigram" in statement for statement in statements)
    assert len(warnings["warnings"]) == 1


def test_lookup_fallback_scan_is_literal_and_indexed(tmp_path):
    from total_agent_memory import lookup

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE knowledge(id INTEGER PRIMARY KEY, project TEXT, type TEXT, content TEXT, context TEXT, "
               "tags TEXT, created_at TEXT, status TEXT)")
    db.execute("CREATE VIRTUAL TABLE knowledge_trigram USING fts5(content, context, tags, content='knowledge', "
               "content_rowid='id', tokenize='trigram')")
    db.execute("CREATE TABLE knowledge_trigram_state(id INTEGER PRIMARY KEY, high_water INTEGER, ceiling INTEGER)")
    db.execute("INSERT INTO knowledge_trigram_state VALUES (1, 0, 0)")
    for text in ("kept set_wired_limit row", "100% sure", "1000 sure"):
        cursor = db.execute("INSERT INTO knowledge(project,type,content,context,tags,created_at,status) "
                            "VALUES ('p','fact',?,'','[]','2026-01-01','active')", (text,))
        db.execute("INSERT INTO knowledge_trigram(rowid,content,context,tags) VALUES (?,?, '', '[]')",
                   (cursor.lastrowid, text))
    assert [row["id"] for row in lookup.search(db, "ired_lim")] == [1]
    assert [row["id"] for row in lookup.search(db, "100%")] == [2]
    assert lookup.search(db, "zz") == []


# ─── erasure and stored-secret redaction leave nothing in the new index ──────

SECRET_FRAGMENT = "qzxjvkw"


def _files_containing(root: Path, needle: str) -> list[str]:
    return sorted(path.name for path in root.rglob("memory.db*")
                  if needle.encode() in path.read_bytes().lower())


def test_hard_erasure_leaves_no_trigram_of_the_record(tmp_path, monkeypatch):
    import asyncio
    import json

    import server

    for sub in ("raw", "blobs", "chroma"):
        (tmp_path / sub).mkdir(exist_ok=True)
    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    store = server.Store(background_queues=False)
    store._embed_mode = "none"
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "recall", server.Recall(store))
    monkeypatch.setattr(server, "SID", "erase-test")
    monkeypatch.setattr(server, "_v5_modules", {})
    store.db.execute("INSERT INTO sessions (id, started_at, project, status) VALUES ('erase-test', "
                     "'2026-01-01T00:00:00Z', 'p', 'open')")
    store.db.commit()
    try:
        kid = store.save_knowledge("erase-test", f"Contract {SECRET_FRAGMENT}_ref was cancelled", "fact", "p", [],
                                   "", skip_dedup=True, skip_quality=True)[0]
        store.save_knowledge("erase-test", "Unrelated note about CI caching", "fact", "p", [], "",
                             skip_dedup=True, skip_quality=True)
        store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert _matching(store.db, SECRET_FRAGMENT) == [kid]
        assert _files_containing(tmp_path, SECRET_FRAGMENT)
        content, is_error = asyncio.run(server._call_tool_impl("memory_delete", {"id": kid, "hard": True}))
        assert not is_error, content[0].text
        assert json.loads(content[0].text)["erased"] == [kid]
        store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert _matching(store.db, SECRET_FRAGMENT) == []
        assert _files_containing(tmp_path, SECRET_FRAGMENT) == []
    finally:
        store.db.close()


def test_redact_existing_leaves_no_trigram_of_the_secret(tmp_path, monkeypatch):
    import stored_secrets

    secret = "sk_" + "live_" + "51HxYzAbCdEfGhIjKlMnOpQrStUvWx"
    for sub in ("raw", "blobs", "chroma", "backups"):
        (tmp_path / sub).mkdir(exist_ok=True)
    import server

    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    store = server.Store(background_queues=False)
    store.db.execute("INSERT INTO knowledge(session_id,content,project,type,status,created_at,last_confirmed) "
                     "VALUES ('s',?,'p','fact','active','2026-01-01','2026-01-01')", (f"Stripe key is {secret} ok",))
    store.db.commit()
    assert _matching(store.db, "HxYzAbCd") == [1]
    store.db.close()
    result = stored_secrets.redact(tmp_path)
    assert result["tables"]["knowledge"] == 1
    db = sqlite3.connect(tmp_path / "memory.db")
    try:
        assert _matching(db, "HxYzAbCd") == []
        assert _matching(db, "Stripe key is [REDACTED]") == [1]
    finally:
        db.close()
    for path in tmp_path.glob("memory.db*"):
        assert b"hxyzabcd" not in path.read_bytes().lower(), path.name


def test_migration_061_is_idempotent(sqlite_store):
    path = Path(__file__).parent.parent / "migrations" / "061_substring_trigram_index.sql"
    before = _trigram_objects(sqlite_store.db)
    sqlite_store.db.executescript(path.read_text(encoding="utf-8"))
    assert _trigram_objects(sqlite_store.db) == before
