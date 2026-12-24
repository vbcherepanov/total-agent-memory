"""Tests for backfill_orphan_edges utility."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


@pytest.fixture
def bo_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    root = Path(__file__).parent.parent
    conn.executescript((root / "migrations" / "001_v5_schema.sql").read_text(encoding="utf-8"))
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS knowledge (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            content TEXT, status TEXT DEFAULT 'active',
            superseded_by INTEGER, created_at TEXT
        );
        """
    )
    conn.executescript((root / "migrations" / "003_triple_extraction_queue.sql").read_text(encoding="utf-8"))
    yield conn
    conn.close()


def _add_node(db, name: str, type_: str = "concept", mentions: int = 1) -> str:
    import uuid
    nid = uuid.uuid4().hex
    db.execute(
        "INSERT INTO graph_nodes (id, type, name, mention_count, first_seen_at, last_seen_at) "
        "VALUES (?, ?, ?, ?, '2026-04-14T00:00:00Z', '2026-04-14T00:00:00Z')",
        (nid, type_, name, mentions),
    )
    return nid


def _add_knowledge(db, content: str) -> int:
    return db.execute(
        "INSERT INTO knowledge (content, created_at) VALUES (?, '2026-04-14T00:00:00Z')",
        (content,),
    ).lastrowid


def _link(db, kid: int, node_id: str):
    db.execute(
        "INSERT OR REPLACE INTO knowledge_nodes (knowledge_id, node_id, role, strength) "
        "VALUES (?, ?, 'mentions', 1.0)",
        (kid, node_id),
    )


def _add_edge(db, src: str, tgt: str, rel: str = "uses"):
    import uuid
    db.execute(
        "INSERT INTO graph_edges (id, source_id, target_id, relation_type, weight, created_at) "
        "VALUES (?, ?, ?, ?, 1.0, '2026-04-14T00:00:00Z')",
        (uuid.uuid4().hex, src, tgt, rel),
    )


def test_find_orphans_excludes_connected_nodes(bo_db):
    from tools.backfill_orphan_edges import find_orphan_nodes

    a = _add_node(bo_db, "alpha", mentions=3)
    b = _add_node(bo_db, "beta", mentions=2)
    c = _add_node(bo_db, "gamma", mentions=5)
    _add_edge(bo_db, a, b)
    bo_db.commit()

    orphans = find_orphan_nodes(bo_db, min_mentions=1)
    names = {r["name"] for r in orphans}
    assert "gamma" in names
    assert "alpha" not in names
    assert "beta" not in names


def test_find_orphans_respects_min_mentions(bo_db):
    from tools.backfill_orphan_edges import find_orphan_nodes

    _add_node(bo_db, "rare", mentions=1)
    _add_node(bo_db, "common", mentions=10)
    bo_db.commit()

    assert {r["name"] for r in find_orphan_nodes(bo_db, min_mentions=1)} == {"rare", "common"}
    assert {r["name"] for r in find_orphan_nodes(bo_db, min_mentions=5)} == {"common"}


def test_find_orphans_orders_by_mentions_desc(bo_db):
    from tools.backfill_orphan_edges import find_orphan_nodes

    _add_node(bo_db, "low", mentions=2)
    _add_node(bo_db, "high", mentions=50)
    _add_node(bo_db, "mid", mentions=10)
    bo_db.commit()

    orphans = find_orphan_nodes(bo_db, min_mentions=1)
    assert [r["name"] for r in orphans] == ["high", "mid", "low"]


def test_knowledge_ids_linked_to_nodes_deduplicates(bo_db):
    from tools.backfill_orphan_edges import knowledge_ids_linked_to_nodes

    n1 = _add_node(bo_db, "n1")
    n2 = _add_node(bo_db, "n2")
    k1 = _add_knowledge(bo_db, "shared")
    k2 = _add_knowledge(bo_db, "other")
    _link(bo_db, k1, n1)
    _link(bo_db, k1, n2)   # same knowledge, two nodes
    _link(bo_db, k2, n2)
    bo_db.commit()

    kids = knowledge_ids_linked_to_nodes(bo_db, [n1, n2])
    assert set(kids) == {k1, k2}
    assert len(kids) == 2  # k1 only once despite two links


def test_knowledge_ids_skips_archived(bo_db):
    from tools.backfill_orphan_edges import knowledge_ids_linked_to_nodes

    n = _add_node(bo_db, "x")
    k_active = _add_knowledge(bo_db, "active")
    k_arch = _add_knowledge(bo_db, "archived")
    _link(bo_db, k_active, n)
    _link(bo_db, k_arch, n)
    bo_db.execute("UPDATE knowledge SET status='archived' WHERE id=?", (k_arch,))
    bo_db.commit()

    kids = knowledge_ids_linked_to_nodes(bo_db, [n])
    assert kids == [k_active]


def test_enqueue_is_idempotent(bo_db):
    from tools.backfill_orphan_edges import enqueue

    k1 = _add_knowledge(bo_db, "a")
    k2 = _add_knowledge(bo_db, "b")
    bo_db.commit()

    # First run enqueues 2
    assert enqueue(bo_db, [k1, k2]) == 2
    # Second run — already pending, adds nothing
    assert enqueue(bo_db, [k1, k2]) == 0

    cnt = bo_db.execute(
        "SELECT COUNT(*) FROM triple_extraction_queue WHERE status='pending'"
    ).fetchone()[0]
    assert cnt == 2


def test_main_with_trigger_now_touches_the_reflect_trigger(tmp_path, monkeypatch):
    from tools import backfill_orphan_edges

    db = sqlite3.connect(tmp_path / "memory.db")
    db.row_factory = sqlite3.Row
    root = Path(__file__).parent.parent
    db.executescript((root / "migrations" / "001_v5_schema.sql").read_text(encoding="utf-8"))
    db.executescript(
        "CREATE TABLE IF NOT EXISTS knowledge (id INTEGER PRIMARY KEY AUTOINCREMENT, content TEXT, "
        "status TEXT DEFAULT 'active', superseded_by INTEGER, created_at TEXT);"
    )
    db.executescript((root / "migrations" / "003_triple_extraction_queue.sql").read_text(encoding="utf-8"))
    _link(db, _add_knowledge(db, "orphan mention"), _add_node(db, "lonely"))
    db.commit()
    db.close()

    monkeypatch.setenv("TAM_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["backfill_orphan_edges", "--min-mentions=1", "--trigger-now"])

    assert backfill_orphan_edges.main() == 0
    assert (tmp_path / ".reflect-pending").exists()


# ── attempts ledger, daily cap, argument parsing ──────────────────────────────

import re
from datetime import datetime, timedelta, timezone

MODEL_A = "ollama:model-a"
MODEL_B = "ollama:model-b"
T0 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def _orphan_with_record(db, name: str, content: str, mentions: int = 5) -> tuple[str, int]:
    nid = _add_node(db, name, mentions=mentions)
    kid = _add_knowledge(db, content)
    _link(db, kid, nid)
    db.commit()
    return nid, kid


def _run(db, *, model=MODEL_A, now=T0, cap=0, limit=500, min_mentions=1):
    from tools import backfill_orphan_edges as bo

    bo.ensure_attempts_table(db)
    plan = bo.plan_backfill(db, min_mentions=min_mentions, limit=limit, model=model, cap=cap, now=lambda: now)
    return plan, bo.enqueue(db, plan.to_enqueue, model=model, now=lambda: now)


def _drain_queue(db):
    db.execute("DELETE FROM triple_extraction_queue")
    db.commit()


def test_second_run_in_a_row_enqueues_nothing(bo_db):
    _orphan_with_record(bo_db, "alpha", "text one")
    plan, added = _run(bo_db)
    assert added == 1
    _drain_queue(bo_db)
    plan, added = _run(bo_db)
    assert plan.to_enqueue == [] and plan.nodes == [] and added == 0


def test_changed_content_is_enqueued_once_more(bo_db):
    _, kid = _orphan_with_record(bo_db, "alpha", "text one")
    _run(bo_db)
    _drain_queue(bo_db)
    bo_db.execute("UPDATE knowledge SET content='text two' WHERE id=?", (kid,))
    bo_db.commit()
    assert _run(bo_db)[1] == 1
    _drain_queue(bo_db)
    assert _run(bo_db)[1] == 0


def test_different_model_makes_record_eligible(bo_db):
    _orphan_with_record(bo_db, "alpha", "text one")
    _run(bo_db, model=MODEL_A)
    _drain_queue(bo_db)
    assert _run(bo_db, model=MODEL_A)[1] == 0
    assert _run(bo_db, model=MODEL_B)[1] == 1


def test_attempted_nodes_do_not_consume_the_limit(bo_db):
    for i in range(3):
        _orphan_with_record(bo_db, f"old{i}", f"old text {i}", mentions=50)
    _run(bo_db, limit=3)
    _drain_queue(bo_db)
    _, fresh = _orphan_with_record(bo_db, "fresh", "fresh text", mentions=2)
    plan, added = _run(bo_db, limit=3)
    assert added == 1
    assert plan.to_enqueue == [fresh]


def test_daily_cap_is_respected_and_resets_after_24_hours(bo_db):
    for i in range(5):
        _orphan_with_record(bo_db, f"n{i}", f"text {i}")
    plan, added = _run(bo_db, cap=2)
    assert added == 2 and plan.held_back == 3
    _drain_queue(bo_db)
    plan, added = _run(bo_db, cap=2, now=T0 + timedelta(hours=23))
    assert added == 0 and plan.held_back == 3
    _drain_queue(bo_db)
    plan, added = _run(bo_db, cap=2, now=T0 + timedelta(hours=24, minutes=1))
    assert added == 2 and plan.held_back == 1


def test_cap_zero_means_unlimited(bo_db):
    for i in range(4):
        _orphan_with_record(bo_db, f"n{i}", f"text {i}")
    assert _run(bo_db, cap=0)[1] == 4


def test_plan_reports_records_skipped_as_attempted(bo_db):
    nid = _add_node(bo_db, "alpha", mentions=5)
    done = _add_knowledge(bo_db, "done text")
    todo = _add_knowledge(bo_db, "todo text")
    _link(bo_db, done, nid)
    _link(bo_db, todo, nid)
    bo_db.commit()
    from tools import backfill_orphan_edges as bo

    bo.ensure_attempts_table(bo_db)
    assert bo.enqueue(bo_db, [done], model=MODEL_A, now=lambda: T0) == 1
    plan = bo.plan_backfill(bo_db, min_mentions=1, limit=10, model=MODEL_A, cap=0, now=lambda: T0)
    assert plan.to_enqueue == [todo]
    assert plan.skipped_attempted == 1


def test_deleting_a_record_removes_its_attempts(bo_db):
    _, kid = _orphan_with_record(bo_db, "alpha", "text one")
    _run(bo_db)
    root = Path(__file__).parent.parent
    bo_db.executescript((root / "migrations" / "060_orphan_backfill_attempts.sql").read_text(encoding="utf-8"))
    bo_db.execute("DELETE FROM knowledge WHERE id=?", (kid,))
    assert bo_db.execute("SELECT COUNT(*) FROM orphan_backfill_attempts").fetchone()[0] == 0


def test_migration_060_applies_twice_and_matches_the_tool_ddl(bo_db):
    from tools import backfill_orphan_edges as bo

    sql = (Path(__file__).parent.parent / "migrations" / "060_orphan_backfill_attempts.sql").read_text(encoding="utf-8")
    bo_db.executescript(sql)
    bo_db.executescript(sql)
    bo.ensure_attempts_table(bo_db)
    cols = [r[1] for r in bo_db.execute("PRAGMA table_info(orphan_backfill_attempts)")]
    assert cols == ["knowledge_id", "content_hash", "model", "attempted_at"]


def _main(tmp_path, monkeypatch, *args):
    from tools import backfill_orphan_edges

    monkeypatch.setenv("TAM_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["backfill_orphan_edges", *args])
    return backfill_orphan_edges.main()


def _main_db(tmp_path):
    db = sqlite3.connect(tmp_path / "memory.db")
    db.row_factory = sqlite3.Row
    root = Path(__file__).parent.parent
    db.executescript((root / "migrations" / "001_v5_schema.sql").read_text(encoding="utf-8"))
    db.executescript(
        "CREATE TABLE IF NOT EXISTS knowledge (id INTEGER PRIMARY KEY AUTOINCREMENT, content TEXT, "
        "status TEXT DEFAULT 'active', superseded_by INTEGER, created_at TEXT);"
    )
    db.executescript((root / "migrations" / "003_triple_extraction_queue.sql").read_text(encoding="utf-8"))
    _link(db, _add_knowledge(db, "orphan mention"), _add_node(db, "lonely", mentions=3))
    db.commit()
    return db


def test_main_dry_run_writes_nothing(tmp_path, monkeypatch):
    _main_db(tmp_path).close()
    assert _main(tmp_path, monkeypatch, "--dry-run", "--trigger-now") == 0
    db = sqlite3.connect(tmp_path / "memory.db")
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "orphan_backfill_attempts" not in tables
    assert db.execute("SELECT COUNT(*) FROM triple_extraction_queue").fetchone()[0] == 0
    assert not (tmp_path / ".reflect-pending").exists()


def test_main_second_run_enqueues_nothing(tmp_path, monkeypatch):
    _main_db(tmp_path).close()
    assert _main(tmp_path, monkeypatch) == 0
    db = sqlite3.connect(tmp_path / "memory.db")
    db.execute("DELETE FROM triple_extraction_queue")
    db.commit()
    before = 0
    assert _main(tmp_path, monkeypatch) == 0
    assert db.execute("SELECT COUNT(*) FROM triple_extraction_queue").fetchone()[0] == before


def test_main_default_min_mentions_is_three(tmp_path, monkeypatch):
    db = _main_db(tmp_path)
    _link(db, _add_knowledge(db, "rare"), _add_node(db, "rare", mentions=2))
    db.commit()
    db.close()
    assert _main(tmp_path, monkeypatch) == 0
    db = sqlite3.connect(tmp_path / "memory.db")
    assert db.execute("SELECT COUNT(*) FROM triple_extraction_queue").fetchone()[0] == 1


@pytest.mark.parametrize("flag", ["--bogus", "--limit", "--limit=abc", "--min-mentions=x", "--dry-run=1", "stray"])
def test_unknown_or_malformed_flags_exit_with_2(tmp_path, monkeypatch, capsys, flag):
    _main_db(tmp_path).close()
    assert _main(tmp_path, monkeypatch, flag) == 2
    assert "error" in capsys.readouterr().err


def _template_args() -> dict[str, list[str]]:
    root = Path(__file__).parent.parent
    found = {}
    for rel in (
        "launchagents/com.claude.memory.orphan-backfill.plist",
        "systemd/claude-memory-orphan-backfill.service",
        "docker/scheduler_daemon.py",
        "install.ps1",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        found[rel] = re.findall(r"--[a-z-]+(?:=\d+)?", text[text.index("min-mentions") - 2 :][:140])
    return found


def test_scheduler_templates_pass_only_known_flags_with_min_mentions_three():
    from tools import backfill_orphan_edges as bo

    for rel, args in _template_args().items():
        assert "--min-mentions=3" in args, rel
        assert bo.parse_args(args)["min_mentions"] == 3, rel
