"""Cross-platform file audits for the Windows installer (install.ps1).

These tests run on macOS/Linux CI where `pwsh` is typically absent, so they
rely on regex auditing + filesystem structure checks rather than invoking
PowerShell. They verify shape, not runtime behaviour - Test-Install.ps1
covers runtime smoke on Windows.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest


ROOT = Path(__file__).parent.parent
INSTALL_PS1 = ROOT / "install.ps1"
HOOKS_DIR = ROOT / "hooks"


@pytest.fixture(scope="module")
def install_text() -> str:
    assert INSTALL_PS1.exists(), "install.ps1 must exist at repo root"
    return INSTALL_PS1.read_text(encoding="utf-8")


# ------------------------------------------------------------------
# Version / banner
# ------------------------------------------------------------------

def test_install_ps1_version_bumped(install_text: str):
    assert '"src", "version.py"' in install_text
    assert 'v$ReleaseVersion - Installer' in install_text


def test_install_ps1_mentions_total_agent_memory(install_text: str):
    """Project rebranded from 'Claude Total Memory' to 'total-agent-memory'."""
    # Banner line should use the new slug
    assert 'total-agent-memory v$ReleaseVersion' in install_text


# ------------------------------------------------------------------
# Parameters
# ------------------------------------------------------------------

def test_install_ps1_has_ide_parameter(install_text: str):
    """-Ide <name> parameter with full ValidateSet must be declared."""
    assert re.search(r"\[string\]\s*\$Ide", install_text), (
        "missing [string]$Ide parameter declaration"
    )
    # ValidateSet must include all 5 supported IDEs
    for ide in ("claude-code", "cursor", "gemini-cli", "opencode", "codex"):
        assert ide in install_text, f"ValidateSet must include '{ide}'"
    assert "ValidateSet" in install_text


def test_install_ps1_has_uninstall_switch(install_text: str):
    assert re.search(r"\[switch\]\s*\$Uninstall", install_text), (
        "missing [switch]$Uninstall parameter"
    )
    # And the branch must actually fire when -Uninstall is passed
    assert "if ($Uninstall)" in install_text


def test_install_ps1_has_testmode_switch(install_text: str):
    assert re.search(r"\[switch\]\s*\$TestMode", install_text)


def test_install_ps1_honors_install_test_mode_env(install_text: str):
    """INSTALL_TEST_MODE=1 env should still force -TestMode (bash parity)."""
    assert "INSTALL_TEST_MODE" in install_text


# ------------------------------------------------------------------
# Registration is delegated to src/setup_wizard/register.py
# ------------------------------------------------------------------

def _function_body(text: str, name: str) -> str:
    match = re.search(rf"function\s+{re.escape(name)}\b.*?^\}}", text, re.DOTALL | re.MULTILINE)
    assert match, f"{name} function body not found"
    return match.group(0)


def test_install_ps1_delegates_registration_to_the_module(install_text: str):
    body = _function_body(install_text, "Register-Mcp")
    assert '"-m", "setup_wizard.register"' in body
    assert '"--command", $VenvPython, "--arg", $SrvPath' in body
    assert "$LASTEXITCODE -ne 0" in body and "throw" in body
    assert "Register-Mcp -Client $Ide" in install_text
    for leftover in ("Merge-JsonMcp", "Register-Mcp-ClaudeCode", "mcp_servers.memory", "ConvertTo-HashtableFromPSObject"):
        assert leftover not in install_text, f"duplicated registration code left behind: {leftover}"


def test_codex_env_overrides_are_passed_to_the_module(install_text: str):
    body = _function_body(install_text, "Register-Mcp")
    for flag in ("MEMORY_TRIPLE_TIMEOUT_SEC=120", "MEMORY_ENRICH_TIMEOUT_SEC=90", "MEMORY_REPR_TIMEOUT_SEC=120",
                 "MEMORY_TRIPLE_MAX_PREDICT=1024"):
        assert flag in body
    assert 'if ($Client -eq "claude-code") { $registerArgs += "--hooks" }' in body


def test_install_codex_ps1_delegates_to_the_module():
    text = (ROOT / "install-codex.ps1").read_text(encoding="utf-8")
    assert "-m setup_wizard.register --client codex" in text
    assert "mcp_servers.memory" not in text and "toml_block" not in text


# ------------------------------------------------------------------
# v8.0 hooks - .ps1 counterparts must exist
# ------------------------------------------------------------------

V8_HOOK_PAIRS = [
    # (bash_name, ps1_name) - .sh in repo must have a .ps1 sibling
    ("auto-capture.sh",       "auto-capture.ps1"),
    ("memory-trigger.sh",     "memory-trigger.ps1"),
    ("session-start.sh",      "session-start.ps1"),
    ("session-end.sh",        "session-end.ps1"),
    ("on-stop.sh",            "on-stop.ps1"),
    ("codex-notify.sh",       "codex-notify.ps1"),
    # v8.0 additions
    ("user-prompt-submit.sh", "user-prompt-submit.ps1"),
    ("post-tool-use.sh",      "post-tool-use.ps1"),
]


@pytest.mark.parametrize("bash_name,ps1_name", V8_HOOK_PAIRS)
def test_all_v8_hooks_have_ps1_version(bash_name: str, ps1_name: str):
    bash_path = HOOKS_DIR / bash_name
    ps1_path = HOOKS_DIR / ps1_name
    if not bash_path.exists():
        pytest.skip(f"{bash_name} not in repo - nothing to port")
    assert ps1_path.exists(), (
        f"hook {bash_name} has no PowerShell port at {ps1_name}"
    )


def test_pre_edit_ps1_exists_even_without_bash():
    """pre-edit / on-bash-error live in ~/.claude/hooks/ globally, but the
    Windows installer copies them from repo - they must be in-repo too."""
    assert (HOOKS_DIR / "pre-edit.ps1").exists()
    assert (HOOKS_DIR / "on-bash-error.ps1").exists()


@pytest.mark.parametrize("ps1_name", [p for _, p in V8_HOOK_PAIRS] + ["pre-edit.ps1", "on-bash-error.ps1"])
def test_ps1_hook_is_nonempty(ps1_name: str):
    p = HOOKS_DIR / ps1_name
    assert p.exists(), f"missing {ps1_name}"
    text = p.read_text(encoding="utf-8")
    assert len(text.strip()) > 0, f"{ps1_name} is empty"
    # Must not contain obvious bashism leftovers
    assert "#!/usr/bin/env bash" not in text, (
        f"{ps1_name} still has bash shebang - incomplete port"
    )


# ------------------------------------------------------------------
# Hook registration in settings.json (done by the module on Windows too)
# ------------------------------------------------------------------

def test_module_registers_all_v8_hooks_as_powershell_on_windows(tmp_path):
    import json

    from setup_wizard import clients
    from setup_wizard.register import main

    home = tmp_path / "home"
    home.mkdir()
    host = clients.Host(home, "Windows", {"APPDATA": str(home / "AppData" / "Roaming")}, lambda _b: None)
    assert main(["--client", "claude-code", "--memory-dir", str(home / ".tam"), "--command", "C:/py/python.exe",
                 "--arg", "C:/tam/src/server.py", "--env", "CLAUDE_MEMORY_DIR=C:/tam-data"],
                environ={"TAM_MEMORY_DIR": str(home / ".tam")}, host=host) == 0
    hooks = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]
    for event in ("SessionStart", "SessionEnd", "Stop", "UserPromptSubmit", "PreToolUse", "PostToolUse"):
        commands = [h["command"] for block in hooks[event] for h in block["hooks"]]
        assert commands and all(c.startswith("powershell -ExecutionPolicy Bypass -NoProfile -File") for c in commands)
        assert all(c.rstrip('"').endswith(".ps1") for c in commands)
    assert (home / ".claude" / "hooks" / "session-start.ps1").is_file()
    entry = json.loads((home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]["memory"]
    assert entry["command"] == "C:/py/python.exe" and entry["env"]["CLAUDE_MEMORY_DIR"] == "C:/tam-data"


# ------------------------------------------------------------------
# Task Scheduler
# ------------------------------------------------------------------

def test_register_background_task_helper_defined(install_text: str):
    assert "function Register-BackgroundTask" in install_text


def test_three_background_tasks_registered(install_text: str):
    """reflection, orphan-backfill, check-updates - mirrors launchagents/."""
    for task in (
        "total-agent-memory-reflection",
        "total-agent-memory-orphan-backfill",
        "total-agent-memory-check-updates",
    ):
        assert task in install_text, f"missing scheduled task '{task}'"


def test_uninstall_removes_all_tasks(install_text: str):
    """Uninstall branch must stop and unregister each task.

    The function body is allowed to reference tasks by variable (e.g.
    ``$TaskReflection``) as long as those variables are defined at script
    scope and point at the expected literal task names. Removal goes through
    ``Remove-TamScheduledTask``, which stops a running instance first.
    """
    match = re.search(
        r"function\s+Invoke-Uninstall.*?^\}",
        install_text,
        re.DOTALL | re.MULTILINE,
    )
    assert match, "Invoke-Uninstall body not found"
    body = match.group(0)
    assert "Remove-TamScheduledTask" in body
    helper = _function_body(install_text, "Remove-TamScheduledTask")
    assert helper.index("Stop-ScheduledTask") < helper.index("Unregister-ScheduledTask")

    task_vars = ("$TaskReflection", "$TaskOrphanBackfill", "$TaskCheckUpdates")
    task_literals = (
        "total-agent-memory-reflection",
        "total-agent-memory-orphan-backfill",
        "total-agent-memory-check-updates",
    )

    # Each task must be referenced inside Invoke-Uninstall (as literal or var)
    for lit, var in zip(task_literals, task_vars):
        assert (lit in body) or (var in body), (
            f"uninstall must remove {lit} (literal or {var})"
        )

    # When variables are used, they must be defined at script scope to the
    # expected literal task names.
    for lit, var in zip(task_literals, task_vars):
        if var in body and lit not in body:
            # Find declaration like:  $TaskReflection = "total-agent-memory-reflection"
            pattern = rf'{re.escape(var)}\s*=\s*"{re.escape(lit)}"'
            assert re.search(pattern, install_text), (
                f"{var} must be declared as '{lit}' at script scope"
            )


# ------------------------------------------------------------------
# Cross-drive path safety
# ------------------------------------------------------------------

def test_install_uses_path_combine(install_text: str):
    """All cross-drive paths should use [System.IO.Path]::Combine for safety."""
    # We still permit Join-Path here and there, but Combine must be used for
    # the venv python resolution at least (where Scripts\python.exe goes).
    assert "[System.IO.Path]::Combine" in install_text
    # And the key variables should use it
    assert re.search(
        r"\$VenvPython\s*=\s*\[System\.IO\.Path\]::Combine",
        install_text,
    )


# ------------------------------------------------------------------
# Test-Install.ps1 companion smoke test file must exist
# ------------------------------------------------------------------

def test_pester_smoke_file_present():
    p = ROOT / "tests" / "Test-Install.ps1"
    assert p.exists(), "tests/Test-Install.ps1 must exist for Windows CI"
    # Minimal sanity
    body = p.read_text(encoding="utf-8")
    assert "TestMode" in body or "Test-Path" in body
