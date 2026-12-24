"""Client registration for installers: `python -m setup_wizard.register --client cursor ...` or `tam setup register`.

install.sh, install.ps1 and the npm wrapper call this instead of writing client configs themselves. A config that does
not parse is reported and left untouched while the other clients are still handled; every write to an existing
config is backed up first and read back afterwards (see safe_write). --dry-run only reports.
"""
import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TextIO

from setup_wizard import clients, extras, upgrade
from setup_wizard.contracts import WizardError
from setup_wizard.files import deferred_interrupts
from setup_wizard.locations import install_root, locate_memory_dir
from setup_wizard.safe_write import WriteOutcome

USAGE_ERROR = 64
FAILED = 1
SECRET_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD")


class NotRegistered(Exception):
    """A config file was written but does not read back with the memory entry."""


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tam setup register",
                                description="Register the local memory server with MCP clients (for installers).")
    p.add_argument("--client", action="append", required=True, choices=[c.id for c in clients.CLIENTS])
    p.add_argument("--memory-dir", type=Path, help="default: TAM_MEMORY_DIR or ~/.tam")
    launch = p.add_mutually_exclusive_group()
    launch.add_argument("--command", help="server command; default: this installation's total-agent-memory")
    launch.add_argument("--shared-daemon", action="store_true",
                        help="register `tam proxy`: every client session shares one warm daemon "
                             "(opt-in; see docs/shared-daemon.md)")
    p.add_argument("--arg", action="append", default=[], help="server argument (repeatable)")
    p.add_argument("--env", action="append", default=[], metavar="KEY=VALUE", help="extra server env (repeatable)")
    p.add_argument("--hooks", action=argparse.BooleanOptionalAction, default=None,
                   help="Claude Code hooks (default: on when claude-code is registered)")
    p.add_argument("--overwrite-hooks", action="store_true", help="replace hook scripts that already exist")
    p.add_argument("--skills", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--unregister", action="store_true", help="remove the memory entry (and hooks) instead")
    p.add_argument("--dry-run", action="store_true",
                   help="print the file and the entry that would be added, replaced or removed; write nothing")
    return p


def _env(pairs: list[str]) -> dict[str, str]:
    env = {}
    for pair in pairs:
        key, separator, value = pair.partition("=")
        if not separator or not key.strip():
            raise WizardError(f"--env {pair!r}: expected KEY=VALUE")
        env[key.strip()] = value
    return env


def _entry(client: clients.Client, host: clients.Host, args: argparse.Namespace, memory_dir: Path,
           extra_env: Mapping[str, str]) -> clients.ServerEntry:
    existing = clients.current_entry(client, host) or {}
    env = {str(k): str(v) for k, v in (existing.get("env") or {}).items()}
    env.update({"TAM_MEMORY_DIR": str(memory_dir), **extra_env})
    if args.command:
        return clients.ServerEntry(args.command, tuple(args.arg), env)
    if args.shared_daemon:
        return clients.proxy_entry(env)
    return clients.server_entry(env)


def _report(outcome: WriteOutcome, label: str, done: str, out: TextIO) -> None:
    if outcome.status == "unchanged":
        out.write(f"  OK: {label}: {outcome.path} is already up to date (nothing written, no backup)\n")
        return
    out.write(f"  OK: {done} {outcome.path}\n")
    if outcome.backup:
        out.write(f"  OK: backup of the previous {outcome.path.name} saved to {outcome.backup}\n")


def _fail(failures: dict[str, str], key: str, exc: Exception, err: TextIO) -> None:
    failures[key] = str(exc)
    err.write(f"  ERROR: {key}: {exc}\n  Nothing was written for {key}.\n")


def _finish(failures: dict[str, str], err: TextIO) -> int:
    if not failures:
        return 0
    err.write(f"  FAILED: {', '.join(failures)} (the other clients were handled); fix the files above and run again\n")
    return FAILED


def register(args: argparse.Namespace, environ: Mapping[str, str], host: clients.Host, out: TextIO,
             err: TextIO | None = None) -> int:
    err = err or sys.stderr
    root = install_root()
    memory_dir = (args.memory_dir.expanduser() if args.memory_dir else locate_memory_dir(environ)).resolve()
    extra_env = _env(args.env)
    ids = list(dict.fromkeys(args.client))
    changes: list[clients.Change] = []
    failures: dict[str, str] = {}
    for client_id in ids:
        client = clients.BY_ID[client_id]
        try:
            entry = _entry(client, host, args, memory_dir, extra_env)
            private = any(hint in key.upper() for key in entry.env for hint in SECRET_HINTS)
            changes.append(clients.plan(client, entry, host, private, root))
        except WizardError as exc:
            _fail(failures, client_id, exc, err)
    hooks = args.hooks if args.hooks is not None else "claude-code" in ids
    hook_plan = None
    if hooks and "claude-code" in ids and extras.hooks_available(root, host):
        try:
            hook_plan = extras.plan_hooks(root, host, args.overwrite_hooks, memory_dir)
        except WizardError as exc:
            _fail(failures, "claude-code hooks", exc, err)
    copies = extras.skill_copies(root, host, ids) if args.skills else []
    if args.dry_run:
        out.writelines(f"  DRY-RUN: {line}\n" for change in changes for line in clients.describe_change(change, host))
        if hook_plan is not None:
            out.writelines(f"  DRY-RUN: {line}\n" for line in extras.describe_hooks(hook_plan))
        out.writelines(f"  DRY-RUN: skill would be installed to {target}\n" for _source, target in copies)
        out.write("  DRY-RUN: nothing was written.\n")
        return _finish(failures, err)
    registered = [change.client.id for change in changes]
    with deferred_interrupts():
        for change in list(changes):
            try:
                outcome = clients.write(change)
            except (WizardError, OSError) as exc:
                _fail(failures, change.client.id, exc, err)
                changes.remove(change)
                continue
            _report(outcome, change.client.label, f"MCP memory registered for {change.client.label} in", out)
            out.writelines(f"  OK: {note}\n" for note in change.notes)
        if hook_plan is not None:
            try:
                copied, skipped, settings_write = extras.write_hooks(hook_plan)
            except (WizardError, OSError) as exc:
                _fail(failures, "claude-code hooks", exc, err)
            else:
                out.write(f"  OK: Hooks synced to {host.home / '.claude' / 'hooks'} (copied={copied}, skipped={skipped})\n")
                if hook_plan.plugin_active:
                    out.write(f"  OK: the {extras.PLUGIN_NAME} plugin is enabled and already provides the hooks; "
                              f"none were added to {hook_plan.settings} (they would run twice)\n")
                else:
                    _report(settings_write, "Claude Code hooks",
                            f"Hooks registered ({', '.join(sorted(set(hook_plan.added))) or 'already present'}) in", out)
        out.writelines(f"  OK: skill installed to {target}\n" for target in extras.apply_skills(copies))
        done_ids = [client_id for client_id in registered if client_id not in failures]
        record = upgrade.record_registration(environ, host, memory_dir, done_ids) if done_ids else None
    missing = [str(change.path) for change in changes if clients.current_entry(change.client, host) is None]
    if missing:
        raise NotRegistered(", ".join(missing))
    if record is not None:
        out.write(f"  OK: setup record {record} (personal mode)\n")
    for change in changes:
        if change.client.restart:
            out.write(f"  Next: {change.client.restart}\n")
    return _finish(failures, err)


def unregister(args: argparse.Namespace, host: clients.Host, out: TextIO, err: TextIO | None = None) -> int:
    err = err or sys.stderr
    failures: dict[str, str] = {}
    removals: list[clients.Change] = []
    for client_id in dict.fromkeys(args.client):
        try:
            change = clients.plan_removal(clients.BY_ID[client_id], host)
        except WizardError as exc:
            _fail(failures, client_id, exc, err)
            continue
        if change is not None:
            removals.append(change)
    hook_removal = None
    if "claude-code" in args.client:
        try:
            hook_removal = extras.plan_hook_removal(host)
        except WizardError as exc:
            _fail(failures, "claude-code hooks", exc, err)
    if args.dry_run:
        out.writelines(f"  DRY-RUN: {line}\n" for change in removals for line in clients.describe_change(change, host))
        if "claude-code" in args.client:
            out.writelines(f"  DRY-RUN: {line}\n"
                           for line in extras.describe_hook_removal(hook_removal, host.home / ".claude" / "settings.json"))
        out.write("  DRY-RUN: nothing was written.\n")
        return _finish(failures, err)
    with deferred_interrupts():
        for change in removals:
            try:
                outcome = clients.write(change)
            except (WizardError, OSError) as exc:
                _fail(failures, change.client.id, exc, err)
                continue
            _report(outcome, change.client.label, "removed the memory entry from", out)
        if hook_removal is not None:
            try:
                outcome = extras.apply_hook_removal(hook_removal)
            except (WizardError, OSError) as exc:
                _fail(failures, "claude-code hooks", exc, err)
            else:
                _report(outcome, "Claude Code hooks", "removed memory hooks from", out)
    return _finish(failures, err)


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None,
         host: clients.Host | None = None, out: TextIO | None = None) -> int:
    out = out or sys.stdout
    env = os.environ if environ is None else environ
    try:
        args = parser().parse_args(list(argv if argv is not None else sys.argv[1:]))
    except SystemExit as exc:
        return USAGE_ERROR if exc.code else 0
    host = host or clients.Host.current()
    try:
        return unregister(args, host, out) if args.unregister else register(args, env, host, out)
    except (WizardError, ValueError) as exc:
        sys.stderr.write(f"  ERROR: {exc}\n" + ("" if args.unregister else "  Nothing was changed.\n"))
        return FAILED
    except NotRegistered as exc:
        sys.stderr.write(f"  ERROR: the memory entry is missing after writing {exc}\n")
        return FAILED
    except OSError as exc:
        sys.stderr.write(f"  ERROR: could not write {exc.filename or ''}: {exc.strerror}\n")
        return FAILED


if __name__ == "__main__":
    from stdio_utf8 import never_fail_on_output

    never_fail_on_output()
    sys.exit(main())
