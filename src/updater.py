"""Release lookup, install-method detection and upgrades behind `tam update` and the scheduled update check.

The only network traffic is one anonymous HTTPS GET to the GitHub releases API (PyPI JSON as the fallback), at
most once a day: the answer is cached in the memory dir. Nothing about the user or the store is sent.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from filelock import FileLock, Timeout

DISTRIBUTION = "total-agent-memory"
USER_AGENT = "total-agent-memory-update-check"
GITHUB_RELEASE_URL = "https://api.github.com/repos/{repo}/releases/latest"
PYPI_JSON_URL = "https://pypi.org/pypi/" + DISTRIBUTION + "/json"
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

FETCH_TIMEOUT_SEC = 5.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
CACHE_TTL_SEC = 24 * 3600
GIT_STATUS_TIMEOUT_SEC = 30.0
GIT_UPDATE_TIMEOUT_SEC = 1800.0
GIT_FETCH_TIMEOUT_SEC = 300.0
PIP_UPGRADE_TIMEOUT_SEC = 900.0
VERSION_PROBE_TIMEOUT_SEC = 60.0
SNAPSHOT_TIMEOUT_SEC = 30.0
# A database or WAL touched within this window means some process is writing right now.
WRITE_QUIET_SEC = 120.0
KEEP_SNAPSHOTS = 7
OUTPUT_TAIL_CHARS = 1500
TIMEOUT_RETURNCODE = 124
PRIVATE_FILE_MODE = 0o600

CACHE_FILE = "update-cache.json"
STATUS_FILE = "update-status.json"
LOCK_FILE = "update.lock"
LOG_FILE = Path("logs") / "update.log"
SNAPSHOT_PREFIX = "pre-update-"
STATUS_SCHEMA = 1

# A version that may appear in a command line, a tag or a file name: digits, dots and PEP 440 pre/post/dev suffixes.
_SAFE_VERSION_RE = re.compile(r"(?:[0-9]+)(?:\.[0-9]+){0,3}(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?")
# The only tags `update.sh --to-tag` accepts; the same pattern is enforced inside the script.
RELEASE_TAG_RE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")

Fetcher = Callable[[str, float], bytes]
Kind = Literal["major", "minor", "patch"]

_VERSION_RE = re.compile(
    r"^v?(?P<release>\d+(?:\.\d+)*)(?:[-._]?(?P<tag>alpha|beta|preview|dev|rc|pre|a|b|c)[-._]?(?P<num>\d*))?"
    r"(?:[-+.].*)?$", re.IGNORECASE)
_PRE_RANKS = {"dev": 0, "a": 1, "alpha": 1, "b": 2, "beta": 2, "c": 3, "rc": 3, "pre": 3, "preview": 3}
_FINAL_RANK = 4
_PADDED_PARTS = 3


@dataclass(frozen=True, order=True)
class Version:
    """A release number ordered like PEP 440 for the forms this project publishes (X.Y.Z, X.Y.ZrcN)."""

    release: tuple[int, ...]
    rank: int
    pre: int

    @property
    def is_prerelease(self) -> bool:
        return self.rank != _FINAL_RANK

    def padded(self) -> tuple[int, ...]:
        return (self.release + (0,) * _PADDED_PARTS)[:_PADDED_PARTS]


def parse_version(text: str | None) -> Version | None:
    match = _VERSION_RE.match((text or "").strip())
    if match is None:
        return None
    release = [int(part) for part in match["release"].split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()
    tag = (match["tag"] or "").lower()
    return Version(tuple(release), _PRE_RANKS[tag] if tag else _FINAL_RANK, int(match["num"] or 0))


def safe_version(text: str | None) -> str | None:
    """`text` when it is a plain PEP 440 release string that is safe to put in argv; else None."""
    candidate = (text or "").strip()
    return candidate if _SAFE_VERSION_RE.fullmatch(candidate) and parse_version(candidate) is not None else None


def release_tag(version: str) -> str | None:
    """The git tag `v<version>` for a final X.Y.Z release, None for anything else."""
    tag = f"v{version}"
    return tag if RELEASE_TAG_RE.fullmatch(tag) else None


def is_newer(latest: str, installed: str) -> bool:
    """True when `latest` is a strictly higher version; an unparsable side is never newer."""
    new, old = parse_version(latest), parse_version(installed)
    return new is not None and old is not None and new > old


def bump_kind(installed: str, latest: str) -> Kind | None:
    """Which part of the version `latest` raises over `installed`; None when it is not newer."""
    if not is_newer(latest, installed):
        return None
    new, old = parse_version(latest), parse_version(installed)
    assert new is not None and old is not None
    if new.padded()[0] != old.padded()[0]:
        return "major"
    if new.padded()[1] != old.padded()[1]:
        return "minor"
    return "patch"


def _utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def http_fetch(url: str, timeout: float) -> bytes:
    """One anonymous GET; the request carries a fixed User-Agent and nothing else about the caller."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - https URLs built above
        return response.read(MAX_RESPONSE_BYTES)


@dataclass(frozen=True)
class Release:
    version: str
    source: str
    checked_at: float
    from_cache: bool = False


def _json_object(raw: bytes) -> dict:
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def _from_github(repo: str, fetcher: Fetcher) -> str | None:
    if not REPO_PATTERN.match(repo):
        return None
    data = _json_object(fetcher(GITHUB_RELEASE_URL.format(repo=repo), FETCH_TIMEOUT_SEC))
    if data.get("draft") or data.get("prerelease"):
        return None
    tag = str(data.get("tag_name") or "").strip().lstrip("vV")
    return safe_version(tag)


def _from_pypi(fetcher: Fetcher) -> str | None:
    info = _json_object(fetcher(PYPI_JSON_URL, FETCH_TIMEOUT_SEC)).get("info")
    version = str(info.get("version") or "").strip() if isinstance(info, dict) else ""
    return safe_version(version)


def _read_json(path: Path) -> dict:
    try:
        return _json_object(path.read_bytes())
    except (OSError, ValueError):
        return {}


def _write_private_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
        os.chmod(temp, PRIVATE_FILE_MODE)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def latest_release(memory_dir: Path, fetcher: Fetcher, *, repo: str, now: float, force: bool = False,
                   ttl: float = CACHE_TTL_SEC) -> Release | None:
    """The newest published release: the day-old cache, else GitHub, else PyPI; None when nothing answers."""
    cache_path = memory_dir / CACHE_FILE
    cached = _read_json(cache_path)
    checked = cached.get("checked_at")
    if (not force and isinstance(checked, (int, float)) and 0 <= now - checked < ttl
            and cached.get("repo") == repo and safe_version(str(cached.get("version"))) is not None):
        return Release(str(cached["version"]), str(cached.get("source", "cache")), float(checked), True)
    for source, lookup in (("github", lambda: _from_github(repo, fetcher)), ("pypi", lambda: _from_pypi(fetcher))):
        try:
            version = lookup()
        except (OSError, ValueError):
            version = None
        if version:
            try:
                _write_private_json(cache_path, {"checked_at": now, "repo": repo, "version": version,
                                                 "source": source})
            except OSError:
                pass
            return Release(version, source, now)
    return None


@dataclass(frozen=True)
class InstallProbe:
    """Facts about this process's installation; tests build one by hand."""

    root: Path
    prefix: Path
    base_prefix: Path
    executable: str
    in_docker: bool = False
    editable: bool = False
    uv_venv: bool = False
    uv_available: bool = False

    @classmethod
    def current(cls) -> InstallProbe:
        import shutil

        root = Path(__file__).resolve().parent.parent
        prefix = Path(sys.prefix)
        return cls(root=root, prefix=prefix, base_prefix=Path(sys.base_prefix), executable=sys.executable,
                   in_docker=Path("/.dockerenv").exists() or Path("/run/.containerenv").exists(),
                   editable=_is_editable(), uv_venv=_is_uv_venv(prefix), uv_available=shutil.which("uv") is not None)


def _is_editable() -> bool:
    from importlib import metadata

    try:
        raw = metadata.distribution(DISTRIBUTION).read_text("direct_url.json")
        return bool(raw and json.loads(raw).get("dir_info", {}).get("editable"))
    except (metadata.PackageNotFoundError, ValueError, OSError):
        return False


def _is_uv_venv(prefix: Path) -> bool:
    try:
        text = (prefix / "pyvenv.cfg").read_text(encoding="utf-8")
    except OSError:
        return False
    return any(line.split("=", 1)[0].strip() == "uv" for line in text.splitlines() if "=" in line)


@dataclass(frozen=True)
class InstallMethod:
    kind: str
    label: str
    display: str
    command: tuple[str, ...] | None = None
    cwd: Path | None = None

    @property
    def runnable(self) -> bool:
        """True when the upgrade is safe to run from inside this process."""
        return self.command is not None


def _norm(path: Path) -> str:
    return str(path).replace("\\", "/").lower()


def detect_install_method(probe: InstallProbe, target: str | None = None) -> InstallMethod:
    """How this install upgrades; with `target` the commands pin exactly that released version."""
    paths = (_norm(probe.root), _norm(probe.prefix))

    def under(*markers: str) -> bool:
        return any(marker in path for path in paths for marker in markers)

    spec = f"{DISTRIBUTION}=={target}" if target else DISTRIBUTION
    if probe.in_docker:
        image = f"ghcr.io/vbcherepanov/total-agent-memory:{target or 'latest'}"
        return InstallMethod("docker", "Docker image", f"docker pull {image} "
                             "(then recreate the container; the data volume is kept)")
    if (probe.root / ".git").exists():
        script = str(probe.root / "update.sh")
        if target is None:
            return InstallMethod("git", "git checkout", f"cd {probe.root} && ./update.sh",
                                 ("bash", script), probe.root)
        tag = release_tag(target)
        if tag is None:
            # No release tag for this version (pre-release): never fall back to the branch head.
            return InstallMethod("git", "git checkout", f"cd {probe.root} && git fetch --tags && git checkout <tag of "
                                 f"{target}>", None, probe.root)
        return InstallMethod("git", "git checkout", f"cd {probe.root} && ./update.sh --to-tag {tag}",
                             ("bash", script, "--to-tag", tag), probe.root)
    if under("/cellar/"):
        return InstallMethod("homebrew", "Homebrew", "brew update && brew upgrade vbcherepanov/tap/total-memory")
    if under("/pipx/venvs/"):
        display = f"pipx install --force {spec}" if target else f"pipx upgrade {DISTRIBUTION}"
        return InstallMethod("pipx", "pipx", display)
    if under("/uv/tools/"):
        display = f"uv tool install --force {spec}" if target else f"uv tool upgrade {DISTRIBUTION}"
        return InstallMethod("uv-tool", "uv tool", display)
    if under("/archive-v0/"):
        return InstallMethod("uvx", "uvx (ephemeral environment)", f"uvx --refresh {spec}")
    if under("/_npx/"):
        return InstallMethod("npx", "npx", f"npx -y {spec} connect <client>  (run your original command again)")
    if probe.editable:
        return InstallMethod("editable", "editable install", "git pull in your source tree, then "
                             "pip install -e . again")
    in_venv = probe.prefix != probe.base_prefix
    if probe.uv_venv and probe.uv_available:
        argv = ("uv", "pip", "install", "--python", probe.executable, "--upgrade", spec)
    else:
        argv = (probe.executable, "-m", "pip", "install", "--upgrade", spec)
    display = " ".join(argv)
    if in_venv:
        return InstallMethod("pip-venv", "pip in a virtual environment", display, argv)
    return InstallMethod("pip", "pip (system interpreter)", display)


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    output: str


Runner = Callable[[Sequence[str], Path | None, float], CommandResult]


def run_command(argv: Sequence[str], cwd: Path | None, timeout: float) -> CommandResult:
    try:
        done = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, check=False)  # noqa: S603 - argv built here
    except subprocess.TimeoutExpired:
        return CommandResult(TIMEOUT_RETURNCODE, f"timed out after {timeout:.0f}s")
    except OSError as error:
        return CommandResult(1, str(error))
    return CommandResult(done.returncode, (done.stdout or "") + (done.stderr or ""))


def restart_steps(system: str) -> list[str]:
    """What to restart after an upgrade: MCP clients and the daemon keep the old code until they reconnect."""
    steps = ["Reconnect MCP clients (Claude Code: /mcp, memory, Reconnect; other clients: restart them).",
             "tam daemon restart   (only if you run the shared daemon)"]
    if system == "Darwin":
        steps.append("launchctl kickstart -k gui/$(id -u)/com.total-agent-memory.dashboard   "
                     "(dashboard; scheduled jobs pick up the new code on their next run)")
    elif system == "Windows":
        steps.append("Stop-ScheduledTask -TaskName ClaudeTotalMemoryDashboard; "
                     "Start-ScheduledTask -TaskName ClaudeTotalMemoryDashboard   (dashboard)")
    else:
        steps.append("systemctl --user restart claude-memory-dashboard.service   (dashboard; timers use the new "
                     "code on their next run)")
    return steps


def checkout_version(root: Path) -> str:
    try:
        text = (root / "src" / "version.py").read_text(encoding="utf-8")
    except OSError:
        return ""
    match = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else ""


def default_snapshot(source: Path, target: Path) -> None:
    """Online backup of the live database (WAL included), as update.sh and redact-existing take it."""
    live = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True, timeout=SNAPSHOT_TIMEOUT_SEC)
    copy = sqlite3.connect(target)
    try:
        live.backup(copy)
    finally:
        copy.close()
        live.close()
    os.chmod(target, PRIVATE_FILE_MODE)


def writers_active(memory_dir: Path, now: float, quiet_sec: float = WRITE_QUIET_SEC) -> bool:
    """True when the database or its WAL changed within `quiet_sec`: some MCP server or worker is writing."""
    for name in ("memory.db", "memory.db-wal"):
        try:
            if now - (memory_dir / name).stat().st_mtime < quiet_sec:
                return True
        except OSError:
            continue
    return False


@dataclass
class Outcome:
    """Result of a check or an update; this is also the content of the status file and of `--json`."""

    status: str
    installed: str
    latest: str | None = None
    source: str | None = None
    method: str = ""
    command: str = ""
    update_available: bool = False
    bump: str | None = None
    message: str = ""
    restart: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class Updater:
    memory_dir: Path
    installed: str
    probe: InstallProbe
    fetcher: Fetcher
    runner: Runner = run_command
    repo: str = ""
    system: str = "Linux"
    now: Callable[[], float] = time.time
    snapshotter: Callable[[Path, Path], None] = default_snapshot

    def log(self, message: str) -> None:
        path = self.memory_dir / LOG_FILE
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(f"[update-check {_utc(self.now())}] {message}\n")
        except OSError:
            sys.stderr.write(f"[update-check] {message}\n")

    def write_status(self, outcome: Outcome, checked_at: float | None = None) -> None:
        previous = _read_json(self.memory_dir / STATUS_FILE)
        stamp = _utc(self.now())
        data = {"schema": STATUS_SCHEMA, "checked_at": _utc(checked_at) if checked_at else
                previous.get("checked_at"), "installed": outcome.installed, "latest": outcome.latest,
                "source": outcome.source, "method": outcome.method, "update_available": outcome.update_available,
                "last_result": outcome.status, "last_result_at": stamp, "message": outcome.message}
        try:
            _write_private_json(self.memory_dir / STATUS_FILE, data)
        except OSError as error:
            self.log(f"cannot write {STATUS_FILE}: {error}")

    def check(self, *, force: bool = False) -> Outcome:
        release = latest_release(self.memory_dir, self.fetcher, repo=self.repo, now=self.now(), force=force)
        method = detect_install_method(self.probe, release.version if release else None)
        base = Outcome("unknown", self.installed, method=method.kind, command=method.display)
        if release is None:
            base.message = "could not reach GitHub or PyPI to read the latest release"
            self.log(base.message)
            self.write_status(base)
            return base
        base.latest, base.source = release.version, release.source
        if parse_version(self.installed) is None:
            base.message = f"installed version {self.installed!r} is not a release number"
        elif is_newer(release.version, self.installed):
            base.status, base.update_available = "available", True
            base.bump = bump_kind(self.installed, release.version)
            base.message = f"{self.installed} -> {release.version} available ({base.bump})"
        else:
            base.status = "up-to-date"
            base.message = f"up to date ({self.installed}; latest {release.version})"
        self.log(base.message)
        self.write_status(base, release.checked_at)
        return base

    def apply(self, *, allow_major: bool, automatic: bool = False, force: bool = False) -> Outcome:
        """Check, then upgrade through the install method's own tool. Never downgrades, never runs while dirty."""
        # An unattended run never trusts a day-old answer: a newer major may have shipped since.
        outcome = self.check(force=force or automatic)
        if not outcome.update_available:
            return outcome
        target = safe_version(outcome.latest)
        if target is None:
            return self._finish(outcome, "refused", f"refusing to use the unsafe version string {outcome.latest!r}")
        method = detect_install_method(self.probe, target)
        outcome.restart = restart_steps(self.system)
        if outcome.bump == "major" and not allow_major:
            return self._finish(outcome, "notify-only", f"{outcome.message}: major releases are never installed "
                                f"automatically; read the upgrade notes, then run `tam update`")
        if not method.runnable:
            return self._finish(outcome, "manual", f"{outcome.message}; run: {method.display}")
        refusal = self._git_refusal(method)
        if refusal:
            return self._finish(outcome, "refused", refusal)
        refusal = self._tag_refusal(method, target)
        if refusal:
            return self._finish(outcome, "refused", refusal)
        if automatic and writers_active(self.memory_dir, self.now()):
            return self._finish(outcome, "deferred", f"{outcome.message}; a process is writing to the store, "
                                "will retry on the next run")
        try:
            with FileLock(self.memory_dir / LOCK_FILE, timeout=0):
                return self._upgrade(outcome, method, target)
        except Timeout:
            return self._finish(outcome, "deferred", "another update is already running")

    def _git_refusal(self, method: InstallMethod) -> str:
        if method.kind != "git" or method.cwd is None:
            return ""
        state = self.runner(("git", "-C", str(method.cwd), "status", "--porcelain", "--untracked-files=no"),
                            None, GIT_STATUS_TIMEOUT_SEC)
        if state.returncode != 0:
            return f"cannot read the git state of {method.cwd}; update by hand with ./update.sh"
        if state.output.strip():
            return f"{method.cwd} has uncommitted changes; commit or stash them first (nothing was changed)"
        return ""

    def _tag_refusal(self, method: InstallMethod, target: str) -> str:
        """A git checkout moves only to the release tag of `target`, and only by a fast-forward."""
        tag = release_tag(target)
        if method.kind != "git" or method.cwd is None or tag is None:
            return ""
        git = ("git", "-C", str(method.cwd))
        if self.runner((*git, "fetch", "--tags", "--quiet"), None, GIT_FETCH_TIMEOUT_SEC).returncode != 0:
            return f"cannot fetch the release tags for {method.cwd}; nothing was changed"
        commit = f"refs/tags/{tag}^{{commit}}"
        if self.runner((*git, "rev-parse", "--verify", "--quiet", commit), None, GIT_STATUS_TIMEOUT_SEC).returncode:
            return f"release tag {tag} does not exist in {method.cwd}; nothing was changed"
        if self.runner((*git, "merge-base", "--is-ancestor", "HEAD", commit), None,
                       GIT_STATUS_TIMEOUT_SEC).returncode:
            return (f"{tag} is not a fast-forward of the current commit in {method.cwd} (local commits or a "
                    "diverged history); nothing was changed")
        return ""

    def _upgrade(self, outcome: Outcome, method: InstallMethod, target: str) -> Outcome:
        assert method.command is not None
        snapshot: Path | None = None
        if method.kind != "git":
            # update.sh takes its own snapshot; every other path gets one here.
            try:
                snapshot = self._snapshot()
            except Exception as error:  # noqa: BLE001 - any failure must stop the upgrade, with the reason logged
                return self._finish(outcome, "failed", f"database snapshot failed, nothing was changed: {error}")
        timeout = GIT_UPDATE_TIMEOUT_SEC if method.kind == "git" else PIP_UPGRADE_TIMEOUT_SEC
        self.log(f"running: {method.display}")
        result = self.runner(method.command, method.cwd, timeout)
        recovery = (f"database snapshot for recovery: {snapshot}" if snapshot else
                    f"database snapshot for recovery: the newest file in {self.memory_dir / 'backups'}")
        if result.returncode != 0:
            tail = result.output.strip()[-OUTPUT_TAIL_CHARS:]
            return self._finish(outcome, "failed", f"{method.display} exited with {result.returncode}: {tail}; "
                                f"{recovery}")
        now_installed = self._installed_after(method)
        if parse_version(now_installed) is None or parse_version(now_installed) != parse_version(target):
            found = now_installed or "an unreadable version"
            return self._finish(outcome, "failed", f"the upgrade command succeeded but {found} is installed instead "
                                f"of the target {target}; {recovery}")
        outcome.installed = now_installed
        outcome.update_available = False
        return self._finish(outcome, "updated", f"updated to {outcome.installed}")

    def _installed_after(self, method: InstallMethod) -> str:
        if method.kind == "git":
            return safe_version(checkout_version(self.probe.root)) or ""
        probe = self.runner((self.probe.executable, "-c",
                             f"from importlib.metadata import version; print(version('{DISTRIBUTION}'))"),
                            None, VERSION_PROBE_TIMEOUT_SEC)
        lines = probe.output.strip().splitlines()
        return (safe_version(lines[-1]) or "") if probe.returncode == 0 and lines else ""

    def _snapshot(self) -> Path | None:
        database = self.memory_dir / "memory.db"
        if not database.is_file():
            return None
        backups = self.memory_dir / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        target = backups / f"{SNAPSHOT_PREFIX}{datetime.fromtimestamp(self.now(), UTC):%Y%m%dT%H%M%SZ}.db"
        self.snapshotter(database, target)
        self.log(f"database snapshot: {target}")
        for old in sorted(backups.glob(f"{SNAPSHOT_PREFIX}*.db"))[:-KEEP_SNAPSHOTS]:
            old.unlink(missing_ok=True)
        return target

    def _finish(self, outcome: Outcome, status: str, message: str) -> Outcome:
        outcome.status, outcome.message = status, message
        self.log(f"{status}: {message}")
        self.write_status(outcome)
        return outcome
