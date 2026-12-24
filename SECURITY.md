# Security Policy

## Supported versions

| Version | Supported |
|---------|-----------|
| 14.x    | yes       |
| < 14.0  | no        |

Only the latest 14.x release receives security fixes. Upgrade to it before
reporting a problem you found on an older release.

## Published advisories

| Advisory | Affected | Fixed in |
|----------|----------|----------|
| [GHSA-f2j3-chh4-47jw](https://github.com/vbcherepanov/total-agent-memory/security/advisories/GHSA-f2j3-chh4-47jw): the documented `docker run` command published the unauthenticated dashboard on every host interface | < 14.10.0 | 14.10.0 |

## Network exposure

The dashboard (`:37737`) and the MCP HTTP transport (`:3737`) are meant for
the machine they run on. Since 14.10.0 both require a bearer token whenever
they listen beyond loopback, and the documented Docker port mappings publish
on `127.0.0.1` only. Keep it that way: `docker run -p 37737:37737` without
an address publishes the port on every interface, and Docker's own iptables
rules bypass host firewalls such as ufw. For access from another machine,
put a reverse proxy (for example nginx) in front with TLS and its own
authentication, and keep the token from `<memory dir>/state/http-token`.

## Reporting a vulnerability

Report privately through GitHub, not through a public issue:

**[Report a vulnerability](https://github.com/vbcherepanov/total-agent-memory/security/advisories/new)**

Expect an acknowledgement within 72 hours and an assessment within 7 days.
If a fix is warranted, it ships in the next patch release across all six
distribution channels (PyPI, npm, ghcr, Homebrew, the Claude Code plugin,
and the install script), and the advisory is published once the release is
out.

## Threat model

This server is local-first, and that shapes what counts as a vulnerability.

**In scope**

- Reading or writing memory records outside the caller's own store.
- Path traversal or arbitrary file read through `ingest_codebase`,
  `memory_export`, or any tool that accepts a filesystem path.
- SQL injection into the SQLite store or the FTS5 index.
- Prompt injection through stored memory content that causes a tool to
  execute an action the caller did not request.
- Leaking secrets into memory records, logs, or the enrichment queue —
  the privacy filter in the save hot path is a security control.
- Remote code execution in any transport, including the stateless
  `2026-07-28` HTTP revision.
- Vulnerabilities in the published Docker image or install scripts.

**Out of scope**

- Anything that requires an attacker to already have write access to the
  machine. The database at `~/.claude-memory/memory.db` is a local file
  protected by filesystem permissions and nothing else.
- Denial of service from a caller flooding your own local server.
- Third-party LLM or embedding providers you opt into. API keys live in
  your environment; the default `MEMORY_MODE=fast` hot path makes zero
  network calls.

## Data handling

No telemetry, no analytics, no phone-home. Memory stays in SQLite on the
machine that wrote it. Optional providers (OpenAI, Anthropic, Ollama) are
contacted only when you configure them, and never from the default hot
path.

### What the hooks keep of a tool call

By default the hooks never store the content of a sensitive file. When a tool
call names `.env`, `.env.*` (except `.env.example`), `*.pem`, `*.key`,
`id_rsa*`, `credentials.json` and similar files, as a path argument or in a
shell command (`cat .env`), the observation queue and the action log keep the
tool name and the path only; the output, the new text and the command line are
replaced by a fixed marker. Everything else that is kept is secret-redacted
first. TAM's own memory tools are not captured again as observations. Tool
allow and deny lists, extra path globs and the output size cap are set with the
`TAM_CAPTURE_*` variables (see [docs/configuration.md](docs/configuration.md)).
Shell globs are checked too: a word such as `.env*`, `.en?` or `id_*` is
treated as sensitive when it could expand to a denied name (the check errs on
the side of withholding), and anything inside `.ssh`, `.aws`, `.gnupg`,
`.azure`, `.config/gcloud` or the files `.kube/config` and
`.docker/config.json` is sensitive whatever its name. `.env.example`,
`.env.sample` and `.env.template` stay capturable, as in the resource index.
Limit: content reached through a command that does not name the file or its
directory (for example `grep -r KEY .`, or `cat *` run inside a sensitive
directory) cannot be recognised; such output still goes through secret
redaction, and a tool can be denied outright with `TAM_CAPTURE_DENY`.
