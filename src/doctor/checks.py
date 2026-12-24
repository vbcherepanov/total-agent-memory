"""The checks of `tam doctor`. Each takes a Context and returns a CheckResult; none of them changes anything.

Output rule: evidence and messages carry paths, counts and versions only. Config files and plists are parsed for
whitelisted fields; nothing read from them is echoed back.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

from doctor import queues
from doctor.model import Check, CheckResult, Context, Fix, fail, ok, skipped, warn

MIB = 1024 * 1024
FREE_WARN_BYTES = 1024 * MIB
FREE_FAIL_BYTES = 200 * MIB
WAL_WARN_BYTES = 256 * MIB
BACKLOG_WARN_DAYS = 7.0
SQLITE_TIMEOUT_SEC = 5.0
PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
GROUP_OTHER_BITS = 0o077
MAX_LISTED = 10
PHASES = ("triple", "enrich")
SCHEDULED_JOBS = ("reflection", "orphan-backfill", "check-updates")
LAUNCH_AGENT_PREFIXES = ("com.claude.memory.", "com.total-agent-memory.")
SYSTEMD_PREFIXES = ("claude-memory-", "total-agent-memory-")
WINDOWS_TASK_PREFIX = "total-agent-memory-"
OLD_ORPHAN_ARGUMENT = re.compile(r"--min-mentions=1(?!\d)")
POWERSHELL_FILE = re.compile(r'-File\s+"([^"]+)"')
HOOK_SUFFIXES = (".sh", ".ps1")
SECRET_FILES = (Path("state") / "http-token", Path("daemon") / "daemon.token", Path("master.key"))
OTHER_PRIVATE_FILES = ("settings.json", "memory.db", "memory.db-wal", "memory.db-shm")
EMBED_PROVIDER_DEFAULT = "fastembed"
UPDATE_STATUS_FILE = "update-status.json"


def _inside(path: Path, roots: tuple[Path, ...]) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return any(resolved == root or root in resolved.parents for root in roots)


# 1. memory dir ------------------------------------------------------------------------------------------------------

def check_memory_dir(ctx: Context) -> CheckResult:
    root = ctx.memory_dir
    if root.exists() and not root.is_dir():
        return fail(f"{root} exists but is not a directory", path=str(root))
    if not root.exists():
        def create() -> str:
            root.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
            return f"created {root}"

        return fail(f"memory directory {root} does not exist", Fix(f"create {root}", apply=create), path=str(root))
    problems: list[str] = []
    status = "ok"
    if not os.access(root, os.W_OK | os.X_OK):
        problems.append("not writable by this user")
        status = "fail"
    if _inside(root, ctx.volatile_roots):
        problems.append("inside a temporary path that the OS may purge")
        status = "warn" if status == "ok" else status
    free = ctx.free_bytes(root)
    if free < FREE_FAIL_BYTES:
        problems.append(f"only {free // MIB} MiB free")
        status = "fail"
    elif free < FREE_WARN_BYTES:
        problems.append(f"only {free // MIB} MiB free")
        status = "warn" if status == "ok" else status
    evidence = {"path": str(root), "free_mib": free // MIB}
    if not problems:
        return ok(f"{root} is writable, {free // MIB} MiB free", **evidence)
    fix = Fix("move the memory directory to a persistent, writable disk with free space "
              "(set TAM_MEMORY_DIR) and free up space") if status != "ok" else None
    return CheckResult(status, f"{root}: " + "; ".join(problems), evidence, fix)  # type: ignore[arg-type]


# 2. SQLite ----------------------------------------------------------------------------------------------------------

def _shipped_migration(directory: Path) -> int | None:
    versions = [int(match.group(1)) for path in directory.glob("*.sql") if (match := re.match(r"(\d+)_", path.name))]
    return max(versions) if versions else None


def _applied_migration(db: sqlite3.Connection) -> int | None:
    try:
        rows = [row[0] for row in db.execute("SELECT version FROM migrations")]
    except sqlite3.DatabaseError:
        return None
    numbers = [int(v) for v in rows if str(v).isdigit()]
    return max(numbers) if numbers else None


def check_sqlite(ctx: Context) -> CheckResult:
    database = ctx.memory_dir / "memory.db"
    if not database.is_file():
        return skipped("no memory.db yet (created on first save)")
    try:
        with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True,
                                     timeout=SQLITE_TIMEOUT_SEC)) as db:
            verdict = [str(row[0]) for row in db.execute("PRAGMA quick_check")]
            applied = _applied_migration(db)
    except sqlite3.DatabaseError as error:
        return fail(f"memory.db cannot be read: {error}", Fix("restore the newest snapshot from "
                    f"{ctx.memory_dir / 'backups'} (stop all TAM processes first)"))
    shipped = _shipped_migration(ctx.migrations_dir)
    wal = database.with_name(database.name + "-wal")
    wal_bytes = wal.stat().st_size if wal.is_file() else 0
    evidence = {"quick_check": verdict[:3], "wal_mib": wal_bytes // MIB, "applied_migration": applied,
                "shipped_migration": shipped}
    if verdict != ["ok"]:
        return fail("PRAGMA quick_check reports corruption", Fix(
            f"stop all TAM processes and restore the newest snapshot from {ctx.memory_dir / 'backups'}"), **evidence)
    if shipped is None or applied is None:
        return warn("cannot compare the applied schema with the shipped one (migrations table or files missing)",
                    **evidence)
    if applied > shipped:
        return fail(f"database schema {applied:03d} is newer than the installed code ({shipped:03d}): a downgrade "
                    "or an old client", Fix("upgrade the installed code", command="tam update"), **evidence)
    if applied < shipped:
        return warn(f"database schema {applied:03d} is behind the installed code ({shipped:03d}); migrations run "
                    "when a TAM server next starts", Fix("start the server once", command="tam daemon start"),
                    **evidence)
    if wal_bytes > WAL_WARN_BYTES:
        return warn(f"the WAL file is {wal_bytes // MIB} MiB: a long-lived reader blocks checkpoints",
                    Fix("stop TAM servers, then checkpoint",
                        command=f"sqlite3 {database} 'PRAGMA wal_checkpoint(TRUNCATE)'"), **evidence)
    return ok(f"integrity ok, schema {applied:03d} matches the code", **evidence)


# 3 + 4. daemon -----------------------------------------------------------------------------------------------------

def _daemon_state(ctx: Context):
    from tam_daemon.registry import DaemonPaths, RegistryError, lock_is_held, read_record

    paths = DaemonPaths.for_memory_dir(ctx.memory_dir)
    running = lock_is_held(paths.lock)
    try:
        return paths, running, read_record(paths), None
    except RegistryError as error:
        return paths, running, None, str(error)


def check_version(ctx: Context) -> CheckResult:
    _, running, record, _ = _daemon_state(ctx)
    if record is None or not running:
        return skipped("no running daemon to compare with")
    evidence = {"installed": ctx.installed_version, "daemon": record.version, "pid": record.pid}
    if record.version == ctx.installed_version:
        return ok(f"daemon and installed code are both {record.version}", **evidence)
    return warn(f"the running daemon is {record.version} but {ctx.installed_version} is installed: it still runs "
                "the old code", Fix("restart it", command="tam daemon restart"), **evidence)


def check_daemon(ctx: Context) -> CheckResult:
    from tam_daemon import client
    from tam_daemon.registry import RegistryError, read_token

    paths, running, record, error = _daemon_state(ctx)
    start = Fix("start the shared daemon", command="tam daemon start")
    cold = "prompt hints use the slower cold path (a fresh process per prompt) until it runs"
    if error is not None:
        return warn(f"the daemon registry is unreadable ({error}); {cold}", start)
    if record is None:
        return warn(f"no daemon is registered; {cold}", start)
    if not running:
        return warn(f"the registry points at a daemon that is not running (stale); {cold}", start,
                    pid=record.pid, port=record.port)
    try:
        endpoint = client.DaemonEndpoint(record, read_token(paths))
    except RegistryError as problem:
        return warn(f"the daemon is running but its token is unusable ({problem})", Fix(
            "restart it", command="tam daemon restart"))
    answer = (ctx.daemon_health or client.health)(endpoint)
    evidence = {"pid": record.pid, "port": record.port, "version": record.version}
    if answer is None:
        return warn(f"the daemon is registered on port {record.port} but does not answer /internal/health; {cold}",
                    Fix("restart it", command="tam daemon restart"), **evidence)
    return ok(f"daemon answers on port {record.port} (pid {record.pid})",
              status=str(answer.get("status", "")), **evidence)


# 5. hooks -----------------------------------------------------------------------------------------------------------

def _hook_commands(settings: Path) -> Iterator[str]:
    data = json.loads(settings.read_text(encoding="utf-8"))
    hooks = data.get("hooks") if isinstance(data, dict) else None
    for blocks in (hooks or {}).values():
        for block in blocks if isinstance(blocks, list) else []:
            for hook in block.get("hooks", []) if isinstance(block, dict) else []:
                if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                    yield hook["command"]


def _script_of(command: str, windows: bool) -> str | None:
    """The script path in a hook command; None for commands that use variables or are not a plain script."""
    if "$" in command:
        return None
    if windows:
        match = POWERSHELL_FILE.search(command)
        return match.group(1) if match else None
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    return next((word for word in words if "/" in word), None)


def _shipped_hook_names(root: Path) -> frozenset[str]:
    directory = root / "hooks"
    return frozenset(p.name for p in directory.iterdir() if p.suffix in HOOK_SUFFIXES) if directory.is_dir() \
        else frozenset()


def check_hooks(ctx: Context) -> CheckResult:
    settings = ctx.home / ".claude" / "settings.json"
    if not settings.is_file():
        return skipped("no Claude Code settings.json: no hooks registered")
    try:
        commands = list(_hook_commands(settings))
    except (OSError, ValueError, AttributeError):
        return warn("~/.claude/settings.json is not valid JSON; hooks cannot be checked")
    shipped = _shipped_hook_names(ctx.install_root)
    scripts = []
    for command in commands:
        script = _script_of(command, not ctx.posix)
        if script and (Path(script).name in shipped or "total-agent-memory" in script or "/.tam/" in script):
            scripts.append(Path(script).expanduser())
    if not scripts:
        return skipped("Claude Code has no TAM hooks registered")
    missing = sorted({str(path) for path in scripts if not path.is_file()})
    not_executable = sorted({str(path) for path in scripts if path.is_file() and ctx.posix
                             and not os.access(path, os.X_OK)})
    evidence = {"hooks": len(scripts), "missing": missing[:MAX_LISTED], "not_executable": not_executable[:MAX_LISTED]}
    if missing:
        return fail(f"{len(missing)} registered hook script(s) no longer exist (stale paths after an upgrade or "
                    "move)", Fix("copy the current hooks and refresh the registration", command="tam setup --hooks"),
                    **evidence)
    if not_executable:
        def make_executable() -> str:
            for name in not_executable:
                mode = Path(name).stat().st_mode
                Path(name).chmod(mode | stat.S_IXUSR)
            return f"made {len(not_executable)} hook script(s) executable"

        return warn(f"{len(not_executable)} hook script(s) are not executable",
                    Fix("chmod u+x the hook scripts", apply=make_executable), **evidence)
    return ok(f"{len(scripts)} registered hook script(s) exist and are executable", hooks=len(scripts))


# 6. MCP registration -----------------------------------------------------------------------------------------------

def _entry_problem(entry: dict, environ) -> str | None:
    command = str(entry.get("command") or "")
    if not command:
        return None
    path = Path(command).expanduser()
    found = path.exists() if path.is_absolute() else shutil.which(command, path=environ.get("PATH")) is not None
    if not found:
        return f"command not found: {command}"
    args = entry.get("args")
    script = args[0] if isinstance(args, list) and args and isinstance(args[0], str) else ""
    if script.endswith(".py") and Path(script).is_absolute() and not Path(script).exists():
        return f"script not found: {script}"
    return None


def check_mcp(ctx: Context) -> CheckResult:
    from setup_wizard.clients import CLIENTS, ConfigError, Host, current_entry

    host = Host(ctx.home, ctx.system, ctx.environ, lambda name: shutil.which(name, path=ctx.environ.get("PATH")))
    registered, problems, unreadable = [], {}, []
    for client in CLIENTS:
        if client.format == "aider-read" or not client.config(host).exists():
            continue
        try:
            entry = current_entry(client, host)
        except (ConfigError, OSError, ValueError):
            unreadable.append(client.id)
            continue
        if entry is None:
            continue
        registered.append(client.id)
        problem = _entry_problem(entry, ctx.environ)
        if problem:
            problems[client.id] = problem
    evidence = {"registered": registered, "broken": problems, "unreadable": unreadable}
    if problems:
        return fail(f"{len(problems)} client(s) point at a missing program: {', '.join(sorted(problems))}",
                    Fix("register the current install with the client(s)", command="tam setup register"), **evidence)
    if unreadable:
        return warn(f"config of {', '.join(unreadable)} cannot be parsed; fix or move it", **evidence)
    if not registered:
        return warn("no MCP client has the memory server registered", Fix("run the setup wizard",
                    command="tam setup"), **evidence)
    return ok(f"registered with {', '.join(registered)}; the commands exist", **evidence)


# 7. secret files ---------------------------------------------------------------------------------------------------

def check_secret_files(ctx: Context) -> CheckResult:
    if not ctx.posix:
        return skipped("file modes are not meaningful on Windows (the profile ACL protects the directory)")
    secrets = [ctx.memory_dir / name for name in SECRET_FILES]
    others = [ctx.memory_dir / name for name in OTHER_PRIVATE_FILES]
    exposed = [path for path in [*secrets, *others] if path.is_file() and stat.S_IMODE(path.stat().st_mode) & GROUP_OTHER_BITS]
    if not exposed:
        return ok("token, key and database files are owner-only")
    names = [str(path.relative_to(ctx.memory_dir)) for path in exposed]

    def tighten() -> str:
        for path in exposed:
            path.chmod(PRIVATE_FILE_MODE)
        return f"chmod 600 on {len(exposed)} file(s)"

    status = "fail" if any(path in secrets for path in exposed) else "warn"
    return CheckResult(status, f"{len(exposed)} private file(s) readable by other users: {', '.join(names)}",
                       {"exposed": names}, Fix("chmod 600 the files", command="chmod 600 " + " ".join(
                           shlex.quote(str(path)) for path in exposed), apply=tighten))


# 8. model cache -----------------------------------------------------------------------------------------------------

def check_model_cache(ctx: Context) -> CheckResult:
    provider = (ctx.environ.get("MEMORY_EMBED_PROVIDER") or EMBED_PROVIDER_DEFAULT).lower()
    if provider != EMBED_PROVIDER_DEFAULT:
        return skipped(f"embeddings come from the {provider} provider; no local model cache")
    configured = ctx.environ.get("TAM_MODEL_CACHE") or ctx.environ.get("FASTEMBED_CACHE_PATH")
    hint = Fix("pin the cache to a persistent directory (the models, ~500 MB, download once more)",
               command="export TAM_MODEL_CACHE=~/.tam/models")
    if not configured:
        return warn("no model cache is configured: fastembed then uses the system temp dir, which the OS purges, "
                    "and a half-purged cache makes it fall back to a heavier model", hint)
    path = Path(configured).expanduser()
    if _inside(path, ctx.volatile_roots):
        return warn(f"the model cache {path} is inside a temporary path", hint, path=str(path))
    return ok(f"model cache is {path}", path=str(path))


# 9. LLM -------------------------------------------------------------------------------------------------------------

def check_llm(ctx: Context) -> CheckResult:
    probe = ctx.llm_available
    if probe is None:
        from config import has_llm as probe
    available = {}
    for phase in PHASES:
        try:
            available[phase] = bool(probe(phase))
        except Exception:  # noqa: BLE001 - a broken provider setting must not abort the report
            available[phase] = False
    if all(available.values()):
        return ok("an LLM is configured for graph extraction and enrichment", **available)
    off = [phase for phase, usable in available.items() if not usable]
    return ok("no LLM for " + " and ".join(off) + ": graph extraction / deep enrichment are off (not an error; "
              "set MEMORY_LLM_PROVIDER or run Ollama to enable them)", **available)


# 10. queues ---------------------------------------------------------------------------------------------------------

def check_queues(ctx: Context) -> CheckResult:
    reports = queues.collect(ctx.memory_dir, ctx.now_dt)
    present = [r for r in reports if r.available]
    if not present:
        return skipped("no queue tables or extract-queue files yet")
    findings, commands = [], []
    by_name = {spec.name: spec for spec in queues.QUEUES}
    for report in present:
        if report.failed:
            findings.append(f"{report.label}: {report.failed} failed")
            if report.name in by_name and by_name[report.name].retryable:
                commands.append(f"tam queue retry {report.name}")
        if report.stuck:
            findings.append(f"{report.label}: {report.stuck} stuck in processing")
        if report.oldest_backlog_days is not None and report.oldest_backlog_days > BACKLOG_WARN_DAYS:
            findings.append(f"{report.label}: backlog {report.oldest_backlog_days:.0f} days old")
    evidence = {report.name: report.as_dict() for report in present}
    if not findings:
        return ok("queues are drained or moving", **evidence)
    fix = Fix("re-queue the failed rows" if commands else "start a worker (reflection, daemon or server) so the "
              "backlog is claimed and stuck rows are reclaimed", command=" && ".join(commands) or "tam daemon start")
    return warn("; ".join(findings), fix, **evidence)


# 11. scheduled jobs ------------------------------------------------------------------------------------------------

def _plist_old_argument(path: Path) -> bool:
    try:
        return bool(OLD_ORPHAN_ARGUMENT.search(path.read_text(encoding="utf-8", errors="replace")))
    except OSError:
        return False


def _scheduled_darwin(ctx: Context) -> tuple[list[str], bool]:
    agents = ctx.home / "Library" / "LaunchAgents"
    found, old = [], False
    for job in SCHEDULED_JOBS:
        for prefix in LAUNCH_AGENT_PREFIXES:
            plist = agents / f"{prefix}{job}.plist"
            if plist.is_file():
                found.append(job)
                old = old or (job == "orphan-backfill" and _plist_old_argument(plist))
                break
    return found, old


def _scheduled_linux(ctx: Context) -> tuple[list[str], bool]:
    config = Path(ctx.environ["XDG_CONFIG_HOME"]) if ctx.environ.get("XDG_CONFIG_HOME") else ctx.home / ".config"
    units = config / "systemd" / "user"
    found, old = [], False
    for job in SCHEDULED_JOBS:
        suffixes = ("path", "timer") if job == "reflection" else ("timer",)
        for prefix in SYSTEMD_PREFIXES:
            if any((units / f"{prefix}{job}.{suffix}").is_file() for suffix in suffixes):
                found.append(job)
                service = units / f"{prefix}{job}.service"
                old = old or (job == "orphan-backfill" and _plist_old_argument(service))
                break
    return found, old


def _scheduled_windows(ctx: Context) -> tuple[list[str], bool]:
    found = [job for job in SCHEDULED_JOBS
             if ctx.run_command(["schtasks", "/Query", "/TN", WINDOWS_TASK_PREFIX + job])[0] == 0]
    return found, False


def check_scheduled_jobs(ctx: Context) -> CheckResult:
    finders = {"Darwin": _scheduled_darwin, "Linux": _scheduled_linux, "Windows": _scheduled_windows}
    finder = finders.get(ctx.system)
    if finder is None:
        return skipped(f"scheduled jobs are not inspected on {ctx.system}")
    found, old_argument = finder(ctx)
    if not found:
        return skipped("no scheduled jobs installed (normal for pip, uvx and Docker installs)")
    missing = [job for job in SCHEDULED_JOBS if job not in found]
    evidence = {"found": found, "missing": missing, "orphan_backfill_min_mentions_1": old_argument}
    note = ("; orphan-backfill still passes --min-mentions=1 (an old template; the tool now guards itself, "
            "no action needed)") if old_argument else ""
    if missing:
        return warn(f"scheduled job(s) not installed: {', '.join(missing)}{note}",
                    Fix("re-run the installer's background-services step (install.sh or install.ps1)"), **evidence)
    return ok("reflection, orphan-backfill and check-updates are scheduled" + note, **evidence)


# 12. stored secrets (opt-in) ---------------------------------------------------------------------------------------

def check_stored_secrets(ctx: Context) -> CheckResult:
    if not ctx.scan_secrets:
        return skipped("opt-in: it reads the whole store; run `tam doctor --scan-secrets`")
    if not (ctx.memory_dir / "memory.db").is_file():
        return skipped("no memory.db to scan")
    import stored_secrets

    found = stored_secrets.scan(ctx.memory_dir)
    evidence = {"rows": found["rows"], "raw_logs": found["raw_logs"], "tables": sorted(found["tables"])}
    if not found["rows"] and not found["raw_logs"]:
        return ok("no stored credentials found", **evidence)
    return warn(f"{found['rows']} row(s) in {len(found['tables'])} table(s) and {found['raw_logs']} raw log(s) hold "
                "credentials", Fix("back up and redact them", command="tam redact-existing --apply"), **evidence)


# 13. updates --------------------------------------------------------------------------------------------------------

def check_updates(ctx: Context) -> CheckResult:
    from updater import InstallProbe, detect_install_method, is_newer

    if not ctx.check_updates:
        recorded = _read_update_status(ctx.memory_dir)
        if not recorded:
            return skipped("network check is opt-in: run `tam doctor --check-updates`")
        if recorded.get("last_result") == "failed":
            return warn(f"the last automatic update failed: {recorded.get('message', '')}",
                        Fix("update by hand", command="tam update"), last_result="failed")
        if recorded.get("update_available"):
            return warn(f"{recorded.get('latest')} was available at the last check "
                        f"({recorded.get('checked_at')})", Fix("update", command="tam update"),
                        latest=recorded.get("latest"))
        return ok(f"last scheduled check: {recorded.get('last_result')} ({recorded.get('checked_at')})",
                  latest=recorded.get("latest"))
    release = ctx.release_lookup() if ctx.release_lookup else None
    if release is None:
        return warn("could not read the latest release from GitHub or PyPI")
    method = detect_install_method(InstallProbe.current())
    if is_newer(release.version, ctx.installed_version):
        return warn(f"{release.version} is available (installed {ctx.installed_version})",
                    Fix("update", command=method.display), latest=release.version, installed=ctx.installed_version)
    return ok(f"up to date ({ctx.installed_version}; latest {release.version})", latest=release.version)


def _read_update_status(memory_dir: Path) -> dict:
    try:
        data = json.loads((memory_dir / UPDATE_STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


CHECKS: tuple[Check, ...] = (
    Check("memory_dir", "Memory directory", check_memory_dir),
    Check("sqlite", "SQLite database", check_sqlite),
    Check("version", "Running code version", check_version),
    Check("daemon", "Shared daemon", check_daemon),
    Check("hooks", "Client hooks", check_hooks),
    Check("mcp", "MCP registration", check_mcp),
    Check("secret_files", "Token and key file modes", check_secret_files),
    Check("model_cache", "Embedding model cache", check_model_cache),
    Check("llm", "LLM for background phases", check_llm),
    Check("queues", "Background queues", check_queues),
    Check("scheduled_jobs", "Scheduled jobs", check_scheduled_jobs),
    Check("stored_secrets", "Stored credentials", check_stored_secrets),
    Check("updates", "Updates", check_updates),
)
