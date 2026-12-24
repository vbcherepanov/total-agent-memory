"""Transitive fact materialisation: off by default, idempotent across every row status, project-scoped."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from workers import consolidation_daemon  # noqa: E402

PROJECT = "alpha"
OTHER = "beta"


@pytest.fixture
def db(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "t.db"), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE knowledge (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, type TEXT, content TEXT,
            context TEXT DEFAULT '', project TEXT DEFAULT 'general', tags TEXT DEFAULT '[]',
            status TEXT DEFAULT 'active', confidence REAL DEFAULT 1.0, created_at TEXT,
            superseded_by INTEGER, source TEXT DEFAULT 'explicit'
        );
        CREATE TABLE graph_nodes (id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE graph_edges (id TEXT PRIMARY KEY, source_id TEXT, target_id TEXT, relation_type TEXT);
        CREATE TABLE knowledge_nodes (knowledge_id INTEGER, node_id TEXT, PRIMARY KEY(knowledge_id, node_id));
        """
    )
    yield conn
    conn.close()


def _node(db, node_id: str, project: str | None, status: str = "active") -> None:
    db.execute("INSERT INTO graph_nodes (id, name) VALUES (?, ?)", (node_id, node_id.upper()))
    if project is not None:
        kid = db.execute(
            "INSERT INTO knowledge (type, content, project, status) VALUES ('fact', ?, ?, ?)",
            (f"about {node_id}", project, status),
        ).lastrowid
        db.execute("INSERT INTO knowledge_nodes VALUES (?, ?)", (kid, node_id))


def _edge(db, a: str, b: str) -> None:
    db.execute(
        "INSERT INTO graph_edges VALUES (?, ?, ?, 'uses')", (f"{a}-{b}", a, b)
    )


def _chain(db, project: str = PROJECT) -> None:
    """a -> b -> c, all three linked to `project`: one transitive fact (a, c)."""
    for n in "abc":
        _node(db, n, project)
    _edge(db, "a", "b")
    _edge(db, "b", "c")


def _run(db, project: str = PROJECT) -> int:
    return consolidation_daemon._materialize_transitive_facts(db, project, pause_check=lambda: False)


def _transitive_rows(db) -> int:
    return db.execute("SELECT COUNT(*) FROM knowledge WHERE source='transitive'").fetchone()[0]


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("MEMORY_TRANSITIVE_FACTS", "1")


def test_disabled_by_default_creates_nothing(db, monkeypatch):
    monkeypatch.delenv("MEMORY_TRANSITIVE_FACTS", raising=False)
    _chain(db)
    assert _run(db) == 0
    assert _transitive_rows(db) == 0


def test_second_run_is_idempotent(db, enabled):
    _chain(db)
    assert _run(db) == 1
    assert _run(db) == 0
    assert _transitive_rows(db) == 1


@pytest.mark.parametrize("status", ["superseded", "merged", "archived"])
def test_retired_row_is_not_created_again(db, enabled, status):
    _chain(db)
    assert _run(db) == 1
    db.execute("UPDATE knowledge SET status = ? WHERE source = 'transitive'", (status,))
    assert _run(db) == 0
    assert _transitive_rows(db) == 1


def test_edge_into_another_project_does_not_leak(db, enabled):
    _node(db, "a", PROJECT)
    _node(db, "b", PROJECT)
    _node(db, "c", OTHER)
    _edge(db, "a", "b")
    _edge(db, "b", "c")
    assert _run(db, PROJECT) == 0
    assert _transitive_rows(db) == 0


def test_endpoint_with_only_retired_records_does_not_count(db, enabled):
    _node(db, "a", PROJECT)
    _node(db, "b", PROJECT)
    _node(db, "c", PROJECT, status="archived")
    _edge(db, "a", "b")
    _edge(db, "b", "c")
    assert _run(db) == 0


def test_dedup_any_status_only_when_asked(db):
    from background_writes import save_background_knowledge

    kwargs = {"content": "same text", "ktype": "fact", "project": PROJECT, "session_id": "s"}
    first = save_background_knowledge(db, **kwargs)
    db.execute("UPDATE knowledge SET status = 'archived' WHERE id = ?", (first.id,))
    again = save_background_knowledge(db, **kwargs, dedup_any_status=True)
    assert again.created is False and again.id == first.id
    assert save_background_knowledge(db, **kwargs).created is True
