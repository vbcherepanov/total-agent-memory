import os
import signal
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from setup_wizard.contracts import WizardError

PRIVATE_MODE = 0o600
DEFAULT_MODE = 0o644
PERMISSION_BITS = 0o777


def resolve_write_target(path: Path) -> Path:
    """The file a write to ``path`` must change: a symlink (stow, chezmoi) is followed so the link stays a link.

    A symlink whose target is missing (or that loops) is refused: writing would silently replace the link.
    """
    if not path.is_symlink():
        return path
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise WizardError(f"{path} is a symlink that does not lead to a file; fix or remove the link and run again") from exc


def atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    """Replace ``path`` in one rename; keeps the current permissions unless ``mode`` is given.

    The temporary file lives next to the real file (the symlink target, if ``path`` is a link), so the rename stays
    atomic on one filesystem and the link itself is never replaced.
    """
    path = resolve_write_target(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = path.stat().st_mode & PERMISSION_BITS if path.exists() else DEFAULT_MODE
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    """Text form of ``atomic_write_bytes``: UTF-8, newlines written as they are."""
    atomic_write_bytes(path, text.encode("utf-8"), mode)


@contextmanager
def deferred_interrupts() -> Iterator[None]:
    """Hold Ctrl-C until the block ends so an apply phase never stops half-way."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    received: list[int] = []
    previous = signal.signal(signal.SIGINT, lambda signum, _frame: received.append(signum))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
    if received:
        raise KeyboardInterrupt
