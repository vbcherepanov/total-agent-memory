"""Backfill connections for orphan graph nodes via Ollama deep extraction.

Finds graph_nodes with zero edges (orphans), traces them back to their
source knowledge records, and enqueues those records into the
triple_extraction_queue. The reflection runner (LaunchAgent) will drain the
queue and Ollama will extract (subject, predicate, object) triples —
creating real graph_edges where there were none.

A record is queued at most once per (content, triple model): every enqueue is
written to `orphan_backfill_attempts`, and a record with an attempt for its
current content and the configured model is skipped. Changing the record or the
model makes it eligible again. A node whose linked records were all attempted does
not use up `--limit`. A rolling 24 h cap (MEMORY_ORPHAN_BACKFILL_DAILY_CAP) bounds
the enqueues of the tool.

Usage:
    ~/claude-memory-server/.venv/bin/python src/tools/backfill_orphan_edges.py [--limit=N] [--min-mentions=N]

Options:
    --limit=N         — Process at most N orphan nodes (default: 200)
    --min-mentions=N  — Only backfill orphans with >= N mentions (default: 3).
                        Rare one-off concepts rarely yield useful triples.
    --trigger-now     — Touch .reflect-pending so the runner kicks off immediately.
                        Otherwise wait for the next LaunchAgent tick.
    --dry-run         — Report counts only (including records skipped as already
                        attempted and records held back by the daily cap); writes nothing.

Unknown options exit with code 2.
"""

from __future__ import annotations

import hashlib
import sqlite3
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent
sys.path.insert(0, str(SRC))

DEFAULT_LIMIT = 200
DEFAULT_MIN_MENTIONS = 3
EXIT_USAGE = 2
CAP_WINDOW = timedelta(hours=24)
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
UNKNOWN_MODEL = "unconfigured"
HASH_FUNCTION = "tam_content_hash"

ATTEMPTS_DDL = (
    """CREATE TABLE IF NOT EXISTS orphan_backfill_attempts (
    knowledge_id INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    model TEXT NOT NULL,
    attempted_at TEXT NOT NULL,
    PRIMARY KEY (knowledge_id, content_hash, model)
)""",
    "CREATE INDEX IF NOT EXISTS idx_orphan_backfill_attempts_at ON orphan_backfill_attempts(attempted_at)",
)

Clock = Callable[[], datetime]


class UsageError(ValueError):
    """A command-line argument the tool does not understand."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime(TIMESTAMP_FORMAT)


def _log(msg: str) -> None:
    sys.stderr.write(f"[backfill-orphans] {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}\n")
    sys.stderr.flush()


def content_hash(content: str | None) -> str:
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()


def current_model() -> str:
    """Identifier of the model that extracts triples now: provider and model name."""
    import config

    provider = config.get_phase_provider("triple")
    model = config.get_phase_model("triple")
    return f"{provider}:{model}" if provider and model else UNKNOWN_MODEL


def ensure_attempts_table(db: sqlite3.Connection) -> None:
    """Create the ledger when the store was not migrated yet (same DDL as migration 060)."""
    for statement in ATTEMPTS_DDL:
        db.execute(statement)


def _register_hash(db: sqlite3.Connection) -> None:
    db.create_function(HASH_FUNCTION, 1, content_hash, deterministic=True)


# Record already attempted for its current content and the given model.
_ATTEMPTED = f"""EXISTS (SELECT 1 FROM orphan_backfill_attempts a
                  WHERE a.knowledge_id = k.id AND a.model = :model
                    AND a.content_hash = {HASH_FUNCTION}(k.content))"""


def find_orphan_nodes(
    db: sqlite3.Connection, min_mentions: int = DEFAULT_MIN_MENTIONS
) -> list[sqlite3.Row]:
    """Graph nodes that appear in no edge (neither source nor target).

    Filters by `min_mentions` so we don't waste Ollama on one-off mentions.
    """
    return db.execute(
        """SELECT n.id, n.name, n.type, n.mention_count
             FROM graph_nodes n
            WHERE n.status = 'active'
              AND n.mention_count >= ?
              AND n.id NOT IN (SELECT source_id FROM graph_edges)
              AND n.id NOT IN (SELECT target_id FROM graph_edges)
            ORDER BY n.mention_count DESC""",
        (min_mentions,),
    ).fetchall()


def find_eligible_orphan_nodes(
    db: sqlite3.Connection, min_mentions: int, limit: int, model: str
) -> list[sqlite3.Row]:
    """Orphan nodes with at least one active record not attempted yet, most mentioned first.

    Plan: graph_nodes is filtered by status/mention_count, each candidate is probed through the
    idx_graph_edges_source/target and idx_knowledge_nodes_nid indexes, and the attempt lookup is
    a primary-key prefix probe (knowledge_id); LIMIT stops the scan once enough nodes are found.
    """
    _register_hash(db)
    return db.execute(
        f"""SELECT n.id, n.name, n.type, n.mention_count
              FROM graph_nodes n
             WHERE n.status = 'active'
               AND n.mention_count >= :min_mentions
               AND NOT EXISTS (SELECT 1 FROM graph_edges e WHERE e.source_id = n.id)
               AND NOT EXISTS (SELECT 1 FROM graph_edges e WHERE e.target_id = n.id)
               AND EXISTS (SELECT 1 FROM knowledge_nodes kn
                             JOIN knowledge k ON k.id = kn.knowledge_id
                            WHERE kn.node_id = n.id
                              AND k.status = 'active' AND k.superseded_by IS NULL
                              AND NOT {_ATTEMPTED})
             ORDER BY n.mention_count DESC, n.id
             LIMIT :limit""",
        {"min_mentions": min_mentions, "limit": limit, "model": model},
    ).fetchall()


def knowledge_ids_linked_to_nodes(
    db: sqlite3.Connection, node_ids: list[str], *, model: str | None = None
) -> list[int]:
    """Find active knowledge records that link to any of `node_ids`.

    With `model`, records already attempted for their current content and that model are left out.
    """
    if not node_ids:
        return []
    placeholders = ",".join("?" * len(node_ids))
    attempted_filter = ""
    params: list[object] = list(node_ids)
    if model is not None:
        _register_hash(db)
        attempted_filter = f"AND NOT {_ATTEMPTED.replace(':model', '?')}"
        params.append(model)
    rows = db.execute(
        f"""SELECT DISTINCT kn.knowledge_id
              FROM knowledge_nodes kn
              JOIN knowledge k ON k.id = kn.knowledge_id
             WHERE kn.node_id IN ({placeholders})
               AND k.status = 'active'
               AND k.superseded_by IS NULL
               {attempted_filter}
             ORDER BY kn.knowledge_id DESC""",
        params,
    ).fetchall()
    return [r[0] for r in rows]


def count_attempted(db: sqlite3.Connection, node_ids: list[str], model: str) -> int:
    """Active records linked to `node_ids` that are skipped because they were attempted already."""
    all_ids = knowledge_ids_linked_to_nodes(db, node_ids)
    return len(all_ids) - len(knowledge_ids_linked_to_nodes(db, node_ids, model=model))


def attempts_in_window(db: sqlite3.Connection, now: datetime) -> int:
    """Enqueues recorded by the tool during the 24 hours before `now`."""
    return db.execute(
        "SELECT COUNT(*) FROM orphan_backfill_attempts WHERE attempted_at > ?",
        (_stamp(now - CAP_WINDOW),),
    ).fetchone()[0]


def remaining_cap(db: sqlite3.Connection, cap: int, now: datetime) -> int | None:
    """Enqueues the cap still allows; None when the cap is off (0)."""
    if cap <= 0:
        return None
    return max(0, cap - attempts_in_window(db, now))


def enqueue(
    db: sqlite3.Connection,
    knowledge_ids: list[int],
    *,
    model: str | None = None,
    now: Clock = _utc_now,
) -> int:
    """Enqueue knowledge ids into triple_extraction_queue. Idempotent.

    With `model`, every id that is queued is recorded in the attempts ledger.
    """
    from triple_extraction_queue import TripleExtractionQueue

    q = TripleExtractionQueue(db)
    if model is not None:
        ensure_attempts_table(db)
    added = 0
    for kid in knowledge_ids:
        if not q.enqueue(kid):
            continue
        added += 1
        if model is not None:
            row = db.execute("SELECT content FROM knowledge WHERE id = ?", (kid,)).fetchone()
            db.execute(
                "INSERT OR REPLACE INTO orphan_backfill_attempts (knowledge_id, content_hash, model, attempted_at) "
                "VALUES (?, ?, ?, ?)",
                (kid, content_hash(row[0] if row else None), model, _stamp(now())),
            )
    if model is not None:
        db.commit()
    return added


class BackfillPlan:
    """What one run would do: ids to queue and why the others are left out."""

    def __init__(self, nodes: list[sqlite3.Row], to_enqueue: list[int], skipped_attempted: int, held_back: int) -> None:
        self.nodes = nodes
        self.to_enqueue = to_enqueue
        self.skipped_attempted = skipped_attempted
        self.held_back = held_back


def plan_backfill(
    db: sqlite3.Connection,
    *,
    min_mentions: int,
    limit: int,
    model: str,
    cap: int,
    now: Clock = _utc_now,
) -> BackfillPlan:
    """Pick the eligible orphan nodes and their unattempted records, then apply the daily cap."""
    nodes = find_eligible_orphan_nodes(db, min_mentions, limit, model)
    node_ids = [r["id"] for r in nodes]
    skipped = count_attempted(db, node_ids, model)
    ids = knowledge_ids_linked_to_nodes(db, node_ids, model=model)
    allowed = remaining_cap(db, cap, now())
    if allowed is None or allowed >= len(ids):
        return BackfillPlan(nodes, ids, skipped, 0)
    return BackfillPlan(nodes, ids[:allowed], skipped, len(ids) - allowed)


def parse_args(argv: list[str]) -> dict[str, int | bool]:
    """Parse the command line; unknown or malformed options raise UsageError."""
    opts: dict[str, int | bool] = {
        "limit": DEFAULT_LIMIT,
        "min_mentions": DEFAULT_MIN_MENTIONS,
        "trigger_now": False,
        "dry_run": False,
        "help": False,
    }
    for arg in argv:
        name, sep, value = arg.partition("=")
        if sep and name in ("--limit", "--min-mentions"):
            try:
                opts[name[2:].replace("-", "_")] = int(value)
            except ValueError as exc:
                raise UsageError(f"{name} needs an integer, got {value!r}") from exc
        elif not sep and name == "--trigger-now":
            opts["trigger_now"] = True
        elif not sep and name == "--dry-run":
            opts["dry_run"] = True
        elif not sep and name in ("-h", "--help"):
            opts["help"] = True
        else:
            raise UsageError(f"unknown option: {arg}")
    return opts


def main() -> int:
    try:
        opts = parse_args(sys.argv[1:])
    except UsageError as exc:
        _log(f"error: {exc}")
        sys.stderr.write("usage: backfill_orphan_edges.py [--limit=N] [--min-mentions=N] [--trigger-now] [--dry-run]\n")
        return EXIT_USAGE
    if opts["help"]:
        print(__doc__)
        return 0
    limit = int(opts["limit"])
    min_mentions = int(opts["min_mentions"])
    trigger_now = bool(opts["trigger_now"])
    dry_run = bool(opts["dry_run"])

    import config
    from paths import memory_dir

    root = memory_dir()
    db_path = root / "memory.db"
    if not db_path.exists():
        _log(f"db not found at {db_path}")
        return 1

    db = sqlite3.connect(str(db_path))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")

    model = current_model()
    _log(f"scanning orphans (min_mentions>={min_mentions}, model={model})")
    if dry_run:
        # DDL is transactional: the ledger a dry run may need is rolled back.
        db.execute("BEGIN")
    ensure_attempts_table(db)
    plan = plan_backfill(
        db, min_mentions=min_mentions, limit=limit, model=model, cap=config.get_orphan_backfill_daily_cap()
    )
    if dry_run:
        db.execute("ROLLBACK")
    _log(f"{len(plan.nodes)} orphan nodes with records not attempted yet (limit {limit})")

    if not plan.nodes:
        _log("nothing to do")
        db.close()
        return 0

    # Show a few samples for visibility
    for r in plan.nodes[:8]:
        _log(f"  sample: {r['name']} ({r['type']}, mentions={r['mention_count']})")
    if len(plan.nodes) > 8:
        _log(f"  …and {len(plan.nodes) - 8} more")

    _log(
        f"{len(plan.to_enqueue)} records to enqueue, {plan.skipped_attempted} skipped as already attempted, "
        f"{plan.held_back} held back by the daily cap"
    )

    if dry_run:
        _log("dry-run — not enqueueing")
        db.close()
        return 0

    added = enqueue(db, plan.to_enqueue, model=model)
    _log(f"enqueued {added} new items into triple_extraction_queue")

    if trigger_now:
        trigger_path = root / ".reflect-pending"
        trigger_path.touch()
        _log(f"touched {trigger_path} — LaunchAgent should drain within ~6s")
    else:
        _log("waiting for next LaunchAgent tick (or run with --trigger-now)")

    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
