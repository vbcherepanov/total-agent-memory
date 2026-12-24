"""Writes to files that belong to other programs (client configs): back up, write, verify, roll back.

A client config can hold tokens, so a backup is created with owner-only rights first and gets the original's
permissions only after its content is complete; no step ever widens a file's mode.
"""
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from setup_wizard.contracts import WizardError
from setup_wizard.files import PERMISSION_BITS, PRIVATE_MODE, atomic_write_bytes, resolve_write_target

BACKUP_INFIX = ".tam-backup-"
BACKUP_TIME_FORMAT = "%Y%m%dT%H%M%S%fZ"
MAX_BACKUPS = 5

Status = Literal["written", "removed", "unchanged"]


class VerificationFailed(WizardError):
    """The file does not read back as intended; the previous content was restored."""


class ConcurrentChange(WizardError):
    """Another program changed the file while we were writing it; its content was left untouched."""


@dataclass(frozen=True)
class WriteOutcome:
    path: Path
    status: Status
    backup: Path | None = None


def list_backups(path: Path) -> list[Path]:
    """TAM backups of ``path``, oldest first (the timestamp in the name sorts lexicographically)."""
    if not path.parent.is_dir():
        return []
    return sorted(path.parent.glob(path.name + BACKUP_INFIX + "*"), key=lambda p: p.name)


def make_backup(path: Path, now: datetime | None = None) -> Path:
    """Copy ``path`` next to itself as ``<name>.tam-backup-<UTC timestamp>`` with the same permissions.

    Two backups can fall on one clock reading (Windows ticks about every 15 ms): the later one takes the
    next free microsecond, so no backup is overwritten and the names keep sorting by age.
    """
    moment = now or datetime.now(UTC)
    data = path.read_bytes()
    mode = path.stat().st_mode & PERMISSION_BITS
    while True:
        destination = path.with_name(path.name + BACKUP_INFIX + moment.strftime(BACKUP_TIME_FORMAT))
        try:
            descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_MODE)
            break
        except FileExistsError:
            moment += timedelta(microseconds=1)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(destination, mode)
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    return destination


def prune_backups(path: Path, keep: int = MAX_BACKUPS) -> list[Path]:
    """Delete the oldest TAM backups of ``path`` beyond ``keep``; returns what was removed."""
    backups = list_backups(path)
    stale = backups[:max(len(backups) - keep, 0)]
    for old in stale:
        old.unlink(missing_ok=True)
    return stale


def safe_replace(path: Path, text: str | None, mode: int | None = None,
                 verify: Callable[[bytes | None], None] | None = None) -> WriteOutcome:
    """Set ``path`` to ``text`` (``None`` deletes it) with a backup, a read-back check and a rollback.

    Identical content is neither written nor backed up. ``verify`` receives the previous bytes (``None`` when
    the file did not exist) and raises when the file on disk is not what was intended; the previous content is
    then restored and VerificationFailed is raised.
    """
    link = path
    path = resolve_write_target(path)
    before = _read(path)
    wanted = None if text is None else text.encode("utf-8")
    if before == wanted:
        return WriteOutcome(link, "unchanged")
    original_mode = path.stat().st_mode & PERMISSION_BITS if before is not None else None
    if original_mode is not None and mode is not None:
        mode &= original_mode
    backup = make_backup(path) if before is not None else None
    if _read(path) != before:
        if backup is not None:
            backup.unlink(missing_ok=True)
        raise ConcurrentChange(f"{path} changed while it was being prepared; nothing was written, run the command again")
    if wanted is None:
        path.unlink()
    else:
        atomic_write_bytes(path, wanted, mode)
    try:
        if verify is not None:
            verify(before)
    except (OSError, WizardError, ValueError) as exc:
        if _read(path) != wanted:
            kept = f" (copy of the previous content: {backup})" if backup else ""
            raise ConcurrentChange(f"{path} was changed by another program after it was written and does not read "
                                   f"back as intended ({exc}); it was left as that program wrote it{kept}") from exc
        _restore(path, before, original_mode)
        kept = f"the original was restored (copy: {backup})" if backup else "the new file was removed"
        raise VerificationFailed(f"{path} did not read back as intended ({exc}); {kept}") from exc
    if backup is not None:
        prune_backups(path)
    return WriteOutcome(link, "removed" if wanted is None else "written", backup)


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _restore(path: Path, before: bytes | None, mode: int | None) -> None:
    if before is None:
        path.unlink(missing_ok=True)
    else:
        atomic_write_bytes(path, before, mode)
