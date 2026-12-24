"""Excluded tags are applied before the candidate pool is cut; auto summaries are opt-in; additional_solutions is opt-in."""

from __future__ import annotations

import asyncio
import json

import pytest

import config
import server
from memory_core.retrieval import SearchScope
from memory_core.tag_exclusion import excluded_ids, excluded_tags_predicate, fill_quota

WANTED = 3
NOISE = 14


def _insert(db, identity, content, tags, project="p", kind="fact", source="explicit"):
    db.execute(
        "INSERT INTO knowledge(id,content,session_id,project,type,status,tags,source,created_at,last_confirmed) "
        "VALUES (?,?,'s',?,?,'active',?,?,'2026-01-01','2026-01-01')",
        (identity, content, project, kind, json.dumps(tags), source))


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    monkeypatch.setenv("MEMORY_CROSS_RERANK", "off")
    monkeypatch.setenv("MEMORY_RECALL_COMPOUND_SLOTS", "off")
    instance = server.Store()
    instance._embed_mode = "none"
    # Short, keyword-dense noise rows outrank the longer wanted rows on BM25.
    for index in range(NOISE):
        _insert(instance.db, 100 + index, "zircon zircon zircon", ["recovery", "p"])
    for index in range(WANTED):
        _insert(instance.db, 200 + index,
                f"calibration note {index}: the zircon sensor needs a monthly check of its housing seal", ["p"])
    for index in range(30):
        _insert(instance.db, 300 + index, f"unrelated lunch note number {index}", ["p"])
    instance.db.commit()
    yield instance
    instance.db.close()


def _ids(result):
    return [item["id"] for group in result["results"].values() for item in group]


def test_excluded_rows_do_not_eat_the_slots(store):
    result = server.Recall(store).search("zircon", project="p", limit=WANTED, record_usage=False)
    assert sorted(_ids(result)) == [200, 201, 202]


def test_exclusion_off_returns_the_noise(store, monkeypatch):
    monkeypatch.setenv("MEMORY_RECALL_EXCLUDE", "0")
    result = server.Recall(store).search("zircon", project="p", limit=WANTED, record_usage=False)
    assert set(_ids(result)) & set(range(100, 100 + NOISE))


def test_whole_tag_match_in_sql(store):
    _insert(store.db, 400, "zircon disaster handbook", ["disaster-recovery", "p"])
    store.db.commit()
    predicate, params = excluded_tags_predicate(("recovery",))
    rows = store.db.execute(f"SELECT k.id FROM knowledge k WHERE {predicate} AND k.id IN (100, 400)", params).fetchall()
    assert [row[0] for row in rows] == [400]


def test_predicate_escapes_like_wildcards(store):
    _insert(store.db, 401, "wildcard", ["a_b"])
    _insert(store.db, 402, "wildcard", ["axb"])
    store.db.commit()
    predicate, params = excluded_tags_predicate(("a_b",))
    rows = store.db.execute(f"SELECT k.id FROM knowledge k WHERE {predicate} AND k.id IN (401, 402)", params).fetchall()
    assert [row[0] for row in rows] == [402]
    assert excluded_tags_predicate(()) == ("1=1", [])


def test_fill_quota_widens_until_filled(store):
    ranking = [(100 + index, 1.0) for index in range(NOISE)] + [(200 + index, 0.5) for index in range(WANTED)]
    asked = []

    def fetch(window):
        asked.append(window)
        return ranking[:window]

    kept = fill_quota(fetch, WANTED, store.db, ("recovery",))
    assert [kid for kid, _ in kept] == [200, 201, 202]
    assert len(asked) > 1
    assert excluded_ids(store.db, [100, 200], ("recovery",)) == {100}


def test_fill_quota_stops_when_source_is_exhausted(store):
    ranking = [(100, 1.0), (101, 0.9)]
    assert fill_quota(lambda window: ranking[:window], 5, store.db, ("recovery",)) == []


def test_vector_pool_excludes_tagged_rows(store):
    from memory_core.vector_search import VectorScope
    where, params = VectorScope(dimension=4, excluded_tags=("recovery",)).sql()
    assert "LIKE" in where
    assert params[-1] == '%"recovery"%'
    assert VectorScope(dimension=4).sql()[0] == VectorScope(dimension=4, excluded_tags=()).sql()[0]


def test_scope_allows_checks_tags(store):
    scope = SearchScope(project="p", excluded_tags=("recovery",))
    assert not scope.allows({"id": 1, "project": "p", "tags": '["recovery"]'}, store.db)
    assert scope.allows({"id": 2, "project": "p", "tags": '["disaster-recovery"]'}, store.db)
    assert SearchScope(project="p").allows({"id": 1, "project": "p", "tags": '["recovery"]'}, store.db)


def test_compound_slots_respect_exclusion(store, monkeypatch):
    monkeypatch.setenv("MEMORY_RECALL_COMPOUND_SLOTS", "on")
    _insert(store.db, 500, "garnet vault passphrase rotation", ["recovery", "p"])
    _insert(store.db, 501, "unrelated garnet note", ["p"])
    store.db.commit()
    result = server.Recall(store).search("What is the zircon sensor check? And the garnet vault passphrase rotation?",
                                         project="p", limit=3, record_usage=False)
    assert 500 not in _ids(result)


def test_graph_neighbours_respect_exclusion(store):
    store.db.execute("INSERT INTO relations(from_id,to_id,type,created_at) VALUES (200,100,'related','2026-01-01')")
    store.db.commit()
    result = server.Recall(store).search("calibration housing seal", project="p", limit=10, record_usage=False)
    assert 200 in _ids(result)
    assert not set(_ids(result)) & set(range(100, 100 + NOISE))


# ── automatic summaries ────────────────────────────────────────────────────

@pytest.fixture
def summaries(store):
    _insert(store.db, 600, "quartz release summary of the turn", ["auto-saved", "turn-autosave", "p"], source="auto")
    _insert(store.db, 601, "quartz release summary of the session", ["session-autosave", "context-recovery", "p"],
            source="auto")
    _insert(store.db, 602, "quartz release notes written deliberately", ["session-note", "p"])
    store.db.commit()
    return store


def test_default_excluded_tags_cover_auto_summaries():
    assert set(config.AUTO_SUMMARY_TAGS) <= set(config.get_recall_excluded_tags())
    assert "session-note" not in config.get_recall_excluded_tags()
    assert config.without_auto_summary_tags(config.get_recall_excluded_tags()) == ("recovery", "auto-extract")


def test_auto_summaries_hidden_by_default_but_session_note_stays(summaries):
    ids = _ids(server.Recall(summaries).search("quartz release", project="p", limit=10, record_usage=False))
    assert 602 in ids
    assert 600 not in ids and 601 not in ids


def test_include_auto_returns_summaries(summaries):
    recall = server.Recall(summaries)
    ids = _ids(recall.search("quartz release", project="p", limit=10, record_usage=False, include_auto=True))
    assert {600, 601, 602} <= set(ids)
    # The cached default result must not leak into, or hide, the opted-in call.
    assert 600 not in _ids(recall.search("quartz release", project="p", limit=10, record_usage=False))


def test_search_by_tag_reaches_auto_summaries(summaries):
    assert {row["id"] for row in summaries.search_by_tag("turn-autosave")} == {600}


def test_tool_schema_declares_include_auto():
    tools = asyncio.run(server.list_tools())
    schema = next(tool for tool in tools if tool.name == "memory_recall").input_schema
    assert schema["properties"]["include_auto"]["type"] == "boolean"
    assert schema["properties"]["include_auto"]["default"] is False


def _recall_tool(monkeypatch, store, **arguments):
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "recall", server.Recall(store))
    monkeypatch.setattr(server, "_STORE_OWNER", None)
    monkeypatch.setattr(server, "_v5_modules", {})
    content, is_error = asyncio.run(server._call_tool_impl("memory_recall", arguments))
    assert not is_error
    return json.loads(content[0].text)


def test_tool_include_auto_lifts_the_exclusion(monkeypatch, summaries):
    default = _recall_tool(monkeypatch, summaries, query="quartz release", project="p")
    opted = _recall_tool(monkeypatch, summaries, query="quartz release", project="p", include_auto=True)
    assert {600, 601}.isdisjoint(_ids(default))
    assert {600, 601} <= set(_ids(opted))


# ── additional_solutions ───────────────────────────────────────────────────

@pytest.fixture
def solutions(store, monkeypatch):
    _insert(store.db, 700, "tourmaline cache invalidation fix for the billing worker", ["p"], kind="solution")
    _insert(store.db, 701, "tourmaline cache invalidation fix of another project", ["x"], project="other",
            kind="solution")
    _insert(store.db, 702, "tourmaline cache invalidation fix shared everywhere", ["g"], project="general",
            kind="solution")
    _insert(store.db, 703, "unrelated billing note", ["p"])
    store.db.commit()
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "recall", server.Recall(store))
    monkeypatch.setattr(server, "_STORE_OWNER", None)
    monkeypatch.setattr(server, "_v5_modules", {})
    return store


def _cognitive_tool(**arguments):
    content, is_error = asyncio.run(server._call_tool_impl("memory_recall", arguments))
    assert not is_error
    return json.loads(content[0].text)


def test_additional_solutions_absent_by_default(solutions, monkeypatch):
    monkeypatch.delenv("MEMORY_RECALL_ADDITIONAL_SOLUTIONS", raising=False)
    calls = []
    real = server._get_v5("cognitive", solutions.db)
    monkeypatch.setattr(real, "_find_solutions", lambda *args, **kwargs: calls.append(args) or [])
    payload = _cognitive_tool(query="tourmaline cache invalidation", project="p", limit=1)
    assert "additional_solutions" not in payload.get("cognitive", {})
    assert calls == [], "the solutions lookup must not run when the setting is off"


def test_other_cognitive_parts_survive_when_solutions_are_off(solutions, monkeypatch):
    monkeypatch.delenv("MEMORY_RECALL_ADDITIONAL_SOLUTIONS", raising=False)
    engine = server._get_v5("cognitive", solutions.db)
    monkeypatch.setattr(engine, "_find_relevant_rules", lambda *args, **kwargs: [{"id": 1, "rule": "keep me"}])
    payload = _cognitive_tool(query="tourmaline cache invalidation", project="p", limit=1)
    assert payload["cognitive"]["relevant_rules"] == [{"id": 1, "rule": "keep me"}]
    assert "additional_solutions" not in payload["cognitive"]


def test_additional_solutions_never_cross_projects(solutions, monkeypatch):
    monkeypatch.setenv("MEMORY_RECALL_ADDITIONAL_SOLUTIONS", "1")
    payload = _cognitive_tool(query="tourmaline cache invalidation", project="p", limit=1)
    extra = {item["id"] for item in payload["cognitive"].get("additional_solutions", [])}
    assert 701 not in extra
    assert 702 in extra or 700 in set(_ids(payload))


def test_find_solutions_scopes_to_project_and_general(solutions):
    from cognitive.engine import CognitiveEngine
    engine = CognitiveEngine(solutions.db)
    found = {row["id"] for row in engine._find_solutions(["tourmaline"], "p", {})}
    assert found == {700, 702}
    assert {row["id"] for row in engine._find_solutions(["tourmaline"], None, {})} == {700, 701, 702}


def test_on_query_can_skip_solutions(solutions):
    from cognitive.engine import CognitiveEngine
    engine = CognitiveEngine(solutions.db)
    assert engine.on_query("tourmaline cache invalidation", "p", include_solutions=False)["available_solutions"] == []
    assert engine.on_query("tourmaline cache invalidation", "p")["available_solutions"]


def test_setting_defaults_off(monkeypatch):
    monkeypatch.delenv("MEMORY_RECALL_ADDITIONAL_SOLUTIONS", raising=False)
    assert config.get_recall_additional_solutions() is False
    monkeypatch.setenv("MEMORY_RECALL_ADDITIONAL_SOLUTIONS", "on")
    assert config.get_recall_additional_solutions() is True

