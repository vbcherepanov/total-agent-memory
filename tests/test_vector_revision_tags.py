"""A tag edited in place must reach the cached candidate pool of the semantic tier."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from memory_core.vector_search import VectorScope, VectorSearch  # noqa: E402

EXCLUDED = ("archive-only",)


def _store(tmp_path, monkeypatch):
    import server

    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    return server.Store(background_queues=False)


def _seed(db, identity, tags):
    vector = np.asarray([1.0, 0.0], dtype=np.float32)
    db.execute("INSERT INTO knowledge(id,session_id,content,tags,project,type,status,created_at,last_confirmed) "
               "VALUES (?, 's', ?, ?, 'p', 'fact', 'active', '2026-01-01', '2026-01-01')",
               (identity, f"record {identity}", tags))
    db.execute("INSERT INTO embeddings(knowledge_id,binary_vector,float32_vector,embed_dim,embed_model,"
               "embedding_space,created_at) VALUES (?,?,?,?,?,?,'2026-01-01')",
               (identity, np.packbits(vector > 0).tobytes(), vector.tobytes(), 2, "m", "text"))


def _found(index):
    scope = VectorScope(2, project="p", excluded_tags=EXCLUDED)
    return sorted(identity for identity, _ in index.search([1.0, 0.0], scope, candidates=5, limit=5, exact_limit=10))


def test_tag_edit_in_place_changes_the_next_semantic_search(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    db = store.db
    try:
        _seed(db, 1, '["archive-only"]')
        _seed(db, 2, '["keep"]')
        db.commit()
        index = VectorSearch(db)
        assert _found(index) == [2]
        db.execute("UPDATE knowledge SET tags='[\"keep\"]' WHERE id=1")  # excluded tag removed
        db.execute("UPDATE knowledge SET tags='[\"archive-only\"]' WHERE id=2")  # excluded tag gained
        db.commit()
        assert _found(index) == [1]
    finally:
        db.close()


def test_revision_trigger_lists_tags(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    try:
        sql = store.db.execute(
            "SELECT sql FROM sqlite_master WHERE name='vector_revision_knowledge_update'").fetchone()[0]
        assert "tags" in sql.split("ON knowledge")[0]
    finally:
        store.db.close()
