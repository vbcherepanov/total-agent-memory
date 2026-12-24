"""Client config writes are previewable, backed up, verified and never overwrite a file that does not parse.

Every test runs against a fake HOME in tmp_path; nothing reads or writes the real client configs.
"""
from __future__ import annotations

import io
import json
import os
import platform
import stat
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from setup_wizard import clients, safe_write
from setup_wizard.cli import main as wizard_main
from setup_wizard.register import main as register_main
from setup_wizard.safe_write import BACKUP_INFIX, MAX_BACKUPS, list_backups

posix_modes = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")

COMMAND = "/opt/tam/bin/total-agent-memory"
OTHER_SERVER = {"command": "gh-mcp", "args": ["--x"]}

# client id -> (original config text, how to read the other servers back)
SEEDS = {
    "claude-code": json.dumps({"theme": "dark", "mcpServers": {"github": OTHER_SERVER}}, indent=2) + "\n",
    "claude-desktop": json.dumps({"theme": "dark", "mcpServers": {"github": OTHER_SERVER}}, indent=2) + "\n",
    "cursor": json.dumps({"theme": "dark", "mcpServers": {"github": OTHER_SERVER}}, indent=2) + "\n",
    "windsurf": json.dumps({"theme": "dark", "mcpServers": {"github": OTHER_SERVER}}, indent=2) + "\n",
    "gemini-cli": json.dumps({"theme": "dark", "mcpServers": {"github": OTHER_SERVER}}, indent=2) + "\n",
    "cline": json.dumps({"theme": "dark", "mcpServers": {"github": OTHER_SERVER}}, indent=2) + "\n",
    "opencode": json.dumps({"theme": "dark", "mcp": {"github": {"type": "local", "command": ["gh"]}}}, indent=2) + "\n",
    "codex": 'model = "gpt-5"\n\n[mcp_servers.github]\ncommand = "gh-mcp"\nargs = ["--x"]\n',
    "continue": json.dumps({"name": "old", "version": "0", "mcpServers": []}, indent=2) + "\n",
    "aider": "model: gpt-4.1\n",
}
JSON_CLIENTS = [c for c in SEEDS if clients.BY_ID[c].format in ("mcp-json", "opencode-json")]


def host_for(home: Path) -> clients.Host:
    return clients.Host(home, platform.system(), {"XDG_CONFIG_HOME": str(home / ".config")}, lambda _b: None)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


def config_of(home: Path, client_id: str) -> Path:
    return clients.BY_ID[client_id].config(host_for(home))


def seed(home: Path, client_id: str, text: str | None = None, mode: int = 0o644) -> Path:
    path = config_of(home, client_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SEEDS[client_id] if text is None else text, encoding="utf-8")
    path.chmod(mode)
    return path


def run(home: Path, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    environ = {"TAM_MEMORY_DIR": str(home / ".tam")}
    real_stderr, sys.stderr = sys.stderr, err
    try:
        code = register_main([*argv, "--no-hooks", "--no-skills"], environ=environ, host=host_for(home), out=out)
    finally:
        sys.stderr = real_stderr
    return code, out.getvalue(), err.getvalue()


def register_args(client_id: str, *extra: str) -> list[str]:
    return ["--client", client_id, "--command", COMMAND, *extra]


def snapshot(path: Path) -> tuple[bytes, int]:
    return path.read_bytes(), path.stat().st_mtime_ns


def others_survive(home: Path, client_id: str) -> None:
    path = config_of(home, client_id)
    fmt = clients.BY_ID[client_id].format
    if fmt == "codex-toml":
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        assert data["model"] == "gpt-5" and data["mcp_servers"]["github"] == {"command": "gh-mcp", "args": ["--x"]}
    elif fmt == "mcp-json":
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["theme"] == "dark" and data["mcpServers"]["github"] == OTHER_SERVER
    elif fmt == "opencode-json":
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["theme"] == "dark" and data["mcp"]["github"] == {"type": "local", "command": ["gh"]}
    elif fmt == "aider-read":
        assert path.read_text(encoding="utf-8").startswith("model: gpt-4.1\n")


@pytest.mark.parametrize("client_id", list(SEEDS))
def test_dry_run_leaves_the_file_untouched_and_names_the_entry(home, client_id):
    path = seed(home, client_id)
    before = snapshot(path)
    code, out, _err = run(home, *register_args(client_id), "--dry-run")
    assert code == 0, out
    assert snapshot(path) == before
    assert str(path) in out and "would" in out and "DRY-RUN" in out
    assert list_backups(path) == []
    assert not (home / ".tam" / "setup.json").exists()


@pytest.mark.parametrize("client_id", list(SEEDS))
def test_dry_run_creates_nothing_when_the_config_does_not_exist(home, client_id):
    code, out, _err = run(home, *register_args(client_id), "--dry-run")
    assert code == 0, out
    assert not config_of(home, client_id).exists()
    assert "would add" in out


@pytest.mark.parametrize("client_id", list(SEEDS))
def test_real_run_keeps_an_identical_backup_and_prints_its_path(home, client_id):
    path = seed(home, client_id)
    original = path.read_bytes()
    code, out, _err = run(home, *register_args(client_id))
    assert code == 0, out
    (backup,) = list_backups(path)
    assert backup.read_bytes() == original
    assert backup.name.startswith(path.name + BACKUP_INFIX)
    assert str(backup) in out
    assert path.read_bytes() != original
    others_survive(home, client_id)


@pytest.mark.parametrize("client_id", JSON_CLIENTS)
def test_the_entry_and_the_unrelated_keys_are_both_in_the_result(home, client_id):
    seed(home, client_id)
    assert run(home, *register_args(client_id))[0] == 0
    data = json.loads(config_of(home, client_id).read_text(encoding="utf-8"))
    servers = data["mcp" if client_id == "opencode" else "mcpServers"]
    memory = servers["memory"]
    assert (memory["command"] if client_id != "opencode" else memory["command"][0]) == COMMAND
    assert "github" in servers and data["theme"] == "dark"


@pytest.mark.parametrize("client_id", ["cursor", "opencode", "codex", "continue"])
def test_a_config_that_does_not_parse_is_refused_and_the_other_clients_still_run(home, client_id):
    broken = seed(home, client_id, "{ not json" if client_id != "codex" else "[mcp_servers\nbroken = ")
    good = seed(home, "gemini-cli")
    before = broken.read_bytes()
    code, out, err = run(home, "--client", client_id, "--client", "gemini-cli", "--command", COMMAND)
    assert code != 0
    assert broken.read_bytes() == before and list_backups(broken) == []
    assert str(broken) in err and ("not valid" in err)
    assert COMMAND in good.read_text(encoding="utf-8")
    assert len(list_backups(good)) == 1
    assert "registered for Gemini CLI" in out


def test_refused_config_is_also_reported_by_a_dry_run_with_a_failing_exit_code(home):
    broken = seed(home, "cursor", "{ not json")
    code, out, err = run(home, *register_args("cursor"), "--dry-run")
    assert code != 0 and "not valid JSON" in err and "would" not in out
    assert broken.read_text(encoding="utf-8") == "{ not json"


@pytest.mark.parametrize("client_id", list(SEEDS))
def test_an_identical_rerun_writes_nothing_and_makes_no_backup(home, client_id):
    path = seed(home, client_id)
    assert run(home, *register_args(client_id))[0] == 0
    after_first = snapshot(path)
    backups = list_backups(path)
    code, out, _err = run(home, *register_args(client_id))
    assert code == 0, out
    assert snapshot(path) == after_first
    assert list_backups(path) == backups
    assert "already up to date" in out
    code, out, _err = run(home, *register_args(client_id), "--dry-run")
    assert "nothing would be written" in out


def test_backups_are_rotated_to_the_newest_few(home):
    path = seed(home, "cursor")
    for index in range(MAX_BACKUPS + 3):
        run(home, "--client", "cursor", "--command", f"{COMMAND}-{index}")
    backups = list_backups(path)
    assert len(backups) == MAX_BACKUPS
    assert backups == sorted(backups, key=lambda p: p.name)
    contents = [json.loads(b.read_text(encoding="utf-8")).get("mcpServers", {}).get("memory", {}).get("command")
                for b in backups]
    assert contents == [f"{COMMAND}-{i}" for i in range(MAX_BACKUPS + 3 - MAX_BACKUPS - 1, MAX_BACKUPS + 2)]


def test_backups_on_one_clock_reading_do_not_collide(home):
    path = seed(home, "cursor")
    moment = datetime(2026, 1, 2, 3, 4, 5, 999999, tzinfo=UTC)
    first, second, third = (safe_write.make_backup(path, moment) for _ in range(3))
    assert len({first, second, third}) == 3
    assert safe_write.list_backups(path) == [first, second, third]
    assert first.name.endswith("20260102T030405999999Z") and second.name.endswith("20260102T030406000000Z")
    assert all(copy.read_bytes() == path.read_bytes() for copy in (first, second, third))


def test_rotation_ignores_files_that_are_not_tam_backups(home):
    path = seed(home, "cursor")
    stranger = path.with_name(path.name + ".bak")
    stranger.write_text("mine", encoding="utf-8")
    for index in range(MAX_BACKUPS + 2):
        safe_write.safe_replace(path, f'{{"n": {index}}}\n')
    assert len(list_backups(path)) == MAX_BACKUPS and stranger.read_text(encoding="utf-8") == "mine"


@posix_modes
@pytest.mark.parametrize("mode", [0o600, 0o640, 0o644])
def test_file_mode_is_preserved_on_the_config_and_on_the_backup(home, mode):
    path = seed(home, "claude-code", mode=mode)
    assert run(home, *register_args("claude-code"))[0] == 0
    (backup,) = list_backups(path)
    assert stat.S_IMODE(path.stat().st_mode) == mode
    assert stat.S_IMODE(backup.stat().st_mode) == mode


@posix_modes
def test_a_secret_carrying_config_never_gets_wider_than_it_was(home):
    path = seed(home, "claude-code", mode=0o600)
    code, _out, _err = run(home, *register_args("claude-code", "--env", "OPENAI_API_KEY=sk-test-123456"))
    assert code == 0
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert all(stat.S_IMODE(b.stat().st_mode) == 0o600 for b in list_backups(path))


@posix_modes
def test_a_new_config_with_a_secret_is_owner_only(home):
    code, _out, _err = run(home, *register_args("cursor", "--env", "OPENAI_API_KEY=sk-test-123456"))
    assert code == 0
    assert stat.S_IMODE(config_of(home, "cursor").stat().st_mode) == 0o600


def _corrupt_planned_text(monkeypatch, transform):
    """Make the first write put different text on disk than the verifier expects (the disk still equals what we wrote)."""
    real = clients.safe_replace
    calls: list[int] = []

    def corrupting(path, text, mode=None, verify=None):
        calls.append(1)
        return real(path, transform(text) if len(calls) == 1 else text, mode, verify)

    monkeypatch.setattr(clients, "safe_replace", corrupting)


@pytest.mark.parametrize("client_id", ["cursor", "codex"])
def test_a_failed_read_back_restores_the_original(home, monkeypatch, client_id):
    path = seed(home, client_id)
    original = path.read_bytes()
    _corrupt_planned_text(monkeypatch, lambda text: text.replace("github", "gitlab"))
    code, _out, err = run(home, *register_args(client_id))
    assert code != 0 and "did not read back" in err
    assert path.read_bytes() == original
    assert len(list_backups(path)) == 1


def test_a_missing_entry_after_the_write_is_a_failure_and_restores(home, monkeypatch):
    path = seed(home, "cursor")
    original = path.read_bytes()
    _corrupt_planned_text(monkeypatch, lambda _text: json.dumps({"theme": "dark", "mcpServers": {"github": OTHER_SERVER}}))
    code, _out, err = run(home, *register_args("cursor"))
    assert code != 0 and "expected command" in err
    assert path.read_bytes() == original


def test_a_new_file_that_fails_verification_is_removed(home, monkeypatch):
    _corrupt_planned_text(monkeypatch, lambda _text: "{}")
    code, _out, _err = run(home, *register_args("cursor"))
    assert code != 0 and not config_of(home, "cursor").exists()


# --- unregister -------------------------------------------------------------------------------------------

def registered(home: Path, client_id: str) -> Path:
    path = seed(home, client_id)
    assert run(home, *register_args(client_id))[0] == 0
    for backup in list_backups(path):
        backup.unlink()
    return path


@pytest.mark.parametrize("client_id", list(SEEDS))
def test_unregister_dry_run_changes_nothing(home, client_id):
    path = registered(home, client_id)
    before = snapshot(path)
    code, out, _err = run(home, "--client", client_id, "--unregister", "--dry-run")
    assert code == 0 and "would remove" in out and str(path) in out
    assert snapshot(path) == before and list_backups(path) == []


@pytest.mark.parametrize("client_id", [c for c in SEEDS if c != "continue"])
def test_unregister_backs_up_and_keeps_everything_else(home, client_id):
    path = registered(home, client_id)
    original = path.read_bytes()
    code, out, _err = run(home, "--client", client_id, "--unregister")
    assert code == 0, out
    (backup,) = list_backups(path)
    assert backup.read_bytes() == original and str(backup) in out
    assert clients.current_entry(clients.BY_ID[client_id], host_for(home)) is None
    others_survive(home, client_id)


def test_unregister_of_a_continue_file_deletes_it_after_a_backup(home):
    path = registered(home, "continue")
    original = path.read_bytes()
    assert run(home, "--client", "continue", "--unregister")[0] == 0
    assert not path.exists()
    (backup,) = list_backups(path)
    assert backup.read_bytes() == original


def test_unregister_refuses_a_broken_config_and_continues(home):
    good = registered(home, "gemini-cli")
    broken = seed(home, "cursor", "{ not json")
    code, _out, err = run(home, "--client", "cursor", "--client", "gemini-cli", "--unregister")
    assert code != 0 and str(broken) in err
    assert broken.read_text(encoding="utf-8") == "{ not json"
    assert clients.current_entry(clients.BY_ID["gemini-cli"], host_for(home)) is None
    assert good.exists()


def test_unregister_when_nothing_is_registered_writes_nothing(home):
    path = seed(home, "cursor")
    before = snapshot(path)
    code, _out, _err = run(home, "--client", "cursor", "--unregister")
    assert code == 0 and snapshot(path) == before and list_backups(path) == []


# --- hooks in ~/.claude/settings.json -----------------------------------------------------------------------

def test_hook_settings_are_backed_up_and_user_hooks_survive(home):
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir()
    mine = {"matcher": "", "hooks": [{"type": "command", "command": "/usr/local/bin/mine"}]}
    settings.write_text(json.dumps({"model": "x", "hooks": {"SessionStart": [mine]}}), encoding="utf-8")
    original = settings.read_bytes()
    out, err = io.StringIO(), io.StringIO()
    argv = ["--client", "claude-code", "--command", COMMAND, "--no-skills", "--hooks"]
    environ = {"TAM_MEMORY_DIR": str(home / ".tam")}
    dry = register_main([*argv, "--dry-run"], environ=environ, host=host_for(home), out=out)
    assert dry == 0 and "would add hook entries" in out.getvalue() and settings.read_bytes() == original
    assert register_main(argv, environ=environ, host=host_for(home), out=out) == 0, err.getvalue()
    (backup,) = list_backups(settings)
    assert backup.read_bytes() == original
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["model"] == "x" and mine in data["hooks"]["SessionStart"]
    assert register_main(["--client", "claude-code", "--unregister"], environ=environ, host=host_for(home), out=out) == 0
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["hooks"] == {"SessionStart": [mine]} and data["model"] == "x"


# --- the wizard ----------------------------------------------------------------------------------------------

class World:
    def __init__(self, tmp_path: Path):
        self.home = tmp_path / "home"
        self.home.mkdir()
        (self.home / ".cursor").mkdir()
        self.env = {"HOME": str(self.home), "TAM_MEMORY_DIR": str(self.home / ".tam")}
        self.host = clients.Host(self.home, "Linux", self.env, lambda _b: None)

    def run(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        code = wizard_main(["--non-interactive", "--mode", "personal", "--clients", "cursor", "--llm", "none",
                            "--skip-verify", "--no-hooks", "--no-skills", *argv],
                           environ=self.env, host=self.host, out=out)
        return code, out.getvalue()


def test_wizard_dry_run_reports_the_entry_and_writes_nothing(tmp_path):
    world = World(tmp_path)
    config = world.home / ".cursor" / "mcp.json"
    config.write_text(SEEDS["cursor"], encoding="utf-8")
    before = snapshot(config)
    code, out = world.run("--dry-run")
    assert code == 0, out
    assert str(config) in out and "would replace server entry 'memory'" not in out and "would add" in out
    assert snapshot(config) == before and list_backups(config) == []
    assert not (world.home / ".tam" / "setup.json").exists()
    assert "nothing was written" in out


def test_wizard_real_run_backs_up_an_existing_config(tmp_path):
    world = World(tmp_path)
    config = world.home / ".cursor" / "mcp.json"
    config.write_text(SEEDS["cursor"], encoding="utf-8")
    code, out = world.run()
    assert code == 0, out
    (backup,) = list_backups(config)
    assert backup.read_text(encoding="utf-8") == SEEDS["cursor"] and str(backup) in out
    data = json.loads(config.read_text(encoding="utf-8"))
    assert data["mcpServers"]["github"] == OTHER_SERVER and data["theme"] == "dark"
    code, out = world.run("--dry-run")
    assert code == 0


def test_wizard_dry_run_with_a_broken_config_still_aborts_cleanly(tmp_path):
    world = World(tmp_path)
    config = world.home / ".cursor" / "mcp.json"
    config.write_text("{ nope", encoding="utf-8")
    code, out = world.run("--dry-run")
    assert code != 0 and "not valid JSON" in out
    assert config.read_text(encoding="utf-8") == "{ nope"


def test_the_backup_directory_is_the_config_directory(home):
    path = seed(home, "cursor")
    run(home, *register_args("cursor"))
    assert all(b.parent == path.parent for b in list_backups(path))
    assert not any(name.startswith("tmp") for name in os.listdir(path.parent))


# --- concurrent writers and symlinked configs ------------------------------------------------------------------

def _failing_verify(_before):
    raise safe_write.WizardError("does not read back")


def test_a_concurrent_rewrite_during_verification_is_not_rolled_back(tmp_path):
    path = tmp_path / ".claude.json"
    path.write_text('{"a": 1}\n', encoding="utf-8")
    theirs = '{"a": 1, "other": "program"}\n'

    def verify(_before):
        path.write_text(theirs, encoding="utf-8")
        raise safe_write.WizardError("mismatch")

    with pytest.raises(safe_write.ConcurrentChange) as caught:
        safe_write.safe_replace(path, '{"a": 2}\n', None, verify)
    assert path.read_text(encoding="utf-8") == theirs
    (backup,) = list_backups(path)
    assert str(backup) in str(caught.value) and backup.read_text(encoding="utf-8") == '{"a": 1}\n'


def test_a_failed_check_without_interference_still_restores(tmp_path):
    path = tmp_path / "c.json"
    path.write_text('{"a": 1}\n', encoding="utf-8")
    with pytest.raises(safe_write.VerificationFailed):
        safe_write.safe_replace(path, '{"a": 2}\n', None, _failing_verify)
    assert path.read_text(encoding="utf-8") == '{"a": 1}\n'


def test_a_file_changed_between_read_and_replace_is_not_written(tmp_path, monkeypatch):
    path = tmp_path / "c.json"
    path.write_text('{"a": 1}\n', encoding="utf-8")
    real_backup = safe_write.make_backup

    def backup_then_other_write(target):
        made = real_backup(target)
        target.write_text('{"a": 1, "theirs": true}\n', encoding="utf-8")
        return made

    monkeypatch.setattr(safe_write, "make_backup", backup_then_other_write)
    with pytest.raises(safe_write.ConcurrentChange):
        safe_write.safe_replace(path, '{"a": 2}\n')
    assert path.read_text(encoding="utf-8") == '{"a": 1, "theirs": true}\n'
    assert list_backups(path) == []


def test_register_exits_non_zero_when_the_file_changed_concurrently(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    host = clients.Host(home, "Linux", {"XDG_CONFIG_HOME": str(home / ".config")}, lambda _b: None)
    config = home / ".cursor" / "mcp.json"
    config.parent.mkdir()
    config.write_text(SEEDS["cursor"], encoding="utf-8")
    theirs = '{"mcpServers": {"x": {"command": "y"}}}\n'
    real = clients.verify_change

    def racing(change, before):
        config.write_text(theirs, encoding="utf-8")
        real(change, before)

    monkeypatch.setattr(clients, "verify_change", racing)
    memory = tmp_path / "mem"
    code = register_main(["--client", "cursor", "--command", COMMAND, "--no-skills", "--no-hooks",
                          "--memory-dir", str(memory)], environ={"TAM_MEMORY_DIR": str(memory)},
                         host=host, out=io.StringIO())
    assert code != 0 and config.read_text(encoding="utf-8") == theirs


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_symlinked_config_is_written_through_and_stays_a_link(tmp_path):
    real_dir = tmp_path / "dotfiles"
    real_dir.mkdir()
    real = real_dir / "settings.json"
    real.write_text('{"a": 1}\n', encoding="utf-8")
    real.chmod(0o640)
    link = tmp_path / "home" / "settings.json"
    link.parent.mkdir()
    link.symlink_to(real)
    outcome = safe_write.safe_replace(link, '{"a": 2}\n')
    assert link.is_symlink() and link.resolve() == real.resolve()
    assert real.read_text(encoding="utf-8") == '{"a": 2}\n' and stat.S_IMODE(real.stat().st_mode) == 0o640
    assert outcome.backup is not None and outcome.backup.parent == real_dir
    assert [p.name for p in link.parent.iterdir()] == ["settings.json"]
    assert [p.name for p in real_dir.iterdir() if p.name.endswith(".tmp")] == []


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_dangling_symlink_is_refused_and_left_alone(tmp_path):
    link = tmp_path / "settings.json"
    link.symlink_to(tmp_path / "gone.json")
    with pytest.raises(safe_write.WizardError, match="symlink"):
        safe_write.safe_replace(link, "{}\n")
    assert link.is_symlink() and not (tmp_path / "gone.json").exists()
