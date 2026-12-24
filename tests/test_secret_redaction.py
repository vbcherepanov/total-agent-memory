"""Credentials never reach disk: stored records, the raw call log, prompts, queued tool output."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from tests.pg_store_support import store_backend  # noqa: F401 — fixture

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from secret_redaction import REDACTED, redact_secrets, redact_value

# Key-shaped values are split in the source so secret scanners do not take them for real keys.
SECRETS = {
    "stripe": "sk_" + "live_" + "51HxYzAbCdEfGhIjKlMnOpQrStUvWx",
    "anthropic": "sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
    "openai": "sk-proj-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
    "github_fine_grained": "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz",
    "github_classic": "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    "gitlab": "glpat-AbCdEfGhIjKlMnOpQrSt",
    "slack": "xox" + "b-1234567890-0987654321-AbCdEfGhIjKlMnOpQrSt",
    "google": "AIza" + "SyAbCdEfGhIjKlMnOpQrStUvWxYz0123456",
    "huggingface": "hf_AbCdEfGhIjKlMnOpQrStUvWxYz01234567",
    "aws_key_id": "AKIAIOSFODNN7EXAMPLE",
}
# Values that must disappear although their surrounding text is not a key format.
EMBEDDED = {
    "url_password": ("postgres://app:S3cretDsnPass@db:5432/shop", "S3cretDsnPass"),
    "pem_body": ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAA\n-----END OPENSSH PRIVATE KEY-----",
                 "b3BlbnNzaC1rZXktdjEAAAA"),
    "aws_secret": ("aws_secret_access_key = wJalrXUtnFEMIK7MDENGbPxRfiCY", "wJalrXUtnFEMIK7MDENGbPxRfiCY"),
    "password": ("password=Hunter2Secret!", "Hunter2Secret"),
    "client_secret": ("CLIENT_SECRET: abcdef123456", "abcdef123456"),
}
PROBE = "creds: " + " ; ".join([*SECRETS.values(), *(text for text, _ in EMBEDDED.values())])
NEEDLES = [*SECRETS.values(), *(needle for _, needle in EMBEDDED.values())]


def leaked(blob: str) -> list[str]:
    return [needle for needle in NEEDLES if needle in blob]


@pytest.mark.parametrize("name", sorted(SECRETS))
def test_key_formats_are_redacted_whole(name):
    text, changed = redact_secrets(f"use {SECRETS[name]} here")
    assert changed
    assert text == f"use {REDACTED} here"


@pytest.mark.parametrize("name", sorted(EMBEDDED))
def test_embedded_secret_values_are_redacted(name):
    text, changed = redact_secrets(EMBEDDED[name][0])
    assert changed
    assert EMBEDDED[name][1] not in text


@pytest.mark.parametrize("card", [
    "4111" + "111111111111",
    "4111 " + "1111 1111 1111",
    "5500-" + "0000-0000-0004",
])
def test_payment_card_numbers_are_redacted(card):
    text, changed = redact_secrets(f"paid with {card} today")
    assert changed
    assert text == f"paid with {REDACTED} today"


@pytest.mark.parametrize("text", [
    "request 12345678-1234-4234-9acc-b8df23f981f4 failed",   # UUID whose first groups are all digits
    "order 1234567812345678 shipped",                        # 16 digits that fail the Luhn check
    "build abc1234567812345670 done",                        # digits inside a longer identifier
])
def test_identifiers_that_look_like_card_numbers_survive(text):
    assert redact_secrets(text) == (text, False)


def test_digit_only_uuid_request_id_survives_redaction():
    args = {"content": "note", "request_id": "12345678-1234-4234-9acc-b8df23f981f4"}
    assert redact_value(args) == (args, False)


def test_url_keeps_host_after_redacting_credentials():
    assert redact_secrets("postgres://app:pw@db:5432/shop")[0] == f"postgres://{REDACTED}@db:5432/shop"


@pytest.mark.parametrize("text", [
    "max_tokens: 4096",
    "def f(token_count=3): pass",
    "We use PostgreSQL 18 on port 5433",
    "see https://github.com/vbcherepanov/total-agent-memory",
    "password reset flow: send a link",
    "Moved order events to Kafka; token budget 7k",
])
def test_ordinary_text_is_untouched(text):
    assert redact_secrets(text) == (text, False)


def test_redact_value_walks_nested_arguments_and_skips_paths():
    value, changed = redact_value({
        "content": f"key {SECRETS['stripe']}",
        "tags": [SECRETS["anthropic"]],
        "options": [{"pros": [f"pw {EMBEDDED['password'][0]}"]}],
        "path": "/Users/dev@corp.example/project",
        "limit": 5,
    })
    assert changed
    assert not leaked(json.dumps(value))
    assert value["path"] == "/Users/dev@corp.example/project"
    assert value["limit"] == 5


@pytest.fixture
def live_server(store_backend, monkeypatch, tmp_path):  # noqa: F811 — pytest fixture injection
    for sub in ("raw", "blobs", "chroma"):
        (tmp_path / sub).mkdir(exist_ok=True)
    import server
    monkeypatch.setattr(server, "MEMORY_DIR", tmp_path)
    store = server.Store(database=store_backend)
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "recall", server.Recall(store))
    monkeypatch.setattr(server, "SID", "sess-secrets")
    monkeypatch.setattr(server, "BRANCH", "")
    monkeypatch.setattr(server, "_v5_modules", {})
    store.db.execute("INSERT INTO sessions (id, started_at, project, status) VALUES (?, ?, ?, ?)",
                     (server.SID, "2026-09-28T00:00:00Z", "p", "open"))
    store.db.commit()
    yield server, store, tmp_path
    store.db.close()


def call(server, tool, **args):
    content, is_error = asyncio.run(server._call_tool_impl(tool, args))
    return content[0].text, is_error


def test_every_write_tool_stores_no_secret(live_server):
    server, store, root = live_server
    writes = {
        "memory_save": {"type": "fact", "project": "p", "content": PROBE, "context": PROBE},
        "memory_save_fast": {"type": "fact", "project": "p", "content": "fast " + PROBE},
        "memory_observe": {"tool_name": "Bash", "summary": PROBE, "observation_type": "change", "project": "p"},
        "memory_episode_save": {"narrative": PROBE, "outcome": "routine", "project": "p",
                                "concepts": ["x"], "approaches_tried": [PROBE], "key_insight": PROBE},
        "session_end": {"session_id": "s1", "project": "p", "summary": PROBE, "highlights": [PROBE],
                        "pitfalls": [PROBE], "next_steps": [PROBE]},
        "kg_add_fact": {"subject": "p", "predicate": "uses_key", "object": PROBE, "context": PROBE, "project": "p"},
        "self_error_log": {"description": PROBE, "category": "config", "severity": "low", "fix": PROBE,
                           "context": PROBE, "project": "p"},
        "learn_error": {"file": "a.py", "error": PROBE, "root_cause": PROBE, "fix": PROBE,
                        "pattern": "p1", "project": "p"},
        "self_reflect": {"reflection": PROBE, "task_summary": PROBE, "outcome": "success", "project": "p"},
        "save_intent": {"prompt": PROBE, "project": "p", "session_id": "s1"},
        "workflow_learn": {"name": "w", "steps": [PROBE], "trigger_keywords": ["k"], "project": "p"},
        "self_insight": {"action": "add", "content": PROBE, "category": "config", "project": "p"},
    }
    for name, args in writes.items():
        text, is_error = call(server, name, **args)
        assert not is_error, (name, text)
        assert not leaked(text), name

    tables = [r[0] for r in store.db.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
        if store.is_postgres else "SELECT name FROM sqlite_master WHERE type='table'")]
    for table in tables:
        rows = store.db.execute(f'SELECT * FROM "{table}"').fetchall()
        assert not leaked(json.dumps([tuple(r) for r in rows], default=str)), table

    for log in (root / "raw").glob("*.jsonl"):
        assert not leaked(log.read_text(encoding="utf-8")), log.name


def test_intent_hook_path_redacts_the_prompt(tmp_path):
    import intents
    db = tmp_path / "memory.db"
    assert intents.save_intent(db, PROBE, "s1", "p")
    rows = sqlite3.connect(db).execute("SELECT * FROM intents").fetchall()
    assert rows
    assert not leaked(json.dumps(rows, default=str))


def test_tool_observation_queue_redacts_output(tmp_path):
    from auto_extract_active import capture_tool_observation
    path = capture_tool_observation("Bash", "cat .env\n" + PROBE, session_id="s1", project="p",
                                    queue_dir=tmp_path)
    assert path is not None
    assert not leaked(path.read_text(encoding="utf-8"))


def test_transcript_sanitize_uses_the_shared_patterns():
    from extract_transcript import sanitize
    assert not leaked(sanitize(PROBE))


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_team_gateway_redacts_before_the_workspace(team_backend, tmp_path, monkeypatch):
    from team_memory.contracts import DomainError
    from team_memory.registry import Registry
    from team_memory.service import MemoryService
    from team_memory.worker import WorkerPool
    monkeypatch.setenv("MEMORY_LLM_ENABLED", "false")
    monkeypatch.setenv("MEMORY_QUALITY_GATE_ENABLED", "false")
    monkeypatch.setenv("MEMORY_MODE", "fast")
    registry = Registry(tmp_path)
    registry.add_user("vasya", "Вася")
    token = registry.issue_token("vasya", "codex")
    service = MemoryService(registry, WorkerPool(registry.root, maximum=1))
    try:
        saved = await service.call(token, "memory_save", {"content": PROBE, "context": PROBE, "tags": ["t"]})
        assert not leaked(json.dumps(saved, ensure_ascii=False))
        found = await service.call(token, "memory_get", {"id": saved["data"]["id"]})
        assert not leaked(json.dumps(found, ensure_ascii=False))
        with pytest.raises((DomainError, ValueError)):
            await service.call(token, "memory_save", {"content": "   "})
    finally:
        service.pool.close()


@pytest.mark.parametrize("text, secret", [
    ("token=mysecrettoken", "mysecrettoken"),
    ("api_key: hunter-two", "hunter-two"),
    ('{"api_key": "hunter-two"}', "hunter-two"),
    ("password=hunter2", "hunter2"),
    ("bearer abcdefghijklmnopqrstuv", "abcdefghijklmnopqrstuv"),
    ("Bearer AbC12345", "AbC12345"),
    ("Authorization: Bearer abcdefghijklmnopqrstuv", "abcdefghijklmnopqrstuv"),
])
def test_plain_credential_assignments_and_bearer_values_are_redacted(text, secret):
    cleaned, changed = redact_secrets(text)
    assert changed
    assert secret not in cleaned


@pytest.mark.parametrize("text", [
    "the token is valid",
    "password reset flow",
    "bearer token refresh flow",
    "the bearer refresh_token_validation_flow handler",
])
def test_prose_with_credential_words_still_survives(text):
    assert redact_secrets(text) == (text, False)


# Fake values only; the host is a documentation address (TEST-NET-3) and the private range is spelled in pieces.
PW = "Zq7" + "-fake-" + "Pw9x"
LEAKS = [
    # 1. URL credentials: no user name, raw "@" and "/" in the password
    (f"REDIS_URL=redis://:{PW}@cache:6379/0", PW, "@cache:6379/0"),
    ("postgres://app:p@ss" + "W0rd@db:5432/shop", "W0rd", "@db:5432/shop"),
    ("postgres://app:p@ss" + "W0rd@db:5432/shop?mail=a@b.example", "W0rd", "@db:5432/shop"),
    ("amqp://guest:pa/ss" + "W0rd@mq:5672/vh", "W0rd", "@mq:5672/vh"),
    ("see https://app:pw" + "Q9@host.example/p?mail=a@b.example now", "pwQ9", "host.example/p"),
    # 2. env-style names with a prefix or suffix
    (f"OPENAI_API_KEY={PW}", PW, "OPENAI_API_KEY="),
    (f"export GH_TOKEN={PW}", PW, "GH_TOKEN="),
    (f"DB_PASS={PW}", PW, "DB_PASS="),
    (f"PGPASSWORD={PW} psql -h db -U app", PW, "psql -h db -U app"),
    (f"MYSQL_ROOT_PASSWORD: {PW}", PW, "MYSQL_ROOT_PASSWORD"),
    (f"X_SECRET={PW}", PW, "X_SECRET="),
    (f"AUTH_TOKEN={PW}", PW, "AUTH_TOKEN="),
    (f"githubToken: {PW}", PW, "githubToken"),
    # 3. JSON / YAML / dict inside plain text, quoted values with spaces
    (f'config {{"password": "{PW}", "user": "app"}}', PW, '"user": "app"'),
    (f"cfg = {{'api_key': '{PW}'}}", PW, "'api_key'"),
    ('password: "two ' + 'words here"', "words", "password"),
    ('password="two ' + 'words" next', "words", " next"),
    (f"DB_PASSWORD='{PW} x'", PW, "DB_PASSWORD"),
    # 4. command lines
    (f"mysql -pHunter{PW}", PW, "mysql -p"),
    (f"mysql -u root -p{PW} -e 'select 1'", PW, "-u root"),
    (f"mysqldump -h db -u app -p{PW} shop", PW, "shop"),
    (f"sshpass -p {PW} ssh host.example", PW, "ssh host.example"),
    (f"sshpass -p '{PW}' ssh host", PW, "ssh host"),
    (f"mongosh --host db -u app -p {PW}", PW, "-u app"),
    (f"redis-cli -h cache -a {PW} ping", PW, "ping"),
    (f"ldapsearch -x -D cn=admin -w {PW} -b dc=x", PW, "-b dc=x"),
    (f"docker login -u app -p {PW} registry.example", PW, "registry.example"),
    (f"run --password {PW} --verbose", PW, "--verbose"),
    (f"run --password={PW} --verbose", PW, "--verbose"),
    (f"run --token {PW}", PW, "run --token"),
    (f"run --auth-token {PW}", PW, "run --auth-token"),
    (f"curl -u deploy:{PW} https://ci.example/api", PW, "deploy"),
    (f'curl -s -H "X-Api-Key: {PW}" https://api.example/v1', PW, "https://api.example/v1"),
    (f"curl --user deploy:{PW} https://ci.example", PW, "deploy"),
    # 5. user:password@host:port without a scheme
    (f"jdbc user:{PW}@" + "10." + "0.0.1:3306/db", PW, "user:"),
    (f"dsn app:{PW}@db.internal.example:5432/shop", PW, "db.internal.example:5432"),
    (f"mysql app:{PW}@tcp(db:3306)/shop", PW, "tcp(db:3306)"),
    (f"dsn app:{PW}@203.0.113.9", PW, "203.0.113.9"),
    # 6. prose, Russian and English
    (f"пароль: {PW}", PW, "пароль"),
    (f"пароль - {PW}", PW, "пароль"),
    (f"Пароль: {PW}.", PW, "Пароль"),
    (f"логин/пароль: admin / {PW}", PW, "admin"),
    (f"Логин / пароль - root / {PW}", PW, "root"),
    (f"the password is {PW} for now", PW, "for now"),
    (f"pass: {PW}", PW, "pass"),
    (f"токен: {PW}", PW, "токен"),
    (f"ключ API: {PW}", PW, "ключ API"),
    (f"API ключ - {PW}", PW, "API ключ"),
]

UNCHANGED = [
    "the password is stored in the vault",
    "пароль хранится в 1Password",
    "token bucket",
    "pass the argument",
    "docker run -p 8080:80 nginx",
    "ssh -p 2222 host.example",
    "mkdir -p dir/sub",
    "git log -p",
    "mysql -p shop",
    "redis-cli -p 6379 ping",
    "password_hash",
    "password: ********",
    "password=<your password>",
    "password=<redacted>",
    "${DB_PASSWORD}",
    'os.environ["DB_PASSWORD"]',
    "password = get_password()",
    "password: ${{ secrets.DB }}",
    "DB_PASSWORD=$DB_PASSWORD",
    "token_count=512",
    "max_tokens=2048",
    "max_token=1024",
    "token: 512",
    "api_key=None",
    "api_key = os.getenv('API_KEY')",
    "secret_redaction.py",
    "see src/secret_redaction.py: line 12",
    "secretary: Anna",
    "пароль - обязательное поле",
    "ключ - значение",
    "token: validation",
    "run --password flag instead",
    "the --token option is required",
    "see https://example.com:8080/docs/me@host",
    "ratio 3:4@noon",
    "curl -u deploy https://ci.example",
]


@pytest.mark.parametrize("text, gone, kept", LEAKS)
def test_credential_forms_are_redacted_and_context_kept(text, gone, kept):
    cleaned, changed = redact_secrets(text)
    assert changed
    assert gone not in cleaned
    assert kept in cleaned
    assert REDACTED in cleaned


@pytest.mark.parametrize("text, gone, kept", LEAKS)
def test_redaction_is_idempotent(text, gone, kept):
    once, _ = redact_secrets(text)
    assert redact_secrets(once) == (once, False)


@pytest.mark.parametrize("text", UNCHANGED)
def test_code_and_prose_that_look_like_credentials_survive(text):
    assert redact_secrets(text) == (text, False)


def test_url_with_empty_user_keeps_its_host():
    assert redact_secrets(f"redis://:{PW}@cache:6379")[0] == f"redis://{REDACTED}@cache:6379"


def test_quoted_json_value_stays_valid_json():
    cleaned, _ = redact_secrets(f'{{"password": "{PW}"}}')
    assert json.loads(cleaned) == {"password": REDACTED}


MAX_ADVERSARIAL_SECONDS = 3.0


def test_adversarial_input_is_processed_in_linear_time():
    import time

    unit = 'a=a:"a@a@a@://a:a-_ password =: token pass -p mysql curl -u a:a '
    cases = [
        "=" * 200_000, ":" * 200_000, '"' * 200_000, "'" * 200_000, "a@" * 100_000,
        "a:" * 100_000, "a://" * 50_000, "a_" * 100_000, "password" * 25_000, "token=" * 40_000,
        "password" + " " * 200_000, "-p " * 70_000, "mysql " * 30_000, "curl -u " * 25_000,
        "a.a." * 50_000, unit * 3_000,
    ]
    for text in cases:
        started = time.perf_counter()
        redact_secrets(text)
        # Linear code needs about 0.3 s here; a quadratic pattern needs minutes.
        assert time.perf_counter() - started < MAX_ADVERSARIAL_SECONDS, text[:20]
