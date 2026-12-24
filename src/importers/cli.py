"""`tam import <kind> <path>`: import an export file or a Markdown tree into the local store."""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from collections.abc import Iterable
from pathlib import Path

from importers import DIRECTORY_KINDS, KINDS, SOURCES, ChatOptions, ImportFormatError, ImportRecord, ImportStats
from importers.preview import PreviewHasher, PreviewMismatchError
from importers.service import ImportService

LOGGER = logging.getLogger(__name__)
EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_PREVIEW_MISMATCH = 3
DEFAULT_PROJECT = "general"
READ_TIMEOUT_SECONDS = 10


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tam import",
        description="Import chat history or notes into memory. Re-running an import skips what is already stored.",
    )
    p.add_argument("kind", choices=KINDS, help="chatgpt / claude: conversations.json of the data export; "
                                               "mem0: JSON from get_all(); markdown: a directory of notes; "
                                               "claude-code / codex: a session transcript or a directory of them; "
                                               "json / jsonl / csv: records with a content field")
    p.add_argument("path", type=Path, help="export file, transcript file or directory, or Markdown directory")
    p.add_argument("--project", default=None,
                   help=f"project to store into (default: the project a transcript or record names, else "
                        f"{DEFAULT_PROJECT}); given explicitly it overrides those")
    p.add_argument("--dry-run", action="store_true", help="parse and count, store nothing; prints a preview_id")
    p.add_argument("--expect-preview", metavar="PREVIEW_ID",
                   help="refuse to import (exit 3, nothing written) unless the records to store hash to this "
                        "preview_id from a --dry-run")
    p.add_argument("--json", action="store_true", help="print the summary as one compact JSON line")
    p.add_argument("--include-assistant", action="store_true",
                   help="chatgpt / claude / claude-code / codex: also import assistant replies "
                        "(default: user turns only)")
    p.add_argument("--memory-dir", type=Path, help="memory directory (default: TAM_MEMORY_DIR or ~/.tam)")
    p.add_argument("--quiet", action="store_true", help="no progress lines on stderr")
    return p


def _progress_printer(quiet: bool):
    if quiet:
        return None

    def report(stats: ImportStats) -> None:
        done = stats.would_import if stats.dry_run else stats.imported
        verb = "would import" if stats.dry_run else "imported"
        sys.stderr.write(
            f"[tam import] {stats.units_seen} seen: {done} {verb}, {stats.deduplicated} duplicates, "
            f"{stats.already_imported} already imported, "
            f"{stats.skipped_role + stats.skipped_empty + stats.skipped_short} skipped\n"
        )

    return report


def _dry_run_ledger(root: Path) -> sqlite3.Connection | None:
    database = root / "memory.db"
    if not database.is_file():
        return None
    return sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=READ_TIMEOUT_SECONDS)


def run(kind: str, path: Path, *, project: str, dry_run: bool, include_assistant: bool, memory_dir: Path,
        quiet: bool = True, project_explicit: bool = True, expect_preview: str | None = None) -> ImportStats:
    """Import ``path`` with the ``kind`` reader; raises ImportFormatError on malformed input.

    ``project_explicit`` False lets a record's own project (a transcript's working directory, a ``project``
    field) win over ``project``. With ``expect_preview`` the records are read and hashed first; a different
    preview id raises PreviewMismatchError before the store is opened.
    """
    if kind not in SOURCES:
        raise ValueError(f"unknown import kind {kind!r}; choose one of {', '.join(KINDS)}")
    if not path.exists():
        raise FileNotFoundError(f"{path} does not exist")
    if kind not in DIRECTORY_KINDS and not path.is_file():
        raise ImportFormatError(f"{kind} import expects a file, got {path}")
    if not project.strip():
        raise ValueError("project must be non-empty")
    options = ChatOptions(include_assistant)
    stats = ImportStats(kind=kind, project=project, dry_run=dry_run)
    hasher = PreviewHasher(kind, project, force_project=project_explicit)
    records: Iterable[ImportRecord] = SOURCES[kind](path, options, stats)
    if expect_preview:
        records = list(records)
        for record in records:
            hasher.update(record)
        stats.preview_id = hasher.hexdigest()
        if stats.preview_id != expect_preview:
            raise PreviewMismatchError(
                f"the records to import hash to {stats.preview_id}, not {expect_preview}: "
                "the source changed since the preview; run --dry-run again")
    elif dry_run:
        records = hasher.tee(records)
    progress = _progress_printer(quiet)
    if dry_run:
        connection = _dry_run_ledger(memory_dir)
        try:
            service = ImportService(kind=kind, project=project, store=None, ledger_db=connection, dry_run=True,
                                    progress=progress, force_project=project_explicit, stats=stats)
            service.run(records)
        finally:
            if connection is not None:
                connection.close()
        stats.preview_id = stats.preview_id or hasher.hexdigest()
        return stats
    from cli_store import open_store

    with open_store(memory_dir) as store:
        service = ImportService(kind=kind, project=project, store=store, ledger_db=store.db, dry_run=False,
                                progress=progress, force_project=project_explicit, stats=stats)
        return service.run(records)


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    from cli_store import pin_memory_dir

    root = pin_memory_dir(args.memory_dir)
    try:
        stats = run(args.kind, args.path.expanduser(), project=args.project or DEFAULT_PROJECT,
                    dry_run=args.dry_run, include_assistant=args.include_assistant, memory_dir=root,
                    quiet=args.quiet, project_explicit=args.project is not None,
                    expect_preview=args.expect_preview)
    except PreviewMismatchError as error:
        sys.stderr.write(f"tam import: {error}\n")
        return EXIT_PREVIEW_MISMATCH
    except (ImportFormatError, FileNotFoundError, ValueError) as error:
        sys.stderr.write(f"tam import: {error}\n")
        return EXIT_USAGE
    except RecursionError:
        sys.stderr.write("tam import: input is nested too deeply\n")
        return EXIT_USAGE
    except (OSError, sqlite3.Error) as error:
        LOGGER.error(json.dumps({"event": "import_failed", "kind": args.kind, "error": str(error)}))
        sys.stderr.write(f"tam import: failed: {error}\n")
        return EXIT_FAILURE
    print(json.dumps(stats.as_dict(), indent=None if args.json else 2, ensure_ascii=False))
    return EXIT_OK

