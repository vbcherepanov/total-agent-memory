"""`tam import claude-code|codex|json|jsonl|csv` and the --dry-run / --expect-preview guard.

Every transcript below is synthetic; no real session file is read.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from importers import ChatOptions
from importers import cli as import_cli
from importers.generic import csv_records, json_records, jsonl_records
from importers.records import ImportFormatError, ImportStats
from importers.transcripts import claude_code_records, clean_typed_text, codex_records, project_from_cwd

# Split in the source so secret scanners do not take it for a real key.
API_KEY = "sk-proj-" + "Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2Ji1Hg0Fe"
TOOL_RESULT_MARKER = "tool-result-marker-5521"
TYPED_ONE = "How do I configure the retry policy for the billing worker?"
TYPED_TWO = f"Remember that the staging key is {API_KEY} for the billing worker."
ASSISTANT_TEXT = "Set the retry policy in the worker settings and restart the service."


def jsonl(path: Path, entries: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")
    return path


def cc_entry(role: str, content, *, ts: str = "2026-03-01T10:00:00.000Z", **extra) -> dict:
    return {"type": role, "timestamp": ts, "cwd": "/work/billing-svc", "sessionId": "sess-1234-abcd",
            "uuid": f"u-{abs(hash(json.dumps(content, sort_keys=True))) % 10**8}",
            "message": {"role": role, "content": content}, **extra}


def claude_code_session(path: Path) -> Path:
    return jsonl(path, [
        {"type": "file-history-snapshot", "snapshot": {}},
        cc_entry("user", TYPED_ONE, ts="2026-03-01T10:00:00.000Z"),
        cc_entry("user", "Caveat: injected by the client", isMeta=True),
        cc_entry("user", [{"type": "text", "text": "<system-reminder>Plan mode is active.</system-reminder>"},
                          {"type": "text", "text": TYPED_TWO}], ts="2026-03-01T10:05:00.000Z"),
        cc_entry("assistant", [{"type": "thinking", "thinking": "hidden"},
                               {"type": "text", "text": ASSISTANT_TEXT},
                               {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/x"}}]),
        cc_entry("user", [{"type": "tool_result", "tool_use_id": "t1", "content": TOOL_RESULT_MARKER}],
                 toolUseResult={"stdout": TOOL_RESULT_MARKER}),
        cc_entry("user", [{"type": "tool_result", "tool_use_id": "t2", "content": TOOL_RESULT_MARKER}]),
        cc_entry("user", "<command-name>/clear</command-name><command-message>clear</command-message>"),
        cc_entry("user", "<local-command-stdout>local output here</local-command-stdout>"),
        cc_entry("user", "Side chain question that a subagent asked itself here", isSidechain=True),
        cc_entry("user", "[Request interrupted by user]"),
    ])


def codex_session(path: Path) -> Path:
    def item(role: str, kind: str, text: str, ts: str) -> dict:
        return {"timestamp": ts, "type": "response_item",
                "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}}

    return jsonl(path, [
        {"timestamp": "2026-04-02T09:00:00.000Z", "type": "session_meta",
         "payload": {"id": "019a-codex-session", "cwd": "C:\\Users\\dev\\ledger-api", "timestamp": "x"}},
        item("developer", "input_text", "Developer sandbox permissions text", "2026-04-02T09:00:01.000Z"),
        item("user", "input_text", "<environment_context><cwd>/x</cwd></environment_context>",
             "2026-04-02T09:00:02.000Z"),
        item("user", "input_text", "# AGENTS.md instructions for /x\n\nAlways run the linter before commits.",
             "2026-04-02T09:00:03.000Z"),
        item("user", "input_text", "Please add pagination to the ledger list endpoint.", "2026-04-02T09:01:00.000Z"),
        item("assistant", "output_text", "Pagination now uses a cursor parameter on the list endpoint.",
             "2026-04-02T09:02:00.000Z"),
        {"timestamp": "2026-04-02T09:02:01.000Z", "type": "response_item",
         "payload": {"type": "function_call", "name": "shell", "arguments": TOOL_RESULT_MARKER}},
        {"timestamp": "2026-04-02T09:02:02.000Z", "type": "response_item",
         "payload": {"type": "function_call_output", "output": TOOL_RESULT_MARKER}},
        {"timestamp": "2026-04-02T09:02:03.000Z", "type": "response_item",
         "payload": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "thinking text"}]}},
        {"timestamp": "2026-04-02T09:02:04.000Z", "type": "event_msg",
         "payload": {"type": "user_message", "message": "Please add pagination to the ledger list endpoint."}},
    ])


@pytest.fixture
def memory_dir(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    root.mkdir()
    monkeypatch.setenv("TAM_MEMORY_DIR", str(root))
    return root


def rows(memory_dir: Path, where: str = "1=1", args: tuple = ()) -> list[sqlite3.Row]:
    database = memory_dir / "memory.db"
    if not database.exists():
        return []
    with sqlite3.connect(database) as db:
        db.row_factory = sqlite3.Row
        return list(db.execute(
            f"SELECT content, project, tags, created_at, context FROM knowledge WHERE status='active' AND {where} "
            "ORDER BY created_at, id", args))


def records_of(reader, path: Path, **options) -> tuple[list, ImportStats]:
    stats = ImportStats(kind="t", project="general", dry_run=True)
    return list(reader(path, ChatOptions(**options), stats)), stats


# ─── Claude Code ────────────────────────────────────────────────────────────

def test_claude_code_keeps_only_typed_user_messages(tmp_path):
    session = claude_code_session(tmp_path / "proj" / "sess-1234-abcd.jsonl")
    found, stats = records_of(claude_code_records, session)
    assert [r.text for r in found] == [TYPED_ONE, TYPED_TWO]
    assert {r.project for r in found} == {"billing-svc"}
    assert found[0].occurred_at.isoformat().startswith("2026-03-01T10:00:00")
    assert all(TOOL_RESULT_MARKER not in r.text for r in found)
    assert stats.skipped_role == 1  # the assistant turn


def test_claude_code_include_assistant_adds_text_not_tool_calls_or_thinking(tmp_path):
    session = claude_code_session(tmp_path / "s.jsonl")
    found, _ = records_of(claude_code_records, session, include_assistant=True)
    assert [r.text for r in found] == [TYPED_ONE, TYPED_TWO, ASSISTANT_TEXT]
    assert not any("hidden" in r.text or "Read" in r.text for r in found)


def test_claude_code_directory_skips_subagent_transcripts(tmp_path):
    claude_code_session(tmp_path / "projects" / "billing" / "a.jsonl")
    jsonl(tmp_path / "projects" / "billing" / "subagents" / "agent-1.jsonl", [cc_entry("user", "Subagent prompt text")])
    found, _ = records_of(claude_code_records, tmp_path / "projects")
    assert [r.text for r in found] == [TYPED_ONE, TYPED_TWO]


def test_claude_code_without_cwd_has_no_own_project(tmp_path):
    entry = cc_entry("user", TYPED_ONE)
    del entry["cwd"]
    found, _ = records_of(claude_code_records, jsonl(tmp_path / "s.jsonl", [entry]))
    assert found[0].project is None


def test_cleaning_and_project_helpers():
    assert clean_typed_text("<system-reminder>x\ny</system-reminder> real question here") == "real question here"
    assert clean_typed_text("<command-name>/x</command-name>") == ""
    assert project_from_cwd("C:\\Users\\dev\\ledger-api\\") == "ledger-api"
    assert project_from_cwd("/") is None and project_from_cwd(None) is None


def test_claude_code_import_stores_redacted_rows_under_the_session_project(tmp_path, memory_dir):
    session = claude_code_session(tmp_path / "s.jsonl")
    stats = import_cli.run("claude-code", session, project="general", dry_run=False, include_assistant=False,
                           memory_dir=memory_dir, project_explicit=False)
    assert stats.imported == 2 and stats.redacted == 1
    stored = rows(memory_dir, "project=?", ("billing-svc",))
    assert len(stored) == 2
    blob = json.dumps([dict(row) for row in rows(memory_dir)])
    assert API_KEY not in blob and TOOL_RESULT_MARKER not in blob
    assert stored[0]["created_at"].startswith("2026-03-01T10:00:00")
    assert "claude-code" in stored[0]["tags"]


def test_explicit_project_overrides_the_session_project(tmp_path, memory_dir):
    session = claude_code_session(tmp_path / "s.jsonl")
    import_cli.run("claude-code", session, project="mine", dry_run=False, include_assistant=False,
                   memory_dir=memory_dir, project_explicit=True)
    assert len(rows(memory_dir, "project=?", ("mine",))) == 2
    assert rows(memory_dir, "project=?", ("billing-svc",)) == []


def test_reimport_is_a_no_op_through_the_ledger(tmp_path, memory_dir):
    session = claude_code_session(tmp_path / "s.jsonl")
    kwargs = {"project": "general", "dry_run": False, "include_assistant": False, "memory_dir": memory_dir,
              "project_explicit": False}
    import_cli.run("claude-code", session, **kwargs)
    before = rows(memory_dir)
    again = import_cli.run("claude-code", session, **kwargs)
    assert (again.imported, again.already_imported) == (0, 2)
    assert rows(memory_dir) == before


# ─── Codex ──────────────────────────────────────────────────────────────────

def test_codex_reads_typed_messages_and_ignores_injected_context_and_tools(tmp_path):
    session = codex_session(tmp_path / "2026" / "04" / "02" / "rollout-2026-04-02T09-00-00-abc.jsonl")
    found, _ = records_of(codex_records, tmp_path)
    assert [r.text for r in found] == ["Please add pagination to the ledger list endpoint."]
    assert found[0].project == "ledger-api"
    assert found[0].source_ref.startswith("codex:019a-codex-session:")
    assert session.exists()
    with_assistant, _ = records_of(codex_records, session, include_assistant=True)
    assert [r.text for r in with_assistant][-1] == "Pagination now uses a cursor parameter on the list endpoint."
    assert all(TOOL_RESULT_MARKER not in r.text and "thinking" not in r.text for r in with_assistant)


def test_codex_legacy_layout(tmp_path):
    legacy = jsonl(tmp_path / "rollout-legacy.jsonl", [
        {"id": "legacy-1", "timestamp": "2025-08-01T00:00:00Z", "instructions": "x"},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Legacy layout question text"}]},
        {"type": "function_call", "name": "shell", "arguments": "{}"},
    ])
    found, _ = records_of(codex_records, legacy)
    assert [r.text for r in found] == ["Legacy layout question text"]
    assert found[0].project is None


def test_codex_import_end_to_end(tmp_path, memory_dir):
    session = codex_session(tmp_path / "rollout-x.jsonl")
    stats = import_cli.run("codex", session, project="general", dry_run=False, include_assistant=False,
                           memory_dir=memory_dir, project_explicit=False)
    assert stats.imported == 1
    assert [row["content"] for row in rows(memory_dir, "project=?", ("ledger-api",))] == [
        "Please add pagination to the ledger list endpoint."]


# ─── generic records ────────────────────────────────────────────────────────

def test_jsonl_records_unknown_fields_and_bad_lines(tmp_path):
    path = tmp_path / "notes.jsonl"
    path.write_text("\n".join([
        json.dumps({"content": "Use cursor pagination for list endpoints", "type": "decision", "project": "api",
                    "tags": ["Paging", "api"], "created_at": "2026-01-02T03:04:05Z", "owner": "sam"}),
        "{not json",
        json.dumps({"type": "fact"}),
        json.dumps({"content": "Bad type record here", "type": "opinion"}),
        json.dumps({"content": "Bad time record here", "created_at": "yesterday-ish"}),
        json.dumps(["list", "row"]),
        json.dumps({"content": "   "}),
        json.dumps({"content": "Plain record without extras"}),
    ]) + "\n", encoding="utf-8")
    found, stats = records_of(jsonl_records, path)
    assert [r.text for r in found] == ["Use cursor pagination for list endpoints", "Plain record without extras"]
    first = found[0]
    assert (first.knowledge_type, first.project) == ("decision", "api")
    assert first.tags == ("import-jsonl", "paging", "api")
    assert first.occurred_at.isoformat().startswith("2026-01-02T03:04:05")
    assert found[1].knowledge_type == "fact" and found[1].project is None
    assert stats.bad_rows == 5 and stats.skipped_empty == 1
    assert stats.ignored_columns == ["owner"] and stats.ignored_values == 1
    reported = " | ".join(stats.warnings)
    for line in ("line 2", "line 3", "line 4", "line 5", "line 6"):
        assert line in reported


def test_json_array_and_records_container(tmp_path):
    array = tmp_path / "a.json"
    array.write_text(json.dumps([{"content": "First record in an array"}, 5, {"nope": 1}]), encoding="utf-8")
    found, stats = records_of(json_records, array)
    assert [r.text for r in found] == ["First record in an array"]
    assert stats.bad_rows == 2 and "record 2" in stats.warnings[0] and "record 3" in stats.warnings[1]
    wrapped = tmp_path / "b.json"
    wrapped.write_text(json.dumps({"records": [{"content": "Wrapped record text"}]}), encoding="utf-8")
    assert [r.text for r in records_of(json_records, wrapped)[0]] == ["Wrapped record text"]


def test_csv_records_columns_bad_rows_and_multiline_cells(tmp_path):
    path = tmp_path / "r.csv"
    path.write_text(
        "Content,type,project,tags,created_at,extra\n"
        '"Line one\nline two of a cell",lesson,api,"a;b",2026-02-01T00:00:00Z,x\n'
        "Bad type cell,mystery,api,,,\n"
        "Too many cells,fact,api,,,,surplus,more\n"
        "Plain csv record,,,,,\n", encoding="utf-8", newline="\n")
    found, stats = records_of(csv_records, path)
    assert [r.text for r in found] == ["Line one\nline two of a cell", "Plain csv record"]
    assert found[0].tags == ("import-csv", "a", "b") and found[0].knowledge_type == "lesson"
    assert stats.bad_rows == 2
    assert "line 4" in stats.warnings[0] and "line 5" in stats.warnings[1]
    assert stats.ignored_columns == ["extra"] and stats.ignored_values == 1


def test_csv_without_content_column_is_a_format_error(tmp_path):
    path = tmp_path / "r.csv"
    path.write_text("text,type\nhello there friend,fact\n", encoding="utf-8")
    with pytest.raises(ImportFormatError, match="content"):
        records_of(csv_records, path)


def test_generic_import_end_to_end_with_per_record_projects(tmp_path, memory_dir):
    path = tmp_path / "n.jsonl"
    path.write_text("\n".join([
        json.dumps({"content": "Billing uses idempotency keys on every charge", "project": "billing",
                    "type": "convention"}),
        json.dumps({"content": f"Secret in a record {API_KEY} should vanish", "project": "billing"}),
        "garbage",
        json.dumps({"content": "Record without any project falls back"}),
    ]) + "\n", encoding="utf-8")
    stats = import_cli.run("jsonl", path, project="general", dry_run=False, include_assistant=False,
                           memory_dir=memory_dir, project_explicit=False)
    assert (stats.imported, stats.bad_rows, stats.redacted) == (3, 1, 1)
    assert len(rows(memory_dir, "project=?", ("billing",))) == 2
    assert len(rows(memory_dir, "project=?", ("general",))) == 1
    assert API_KEY not in json.dumps([dict(row) for row in rows(memory_dir)])


# ─── preview guard ──────────────────────────────────────────────────────────

def run_main(capsys, *args: str) -> tuple[int, str, str]:
    code = import_cli.main(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_dry_run_json_prints_a_preview_id_and_is_stable(tmp_path, memory_dir, capsys):
    session = claude_code_session(tmp_path / "s.jsonl")
    args = ("claude-code", str(session), "--dry-run", "--json", "--quiet", "--memory-dir", str(memory_dir))
    code, out, _ = run_main(capsys, *args)
    first = json.loads(out)
    assert code == 0 and "\n" not in out.strip()
    assert len(first["preview_id"]) == 16 and first["would_import"] == 2
    assert json.loads(run_main(capsys, *args)[1])["preview_id"] == first["preview_id"]


def test_changed_source_between_preview_and_save_is_refused_and_nothing_is_written(tmp_path, memory_dir, capsys):
    session = claude_code_session(tmp_path / "s.jsonl")
    base = ("claude-code", str(session), "--quiet", "--memory-dir", str(memory_dir))
    preview = json.loads(run_main(capsys, *base, "--dry-run", "--json")[1])["preview_id"]
    with session.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(cc_entry("user", "A new question typed after the preview was made")) + "\n")
    code, out, err = run_main(capsys, *base, "--expect-preview", preview)
    assert code == import_cli.EXIT_PREVIEW_MISMATCH and out == ""
    assert "preview" in err and not (memory_dir / "memory.db").exists()
    assert rows(memory_dir) == []


def test_matching_preview_imports_and_a_mismatch_leaves_an_existing_database_unchanged(tmp_path, memory_dir, capsys):
    session = claude_code_session(tmp_path / "s.jsonl")
    base = ("claude-code", str(session), "--quiet", "--memory-dir", str(memory_dir))
    preview = json.loads(run_main(capsys, *base, "--dry-run", "--json")[1])["preview_id"]
    code, out, _ = run_main(capsys, *base, "--expect-preview", preview)
    assert code == 0 and json.loads(out)["imported"] == 2 and json.loads(out)["preview_id"] == preview
    before = rows(memory_dir)
    code, _, _ = run_main(capsys, *base, "--expect-preview", "0" * 16)
    assert code == import_cli.EXIT_PREVIEW_MISMATCH and rows(memory_dir) == before


def test_preview_id_depends_on_project_choice_and_assistant_flag(tmp_path, memory_dir, capsys):
    session = claude_code_session(tmp_path / "s.jsonl")
    base = ("claude-code", str(session), "--dry-run", "--json", "--quiet", "--memory-dir", str(memory_dir))
    ids = {json.loads(run_main(capsys, *base, *extra)[1])["preview_id"]
           for extra in ((), ("--project", "other"), ("--include-assistant",))}
    assert len(ids) == 3


def test_directory_kinds_and_file_kinds_validate_the_path(tmp_path, memory_dir, capsys):
    claude_code_session(tmp_path / "d" / "s.jsonl")
    assert run_main(capsys, "claude-code", str(tmp_path / "d"), "--dry-run", "--quiet",
                    "--memory-dir", str(memory_dir))[0] == 0
    assert run_main(capsys, "jsonl", str(tmp_path / "d"), "--dry-run", "--quiet",
                    "--memory-dir", str(memory_dir))[0] == import_cli.EXIT_USAGE
