"""Scheduled check for a newer total-agent-memory release; optionally installs it.

Source of truth: the GitHub releases API of the repository in UPDATE_GH_REPO (default
vbcherepanov/total-agent-memory), PyPI as the fallback. One anonymous HTTPS GET at most once a day; the answer
is cached in the memory dir. The result is logged to <memory dir>/logs/update.log and summarised in
<memory dir>/update-status.json.

Settings (environment):
    TAM_UPDATE_CHECK   0/false switches the scheduled check off entirely (default on)
    UPDATE_GH_REPO     owner/repo to read releases from
    TAM_AUTO_UPDATE    1/true installs patch and minor releases (default off); a new major version only notifies

Usage:
    python src/tools/check_updates.py [--apply]

  --apply   install the newer release now, including a major one (same code path as `tam update --yes`)
"""

from __future__ import annotations

import argparse
import platform
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from updater import Outcome, Updater  # noqa: E402

NOTIFY_TIMEOUT_SEC = 5
NOTIFY_TITLE = "Total Agent Memory update"
# Outcomes worth a desktop notification.
NOTIFY_STATUSES = frozenset({"available", "manual", "notify-only", "refused", "updated", "failed", "deferred"})


def _log(msg: str) -> None:
    sys.stderr.write(f"[check-updates] {msg}\n")
    sys.stderr.flush()


def current_version() -> str:
    try:
        from version import VERSION
        return VERSION
    except Exception:
        return "0.0.0"


def _osa_escape(s: str) -> str:
    """Escape a string for safe injection into AppleScript literal.

    Removes NUL bytes, escapes backslash + double-quote. Also strips any
    control chars < 0x20 (except tab) because AppleScript parses them.
    Paranoia: this input can come from an attacker-controlled GitHub
    release `tag_name` or env var in a shared CI.
    """
    if s is None:
        return ""
    s = s.replace("\0", "").replace("\\", "\\\\").replace('"', '\\"')
    s = "".join(c for c in s if c == "\t" or ord(c) >= 0x20)
    return s


def notify(title: str, message: str) -> None:
    """Best effort: a macOS notification; elsewhere the log line already written is the notification."""
    if platform.system() != "Darwin":
        return
    try:
        script = f'display notification "{_osa_escape(message)}" with title "{_osa_escape(title)}" sound name "Glass"'
        subprocess.run(["osascript", "-e", script], check=False, timeout=NOTIFY_TIMEOUT_SEC)
    except (OSError, subprocess.SubprocessError):
        pass


def run_check(updater: Updater, *, enabled: bool, auto: bool, apply: bool,
              notifier: Callable[[str, str], None] = notify) -> Outcome | None:
    """One scheduled pass. Returns None when the check is switched off (no network call is made)."""
    if not enabled:
        updater.log("update check disabled (TAM_UPDATE_CHECK)")
        return None
    if apply:
        outcome = updater.apply(allow_major=True)
    elif auto:
        outcome = updater.apply(allow_major=False, automatic=True)
    else:
        outcome = updater.check()
    if outcome.status in NOTIFY_STATUSES:
        notifier(NOTIFY_TITLE, outcome.message)
    return outcome


def main(argv: list[str] | None = None, *, updater: Updater | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check for a newer total-agent-memory release.")
    parser.add_argument("--apply", action="store_true", help="install the newer release now, including a major one")
    args = parser.parse_args(argv)
    from config import get_auto_update_enabled, get_update_check_enabled, get_update_repo

    if updater is None:
        from paths import memory_dir
        from update_cli import build_updater

        updater = build_updater(memory_dir(), current_version(), get_update_repo())
    outcome = run_check(updater, enabled=get_update_check_enabled(), auto=get_auto_update_enabled(),
                        apply=args.apply)
    if outcome is None:
        _log("disabled by TAM_UPDATE_CHECK")
        return 0
    _log(outcome.message)
    return 1 if outcome.status == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
