"""Queue numbers shared by `tam doctor` (check 10) and `tam queue status`. Everything here is read-only."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from queue_retry import STALE_PROCESSING_MINUTES

SECONDS_PER_DAY = 86400.0
SQLITE_TIMEOUT_SEC = 5.0
EXTRACT_QUEUE_DIR = "extract-queue"
EXTRACT_PENDING_GLOB = "pending-*.json"
_STAMP = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class QueueSpec:
    name: str
    table: str
    label: str
    retryable: bool = False


QUEUES: tuple[QueueSpec, ...] = (
    QueueSpec("triple_extraction", "triple_extraction_queue", "triple extraction", True),
    QueueSpec("deep_enrichment", "deep_enrichment_queue", "deep enrichment", True),
    QueueSpec("representations", "representations_queue", "representations"),
    QueueSpec("embedding", "embedding_pending", "embedding backlog", True),
    QueueSpec("write_intents", "write_intents", "write intents (outbox)"),
)
QUEUE_NAMES = tuple(spec.name for spec in QUEUES)
EXTRACT_NAME = "hook_extract_queue"
EXTRACT_LABEL = "hook extract-queue files"


@dataclass
class QueueReport:
    name: str
    label: str
    available: bool
    counts: dict[str, int] = field(default_factory=dict)
    stuck: int = 0
    oldest_backlog_days: float | None = None

    @property
    def failed(self) -> int:
        return self.counts.get("failed", 0)

    def as_dict(self) -> dict:
        data = asdict(self)
        data["oldest_backlog_days"] = None if self.oldest_backlog_days is None else round(self.oldest_backlog_days, 2)
        return data


def _parse_stamp(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}  # noqa: S608 - table from QUEUES


def _report(db: sqlite3.Connection, spec: QueueSpec, now: datetime) -> QueueReport:
    columns = _columns(db, spec.table)
    if not columns:
        return QueueReport(spec.name, spec.label, available=False)
    counts = {str(status): int(count) for status, count in
              db.execute(f"SELECT status, COUNT(*) FROM {spec.table} GROUP BY status")}  # noqa: S608
    report = QueueReport(spec.name, spec.label, True, counts)
    if "claimed_at" in columns:
        cutoff = (now - timedelta(minutes=STALE_PROCESSING_MINUTES)).strftime(_STAMP)
        report.stuck = int(db.execute(
            f"SELECT COUNT(*) FROM {spec.table} WHERE status = 'processing' "  # noqa: S608
            "AND (claimed_at IS NULL OR claimed_at < ?)", (cutoff,)).fetchone()[0])
    if "created_at" in columns:
        oldest = _parse_stamp(db.execute(
            f"SELECT MIN(created_at) FROM {spec.table} WHERE status IN ('pending', 'processing')"  # noqa: S608
        ).fetchone()[0])
        if oldest is not None:
            report.oldest_backlog_days = max(0.0, (now - oldest).total_seconds() / SECONDS_PER_DAY)
    return report


def extract_queue_report(memory_dir: Path, now: datetime) -> QueueReport:
    """Hook extract-queue files waiting for the periodic extractor (src/auto_extract_active.py)."""
    directory = memory_dir / EXTRACT_QUEUE_DIR
    if not directory.is_dir():
        return QueueReport(EXTRACT_NAME, EXTRACT_LABEL, available=False)
    modified = [path.stat().st_mtime for path in directory.glob(EXTRACT_PENDING_GLOB) if path.is_file()]
    report = QueueReport(EXTRACT_NAME, EXTRACT_LABEL, True, {"pending": len(modified)})
    if modified:
        report.oldest_backlog_days = max(0.0, (now.timestamp() - min(modified)) / SECONDS_PER_DAY)
    return report


def collect(memory_dir: Path, now: datetime) -> list[QueueReport]:
    """One report per queue table plus the hook extract-queue files; a missing database yields unavailable rows."""
    database = memory_dir / "memory.db"
    if database.is_file():
        with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT_SEC)) as db:
            reports = [_report(db, spec, now) for spec in QUEUES]
    else:
        reports = [QueueReport(spec.name, spec.label, available=False) for spec in QUEUES]
    reports.append(extract_queue_report(memory_dir, now))
    return reports


def render_table(reports: list[QueueReport]) -> str:
    lines = []
    for report in reports:
        if not report.available:
            lines.append(f"{report.label}: not present")
            continue
        counts = ", ".join(f"{status}={count}" for status, count in sorted(report.counts.items())) or "empty"
        extra = f"; stuck={report.stuck}" if report.stuck else ""
        age = (f"; oldest backlog {report.oldest_backlog_days:.1f} d"
               if report.oldest_backlog_days is not None else "")
        lines.append(f"{report.label}: {counts}{extra}{age}")
    return "\n".join(lines)
