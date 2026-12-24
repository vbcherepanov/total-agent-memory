"""`tam import`: bring chat exports, agent transcripts, mem0, Markdown and generic records into the store."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

from importers.chat_exports import ChatOptions, chatgpt_records, claude_records
from importers.generic import csv_records, json_records, jsonl_records
from importers.markdown_tree import markdown_records
from importers.mem0_export import mem0_records
from importers.records import ImportFormatError, ImportRecord, ImportStats
from importers.transcripts import claude_code_records, codex_records

RecordSource = Callable[[Path, ChatOptions, ImportStats], Iterator[ImportRecord]]

SOURCES: dict[str, RecordSource] = {
    "chatgpt": chatgpt_records,
    "claude": claude_records,
    "mem0": lambda path, _options, stats: mem0_records(path, stats),
    "markdown": lambda path, _options, stats: markdown_records(path, stats),
    "claude-code": claude_code_records,
    "codex": codex_records,
    "json": json_records,
    "jsonl": jsonl_records,
    "csv": csv_records,
}
# Kinds whose path may be a directory tree.
DIRECTORY_KINDS = frozenset({"markdown", "claude-code", "codex"})
KINDS = tuple(SOURCES)

__all__ = ["DIRECTORY_KINDS", "KINDS", "SOURCES", "ChatOptions", "ImportFormatError", "ImportRecord", "ImportStats", "RecordSource"]
