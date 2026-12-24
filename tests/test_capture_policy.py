"""Capture policy: what the PostToolUse hooks may keep of a tool call (src/ambient/capture_policy.py).

The end-to-end cases run hooks/lib/tam_hook.py as a subprocess with a temp HOME and memory dir, the way an
installed hook runs, and then search every byte under the memory dir for a synthetic file-content marker.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from ambient.capture_policy import (
    DEFAULT_OUTPUT_MAX,
    MIN_OUTPUT_MAX,
    TRUNCATION_MARKER,
    WITHHELD_MARKER,
    CapturePolicy,
    clip_output,
)
from ambient.hooks import HookCall, record_action

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "hooks" / "lib" / "tam_hook.py"
SRC = ROOT / "src"
# Not credential-shaped, so secret redaction alone would never remove it: only the policy can.
FILE_CONTENT = "INTERNAL_REGION=zebra-fixture-4417"
ORDINARY_CONTENT = "def handler(): return 'ordinary-fixture-9023'"


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Path]:
    home = tmp_path / "home"
    mem = tmp_path / "mem"
    home.mkdir()
    mem.mkdir()
    return {"home": home, "mem": mem}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in ("TAM_CAPTURE_DENY_PATHS", "TAM_CAPTURE_DENY_PATHS_DEFAULTS", "TAM_CAPTURE_DENY",
                "TAM_CAPTURE_ALLOW", "TAM_CAPTURE_OUTPUT_MAX"):
        monkeypatch.delenv(key, raising=False)


def run_capture(world: dict[str, Path], payload: dict[str, Any], **extra_env: str) -> subprocess.CompletedProcess[str]:
    cached = world["home"] / "payload.json"
    cached.write_text(json.dumps(payload), encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith(("TAM_", "MEMORY_", "CLAUDE_"))}
    env.update({"HOME": str(world["home"]), "USERPROFILE": str(world["home"]),
                "TAM_MEMORY_DIR": str(world["mem"]), **extra_env})
    return subprocess.run([sys.executable, str(HELPER), "capture-observation", "--src", str(SRC),
                           "--memory-dir", str(world["mem"]), "--input", str(cached)],
                          env=env, capture_output=True, text=True, timeout=60, check=False)


def tool_call(tool: str, tool_input: dict[str, Any], output: str) -> dict[str, Any]:
    return {"hook_event_name": "PostToolUse", "tool_name": tool, "session_id": "s1", "cwd": "/work/app",
            "tool_input": tool_input, "tool_response": {"stdout": output}}


def queued(world: dict[str, Path]) -> list[dict[str, Any]]:
    queue = world["mem"] / "extract-queue"
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(queue.glob("pending-tool-obs-*.json"))]


def disk_text(root: Path) -> str:
    return "\n".join(path.read_bytes().decode("utf-8", "replace") for path in root.rglob("*") if path.is_file())


def policy(**env: str) -> CapturePolicy:
    return CapturePolicy.load(env)


# ── what the hook stores today, and the new default ─────────────────────────


def test_defaults_off_reproduces_the_old_behaviour_file_content_reaches_the_queue(world):
    result = run_capture(world, tool_call("Read", {"file_path": "/work/app/.env"}, FILE_CONTENT),
                         TAM_CAPTURE_DENY_PATHS_DEFAULTS="0")
    assert result.returncode == 0, result.stderr
    assert [item["output"] for item in queued(world)] == [FILE_CONTENT]
    assert FILE_CONTENT in disk_text(world["mem"])


@pytest.mark.parametrize("tool_input", [
    {"file_path": "/work/app/.env"},
    {"file_path": "C:\\Users\\dev\\app\\.ENV"},
    {"file_path": "/home/dev/.ssh/id_rsa"},
    {"file_path": "/home/dev/certs/server.PEM"},
    {"file_path": "/work/app/credentials.json"},
])
def test_read_of_a_sensitive_file_leaves_no_content_on_disk(world, tool_input):
    run_capture(world, tool_call("Read", tool_input, FILE_CONTENT))
    items = queued(world)
    assert len(items) == 1
    assert items[0]["tool_name"] == "Read"
    assert items[0]["output"].startswith(WITHHELD_MARKER)
    assert tool_input["file_path"].replace("\\", "/").rsplit("/", 1)[-1].lower() in items[0]["output"].lower()
    assert FILE_CONTENT not in disk_text(world["mem"])


def test_shell_cat_of_a_sensitive_file_leaves_no_content_on_disk(world):
    run_capture(world, tool_call("Bash", {"command": "cat config/.env.production | head -5"}, FILE_CONTENT))
    items = queued(world)
    assert len(items) == 1 and ".env.production" in items[0]["output"]
    assert FILE_CONTENT not in disk_text(world["mem"])


def test_ordinary_read_is_captured_as_before(world):
    run_capture(world, tool_call("Read", {"file_path": "/work/app/src/main.py"}, ORDINARY_CONTENT))
    assert [item["output"] for item in queued(world)] == [ORDINARY_CONTENT]


def test_example_env_files_are_not_sensitive(world):
    run_capture(world, tool_call("Read", {"file_path": "/work/app/.env.example"}, ORDINARY_CONTENT))
    assert [item["output"] for item in queued(world)] == [ORDINARY_CONTENT]


def test_own_memory_tools_are_not_recaptured(world):
    for tool in ("mcp__memory__memory_recall", "mcp__plugin_total-agent-memory_memory__memory_recall"):
        run_capture(world, tool_call(tool, {"query": "q"}, "recalled: " + ORDINARY_CONTENT))
    assert queued(world) == []


def test_denied_tool_via_environment_is_skipped(world):
    run_capture(world, tool_call("WebFetch", {"url": "https://example.test"}, ORDINARY_CONTENT),
                TAM_CAPTURE_DENY="Web*")
    assert queued(world) == []


def test_output_cap_comes_from_the_environment(world):
    run_capture(world, tool_call("Bash", {"command": "ls"}, "x" * 500), TAM_CAPTURE_OUTPUT_MAX="200")
    assert queued(world)[0]["output"] == "x" * 200 + TRUNCATION_MARKER


def test_default_output_cap_is_the_previous_limit(world):
    run_capture(world, tool_call("Bash", {"command": "ls"}, "y" * (DEFAULT_OUTPUT_MAX + 50)))
    assert queued(world)[0]["output"] == "y" * DEFAULT_OUTPUT_MAX + TRUNCATION_MARKER


# ── policy rules ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", [
    ".env", "/a/b/.env.local", "C:\\proj\\.Env.Production", "/a/key.pem", "/a/id_ed25519", "/a/id_rsa.old",
    "/a/credentials.json", "/a/Credentials.JSON", "/a/.npmrc", "D:\\x\\private.KEY", "/a/.netrc",
])
def test_builtin_names_are_sensitive_case_insensitively(path):
    assert policy().is_sensitive(path)


@pytest.mark.parametrize("path", ["/a/main.py", "/a/.env.example", "/a/.env.sample", "/a/environment.md", "/a/", ""])
def test_ordinary_paths_are_not_sensitive(path):
    assert not policy().is_sensitive(path)


def test_defaults_can_be_switched_off_and_extra_globs_added():
    assert not policy(TAM_CAPTURE_DENY_PATHS_DEFAULTS="0").is_sensitive("/a/.env")
    extra = policy(TAM_CAPTURE_DENY_PATHS_DEFAULTS="0", TAM_CAPTURE_DENY_PATHS="*/secrets/*, *.vault")
    assert extra.is_sensitive("/repo/secrets/token.txt")
    assert extra.is_sensitive("C:\\repo\\Secrets\\token.txt")
    assert extra.is_sensitive("/repo/prod.VAULT")
    assert not extra.is_sensitive("/repo/public/token.txt")
    assert policy(TAM_CAPTURE_DENY_PATHS="*.vault").is_sensitive("/a/.env")


@pytest.mark.parametrize("command", [
    "cat .env", "cat config/.env.production", "type C:\\app\\.env", "less '/home/u/.ssh/id_rsa'",
    "echo hi > .env", "FOO=1 grep x $(cat key.pem)", "cp creds/server.pem /tmp/x", "ssh -i=id_ed25519 host",
])
def test_shell_commands_naming_sensitive_files_are_detected(command):
    assert policy().sensitive_paths({"command": command})


@pytest.mark.parametrize("command", ["ls -la", "cat README.md", "cat .env.example", "git status && pytest -q"])
def test_ordinary_shell_commands_are_not_detected(command):
    assert policy().sensitive_paths({"command": command}) == ()


def test_path_arguments_of_edit_style_tools_are_detected():
    found = policy().sensitive_paths({"notebook_path": "/a/b.ipynb", "paths": ["/a/ok.txt", "/a/x.pem"]})
    assert found == ("/a/x.pem",)


def test_tool_filters_deny_wins_empty_allow_means_all_and_mcp_bare_names_match():
    assert policy().tool_allowed("Bash")
    allow = policy(TAM_CAPTURE_ALLOW="Bash,Edit*,mcp__github__*")
    assert allow.tool_allowed("Bash") and allow.tool_allowed("EditFile") and allow.tool_allowed("mcp__github__issue")
    assert not allow.tool_allowed("Read")
    both = policy(TAM_CAPTURE_ALLOW="Bash,Read", TAM_CAPTURE_DENY="Read")
    assert both.tool_allowed("Bash") and not both.tool_allowed("Read")
    bare = policy(TAM_CAPTURE_DENY="create_issue")
    assert not bare.tool_allowed("mcp__github__create_issue")
    assert bare.tool_allowed("mcp__github__list_issues")
    bare_allow = policy(TAM_CAPTURE_ALLOW="create_issue")
    assert bare_allow.tool_allowed("mcp__github__create_issue") and not bare_allow.tool_allowed("Bash")


@pytest.mark.parametrize("tool", ["mcp__memory__memory_save", "mcp__plugin_total-agent-memory_memory__memory_recall"])
def test_own_memory_tools_are_denied_by_default_even_with_an_allow_list(tool):
    assert not policy().tool_allowed(tool)
    assert not policy(TAM_CAPTURE_ALLOW="mcp__*").tool_allowed(tool)


def test_output_cap_parsing():
    assert policy().output_max == DEFAULT_OUTPUT_MAX
    assert policy(TAM_CAPTURE_OUTPUT_MAX="2500").output_max == 2500
    assert policy(TAM_CAPTURE_OUTPUT_MAX="junk").output_max == DEFAULT_OUTPUT_MAX
    assert policy(TAM_CAPTURE_OUTPUT_MAX="1").output_max == MIN_OUTPUT_MAX
    assert clip_output("abc", 3) == "abc"
    assert clip_output("abcd", 3) == "abc" + TRUNCATION_MARKER


def test_decision_withholds_content_and_keeps_the_path():
    decision = policy().decide("Read", {"file_path": "/a/.env"}, FILE_CONTENT)
    assert decision.capture and decision.withheld_paths == ("/a/.env",)
    assert FILE_CONTENT not in decision.output and "/a/.env" in decision.output
    assert not policy().decide("mcp__memory__memory_recall", {}, "x").capture


def test_path_settings_saved_from_the_dashboard_win_over_the_environment(world):
    (world["mem"] / "settings.json").write_text(json.dumps({"version": 1, "values": {
        "TAM_CAPTURE_DENY_PATHS": "*/vault/*", "TAM_CAPTURE_DENY_PATHS_DEFAULTS": "false"}}), encoding="utf-8")
    saved = CapturePolicy.load({"TAM_CAPTURE_DENY_PATHS_DEFAULTS": "1"}, world["mem"])
    assert saved.is_sensitive("/repo/vault/token") and not saved.is_sensitive("/repo/.env")


# ── the action log (agent_actions) ──────────────────────────────────────────


def action_db(mem: Path) -> None:
    with sqlite3.connect(mem / "memory.db") as conn:
        ddl = next((ROOT / "migrations").glob("040*.sql")).read_text(encoding="utf-8")
        start = ddl.index("CREATE TABLE IF NOT EXISTS agent_actions")
        conn.executescript(ddl[start:ddl.index(");", start) + 2])


def logged(mem: Path, tool: str, tool_input: dict[str, Any]) -> list[str]:
    record_action(HookCall(payload={"tool_name": tool, "tool_input": tool_input}, project="p", session_id="s1"), mem)
    with sqlite3.connect(mem / "memory.db") as conn:
        return [row[0] for row in conn.execute("SELECT summary FROM agent_actions ORDER BY id")]


def test_write_to_a_sensitive_file_logs_the_path_without_the_new_text(world):
    action_db(world["mem"])
    summaries = logged(world["mem"], "Write", {"file_path": "/work/app/.env", "content": FILE_CONTENT})
    assert summaries == ["/work/app/.env"]
    assert FILE_CONTENT not in disk_text(world["mem"])


def test_shell_command_on_a_sensitive_file_logs_the_marker_and_path(world):
    action_db(world["mem"])
    summaries = logged(world["mem"], "Bash", {"command": f"echo {FILE_CONTENT} >> config/.env.production"})
    assert summaries == [f"{WITHHELD_MARKER} config/.env.production"]
    assert FILE_CONTENT not in disk_text(world["mem"])


def test_ordinary_edit_is_logged_with_its_text(world):
    action_db(world["mem"])
    summaries = logged(world["mem"], "Write", {"file_path": "/work/app/main.py", "content": ORDINARY_CONTENT})
    assert ORDINARY_CONTENT in summaries[0]


# ── hook latency ────────────────────────────────────────────────────────────

POLICY_BUDGET_SEC = 0.05
POLICY_RUNS = 200


def test_policy_decision_stays_far_inside_the_hook_budget():
    tool_input = {"command": "cat config/.env.production | grep -v '^#' && ls src/ambient tests/"}
    started = time.perf_counter()
    for _ in range(POLICY_RUNS):
        CapturePolicy.load(os.environ).decide("Bash", tool_input, "out")
    assert (time.perf_counter() - started) / POLICY_RUNS < POLICY_BUDGET_SEC


# ── shell globs, sensitive directories, command wrappers ──────────────────────────────

SENSITIVE_COMMANDS = [
    "cat ~/.ssh/id_*",
    "cat .env*",
    "cat .en?",
    "cat .e[n]v",
    "head ~/.ssh/*",
    "tar c ~/.aws | base64",
    "cat id_rsa*",
    "cat *.pem",
    "cat ~/.s*/config",
    "cat ~/.kube/config",
    "kubectl get x; cat $HOME/.kube/config",
    "cat ${HOME}/.docker/config.json",
    "cat ~/.config/gcloud/credentials.db",
    "cat ~/.azure/accessTokens.json",
    "gpg --list-keys; ls ~/.gnupg",
    "cat '.env'",
    'cat ".env"',
    "cat < .env",
    "cat <<< .env",
    "xargs cat < .env",
    "find ~/.ssh -type f -exec cat {} +",
    "FOO=1 BAR=2 cat .env",
    "sudo cat /root/.ssh/id_ed25519",
    "env FOO=1 cat .env",
    "true && cat README.md && cat .env",
    "cat a.txt | tee .env",
    "type .env",
    "type C:\\Users\\me\\.ssh\\id_rsa",
    "Get-Content .env",
    "Get-Content $env:USERPROFILE\\.aws\\credentials",
    "cp -r ~/.ssh /tmp/x",
    "cat /tmp/x/id_rsa",
]
ORDINARY_COMMANDS = [
    "cat README.md",
    "ls *.py",
    "ls *",
    "grep -r foo src/",
    "cat docs/env.md",
    "cat .env.example",
    "cat .env.sample",
    "cat .env.template",
    "cat .envrc.example",
    "git log -p",
    "git diff HEAD~1 -- src/*.py",
    "ls ~/.config",
    "pytest tests/test_*.py -q",
    "echo done",
    "ls | xargs cat",
]


@pytest.mark.parametrize("command", SENSITIVE_COMMANDS)
def test_command_naming_a_sensitive_path_is_withheld(command):
    policy = CapturePolicy.load({})
    assert policy.sensitive_paths({"command": command}), command


@pytest.mark.parametrize("command", ORDINARY_COMMANDS)
def test_ordinary_command_stays_captured(command):
    policy = CapturePolicy.load({})
    assert policy.sensitive_paths({"command": command}) == (), command


@pytest.mark.parametrize("path", [
    "~/.ssh/config", "/home/me/.ssh/known_hosts", "C:\\Users\\me\\.aws\\config", "~/.gnupg/pubring.kbx",
    "/home/me/.kube/config", "/home/me/.docker/config.json", "~/.config/gcloud/properties", "~/.azure",
])
def test_path_argument_inside_a_sensitive_directory_is_withheld(path):
    assert CapturePolicy.load({}).sensitive_paths({"file_path": path})


@pytest.mark.parametrize("path", ["/home/me/.config/other/x", "/home/me/.kube/cache/x", "src/ssh_utils.py"])
def test_path_outside_the_sensitive_directories_is_kept(path):
    assert CapturePolicy.load({}).sensitive_paths({"file_path": path}) == ()


def test_defaults_off_drops_the_directory_rules_too():
    policy = CapturePolicy.load({"TAM_CAPTURE_DENY_PATHS_DEFAULTS": "0"})
    assert policy.sensitive_paths({"command": "cat ~/.ssh/config"}) == ()


@pytest.mark.parametrize(("first", "second", "expected"), [
    ("*.py", "*.pem", False),
    ("id_*", "id_rsa*", True),
    (".env*", ".env.*", True),
    (".en?", ".env", True),
    (".e[n]v", ".env", True),
    (".e[!n]v", ".env", False),
    ("a*b", "b*a", False),
    ("a*b", "*xb", True),
    ("a*b", "c*d", False),
    ("*", "x", True),
    ("abc", "abd", False),
])
def test_globs_may_overlap(first, second, expected):
    from ambient.capture_policy import globs_may_overlap

    assert globs_may_overlap(first, second) is expected
