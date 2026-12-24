"""What the hooks may keep of a tool call, decided before anything is queued or stored.

Runs inside every PostToolUse hook, so it imports the standard library and the
path policy of the resource index only. Settings come from the process
environment (the hooks run outside the MCP server); the two path settings can also be saved
from the dashboard:

* ``TAM_CAPTURE_DENY_PATHS`` - extra path globs, comma separated;
* ``TAM_CAPTURE_DENY_PATHS_DEFAULTS`` - ``0`` drops the built-in sensitive names;
* ``TAM_CAPTURE_DENY`` / ``TAM_CAPTURE_ALLOW`` - tool name globs, deny wins,
  an empty allow list means every tool;
* ``TAM_CAPTURE_OUTPUT_MAX`` - characters of tool output kept.

A call that touches a sensitive path is kept as tool name and path with a fixed
marker instead of its content; a call to a denied tool is not captured at all.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from resource_index.policy import SAFE_ENV_NAMES, SENSITIVE_NAMES

DENY_PATHS_ENV: Final = "TAM_CAPTURE_DENY_PATHS"
DENY_PATHS_DEFAULTS_ENV: Final = "TAM_CAPTURE_DENY_PATHS_DEFAULTS"
DENY_TOOLS_ENV: Final = "TAM_CAPTURE_DENY"
ALLOW_TOOLS_ENV: Final = "TAM_CAPTURE_ALLOW"
OUTPUT_MAX_ENV: Final = "TAM_CAPTURE_OUTPUT_MAX"

# The cap the observation queue always applied; kept as the default.
DEFAULT_OUTPUT_MAX: Final = 10_000
MIN_OUTPUT_MAX: Final = 100
TRUNCATION_MARKER: Final = "\n... [truncated]"
WITHHELD_MARKER: Final = "[content withheld: sensitive path]"

# Names beyond the resource index list that hold credentials all the same.
EXTRA_SENSITIVE_NAMES: Final = ("credentials", "credentials.json", ".netrc", ".git-credentials", "*.pfx", "*.p12",
                                "id_ecdsa*", "id_dsa*")
SENSITIVE_PATTERNS: Final = tuple(pattern.lower() for pattern in (*SENSITIVE_NAMES, *EXTRA_SENSITIVE_NAMES))
# Directories (and two credential files) whose whole content is sensitive, whatever the file name.
# A path is sensitive when these components appear consecutively in it, the last one included.
SENSITIVE_PATH_PARTS: Final = (".ssh", ".aws", ".gnupg", ".azure", ".config/gcloud", ".kube/config",
                               ".docker/config.json")

# TAM's own tools: their output is recalled memory, which must not come back as a new observation.
OWN_TOOL_PATTERNS: Final = ("mcp__memory__*", "mcp__plugin_total-agent-memory_memory__*",
                            "mcp__total-agent-memory__*", "mcp__tam__*")

# Tool input keys that hold a file path or a list of them.
PATH_KEYS: Final = ("file_path", "notebook_path", "path", "filepath", "file", "filename", "target_file",
                    "paths", "files")
COMMAND_KEY: Final = "command"
MCP_PREFIX: Final = "mcp__"
MCP_SEPARATOR: Final = "__"

_TRUE: Final = frozenset({"1", "true", "yes", "on"})
_FALSE: Final = frozenset({"0", "false", "no", "off"})
# Shell syntax around a path: whitespace, operators, redirections, quotes, assignments.
_COMMAND_SPLIT: Final = re.compile(r"""[\s;|&<>()'"`=,{}]+""")
_GLOB_CHARS: Final = frozenset("*?[")
# Characters tried when two glob patterns are tested for a common match: printable ASCII plus both patterns' own.
_PROBE_ALPHABET: Final = tuple(chr(code) for code in range(0x20, 0x7F))
_STAR: Final = "*"


def _globs(raw: str | None) -> tuple[str, ...]:
    return tuple(part.strip() for part in (raw or "").split(",") if part.strip())


def _normalize(path: str) -> str:
    return path.replace("\\", "/").lower()


def _basename(path: str) -> str:
    return _normalize(path).rstrip("/").rsplit("/", 1)[-1]


def _has_glob(text: str) -> bool:
    return any(char in _GLOB_CHARS for char in text)


def _parse_glob(pattern: str) -> list[str]:
    """Split a glob into single-character matchers: ``*``, ``?``, ``[...]`` or one literal character."""
    tokens: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "[":
            end = index + 2 if pattern[index + 1:index + 2] in ("!", "^") else index + 1
            end = end + 1 if pattern[end:end + 1] == "]" else end
            end = pattern.find("]", end)
            if end != -1:
                tokens.append(pattern[index:end + 1])
                index = end + 1
                continue
        tokens.append(char)
        index += 1
    return tokens


def _token_matches(token: str, char: str) -> bool:
    if token == "?":
        return True
    if token.startswith("[") and len(token) > 1:
        return fnmatch.fnmatchcase(char, token)
    return token == char


def globs_may_overlap(first: str, second: str) -> bool:
    """True when some string matches both glob patterns (``*``, ``?``, ``[...]``); exact, not a guess."""
    left, right = _parse_glob(first), _parse_glob(second)
    alphabet = tuple(dict.fromkeys((*_PROBE_ALPHABET, *first, *second)))
    seen: set[tuple[int, int]] = set()
    pending = [(0, 0)]
    while pending:
        i, j = pending.pop()
        if (i, j) in seen:
            continue
        seen.add((i, j))
        if i == len(left) and j == len(right):
            return True
        a = left[i] if i < len(left) else None
        b = right[j] if j < len(right) else None
        if a == _STAR:
            pending.append((i + 1, j))
        if b == _STAR:
            pending.append((i, j + 1))
        if a == _STAR and b is not None and b != _STAR and any(_token_matches(b, c) for c in alphabet):
            pending.append((i, j + 1))
        if b == _STAR and a is not None and a != _STAR and any(_token_matches(a, c) for c in alphabet):
            pending.append((i + 1, j))
        if a is not None and b is not None and _STAR not in (a, b) \
                and any(_token_matches(a, c) and _token_matches(b, c) for c in alphabet):
            pending.append((i + 1, j + 1))
    return False


def _glob_names_overlap(token_name: str, deny: str) -> bool:
    """Can the glob ``token_name`` expand to a name the pattern ``deny`` matches?

    A shell does not let a leading wildcard match a leading dot, and a name made of wildcards
    only (``*``) says nothing about which file is meant: neither counts.
    """
    if all(part in _GLOB_CHARS or part.startswith("[") for part in _parse_glob(token_name)):
        return False
    if token_name[0] in _GLOB_CHARS:
        if _is_suffix_glob(token_name) and _has_glob(deny) and deny[0] not in _GLOB_CHARS:
            return False  # ``*.py`` against ``id_rsa*``: only an unusual name could match both
        return globs_may_overlap(token_name, deny) and _overlap_without_leading_dot(token_name, deny)
    return globs_may_overlap(token_name, deny)


def _is_suffix_glob(name: str) -> bool:
    """``*.py``, ``??.txt``: wildcards first, then literal text with no further wildcard."""
    tail = name.lstrip("*?")
    return bool(tail) and not _has_glob(tail)


def _overlap_without_leading_dot(token_name: str, deny: str) -> bool:
    """Overlap of ``[!.]`` + the rest of the token with ``deny``: a leading wildcard skips dotfiles."""
    rest = token_name[1:] if token_name[0] != "[" else token_name[token_name.find("]") + 1:]
    if token_name[0] == _STAR:
        return globs_may_overlap("[!.]*" + rest if rest else "[!.]*", deny)
    return globs_may_overlap("[!.]" + rest, deny)


def _component_may_match(component: str, wanted: str) -> bool:
    if not _has_glob(component):
        return component == wanted
    # Only a glob that starts with a literal dot can reach a dot directory.
    return component.startswith(".") and globs_may_overlap(component, wanted)


def _bounded_int(raw: str | None, default: int) -> int:
    try:
        value = int((raw or "").strip())
    except ValueError:
        return default
    return max(value, MIN_OUTPUT_MAX)


def _flag(raw: str | None, default: bool) -> bool:
    value = (raw or "").strip().lower()
    if value in _TRUE:
        return True
    return False if value in _FALSE else default


def clip_output(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters with the truncation marker."""
    return text if len(text) <= limit else text[:limit] + TRUNCATION_MARKER


def _tool_names(tool: str) -> tuple[str, ...]:
    """Full name, plus the bare name of an MCP tool (``mcp__server__name`` -> ``name``)."""
    if tool.startswith(MCP_PREFIX) and MCP_SEPARATOR in tool[len(MCP_PREFIX):]:
        return (tool, tool.rsplit(MCP_SEPARATOR, 1)[-1])
    return (tool,)


def _matches_tool(tool: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for name in _tool_names(tool) for pattern in patterns)


@dataclass(frozen=True)
class Decision:
    """What to do with one tool call."""

    capture: bool
    output: str = ""
    withheld_paths: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class CapturePolicy:
    deny_paths: tuple[str, ...]
    deny_tools: tuple[str, ...]
    allow_tools: tuple[str, ...] = ()
    output_max: int = DEFAULT_OUTPUT_MAX
    deny_parts: tuple[str, ...] = ()

    @classmethod
    def load(cls, environ: Mapping[str, str], memory_dir: Path | None = None) -> CapturePolicy:
        """Policy from ``environ``; the path settings saved from the dashboard in ``memory_dir`` win over it."""
        if memory_dir is not None:
            from ambient.settings import saved_values

            environ = {**environ, **saved_values(memory_dir)}
        defaults = _flag(environ.get(DENY_PATHS_DEFAULTS_ENV), True)
        builtin = SENSITIVE_PATTERNS if defaults else ()
        extra = tuple(_normalize(glob) for glob in _globs(environ.get(DENY_PATHS_ENV)))
        return cls(deny_paths=(*builtin, *extra),
                   deny_tools=(*OWN_TOOL_PATTERNS, *_globs(environ.get(DENY_TOOLS_ENV))),
                   allow_tools=_globs(environ.get(ALLOW_TOOLS_ENV)),
                   output_max=_bounded_int(environ.get(OUTPUT_MAX_ENV), DEFAULT_OUTPUT_MAX),
                   deny_parts=SENSITIVE_PATH_PARTS if defaults else ())

    def tool_allowed(self, tool: str) -> bool:
        if _matches_tool(tool, self.deny_tools):
            return False
        return not self.allow_tools or _matches_tool(tool, self.allow_tools)

    def _in_sensitive_part(self, normalized: str) -> bool:
        """Is the path, or something below it, one of the sensitive directories or files?"""
        components = [part for part in normalized.split("/") if part]
        for part in self.deny_parts:
            wanted = part.split("/")
            for start in range(len(components) - len(wanted) + 1):
                if all(_component_may_match(components[start + k], wanted[k]) for k in range(len(wanted))):
                    return True
        return False

    def _glob_is_sensitive(self, normalized: str, name: str) -> bool:
        """Could the glob ``name`` (the last component of ``normalized``) expand to a denied name?"""
        for glob in self.deny_paths:
            if "/" in glob:
                if globs_may_overlap(normalized, glob) or globs_may_overlap(normalized, "*/" + glob.lstrip("/")):
                    return True
            elif _glob_names_overlap(name, glob):
                return True
        return False

    def is_sensitive(self, path: str) -> bool:
        normalized = _normalize(path).rstrip("/")
        name = normalized.rsplit("/", 1)[-1]
        if self._in_sensitive_part(normalized):
            return True
        if not name or name in SAFE_ENV_NAMES:
            return False
        if _has_glob(name) and self._glob_is_sensitive(normalized, name):
            return True
        return any(fnmatch.fnmatchcase(name, glob) or fnmatch.fnmatchcase(normalized, glob)
                   or fnmatch.fnmatchcase(normalized, "*/" + glob.lstrip("/")) for glob in self.deny_paths)

    def sensitive_paths(self, tool_input: Mapping[str, Any] | None) -> tuple[str, ...]:
        """Sensitive paths named by the input: path arguments, and path-like tokens of a shell command."""
        data = tool_input or {}
        candidates: list[str] = []
        for key in PATH_KEYS:
            value = data.get(key)
            if isinstance(value, str):
                candidates.append(value)
            elif isinstance(value, list):
                candidates.extend(item for item in value if isinstance(item, str))
        command = data.get(COMMAND_KEY)
        if isinstance(command, list):
            command = " ".join(str(part) for part in command)
        if isinstance(command, str):
            candidates.extend(token for token in _COMMAND_SPLIT.split(command) if token)
        found = dict.fromkeys(path for path in candidates if self.is_sensitive(path))
        return tuple(found)

    def decide(self, tool: str, tool_input: Mapping[str, Any] | None, output: str) -> Decision:
        """Capture, withhold the content, or skip: the single gate before the observation queue."""
        if not self.tool_allowed(tool):
            return Decision(capture=False, reason="tool")
        paths = self.sensitive_paths(tool_input)
        if paths:
            return Decision(capture=True, output=f"{WITHHELD_MARKER} {', '.join(paths)}",
                            withheld_paths=paths, reason="path")
        return Decision(capture=True, output=output)
