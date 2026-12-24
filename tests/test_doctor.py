"""`tam doctor`: seeded faults are reported exactly, safe fixes repair them, secrets never reach the output."""
from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from doctor import checks as doctor_checks  # noqa: E402
from doctor import cli as doctor_cli  # noqa: E402
from doctor.model import Check, Context, Fix, ok  # noqa: E402
from tam_daemon.registry import DaemonPaths, FileLock  # noqa: E402

GIB = 1024 ** 3
VERSION = "15.0.3"
SECRET = "SECRET-VALUE-must-never-print-0123456789"
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")


def stamp(delta: timedelta = timedelta()) -> str:
    return (NOW - delta).strftime("%Y-%m-%dT%H:%M:%SZ")


QUEUE_DDL = (
    "CREATE TABLE {t} (id INTEGER PRIMARY KEY AUTOINCREMENT, knowledge_id INTEGER NOT NULL, status TEXT NOT NULL "
    "DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, created_at TEXT NOT NULL, "
    "claimed_at TEXT, processed_at TEXT, UNIQUE(knowledge_id, status))")


def seed_database(memory: Path, applied: tuple[str, ...] = ("001", "002")) -> Path:
    path = memory / "memory.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE migrations (version TEXT PRIMARY KEY, description TEXT, applied_at TEXT)")
        db.executemany("INSERT INTO migrations VALUES (?, 'x', 'y')", [(v,) for v in applied])
        for table in ("triple_extraction_queue", "deep_enrichment_queue", "representations_queue"):
            db.execute(QUEUE_DDL.format(t=table))
        db.execute("CREATE TABLE embedding_pending (knowledge_id INTEGER PRIMARY KEY, status TEXT, created_at TEXT, "
                   "next_attempt_at TEXT, attempts INTEGER DEFAULT 0, last_error TEXT, updated_at TEXT)")
        db.execute("CREATE TABLE write_intents (id INTEGER PRIMARY KEY, status TEXT, created_at TEXT)")
        db.execute("INSERT INTO triple_extraction_queue (knowledge_id, status, created_at) VALUES (1,'done',?)",
                   (stamp(),))
        db.commit()
    path.chmod(0o600)
    return path


def queue_rows(memory: Path, table: str, rows: list[tuple[int, str, str, str | None]]) -> None:
    with closing(sqlite3.connect(memory / "memory.db")) as db:
        db.executemany(f"INSERT INTO {table} (knowledge_id, status, created_at, claimed_at) VALUES (?,?,?,?)", rows)
        db.commit()


class Install:
    """A healthy fake install under tmp_path; tests break one thing at a time."""

    def __init__(self, tmp_path: Path):
        self.home = tmp_path / "home"
        self.memory = self.home / ".tam"
        self.root = tmp_path / "install"
        self.migrations = tmp_path / "migrations"
        self.cache = tmp_path / "models"
        for directory in (self.home, self.memory, self.root / "hooks", self.migrations, self.cache):
            directory.mkdir(parents=True)
        for name in ("001_a.sql", "002_b.sql"):
            (self.migrations / name).write_text("-- x\n", encoding="utf-8")
        seed_database(self.memory)
        self.script = self.home / ".claude" / "hooks" / "session-start.sh"
        (self.root / "hooks" / "session-start.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        self.script.parent.mkdir(parents=True)
        self.script.write_text("#!/bin/sh\n", encoding="utf-8")
        self.script.chmod(0o755)
        self.write_hook_settings(str(self.script))
        self.program = tmp_path / "bin" / "total-agent-memory"
        self.program.parent.mkdir()
        self.program.write_text("#!/bin/sh\n", encoding="utf-8")
        self.program.chmod(0o755)
        self.write_mcp_config(str(self.program))
        token = self.memory / "state" / "http-token"
        token.parent.mkdir()
        token.write_text(SECRET, encoding="utf-8")
        token.chmod(0o600)
        self.token = token
        self.paths = DaemonPaths.for_memory_dir(self.memory)
        self.daemon_lock: FileLock | None = None
        self.start_daemon()
        agents = self.home / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        for job in doctor_checks.SCHEDULED_JOBS:
            (agents / f"com.claude.memory.{job}.plist").write_text("<plist>--min-mentions=3</plist>", encoding="utf-8")

    def write_hook_settings(self, script: str) -> None:
        import shlex

        command = f"{shlex.quote(script)} --token={SECRET}"
        settings = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}}
        (self.home / ".claude" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

    def write_mcp_config(self, command: str) -> None:
        config = {"mcpServers": {"memory": {"command": command, "args": [], "env": {"API_KEY": SECRET}}}}
        (self.home / ".claude.json").write_text(json.dumps(config), encoding="utf-8")

    def start_daemon(self, version: str = VERSION) -> None:
        self.paths.ensure_root()
        record = {"pid": os.getpid(), "host": "127.0.0.1", "port": 49999, "version": version, "started_at": 1.0,
                  "memory_dir": str(self.memory), "python": sys.executable}
        self.paths.registry.write_text(json.dumps(record), encoding="utf-8")
        self.paths.token.write_text(SECRET, encoding="utf-8")
        self.paths.token.chmod(0o600)
        self.daemon_lock = FileLock(self.paths.lock)
        assert self.daemon_lock.try_acquire()

    def stop_daemon(self) -> None:
        if self.daemon_lock:
            self.daemon_lock.release()
            self.daemon_lock = None

    def ctx(self, **overrides) -> Context:
        values = dict(memory_dir=self.memory, home=self.home, system="Darwin",
                      environ={"TAM_MODEL_CACHE": str(self.cache), "PATH": os.environ.get("PATH", "")},
                      installed_version=VERSION, migrations_dir=self.migrations, install_root=self.root,
                      now=NOW.timestamp(), volatile_roots=(), free_bytes=lambda path: 10 * GIB,
                      run_command=lambda argv: (0, "enabled\n"), daemon_health=lambda endpoint: {"status": "ready"},
                      llm_available=lambda phase: True)
        values.update(overrides)
        return Context(**values)


@pytest.fixture
def install(tmp_path):
    fixture = Install(tmp_path)
    yield fixture
    fixture.stop_daemon()


def statuses(entries) -> dict[str, str]:
    return {entry.check.id: entry.result.status for entry in entries}


def problems(entries) -> set[str]:
    return {check_id for check_id, status in statuses(entries).items() if status in ("warn", "fail")}


def snapshot_tree(root: Path) -> dict[str, tuple[int, bytes | None]]:
    return {str(p): (stat.S_IMODE(p.stat().st_mode), p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*")) if p.name != "daemon.lock"}


@POSIX_ONLY
def test_healthy_install_reports_no_problem(install):
    entries = doctor_cli.run_checks(install.ctx())
    assert problems(entries) == set(), {e.check.id: e.result.message for e in entries}
    assert statuses(entries)["stored_secrets"] == "skipped"
    assert statuses(entries)["updates"] == "skipped"
    assert doctor_cli.exit_code(entries) == 0


@POSIX_ONLY
def test_seeded_faults_are_reported_exactly(install):
    install.write_hook_settings(str(install.home / ".claude" / "hooks" / "gone" / "session-start.sh"))
    install.token.chmod(0o644)
    queue_rows(install.memory, "triple_extraction_queue", [(10, "failed", stamp(timedelta(days=1)), None)])
    queue_rows(install.memory, "deep_enrichment_queue", [(11, "processing", stamp(timedelta(hours=3)),
                                                          stamp(timedelta(hours=3)))])
    install.stop_daemon()
    install.paths.registry.unlink()
    with closing(sqlite3.connect(install.memory / "memory.db")) as db:
        db.execute("DELETE FROM migrations WHERE version = '002'")
        db.commit()
    entries = doctor_cli.run_checks(install.ctx())
    assert problems(entries) == {"hooks", "secret_files", "queues", "daemon", "sqlite"}
    found = {e.check.id: e.result for e in entries}
    assert found["hooks"].status == "fail" and found["secret_files"].status == "fail"
    assert "tam daemon start" in (found["daemon"].fix.command or "") and "cold" in found["daemon"].message
    assert "1 failed" in found["queues"].message and "stuck" in found["queues"].message
    assert "tam queue retry triple_extraction" in found["queues"].fix.command
    assert "001" in found["sqlite"].message and "002" in found["sqlite"].message
    assert statuses(entries)["version"] == "skipped"
    assert doctor_cli.exit_code(entries) == 1


@POSIX_ONLY
def test_dry_run_with_fix_changes_nothing(install):
    install.token.chmod(0o644)
    install.script.chmod(0o644)
    before = snapshot_tree(install.home)
    entries = doctor_cli.run_checks(install.ctx(), fix=True, dry_run=True)
    assert snapshot_tree(install.home) == before
    assert {e.check.id for e in entries if e.fix_result and e.fix_result["dry_run"]} == {"secret_files", "hooks"}
    assert all(not e.fix_result["applied"] for e in entries if e.fix_result)


@POSIX_ONLY
def test_fix_repairs_the_safe_ones_and_a_second_run_is_clean(install):
    install.token.chmod(0o644)
    install.script.chmod(0o644)
    entries = doctor_cli.run_checks(install.ctx(), fix=True)
    assert all(e.fix_result["applied"] for e in entries if e.fix_result)
    assert stat.S_IMODE(install.token.stat().st_mode) == 0o600
    assert os.access(install.script, os.X_OK)
    assert problems(doctor_cli.run_checks(install.ctx())) == set()


@POSIX_ONLY
def test_fix_never_touches_unsafe_findings(install):
    stale = str(install.home / ".claude" / "hooks" / "gone" / "session-start.sh")
    install.write_hook_settings(stale)
    settings = (install.home / ".claude" / "settings.json").read_bytes()
    entries = doctor_cli.run_checks(install.ctx(), fix=True)
    hooks = next(e for e in entries if e.check.id == "hooks")
    assert hooks.result.status == "fail" and hooks.fix_result is None
    assert (install.home / ".claude" / "settings.json").read_bytes() == settings


def test_fix_creates_a_missing_memory_dir(tmp_path):
    memory = tmp_path / "fresh" / ".tam"
    ctx = Context(memory_dir=memory, home=tmp_path, system="Linux", environ={}, installed_version=VERSION,
                  migrations_dir=tmp_path, install_root=tmp_path, volatile_roots=(), free_bytes=lambda p: 10 * GIB)
    only = (Check("memory_dir", "Memory directory", doctor_checks.check_memory_dir),)
    assert doctor_cli.run_checks(ctx, only)[0].result.status == "fail"
    entries = doctor_cli.run_checks(ctx, only, fix=True)
    assert memory.is_dir() and entries[0].result.status == "ok"


@POSIX_ONLY
def test_json_report_is_valid_with_stable_keys(install, capsys):
    install.token.chmod(0o644)
    code = doctor_cli.main(["--json"], ctx=install.ctx())
    report = json.loads(capsys.readouterr().out)
    assert code == report["exit_code"] == 1
    assert set(report) == {"schema", "version", "memory_dir", "mode", "exit_code", "summary", "checks"}
    assert set(report["summary"]) == {"ok", "warn", "fail", "skipped"}
    assert [c["id"] for c in report["checks"]] == [
        "memory_dir", "sqlite", "version", "daemon", "hooks", "mcp", "secret_files", "model_cache", "llm",
        "queues", "scheduled_jobs", "stored_secrets", "updates"]
    for item in report["checks"]:
        assert set(item) == {"id", "title", "status", "message", "evidence", "fix", "fix_result"}
    token = next(c for c in report["checks"] if c["id"] == "secret_files")
    assert set(token["fix"]) == {"description", "command", "auto"} and token["fix"]["auto"] is True


@POSIX_ONLY
def test_no_secret_value_reaches_any_output(install, capsys):
    install.token.chmod(0o644)
    install.write_mcp_config(str(install.home / "missing" / "program"))
    queue_rows(install.memory, "triple_extraction_queue", [(10, "failed", stamp(), None)])
    for flags in ([], ["--json"], ["--dry-run"]):
        doctor_cli.main(flags, ctx=install.ctx())
        assert SECRET not in capsys.readouterr().out


def test_a_crashing_check_becomes_a_failure_not_an_exception(install):
    def boom(ctx):
        raise RuntimeError(SECRET)

    entries = doctor_cli.run_checks(install.ctx(), (Check("boom", "Boom", boom), Check("fine", "Fine",
                                                                                      lambda ctx: ok("ok"))))
    assert statuses(entries) == {"boom": "fail", "fine": "ok"}
    assert SECRET not in entries[0].result.message


def test_the_cli_parses_flags_and_reports_the_mode(install, capsys):
    doctor_cli.main(["--dry-run", "--json"], ctx=install.ctx())
    assert json.loads(capsys.readouterr().out)["mode"] == "dry-run"
    doctor_cli.main(["--fix", "--json"], ctx=install.ctx())
    assert json.loads(capsys.readouterr().out)["mode"] == "fix"


# memory dir ------------------------------------------------------------------------------------------------------

def run_one(check_id: str, ctx: Context):
    check = next(c for c in doctor_checks.CHECKS if c.id == check_id)
    return doctor_cli.run_checks(ctx, (check,))[0].result


def test_memory_dir_in_a_volatile_path_warns(install):
    result = run_one("memory_dir", install.ctx(volatile_roots=(install.home.parent,)))
    assert result.status == "warn" and "temporary" in result.message


@pytest.mark.parametrize(("free", "status"), [(50 * 1024 ** 2, "fail"), (500 * 1024 ** 2, "warn"), (5 * GIB, "ok")])
def test_free_disk_thresholds(install, free, status):
    assert run_one("memory_dir", install.ctx(free_bytes=lambda path: free)).status == status


@POSIX_ONLY
@pytest.mark.skipif(os.name == "posix" and os.geteuid() == 0, reason="root ignores directory modes")
def test_unwritable_memory_dir_fails(install):
    install.memory.chmod(0o500)
    try:
        assert run_one("memory_dir", install.ctx()).status == "fail"
    finally:
        install.memory.chmod(0o700)


# sqlite ----------------------------------------------------------------------------------------------------------

def test_missing_database_is_skipped(install):
    (install.memory / "memory.db").unlink()
    assert run_one("sqlite", install.ctx()).status == "skipped"


def test_corrupt_database_fails_quick_check(install):
    path = install.memory / "memory.db"
    data = bytearray(path.read_bytes())
    for offset in range(4096, len(data), 7):
        data[offset] = 0xFF
    path.write_bytes(bytes(data) + b"\xff" * 8192)
    assert run_one("sqlite", install.ctx()).status == "fail"


def test_a_database_newer_than_the_code_fails(install):
    (install.migrations / "002_b.sql").unlink()
    result = run_one("sqlite", install.ctx())
    assert result.status == "fail" and "newer" in result.message


def test_a_large_wal_warns(install, monkeypatch):
    monkeypatch.setattr(doctor_checks, "WAL_WARN_BYTES", 10)
    (install.memory / "memory.db-wal").write_bytes(b"x" * 4096)
    result = run_one("sqlite", install.ctx())
    assert result.status == "warn" and "WAL" in result.message


# daemon + version ------------------------------------------------------------------------------------------------

def test_a_stale_daemon_registry_is_reported_as_not_running(install):
    install.stop_daemon()
    result = run_one("daemon", install.ctx())
    assert result.status == "warn" and "stale" in result.message and result.fix.command == "tam daemon start"


def test_an_unreachable_daemon_warns(install):
    result = run_one("daemon", install.ctx(daemon_health=lambda endpoint: None))
    assert result.status == "warn" and "does not answer" in result.message


def test_a_daemon_on_old_code_is_reported(install):
    install.stop_daemon()
    install.start_daemon(version="15.0.2")
    result = run_one("version", install.ctx())
    assert result.status == "warn" and "15.0.2" in result.message and result.fix.command == "tam daemon restart"


def test_a_malformed_registry_is_a_warning(install):
    install.paths.registry.write_text("{not json", encoding="utf-8")
    assert run_one("daemon", install.ctx()).status == "warn"


# hooks -----------------------------------------------------------------------------------------------------------

def test_no_claude_settings_skips_hooks(install):
    (install.home / ".claude" / "settings.json").unlink()
    assert run_one("hooks", install.ctx()).status == "skipped"


def test_invalid_settings_json_warns_without_echoing_it(install):
    (install.home / ".claude" / "settings.json").write_text(f"{{{SECRET}", encoding="utf-8")
    result = run_one("hooks", install.ctx())
    assert result.status == "warn" and SECRET not in result.message


def test_windows_hook_commands_use_the_file_argument(install):
    script = install.home / ".claude" / "hooks" / "session-start.ps1"
    script.write_text("x", encoding="utf-8")
    (install.root / "hooks" / "session-start.ps1").write_text("x", encoding="utf-8")
    command = f'powershell -ExecutionPolicy Bypass -NoProfile -File "{script}"'
    settings = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": command}]}]}}
    (install.home / ".claude" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    assert run_one("hooks", install.ctx(system="Windows")).status == "ok"
    script.unlink()
    assert run_one("hooks", install.ctx(system="Windows")).status == "fail"


def test_plugin_variable_hooks_are_not_inspected(install):
    command = '"${CLAUDE_PLUGIN_ROOT}/hooks/session-start.sh"'
    settings = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": command}]}]}}
    (install.home / ".claude" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    assert run_one("hooks", install.ctx()).status == "skipped"


# MCP -------------------------------------------------------------------------------------------------------------

def test_mcp_command_that_no_longer_exists_fails(install):
    install.write_mcp_config(str(install.home / "gone" / "total-agent-memory"))
    result = run_one("mcp", install.ctx())
    assert result.status == "fail" and result.evidence["broken"]["claude-code"].startswith("command not found")
    assert SECRET not in json.dumps(dict(result.evidence))


def test_mcp_script_argument_that_no_longer_exists_fails(install):
    config = {"mcpServers": {"memory": {"command": sys.executable, "args": [str(install.home / "gone" / "server.py")]}}}
    (install.home / ".claude.json").write_text(json.dumps(config), encoding="utf-8")
    assert run_one("mcp", install.ctx()).status == "fail"


def test_mcp_unparsable_config_warns(install):
    (install.home / ".claude.json").write_text("{broken", encoding="utf-8")
    result = run_one("mcp", install.ctx())
    assert result.status == "warn" and "claude-code" in result.message


def test_mcp_without_any_registration_warns(install):
    (install.home / ".claude.json").unlink()
    assert run_one("mcp", install.ctx()).status == "warn"


# secret files ----------------------------------------------------------------------------------------------------

def test_file_modes_are_not_checked_on_windows(install):
    assert run_one("secret_files", install.ctx(system="Windows")).status == "skipped"


@POSIX_ONLY
def test_an_exposed_database_alone_is_a_warning(install):
    (install.memory / "memory.db").chmod(0o644)
    assert run_one("secret_files", install.ctx()).status == "warn"


# model cache, llm ------------------------------------------------------------------------------------------------

def test_unset_model_cache_warns_with_the_variable_to_set(install):
    result = run_one("model_cache", install.ctx(environ={}))
    assert result.status == "warn" and "TAM_MODEL_CACHE" in result.fix.command


def test_model_cache_in_a_temp_dir_warns(install):
    result = run_one("model_cache", install.ctx(volatile_roots=(install.cache.parent,)))
    assert result.status == "warn"


def test_remote_embedding_provider_skips_the_model_cache(install):
    assert run_one("model_cache", install.ctx(environ={"MEMORY_EMBED_PROVIDER": "openai"})).status == "skipped"


def test_missing_llm_is_information_not_an_error(install):
    result = run_one("llm", install.ctx(llm_available=lambda phase: phase == "enrich"))
    assert result.status == "ok" and "triple" in result.message and "off" in result.message


def test_a_provider_error_counts_as_no_llm(install):
    def broken(phase):
        raise RuntimeError("boom")

    assert run_one("llm", install.ctx(llm_available=broken)).evidence == {"triple": False, "enrich": False}


# queues ----------------------------------------------------------------------------------------------------------

def test_old_backlog_warns_and_recent_does_not(install):
    queue_rows(install.memory, "representations_queue", [(1, "pending", stamp(timedelta(days=1)), None)])
    assert run_one("queues", install.ctx()).status == "ok"
    queue_rows(install.memory, "representations_queue", [(2, "pending", stamp(timedelta(days=30)), None)])
    result = run_one("queues", install.ctx())
    assert result.status == "warn" and "30 days" in result.message


def test_fresh_processing_rows_are_not_stuck(install):
    queue_rows(install.memory, "deep_enrichment_queue", [(1, "processing", stamp(), stamp(timedelta(minutes=1)))])
    assert run_one("queues", install.ctx()).status == "ok"


def test_extract_queue_files_are_counted_and_aged(install):
    directory = install.memory / "extract-queue"
    directory.mkdir()
    old = directory / "pending-tool-obs-s-1.json"
    old.write_text("{}", encoding="utf-8")
    os.utime(old, (NOW.timestamp() - 40 * 86400,) * 2)
    result = run_one("queues", install.ctx())
    assert result.status == "warn" and "hook extract-queue files" in result.message
    assert result.evidence["hook_extract_queue"]["counts"] == {"pending": 1}


def test_failed_embeddings_and_outbox_rows_are_listed(install):
    with closing(sqlite3.connect(install.memory / "memory.db")) as db:
        db.execute("INSERT INTO embedding_pending (knowledge_id, status, created_at) VALUES (1, 'failed', ?)",
                   (stamp(),))
        db.execute("INSERT INTO write_intents (status, created_at) VALUES ('failed', ?)", (stamp(),))
        db.commit()
    result = run_one("queues", install.ctx())
    assert "embedding backlog: 1 failed" in result.message and "write intents (outbox): 1 failed" in result.message
    assert result.fix.command == "tam queue retry embedding"


# scheduled jobs --------------------------------------------------------------------------------------------------

def test_both_launch_agent_label_families_count(install):
    agents = install.home / "Library" / "LaunchAgents"
    (agents / "com.claude.memory.check-updates.plist").rename(agents / "com.total-agent-memory.check-updates.plist")
    assert run_one("scheduled_jobs", install.ctx()).status == "ok"


def test_a_missing_job_warns(install):
    (install.home / "Library" / "LaunchAgents" / "com.claude.memory.reflection.plist").unlink()
    result = run_one("scheduled_jobs", install.ctx())
    assert result.status == "warn" and "reflection" in result.message


def test_old_orphan_backfill_argument_is_informational(install):
    plist = install.home / "Library" / "LaunchAgents" / "com.claude.memory.orphan-backfill.plist"
    plist.write_text("<string>--min-mentions=1</string>", encoding="utf-8")
    result = run_one("scheduled_jobs", install.ctx())
    assert result.status == "ok" and "--min-mentions=1" in result.message
    assert result.evidence["orphan_backfill_min_mentions_1"] is True
    plist.write_text("<string>--min-mentions=10</string>", encoding="utf-8")
    assert run_one("scheduled_jobs", install.ctx()).evidence["orphan_backfill_min_mentions_1"] is False


def test_no_jobs_at_all_is_skipped(install):
    for plist in (install.home / "Library" / "LaunchAgents").glob("*.plist"):
        plist.unlink()
    assert run_one("scheduled_jobs", install.ctx()).status == "skipped"


def test_systemd_user_timers_are_found(install):
    units = install.home / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    for job in ("orphan-backfill", "check-updates"):
        (units / f"claude-memory-{job}.timer").write_text("[Timer]", encoding="utf-8")
    (units / "claude-memory-orphan-backfill.service").write_text("ExecStart=x --min-mentions=1 --limit=5",
                                                                 encoding="utf-8")
    (units / "claude-memory-reflection.path").write_text("[Path]", encoding="utf-8")
    result = run_one("scheduled_jobs", install.ctx(system="Linux"))
    assert result.status == "ok" and result.evidence["orphan_backfill_min_mentions_1"] is True


def test_windows_tasks_come_from_schtasks(install):
    asked = []

    def schtasks(argv):
        asked.append(argv[3])
        return (0 if argv[3].endswith("check-updates") else 1), ""

    result = run_one("scheduled_jobs", install.ctx(system="Windows", run_command=schtasks))
    assert result.status == "warn" and "total-agent-memory-reflection" in asked
    assert result.evidence["found"] == ["check-updates"]


def test_unknown_platforms_skip_scheduled_jobs(install):
    assert run_one("scheduled_jobs", install.ctx(system="FreeBSD")).status == "skipped"


# stored secrets (opt-in) -----------------------------------------------------------------------------------------

def test_stored_secrets_scan_is_opt_in_and_reports_counts_only(install):
    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0" * 2
    with closing(sqlite3.connect(install.memory / "memory.db")) as db:
        db.execute("CREATE TABLE knowledge (id INTEGER PRIMARY KEY, content TEXT)")
        db.execute("INSERT INTO knowledge (content) VALUES (?)", (f"deploy with {token}",))
        db.commit()
    assert run_one("stored_secrets", install.ctx()).status == "skipped"
    result = run_one("stored_secrets", install.ctx(scan_secrets=True))
    assert result.status == "warn" and result.fix.command == "tam redact-existing --apply"
    assert result.evidence["rows"] == 1 and token not in json.dumps(dict(result.evidence)) + result.message


def test_clean_store_passes_the_secret_scan(install):
    assert run_one("stored_secrets", install.ctx(scan_secrets=True)).status == "ok"


# updates ---------------------------------------------------------------------------------------------------------

@dataclasses.dataclass
class FakeRelease:
    version: str


def test_updates_without_the_flag_never_call_the_lookup(install):
    calls = []
    ctx = install.ctx(release_lookup=lambda: calls.append(1))
    assert run_one("updates", ctx).status == "skipped" and calls == []


def test_updates_flag_compares_versions(install):
    newer = run_one("updates", install.ctx(check_updates=True, release_lookup=lambda: FakeRelease("15.1.0")))
    assert newer.status == "warn" and "15.1.0" in newer.message and newer.fix.command
    same = run_one("updates", install.ctx(check_updates=True, release_lookup=lambda: FakeRelease(VERSION)))
    assert same.status == "ok"
    offline = run_one("updates", install.ctx(check_updates=True, release_lookup=lambda: None))
    assert offline.status == "warn"


def test_updates_shows_the_last_scheduled_result_without_the_network(install):
    status = install.memory / "update-status.json"
    status.write_text(json.dumps({"last_result": "failed", "message": "pip exited with 1"}), encoding="utf-8")
    assert run_one("updates", install.ctx()).status == "warn"
    status.write_text(json.dumps({"last_result": "available", "update_available": True, "latest": "15.1.0",
                                  "checked_at": "2026-12-20T00:00:00Z"}), encoding="utf-8")
    assert run_one("updates", install.ctx()).status == "warn"
    status.write_text(json.dumps({"last_result": "up-to-date", "checked_at": "2026-12-20T00:00:00Z"}),
                      encoding="utf-8")
    assert run_one("updates", install.ctx()).status == "ok"


def test_fix_dataclass_is_auto_only_with_an_apply_callable():
    assert Fix("x", command="y").auto is False
    assert Fix("x", apply=lambda: "done").auto is True
