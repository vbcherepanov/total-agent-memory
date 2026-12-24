"""`tam uninstall`: the plan lists what the installers added, the executor removes exactly that, data stays.

Everything runs against a fake HOME in tmp_path with an injected platform and command runner; no scheduler, package
manager or real client config is ever touched.
"""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

import pytest

from setup_wizard import clients, uninstall
from setup_wizard.register import main as register_main
from setup_wizard.safe_write import list_backups

SYSTEMS = ("Darwin", "Linux", "Windows")
COMMAND = "/opt/tam/bin/total-agent-memory"
OTHER_SERVER = {"command": "gh-mcp"}
MEMORY_DB = b"SQLite format 3 precious memories"
LAUNCH_AGENTS = ("com.claude.memory.reflection", "com.claude.memory.check-updates",
                 "com.claude.memory.orphan-backfill", "com.total-agent-memory.dashboard")
SYSTEMD_UNITS = ("claude-memory-dashboard.service", "claude-memory-orphan-backfill.timer",
                 "claude-memory-reflection.path")
UNRELATED = ("Library/LaunchAgents/com.example.other.plist", ".config/systemd/user/mine.service",
             ".claude/hooks/my-own-hook.sh", ".claude/skills/mine/SKILL.md")


class Recorder:
    """Stands in for launchctl/systemctl/schtasks."""

    def __init__(self, failing: tuple[str, ...] = (), tasks: set[str] | None = None):
        self.calls: list[list[str]] = []
        self.failing = failing
        self.tasks = tasks if tasks is not None else set()

    def __call__(self, argv) -> int:
        self.calls.append(list(argv))
        if any(word in argv for word in self.failing):
            return 1
        if argv[:2] == ["schtasks", "/Delete"]:
            self.tasks.discard(argv[argv.index("/TN") + 1])
        return 0


class World:
    def __init__(self, tmp_path: Path, system: str, tasks: tuple[str, ...] = ()):
        self.system = system
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.root = tmp_path / "clone"
        self.memory = self.home / ".tam"
        self.prefix = tmp_path / "system-python"
        self.tasks = set(tasks or uninstall.WINDOWS_TASKS)
        self.host = clients.Host(self.home, system, {"XDG_CONFIG_HOME": str(self.home / ".config")}, lambda _b: None)
        self.build()

    def write(self, relative: str, text: str | bytes = "x") -> Path:
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
        return path

    def build(self) -> None:
        self.memory.mkdir()
        (self.memory / "memory.db").write_bytes(MEMORY_DB)
        (self.root / ".venv").mkdir(parents=True)
        (self.root / ".venv" / "pyvenv.cfg").write_text("home = /usr", encoding="utf-8")
        (self.root / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        self.prefix.mkdir()
        for label in LAUNCH_AGENTS:
            self.write(f"Library/LaunchAgents/{label}.plist")
        for unit in SYSTEMD_UNITS:
            self.write(f".config/systemd/user/{unit}")
        for relative in UNRELATED:
            self.write(relative)
        self.write(".cursor/mcp.json", json.dumps({"theme": "dark", "mcpServers": {"github": OTHER_SERVER}}, indent=2) + "\n")
        out = io.StringIO()
        code = register_main(["--client", "cursor", "--client", "claude-code", "--command", COMMAND, "--hooks",
                              "--no-skills", "--memory-dir", str(self.memory)],
                             environ={"TAM_MEMORY_DIR": str(self.memory)}, host=self.host, out=out)
        assert code == 0, out.getvalue()
        for backup in list(self.home.rglob("*.tam-backup-*")):
            backup.unlink()
        settings = self.home / ".claude" / "settings.json"
        data = json.loads(settings.read_text(encoding="utf-8"))
        data["hooks"]["SessionStart"].append({"matcher": "", "hooks": [{"type": "command", "command": "/usr/bin/mine"}]})
        settings.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def env(self, prefix: Path | None = None, root: Path | None = None, memory: Path | None = None) -> uninstall.Environment:
        return uninstall.Environment(self.host, memory or self.memory, root or self.root, prefix or self.prefix,
                                     lambda name: name in self.tasks, uid=501)

    def snapshot(self) -> dict[str, tuple[bytes, int]]:
        return {str(p.relative_to(self.home.parent)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in sorted(self.home.parent.rglob("*")) if p.is_file()}


@pytest.fixture(params=SYSTEMS)
def world(request, tmp_path) -> World:
    return World(tmp_path, request.param)


def names(plan: uninstall.Plan, kind: str) -> set[str]:
    return {step.name for step in plan.steps if step.kind == kind}


def test_the_plan_lists_the_scheduled_jobs_of_this_platform(world):
    plan = uninstall.build_plan(world.env())
    assert plan.platform == world.system
    if world.system == "Darwin":
        assert names(plan, "launchd-agent") == set(LAUNCH_AGENTS)
        assert not names(plan, "systemd-unit") and not names(plan, "windows-task")
    elif world.system == "Linux":
        assert names(plan, "systemd-unit") == set(SYSTEMD_UNITS)
        assert not names(plan, "launchd-agent") and not names(plan, "windows-task")
    else:
        assert names(plan, "windows-task") == set(uninstall.WINDOWS_TASKS)
        assert not names(plan, "launchd-agent") and not names(plan, "systemd-unit")


def test_a_windows_task_that_is_not_registered_is_not_listed(tmp_path):
    world = World(tmp_path, "Windows", tasks=("total-agent-memory-reflection",))
    assert names(uninstall.build_plan(world.env()), "windows-task") == {"total-agent-memory-reflection"}


def test_the_plan_lists_client_entries_hooks_and_the_venv(world):
    plan = uninstall.build_plan(world.env())
    assert names(plan, "client-entry") == {"cursor", "claude-code"}
    assert names(plan, "client-hooks") == {"claude-code"}
    hook_files = {Path(s.target).name for s in plan.steps if s.id.startswith("hooks:file:")}
    suffix = ".ps1" if world.system == "Windows" else ".sh"
    assert "session-start" + suffix in hook_files and "my-own-hook.sh" not in hook_files
    assert any(s.id == "hooks:lib" for s in plan.steps)
    assert {s.target for s in plan.steps if s.kind == "directory" and s.id.startswith("runtime:")} == \
        {str(world.root / ".venv")}
    assert not any(s.kind == "manual" for s in plan.steps)


def test_keep_data_never_lists_the_memory_directory_or_the_database(world):
    plan = uninstall.build_plan(world.env(), delete_data=False)
    text = json.dumps(plan.to_dict())
    assert str(world.memory) not in text and "memory.db" not in text
    assert not any(step.kind == "data" for step in plan.steps)
    assert all(Path(step.target) != world.memory for step in plan.steps if step.target)


def test_delete_data_adds_exactly_one_data_step_last(world):
    plan = uninstall.build_plan(world.env(), delete_data=True)
    assert [s.kind for s in plan.steps].count("data") == 1 and plan.steps[-1].kind == "data"
    assert plan.steps[-1].target == str(world.memory)


def test_executing_removes_exactly_the_listed_items(world):
    before = world.snapshot()
    plan = uninstall.build_plan(world.env())
    recorder = Recorder()
    results = uninstall.execute(plan, world.env(), recorder)
    assert all(r.status in ("done", "skipped") for r in results), results
    after = world.snapshot()
    removed = set(before) - set(after)
    expected = set()
    for step in plan.steps:
        if step.kind in ("launchd-agent", "systemd-unit", "file"):
            expected.add(str(Path(step.target).relative_to(world.home.parent)))
        elif step.kind in ("directory", "hook-runtime"):
            expected |= {k for k in before if k.startswith(str(Path(step.target).relative_to(world.home.parent)) + os.sep)}
    assert removed == expected
    changed = {k for k in after if k in before and after[k][0] != before[k][0]}
    assert changed == {str((world.home / ".cursor" / "mcp.json").relative_to(world.home.parent)),
                       str((world.home / ".claude.json").relative_to(world.home.parent)),
                       str((world.home / ".claude" / "settings.json").relative_to(world.home.parent))}
    assert not set(after) - set(before) - {k for k in after if ".tam-backup-" in k}


def test_the_data_and_everything_unrelated_survive_a_run(world):
    plan = uninstall.build_plan(world.env())
    uninstall.execute(plan, world.env(), Recorder())
    assert (world.memory / "memory.db").read_bytes() == MEMORY_DB and (world.memory / "setup.json").exists()
    for relative in UNRELATED:
        assert (world.home / relative).exists(), relative


def test_client_configs_keep_other_servers_and_user_hooks_and_get_a_backup(world):
    original = (world.home / ".cursor" / "mcp.json").read_bytes()
    uninstall.execute(uninstall.build_plan(world.env()), world.env(), Recorder())
    cursor = json.loads((world.home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    assert cursor == {"theme": "dark", "mcpServers": {"github": OTHER_SERVER}}
    (backup,) = list_backups(world.home / ".cursor" / "mcp.json")
    assert backup.read_bytes() == original
    settings = json.loads((world.home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    commands = [h["command"] for blocks in settings["hooks"].values() for b in blocks for h in b["hooks"]]
    assert commands == ["/usr/bin/mine"]
    assert "memory" not in json.loads((world.home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]


def test_services_are_stopped_through_the_platform_tool(world):
    recorder = Recorder()
    uninstall.execute(uninstall.build_plan(world.env()), world.env(), recorder)
    flat = [" ".join(call) for call in recorder.calls]
    if world.system == "Darwin":
        assert "launchctl bootout gui/501/com.claude.memory.reflection" in flat
    elif world.system == "Linux":
        assert "systemctl --user disable --now claude-memory-dashboard.service" in flat
        assert flat[-1] == "systemctl --user daemon-reload"
    else:
        assert "schtasks /Delete /TN ClaudeTotalMemoryDashboard /F" in flat


def test_a_failed_step_is_reported_and_the_rest_still_run(tmp_path):
    world = World(tmp_path, "Windows")
    plan = uninstall.build_plan(world.env())
    results = uninstall.execute(plan, world.env(), Recorder(failing=("ClaudeTotalMemoryDashboard",)))
    by_id = {r.id: r for r in results}
    assert by_id["job:ClaudeTotalMemoryDashboard"].status == "failed"
    assert by_id["client:cursor"].status == "done" and by_id["hooks:lib"].status == "done"
    assert not (world.root / ".venv").exists()


def test_a_config_that_does_not_parse_fails_its_step_and_changes_nothing(world):
    broken = world.write(".cursor/mcp.json", "{ nope")
    plan = uninstall.build_plan(world.env())
    step = next(s for s in plan.steps if s.id == "client:cursor")
    assert "not valid JSON" in step.error
    results = {r.id: r for r in uninstall.execute(plan, world.env(), Recorder())}
    assert results["client:cursor"].status == "failed" and broken.read_text(encoding="utf-8") == "{ nope"
    assert results["client:claude-code"].status == "done"


def test_a_second_run_finds_nothing_left_to_do(world):
    uninstall.execute(uninstall.build_plan(world.env()), world.env(), Recorder(tasks=world.tasks))
    again = uninstall.build_plan(world.env())
    assert not [s for s in again.steps if s.kind != "manual"]


# --- runtime and package managers ---------------------------------------------------------------------------

def test_a_venv_that_hosts_this_interpreter_becomes_a_command_not_a_deletion(world):
    inside = world.root / ".venv"
    plan = uninstall.build_plan(world.env(prefix=inside))
    step = next(s for s in plan.steps if s.id.startswith("runtime:") and s.kind == "manual")
    assert step.command.startswith(("rm -rf ", "rmdir /s /q "))
    results = uninstall.execute(plan, world.env(prefix=inside), Recorder())
    assert inside.exists() and next(r for r in results if r.id == step.id).status == "skipped"


@pytest.mark.parametrize(("parts", "command"), [
    (("share", "pipx", "venvs", "tam"), "pipx uninstall total-agent-memory"),
    (("share", "uv", "tools", "tam"), "uv tool uninstall total-agent-memory"),
    (("opt", "homebrew", "Cellar", "tam"), "brew uninstall total-memory"),
    (("lib", "node_modules", "tam"), "npm uninstall -g total-agent-memory"),
    (("venv",), "-m pip uninstall total-agent-memory"),
])
def test_package_manager_installs_get_the_exact_command_and_nothing_is_run(world, tmp_path, parts, command):
    package_root = tmp_path.joinpath(*parts)
    package_root.mkdir(parents=True)
    recorder = Recorder()
    env = world.env(prefix=package_root, root=package_root)
    plan = uninstall.build_plan(env)
    step = next(s for s in plan.steps if s.id == "runtime:package")
    assert command in step.command and "\n" not in step.command
    results = uninstall.execute(plan, env, recorder)
    assert next(r for r in results if r.id == "runtime:package").status == "skipped"
    assert not any(call[0] in ("pip", "pipx", "uv", "brew", "npm") for call in recorder.calls)


def test_an_npx_venv_inside_the_memory_directory_is_runtime_not_data(tmp_path):
    world = World(tmp_path, "Linux")
    venv = world.memory / ".venv"
    venv.mkdir()
    (venv / "pyvenv.cfg").write_text("home = /usr", encoding="utf-8")
    (venv / "lib.py").write_text("x", encoding="utf-8")
    env = world.env(root=tmp_path / "site-packages" / "tam")
    plan = uninstall.build_plan(env)
    assert any(s.kind == "directory" and s.target == str(venv) for s in plan.steps)
    assert not any(s.kind == "data" or Path(s.target) == world.memory for s in plan.steps if s.target)
    uninstall.execute(plan, env, Recorder())
    assert not venv.exists() and (world.memory / "memory.db").read_bytes() == MEMORY_DB


def test_a_directory_step_that_would_swallow_the_data_is_refused(tmp_path):
    world = World(tmp_path, "Linux")
    nested = world.root / ".venv" / "data"
    nested.mkdir()
    (nested / "memory.db").write_bytes(MEMORY_DB)
    env = world.env(memory=nested)
    plan = uninstall.build_plan(env)
    results = {r.id: r for r in uninstall.execute(plan, env, Recorder())}
    venv_step = next(s for s in plan.steps if s.kind == "directory" and s.id.startswith("runtime:"))
    assert results[venv_step.id].status == "failed" and "memory directory" in results[venv_step.id].detail
    assert (nested / "memory.db").read_bytes() == MEMORY_DB


# --- data deletion ---------------------------------------------------------------------------------------------

def test_data_is_deleted_only_after_a_separate_confirmation(world):
    env = world.env()
    plan = uninstall.build_plan(env, delete_data=True)
    asked: list[Path] = []
    results = uninstall.execute(plan, env, Recorder(), lambda path: asked.append(path) or False)
    assert results[-1].status == "skipped" and (world.memory / "memory.db").exists() and asked == [world.memory]
    results = uninstall.execute(plan, env, Recorder(), lambda _path: True)
    assert results[-1].status == "done" and not world.memory.exists()


# --- command line ----------------------------------------------------------------------------------------------

class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def cli(world: World, *argv: str, stdin: io.StringIO | None = None, recorder: Recorder | None = None):
    out = io.StringIO()
    code = uninstall.main(list(argv), env=world.env(), out=out, stdin=stdin or io.StringIO(),
                          run=recorder or Recorder())
    return code, out.getvalue()


def test_dry_run_prints_the_plan_and_changes_nothing(world):
    before = world.snapshot()
    recorder = Recorder()
    code, out = cli(world, "--dry-run", recorder=recorder)
    assert code == 0 and "Dry run: nothing was changed" in out and "cursor" in out
    assert world.snapshot() == before and recorder.calls == []


def test_json_prints_the_plan(world):
    code, out = cli(world, "--dry-run", "--json")
    payload = json.loads(out)
    assert code == 0 and payload["dry_run"] is True and payload["plan"]["platform"] == world.system
    assert {s["kind"] for s in payload["plan"]["steps"]} >= {"client-entry", "client-hooks", "directory"}
    assert str(world.memory) not in out


def test_without_yes_a_script_is_refused_and_nothing_changes(world):
    before = world.snapshot()
    code, _out = cli(world)
    assert code == uninstall.USAGE_ERROR and world.snapshot() == before
    code, _out = cli(world, "--json")
    assert code == uninstall.USAGE_ERROR and world.snapshot() == before


def test_yes_runs_the_plan_and_json_reports_the_results(world):
    code, out = cli(world, "--yes", "--json")
    payload = json.loads(out)
    assert code == 0 and payload["ok"] is True and payload["results"]
    assert (world.memory / "memory.db").exists() and not (world.root / ".venv").exists()


def test_yes_alone_never_deletes_data_even_with_delete_data(world):
    code, out = cli(world, "--yes", "--delete-data")
    assert code == 0 and (world.memory / "memory.db").exists() and "not confirmed" in out


def test_delete_data_with_the_typed_word_removes_the_directory(world):
    terminal = Terminal(f"y\n{uninstall.CONFIRM_WORD}\n")
    code, _out = cli(world, "--delete-data", stdin=terminal)
    assert code == 0 and not world.memory.exists()


def test_a_wrong_typed_word_keeps_the_data(world):
    terminal = Terminal("y\nyes\n")
    code, out = cli(world, "--delete-data", stdin=terminal)
    assert code == 0 and (world.memory / "memory.db").exists() and "not confirmed" in out


def test_answering_no_cancels_the_whole_plan(world):
    before = world.snapshot()
    code, out = cli(world, stdin=Terminal("n\n"))
    assert code == 0 and "Cancelled" in out and world.snapshot() == before


def test_keep_data_and_delete_data_conflict(world):
    code, _out = cli(world, "--keep-data", "--delete-data", "--yes")
    assert code == uninstall.USAGE_ERROR


def test_keep_data_is_the_default_made_explicit(world):
    code, out = cli(world, "--keep-data", "--dry-run", "--json")
    assert code == 0 and not any(s["kind"] == "data" for s in json.loads(out)["plan"]["steps"])


def test_exit_code_is_non_zero_when_a_step_failed(world):
    world.write(".cursor/mcp.json", "{ nope")
    code, out = cli(world, "--yes")
    assert code == uninstall.FAILED and "FAILED" in out and not (world.root / ".venv").exists()


def test_dry_run_flags_a_config_that_will_fail(world):
    world.write(".cursor/mcp.json", "{ nope")
    code, out = cli(world, "--dry-run")
    assert code == uninstall.FAILED and "PROBLEM" in out


def test_the_current_environment_resolves_its_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "h"))
    (tmp_path / "h").mkdir()
    env = uninstall.Environment.current({"TAM_MEMORY_DIR": str(tmp_path / "h" / ".tam")})
    assert env.host.home == tmp_path / "h" and env.memory_dir == (tmp_path / "h" / ".tam").resolve()
    assert env.prefix == Path(sys.prefix).resolve() and env.root.is_dir()


# --- user-owned hook scripts, runtime files, symlinks, data guards ----------------------------------------------

def hook_suffix(world: World) -> str:
    return ".ps1" if world.system == "Windows" else ".sh"


def run_uninstall(world: World, **kwargs) -> tuple[uninstall.Plan, list[uninstall.Result]]:
    plan = uninstall.build_plan(world.env(), **kwargs)
    return plan, uninstall.execute(plan, world.env(), Recorder())


def test_a_hook_script_the_user_wrote_is_kept_and_listed(world):
    mine = world.write(f".claude/hooks/on-stop{hook_suffix(world)}", "my own stop hook\n")
    plan, results = run_uninstall(world)
    assert mine.read_text(encoding="utf-8") == "my own stop hook\n"
    step = next(s for s in plan.steps if s.target == str(mine))
    assert step.kind == "kept" and "modified or not installed by TAM" in step.note
    assert next(r for r in results if r.id == step.id).status == "skipped"
    assert not (world.home / ".claude" / "hooks" / f"session-start{hook_suffix(world)}").exists()


def test_a_script_changed_after_planning_is_not_deleted(world):
    plan = uninstall.build_plan(world.env())
    script = world.home / ".claude" / "hooks" / f"on-stop{hook_suffix(world)}"
    script.write_text("edited after the plan\n", encoding="utf-8")
    results = {r.id: r for r in uninstall.execute(plan, world.env(), Recorder())}
    assert script.read_text(encoding="utf-8") == "edited after the plan\n"
    assert results[f"hooks:file:{script.name}"].status == "skipped"


def test_the_backup_of_the_users_original_is_restored_not_deleted(world):
    name = f"session-start{hook_suffix(world)}"
    script = world.home / ".claude" / "hooks" / name
    backup = script.with_name(name + ".bak")
    backup.write_text("the user's original\n", encoding="utf-8")
    plan, results = run_uninstall(world)
    assert script.read_text(encoding="utf-8") == "the user's original\n" and not backup.exists()
    assert next(r for r in results if r.id == f"hooks:restore:{name}").status == "done"


def test_a_backup_next_to_a_script_that_is_not_ours_is_left_alone(world):
    name = f"on-stop{hook_suffix(world)}"
    script = world.write(f".claude/hooks/{name}", "user script\n")
    backup = world.write(f".claude/hooks/{name}.bak", "older user script\n")
    run_uninstall(world)
    assert script.read_text(encoding="utf-8") == "user script\n"
    assert backup.read_text(encoding="utf-8") == "older user script\n"


def test_an_orphan_backup_is_kept(world):
    backup = world.write(f".claude/hooks/pre-edit{hook_suffix(world)}.bak", "original\n")
    (world.home / ".claude" / "hooks" / f"pre-edit{hook_suffix(world)}").unlink()
    plan, _results = run_uninstall(world)
    assert backup.read_text(encoding="utf-8") == "original\n"
    assert any(s.kind == "kept" and s.target == str(backup) for s in plan.steps)


def test_settings_entries_that_are_not_tams_survive_mixed_blocks(world):
    settings = world.home / ".claude" / "settings.json"
    data = json.loads(settings.read_text(encoding="utf-8"))
    tam = next(h["command"] for blocks in data["hooks"].values() for b in blocks for h in b["hooks"]
               if "session-start" in h["command"])
    lookalikes = ["/usr/bin/mine", f"{tam} --extra", "/other/hooks/session-start.sh"]
    data["hooks"]["SessionStart"].append(
        {"matcher": "x", "hooks": [{"type": "command", "command": tam}]
         + [{"type": "command", "command": c} for c in lookalikes]})
    settings.write_text(json.dumps(data), encoding="utf-8")
    run_uninstall(world)
    after = json.loads(settings.read_text(encoding="utf-8"))
    commands = [h["command"] for blocks in after["hooks"].values() for b in blocks for h in b["hooks"]]
    assert sorted(commands) == sorted(["/usr/bin/mine", *lookalikes])


def test_runtime_removal_keeps_files_that_are_not_tams_and_the_directory(world):
    lib = world.home / ".claude" / "hooks" / "lib"
    mine = world.write(".claude/hooks/lib/my-helper.sh", "mine\n")
    plan = uninstall.build_plan(world.env())
    step = next(s for s in plan.steps if s.id == "hooks:lib")
    assert "my-helper.sh" in step.note
    uninstall.execute(plan, world.env(), Recorder())
    assert [p.name for p in lib.iterdir()] == ["my-helper.sh"] and mine.read_text(encoding="utf-8") == "mine\n"


def test_runtime_directory_goes_when_only_tam_files_were_in_it(world):
    cache = world.home / ".claude" / "hooks" / "lib" / "__pycache__"
    cache.mkdir()
    (cache / "tam_hook.cpython-311.pyc").write_bytes(b"x")
    run_uninstall(world)
    assert not (world.home / ".claude" / "hooks" / "lib").exists()
    assert (world.home / ".claude" / "hooks" / "my-own-hook.sh").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_symlinked_client_and_settings_files_stay_links_and_the_target_is_edited(world, tmp_path):
    dotfiles = tmp_path / "dotfiles"
    dotfiles.mkdir()
    for link in (world.home / ".claude.json", world.home / ".claude" / "settings.json"):
        real = dotfiles / link.name
        link.replace(real)
        link.symlink_to(real)
    _plan, results = run_uninstall(world)
    assert all(r.status != "failed" for r in results), results
    for link in (world.home / ".claude.json", world.home / ".claude" / "settings.json"):
        assert link.is_symlink() and link.resolve() == (dotfiles / link.name).resolve()
    assert "memory" not in json.loads((dotfiles / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]
    assert list_backups(dotfiles / ".claude.json") and not list_backups(world.home / ".claude.json")
    assert [p.name for p in dotfiles.iterdir() if p.name.endswith(".tmp")] == []


def test_the_data_guard_refuses_home_root_and_parents_of_home(world):
    for memory in (world.home, Path(world.home.anchor), world.home.parent):
        with pytest.raises(uninstall.WizardError, match="refusing"):
            uninstall._guard(memory, world.env(memory=memory), data=True)


def test_the_data_step_for_a_memory_dir_equal_to_home_deletes_nothing(world):
    env = world.env(memory=world.home)
    plan = uninstall.build_plan(env, delete_data=True)
    results = {r.id: r for r in uninstall.execute(plan, env, Recorder(), lambda _path: True)}
    assert results["data"].status == "failed" and "refusing" in results["data"].detail
    assert (world.memory / "memory.db").read_bytes() == MEMORY_DB


def test_a_runtime_directory_that_contains_the_memory_dir_is_not_removed(tmp_path):
    world = World(tmp_path, "Linux")
    venv = world.root / ".venv"
    nested = venv / "data"
    nested.mkdir()
    (nested / "memory.db").write_bytes(MEMORY_DB)
    env = world.env(memory=nested)
    uninstall.execute(uninstall.build_plan(env), env, Recorder())
    assert (nested / "memory.db").read_bytes() == MEMORY_DB and venv.is_dir()


def test_nothing_outside_the_fake_home_and_clone_is_touched(world, tmp_path):
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    (sibling / "keep.txt").write_text("keep", encoding="utf-8")
    before = {p: p.read_bytes() for p in sibling.rglob("*") if p.is_file()}
    run_uninstall(world, delete_data=True)
    assert {p: p.read_bytes() for p in sibling.rglob("*") if p.is_file()} == before
    assert world.prefix.is_dir()
