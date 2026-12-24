"""`tam uninstall`: a plan of what the installers added, then an executor that removes exactly that.

The planner only looks at the file system (and, on Windows, asks the task scheduler whether a task exists); it
never changes anything. The memory directory is data: it is never part of the plan unless ``delete_data`` is
set, and even then the executor asks the person to confirm it separately. Package-manager installs (pip, pipx,
uv, Homebrew, npm) are not removed from inside the running interpreter; the plan carries the exact command.
"""
import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal, TextIO

from setup_wizard import clients, extras
from setup_wizard.contracts import WizardError
from setup_wizard.locations import install_root, locate_memory_dir

DISTRIBUTION = "total-agent-memory"
USAGE_ERROR = 64
FAILED = 1
COMMAND_TIMEOUT_SECONDS = 60
CONFIRM_WORD = "DELETE"
PYVENV_MARKER = "pyvenv.cfg"
VENV_NAME = ".venv"
PYCACHE = "__pycache__"

LAUNCHD_PREFIXES = ("com.claude.memory.", "com.total-agent-memory.")
LAUNCHD_EXTRA_LABELS = ("com.claude-memory.consolidation", "com.claude-total-memory.dashboard")
SYSTEMD_UNITS = (
    "claude-memory-reflection.service", "claude-memory-reflection.path", "claude-memory-dashboard.service",
    "claude-memory-orphan-backfill.service", "claude-memory-orphan-backfill.timer",
    "claude-memory-check-updates.service", "claude-memory-check-updates.timer",
)
SYSTEMD_UNIT_GLOB = "claude-memory-*"
SYSTEMD_SUFFIXES = (".service", ".timer", ".path")
WINDOWS_TASKS = ("total-agent-memory-reflection", "total-agent-memory-orphan-backfill",
                 "total-agent-memory-check-updates", "ClaudeTotalMemoryDashboard")
HOOK_LIB = extras.LIB_DIR
HOOK_BACKUP_SUFFIX = extras.BACKUP_SUFFIX

Kind = Literal["launchd-agent", "systemd-unit", "windows-task", "client-entry", "client-hooks", "file", "directory",
               "hook-runtime", "restore", "kept", "manual", "data"]
Status = Literal["done", "skipped", "failed"]
Runner = Callable[[Sequence[str]], int]


@dataclass(frozen=True)
class Step:
    id: str
    kind: Kind
    name: str
    target: str = ""
    note: str = ""
    command: str = ""
    error: str = ""


@dataclass(frozen=True)
class Plan:
    platform: str
    steps: tuple[Step, ...]
    notes: tuple[str, ...] = ()
    data_deletion: bool = False

    def to_dict(self) -> dict:
        return {"platform": self.platform, "data_deletion": self.data_deletion, "notes": list(self.notes),
                "steps": [asdict(step) for step in self.steps]}


@dataclass(frozen=True)
class Result:
    id: str
    status: Status
    detail: str = ""


@dataclass(frozen=True)
class Environment:
    """Everything the planner reads about the machine; tests pass a fake home and platform."""

    host: clients.Host
    memory_dir: Path
    root: Path
    prefix: Path
    task_exists: Callable[[str], bool]
    uid: int = 0
    hooks_source: Path | None = None

    @property
    def shipped_hooks(self) -> Path:
        """The packaged hooks directory the installer copies from."""
        return self.hooks_source if self.hooks_source is not None else install_root() / "hooks"

    @classmethod
    def current(cls, environ: Mapping[str, str]) -> "Environment":
        host = clients.Host.current()
        return cls(host, locate_memory_dir(environ).resolve(), install_root(), Path(sys.prefix).resolve(),
                   _windows_task_exists, os.getuid() if hasattr(os, "getuid") else 0)


def _run(argv: Sequence[str]) -> int:
    try:
        return subprocess.run(list(argv), capture_output=True, timeout=COMMAND_TIMEOUT_SECONDS, check=False).returncode
    except (OSError, subprocess.SubprocessError):
        return FAILED


def _windows_task_exists(name: str) -> bool:
    return _run(["schtasks", "/Query", "/TN", name]) == 0


# --- planning -------------------------------------------------------------------------------------------------

def _scheduled_jobs(env: Environment) -> list[Step]:
    host = env.host
    if host.system == "Darwin":
        agents = host.home / "Library" / "LaunchAgents"
        labels = {path.stem for prefix in LAUNCHD_PREFIXES for path in agents.glob(prefix + "*.plist")}
        labels |= {label for label in LAUNCHD_EXTRA_LABELS if (agents / (label + ".plist")).exists()}
        return [Step(f"job:{label}", "launchd-agent", label, str(agents / (label + ".plist")))
                for label in sorted(labels)]
    if host.system == "Windows":
        return [Step(f"job:{task}", "windows-task", task) for task in WINDOWS_TASKS if env.task_exists(task)]
    units_dir = host.config_home() / "systemd" / "user"
    names = {unit for unit in SYSTEMD_UNITS if (units_dir / unit).exists()}
    names |= {path.name for path in units_dir.glob(SYSTEMD_UNIT_GLOB) if path.suffix in SYSTEMD_SUFFIXES}
    return [Step(f"job:{unit}", "systemd-unit", unit, str(units_dir / unit)) for unit in sorted(names)]


def _client_steps(env: Environment) -> list[Step]:
    steps = []
    for client in clients.CLIENTS:
        try:
            change = clients.plan_removal(client, env.host)
        except WizardError as exc:
            steps.append(Step(f"client:{client.id}", "client-entry", client.id, str(client.config(env.host)),
                              error=str(exc)))
            continue
        if change is not None:
            note = "; ".join(line.strip() for line in clients.describe_change(change, env.host))
            steps.append(Step(f"client:{client.id}", "client-entry", client.id, str(change.path), note))
    return steps


def _hook_steps(env: Environment) -> list[Step]:
    host = env.host
    steps = []
    claude = host.home / ".claude"
    try:
        removal = extras.plan_hook_removal(host)
    except WizardError as exc:
        steps.append(Step("hooks:settings", "client-hooks", "claude-code", str(claude / "settings.json"), error=str(exc)))
    else:
        if removal is not None:
            steps.append(Step("hooks:settings", "client-hooks", "claude-code", str(removal.settings),
                              "remove the TAM hook entries; your own hooks stay"))
    suffix = ".ps1" if host.system == "Windows" else ".sh"
    hooks_dir = claude / "hooks"
    for source in _shipped_scripts(env, suffix):
        steps.extend(_script_steps(source, hooks_dir / source.name))
    runtime = _runtime_names(env, suffix)
    lib = hooks_dir / HOOK_LIB
    if (lib / (extras.INSTALL_ENV + suffix)).is_file():
        foreign = sorted(path.name for path in lib.iterdir() if path.name not in runtime and path.name != PYCACHE)
        note = f"removes only TAM's runtime files; {len(foreign)} other file(s) stay: {', '.join(foreign)}" if foreign else ""
        steps.append(Step("hooks:lib", "hook-runtime", "hook runtime", str(lib), note))
    marker = claude / extras.PROVENANCE_MARKER
    if marker.is_file():
        steps.append(Step("hooks:provenance", "file", "provenance marker", str(marker)))
    return steps


def _shipped_scripts(env: Environment, suffix: str) -> list[Path]:
    return sorted(env.shipped_hooks.glob("*" + suffix))


def _runtime_names(env: Environment, suffix: str) -> frozenset[str]:
    """File names the installer puts in ~/.claude/hooks/lib: the packaged runtime plus the generated install-env."""
    lib = env.shipped_hooks / HOOK_LIB
    packaged = {source.name for pattern in ("*" + suffix, *extras.LIB_SHARED_PATTERNS) for source in lib.glob(pattern)
                if source.stem != extras.INSTALL_ENV}
    return frozenset(packaged | {extras.INSTALL_ENV + suffix})


def _is_shipped(installed: Path, source: Path) -> bool:
    """True when ``installed`` is byte-identical to what the installer writes from ``source`` (text mode, so
    a CRLF source lands as LF) or to the source file itself."""
    try:
        content = installed.read_bytes()
        raw = source.read_bytes()
        text = source.read_text(encoding="utf-8").encode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return content in (raw, text)


def _script_steps(source: Path, script: Path) -> list[Step]:
    backup = script.with_name(script.name + HOOK_BACKUP_SUFFIX)
    if not script.is_file():
        if backup.is_file():
            return [Step(f"hooks:kept:{backup.name}", "kept", "hook script backup", str(backup),
                         "kept: not installed by TAM; the script it backs up is gone")]
        return []
    if not _is_shipped(script, source):
        return [Step(f"hooks:kept:{script.name}", "kept", "hook script", str(script),
                     "kept: modified or not installed by TAM")]
    if backup.is_file():
        return [Step(f"hooks:restore:{script.name}", "restore", "hook script", str(script),
                     f"TAM's copy is replaced by your original saved in {backup}")]
    return [Step(f"hooks:file:{script.name}", "file", "hook script", str(script))]


def _remove_runtime(lib: Path, names: frozenset[str]) -> tuple[int, int]:
    """Delete TAM's runtime files from ``lib``; the directory goes only when nothing else is left in it."""
    removed = 0
    for name in sorted(names):
        path = lib / name
        if path.is_file() or path.is_symlink():
            path.unlink()
            removed += 1
    cache = lib / PYCACHE
    if cache.is_dir():
        stems = {Path(name).stem for name in names}
        for compiled in cache.glob("*.pyc"):
            if compiled.name.split(".", 1)[0] in stems:
                compiled.unlink()
        if not any(cache.iterdir()):
            cache.rmdir()
    left = sum(1 for _ in lib.iterdir()) if lib.is_dir() else 0
    if lib.is_dir() and not left:
        lib.rmdir()
    return removed, left


def _inside(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _remove_command(path: Path, system: str) -> str:
    return f'rmdir /s /q "{path}"' if system == "Windows" else f"rm -rf {shlex.quote(str(path))}"


def _package_command(env: Environment) -> str:
    """The one-line command that removes a package-manager install, chosen from where this interpreter lives."""
    parts = {part.lower() for part in (*env.prefix.parts, *env.root.parts)}
    if "pipx" in parts:
        return f"pipx uninstall {DISTRIBUTION}"
    if "uv" in parts and "tools" in parts:
        return f"uv tool uninstall {DISTRIBUTION}"
    if parts & {"cellar", "homebrew", "linuxbrew"}:
        return "brew uninstall total-memory"
    if "node_modules" in parts:
        return f"npm uninstall -g {DISTRIBUTION}"
    return f"{shlex.quote(sys.executable)} -m pip uninstall {DISTRIBUTION}"


def _runtime_steps(env: Environment) -> list[Step]:
    steps = []
    checkout = (env.root / "install.sh").is_file()
    venvs = [env.memory_dir / VENV_NAME] + ([env.root / VENV_NAME] if checkout else [])
    for venv in dict.fromkeys(venvs):
        if not (venv / PYVENV_MARKER).is_file():
            continue
        if _inside(env.prefix, venv.resolve()):
            steps.append(Step(f"runtime:{venv}", "manual", "virtual environment running this command", str(venv),
                              "this interpreter lives in it, so it cannot remove it; run the command after this one ends",
                              _remove_command(venv, env.host.system)))
        else:
            steps.append(Step(f"runtime:{venv}", "directory", "virtual environment", str(venv)))
    if not checkout and not any(_inside(env.prefix, venv.resolve()) for venv in venvs):
        steps.append(Step("runtime:package", "manual", "installed package", note="remove the package with your "
                          "package manager", command=_package_command(env)))
    return steps


def build_plan(env: Environment, delete_data: bool = False) -> Plan:
    steps = [*_scheduled_jobs(env), *_client_steps(env), *_hook_steps(env), *_runtime_steps(env)]
    notes = ["Skills copied for your clients (memory-protocol, onboard, report) are left in place; "
             "their names are generic, so remove them by hand if you do not use them.",
             "If the shared daemon is running, stop it first: tam daemon stop"]
    if delete_data:
        steps.append(Step("data", "data", "memory directory", str(env.memory_dir),
                          "permanently deletes every stored memory; needs a typed confirmation"))
    else:
        notes.append("Your memories are kept: the memory directory is not part of this plan.")
    return Plan(env.host.system, tuple(steps), tuple(notes), delete_data)


# --- execution ------------------------------------------------------------------------------------------------

def _unlink(path: Path) -> None:
    path.unlink(missing_ok=True)


def _guard(path: Path, env: Environment, data: bool) -> None:
    resolved = path.resolve()
    home = env.host.home.resolve()
    if resolved == home or resolved in home.parents or resolved == Path(resolved.anchor):
        raise WizardError(f"refusing to remove {path}: it is the home directory or above it")
    if not data and _inside(env.memory_dir, resolved):
        raise WizardError(f"refusing to remove {path}: it contains the memory directory")


def _restore_hook(step: Step, script: Path, env: Environment) -> Result:
    backup = script.with_name(script.name + HOOK_BACKUP_SUFFIX)
    if not (script.is_file() and backup.is_file()) or not _is_shipped(script, env.shipped_hooks / script.name):
        return Result(step.id, "skipped", "kept: modified or not installed by TAM")
    os.replace(backup, script)
    return Result(step.id, "done", f"restored your original {script.name}")


def _execute(step: Step, env: Environment, run: Runner, confirm_data: Callable[[Path], bool]) -> Result:
    kind = step.kind
    if step.error:
        return Result(step.id, "failed", step.error)
    if kind == "manual":
        return Result(step.id, "skipped", f"not run here; run it yourself: {step.command}")
    target = Path(step.target) if step.target else None
    if kind == "launchd-agent" and target is not None:
        run(["launchctl", "bootout", f"gui/{env.uid}/{step.name}"])
        existed = target.exists()
        _unlink(target)
        return Result(step.id, "done" if existed else "skipped", "" if existed else "already gone")
    if kind == "systemd-unit" and target is not None:
        run(["systemctl", "--user", "disable", "--now", step.name])
        existed = target.exists()
        _unlink(target)
        return Result(step.id, "done" if existed else "skipped", "" if existed else "already gone")
    if kind == "windows-task":
        run(["schtasks", "/End", "/TN", step.name])
        code = run(["schtasks", "/Delete", "/TN", step.name, "/F"])
        return Result(step.id, "done" if code == 0 else "failed", "" if code == 0 else f"schtasks exited with {code}")
    if kind == "client-entry":
        client = clients.BY_ID[step.name]
        change = clients.plan_removal(client, env.host)
        if change is None:
            return Result(step.id, "skipped", "the entry is already gone")
        outcome = clients.write(change)
        return Result(step.id, "done", f"backup: {outcome.backup}" if outcome.backup else "")
    if kind == "client-hooks":
        removal = extras.plan_hook_removal(env.host)
        if removal is None:
            return Result(step.id, "skipped", "no TAM hook entries left")
        outcome = extras.apply_hook_removal(removal)
        return Result(step.id, "done", f"backup: {outcome.backup}" if outcome.backup else "")
    if target is None:
        return Result(step.id, "failed", "the step has no target")
    if kind == "kept":
        return Result(step.id, "skipped", step.note)
    if kind == "data":
        if not confirm_data(target):
            return Result(step.id, "skipped", "deletion was not confirmed; the memory directory is kept")
        if target != env.memory_dir or not target.is_dir():
            return Result(step.id, "skipped", "the memory directory is not there")
        _guard(target, env, data=True)
        shutil.rmtree(target)
        return Result(step.id, "done")
    _guard(target, env, data=False)
    if kind == "restore":
        return _restore_hook(step, target, env)
    if kind == "hook-runtime":
        removed, left = _remove_runtime(target, _runtime_names(env, ".ps1" if env.host.system == "Windows" else ".sh"))
        return Result(step.id, "done", f"{left} file(s) that are not TAM's stay in {target}" if left else "")
    if kind == "file" and step.id.startswith("hooks:file:"):
        source = env.shipped_hooks / target.name
        if target.exists() and not _is_shipped(target, source):
            return Result(step.id, "skipped", "kept: modified or not installed by TAM")
    if kind == "file":
        existed = target.exists()
        _unlink(target)
        return Result(step.id, "done" if existed else "skipped", "" if existed else "already gone")
    if kind == "directory":
        if not target.is_dir():
            return Result(step.id, "skipped", "already gone")
        shutil.rmtree(target)
        return Result(step.id, "done")
    return Result(step.id, "failed", f"unknown step kind {kind}")


def execute(plan: Plan, env: Environment, run: Runner = _run,
            confirm_data: Callable[[Path], bool] = lambda _path: False) -> list[Result]:
    """Run every step; a failing step is reported and the rest still run."""
    results = []
    reload_units = False
    for step in plan.steps:
        try:
            result = _execute(step, env, run, confirm_data)
        except (WizardError, OSError) as exc:
            result = Result(step.id, "failed", str(exc))
        reload_units |= step.kind == "systemd-unit" and result.status == "done"
        results.append(result)
    if reload_units:
        run(["systemctl", "--user", "daemon-reload"])
    return results


# --- command line ---------------------------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tam uninstall", description="Remove what the installers added, as a plan. "
                                "Your memories are kept unless you pass --delete-data and confirm.")
    p.add_argument("--dry-run", action="store_true", help="print the plan and stop; changes nothing")
    p.add_argument("--yes", action="store_true", help="do not ask before running the plan (never deletes data)")
    p.add_argument("--json", action="store_true", help="print the plan (and the results) as JSON")
    data = p.add_mutually_exclusive_group()
    data.add_argument("--keep-data", action="store_true", help="keep the memory directory (the default)")
    data.add_argument("--delete-data", action="store_true",
                      help=f"also delete the memory directory; asks you to type {CONFIRM_WORD} (--yes does not skip it)")
    return p


def _describe(step: Step) -> str:
    where = f"  {step.target}" if step.target else ""
    note = f"\n        {step.note}" if step.note else ""
    command = f"\n        run: {step.command}" if step.command else ""
    error = f"\n        PROBLEM: {step.error}" if step.error else ""
    return f"  [{step.kind}] {step.name}{where}{note}{command}{error}"


def _print_plan(plan: Plan, out: TextIO) -> None:
    out.write(f"tam uninstall plan ({plan.platform}):\n")
    if not plan.steps:
        out.write("  nothing to remove\n")
    out.writelines(_describe(step) + "\n" for step in plan.steps)
    out.writelines(f"  Note: {note}\n" for note in plan.notes)


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None, env: Environment | None = None,
         out: TextIO | None = None, stdin: TextIO | None = None, run: Runner = _run) -> int:
    out = out or sys.stdout
    stdin = stdin or sys.stdin
    try:
        args = parser().parse_args(list(argv if argv is not None else sys.argv[1:]))
    except SystemExit as exc:
        return USAGE_ERROR if exc.code else 0
    env = env or Environment.current(os.environ if environ is None else environ)
    plan = build_plan(env, delete_data=args.delete_data)
    problems = [step for step in plan.steps if step.error]
    if args.dry_run:
        if args.json:
            out.write(json.dumps({"dry_run": True, "plan": plan.to_dict(), "results": []}, indent=2) + "\n")
        else:
            _print_plan(plan, out)
            out.write("Dry run: nothing was changed.\n")
        return FAILED if problems else 0
    interactive = stdin.isatty()
    if not args.json:
        _print_plan(plan, out)
    if not args.yes:
        if args.json or not interactive:
            sys.stderr.write("tam uninstall: pass --yes to run the plan without a prompt, or --dry-run to only see it\n")
            return USAGE_ERROR
        out.write("Run this plan? [y/N] ")
        out.flush()
        if stdin.readline().strip().lower() not in ("y", "yes"):
            out.write("Cancelled. Nothing was changed.\n")
            return 0

    def confirm_data(path: Path) -> bool:
        if not interactive:
            return False
        out.write(f"Permanently delete {path} and every memory in it? Type {CONFIRM_WORD} to confirm: ")
        out.flush()
        return stdin.readline().strip() == CONFIRM_WORD

    results = execute(plan, env, run, confirm_data)
    failed = [r for r in results if r.status == "failed"]
    if args.json:
        out.write(json.dumps({"dry_run": False, "plan": plan.to_dict(), "results": [asdict(r) for r in results],
                              "ok": not failed}, indent=2) + "\n")
    else:
        out.writelines(f"  {r.status.upper():8} {r.id}" + (f": {r.detail}" if r.detail else "") + "\n" for r in results)
        out.write(f"{len(failed)} step(s) failed.\n" if failed else "Done.\n")
    return FAILED if failed else 0


if __name__ == "__main__":
    sys.exit(main())
