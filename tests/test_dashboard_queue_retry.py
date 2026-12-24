"""Dashboard queue panel: failed-row breakdown and the Retry failed action."""

from __future__ import annotations

import http.client
import json
import socket
import sqlite3
import sys
import threading
from http.server import HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import dashboard
import dashboard_v6

QUEUES = ("triple_extraction_queue", "deep_enrichment_queue")


def _schema(db: sqlite3.Connection) -> None:
    db.executescript(
        "CREATE TABLE IF NOT EXISTS knowledge (id INTEGER PRIMARY KEY AUTOINCREMENT, content TEXT,"
        " status TEXT DEFAULT 'active', created_at TEXT);"
    )
    for name in ("003_triple_extraction_queue", "004_deep_enrichment", "005_representations_queue"):
        db.executescript((ROOT / "migrations" / f"{name}.sql").read_text(encoding="utf-8"))


def _add(db, table, kid, status, attempts=0, error=None):
    db.execute(
        f"INSERT INTO {table} (knowledge_id, status, attempts, last_error, created_at) "
        "VALUES (?, ?, ?, ?, '2026-01-01T00:00:00Z')",
        (kid, status, attempts, error),
    )


def _seed(db: sqlite3.Connection) -> None:
    """Per queue: kid1 failed+done (re-run), kid2 failed only, kid3 failed+pending, kid4 failed only."""
    for table in QUEUES:
        _add(db, table, 1, "failed", 3, "could not parse JSON from LLM response (truncated=True)")
        _add(db, table, 1, "done")
        _add(db, table, 2, "failed", 3, "boom")
        _add(db, table, 3, "failed", 3, "old")
        _add(db, table, 3, "pending")
        _add(db, table, 4, "failed", 3, "other")
    db.commit()


@pytest.fixture
def mem_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    _schema(db)
    _seed(db)
    yield db
    db.close()


def _status_rows(db, table):
    return {(r["knowledge_id"], r["status"]): dict(r) for r in db.execute(f"SELECT * FROM {table}")}


def test_api_reports_reruns_and_rows_without_data(mem_db):
    out = dashboard_v6.api_v6_queues(mem_db)
    for table in QUEUES:
        assert out[table]["failed"] == 4
        assert out[table]["failed_reruns"] == 1
        assert out[table]["failed_no_data"] == 3
    assert "failed_reruns" not in out["representations_queue"]


@pytest.mark.parametrize("table", QUEUES)
def test_retry_failed_requeues_and_resolves_the_unique_collision(mem_db, table):
    from deep_enrichment_queue import DeepEnrichmentQueue
    from triple_extraction_queue import TripleExtractionQueue

    queue = (TripleExtractionQueue if table == QUEUES[0] else DeepEnrichmentQueue)(mem_db)
    mem_db.execute(f"UPDATE {table} SET next_attempt_at = '2999-01-01T00:00:00Z', deferrals = 7 WHERE status = 'failed'")
    mem_db.commit()

    assert queue.retry_failed() == 3
    rows = _status_rows(mem_db, table)
    assert not [k for k in rows if k[1] == "failed"]
    for kid in (1, 2, 4):
        row = rows[(kid, "pending")]
        assert row["attempts"] == 0 and row["deferrals"] == 0 and row["next_attempt_at"] is None
    assert rows[(1, "pending")]["last_error"].startswith("could not parse JSON")
    assert rows[(2, "pending")]["last_error"] == "boom"
    # kid 3 already had a pending row: the failed one is dropped, the pending one untouched.
    assert rows[(3, "pending")]["last_error"] is None
    assert (1, "done") in rows
    assert queue.retry_failed() == 0


def test_retried_rows_are_claimable(mem_db):
    from triple_extraction_queue import TripleExtractionQueue

    queue = TripleExtractionQueue(mem_db)
    queue.retry_failed()
    assert queue.claim_next() is not None


def test_retry_rejects_other_tables(mem_db):
    with pytest.raises(ValueError):
        dashboard_v6.api_v6_queue_retry(mem_db, "representations_queue")
    with pytest.raises(ValueError):
        dashboard_v6.api_v6_queue_retry(mem_db, "knowledge; DROP TABLE knowledge")


# ── HTTP ──────────────────────────────────────────────


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def served(tmp_path, monkeypatch):
    path = tmp_path / "memory.db"
    db = sqlite3.connect(path)
    _schema(db)
    _seed(db)
    db.commit()
    db.close()
    monkeypatch.setattr(dashboard, "DB_PATH", path)

    class _ThreadedHTTP(HTTPServer):
        daemon_threads = True

    httpd = _ThreadedHTTP(("127.0.0.1", _free_port()), dashboard.DashboardHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1], path
    httpd.shutdown()
    httpd.server_close()


def call(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        payload = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        conn.request(method, path, body=payload, headers={"Host": f"127.0.0.1:{port}", **(headers or {})})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def page_headers(port):
    return {"Origin": f"http://127.0.0.1:{port}", "X-TAM-CSRF": dashboard.CSRF_TOKEN,
            "Content-Type": "application/json"}


def _failed(path, table):
    db = sqlite3.connect(path)
    try:
        return db.execute(f"SELECT COUNT(*) FROM {table} WHERE status = 'failed'").fetchone()[0]
    finally:
        db.close()


def test_queues_endpoint_serves_the_breakdown(served):
    port, _ = served
    status, body = call(port, "GET", "/api/v6/queues")
    assert status == 200
    assert json.loads(body)["triple_extraction_queue"]["failed_reruns"] == 1


def test_main_page_carries_the_csrf_token_for_the_panel(served):
    port, _ = served
    status, body = call(port, "GET", "/")
    assert status == 200
    assert f'name="tam-csrf" content="{dashboard.CSRF_TOKEN}"'.encode() in body
    assert b"__CSRF__" not in body


def test_retry_route_requeues_from_the_page(served):
    port, path = served
    status, body = call(port, "POST", "/api/v6/queues/retry", {"queue": "triple_extraction_queue"}, page_headers(port))
    assert status == 200, body
    assert json.loads(body) == {"queue": "triple_extraction_queue", "requeued": 3}
    assert _failed(path, "triple_extraction_queue") == 0
    assert _failed(path, "deep_enrichment_queue") == 4


@pytest.mark.parametrize(("drop", "override", "status"), [
    ("Origin", {}, 403),
    ("X-TAM-CSRF", {}, 403),
    (None, {"X-TAM-CSRF": "stale"}, 403),
    (None, {"Origin": "http://evil.example"}, 403),
    (None, {"Content-Type": "text/plain"}, 415),
])
def test_retry_route_refuses_writes_from_anywhere_but_the_page(served, drop, override, status):
    port, path = served
    headers = {**page_headers(port), **override}
    headers.pop(drop, None)
    got, _ = call(port, "POST", "/api/v6/queues/retry", {"queue": "triple_extraction_queue"}, headers)
    assert got == status
    assert _failed(path, "triple_extraction_queue") == 4


@pytest.mark.parametrize("body", [{"queue": "representations_queue"}, {"queue": 5}, {}, [], {"queue": "x; DROP"}])
def test_retry_route_rejects_unknown_queues(served, body):
    port, path = served
    status, _ = call(port, "POST", "/api/v6/queues/retry", body, page_headers(port))
    assert status == 400
    assert _failed(path, "triple_extraction_queue") == 4


def test_retry_route_rejects_broken_json(served):
    port, _ = served
    assert call(port, "POST", "/api/v6/queues/retry", b"{broken", page_headers(port))[0] == 400


def test_retry_route_is_refused_without_the_access_token(served, monkeypatch):
    port, path = served
    monkeypatch.setattr(dashboard, "ACCESS_TOKEN", "secret-token")
    status, _ = call(port, "POST", "/api/v6/queues/retry", {"queue": "triple_extraction_queue"}, page_headers(port))
    assert status == 401
    assert _failed(path, "triple_extraction_queue") == 4
