"""queue_drain.drain and the queue classes that use it (serial and concurrent)."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest

from llm_provider import ProviderUnavailable
from queue_drain import drain

ROOT = Path(__file__).parent.parent


def _source(n: int):
    items = iter(range(n))
    return lambda: next(items, None)


# ── drain ─────────────────────────────────────────────


def test_serial_drain_processes_in_order_and_respects_limit():
    settled: list[tuple[int, int | None]] = []

    def settle(item, result, error):
        settled.append((item, result))
        return True

    assert drain(_source(10), lambda i: i * 2, settle, limit=3) == 3
    assert settled == [(0, 0), (1, 2), (2, 4)]


def test_serial_drain_stops_when_settle_returns_false():
    seen = []

    def settle(item, result, error):
        seen.append(item)
        return item < 1

    assert drain(_source(10), lambda i: i, settle, limit=10) == 2
    assert seen == [0, 1]


def test_concurrent_drain_limit_and_caller_thread_settle():
    caller = threading.get_ident()
    compute_threads: set[int] = set()
    settle_threads: set[int] = set()
    in_flight = 0
    peak = 0
    guard = threading.Lock()

    def compute(item):
        nonlocal in_flight, peak
        with guard:
            in_flight += 1
            peak = max(peak, in_flight)
        compute_threads.add(threading.get_ident())
        time.sleep(0.02)
        with guard:
            in_flight -= 1
        return item

    def settle(item, result, error):
        settle_threads.add(threading.get_ident())
        return True

    assert drain(_source(20), compute, settle, limit=8, concurrency=3) == 8
    assert 1 < peak <= 3
    assert settle_threads == {caller}
    assert caller not in compute_threads


def test_concurrent_drain_settles_in_flight_items_after_a_stop():
    settled: list[int] = []
    release = threading.Event()

    def compute(item):
        if item != 0:
            release.wait(2)
        return item

    def settle(item, result, error):
        settled.append(item)
        release.set()
        return item != 0

    claimed = drain(_source(10), compute, settle, limit=10, concurrency=3)
    assert claimed == 3
    assert sorted(settled) == [0, 1, 2]


def test_compute_exception_is_delivered_to_settle():
    errors = []

    def compute(item):
        raise RuntimeError(f"boom {item}")

    def settle(item, result, error):
        errors.append((item, result, str(error)))
        return True

    for workers in (1, 2):
        errors.clear()
        assert drain(_source(2), compute, settle, limit=5, concurrency=workers) == 2
        assert sorted(errors) == [(0, None, "boom 0"), (1, None, "boom 1")]


# ── queues ────────────────────────────────────────────


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript((ROOT / "migrations" / "001_v5_schema.sql").read_text(encoding="utf-8"))
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS knowledge (id INTEGER PRIMARY KEY AUTOINCREMENT, content TEXT,"
        " status TEXT DEFAULT 'active', created_at TEXT);"
    )
    for name in ("003_triple_extraction_queue", "004_deep_enrichment"):
        conn.executescript((ROOT / "migrations" / f"{name}.sql").read_text(encoding="utf-8"))
    yield conn
    conn.close()


def _knowledge(db, content="text") -> int:
    kid = db.execute(
        "INSERT INTO knowledge (content, created_at) VALUES (?, '2026-01-01T00:00:00Z')", (content,)
    ).lastrowid
    db.commit()
    return kid


def _row(db, table, kid):
    return db.execute(f"SELECT * FROM {table} WHERE knowledge_id = ?", (kid,)).fetchone()


def _triple(db):
    from triple_extraction_queue import TripleExtractionQueue
    return TripleExtractionQueue(db)


def _deep(db):
    from deep_enrichment_queue import DeepEnrichmentQueue
    return DeepEnrichmentQueue(db)


def test_triple_provider_unavailable_defers_without_losing_an_attempt_and_stops(db):
    q = _triple(db)
    kids = [_knowledge(db) for _ in range(3)]
    for kid in kids:
        q.enqueue(kid)

    def extractor(kid, content):
        raise ProviderUnavailable("down")

    stats = q.process_pending(extractor, limit=10, linker=lambda k, r: None)
    assert stats == {"processed": 0, "failed": 0, "skipped": 0, "deferred": 1, "lost_claims": 0}
    first = _row(db, "triple_extraction_queue", kids[0])
    assert (first["status"], first["attempts"], first["deferrals"]) == ("pending", 0, 1)
    assert first["next_attempt_at"] is not None
    # The drain stopped: the others were never claimed.
    assert _row(db, "triple_extraction_queue", kids[1])["status"] == "pending"


def test_triple_parse_error_marks_failed_and_continues(db):
    q = _triple(db)
    bad, good = _knowledge(db), _knowledge(db)
    q.enqueue(bad)
    q.enqueue(good)
    linked = []

    def extractor(kid, content):
        if kid == bad:
            raise ValueError("could not parse JSON from LLM response")
        return {"concepts": []}

    stats = q.process_pending(extractor, limit=10, linker=lambda k, r: linked.append(k))
    assert stats["failed"] == 1 and stats["processed"] == 1
    row = _row(db, "triple_extraction_queue", bad)
    assert row["attempts"] == 1 and "could not parse JSON" in row["last_error"]
    assert linked == [good]


def test_triple_linker_error_marks_failed(db):
    q = _triple(db)
    kid = _knowledge(db)
    q.enqueue(kid)

    def linker(k, result):
        raise sqlite3.OperationalError("disk full")

    stats = q.process_pending(lambda k, c: {"concepts": []}, limit=5, linker=linker)
    assert stats["failed"] == 1 and stats["processed"] == 0
    assert "disk full" in _row(db, "triple_extraction_queue", kid)["last_error"]


def test_triple_missing_knowledge_is_skipped(db):
    q = _triple(db)
    kid = _knowledge(db)
    q.enqueue(kid)
    db.execute("DELETE FROM knowledge WHERE id = ?", (kid,))
    db.commit()
    called = []
    stats = q.process_pending(lambda k, c: called.append(k) or {}, limit=5, linker=lambda k, r: None)
    assert stats["skipped"] == 1 and called == []
    assert _row(db, "triple_extraction_queue", kid)["status"] == "done"


def test_triple_concurrent_drain_links_every_item_on_the_caller_thread(db):
    q = _triple(db)
    kids = [_knowledge(db, f"c{n}") for n in range(6)]
    for kid in kids:
        q.enqueue(kid)
    caller = threading.get_ident()
    link_threads = set()

    def linker(kid, result):
        link_threads.add(threading.get_ident())

    stats = q.process_pending(lambda k, c: {"concepts": []}, limit=10, linker=linker, concurrency=4)
    assert stats["processed"] == 6
    assert link_threads == {caller}


def test_triple_without_linker_stays_serial(db):
    q = _triple(db)
    for _ in range(3):
        q.enqueue(_knowledge(db))
    threads = set()
    q.process_pending(lambda k, c: threads.add(threading.get_ident()) or {}, limit=5, concurrency=4)
    assert threads == {threading.get_ident()}


def test_deep_degraded_result_defers_and_stops(db):
    q = _deep(db)
    kids = [_knowledge(db) for _ in range(2)]
    for kid in kids:
        q.enqueue(kid)
    stats = q.process_pending(lambda c, m: {"degraded": True, "degraded_reason": "LLM unavailable"}, limit=5)
    assert stats == {"processed": 0, "failed": 0, "skipped": 0, "deferred": 1, "lost_claims": 0}
    row = _row(db, "deep_enrichment_queue", kids[0])
    assert (row["status"], row["attempts"], row["deferrals"]) == ("pending", 0, 1)
    assert _row(db, "deep_enrichment_queue", kids[1])["status"] == "pending"


def test_deep_enricher_error_marks_failed(db):
    q = _deep(db)
    kid = _knowledge(db)
    q.enqueue(kid)

    def enricher(content, meta):
        raise ValueError("bad json")

    stats = q.process_pending(enricher, limit=5, concurrency=2)
    assert stats["failed"] == 1
    row = _row(db, "deep_enrichment_queue", kid)
    assert row["attempts"] == 1 and row["last_error"] == "bad json"


def test_deep_store_error_marks_failed(db, monkeypatch):
    q = _deep(db)
    kid = _knowledge(db)
    q.enqueue(kid)

    def broken_store(knowledge_id, enrichment):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(q, "_store", broken_store)
    stats = q.process_pending(lambda c, m: {"entities": []}, limit=5)
    assert stats["failed"] == 1 and stats["processed"] == 0


def test_deep_missing_knowledge_is_skipped(db):
    q = _deep(db)
    kid = _knowledge(db)
    q.enqueue(kid)
    db.execute("DELETE FROM knowledge WHERE id = ?", (kid,))
    db.commit()
    stats = q.process_pending(lambda c, m: {}, limit=5)
    assert stats["skipped"] == 1


def test_deep_concurrent_drain_processes_all(db):
    q = _deep(db)
    for n in range(5):
        q.enqueue(_knowledge(db, f"c{n}"))
    assert q.process_pending(lambda c, m: {"entities": []}, limit=10, concurrency=3)["processed"] == 5


# ── config ────────────────────────────────────────────


@pytest.mark.parametrize(("raw", "expected"), [
    (None, 1), ("1", 1), ("4", 4), ("0", 1), ("-3", 1), ("32", 32), ("999", 32), ("lots", 1),
])
def test_queue_concurrency_is_clamped(monkeypatch, raw, expected):
    import config

    if raw is None:
        monkeypatch.delenv("MEMORY_QUEUE_CONCURRENCY", raising=False)
    else:
        monkeypatch.setenv("MEMORY_QUEUE_CONCURRENCY", raw)
    assert config.get_queue_concurrency() == expected


# ── reclaim and claim ownership ───────────────────────

SLOW_COMPUTE_SEC = 1.6  # longer than a claimed_at tick (one second), so a zero-minute window sees it as stale


def _zero_window(monkeypatch, module):
    """Shorten the reclaim window to zero minutes: every row claimed in an earlier second is stale."""
    original = module.reclaim_stale_processing

    def shortened(db, table, max_attempts, stale_minutes=30, exclude_ids=()):
        return original(db, table, max_attempts, 0, exclude_ids)

    monkeypatch.setattr(module, "reclaim_stale_processing", shortened)


def test_triple_concurrent_drain_never_reclaims_its_own_in_flight_rows(db, monkeypatch):
    import triple_extraction_queue as module

    _zero_window(monkeypatch, module)
    q = _triple(db)
    kids = [_knowledge(db, f"c{n}") for n in range(8)]
    for kid in kids:
        q.enqueue(kid)
    calls: list[int] = []
    linked: list[int] = []
    guard = threading.Lock()

    def slow_extract(kid, content):
        with guard:
            calls.append(kid)
        time.sleep(SLOW_COMPUTE_SEC)
        return {"concepts": []}

    stats = q.process_pending(slow_extract, limit=20, linker=lambda k, r: linked.append(k), concurrency=4)
    assert sorted(calls) == sorted(kids)
    assert sorted(linked) == sorted(kids)
    assert stats["processed"] == 8 and stats["lost_claims"] == 0
    assert all(_row(db, "triple_extraction_queue", kid)["attempts"] == 0 for kid in kids)


def test_deep_concurrent_drain_never_reclaims_its_own_in_flight_rows(db, monkeypatch):
    import deep_enrichment_queue as module

    _zero_window(monkeypatch, module)
    q = _deep(db)
    kids = [_knowledge(db, f"c{n}") for n in range(8)]
    for kid in kids:
        q.enqueue(kid)
    calls: list[str] = []
    guard = threading.Lock()

    def slow_enrich(content, model):
        with guard:
            calls.append(content)
        time.sleep(SLOW_COMPUTE_SEC)
        return {}

    stats = q.process_pending(slow_enrich, limit=20, concurrency=4)
    assert sorted(calls) == sorted(f"c{n}" for n in range(8))
    assert stats["processed"] == 8 and stats["lost_claims"] == 0


def test_foreign_stale_rows_are_still_reclaimed_by_a_drain(db):
    q = _triple(db)
    kid = _knowledge(db)
    q.enqueue(kid)
    db.execute("UPDATE triple_extraction_queue SET status='processing', claimed_at='2020-01-01T00:00:00Z'")
    db.commit()
    linked: list[int] = []
    stats = q.process_pending(lambda k, c: {}, limit=5, linker=lambda k, r: linked.append(k))
    assert linked == [kid] and stats["processed"] == 1


def test_reclaim_skips_the_excluded_ids(db):
    q = _triple(db)
    kids = [_knowledge(db) for _ in range(2)]
    for kid in kids:
        q.enqueue(kid)
    db.execute("UPDATE triple_extraction_queue SET status='processing', claimed_at='2020-01-01T00:00:00Z'")
    db.commit()
    mine = _row(db, "triple_extraction_queue", kids[0])["id"]
    q._in_flight.add(mine)
    assert q.reclaim_stale() == 1
    assert _row(db, "triple_extraction_queue", kids[0])["status"] == "processing"
    assert _row(db, "triple_extraction_queue", kids[1])["status"] == "pending"


def test_triple_settle_after_a_lost_claim_writes_nothing(db):
    q = _triple(db)
    kid = _knowledge(db)
    q.enqueue(kid)
    linked: list[int] = []

    def extractor(k, content):
        # Another process reclaimed the row while this one was busy.
        db.execute("UPDATE triple_extraction_queue SET status='pending', claimed_at=NULL")
        db.commit()
        return {"concepts": []}

    stats = q.process_pending(extractor, limit=1, linker=lambda k, r: linked.append(k))
    assert linked == []
    assert stats["lost_claims"] == 1 and stats["processed"] == 0
    assert _row(db, "triple_extraction_queue", kid)["status"] == "pending"


def test_deep_settle_after_a_lost_claim_writes_nothing(db):
    q = _deep(db)
    kid = _knowledge(db)
    q.enqueue(kid)

    def enricher(content, model):
        db.execute("UPDATE deep_enrichment_queue SET status='pending', claimed_at=NULL")
        db.commit()
        return {"intent": "x"}

    stats = q.process_pending(enricher, limit=1)
    assert stats["lost_claims"] == 1 and stats["processed"] == 0
    assert _row(db, "deep_enrichment_queue", kid)["status"] == "pending"
    assert db.execute("SELECT COUNT(*) FROM knowledge_enrichment").fetchone()[0] == 0
