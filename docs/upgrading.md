# Updating and upgrading

Release-by-release changes are in the [CHANGELOG](../CHANGELOG.md), with a summary of each recent version in [what is new](whats-new.md).
Upgrading from 14.x to 15: read [UPGRADE_15.md](UPGRADE_15.md) first. It lists the schema migrations that run on first start and how to back up before you upgrade.

- [Update a package install](#update-a-package-install)
- [Update a source checkout](#update-a-source-checkout)
- [Checking for and installing updates](#checking-for-and-installing-updates)
- [Docker](#docker)
- [After any update](#after-any-update)
- [Older versions](#older-versions)

## Update a package install

Use the channel you installed from:

| Channel | Update |
|---|---|
| pip | `pip install --upgrade total-agent-memory` |
| pipx | `pipx upgrade total-agent-memory` |
| uvx | `uvx --refresh total-agent-memory` fetches the newest release |
| npx | Run the same `npx -y total-agent-memory connect <client>` command again |
| Homebrew | `brew update && brew upgrade vbcherepanov/tap/total-memory` |
| Claude Code plugin | The plugin starts the server the plugin repository pins; update the plugin ([installation](installation.md#claude-code-and-codex-plugins)). |

An existing install stays a single-user install after an upgrade and never shows the
setup wizard ([SETUP_WIZARD.md](SETUP_WIZARD.md#upgrading-an-existing-install)).
A data directory from 11.x or earlier (`~/.claude-memory/`) is moved to `~/.tam/` on
first run, and a symlink is left behind.

## Update a source checkout

```bash
cd ~/total-agent-memory   # legacy clones: ~/claude-memory-server
./update.sh
```

`./update.sh` runs these stages and stops with the previous source restored if the test
gate fails:

1. Pre-flight: disk check and a database snapshot (the last 7 are kept).
2. Source: `git pull`, or a SHA-256-verified tarball when `UPDATE_URL` is set.
3. Dependencies, only if a `requirements*.txt` hash changed.
4. The full pytest suite.
5. Schema migrations.
6. Reload of the LaunchAgents and the dashboard.
7. A reminder to reconnect the MCP server (in Claude Code: `/mcp`, `memory`, Reconnect).

`./update.sh --check` reports without changing anything; `--skip-tests` skips the test
gate and is not recommended.

The manual equivalent:

```bash
cd ~/total-agent-memory   # legacy clones: ~/claude-memory-server
git pull
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python src/tools/version_status.py
.venv/bin/python -m pytest tests/
```

## Checking for and installing updates

`tam update --check` prints the installed version, the latest release and the exact upgrade command for the way
you installed. `tam update` (add `--yes` to skip the question, `--json` for scripts) installs it where that is safe
from inside the process:

| Install | What `tam update` does |
|---|---|
| Git checkout | Refuses while the working tree has uncommitted changes, otherwise runs `./update.sh --to-tag v<version>`, which fast-forwards to that release tag (never the branch head; it refuses a missing or diverged tag) and takes its own database snapshot. |
| pip or uv in a virtual environment (including `~/.tam/.venv`) | Takes a database snapshot (`backups/pre-update-<time>.db`, the last 7 kept), then runs `pip install --upgrade total-agent-memory==<version>` (`uv pip install --upgrade` for uv environments). |
| Homebrew, pipx, uv tool, uvx, npx, editable, system Python | Prints the one-line command; it does not run it. |
| Docker | No self-update: pull the newer image tag. |

Updates install the specific released version that was shown to you, never "whatever is newest": the
version string from the network is validated before it reaches a command line, unattended runs re-read the latest
release first (a newer major is never installed automatically), and afterwards the installed version must equal the
target, otherwise the update is recorded as failed together with the database snapshot to restore from. Plain
`./update.sh` for a human still follows the branch head; `./update.sh --to-tag vX.Y.Z` pins a release.

It never downgrades, and afterwards it prints what must be restarted: MCP clients keep running the old code
until they reconnect, `tam daemon restart` for the shared daemon, and a reload command for the dashboard on your
platform.

**What is checked and what leaves your machine.** The weekly scheduled job (`src/tools/check_updates.py`) and
`tam update` make one anonymous HTTPS GET to the GitHub releases API of `UPDATE_GH_REPO`, falling back to PyPI. The
request carries the User-Agent `total-agent-memory-update-check` and nothing else: no version, no identifier, no
path. The answer is cached in `<memory dir>/update-cache.json` for a day. Set `TAM_UPDATE_CHECK=0` to switch the
scheduled check off completely. The last result is written to `<memory dir>/update-status.json` and to
`<memory dir>/logs/update.log`; `tam doctor` reads it.

**Automatic updates (off by default).** With `TAM_AUTO_UPDATE=1` the scheduled check installs a newer release by
the same code path as `tam update --yes`, with these limits:

- Only patch and minor releases (15.1.0 to 15.1.1 or 15.2.0). A new major version is announced and never installed.
- Never while the store is being written: if `memory.db` or its WAL changed in the last two minutes the run is
  deferred to the next schedule. An idle MCP client does not block it, and keeps the old code until it reconnects.
- One update at a time (`<memory dir>/update.lock`), never while a git checkout has uncommitted changes, and only
  for the install types in the table above that `tam update` runs itself.
- Every outcome (updated, failed, deferred, refused) is logged and recorded in `update-status.json`.

Before relying on it, run `tam doctor`: it reports an install whose daemon, hooks or MCP registration still point at
old code, and `tam doctor --check-updates` adds the latest-release comparison. `tam queue status` shows the
background queues and `tam queue retry` moves failed rows back to pending.

## Docker

Pull or start the newer image tag and keep the same data volume:

```bash
docker run -p 127.0.0.1:3737:3737 -p 127.0.0.1:37737:37737 -v ~/.tam:/data ghcr.io/vbcherepanov/total-agent-memory:15.1.0
```

The Compose installation is described in [installation](installation.md#docker).

## Substring search index

Migration 061 creates `knowledge_trigram`, the index behind the `substring` recall tier, empty: it takes
milliseconds on a store of any size and the server starts at once. The records that already exist are indexed
in the background by the MCP server (not by short-lived CLI commands), 200 records per short transaction with
a 50 ms pause, so hooks and the daemon keep writing. Progress is stored in `knowledge_trigram_state`: a restart
resumes where it stopped, and only one process runs the backfill at a time. Measured: 164 MB of text is about
30 seconds of work and the database grows about 3.4 times that text size, so keep that much free disk. Until it
finishes the tier is on but incomplete; `memory_stats` shows
`substring_search: {"enabled": true, "indexed": n, "total": m, "complete": false}`, and the dashboard search,
`file_context` and the `lookup` CLI keep using the plain LIKE scan, so their results never depend on the
backfill. New records are indexed at once. If the index cannot be created or filled (full disk, SQLite older
than 3.34 without the trigram tokenizer) the failure is logged once, shown in `memory_stats` under
`substring_search.reason`, the triggers are removed so saves still work, and the next start retries.
`memory_rebuild_fts` rebuilds the index synchronously. On PostgreSQL the tier needs the `pg_trgm` extension;
workspace migration 0024 only installs it (it does not build anything, so it holds no lock), and the server then
builds the three GIN indexes with `CREATE INDEX CONCURRENTLY` in the background, which does not block writes
(the runner applies a migration in one transaction, where a plain `CREATE INDEX` would block every writer of
`knowledge` for the whole build). Until they are valid the tier is off and `memory_stats` says so. Where the
extension cannot be created the tier stays off and the reason is reported the same way.
`MEMORY_SUBSTRING_SEARCH=off` switches the tier off but keeps the index.

Migration 062 (PostgreSQL 0025) recreates the vector-revision trigger of `knowledge` so that an in-place
change of `tags` invalidates the cached semantic candidate pool.

Recall results of `detail="full"` and `"summary"` gained a `source` field.

## After any update

Restart the MCP server so the new code and migrations load. Check the version with
`tam --version` and the tool count in the client (`/mcp` in Claude Code; 79 tools with the
default `TAM_TOOL_PROFILE=full`). `update.sh` also refreshes the hook scripts it installed.

## Older versions

The upgrade guides for v7 to v8 and v8 to v9 predate the PyPI distribution and are kept in
[archive/upgrading-v7-v9.md](archive/upgrading-v7-v9.md).
