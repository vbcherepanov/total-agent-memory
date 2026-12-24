"""Credential redaction shared by every path that writes user text to disk.

Tool arguments, stored records, captured prompts, queued tool output and
transcripts all go through `redact_secrets`, so one list decides what never
reaches `memory.db`, the raw call log or the extract queue.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from privacy_filter import redact_private_sections

REDACTED = "[REDACTED]"


def _luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _redact_card(match: re.Match[str]) -> str:
    # Only numbers that pass the Luhn check are card numbers; order ids,
    # timestamps and other 16-digit values stay readable.
    digits = re.sub(r"\D", "", match.group(0))
    return REDACTED if _luhn_valid(digits) else match.group(0)




def strip_private_blocks(text: str, placeholder: str = REDACTED) -> str:
    """Replace each outermost <private> block with `placeholder`.

    Case-insensitive, tolerant of spaces inside the tags, nesting-safe; an unterminated block hides the rest
    (failing closed beats leaking the tail). This is the single implementation every writer uses.
    """
    return redact_private_sections(text, placeholder)[0]


class _PrivateBlockStripper:
    """`re.Pattern.sub`-shaped adapter over `strip_private_blocks` for callers that hold a pattern name."""

    @staticmethod
    def sub(repl: str, text: str) -> str:
        return strip_private_blocks(text, repl)


PRIVATE_BLOCK_RE = _PrivateBlockStripper()

# The look-behind starts a match only at the beginning of a local-part run, so a long run of
# address characters without an "@" is scanned once, not once per character.
EMAIL_PATTERN = re.compile(r"(?<![a-zA-Z0-9._%+-])[a-zA-Z0-9._%+-]++@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")

# Every quantifier below is bounded or possessive and every pattern is anchored on a literal
# (keyword, "://", command name), so a 1 GB store cannot hit quadratic backtracking.
MAX_CREDENTIAL_CHARS = 128      # longest password / URL credential the patterns follow
MAX_QUOTED_VALUE_CHARS = 300    # longest quoted value ("two words") taken whole
MAX_COMMAND_TOKENS = 12         # words between a command name and its credential flag
# Prose ("password is X", "пароль: X") carries no syntax, so the value itself must look like a
# credential: no whitespace, at least this long, not a placeholder or common word, and holding a
# digit, a symbol or an inner capital. A lower-case word ("stored", "vault") is prose and survives;
# the price is that an all-letter lower-case password written in prose is not caught.
MIN_PROSE_CREDENTIAL_CHARS = 6
# Digit-only token values up to this long are counters ("token: 512"), not credentials.
MAX_NUMERIC_TOKEN_CHARS = 6
# Existing rule for "token: value": 8+ chars with a capital, digit or + / =, or 20+ chars.
TOKEN_COLON_MIN_MIXED_CHARS = 8
TOKEN_COLON_MIN_PLAIN_CHARS = 20

_QUOTES = "\"'"
_TRAILING_PUNCTUATION = ".,;:)\"'"
_PLACEHOLDER_WORDS = frozenset({
    "none", "null", "nil", "undefined", "true", "false", "yes", "no", "empty", "redacted", "xxx",
})
# Words that follow a credential keyword or flag in ordinary sentences.
_PROSE_WORDS = frozenset({
    "the", "a", "an", "and", "or", "not", "is", "are", "was", "to", "for", "in", "on", "of", "with",
    "that", "this", "it", "as", "by", "be", "stored", "set", "required", "optional", "your", "here",
    "flag", "option", "argument", "value", "parameter", "param", "hidden", "masked", "example",
    "changeme", "placeholder", "unset", "missing", "also", "instead", "must", "should", "can",
    "не", "и", "в", "на", "из", "для", "это", "нужен", "нужно", "хранится", "указан", "задан",
    "скрыт", "пустой", "нет", "да", "или", "тоже",
})
_PLACEHOLDER_SHAPE_RE = re.compile(
    r"(?:[*xX#•·._-]{3,}$"                    # ******** , xxxx , ....
    r"|\[REDACTED\]|<|\$|%\w+%|\{|…"          # [REDACTED], <your password>, $VAR, ${VAR}, %VAR%, {{ x }}
    r"|[A-Za-z_][\w.]+\("                     # get_password()
    r"|[A-Za-z_][\w.]*\["                     # config["db"]
    r"|(?:os\.environ|process\.env|ENV)\b"    # environment lookups
    r"|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$)"       # DB_PASSWORD: a variable name, not a value
)


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] in _QUOTES and value[-1] == value[0]:
        return value[1:-1]
    return value[1:] if value[:1] in _QUOTES else value


def _is_placeholder(value: str) -> bool:
    """True for empty, masked, templated, null-like or code-reference values that hold no secret."""
    inner = _unquote(value).strip()
    return (not inner or inner.casefold() in _PLACEHOLDER_WORDS
            or _PLACEHOLDER_SHAPE_RE.match(inner) is not None)


def _mask(value: str) -> str:
    """REDACTED in place of `value`, keeping the quotes of a quoted value so JSON stays valid."""
    if len(value) >= 2 and value[0] in _QUOTES and value[-1] == value[0]:
        return value[0] + REDACTED + value[0]
    return REDACTED


def _head(match: re.Match[str]) -> str:
    """Text of the match that precedes the `val` group."""
    return match.string[match.start():match.start("val")]


def _credential_shaped(value: str) -> bool:
    """Prose rule: does a bare word look like a credential rather than a word?"""
    inner = _unquote(value)
    if (len(inner) < MIN_PROSE_CREDENTIAL_CHARS or any(c.isspace() for c in inner)
            or inner.casefold() in _PROSE_WORDS or _is_placeholder(inner)
            or inner.startswith(("/", "~", "./")) or "://" in inner):
        return False
    has_digit = any(c.isdigit() for c in inner)
    has_symbol = any(not c.isalnum() and c not in "-_." for c in inner)
    inner_capital = any(c.isupper() for c in inner[1:]) and any(c.islower() for c in inner)
    return has_digit or has_symbol or inner_capital


def _token_colon_shaped(value: str) -> bool:
    inner = _unquote(value)
    if len(inner) >= TOKEN_COLON_MIN_PLAIN_CHARS:
        return True
    return len(inner) >= TOKEN_COLON_MIN_MIXED_CHARS and any(c.isupper() or c.isdigit() or c in "+/=" for c in inner)


def _assignment(match: re.Match[str]) -> str:
    """`name = value` where the name carries a credential keyword."""
    value = match.group("val")
    if _is_placeholder(value):
        return match.group(0)
    if match.group("key").casefold() == "token":
        inner = _unquote(value)
        if inner.isdigit() and len(inner) <= MAX_NUMERIC_TOKEN_CHARS:
            return match.group(0)
        if match.group("op") == ":" and not _token_colon_shaped(value):
            return match.group(0)
    return _head(match) + _mask(value)


def _command_value(match: re.Match[str]) -> str:
    """Credential flag of a known command: the value is redacted unless it is a reference or a word."""
    value = match.group("val")
    if _is_placeholder(value) or _unquote(value).casefold() in _PROSE_WORDS or value.startswith("-"):
        return match.group(0)
    return _head(match) + _mask(value)


def _login_password(match: re.Match[str]) -> str:
    """`login/password: user / VALUE` keeps the user name and redacts the password."""
    value = match.group("val")
    if _is_placeholder(value) or _unquote(value).casefold() in _PROSE_WORDS:
        return match.group(0)
    return _head(match) + REDACTED


def _prose(match: re.Match[str]) -> str:
    value = match.group("val")
    core = value.rstrip(_TRAILING_PUNCTUATION)
    if not _credential_shaped(core):
        return match.group(0)
    return _head(match) + REDACTED + value[len(core):]


def _dsn_password(match: re.Match[str]) -> str:
    if _is_placeholder(match.group("val")):
        return match.group(0)
    return _head(match) + REDACTED + "@"


def _command_pattern(command: str, flag: str, glue: str) -> re.Pattern[str]:
    """`command ... flag VALUE`: `flag` only counts inside a line that starts with `command`."""
    return re.compile(
        rf"(?<![\w-])(?:{command})(?:[ \t]++[^\s|;&]++){{0,{MAX_COMMAND_TOKENS}}}?[ \t]++(?:{flag}){glue}"
        rf"(?P<val>\"[^\"\n]*+\"|'[^'\n]*+'|[^\s\"']++)")


_VALUE = (rf"(?P<val>\"[^\"\n]{{0,{MAX_QUOTED_VALUE_CHARS}}}\"|'[^'\n]{{0,{MAX_QUOTED_VALUE_CHARS}}}'"
          r"|[\"']?[^\s\"']++(?:[\"'](?=[^\s\"',;)}\]])[^\s\"']*+)*+)")
_PROSE_KEYWORDS = (r"пароль|пароля|паролем|токен|ключ(?:[ \t]+api)?|api[ \t-]?ключ|секрет|"
                   r"password|passwd|passcode|passphrase|pass|token|secret|api[ \t-]?key")

# (pattern, replacement). Order matters: specific key formats run before the
# generic `name = value` rules so a key is replaced whole, not half.
SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = (
    # PEM private key blocks, including a header whose END line is missing.
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY-----|.*\Z)",
                re.DOTALL), REDACTED),
    # Credentials embedded in a URL: scheme://[user]:password@host. The password may hold a raw "@"
    # (when another "@" follows before the path) or a raw "/" (but "host:8080/path@x" is a path).
    (re.compile(rf"(?<=[A-Za-z0-9+.-])(://)[^\s:/@]*+:"
                rf"(?:[^\s@/]{{0,{MAX_CREDENTIAL_CHARS}}}+|(?!\d{{1,5}}/)[^\s@?#]{{0,{MAX_CREDENTIAL_CHARS}}}+)"
                rf"(?:@(?=[^\s@/]{{0,{MAX_CREDENTIAL_CHARS}}}@)[^\s@/]{{0,{MAX_CREDENTIAL_CHARS}}}+){{0,3}}+@"),
     r"\1" + REDACTED + "@"),
    # user:password@host:port, user:password@IPv4 and user:password@tcp(host:port) without a scheme.
    (re.compile(rf"(?<![\w@:/.%+-])[\w.-]{{1,64}}:(?P<val>[^\s@/'\"]{{1,{MAX_CREDENTIAL_CHARS}}}+)"
                r"@(?=(?:\d{1,3}(?:\.\d{1,3}){3}|(?:tcp|unix)\(|[A-Za-z0-9._-]{1,255}:\d{2,5}(?!\d)))"),
     _dsn_password),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"), REDACTED),                      # Anthropic
    (re.compile(r"\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}"), REDACTED),   # OpenAI project/service keys
    (re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"), REDACTED),   # Stripe
    (re.compile(r"\b(?:sk|pk|api[_-]?key)[_-]?[A-Za-z0-9]{20,}", re.IGNORECASE), REDACTED),  # generic sk-/pk-/apikey
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}"), REDACTED),                   # GitHub fine-grained PAT
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}"), REDACTED),                     # GitHub classic tokens
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"), REDACTED),                       # GitLab PAT
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), REDACTED),                  # Slack tokens
    (re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]+"), REDACTED),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}"), REDACTED),                          # Google API key
    (re.compile(r"\bhf_[A-Za-z0-9]{30,}"), REDACTED),                            # Hugging Face
    (re.compile(r"\bnpm_[A-Za-z0-9]{36}"), REDACTED),                            # npm
    (re.compile(r"\b\d{8,10}:AA[0-9A-Za-z_-]{33}\b"), REDACTED),                 # Telegram bot
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), REDACTED),                    # AWS access key id
    (re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}(?:\.[A-Za-z0-9_-]+)?"), REDACTED),  # JWT
    # Bearer values: 8+ token characters containing an upper-case letter, digit or + / =, or 16+ plain
    # lower-case characters. A snake_case identifier ("refresh_token_validation_flow") is prose and survives.
    (re.compile(r"\b(?i:bearer)\s+(?:(?=[A-Za-z0-9._~+/-]*[A-Z0-9+/=])[A-Za-z0-9._~+/-]{8,}"
                r"|(?![a-z]+(?:_[a-z]+)+(?![A-Za-z0-9._~+/=-]))[A-Za-z0-9._~+/-]{16,})=*"), REDACTED),
    (re.compile(r"\bauthorization\s*:\s*(?:(?:basic|bearer|digest|token)\s+\S+|[A-Za-z0-9._~+/=-]{20,})",
                re.IGNORECASE), REDACTED),
    # Command lines: only commands known to take a credential flag. `-p` is a port for ssh, docker run and
    # redis-cli, so it is never matched generically.
    (_command_pattern(r"mysql(?:dump|admin|pump|check|import|show|slap)?|mariadb(?:-dump|-admin)?", "-p", r"(?=\S)"),
     _command_value),                                                          # mysql -u root -pVALUE
    (_command_pattern(r"sshpass|mongo(?:sh|dump|restore|import|export|stat|top)?", "-p", r"[ \t]*+"),
     _command_value),                                                          # sshpass -p VALUE
    (_command_pattern(r"redis-cli", "-a|--pass", r"[ \t=]++"), _command_value),
    (_command_pattern(r"ldap(?:search|modify|add|delete|passwd|compare)", "-w", r"[ \t]*+"), _command_value),
    (_command_pattern(r"docker[ \t]++login", "-p", r"[ \t]*+"), _command_value),
    (re.compile(rf"(?<![\w-])curl(?:[ \t]++[^\s|;&]++){{0,{MAX_COMMAND_TOKENS * 3}}}?[ \t]++(?:-u|--user)(?:[ \t]++|=)"
                r"[\"']?[^\s:\"']*+:(?P<val>[^\s\"']++)"), _command_value),   # curl -u user:VALUE
    (re.compile(r"(?<![\w-])(?:login|user(?:name)?|логин)[ \t]*+/[ \t]*+(?:password|passwd|pass|пароль)"
                r"[ \t]*+[:=-][ \t]*+[^\s/]++[ \t]*+/[ \t]*+(?P<val>\S++)", re.IGNORECASE),
     _login_password),                                                         # логин/пароль: user / VALUE
    # name = value / name: value for names that carry a credential keyword, with any prefix
    # (OPENAI_API_KEY, MYSQL_ROOT_PASSWORD, PGPASSWORD, X-Api-Key). A name that continues after
    # api_key / token ("token_count", "max_tokens") is code, not a credential. Values: a quoted string
    # (spaces allowed) or one word; masked, templated and code-reference values are left alone.
    (re.compile(r"(?P<key>(?:secret|passw(?:or)?d|pwd)(?:[_-][A-Za-z0-9]+){0,4}|(?:api|access|private)[_-]?key"
                r"|token|[_-]pass)[\"']?[ \t]*+(?P<op>[:=])[ \t]*+" + _VALUE, re.IGNORECASE), _assignment),
    # `--password VALUE`, `--auth-token VALUE`; `--flag=VALUE` is covered by the rule above.
    (re.compile(r"(?<![\w-])--(?:[\w-]{1,30}-)?(?:password|passwd|pass|token|secret|api-?key)[ \t]++"
                r"(?P<val>\"[^\"\n]*+\"|'[^'\n]*+'|[^\s\"']++)", re.IGNORECASE), _command_value),
    # Prose: "пароль: VALUE", "password is VALUE", "токен - VALUE", "ключ API: VALUE".
    (re.compile(rf"(?<![\w-])(?:{_PROSE_KEYWORDS})(?:[ \t]*+[:=][ \t]*+|[ \t]++[-–—][ \t]++|[ \t]++(?:is|это)[ \t]++)"
                r"(?P<val>[^\s]++)", re.IGNORECASE), _prose),
    (EMAIL_PATTERN, REDACTED),                                                    # e-mail addresses
    # Payment card numbers: a standalone run of 16 digits, not a piece of a
    # UUID or another hyphenated or alphanumeric identifier.
    (re.compile(r"(?<![\w-])\d{4}[ -]?\d{4}[ -]?\d{4}[ -]?\d{4}(?![\w-])"), _redact_card),
)

# Argument keys that carry filesystem locations, never user prose. A path may
# legitimately contain an '@' or look like a key=value pair.
PATH_KEYS = frozenset({"path", "paths", "file", "file_path", "root", "dataset_path", "dir", "directory"})


# Argument keys that name things to look up or link (query text, KG subjects and objects,
# entity names). An e-mail address there is an identifier, and replacing it would collapse
# distinct subjects into one "[REDACTED]" node; credentials in them are still redacted.
IDENTIFIER_KEYS = frozenset({"query", "q", "find", "subject", "object", "entity", "entity_name", "name",
                             "source", "target", "from", "to"})


def redact_secrets(text: str, keep_emails: bool = False) -> tuple[str, bool]:
    """Return `text` with every recognised credential replaced, and whether anything changed.

    `keep_emails` leaves e-mail addresses alone (identifier fields); every other pattern still applies.
    """
    if not text or not isinstance(text, str):
        return text, False
    cleaned = text
    for pattern, replacement in SECRET_PATTERNS:
        if keep_emails and pattern is EMAIL_PATTERN:
            continue
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned, cleaned != text


def redact_value(value: Any, key: str | None = None) -> tuple[Any, bool]:
    """Redact every string inside a JSON-like value; path-valued keys are left alone."""
    if key in PATH_KEYS:
        return value, False
    if isinstance(value, str):
        return redact_secrets(value, keep_emails=key in IDENTIFIER_KEYS)
    if isinstance(value, dict):
        changed = False
        out = {}
        for k, v in value.items():
            out[k], hit = redact_value(v, k)
            changed = changed or hit
        return out, changed
    if isinstance(value, (list, tuple)):
        changed = False
        items = []
        for v in value:
            new, hit = redact_value(v, key)
            items.append(new)
            changed = changed or hit
        return (type(value)(items) if isinstance(value, tuple) else items), changed
    return value, False
