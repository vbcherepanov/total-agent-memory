# Importing history and moving the store

## `tam import`: chat exports, agent sessions, mem0, Markdown notes and record files

```bash
tam import chatgpt  ~/Downloads/chatgpt-export/conversations.json --project personal
tam import claude   ~/Downloads/claude-export/conversations.json  --project personal --include-assistant
tam import mem0     mem0-memories.json                            --project assistant
tam import markdown ~/Notes                                       --project notes --dry-run
tam import claude-code ~/.claude/projects/my-app                  --dry-run --json
tam import codex    ~/.codex/sessions                             --include-assistant
tam import jsonl    team-decisions.jsonl
```

| Kind | Input | One record per |
|---|---|---|
| `chatgpt` | `conversations.json` from ChatGPT → Settings → Data controls → Export | message on the visible branch of each conversation (edited-away branches are skipped) |
| `claude` | `conversations.json` from claude.ai → Settings → Privacy → Export data | message in `chat_messages` |
| `mem0` | JSON of `Memory.get_all()` / `MemoryClient.get_all()`: `{"results": [...]}` (or `"memories"`), or a bare list | memory (`memory` field) |
| `markdown` | a directory (or one `.md` file) | note, or heading section (`#`–`###`) when the note body is over 4,000 characters |
| `claude-code` | a Claude Code session file (`<session>.jsonl`) or a directory tree of them, such as `~/.claude/projects/<project>` | message you typed |
| `codex` | a Codex CLI rollout file or a directory tree (`~/.codex/sessions`, files named `rollout-*.jsonl`) | message you typed |
| `json`, `jsonl`, `csv` | a JSON array (or `{"records": [...]}`), JSON lines, or a CSV file with a header row | record |

Options:

- `--project P`: project to store into. Without it, session transcripts use the folder the session ran in (the last component of its working directory) and record files use their `project` field; anything without one goes to `general`. Given explicitly, it overrides all of those.
- `--dry-run`: parse and count without writing anything. It still reads the import ledger, so it reports what an import would skip, and prints a `preview_id`.
- `--expect-preview ID`: on the real run, refuse to import (exit code 3, nothing written, the store is not even opened) unless the records to store hash to `ID`. The id covers the project, type, tags, original time and the redacted text of every record that passes the filters, in order, so it changes when the source file changes, when `--project` or `--include-assistant` change, and not when only a credential's value changes. Typical use: `tam import claude-code DIR --dry-run --json`, read the `preview_id`, then `tam import claude-code DIR --expect-preview <id>`. With `--expect-preview` the whole record set is read into memory first.
- `--json`: print the summary as one compact line.
- `--include-assistant`: chat exports and agent sessions import user turns only by default. This flag adds the assistant's text. System, tool and hidden messages are never imported.
- `--memory-dir D`: store location (default `TAM_MEMORY_DIR` or `~/.tam`).
- `--quiet`: no progress lines on stderr.

The summary is printed as JSON on stdout: `units_seen`, `imported`, `deduplicated` (an equal record was already stored), `already_imported` (found in the import ledger), `skipped_role`, `skipped_empty`, `skipped_short` (turns under 12 characters, such as "ok" or "thanks"), `skipped_files`, `redacted`, `split_parts`, the time range found, `preview_id`, and for record files `bad_rows`, `ignored_columns` and `ignored_values`. `warnings` holds the first 50 messages.

How records are stored:

- **The normal save path.** Every unit goes through `save_knowledge`: `<private>` stripping, credential redaction, duplicate detection, embedding and graph linking. It is saved as a `fact` tagged `imported`, `import-<kind>` and the source tags: `chatgpt` / `claude-ai` with `role-user` / `role-assistant`, mem0 `categories`, Markdown frontmatter `tags`. The context line names the conversation or note. The LLM quality gate is skipped, because one LLM verdict per turn would make a bulk import slow and, with a paid provider, costly.
- **Original timestamps.** `created_at` and `last_confirmed` are set to the message time, the mem0 `created_at`, or for Markdown the frontmatter `created` / `date` / `created_at` with the file modification time as fallback. Timelines, reports and date-filtered recall see the history at the time it happened. An imported duplicate of a record you already have never back-dates that record.
- **Idempotent.** The `import_ledger` table (migration 042) keeps a SHA-256 of kind, project, exact text and original time for every stored unit. Running the same import again skips them. An edited note is new text, so it is stored again and the old version stays.
- **Large inputs.** Exports are parsed as a stream, one conversation at a time, so a multi-gigabyte `conversations.json` is not loaded whole. Messages over 6,000 characters are split on paragraph boundaries into `(part N/M)` records. Markdown files over 5 MB, hidden directories (`.obsidian`, `.git`, `.trash`) and symlinks are skipped.
- **Strict format checks.** Feeding a claude.ai file to the `chatgpt` importer, or a mem0 file without `memory` fields, stops with a message saying what was expected (exit code 2). Platform exports built from a custom `create_memory_export` schema have a user-defined shape: convert them to the `get_all()` list first.

### Agent sessions

`claude-code` and `codex` import only what a person typed. They skip tool calls and tool results, reasoning, system and developer messages, text the client injects into a message (system reminders, slash-command wrappers, IDE and environment blocks, AGENTS.md text), interrupt markers, compact summaries and sub-agent (sidechain) traffic. With `--include-assistant` the assistant's text blocks are added, still without tool calls. Everything goes through credential redaction like any other import, and re-running an import is a no-op through the ledger.

Claude Code removes old session files after its configured retention period, so importing is time-limited: run it before the files are gone. Fields read: for Claude Code `type`, `isMeta`, `isSidechain`, `isCompactSummary`, `timestamp`, `cwd`, `uuid`, `sessionId` and `message`; for Codex `session_meta` (`payload.id`, `payload.cwd`) and `response_item` messages (`payload.role`, `payload.content`), plus the older bare `message` lines.

### Record files

`json`, `jsonl` and `csv` read one record per element, line or row. Columns: `content` (required), `type` (`decision`, `fact` by default, `solution`, `lesson`, `convention`, `incident`), `project`, `tags` (a list, or a comma or semicolon separated string) and `created_at` (ISO-8601 or epoch). Other columns are ignored and counted. A bad record (not an object, no `content`, unknown type, unparseable `created_at`, invalid JSON) is listed in `warnings` with its line number (record number in a JSON array) and skipped; the import goes on. A CSV file without a `content` column is refused.

`scripts/cm-import` is the old author-specific importer. It reads fixed paths and writes the database directly. Use `tam import markdown` instead.

## `tam export --encrypted` / `tam import-bundle`: move the store between machines

```bash
export TAM_BUNDLE_PASSPHRASE='a long passphrase'        # or --key-file, or the interactive prompt
tam export --encrypted ~/memory-2026-10.tambundle            # the whole store
tam export --encrypted ~/billing.tambundle --project billing # one project's active records

# on the other machine
tam import-bundle ~/memory-2026-10.tambundle --mode replace  # restore (stop TAM servers first)
tam import-bundle ~/billing.tambundle                        # merge (default)
```

**Export** snapshots `memory.db` with SQLite's online backup API, so data still in the WAL is included and a running server is not interrupted. The embeddings table, which is TAM's vector store, travels inside the snapshot. The Chroma directory is a derived mirror whose files cannot be copied consistently, so it is not bundled and is rebuilt on import. `--project` exports that project's active records as JSON lines instead, and such a bundle can only be merged. The bundle file is written atomically with mode 0600 and is not overwritten without `--force`.

**Format.** A gzip'd tar of `manifest.json` (SHA-256 and size of every member, kind, schema and TAM version) plus `memory.db` or `knowledge.jsonl`. It is sealed with AES-256-GCM in 1 MiB authenticated chunks, and the key comes from the passphrase through scrypt (n=2^17, r=8, p=1, random salt). The versioned header is bound to every chunk as associated data, and the last chunk is marked, so a changed header, a flipped byte, reordered chunks or a truncated file are all detected. Export requires a passphrase of at least 12 characters. Passphrase sources, in order: `--key-file` (a warning is printed if other users can read it), the variable named by `--passphrase-env` (default `TAM_BUNDLE_PASSPHRASE`), then an interactive prompt.

**Import** decrypts into a private staging directory under `backups/` and checks the bundle before the live store is touched:

- every tar member must be one of `manifest.json`, `memory.db`, `knowledge.jsonl` and a regular file. Paths with directories or `..`, absolute paths, symlinks, hard links, devices and duplicates are refused. Members are copied out by name, never extracted by `tarfile`, and nothing is unpickled;
- sizes and SHA-256 must match the manifest;
- the database must pass `PRAGMA integrity_check`, contain TAM's tables, and not come from a newer schema than this TAM ships.

Then, by mode:

- `--mode merge` (default): every active record goes through the normal save path with its type, tags, context and original `created_at`. Duplicates are detected and the import ledger makes repeated merges no-ops.
- `--mode replace`: the current store is first copied to `backups/pre-import-<time>.db`, and the old Chroma directory is moved to `backups/pre-import-<time>-chroma`. Then the snapshot is restored through the backup API, which is safe with WAL, and the vector revision is bumped. Newer migrations are applied on open. Vectors made by a different embedding model than the one configured here are dropped and re-embedded through the `memory_rebuild_embeddings` path. The Chroma mirror is refilled from the embeddings table when Chroma is in use. To undo, restore the safety backup the same way.

Wrong passphrase, tampering, a malformed archive or a failed check exits with code 2 and leaves the live store unchanged. The plain `memory_export` MCP tool is unchanged and still writes unencrypted JSON to `backups/`.
