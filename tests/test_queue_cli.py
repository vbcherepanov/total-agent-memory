"""`tam queue status|retry`: same numbers as doctor, failed rows return to pending through the queue classes."""
from __future__ import annotations

import io
import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import queue_cli  # noqa: E402
from doctor import checks as doctor_checks  # noqa: E402
from doctor import queues  # noqa: E402
from doctor.model import Context  # noqa: E402

MIGRATIONS = Path(__file__).parent.parent / "migrations"
STAMP = "2026-12-20T10:00:00Z"


@pytest.fixture
def memory(tmp_path) -> Path:
    root = tmp_path / "mem"
    root.mkdir()
    with closing(sqlite3.connect(root / "memory.db")) as db:
        for name in ("003_triple_extraction_queue.sql", "004_deep_enrichment.sql", "005_representations_queue.sql"):
            db.executescript((MIGRATIONS / name).read_text(encoding="utf-8"))
        db.execute("CREATE TABLE embedding_pending (knowledge_id INTEGER PRIMARY KEY, attempts INTEGER NOT NULL "
                   "DEFAULT 0, last_error TEXT, next_attempt_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT "
                   "'pending', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
        db.executemany("INSERT INTO triple_extraction_queue (knowledge_id, status, attempts, last_error, created_at) "
                       "VALUES (?,?,?,?,?)", [(1, "failed", 3, "llm down", STAMP), (2, "failed", 3, "bad json", STAMP),
                                              (2, "pending", 0, None, STAMP), (3, "done", 1, None, STAMP)])
        db.executemany("INSERT INTO deep_enrichment_queue (knowledge_id, status, attempts, last_error, created_at) "
                       "VALUES (?,?,?,?,?)", [(5, "failed", 3, "timeout", STAMP)])
        db.execute("INSERT INTO representations_queue (knowledge_id, status, attempts, created_at) "
                   "VALUES (9,'failed',3,?)", (STAMP,))
        db.execute("INSERT INTO embedding_pending (knowledge_id, status, attempts, next_attempt_at, created_at, "
                   "updated_at) VALUES (7,'failed',8,?,?,?)", (STAMP, STAMP, STAMP))
        db.commit()
    return root


def run(argv: list[str], memory: Path) -> tuple[int, str]:
    out = io.StringIO()
    return queue_cli.main(argv, memory_dir=memory, out=out), out.getvalue()


def rows(memory: Path, table: str) -> list[tuple]:
    with closing(sqlite3.connect(memory / "memory.db")) as db:
        return db.execute(f"SELECT knowledge_id, status, attempts, last_error FROM {table} "  # noqa: S608
                          "ORDER BY knowledge_id, status").fetchall()


def test_status_prints_every_queue(memory):
    code, text = run(["status"], memory)
    assert code == 0
    assert "triple extraction: done=1, failed=2, pending=1" in text
    assert "deep enrichment: failed=1" in text and "embedding backlog: failed=1" in text
    assert "hook extract-queue files: not present" in text


def test_status_json_matches_the_doctor_check(memory):
    code, text = run(["status", "--json"], memory)
    cli_numbers = {q["name"]: q["counts"] for q in json.loads(text)["queues"] if q["available"]}
    ctx = Context(memory_dir=memory, home=memory, system="Linux", environ={}, installed_version="1",
                  migrations_dir=memory, install_root=memory, now=datetime(2026, 12, 21, tzinfo=UTC).timestamp())
    result = doctor_checks.check_queues(ctx)
    assert code == 0 and cli_numbers == {name: dict(report["counts"]) for name, report in result.evidence.items()}
    assert result.status == "warn" and "triple extraction: 2 failed" in result.message


def test_status_for_one_queue(memory):
    _, text = run(["status", "deep_enrichment"], memory)
    assert text.strip() == "deep enrichment: failed=1"


def test_retry_moves_failed_rows_back_through_the_queue_methods(memory):
    code, text = run(["retry", "triple_extraction"], memory)
    assert code == 0 and "triple_extraction: 1 failed row(s) moved back to pending" in text
    assert rows(memory, "triple_extraction_queue") == [(1, "pending", 0, "llm down"), (2, "pending", 0, None),
                                                       (3, "done", 1, None)]
    assert rows(memory, "deep_enrichment_queue") == [(5, "failed", 3, "timeout")]


def test_retry_without_a_queue_covers_every_retryable_one(memory):
    code, text = run(["retry", "--json"], memory)
    assert json.loads(text) == {"retried": {"deep_enrichment": 1, "embedding": 1, "triple_extraction": 1}}
    assert rows(memory, "deep_enrichment_queue") == [(5, "pending", 0, "timeout")]
    assert rows(memory, "embedding_pending")[0][1:3] == ("pending", 0)
    assert run(["status", "--json"], memory)[1] and run(["retry"], memory)[0] == 0
    assert rows(memory, "representations_queue") == [(9, "failed", 3, None)]


def test_retry_says_when_a_queue_has_no_retry(memory):
    _, text = run(["retry", "representations"], memory)
    assert "representations: no retry for this queue" in text
    assert rows(memory, "representations_queue") == [(9, "failed", 3, None)]


def test_retry_skips_a_queue_whose_table_is_missing(memory):
    with closing(sqlite3.connect(memory / "memory.db")) as db:
        db.execute("DROP TABLE embedding_pending")
        db.commit()
    _, text = run(["retry", "embedding"], memory)
    assert "embedding: queue table not present" in text


def test_a_missing_database_is_an_error(tmp_path, capsys):
    assert run(["status"], tmp_path)[0] == 1
    assert "No memory.db" in capsys.readouterr().err


def test_the_queue_name_is_validated(memory):
    with pytest.raises(SystemExit):
        run(["status", "nonsense"], memory)


def test_extract_queue_files_are_part_of_status(memory):
    directory = memory / "extract-queue"
    directory.mkdir()
    (directory / "pending-tool-obs-a.json").write_text("{}", encoding="utf-8")
    (directory / "unrelated.json").write_text("{}", encoding="utf-8")
    report = next(r for r in queues.collect(memory, datetime.now(UTC)) if r.name == "hook_extract_queue")
    assert report.counts == {"pending": 1}
    assert "hook extract-queue files: pending=1" in run(["status"], memory)[1]
