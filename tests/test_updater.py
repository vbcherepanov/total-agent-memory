"""Release lookup, install-method detection, `tam update` and the scheduled check (no network, no real upgrades)."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import update_cli  # noqa: E402
import updater  # noqa: E402
from tools import check_updates  # noqa: E402
from updater import CommandResult, InstallProbe, Updater  # noqa: E402

NOW = 1_800_000_000.0
REPO = "owner/repo"


class Net:
    """Fetcher fake: serves canned documents and counts calls."""

    def __init__(self, github: str | None = "15.0.4", pypi: str | None = None, prerelease: bool = False):
        self.github, self.pypi, self.prerelease = github, pypi, prerelease
        self.urls: list[str] = []

    def __call__(self, url: str, timeout: float) -> bytes:
        self.urls.append(url)
        assert timeout == updater.FETCH_TIMEOUT_SEC
        if "api.github.com" in url:
            if self.github is None:
                raise OSError("offline")
            return json.dumps({"tag_name": f"v{self.github}", "prerelease": self.prerelease}).encode()
        if self.pypi is None:
            raise OSError("offline")
        return json.dumps({"info": {"version": self.pypi}}).encode()


class Runner:
    """Records every command, in order, together with the snapshotter's calls."""

    def __init__(self, events: list[str], porcelain: str = "", upgrade_rc: int = 0, installed_after: str = "15.0.4",
                 tag_missing: bool = False, not_fast_forward: bool = False):
        self.events, self.porcelain, self.upgrade_rc, self.installed_after = events, porcelain, upgrade_rc, \
            installed_after
        self.tag_missing, self.not_fast_forward = tag_missing, not_fast_forward
        self.commands: list[tuple[str, ...]] = []

    def __call__(self, argv, cwd, timeout) -> CommandResult:
        argv = tuple(argv)
        self.commands.append(argv)
        if argv[:1] == ("git",):
            verb = argv[3]
            if verb == "status":
                self.events.append("git-status")
                return CommandResult(0, self.porcelain)
            if verb == "rev-parse":
                return CommandResult(1 if self.tag_missing else 0, "")
            if verb == "merge-base":
                return CommandResult(1 if self.not_fast_forward else 0, "")
            return CommandResult(0, "")
        if "importlib.metadata" in " ".join(argv):
            return CommandResult(0, self.installed_after + "\n")
        self.events.append("upgrade")
        return CommandResult(self.upgrade_rc, "boom happened" if self.upgrade_rc else "ok")

    @property
    def upgrades(self) -> list[tuple[str, ...]]:
        return [c for c in self.commands if c[:1] != ("git",) and "importlib.metadata" not in " ".join(c)]


def venv_probe(tmp_path: Path) -> InstallProbe:
    return InstallProbe(root=tmp_path / "venv" / "lib" / "site-packages", prefix=tmp_path / "venv",
                        base_prefix=tmp_path / "base", executable=str(tmp_path / "venv" / "bin" / "python"))


def git_probe(tmp_path: Path) -> InstallProbe:
    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "src" / "version.py").write_text('VERSION = "15.0.4"\n', encoding="utf-8")
    return InstallProbe(root=root, prefix=root / ".venv", base_prefix=tmp_path / "base", executable="python")


def make(tmp_path: Path, probe: InstallProbe | None = None, *, net: Net | None = None, runner: Runner | None = None,
         installed: str = "15.0.3", now: float = NOW, system: str = "Linux"):
    memory = tmp_path / "mem"
    memory.mkdir(parents=True, exist_ok=True)
    events: list[str] = []
    run = runner or Runner(events)
    run.events = events
    net = net or Net()
    with closing(sqlite3.connect(memory / "memory.db")) as db:
        db.execute("CREATE TABLE IF NOT EXISTS t (x)")
        db.commit()
    (memory / "memory.db").touch()
    os.utime(memory / "memory.db", (now - 3600, now - 3600))
    instance = Updater(memory, installed, probe or venv_probe(tmp_path), net, run, REPO, system, lambda: now,
                       lambda source, target: (events.append("snapshot"), target.write_bytes(b"snap"))[0])
    return instance, net, run, events


# versions --------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("latest", "installed", "newer"), [
    ("15.0.4", "15.0.3", True), ("15.0.3", "15.0.3", False), ("15.0.2", "15.0.3", False),
    ("15.1.0rc1", "15.0.3", True), ("15.0.3rc1", "15.0.3", False), ("15.0.3", "15.0.3rc2", True),
    ("15.0.3rc2", "15.0.3rc1", True), ("15.0.3rc1", "15.0.3b9", True), ("15.0.3b1", "15.0.3a9", True),
    ("15.0.3a1", "15.0.3.dev1", True), ("v16.0.0", "15.9.9", True), ("15.0", "15.0.0", False),
    ("15.10.0", "15.9.0", True), ("15.0.3-rc.1", "15.0.2", True), ("not-a-version", "1.0.0", False),
    ("1.0.0", "unknown", False), ("", "1.0.0", False),
])
def test_version_comparison_including_prereleases(latest, installed, newer):
    assert updater.is_newer(latest, installed) is newer


@pytest.mark.parametrize(("installed", "latest", "kind"), [
    ("15.0.3", "15.0.4", "patch"), ("15.0.3", "15.1.0", "minor"), ("15.4.2", "16.0.0", "major"),
    ("15.0.3", "15.0.3", None), ("15.0.3", "14.9.9", None), ("15.0.3", "15.1.0rc1", "minor"),
])
def test_bump_kind(installed, latest, kind):
    assert updater.bump_kind(installed, latest) == kind


# release lookup --------------------------------------------------------------------------------------------------

def test_github_is_read_and_cached_for_a_day(tmp_path):
    memory, net = tmp_path, Net()
    first = updater.latest_release(memory, net, repo=REPO, now=NOW)
    again = updater.latest_release(memory, net, repo=REPO, now=NOW + updater.CACHE_TTL_SEC - 1)
    assert (first.version, first.source, first.from_cache) == ("15.0.4", "github", False)
    assert again.from_cache and again.version == "15.0.4" and len(net.urls) == 1
    assert net.urls[0] == f"https://api.github.com/repos/{REPO}/releases/latest"
    updater.latest_release(memory, net, repo=REPO, now=NOW + updater.CACHE_TTL_SEC + 1)
    assert len(net.urls) == 2


def test_a_different_repo_or_force_ignores_the_cache(tmp_path):
    net = Net()
    updater.latest_release(tmp_path, net, repo=REPO, now=NOW)
    updater.latest_release(tmp_path, net, repo="other/fork", now=NOW)
    updater.latest_release(tmp_path, net, repo="other/fork", now=NOW, force=True)
    assert len(net.urls) == 3


def test_pypi_is_the_fallback(tmp_path):
    release = updater.latest_release(tmp_path, Net(github=None, pypi="15.0.9"), repo=REPO, now=NOW)
    assert (release.version, release.source) == ("15.0.9", "pypi")


def test_a_github_prerelease_falls_through_to_pypi(tmp_path):
    release = updater.latest_release(tmp_path, Net(github="16.0.0rc1", pypi="15.0.9", prerelease=True), repo=REPO,
                                     now=NOW)
    assert release.version == "15.0.9"


def test_nothing_answering_is_none_and_is_not_cached(tmp_path):
    net = Net(github=None, pypi=None)
    assert updater.latest_release(tmp_path, net, repo=REPO, now=NOW) is None
    assert not (tmp_path / updater.CACHE_FILE).exists()


def test_a_hostile_repo_name_never_reaches_a_url(tmp_path):
    net = Net(pypi="15.0.9")
    updater.latest_release(tmp_path, net, repo="a/b/../../x?y=1", now=NOW)
    assert all("api.github.com" not in url for url in net.urls)


def test_an_unparsable_remote_version_is_ignored(tmp_path):
    assert updater.latest_release(tmp_path, Net(github="<script>", pypi="oops"), repo=REPO, now=NOW) is None


def test_the_request_is_anonymous(monkeypatch):
    seen = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size):
            return b"{}"

    def fake_urlopen(request, timeout):
        seen.append((request, timeout))
        return Response()

    monkeypatch.setattr(updater.urllib.request, "urlopen", fake_urlopen)
    updater.http_fetch("https://api.github.com/x", 5.0)
    request, timeout = seen[0]
    headers = {k.lower(): v for k, v in request.header_items()}
    assert headers["user-agent"] == "total-agent-memory-update-check"
    assert "authorization" not in headers and "cookie" not in headers and timeout == 5.0


# install method -------------------------------------------------------------------------------------------------

def probe(tmp_path: Path, root: str = "venv/lib/site-packages", prefix: str = "venv", **kwargs) -> InstallProbe:
    return InstallProbe(root=tmp_path / root, prefix=tmp_path / prefix, base_prefix=kwargs.pop("base", tmp_path / "b"),
                        executable=str(tmp_path / prefix / "bin" / "python"), **kwargs)


def test_detection_per_method(tmp_path):
    git = git_probe(tmp_path)
    cases = {
        "docker": probe(tmp_path, in_docker=True),
        "git": git,
        "homebrew": probe(tmp_path, "opt/homebrew/Cellar/total-memory/15.0.3/libexec/lib", "opt/homebrew/Cellar/x"),
        "pipx": probe(tmp_path, ".local/pipx/venvs/total-agent-memory/lib", ".local/pipx/venvs/total-agent-memory"),
        "uv-tool": probe(tmp_path, ".local/share/uv/tools/total-agent-memory/lib",
                         ".local/share/uv/tools/total-agent-memory"),
        "uvx": probe(tmp_path, ".cache/uv/archive-v0/abc/lib", ".cache/uv/archive-v0/abc"),
        "npx": probe(tmp_path, ".npm/_npx/1/lib", ".npm/_npx/1"),
        "editable": probe(tmp_path, editable=True),
        "pip-venv": probe(tmp_path),
        "pip": InstallProbe(tmp_path / "usr/lib/site-packages", tmp_path / "usr", tmp_path / "usr", "python3"),
    }
    assert {kind: updater.detect_install_method(p).kind for kind, p in cases.items()} == {k: k for k in cases}


def test_every_method_names_the_exact_command(tmp_path):
    assert updater.detect_install_method(git_probe(tmp_path)).display.endswith("./update.sh")
    venv = updater.detect_install_method(probe(tmp_path))
    assert venv.command == (probe(tmp_path).executable, "-m", "pip", "install", "--upgrade", "total-agent-memory")
    pinned = updater.detect_install_method(probe(tmp_path), "15.1.0")
    assert pinned.command[-1] == "total-agent-memory==15.1.0"
    pipx = updater.detect_install_method(probe(tmp_path, ".local/pipx/venvs/a", ".local/pipx/venvs/a"), "15.1.0")
    assert pipx.display == "pipx install --force total-agent-memory==15.1.0"
    docker = updater.detect_install_method(probe(tmp_path, in_docker=True), "15.1.0")
    assert "total-agent-memory:15.1.0 " in docker.display
    uv = updater.detect_install_method(probe(tmp_path, uv_venv=True, uv_available=True))
    assert uv.command[:3] == ("uv", "pip", "install") and uv.command[-1] == "total-agent-memory"
    uv_missing = updater.detect_install_method(probe(tmp_path, uv_venv=True, uv_available=False))
    assert uv_missing.command[1:3] == ("-m", "pip")
    brew = updater.detect_install_method(probe(tmp_path, "x/Cellar/y", "x/Cellar/y"))
    assert brew.display == "brew update && brew upgrade vbcherepanov/tap/total-memory" and not brew.runnable
    assert updater.detect_install_method(probe(tmp_path, ".local/pipx/venvs/a", ".local/pipx/venvs/a")
                                         ).display == "pipx upgrade total-agent-memory"
    assert not updater.detect_install_method(probe(tmp_path, in_docker=True)).runnable


def test_git_checkout_wins_over_editable_and_a_windows_path_is_matched(tmp_path):
    editable_git = git_probe(tmp_path)
    editable_git = InstallProbe(**{**editable_git.__dict__, "editable": True})
    assert updater.detect_install_method(editable_git).kind == "git"
    windows = InstallProbe(Path("C:/Users/u/AppData/Local/pipx/venvs/total-agent-memory/Lib"),
                           Path("C:/Users/u/AppData/Local/pipx/venvs/total-agent-memory"), Path("C:/Python"),
                           "python.exe")
    assert updater.detect_install_method(windows).kind == "pipx"


# check -----------------------------------------------------------------------------------------------------------

def test_check_reports_the_command_and_writes_the_status_file(tmp_path):
    instance, net, runner, _ = make(tmp_path)
    outcome = instance.check()
    assert (outcome.status, outcome.latest, outcome.bump, outcome.update_available) == ("available", "15.0.4",
                                                                                         "patch", True)
    assert outcome.command.endswith("install --upgrade total-agent-memory==15.0.4")
    status = json.loads((instance.memory_dir / updater.STATUS_FILE).read_text(encoding="utf-8"))
    assert status == {"schema": 1, "checked_at": "2027-01-15T08:00:00Z", "installed": "15.0.3", "latest": "15.0.4",
                      "source": "github", "method": "pip-venv", "update_available": True,
                      "last_result": "available", "last_result_at": "2027-01-15T08:00:00Z",
                      "message": "15.0.3 -> 15.0.4 available (patch)"}
    assert (os.stat(instance.memory_dir / updater.STATUS_FILE).st_mode & 0o077) == 0 or os.name != "posix"
    assert "available" in (instance.memory_dir / updater.LOG_FILE).read_text(encoding="utf-8")
    assert runner.commands == []


def test_check_up_to_date_and_offline(tmp_path):
    instance, *_ = make(tmp_path, installed="15.0.4")
    assert instance.check().status == "up-to-date"
    offline, *_ = make(tmp_path / "o", net=Net(github=None))
    assert offline.check().status == "unknown"


# apply -----------------------------------------------------------------------------------------------------------

def test_apply_snapshots_the_database_before_the_upgrade_then_lists_the_restarts(tmp_path):
    instance, _, runner, events = make(tmp_path, system="Darwin")
    outcome = instance.apply(allow_major=True)
    assert outcome.status == "updated" and outcome.installed == "15.0.4"
    assert events == ["snapshot", "upgrade"]
    assert list((instance.memory_dir / "backups").glob("pre-update-*.db"))
    assert any("launchctl kickstart" in step for step in outcome.restart)
    assert any("Reconnect MCP clients" in step for step in outcome.restart)
    assert json.loads((instance.memory_dir / updater.STATUS_FILE).read_text(encoding="utf-8"))["last_result"] == "updated"


def test_a_failed_snapshot_stops_the_upgrade(tmp_path):
    instance, _, runner, events = make(tmp_path)

    def broken(source, target):
        raise OSError("disk full")

    instance.snapshotter = broken
    outcome = instance.apply(allow_major=True)
    assert outcome.status == "failed" and "nothing was changed" in outcome.message and runner.upgrades == []


def test_old_snapshots_are_pruned_to_the_newest_seven(tmp_path):
    instance, *_ = make(tmp_path)
    backups = instance.memory_dir / "backups"
    backups.mkdir()
    for index in range(10):
        (backups / f"{updater.SNAPSHOT_PREFIX}2020010{index}T000000Z.db").write_bytes(b"x")
    (backups / "pre-redact-keep.db").write_bytes(b"x")
    instance.apply(allow_major=True)
    kept = sorted(p.name for p in backups.glob(f"{updater.SNAPSHOT_PREFIX}*.db"))
    assert len(kept) == updater.KEEP_SNAPSHOTS and (backups / "pre-redact-keep.db").exists()


def test_a_failing_upgrade_command_is_reported_with_its_output(tmp_path):
    instance, *_ = make(tmp_path, runner=Runner([], upgrade_rc=1))
    outcome = instance.apply(allow_major=True)
    assert outcome.status == "failed" and "boom happened" in outcome.message


def test_an_upgrade_that_leaves_the_old_version_is_a_failure(tmp_path):
    instance, *_ = make(tmp_path, runner=Runner([], installed_after="15.0.3"))
    outcome = instance.apply(allow_major=True)
    assert outcome.status == "failed" and "instead of the target" in outcome.message


def test_never_downgrades_or_reinstalls(tmp_path):
    for installed in ("15.0.4", "16.0.0"):
        instance, _, runner, _ = make(tmp_path / installed, installed=installed)
        assert instance.apply(allow_major=True).status == "up-to-date" and runner.commands == []


def test_a_dirty_git_tree_is_refused_and_nothing_runs(tmp_path):
    instance, _, runner, events = make(tmp_path, git_probe(tmp_path), runner=Runner([], porcelain=" M src/x.py\n"))
    outcome = instance.apply(allow_major=True)
    assert outcome.status == "refused" and "uncommitted" in outcome.message
    assert runner.upgrades == [] and events == ["git-status"]


def test_a_clean_git_checkout_runs_update_sh_without_our_own_snapshot(tmp_path):
    probe_ = git_probe(tmp_path)
    instance, _, runner, events = make(tmp_path, probe_)
    outcome = instance.apply(allow_major=True)
    assert outcome.status == "updated" and events == ["git-status", "upgrade"]
    assert any(c[3:5] == ("fetch", "--tags") for c in runner.commands)
    assert runner.upgrades == [("bash", str(probe_.root / "update.sh"), "--to-tag", "v15.0.4")]


@pytest.mark.parametrize("kind_root", ["x/Cellar/y", ".local/pipx/venvs/a", ".npm/_npx/1"])
def test_methods_that_are_not_safe_to_run_only_print_the_command(tmp_path, kind_root):
    instance, _, runner, _ = make(tmp_path, probe(tmp_path, kind_root, kind_root))
    outcome = instance.apply(allow_major=True)
    assert outcome.status == "manual" and outcome.command in outcome.message and runner.commands == []


def test_docker_has_no_self_update(tmp_path):
    instance, _, runner, _ = make(tmp_path, probe(tmp_path, in_docker=True))
    assert instance.apply(allow_major=True, automatic=True).status == "manual" and runner.commands == []


def test_major_releases_are_notify_only_unless_asked_for(tmp_path):
    instance, _, runner, _ = make(tmp_path, net=Net("16.0.0"), runner=Runner([], installed_after="16.0.0"))
    assert instance.apply(allow_major=False, automatic=True).status == "notify-only" and runner.commands == []
    assert instance.apply(allow_major=True).status == "updated"


def test_automatic_updates_wait_while_the_store_is_being_written(tmp_path):
    instance, _, runner, _ = make(tmp_path)
    os.utime(instance.memory_dir / "memory.db", (NOW - 5, NOW - 5))
    outcome = instance.apply(allow_major=False, automatic=True)
    assert outcome.status == "deferred" and runner.upgrades == []
    assert instance.apply(allow_major=True).status == "updated"


def test_a_second_updater_is_deferred_by_the_lock(tmp_path):
    from filelock import FileLock

    instance, _, runner, _ = make(tmp_path)
    with FileLock(instance.memory_dir / updater.LOCK_FILE):
        outcome = instance.apply(allow_major=True)
    assert outcome.status == "deferred" and "already running" in outcome.message and runner.upgrades == []


def test_default_snapshot_is_a_readable_private_copy(tmp_path):
    source = tmp_path / "memory.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE k (v TEXT)")
        db.execute("INSERT INTO k VALUES ('row')")
        db.commit()
        target = tmp_path / "snap.db"
        updater.default_snapshot(source, target)
    with closing(sqlite3.connect(target)) as copy:
        assert copy.execute("SELECT v FROM k").fetchall() == [("row",)]
    assert os.name != "posix" or (target.stat().st_mode & 0o077) == 0


# scheduled check -------------------------------------------------------------------------------------------------

def test_a_disabled_check_makes_zero_requests(tmp_path):
    instance, net, runner, _ = make(tmp_path)
    notified = []
    assert check_updates.run_check(instance, enabled=False, auto=True, apply=True,
                                   notifier=lambda *a: notified.append(a)) is None
    assert net.urls == [] and runner.commands == [] and notified == []


def test_auto_update_is_off_by_default_and_never_applies(tmp_path, monkeypatch):
    monkeypatch.delenv("TAM_AUTO_UPDATE", raising=False)
    from config import get_auto_update_enabled

    assert get_auto_update_enabled() is False
    instance, _, runner, _ = make(tmp_path)
    notified = []
    outcome = check_updates.run_check(instance, enabled=True, auto=False, apply=False,
                                      notifier=lambda *a: notified.append(a))
    assert outcome.status == "available" and runner.commands == [] and len(notified) == 1


@pytest.mark.parametrize(("latest", "status"), [("15.0.4", "updated"), ("15.1.0", "updated"), ("16.0.0", "notify-only")])
def test_auto_update_installs_patch_and_minor_but_not_major(tmp_path, latest, status):
    instance, _, runner, _ = make(tmp_path, net=Net(latest), runner=Runner([], installed_after=latest))
    outcome = check_updates.run_check(instance, enabled=True, auto=True, apply=False, notifier=lambda *a: None)
    assert outcome.status == status
    assert bool(runner.upgrades) is (status == "updated")


def test_the_apply_flag_installs_even_a_major_release(tmp_path):
    instance, *_ = make(tmp_path, net=Net("16.0.0"), runner=Runner([], installed_after="16.0.0"))
    assert check_updates.run_check(instance, enabled=True, auto=False, apply=True,
                                   notifier=lambda *a: None).status == "updated"


def test_settings_defaults_and_overrides(monkeypatch):
    import config

    for name in ("TAM_UPDATE_CHECK", "TAM_AUTO_UPDATE", "UPDATE_GH_REPO"):
        monkeypatch.delenv(name, raising=False)
    assert config.get_update_check_enabled() is True and config.get_auto_update_enabled() is False
    assert config.get_update_repo() == "vbcherepanov/total-agent-memory"
    monkeypatch.setenv("TAM_UPDATE_CHECK", "0")
    monkeypatch.setenv("TAM_AUTO_UPDATE", "true")
    monkeypatch.setenv("UPDATE_GH_REPO", "me/fork")
    assert config.get_update_check_enabled() is False and config.get_auto_update_enabled() is True
    assert config.get_update_repo() == "me/fork"


def test_main_honours_the_environment_switches(tmp_path, monkeypatch):
    instance, net, runner, _ = make(tmp_path)
    monkeypatch.setenv("TAM_UPDATE_CHECK", "0")
    assert check_updates.main([], updater=instance) == 0 and net.urls == []
    monkeypatch.setenv("TAM_UPDATE_CHECK", "1")
    monkeypatch.delenv("TAM_AUTO_UPDATE", raising=False)
    monkeypatch.setattr(check_updates, "notify", lambda *a: None)
    assert check_updates.main([], updater=instance) == 0 and len(net.urls) == 1 and runner.commands == []


def test_a_failed_automatic_update_is_logged_and_returns_one(tmp_path, monkeypatch):
    instance, *_ = make(tmp_path, runner=Runner([], upgrade_rc=2))
    monkeypatch.setenv("TAM_UPDATE_CHECK", "1")
    monkeypatch.setenv("TAM_AUTO_UPDATE", "1")
    monkeypatch.setattr(check_updates, "notify", lambda *a: None)
    assert check_updates.main([], updater=instance) == 1
    assert "failed" in (instance.memory_dir / updater.LOG_FILE).read_text(encoding="utf-8")
    assert json.loads((instance.memory_dir / updater.STATUS_FILE).read_text(encoding="utf-8"))["last_result"] == "failed"


def test_notifications_are_macos_only(monkeypatch):
    calls = []
    monkeypatch.setattr(check_updates.subprocess, "run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(check_updates.platform, "system", lambda: "Linux")
    check_updates.notify("t", "m")
    assert calls == []
    monkeypatch.setattr(check_updates.platform, "system", lambda: "Darwin")
    check_updates.notify("t", 'm"x')
    assert calls and '\\"' in calls[0][0][2]


# tam update ------------------------------------------------------------------------------------------------------

def run_update(argv, instance, stdin_text="", tty=False):
    class Stdin(io.StringIO):
        def isatty(self):
            return tty

    out = io.StringIO()
    code = update_cli.main(argv, updater=instance, stdin=Stdin(stdin_text), out=out)
    return code, out.getvalue()


def test_update_check_prints_installed_latest_and_the_command(tmp_path):
    instance, _, runner, _ = make(tmp_path)
    code, text = run_update(["--check"], instance)
    assert code == 0 and "installed:      15.0.3" in text and "latest:         15.0.4 (github)" in text
    assert "install --upgrade total-agent-memory" in text and runner.commands == []


def test_update_check_json(tmp_path):
    instance, *_ = make(tmp_path)
    code, text = run_update(["--check", "--json"], instance)
    data = json.loads(text)
    assert code == 0 and data["status"] == "available" and data["latest"] == "15.0.4"
    assert set(data) == {"status", "installed", "latest", "source", "method", "command", "update_available", "bump",
                         "message", "restart"}


def test_update_without_yes_needs_a_terminal_and_an_answer(tmp_path):
    instance, _, runner, _ = make(tmp_path)
    code, text = run_update([], instance, tty=False)
    assert code == update_cli.EXIT_USAGE and "pass --yes" in text and runner.upgrades == []
    code, _ = run_update([], make(tmp_path / "n")[0], "n\n", tty=True)
    assert code == update_cli.EXIT_USAGE
    answered, _, run_yes, _ = make(tmp_path / "y")
    code, text = run_update([], answered, "y\n", tty=True)
    assert code == 0 and "restart what still runs the old code" in text and len(run_yes.upgrades) == 1


def test_update_yes_installs_and_prints_restarts(tmp_path):
    instance, _, runner, events = make(tmp_path)
    code, text = run_update(["--yes"], instance)
    assert code == 0 and events == ["snapshot", "upgrade"] and "tam daemon restart" in text


def test_update_exit_code_is_nonzero_when_it_could_not_update(tmp_path):
    instance, *_ = make(tmp_path, git_probe(tmp_path), runner=Runner([], porcelain="M x"))
    code, text = run_update(["--yes"], instance)
    assert code == 1 and "refused" in text
    offline, *_ = make(tmp_path / "o", net=Net(github=None))
    assert run_update(["--check"], offline)[0] == 1


def test_update_for_homebrew_prints_the_one_liner_and_exits_zero(tmp_path):
    instance, _, runner, _ = make(tmp_path, probe(tmp_path, "x/Cellar/y", "x/Cellar/y"))
    code, text = run_update(["--yes"], instance)
    assert code == 0 and "brew upgrade vbcherepanov/tap/total-memory" in text and runner.commands == []


# pinned, verified upgrades ---------------------------------------------------------------------------------------

def test_stale_cache_with_a_new_major_installs_nothing_in_automatic_mode(tmp_path):
    memory = tmp_path / "mem"
    updater._write_private_json(memory / updater.CACHE_FILE, {"checked_at": NOW - 3600, "repo": REPO,
                                                              "version": "15.1.0", "source": "github"})
    instance, net, runner, _ = make(tmp_path, net=Net("16.0.0"), runner=Runner([], installed_after="16.0.0"))
    outcome = check_updates.run_check(instance, enabled=True, auto=True, apply=False, notifier=lambda *a: None)
    assert outcome.status == "notify-only" and outcome.bump == "major" and "16.0.0" in outcome.message
    assert runner.commands == [] and len(net.urls) == 1


def test_pip_installs_exactly_the_classified_version(tmp_path):
    instance, _, runner, _ = make(tmp_path, net=Net("15.1.0"), runner=Runner([], installed_after="15.1.0"))
    assert instance.apply(allow_major=False, automatic=True).status == "updated"
    assert runner.upgrades[0][-1] == "total-agent-memory==15.1.0" and "--upgrade" in runner.upgrades[0]


def test_git_update_passes_the_release_tag(tmp_path):
    probe_ = git_probe(tmp_path)
    probe_.root.joinpath("src", "version.py").write_text('VERSION = "15.0.5"\n', encoding="utf-8")
    instance, _, runner, _ = make(tmp_path, probe_, net=Net("15.0.5"), runner=Runner([]))
    assert instance.apply(allow_major=True).status == "updated"
    assert runner.upgrades[0][-2:] == ("--to-tag", "v15.0.5")


@pytest.mark.parametrize("flags", [{"tag_missing": True}, {"not_fast_forward": True}])
def test_git_update_refuses_a_missing_or_diverged_tag(tmp_path, flags):
    instance, _, runner, _ = make(tmp_path, git_probe(tmp_path), runner=Runner([], **flags))
    outcome = instance.apply(allow_major=True)
    assert outcome.status == "refused" and runner.upgrades == []


def test_git_prerelease_has_no_tag_and_is_never_run(tmp_path):
    instance, _, runner, _ = make(tmp_path, git_probe(tmp_path), net=Net("15.1.0rc1"))
    assert instance.apply(allow_major=True).status == "manual" and runner.upgrades == []


@pytest.mark.parametrize("installed_after", ["15.0.3", "15.0.9", "16.0.0", ""])
def test_an_installed_version_other_than_the_target_is_a_failure(tmp_path, installed_after):
    instance, *_ = make(tmp_path, runner=Runner([], installed_after=installed_after))
    outcome = instance.apply(allow_major=True)
    status = json.loads((tmp_path / "mem" / updater.STATUS_FILE).read_text(encoding="utf-8"))
    assert outcome.status == "failed" and "pre-update-" in outcome.message
    assert status["last_result"] == "failed" and "15.0.4" in status["message"]
    assert "failed" in (tmp_path / "mem" / updater.LOG_FILE).read_text(encoding="utf-8")


HOSTILE = ["1.0; r" "m -r" "f ~", "1.0 --index-url http://x", "../x", "1.0\n--pre", "1.0-x;id"]


@pytest.mark.parametrize("evil", HOSTILE)
def test_hostile_version_strings_are_rejected_before_any_runner_call(tmp_path, evil):
    assert updater.safe_version(evil) is None
    instance, _, runner, _ = make(tmp_path, net=Net(github=evil, pypi=evil))
    outcome = instance.apply(allow_major=True)
    assert outcome.status == "unknown" and runner.commands == []
    cache = tmp_path / "mem" / updater.CACHE_FILE
    updater._write_private_json(cache, {"checked_at": NOW, "repo": REPO, "version": evil, "source": "github"})
    assert updater.latest_release(tmp_path / "mem", Net(github=None), repo=REPO, now=NOW) is None


@pytest.mark.skipif(sys.platform == "win32", reason="update.sh is a POSIX-only updater")
def test_update_sh_validates_the_tag_pattern(tmp_path):
    import subprocess

    root = Path(__file__).parent.parent
    for bad in ("v1.0", "1.2.3", "v1.2.3; id", "../x", "v1.2.3-rc1"):
        done = subprocess.run(["bash", str(root / "update.sh"), "--to-tag", bad], capture_output=True, text=True,
                              check=False, env={**os.environ, "TAM_MEMORY_DIR": str(tmp_path)})
        assert done.returncode == 2 and "--to-tag" in done.stderr
