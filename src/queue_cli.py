"""`tam queue status|retry [queue] [--json]`: look at the background queues and re-queue their failed rows."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from doctor import queues

EXIT_OK = 0
EXIT_FAILED = 1
SQLITE_TIMEOUT_SEC = 30.0


def _retry_triple(db: sqlite3.Connection) -> int:
    from triple_extraction_queue import TripleExtractionQueue

    return TripleExtractionQueue(db).retry_failed()


def _retry_deep(db: sqlite3.Connection) -> int:
    from deep_enrichment_queue import DeepEnrichmentQueue

    return DeepEnrichmentQueue(db).retry_failed()


def _retry_embedding(db: sqlite3.Connection) -> int:
    from embedding_backfill import EmbeddingBackfill

    return EmbeddingBackfill(db).retry_dead_letter()


RETRIES: dict[str, Callable[[sqlite3.Connection], int]] = {
    "triple_extraction": _retry_triple,
    "deep_enrichment": _retry_deep,
    "embedding": _retry_embedding,
}


def retry(memory_dir: Path, names: list[str]) -> dict[str, int | str]:
    """Re-queue the failed rows of `names`; the value is the count, or why the queue was left alone."""
    database = memory_dir / "memory.db"
    present = {report.name for report in queues.collect(memory_dir, datetime.now(UTC)) if report.available}
    result: dict[str, int | str] = {}
    with closing(sqlite3.connect(str(database), timeout=SQLITE_TIMEOUT_SEC)) as db:
        for name in names:
            if name not in RETRIES:
                result[name] = "no retry for this queue"
            elif name not in present:
                result[name] = "queue table not present"
            else:
                result[name] = RETRIES[name](db)
    return result


def main(argv: list[str], *, memory_dir: Path | None = None, out: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tam queue", description="Inspect and retry the background queues.")
    parser.add_argument("action", choices=("status", "retry"))
    parser.add_argument("queue", nargs="?", choices=queues.QUEUE_NAMES, help="one queue (default: all)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--memory-dir", type=Path, help="memory directory (default: TAM_MEMORY_DIR or ~/.tam)")
    args = parser.parse_args(argv)
    out = out or sys.stdout
    if memory_dir is None:
        import os

        from setup_wizard.locations import locate_memory_dir

        memory_dir = args.memory_dir or locate_memory_dir(os.environ)
    if not (memory_dir / "memory.db").is_file():
        sys.stderr.write(f"No memory.db in {memory_dir}\n")
        return EXIT_FAILED
    if args.action == "retry":
        names = [args.queue] if args.queue else sorted(RETRIES)
        done = retry(memory_dir, names)
        if args.json:
            out.write(json.dumps({"retried": done}, indent=2, sort_keys=True) + "\n")
        else:
            for name, outcome in done.items():
                out.write(f"{name}: {outcome} failed row(s) moved back to pending\n" if isinstance(outcome, int)
                          else f"{name}: {outcome}\n")
        return EXIT_OK
    reports = queues.collect(memory_dir, datetime.now(UTC))
    if args.queue:
        reports = [report for report in reports if report.name == args.queue]
    if args.json:
        out.write(json.dumps({"queues": [report.as_dict() for report in reports]}, indent=2, sort_keys=True) + "\n")
    else:
        out.write(queues.render_table(reports) + "\n")
    return EXIT_OK
