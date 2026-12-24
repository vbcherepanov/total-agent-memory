"""`tam update [--check] [--yes] [--json]`: compare with the latest release and install it where that is safe."""

from __future__ import annotations

import argparse
import json
import platform
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from updater import Fetcher, Outcome, Updater, http_fetch

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
# Statuses that mean the requested update did not happen and the user has to act.
FAILED_STATUSES = frozenset({"failed", "refused", "unknown"})


def build_updater(memory_dir: Path, installed: str, repo: str, fetcher: Fetcher = http_fetch) -> Updater:
    from updater import InstallProbe

    return Updater(memory_dir=memory_dir, installed=installed, probe=InstallProbe.current(), fetcher=fetcher,
                   repo=repo, system=platform.system())


def render(outcome: Outcome, out: TextIO) -> None:
    out.write(f"installed:      {outcome.installed}\n")
    out.write(f"latest:         {outcome.latest or 'unknown'}" + (f" ({outcome.source})" if outcome.source else "")
              + "\n")
    out.write(f"install method: {outcome.method}\n")
    out.write(f"result:         {outcome.status}: {outcome.message}\n")
    if outcome.update_available or outcome.status in ("manual", "notify-only", "refused"):
        out.write(f"upgrade with:   {outcome.command}\n")
    if outcome.status == "updated":
        out.write("restart what still runs the old code:\n")
        for step in outcome.restart:
            out.write(f"  {step}\n")


def main(argv: list[str], *, updater: Updater | None = None, stdin: TextIO | None = None,
         out: TextIO | None = None, confirm: Callable[[str], bool] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tam update", description="Check for a newer release and install it.")
    parser.add_argument("--check", action="store_true", help="only report installed vs latest and the command")
    parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)
    out = out or sys.stdout
    if updater is None:
        from config import get_update_repo
        from paths import memory_dir
        from version import VERSION

        updater = build_updater(memory_dir(), VERSION, get_update_repo())
    if args.check:
        outcome = updater.check(force=True)
    else:
        if not args.yes and not _confirmed(updater, stdin or sys.stdin, out, confirm):
            return EXIT_USAGE
        # Without --yes the confirmation preview has just refreshed the cache.
        outcome = updater.apply(allow_major=True, force=args.yes)
    if args.json:
        out.write(json.dumps(outcome.as_dict(), indent=2, sort_keys=True) + "\n")
    else:
        render(outcome, out)
    return EXIT_FAILED if outcome.status in FAILED_STATUSES else EXIT_OK


def _confirmed(updater: Updater, stdin: TextIO, out: TextIO, confirm: Callable[[str], bool] | None) -> bool:
    """Without --yes an upgrade needs a person at a terminal who agrees."""
    preview = updater.check(force=True)
    if not preview.update_available:
        return True
    question = f"Update {preview.installed} -> {preview.latest} with `{preview.command}`?"
    if confirm is not None:
        return confirm(question)
    if not stdin.isatty():
        out.write("Not a terminal: pass --yes to update without asking, or --check to only look.\n")
        return False
    out.write(question + " [y/N] ")
    out.flush()
    return stdin.readline().strip().lower() in ("y", "yes")
