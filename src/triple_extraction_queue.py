"""Async triple extraction queue.

`memory_save` enqueues `knowledge_id` here (<1ms). A background worker pulls
pending items and runs `ConceptExtractor.extract_and_link(deep=True)` which
calls Ollama and persists (subject, predicate, object) triples into
`graph_edges`. Separates the hot save path from the slow LLM extraction.
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any, Callable

from llm_provider import ProviderUnavailable
from queue_drain import drain
from queue_retry import (
    defer_row,
    ensure_queue_columns,
    failed_breakdown,
    next_attempt_iso,
    now_iso,
    STALE_PROCESSING_MINUTES,
    claim_is_current,
    reclaim_stale_processing,
    retry_failed_rows,
)

LOG = lambda msg: sys.stderr.write(f"[triple-queue] {msg}\n")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Extractor callable signature: (knowledge_id, content) -> extraction_result_dict
# Implementations typically wrap ConceptExtractor.extract_and_link(deep=True).
ExtractorFn = Callable[[int, str], dict[str, Any]]

# Linker callable signature: (knowledge_id, extraction_result_dict) -> None.
# Persists what a pure extractor returned (ConceptExtractor.link).
LinkerFn = Callable[[int, dict[str, Any]], Any]


class TripleExtractionQueue:
    """Durable FIFO queue for deep (LLM) triple extraction."""

    def __init__(
        self,
        db: sqlite3.Connection,
        max_attempts: int = 3,
    ) -> None:
        self.db = db
        self.max_attempts = max(1, max_attempts)
        # Ids claimed by a drain of this instance that has not settled them yet.
        self._in_flight: set[int] = set()
        ensure_queue_columns(db, "triple_extraction_queue")

    # ──────────────────────────────────────────────
    # Enqueue
    # ──────────────────────────────────────────────

    def enqueue(self, knowledge_id: int) -> bool:
        """Add `knowledge_id` to the pending queue.

        Idempotent: if a pending row already exists for this knowledge_id, no
        new row is created. A done/failed row does NOT block a new enqueue
        (e.g. content update should retrigger extraction).

        Returns True if a new row was inserted, False if skipped.
        """
        existing = self.db.execute(
            "SELECT id FROM triple_extraction_queue "
            "WHERE knowledge_id = ? AND status = 'pending' LIMIT 1",
            (knowledge_id,),
        ).fetchone()
        if existing:
            return False
        self.db.execute(
            "INSERT INTO triple_extraction_queue (knowledge_id, status, created_at) "
            "VALUES (?, 'pending', ?)",
            (knowledge_id, _now()),
        )
        self.db.commit()
        return True

    # ──────────────────────────────────────────────
    # Claim / finalize
    # ──────────────────────────────────────────────

    def reclaim_stale(self, stale_minutes: int = STALE_PROCESSING_MINUTES) -> int:
        """Reset rows stuck in 'processing' (killed worker) to 'pending'; fail them past max_attempts.

        Rows this process is still working on (`_in_flight`) are left alone.
        """
        return reclaim_stale_processing(
            self.db, "triple_extraction_queue", self.max_attempts, stale_minutes, self._in_flight
        )

    def retry_failed(self) -> int:
        """Re-queue every failed row (fresh attempts, last_error kept); returns the count."""
        return retry_failed_rows(self.db, "triple_extraction_queue")

    def failed_breakdown(self) -> dict[str, int]:
        """Failed rows split into re-runs (data already exists) and rows without data."""
        return failed_breakdown(self.db, "triple_extraction_queue")

    def defer(self, item_id: int, error: str) -> str:
        """Park an item whose LLM was unreachable; retried later without losing an attempt."""
        return defer_row(self.db, "triple_extraction_queue", item_id, error, self.max_attempts)

    def claim_next(self, *, reclaim: bool = True) -> dict | None:
        """Atomically mark the oldest pending row as processing and return it.

        Returns dict with id, knowledge_id, attempts, claimed_at. None if no pending work.
        `reclaim=False` skips the stale-row sweep (a drain sweeps once, up front).
        """
        if reclaim:
            # Unblock queue if previous worker crashed mid-flight.
            self.reclaim_stale()
        # SQLite lacks native SKIP LOCKED, but this process is single-threaded
        # per queue instance; reflection.agent runs sequentially.
        row = self.db.execute(
            "SELECT id, knowledge_id, attempts FROM triple_extraction_queue "
            "WHERE status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
            "ORDER BY id ASC LIMIT 1",
            (now_iso(),),
        ).fetchone()
        if row is None:
            return None
        claimed_at = _now()
        self.db.execute(
            "UPDATE triple_extraction_queue "
            "SET status = 'processing', claimed_at = ? WHERE id = ?",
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
        # Remove any stale 'done' row for the same knowledge_id to avoid
        # UNIQUE(knowledge_id, status) conflict when backfill re-enqueues.
        row = self.db.execute(
            "SELECT knowledge_id FROM triple_extraction_queue WHERE id=?",
            (item_id,),
        ).fetchone()
        if row is not None:
            self.db.execute(
                "DELETE FROM triple_extraction_queue "
                "WHERE knowledge_id = ? AND status = 'done' AND id != ?",
                (row["knowledge_id"], item_id),
            )
        self.db.execute(
            "UPDATE triple_extraction_queue "
            "SET status = 'done', processed_at = ? WHERE id = ?",
            (_now(), item_id),
        )
        self.db.commit()

    def mark_failed(self, item_id: int, error: str) -> None:
        """Bump attempts. If we've hit max_attempts, mark failed; otherwise
        requeue as pending so another worker picks it up."""
        row = self.db.execute(
            "SELECT attempts, knowledge_id FROM triple_extraction_queue WHERE id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            return
        next_attempts = (row["attempts"] or 0) + 1
        new_status = "failed" if next_attempts >= self.max_attempts else "pending"
        # Remove any stale row with the same (knowledge_id, target_status) to
        # avoid UNIQUE conflict when re-enqueued content cycles through states.
        self.db.execute(
            "DELETE FROM triple_extraction_queue "
            "WHERE knowledge_id = ? AND status = ? AND id != ?",
            (row["knowledge_id"], new_status, item_id),
        )
        due = next_attempt_iso(next_attempts) if new_status == "pending" else None
        self.db.execute(
            "UPDATE triple_extraction_queue "
            "SET status = ?, attempts = ?, last_error = ?, processed_at = ?, next_attempt_at = ? "
            "WHERE id = ?",
            (new_status, next_attempts, (error or "")[:500], _now(), due, item_id),
        )
        self.db.commit()

    # ──────────────────────────────────────────────
    # Worker loop
    # ──────────────────────────────────────────────

    def process_pending(
        self,
        extractor: ExtractorFn,
        limit: int = 10,
        *,
        linker: LinkerFn | None = None,
        concurrency: int = 1,
    ) -> dict[str, int]:
        """Drain up to `limit` pending items. Returns stats {processed, failed, skipped, deferred}.

        Without `linker`, `extractor(kid, content)` does the whole job and may
        use the SQLite connection, so items run one at a time.

        With `linker`, `extractor` must be pure (LLM only): up to `concurrency`
        calls run on worker threads and `linker(kid, result)` persists each
        result on the calling thread. An extractor that raises
        ProviderUnavailable parks the item and stops the drain; the row is
        retried later without losing an attempt.
        """
        stats = {"processed": 0, "failed": 0, "skipped": 0, "deferred": 0, "lost_claims": 0}
        self.reclaim_stale()

        def claim() -> dict | None:
            while True:
                item = self.claim_next(reclaim=False)
                if item is None:
                    return None
                row = self.db.execute(
                    "SELECT content FROM knowledge WHERE id = ?", (item["knowledge_id"],)
                ).fetchone()
                if row is None:
                    # Knowledge gone — drop silently
                    self.mark_done(item["id"])
                    stats["skipped"] += 1
                    continue
                item["content"] = row["content"] or ""
                self._in_flight.add(item["id"])
                return item

        def compute(item: dict) -> dict[str, Any]:
            return extractor(item["knowledge_id"], item["content"])

        def settle(item: dict, result: dict[str, Any] | None, error: Exception | None) -> bool:
            kid = item["knowledge_id"]
            self._in_flight.discard(item["id"])
            if not claim_is_current(self.db, "triple_extraction_queue", item["id"], item.get("claimed_at")):
                LOG(f"claim lost for knowledge_id={kid}: row was reclaimed, result dropped")
                stats["lost_claims"] += 1
                return True
            if isinstance(error, ProviderUnavailable):
                LOG(f"extract deferred for knowledge_id={kid}: {error}")
                self.defer(item["id"], str(error))
                stats["deferred"] += 1
                return False
            if error is None and linker is not None:
                try:
                    linker(kid, result or {})
                except Exception as link_error:  # noqa: BLE001 — retried like an extract failure
                    error = link_error
            if error is not None:
                LOG(f"extract failed for knowledge_id={kid}: {error}")
                self.mark_failed(item["id"], str(error))
                stats["failed"] += 1
                return True
            if isinstance(result, dict) and result.get("partial"):
                LOG(f"partial extraction kept for knowledge_id={kid} "
                    f"(budget_exhausted={bool(result.get('budget_exhausted'))})")
            self.mark_done(item["id"])
            stats["processed"] += 1
            return True

        try:
            drain(claim, compute, settle, limit, concurrency if linker is not None else 1)
        finally:
            self._in_flight.clear()
        return stats

    # ──────────────────────────────────────────────
    # Observability
    # ──────────────────────────────────────────────

    def stats(self) -> dict[str, int]:
        rows = self.db.execute(
            "SELECT status, COUNT(*) AS c FROM triple_extraction_queue GROUP BY status"
        ).fetchall()
        out = {"pending": 0, "processing": 0, "done": 0, "failed": 0}
        for r in rows:
            out[r["status"]] = r["c"]
        return out
