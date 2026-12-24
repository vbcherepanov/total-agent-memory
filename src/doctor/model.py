"""Data model of `tam doctor`: a check returns a CheckResult, optionally with a Fix."""

from __future__ import annotations

import os
import platform
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

Status = Literal["ok", "warn", "fail", "skipped"]
STATUSES: tuple[Status, ...] = ("ok", "warn", "fail", "skipped")
COMMAND_TIMEOUT_SEC = 10.0
EXTRA_VOLATILE_ROOTS = ("/tmp", "/var/tmp")  # noqa: S108 - these are the paths being detected, not used for IO


@dataclass(frozen=True)
class Fix:
    """How to repair a finding. `apply` is set only for fixes that are safe to run unattended."""

    description: str
    command: str | None = None
    apply: Callable[[], str] | None = None

    @property
    def auto(self) -> bool:
        return self.apply is not None


@dataclass(frozen=True)
class CheckResult:
    status: Status
    message: str
    evidence: Mapping[str, Any] = field(default_factory=dict)
    fix: Fix | None = None


@dataclass(frozen=True)
class Check:
    id: str
    title: str
    run: Callable[[Context], CheckResult]


def _run_command(argv: Sequence[str]) -> tuple[int, str]:
    import subprocess

    try:
        done = subprocess.run(list(argv), capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=COMMAND_TIMEOUT_SEC, check=False)  # noqa: S603 - fixed argv from checks
    except (OSError, subprocess.SubprocessError) as error:
        return 1, str(error)
    return done.returncode, done.stdout or ""


def default_volatile_roots() -> tuple[Path, ...]:
    roots = {Path(tempfile.gettempdir()), *(Path(p) for p in EXTRA_VOLATILE_ROOTS)}
    resolved = set()
    for root in roots:
        resolved.add(root)
        try:
            resolved.add(root.resolve())
        except OSError:
            continue
    return tuple(sorted(resolved))


@dataclass(frozen=True)
class Context:
    """Everything a check may look at. Tests replace the fields that touch the machine."""

    memory_dir: Path
    home: Path
    system: str
    environ: Mapping[str, str]
    installed_version: str
    migrations_dir: Path
    install_root: Path
    now: float = field(default_factory=time.time)
    volatile_roots: tuple[Path, ...] = field(default_factory=default_volatile_roots)
    free_bytes: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free
    run_command: Callable[[Sequence[str]], tuple[int, str]] = _run_command
    daemon_health: Callable[[Any], Mapping[str, Any] | None] | None = None
    llm_available: Callable[[str], bool] | None = None
    release_lookup: Callable[[], Any] | None = None
    scan_secrets: bool = False
    check_updates: bool = False

    @property
    def now_dt(self) -> datetime:
        return datetime.fromtimestamp(self.now, UTC)

    @property
    def posix(self) -> bool:
        return self.system != "Windows"

    @classmethod
    def current(cls, memory_dir: Path | None = None, *, scan_secrets: bool = False,
                check_updates: bool = False) -> Context:
        """The real machine; imports stay inside so a bare `tam doctor --help` is cheap."""
        from paths import memory_dir as resolve_memory_dir
        from version import VERSION

        root = Path(__file__).resolve().parents[2]
        return cls(memory_dir=(memory_dir or resolve_memory_dir()).expanduser(), home=Path.home(),
                   system=platform.system(), environ=os.environ, installed_version=VERSION,
                   migrations_dir=root / "migrations", install_root=root, scan_secrets=scan_secrets,
                   check_updates=check_updates)


def ok(message: str, **evidence: Any) -> CheckResult:
    return CheckResult("ok", message, evidence)


def warn(message: str, fix: Fix | None = None, **evidence: Any) -> CheckResult:
    return CheckResult("warn", message, evidence, fix)


def fail(message: str, fix: Fix | None = None, **evidence: Any) -> CheckResult:
    return CheckResult("fail", message, evidence, fix)


def skipped(message: str, **evidence: Any) -> CheckResult:
    return CheckResult("skipped", message, evidence)
