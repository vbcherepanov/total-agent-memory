"""`tam doctor [--json] [--fix] [--dry-run] [--check-updates] [--scan-secrets]`: report, and repair what is safe."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from doctor.checks import CHECKS
from doctor.model import STATUSES, Check, CheckResult, Context, fail

EXIT_OK = 0
EXIT_FAILED = 1
REPORT_SCHEMA = 1
BADGES = {"ok": "[ OK ]", "warn": "[WARN]", "fail": "[FAIL]", "skipped": "[skip]"}
INDENT = "       "


@dataclass
class Entry:
    check: Check
    result: CheckResult
    fix_result: dict[str, Any] | None = None


def _run_one(check: Check, ctx: Context) -> CheckResult:
    try:
        return check.run(ctx)
    except Exception as error:  # noqa: BLE001 - one broken check must not hide the others
        return fail(f"the check itself crashed: {type(error).__name__}", crashed=type(error).__name__)


def run_checks(ctx: Context, checks: Sequence[Check] = CHECKS, *, fix: bool = False,
               dry_run: bool = False) -> list[Entry]:
    """Run every check; with `fix`, apply (or with `dry_run`, only list) the safe fixes and re-run those checks."""
    entries = [Entry(check, _run_one(check, ctx)) for check in checks]
    if not (fix or dry_run):
        return entries
    for entry in entries:
        found = entry.result.fix
        if entry.result.status not in ("warn", "fail") or found is None or found.apply is None:
            continue
        if dry_run:
            entry.fix_result = {"applied": False, "dry_run": True, "message": f"would apply: {found.description}"}
            continue
        try:
            message = found.apply()
            entry.fix_result = {"applied": True, "dry_run": False, "message": message}
        except OSError as error:
            entry.fix_result = {"applied": False, "dry_run": False, "message": f"fix failed: {error}"}
            continue
        entry.result = _run_one(entry.check, ctx)
    return entries


def exit_code(entries: Sequence[Entry]) -> int:
    return EXIT_FAILED if any(entry.result.status == "fail" for entry in entries) else EXIT_OK


def summary(entries: Sequence[Entry]) -> dict[str, int]:
    return {status: sum(1 for entry in entries if entry.result.status == status) for status in STATUSES}


def build_report(ctx: Context, entries: Sequence[Entry], mode: str) -> dict[str, Any]:
    def describe(entry: Entry) -> dict[str, Any]:
        found = entry.result.fix
        return {"id": entry.check.id, "title": entry.check.title, "status": entry.result.status,
                "message": entry.result.message, "evidence": dict(entry.result.evidence),
                "fix": None if found is None else {"description": found.description, "command": found.command,
                                                   "auto": found.auto},
                "fix_result": entry.fix_result}

    return {"schema": REPORT_SCHEMA, "version": ctx.installed_version, "memory_dir": str(ctx.memory_dir),
            "mode": mode, "exit_code": exit_code(entries), "summary": summary(entries),
            "checks": [describe(entry) for entry in entries]}


def render_text(report: dict[str, Any]) -> str:
    lines = [f"tam doctor {report['version']}   memory dir: {report['memory_dir']}"]
    for item in report["checks"]:
        lines.append(f"{BADGES[item['status']]} {item['title']}: {item['message']}")
        fix = item["fix"]
        if item["status"] in ("warn", "fail") and fix:
            lines.append(f"{INDENT}fix: {fix['description']}" + ("  (applied by --fix)" if fix["auto"] else ""))
            if fix["command"]:
                lines.append(f"{INDENT}run: {fix['command']}")
        if item["fix_result"]:
            lines.append(f"{INDENT}{item['fix_result']['message']}")
    counts = report["summary"]
    lines.append("Summary: " + ", ".join(f"{counts[status]} {status}" for status in STATUSES))
    return "\n".join(lines) + "\n"


def _with_release_lookup(ctx: Context) -> Context:
    from config import get_update_repo
    from updater import http_fetch, latest_release

    def lookup():
        return latest_release(ctx.memory_dir, http_fetch, repo=get_update_repo(), now=ctx.now)

    return dataclasses.replace(ctx, release_lookup=lookup)


def main(argv: list[str], *, ctx: Context | None = None, out: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tam doctor", description="Check this install and say how to fix it.")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    parser.add_argument("--fix", action="store_true", help="apply the fixes marked safe (never touches client "
                        "configs or deletes data)")
    parser.add_argument("--dry-run", action="store_true", help="show which safe fixes would be applied; changes "
                        "nothing")
    parser.add_argument("--check-updates", action="store_true", help="compare with the latest release (one "
                        "anonymous HTTPS request)")
    parser.add_argument("--scan-secrets", action="store_true", help="scan the whole store for stored credentials")
    parser.add_argument("--memory-dir", type=Path, help="memory directory (default: TAM_MEMORY_DIR or ~/.tam)")
    args = parser.parse_args(argv)
    out = out or sys.stdout
    if ctx is None:
        import os

        from setup_wizard.locations import locate_memory_dir

        root = args.memory_dir or locate_memory_dir(os.environ)
        ctx = Context.current(root, scan_secrets=args.scan_secrets, check_updates=args.check_updates)
        if args.check_updates:
            ctx = _with_release_lookup(ctx)
    mode = "dry-run" if args.dry_run else "fix" if args.fix else "report"
    entries = run_checks(ctx, fix=args.fix, dry_run=args.dry_run)
    report = build_report(ctx, entries, mode)
    out.write((json.dumps(report, indent=2, sort_keys=True, default=str) + "\n") if args.json else render_text(report))
    return report["exit_code"]
