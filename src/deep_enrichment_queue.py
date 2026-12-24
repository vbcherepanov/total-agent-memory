"""Async deep enrichment queue.

Mirrors `triple_extraction_queue` but drives `deep_enricher.deep_enrich()`
(entities / intent / topics via LLM). Results are persisted into
`knowledge_enrichment` for metadata filtering at retrieval time.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any, Callable

from queue_drain import drain
from queue_retry import (
    claim_is_current,
    defer_row,
    ensure_queue_columns,
    failed_breakdown,
    next_attempt_iso,
    now_iso,
    reclaim_stale_processing,
    retry_failed_rows,
)

LOG = lambda msg: sys.stderr.write(f"[deep-enr-queue] {msg}\n")

STALE_PROCESSING_MINUTES = 30


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Enricher signature: (content_text, base_metadata) -> {"entities","intent","topics"}
EnricherFn = Callable[[str, dict[str, Any] | None], dict[str, Any]]


class DeepEnrichmentQueue:
    """Durable FIFO queue for LLM-driven metadata enrichment."""

    def __init__(self, db: sqlite3.Connection, max_attempts: int = 3) -> None:
        self.db = db
        self.max_attempts = max(1, max_attempts)
        # Ids claimed by a drain of this instance that has not settled them yet.
        self._in_flight: set[int] = set()
        ensure_queue_columns(db, "deep_enrichment_queue")

    def enqueue(self, knowledge_id: int) -> bool:
        existing = self.db.execute(
            "SELECT id FROM deep_enrichment_queue "
            "WHERE knowledge_id = ? AND status = 'pending' LIMIT 1",
            (knowledge_id,),
        ).fetchone()
        if existing:
            return False
        self.db.execute(
            "INSERT INTO deep_enrichment_queue (knowledge_id, status, created_at) "
            "VALUES (?, 'pending', ?)",
            (knowledge_id, _now()),
        )
        self.db.commit()
        return True

    def reclaim_stale(self, stale_minutes: int = STALE_PROCESSING_MINUTES) -> int:
        """Return rows left in 'processing' by a killed drain to 'pending'."""
        return reclaim_stale_processing(
            self.db, "deep_enrichment_queue", self.max_attempts, stale_minutes, self._in_flight
        )

    def claim_next(self, *, reclaim: bool = True) -> dict | None:
        """Mark the oldest due pending row as processing; `reclaim=False` skips the stale-row sweep."""
        if reclaim:
            self.reclaim_stale()
        row = self.db.execute(
            "SELECT id, knowledge_id, attempts FROM deep_enrichment_queue "
            "WHERE status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
            "ORDER BY id ASC LIMIT 1",
            (now_iso(),),
        ).fetchone()
        if row is None:
            return None
        claimed_at = _now()
        self.db.execute(
            "UPDATE deep_enrichment_queue SET status='processing', claimed_at=? WHERE id=?",
            (claimed_at, row["id"]),
        )
        self.db.commit()
        return {
            "id": row["id"],
            "knowledge_id": row["knowledge_id"],
            "attempts": row["attempts"],
            "status": "processing",
            "claimed_at": claimed_at,
        }

    def mark_done(self, item_id: int) -> None:
        row = self.db.execute(
            "SELECT knowledge_id FROM deep_enrichment_queue WHERE id=?", (item_id,)
        ).fetchone()
        if row is not None:
            self.db.execute(
                "DELETE FROM deep_enrichment_queue "
                "WHERE knowledge_id = ? AND status = 'done' AND id != ?",
                (row["knowledge_id"], item_id),
            )
        self.db.execute(
            "UPDATE deep_enrichment_queue SET status='done', processed_at=? WHERE id=?",
            (_now(), item_id),
        )
        self.db.commit()

    def retry_failed(self) -> int:
        """Re-queue every failed row (fresh attempts, last_error kept); returns the count."""
        return retry_failed_rows(self.db, "deep_enrichment_queue")

    def failed_breakdown(self) -> dict[str, int]:
        """Failed rows split into re-runs (data already exists) and rows without data."""
        return failed_breakdown(self.db, "deep_enrichment_queue")

    def defer(self, item_id: int, error: str) -> str:
        """Park an item whose LLM was unreachable; it is retried later without losing an attempt."""
        return defer_row(self.db, "deep_enrichment_queue", item_id, error, self.max_attempts)

    def mark_failed(self, item_id: int, error: str) -> None:
        row = self.db.execute(
            "SELECT attempts, knowledge_id FROM deep_enrichment_queue WHERE id=?",
            (item_id,),
        ).fetchone()
        if row is None:
            return
        next_attempts = (row["attempts"] or 0) + 1
        new_status = "failed" if next_attempts >= self.max_attempts else "pending"
        self.db.execute(
            "DELETE FROM deep_enrichment_queue "
            "WHERE knowledge_id = ? AND status = ? AND id != ?",
            (row["knowledge_id"], new_status, item_id),
        )
        due = next_attempt_iso(next_attempts) if new_status == "pending" else None
        self.db.execute(
            "UPDATE deep_enrichment_queue "
            "SET status=?, attempts=?, last_error=?, processed_at=?, next_attempt_at=? WHERE id=?",
            (new_status, next_attempts, (error or "")[:500], _now(), due, item_id),
        )
        self.db.commit()

    # ──────────────────────────────────────────────
    # Worker
    # ──────────────────────────────────────────────

    def process_pending(
        self, enricher: EnricherFn, limit: int = 10, *, concurrency: int = 1
    ) -> dict[str, int]:
        """Drain up to `limit` pending items; `enricher` must not use the SQLite connection.

        Up to `concurrency` enricher calls run on worker threads; results are
        stored on the calling thread.
        """
        stats = {"processed": 0, "failed": 0, "skipped": 0, "deferred": 0, "lost_claims": 0}
        self.reclaim_stale()

        def claim() -> dict | None:
            while True:
                item = self.claim_next(reclaim=False)
                if item is None:
                    return None
                row = self.db.execute(
                    "SELECT content FROM knowledge WHERE id=?", (item["knowledge_id"],)
                ).fetchone()
                if row is None:
                    self.mark_done(item["id"])
                    stats["skipped"] += 1
                    continue
                item["content"] = row["content"] or ""
                self._in_flight.add(item["id"])
                return item

        def compute(item: dict) -> dict[str, Any]:
            return enricher(item["content"], None) or {}

        def settle(item: dict, result: dict[str, Any] | None, error: Exception | None) -> bool:
            kid = item["knowledge_id"]
            self._in_flight.discard(item["id"])
            if not claim_is_current(self.db, "deep_enrichment_queue", item["id"], item.get("claimed_at")):
                LOG(f"claim lost for knowledge_id={kid}: row was reclaimed, result dropped")
                stats["lost_claims"] += 1
                return True
            if error is None and result is not None and result.get("degraded"):
                # The LLM failed: storing the empty defaults as "done" would
                # make the loss permanent. Park the item and stop draining,
                # the provider is down for the rest of the batch too.
                self.defer(item["id"], str(result.get("degraded_reason") or "LLM unavailable"))
                stats["deferred"] += 1
                return False
            if error is None:
                try:
                    self._store(kid, result or {})
                except Exception as store_error:  # noqa: BLE001 — retried like an enrich failure
                    error = store_error
            if error is not None:
                LOG(f"enrich failed for knowledge_id={kid}: {error}")
                self.mark_failed(item["id"], str(error))
                stats["failed"] += 1
                return True
            self.mark_done(item["id"])
            stats["processed"] += 1
            return True

        try:
            drain(claim, compute, settle, limit, concurrency)
        finally:
            self._in_flight.clear()
        return stats

    def _store(self, knowledge_id: int, enrichment: dict) -> None:
        entities = json.dumps(enrichment.get("entities") or [])
        intent = str(enrichment.get("intent") or "unknown")
        topics = json.dumps(enrichment.get("topics") or [])
        self.db.execute(
            """INSERT INTO knowledge_enrichment
                 (knowledge_id, entities, intent, topics, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(knowledge_id) DO UPDATE SET
                 entities   = excluded.entities,
                 intent     = excluded.intent,
                 topics     = excluded.topics,
                 updated_at = excluded.updated_at""",
            (knowledge_id, entities, intent, topics, _now()),
        )
        self.db.commit()

    # ──────────────────────────────────────────────
    # Observability
    # ──────────────────────────────────────────────

    def stats(self) -> dict[str, int]:
        rows = self.db.execute(
            "SELECT status, COUNT(*) AS c FROM deep_enrichment_queue GROUP BY status"
        ).fetchall()
        out = {"pending": 0, "processing": 0, "done": 0, "failed": 0}
        for r in rows:
            out[r["status"]] = r["c"]
        return out
