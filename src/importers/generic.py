"""Generic record files: ``tam import json|jsonl|csv <file>``.

One record per JSON array element, JSONL line or CSV row. Known fields:

* ``content`` (required) - the text to store;
* ``type`` - decision, fact (default), solution, lesson, convention or incident;
* ``project`` - the project to store under (used when ``--project`` is not given);
* ``tags`` - a list, or a comma / semicolon separated string;
* ``created_at`` - ISO-8601 or epoch time, kept as the record's original time.

Other fields are ignored and counted. A bad record (not an object, no
``content``, an unknown type, an unparseable time) is reported with its line
number (record number for a JSON array) and skipped; the rest is imported.
"""

from __future__ import annotations

import csv
import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Final

from importers.json_stream import iter_json_array
from importers.records import (
    ImportFormatError,
    ImportRecord,
    ImportStats,
    normalise_tag,
    parse_timestamp,
)

KNOWN_FIELDS: Final = ("content", "type", "project", "tags", "created_at")
IMPORT_TYPES: Final = ("decision", "fact", "solution", "lesson", "convention", "incident")
DEFAULT_TYPE: Final = "fact"
TAG_SEPARATORS: Final = (",", ";")
JSON_CONTAINER_KEYS: Final = ("records",)
# One CSV cell may hold a whole document; the csv module's default limit is far smaller.
CSV_FIELD_LIMIT_CHARS: Final = 1 << 24


class BadRecordError(ValueError):
    """One record is unusable; the message says why."""


def _tags(raw: Any) -> tuple[str, ...]:
    if raw is None or raw == "":
        return ()
    if isinstance(raw, str):
        parts: list[Any] = [raw]
        for separator in TAG_SEPARATORS:
            parts = [piece for part in parts for piece in part.split(separator)]
    elif isinstance(raw, list):
        parts = raw
    else:
        raise BadRecordError("'tags' must be a list or a comma separated string")
    if not all(isinstance(part, str) for part in parts):
        raise BadRecordError("'tags' must hold strings only")
    return tuple(dict.fromkeys(tag for tag in (normalise_tag(part) for part in parts) if tag))


def _record(row: Mapping[str, Any], kind: str, label: str, source: str, stats: ImportStats) -> ImportRecord | None:
    """The record of one row; None for an empty ``content``; BadRecordError when the row is unusable."""
    fields = {str(key).strip().lower(): value for key, value in row.items() if key is not None}
    content = fields.get("content")
    if not isinstance(content, str):
        raise BadRecordError("no text in the required field 'content'")
    unknown = {key: value for key, value in fields.items() if key not in KNOWN_FIELDS}
    ktype = fields.get("type")
    if ktype not in (None, "") and (not isinstance(ktype, str) or ktype.strip().lower() not in IMPORT_TYPES):
        raise BadRecordError(f"unknown type {ktype!r}; use one of {', '.join(IMPORT_TYPES)}")
    project = fields.get("project")
    if project is not None and not isinstance(project, str):
        raise BadRecordError("'project' must be a string")
    try:
        occurred = parse_timestamp(fields.get("created_at"), strict=True)
    except ImportFormatError as error:
        raise BadRecordError(f"'created_at': {error}") from None
    tags = _tags(fields.get("tags"))
    for key in unknown:
        if key not in stats.ignored_columns:
            stats.ignored_columns.append(key)
    stats.ignored_values += sum(1 for value in unknown.values() if value not in (None, ""))
    if not content.strip():
        return None
    return ImportRecord(
        text=content.strip(), occurred_at=occurred, source_ref=f"{kind}:{source}:{label}",
        context=f"Imported from {source} ({label})", tags=(f"import-{kind}", *tags),
        knowledge_type=(ktype or DEFAULT_TYPE).strip().lower(), project=(project or "").strip() or None,
    )


def _handle(rows: Iterator[tuple[str, Any]], kind: str, source: str, stats: ImportStats) -> Iterator[ImportRecord]:
    for label, row in rows:
        stats.units_seen += 1
        try:
            if isinstance(row, BadRecordError):
                raise row
            if not isinstance(row, Mapping):
                raise BadRecordError(f"expected an object, got {type(row).__name__}")
            record = _record(row, kind, label, source, stats)
        except BadRecordError as error:
            stats.bad_rows += 1
            stats.warn(f"{label}: {error}")
            continue
        if record is None:
            stats.skipped_empty += 1
            continue
        yield record


def _jsonl_rows(path: Path) -> Iterator[tuple[str, Any]]:
    with path.open("r", encoding="utf-8-sig") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                yield f"line {number}", json.loads(line)
            except ValueError as error:
                yield f"line {number}", BadRecordError(f"not valid JSON ({error})")


def _json_rows(path: Path) -> Iterator[tuple[str, Any]]:
    for number, item in enumerate(iter_json_array(path, JSON_CONTAINER_KEYS), start=1):
        yield f"record {number}", item


def _csv_rows(path: Path) -> Iterator[tuple[str, Any]]:
    csv.field_size_limit(CSV_FIELD_LIMIT_CHARS)
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        names = {(name or "").strip().lower() for name in reader.fieldnames or []}
        if "content" not in names:
            raise ImportFormatError(f"{path.name} has no 'content' column (columns: {sorted(names - {''})[:10]})")
        while True:
            try:
                row = next(reader)
            except StopIteration:
                return
            except csv.Error as error:
                yield f"line {reader.line_num}", BadRecordError(f"unreadable CSV row ({error})")
                continue
            label = f"line {reader.line_num}"
            if None in row:
                yield label, BadRecordError("more cells than header columns")
            else:
                yield label, row


def json_records(path: Path, _options: object, stats: ImportStats) -> Iterator[ImportRecord]:
    return _handle(_json_rows(path), "json", path.name, stats)


def jsonl_records(path: Path, _options: object, stats: ImportStats) -> Iterator[ImportRecord]:
    return _handle(_jsonl_rows(path), "jsonl", path.name, stats)


def csv_records(path: Path, _options: object, stats: ImportStats) -> Iterator[ImportRecord]:
    return _handle(_csv_rows(path), "csv", path.name, stats)
