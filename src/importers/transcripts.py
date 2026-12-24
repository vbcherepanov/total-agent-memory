"""Coding-agent session transcripts: Claude Code and Codex CLI.

Claude Code writes ``~/.claude/projects/<project>/<session>.jsonl``: one JSON
object per line. Fields read: ``type``, ``isMeta``, ``isSidechain``,
``isCompactSummary``, ``timestamp``, ``cwd``, ``uuid``, ``sessionId`` and
``message.role`` / ``message.content`` (a string, or blocks of which only
``type: text`` is used). Entries are read with ``extract_transcript``'s reader.

Codex CLI writes ``~/.codex/sessions/YYYY/MM/DD/rollout-<time>-<id>.jsonl``.
Fields read: top-level ``timestamp`` and ``type``; ``session_meta`` with
``payload.id`` / ``payload.cwd``; ``response_item`` with ``payload.type ==
"message"``, ``payload.role`` and ``payload.content`` blocks of type
``input_text`` / ``output_text`` / ``text``. The older layout, where the
message sits directly in the line (``type: message``, ``role``, ``content``),
is read too.

Only what a person typed is imported by default. Tool calls and results,
reasoning, system and developer messages, injected context (system reminders,
slash-command wrappers, environment blocks, AGENTS.md text) and sub-agent
(sidechain) traffic are never imported; ``include_assistant`` adds the
assistant's text blocks.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Final

from importers.chat_exports import CONVERSATION_SOURCE_FORMAT, ChatOptions
from importers.records import ImportFormatError, ImportRecord, ImportStats, parse_timestamp

CLAUDE_CODE_TAG: Final = "claude-code"
CODEX_TAG: Final = "codex"
TRANSCRIPT_SUFFIX: Final = ".jsonl"
CODEX_FILE_GLOB: Final = "rollout-*.jsonl"
SUBAGENT_DIR: Final = "subagents"
SESSION_ID_CHARS: Final = 8
TEXT_BLOCK_TYPES: Final = frozenset({"text", "input_text", "output_text"})

# Blocks the clients inject into a user message; removed before anything is judged.
INJECTED_TAGS: Final = (
    "system-reminder", "command-name", "command-message", "command-args", "local-command-stdout",
    "local-command-stderr", "local-command-caveat", "user-prompt-submit-hook", "ide_opened_file",
    "ide_selection", "environment_context", "user_instructions", "user_shell_command", "turn_aborted",
    "INSTRUCTIONS",
)
_INJECTED = re.compile(
    r"<(?P<tag>" + "|".join(re.escape(tag) for tag in INJECTED_TAGS) + r")(?:\s[^>]*)?>.*?</(?P=tag)>",
    re.DOTALL)
# A whole message that is injected context rather than something typed.
INJECTED_PREFIXES: Final = ("# AGENTS.md instructions", "[Request interrupted by user", "Caveat: The messages below")


def transcript_files(path: Path, pattern: str = "*" + TRANSCRIPT_SUFFIX) -> list[Path]:
    """The file itself, or every matching transcript below a directory (sub-agent folders excluded)."""
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise ImportFormatError(f"{path} is neither a transcript file nor a directory")
    return sorted(found for found in path.rglob(pattern)
                  if found.is_file() and SUBAGENT_DIR not in found.relative_to(path).parts)


def clean_typed_text(text: str) -> str:
    """``text`` without injected blocks; '' when nothing typed is left."""
    cleaned = _INJECTED.sub("", text).strip()
    return "" if cleaned.startswith(INJECTED_PREFIXES) else cleaned


def project_from_cwd(cwd: object) -> str | None:
    """Last path component of a working directory (POSIX or Windows), None when there is none."""
    if not isinstance(cwd, str):
        return None
    name = cwd.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip()
    return name or None


def _blocks_text(content: object) -> str:
    """Text blocks of a message content joined; tool results, images and thinking are not text."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        texts = [block["text"].strip() for block in content
                 if isinstance(block, Mapping) and block.get("type") in TEXT_BLOCK_TYPES
                 and isinstance(block.get("text"), str) and block["text"].strip()]
        return "\n".join(texts)
    return ""


def _context(label: str, session: str, project: str | None, role: str) -> str:
    where = f" in {project}" if project else ""
    return f"{label} session {session[:SESSION_ID_CHARS]}{where}, {role} message"


def _turn(stats: ImportStats, options: ChatOptions, role: str, text: str) -> str | None:
    """Count a user/assistant turn; the cleaned text to import, or None when it is skipped."""
    stats.units_seen += 1
    if not options.accepts(role):
        stats.skipped_role += 1
        return None
    cleaned = clean_typed_text(text) if role == "user" else text.strip()
    if not cleaned:
        stats.skipped_empty += 1
        return None
    return cleaned


# ─── Claude Code ────────────────────────────────────────────────────────────

def _first_cwd(path: Path) -> object:
    from extract_transcript import iter_transcript_entries

    return next((entry["cwd"] for entry in iter_transcript_entries(path) if entry.get("cwd")), None)


def claude_code_records(path: Path, options: ChatOptions, stats: ImportStats) -> Iterator[ImportRecord]:
    from extract_transcript import iter_transcript_entries

    for file in transcript_files(path):
        project = project_from_cwd(_first_cwd(file))
        for position, entry in enumerate(iter_transcript_entries(file)):
            message = entry.get("message")
            if (entry.get("type") not in ("user", "assistant") or not isinstance(message, Mapping)
                    or entry.get("isMeta") or entry.get("isSidechain") or entry.get("isCompactSummary")
                    or "toolUseResult" in entry):
                continue
            role = message.get("role")
            if role not in ("user", "assistant"):
                continue
            content = message.get("content")
            if isinstance(content, list) and any(
                    isinstance(block, Mapping) and block.get("type") == "tool_result" for block in content):
                continue
            text = _turn(stats, options, role, _blocks_text(content))
            if text is None:
                continue
            session = str(entry.get("sessionId") or file.stem)
            yield ImportRecord(
                text=text, occurred_at=parse_timestamp(entry.get("timestamp")),
                source_ref=f"claude-code:{session}:{entry.get('uuid') or position}",
                context=_context("Claude Code", session, project, role),
                tags=(CLAUDE_CODE_TAG, f"role-{role}"), source_format=CONVERSATION_SOURCE_FORMAT, project=project,
            )


# ─── Codex CLI ──────────────────────────────────────────────────────────────

def _codex_message(entry: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The message of a rollout line (current ``response_item`` or legacy bare layout), else None."""
    if entry.get("type") == "response_item":
        payload = entry.get("payload")
        return payload if isinstance(payload, Mapping) and payload.get("type") == "message" else None
    return entry if entry.get("type") == "message" else None


def codex_records(path: Path, options: ChatOptions, stats: ImportStats) -> Iterator[ImportRecord]:
    from extract_transcript import iter_transcript_entries

    for file in transcript_files(path, CODEX_FILE_GLOB):
        session = file.stem
        project: str | None = None
        for position, entry in enumerate(iter_transcript_entries(file)):
            if entry.get("type") == "session_meta" and isinstance(entry.get("payload"), Mapping):
                meta = entry["payload"]
                session = str(meta.get("id") or session)
                project = project_from_cwd(meta.get("cwd")) or project
                continue
            message = _codex_message(entry)
            if message is None or message.get("role") not in ("user", "assistant"):
                continue
            role = str(message["role"])
            text = _turn(stats, options, role, _blocks_text(message.get("content")))
            if text is None:
                continue
            yield ImportRecord(
                text=text, occurred_at=parse_timestamp(entry.get("timestamp")),
                source_ref=f"codex:{session}:{position}", context=_context("Codex", session, project, role),
                tags=(CODEX_TAG, f"role-{role}"), source_format=CONVERSATION_SOURCE_FORMAT, project=project,
            )
