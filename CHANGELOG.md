# Changelog

All notable changes to total-agent-memory are documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and versions use [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [15.1.0] - 2026-12-23

A release that removes noise a store collects over months of use, makes background extraction survive long records, and adds the commands that tell a user what an install is doing. Several defaults change; each is listed under Changed with the setting that restores the old behaviour.

### Added

- **`tam doctor`.** Checks the memory directory, the SQLite file and its migrations, the shared daemon, hook paths, client registrations, token file modes, the model cache, the background queues and the scheduled jobs, and prints the command that fixes each problem. `--fix` applies only the safe fixes (file modes, a missing memory directory), `--json` prints the report as JSON, `--scan-secrets` and `--check-updates` are opt-in because one reads the whole store and the other contacts the network.
- **`tam queue status|retry`.** Shows pending, done, failed and stuck rows of the background queues and moves failed rows back to pending. The dashboard queue panel has the same action as a "Retry failed" button and splits the failed count into re-runs (the record already has an extraction) and records without data.
- **`tam update`.** `--check` compares the installed version with the latest release and prints the upgrade command for this install method (git checkout, pip or uv environment, Homebrew, pipx, Docker). Without `--check` it upgrades a git checkout or a pip/uv environment after taking a database snapshot, to exactly the announced release (`==X.Y.Z`, or the release tag for a git checkout), and reports a failure when the installed version differs afterwards. The weekly check now works for every install method, not only git checkouts. Automatic updates are opt-in: with `TAM_AUTO_UPDATE=1` the scheduled check installs patch and minor releases; a new major version is only announced. `TAM_UPDATE_CHECK=0` turns the scheduled check off. The check is one anonymous HTTPS request.
- **`tam uninstall`.** Prints, and with confirmation carries out, a plan: scheduled jobs, client MCP entries, hooks and the runtime directory. Hook scripts are removed only when they are identical to the ones TAM ships; a script you changed is kept and listed, and a `.bak` of your original is put back. The memory directory is kept unless `--delete-data` is given and confirmed by typing `DELETE`; `--dry-run` and `--json` only show the plan.
- **`tam setup --dry-run`, and backups of client configuration files.** A dry run lists the entry that would be written to each client file and writes nothing. A real run copies the previous file to `<name>.tam-backup-<UTC time>` with the same permissions, re-reads the file after writing, and restores the copy if another entry changed, unless another program has written the file in the meantime. A symlinked configuration file stays a symlink. A configuration file that cannot be parsed is not overwritten.
- **Search by part of a word.** A second full-text index (FTS5 `trigram`; `pg_trgm` on PostgreSQL) lets `memory_recall` find part of an identifier, a path fragment, an error code or a word stem: `set_wired` finds `set_wired_limit`. The tier runs when the query looks like an identifier or path, or when the word tiers returned fewer results than asked for; `MEMORY_SUBSTRING_SEARCH=off` disables it. On a synthetic store of 130,000 records the right record was in the first five for 40 of 40 such queries, against 9 of 40 before. The index adds about 2.3 times the size of the stored text and is built in the background after the upgrade, in small batches that do not block other writers or delay the start; `memory_stats.substring_search` shows the progress. Until it is complete the tier returns what is indexed so far. `lookup-memory`, the dashboard search box and `file_context` use the same index in place of a scan once it is complete. A broken or missing index never blocks a save.
- **Recall results say where a record came from.** Entries in `full` and `summary` detail carry `source` (`explicit`, `auto`, `import` and so on).
- **Capture filters for hooks.** `TAM_CAPTURE_DENY` and `TAM_CAPTURE_ALLOW` select tools by name, `TAM_CAPTURE_DENY_PATHS` adds path patterns, `TAM_CAPTURE_OUTPUT_MAX` caps the stored output.
- **Importers for agent transcripts and plain files.** `tam import claude-code`, `tam import codex`, and `tam import json|jsonl|csv`. Transcript imports take only typed user messages unless `--include-assistant` is given; tool results and injected context are never imported. `--dry-run --json` prints a `preview_id`, and `--expect-preview <id>` refuses to import when the record set has changed since the preview.
- **`INSTALL_FOR_AGENTS.md`**: a runbook a coding agent can follow to install TAM, previewing each change first.
- `MEMORY_QUEUE_CONCURRENCY` (default 1): number of language-model requests kept in flight while the extraction and enrichment queues drain. Database writes stay on one thread.
- A "Support the project" section in the README, a Funding link in the package metadata, and PayPal next to GitHub Sponsors in the repository's Sponsor button.

### Changed

- **Automatic summaries are no longer returned by `memory_recall` or offered as prompt hints.** Records tagged `turn-autosave`, `session-autosave` and `context-recovery` are excluded by default; session notes written by `session_end` are not. Pass `include_auto=true` to `memory_recall`, search by tag, or set `MEMORY_RECALL_EXCLUDED_TAGS` to get them back.
- **`additional_solutions` is off by default.** It ordered records by confidence and use count, not by relevance, and returned records of unrelated projects. `MEMORY_RECALL_ADDITIONAL_SOLUTIONS=true` restores it, now limited to the query's project.
- **Inferred "transitive" facts are no longer written as memory records.** On a ten-month-old store they were 62 % of the active records and 17 of 19,322 had ever been returned by a search. `MEMORY_TRANSITIVE_FACTS=true` restores the phase. Existing records are not touched.
- **The digest reports contradictions and no longer resolves them.** The check is a text heuristic without a model, and it retired the older record of every pair it found. `MEMORY_DIGEST_RESOLVE_CONTRADICTIONS=true` restores the old behaviour.
- **Hooks do not store the content of sensitive files.** For `.env`, `*.pem`, `*.key`, `id_rsa*`, `credentials.json`, `.netrc` and similar files, and for anything under `.ssh`, `.aws`, `.gnupg`, `.azure`, `.config/gcloud`, `.kube/config` and `.docker/config.json`, an observation keeps the tool name and the path and drops the content. Before, the content was stored after secret redaction, so values that did not look like credentials stayed on disk. A shell glob that could match such a name (`cat .env*`) is treated the same way. TAM's own memory tools are no longer captured as observations. `TAM_CAPTURE_DENY_PATHS_DEFAULTS=0` restores the old behaviour.
- **Orphan backfill starts at three mentions**, in the tool and in the launchd, systemd, Windows and Docker schedules (it was one). Unknown command-line flags are now an error.
- Installers set `MEMORY_TRIPLE_MAX_PREDICT=1024` (it was 512, too small for an answer in the extraction schema).
- In `lookup-memory`, the dashboard search box and `file_context`, `%` and `_` in a search term are literal characters.
- A prompt hint from the cold path needs three matching words (`TAM_HOOK_RECALL_MIN_TERMS`), or all of them when the prompt has fewer.

### Fixed

- **The orphan-backfill job re-queued the same records forever.** It took the 500 most-mentioned graph nodes without edges and queued their records for extraction again, including records that had already been processed, up to four times a day. On one store this was 6,863 queue entries in two weeks while the number of such nodes went up. The tool now remembers which record it queued, for which content and which model (`orphan_backfill_attempts`, migration 060), skips those, does not count nodes with nothing left to try against its limit, and stops at `MEMORY_ORPHAN_BACKFILL_DAILY_CAP` entries a day (default 500). A second run in a row queues nothing. The guard is in the tool, so installs that keep their old schedule are covered.
- **Triple extraction failed on long records.** The model was asked for JSON in plain text and the answer was cut off at the token limit, so it could not be parsed; text after the first 6,000 characters was never read. Extraction now asks for the answer by JSON schema on every provider, splits a long record into parts and merges the results, and retries a cut-off answer on two halves, with at most `MEMORY_TRIPLE_MAX_CALLS` model calls per record (default 24). A failure records whether the answer was cut off and its last characters, with secrets redacted.
- **A failed extraction is no longer recorded as done.** An unreachable model parks the queue row for a later attempt without using one up; an answer that cannot be parsed counts as a failed attempt. Before, both stored an empty result.
- **Retired "transitive" records were created again on the next pass**, because the check for an existing record looked only at active ones: one store had 117,272 rows for 31,980 distinct facts. The check now covers every status, and a fact needs both ends linked to the project.
- **Excluded tags could shorten a search result.** The filter ran after the candidate list was cut, so excluded records took places and the answer came back with fewer records than asked for. The exclusion is now part of the candidate queries, and rows added later by graph expansion and the relation router are filtered too.
- **Prompt hints from the cold path offered automatic summaries and inferred facts, and one common word was enough for a hint.** The cold path now applies the same tag exclusion as recall, skips `auto` and `transitive` records, and matches Russian word forms by stem as recall does.
- **Secret redaction missed common forms.** Now covered: `redis://:password@host`, names such as `OPENAI_API_KEY=`, `GH_TOKEN=`, `DB_PASS=` and `PGPASSWORD=`, `"password": "..."` inside text, quoted values with spaces, `mysql -p...`, `sshpass -p`, `--password`, `curl -u user:password`, `user:password@host:port` without a scheme, and "password is ..." / «пароль: ...» in prose when the value looks like a credential. The previous code missed 45 of 48 such cases and altered 8 ordinary sentences; this version alters none of them. The key name stays readable (`token=[REDACTED]`). An e-mail pattern that took tens of seconds on a 200 KB crafted string is fixed.
- **Semantic search did not see a tag change until the next restart or write of another kind.** The store revision now changes when a record's tags change (migration 062).
- **The HTTP transport's Host check follows MCP SDK 2.4.** The guard used with SDK releases that have no check of their own accepted `localhost:` with an empty or non-numeric port and compared case-sensitively. It now requires a numeric port and ignores case, as the SDK does.

- Fetched web pages are turned into text with the HTML parser instead of regular expressions, so a script or style block written as `<SCRIPT>` or `</script >` no longer leaks into a summary.
- The dashboard resolves a static file path and checks it against the asset folder as one normalised string; a folder setting is checked for an absolute path without touching the file system.

### Removed

- The manuscript in `paper/` and the workflow that built its PDF. The architecture figure moved to `docs/assets/`. The Zenodo preprint stays the citable description of the software.

### Documentation

- `docs/configuration.md` describes every setting above; `docs/upgrading.md` has a section on checking for and installing updates and on the index built at first start; `docs/installation.md` describes `tam uninstall`; `docs/importing.md` the new import kinds; `SECURITY.md` what hooks capture.
- `tam redact-existing`: a count of zero means that no known pattern matched, not that the store is clean, and the backup made before redaction still holds the original values.

### Upgrade notes

- Migrations 060 to 062 (PostgreSQL 0023 to 0025) run at the first start and are fast on a store of any size. On PostgreSQL the server then builds three `pg_trgm` indexes in the background.
- Scheduled jobs installed by an earlier version keep `--min-mentions=1` until the installer is run again; the new guard in the tool covers them either way.

## [15.0.3] - 2026-12-14

### Fixed

- **`ingest_codebase` indexed code as plain text on a fresh install, and said nothing** (#70, by alex09x). `tree-sitter-language-pack` 2.0 removed `get_parser`, and the dependency had no upper bound, so a new install got 2.x. The ingester then stored every source file as text without symbols and reported the file as indexed; the test run in the README stopped at collection. The dependency is now `tree-sitter-language-pack>=1.25,<2` in `pyproject.toml` and `requirements.txt`. An install that already has 2.x recovers with `pip install "tree-sitter-language-pack<2"` or by upgrading to 15.0.3; run `ingest_codebase` again and the files that were indexed as text are parsed.
- **`ingest_codebase` warns when files were indexed as plain text.** With `action=index` or `action=preview`, the result has a `warnings` list when the parser was unavailable. It gives the number of affected files in the whole run, not only in the listed sample, the reason, and the supported version range. The key is absent when every file was parsed.
- The log line for an unavailable parser now tells a missing `tree-sitter-language-pack` from an installed version without `get_parser`, and names the installed version and the supported range.
- **`memory_recall` with `as_of` no longer fails with `TypeError: 'NoneType' object is not subscriptable`.** A search at a past date reads the data revision a second time after the semantic stage. When a usage-statistics flush held the connection at that moment the revision was unknown, and storing it for the result cache raised. Such a search now returns its result and is not cached.
- CI also runs every Monday, so a release of an unpinned dependency that breaks the tests is found within a week and not by the next user.

### Added

- `benchmarks/locomo_rerank_modes.py --relative-date-anchor ISO` pins the date that relative phrases in questions ("a few years ago") count back from. One LoCoMo question of 1,986 has such a phrase whose date window moves across the conversation dates, so its top ten were ordered differently on 17 and 28 November 2026; no metric changed. With the option a run gives the same rankings on any day.
- LoCoMo retrieval runs for 15.0.2 in `benchmarks/results/rerank-modes`: R@5 0.745 with the default setting and 0.609 with the cross-encoder off, the same as 15.0.0, and identical rankings in two runs.
- `CODE_OF_CONDUCT.md` (Contributor Covenant 2.1), and a "Getting help and reporting problems" section in `CONTRIBUTING.md`.

### Changed

- **The documentation is ordered by reader.** `docs/README.md` is the index: what to read first, everyday use, team server, benchmarks, internals. The README's documentation section lists five pages in reading order. `docs/installation.md`, `docs/tools.md` and `docs/upgrading.md` are rewritten and a third to a half shorter; `docs/configuration.md` is grouped by topic and starts with the settings most people change.
- **`docs/benchmarks.md` starts with the current release.** It reports LoCoMo by cross-encoder setting and by category for 15.0.2, the two known conditions under which two runs can rank differently, and measured write and search cost. The 13.0.0 tables stay under their own heading. The LoCoMo category names in the old tables were wrong for three categories (282 questions are multi-hop, 92 open-domain, 841 single-hop) and are corrected.
- The README's benchmark section has one table of current-release numbers and the commands that reproduce it. The paragraph that compared an outside measurement with ours is removed.
- `docs/TEAM_SERVER_V14.md` and `docs/LLM_V14.md`, which were in Russian, are replaced by `docs/team-server-reference.md` and `docs/llm-settings.md` in English.
- Notes on old versions, the April 2026 feature comparison and the v8 to v13 roadmap moved to `docs/archive/`.
- The first start downloads about 370 MB of models (text embedder about 240 MB, cross-encoder about 130 MB); the README said 330 MB.

## [15.0.2] - 2026-11-26

### Fixed

- **The Claude Code plugin installed from the marketplace connects** (#64, by alex09x). `.mcp.json` named the bootstrap script as `${CLAUDE_PLUGIN_ROOT:-.}/scripts/...`. Claude Code replaces only the exact `${CLAUDE_PLUGIN_ROOT}`, so the path became `./scripts/...` in the user's project and the server never started (`CONNECTION_CLOSED`). `.claude-plugin/plugin.json` now declares the server with `${CLAUDE_PLUGIN_ROOT}`, and that entry replaces the one in `.mcp.json` for an installed plugin. `.mcp.json` is unchanged and still serves this repository opened as a project.
- **The plugin's hooks have an interpreter on a machine with `uv` and no earlier install** (#65, by alex09x). The plugin bootstrap started the server through `uvx` and created no virtual environment, so the hooks fell back to the system Python and failed with `ModuleNotFoundError: No module named 'snowballstemmer'`, with no notice in the session. The bootstrap now builds the venv in the memory directory first, with `uv` when it is installed, and uses `uvx` or `npx` only when that fails. A venv that could not be finished is removed; a build that was killed leaves a `.venv.building` marker, the next start uses the runner, and a start more than 15 minutes later rebuilds the venv. When the server comes from `PATH` (pipx, Homebrew) no venv is created and the hooks still use a system Python.
- **The Python parser fills the `docstring` field with `tree-sitter-language-pack` 1.27.** Its Python grammar reports a docstring as a `docstring` node, which the ingester did not read, so the field of every parsed Python chunk was empty. Both node shapes are read now. The chunk text that `ingest_codebase` stores and searches includes the docstring and was not affected.
- **The docs no longer promise Codex CLI hooks and an `AGENTS.md` section that the installer never set up** (#66). `install.sh --ide codex` registers the MCP server and installs the skills; `docs/installation.md`, `ide-setup.md` and `hooks-explained.md` now say so, and the installer matrix shows which hooks are installed, which is Claude Code only. The optional `notify` capture for Codex is described as a manual step.
- The manual Codex snippet and `templates/codex-config.toml` used `[mcp.servers.memory]`, a table Codex ignores. They use `[mcp_servers.memory]`, the one the installer writes, and no longer show a `[hooks]` table with event names Codex does not have.
- `install.sh` and `install.ps1` printed the dashboard address for every client, although the dashboard service is installed with Claude Code only. Other clients now get the command that starts it by hand.
- The stop and start commands `install.sh` prints for the dashboard named a service the installer does not create (`com.claude-total-memory.dashboard`, `claude-total-memory-dashboard`). They name the installed ones: `com.total-agent-memory.dashboard` and `claude-memory-dashboard.service`.

## [15.0.1] - 2026-11-25

### Fixed

- **Team server on PostgreSQL: workspaces work when the database was prepared with the DBA SQL from `docs/TEAM_POSTGRES.md`.** That SQL revokes all database privileges from `PUBLIC`, and the per-workspace roles were never granted any, so every memory call returned "Workspace unavailable". TAM now grants each workspace role `CONNECT` and `TEMPORARY`, repairs existing workspaces on the next start, and revokes the privileges again when a workspace is dropped. A TAM role that neither owns the database nor may grant the two privileges fails the **Test** button's privileges check with the statement for the DBA. Thanks @alex09x (#61).
- A login refused for lack of `CONNECT` on the database is reported as a missing privilege, not as "The server could not be reached".
- **`src/team_memory/remote.py` runs again as a single copied file**, as the team server guide says. Since 15.0.0 it imported a second module and failed with `ModuleNotFoundError` on a client that had only that file; `tam-remote` from an installed package was not affected.
- **Hard delete no longer leaves record text in ChromaDB's vector files.** ChromaDB writes a new HNSW index with its unused slots holding whatever the process memory held, which could include the text of records, also ones deleted later. `memory_delete` with `hard=true` now zeroes that unused part of every `data_level0.bin`. A file that cannot be opened for writing is listed in the result as `hnsw_files_not_scrubbed`, and the delete still succeeds.
- **Hard delete no longer leaves record text in the free space of `memory.db`.** A record that was updated, or a queue row removed during normal work, left its old bytes inside the database page, and `secure_delete` during the erasure did not reach them. `memory_delete` with `hard=true` and `tam forget-auto` now rebuild the database with `VACUUM` once per call; on a large database this takes time and needs free disk space of about the database size. If SQLite refuses the rebuild because another process is writing, the delete still succeeds and the result carries `sqlite_not_compacted` with the reason. The `secure_delete` setting of the connection is no longer switched off after an erasure.
- **`tam-team restore` of a PostgreSQL backup refuses a data directory that already runs on PostgreSQL while `TAM_TEAM_DATABASE_URL` names another database than the restore target.** Restore writes `database.json`, which outranks the variable, so the server using that directory was silently pointed at the restored database. The command now stops before `pg_restore` and says to use a new `--root` or to point the variable at the restored database; a refused restore leaves no data directory behind.
- **`tam-team` reports expected mistakes in one line.** A duplicate user or team, an unknown user or token, an invalid id or name, and an output file that exists or a directory that does not, end with one error line and exit code 1 instead of a Python traceback.

## [15.0.0] - 2026-11-16

### Upgrade notes

- SQLite migrations 047–049 and PostgreSQL workspace migrations 0011–0013 add representation leases, embedding identity and cache revisions. Legacy representations with unknown identities are excluded from retrieval and queued for regeneration; pending and terminally failed jobs are not duplicated.
- PostgreSQL searches no longer create HNSW indexes. Provision them with `scripts/prepare_vector_index.py` using an administrative connection. Until a valid index exists, searches use exact scoring.
- Injected reflection embedders must supply an `embed_identity` callback with the concrete model and provider. Unknown or changing identities fail the job instead of publishing incompatible vectors.
- SQLite migrations 050–052 and PostgreSQL workspace migrations 0014–0015 add the separate resource index and persisted watch policies. Explicit indexing enables background refresh in the personal server; use `watch=false` to opt out for a root.
- SQLite migrations 053–059 and PostgreSQL workspace migrations 0016–0022 backfill the scope of auto-consolidated rules, add similarity candidates (migration 059 / PG 0022 add the indexed 24-character keys), keep knowledge state history (and repair the history of records retired before the upgrade) and add the incident structure. Back up the database before upgrading; the migrations run on first start.
- State history starts at the upgrade, with an approximate past. A record that was already deleted, archived or otherwise retired before it is recorded as active from its `created_at` and retired at the best time the old schema holds: the creation time of its successor for superseded records, otherwise its `last_confirmed` time (never before `created_at`). `as_of` queries therefore return it before that time, but the retirement time of a deleted or archived record is a lower bound, because the old schema stored no deletion time. A retired record with neither timestamp stays invisible at every `as_of`.

### Added

- **Dashboard internationalization and a Simplified Chinese README.** The local dashboard (home, graph, settings, login and v6 panels) can be shown in Simplified Chinese, Japanese or Spanish, chosen with `?lang=`, the language selector or the browser language; untranslated text falls back to English. Catalogs are served same-origin and inlined under the existing CSP nonce, with no external scripts. `README.zh-CN.md` and `docs/dashboard-i18n.md` are new. Thanks @Cipherweaver (#49).
- Persistent resource indexing with project isolation, lexical search, content fingerprints, deletion reconciliation and atomic updates in TAM DB tables.
- Optional `[media]` extraction for image and scanned-PDF OCR, audio and video audio-track transcription, RTF and XLS. Tesseract and its language data are system prerequisites; processing runs in bounded, cancellable subprocesses.
- Personal index refresh retains include/exclude filters across restarts and reports watcher errors through index status. A process lock prevents duplicate scanners across personal sessions.
- Reproducible grammar, held-out local LLM, concurrency and resource-scale benchmarks. Parser coverage and syntax-clean examples are reported separately.

### Fixed

- **Save-time similarity finds older near-duplicates through indexed 24-character prefix and suffix keys (migration 059 / PG 0022); p95 about 3.5 ms on a 50k-record store on both backends.** Without the indexes the lookup returns the same matches, only slower.
- English-only cross-encoders preserve the fused positions of non-Latin candidates instead of scoring unsupported text; multilingual encoders continue to rerank the full window.
- AST chunks from malformed source consistently report partial parsing while retaining searchable source text.
- Stored-secret scanning and redaction support compact tables with composite primary keys, preserving invalid UTF-8 text and atomic rollback on key collisions.
- Cognitive recall enrichment applies the requested project to graph-linked additional solutions, matching the main search and lexical solution lookup.
- Representation searches reject incompatible model, provider, pooling and library identities even when vector dimensions match.
- Expired representation jobs can be reclaimed after worker failure. Claim tokens prevent stale workers from publishing results or acknowledging another worker's job; retry backoff and the failure budget bound recovery.
- Embedding reconciliation includes missing vectors and legacy identities, and reports missing, stale, unknown, pending, failed and unqueued coverage separately.
- Personal and team retrieval share historical-value ordering within each scope and project. Optional reranking and diversity selection cannot discard the requested historical value before the final result limit.
- URL ingestion retains failed files for retry, reuses durable receipts after a move failure, and bounds response size, content types and download time.
- **Review fixes (#54–#58).** `memory_recall(expand_context=true)` no longer returns records of other projects: the scope applies before candidates are chosen (#54). A repeated save keeps the tags of the record it replaces and reports the superseded ids; update errors and async metadata are reported (#55). `benchmark` and `memory_eval_locomo` run on pip and Docker installs, read the real LoCoMo format and report errors instead of zero scenarios (#56). The reflection and scheduler containers report health from a live worker heartbeat, so Compose no longer shows them as unhealthy (#57). Six smaller API and search problems from #58 are fixed (skill and kind handling, selectors, episode terms, concept boundary, correction example).
- **Auto-consolidated rules reach `self_rules_context`.** Rules that `learn_error` creates after repeated errors were stored with the scope `project`, which no project query matched, and one project's rule hid the same pattern in another. They now carry `global` or `project:<name>` (`src/rule_scopes.py`), consolidation checks existing rules per project, and migration 053 repairs stored rows. Thanks @alex09x (#53) for reporting and fixing the delivery.
- **PostgreSQL date functions follow SQLite 3.50 (#46).** Fractional seconds are truncated, not rounded, at sub-millisecond boundaries, and midnight values are normalized the same way on both backends (PostgreSQL compat migrations 0002–0003).
- `ingest_codebase` runs off the transport loop, so indexing a folder with media no longer stalls other stdio and HTTP calls.
- An incident's structured rows are written in the same transaction as its record; a failure leaves neither behind.
- `install.ps1` looks for `python` before `python3`, so it uses the interpreter on PATH instead of the Microsoft Store alias or another installation.
- A server without `/healthz` (HTTP 404) gets the upgrade message instead of "retry".
- `benchmark` reports runner failures as `{"status": "error"}` like `memory_eval_locomo`, and its description names the packaged scenarios.
- Concurrent recalls that differ only in letter case no longer share one result; a lost representation claim is counted as `lost_claims`, not `failed`; cancelling a call while it re-acquires the Store lease no longer raises at shutdown.

### Performance

- Bound personal recall inference to a worker pool while retaining one Store owner; validate revisions before finalizing, reuse cached scores without queuing, and configure ONNX thread limits.

- Cross-encoder inference groups candidates by text length into configurable batches and restores scores to the original order, reducing padding work without dropping candidates or truncating more text. `MEMORY_CROSS_RERANK_BATCH_SIZE=0` restores the encoder's original batching and order.
- SQLite resource postings use a composite primary key without a redundant rowid table. Existing database files retain reusable free pages after migration; no automatic VACUUM is performed.
- Cross-encoder scores use a bounded process-local cache keyed by the exact query and input texts, preserving multiplicity and restoring scores to the caller's order. Telemetry writes or candidate permutations no longer repeat identical model inference; changed candidates and text are rescored. `MEMORY_CROSS_RERANK_CACHE_SCORES=0` disables the cache, and hit/miss/eviction counters plus inference latency buckets expose its effect.
- Personal stdio, HTTP and daemon tool calls run on one Store owner thread with a bounded queue. The transport loop stays responsive during slow calls; queued cancellation releases capacity, running writes finish once, and shutdown closes SQLite on its owner. Queue waits and execution times have counters and latency buckets.
- Recall bypasses result caches while the usage writer holds the revision connection, preserving verified entries until a subsequent revision check. External commits and local transactions still prevent stale cache reads.
- Tool telemetry uses a bounded background writer, exposes retry/drop counters and does not flush SQLite synchronously on every 25th call.
- Multi-representation retrieval caches matrices and norms within a configurable memory budget. Store revisions invalidate cached visibility, project and vector changes; uncommitted reads are not cached.
- Retrieval telemetry measures singleflight waits and additional candidate-generation stages with counters and latency buckets.

### Added

- Persistent project/root-scoped resource indexing in separate SQLite/PostgreSQL tables. `ingest_codebase` now defaults to incremental indexing and supports `preview`, `search`, and paginated `status` actions. Hashes avoid reparsing unchanged files; atomic replacement reconciles edits/deletions and rejects stale writers. PDF, Office XML and ZIP/TAR/GZIP text is extracted locally; unhandled binaries remain searchable by metadata with explicit status. Sensitive files, symlinks, extraction errors and resource limits are reported. Search is lexical over normalized terms, separate from knowledge recall.
- AST parsing for PHP functions, classes, interfaces, traits, enums and methods, and Vue single-file components with JavaScript/TypeScript/TSX scripts. Embedded symbols retain original file line numbers; named function-valued bindings are extracted, and external script sources are not followed. Language detection also uses the tree-sitter registry; other text formats retain searchable text chunks.
- **Warm-up for the LoCoMo rerank-mode runner.** `--warmup-queries N` asks N untimed queries before the measured run, and `benchmarks/locomo_rerank_matrix.sh` measures the default mode with and without warm-up and `on`, three fresh-store runs each, one at a time, then compares every rerun with the first.
- **Default-mode LoCoMo results for v14.6.0.** `benchmarks/results/rerank-modes` now holds three fresh-store runs each of `auto` without and with warm-up and of `on`: R@5 0.746 in all three, the same ranking on all 1,986 questions across reruns of each setting, and one question (the first one asked) answered before the encoder had loaded in cold `auto`. The README cites these figures in place of the planned measurement.

- **Capability-checked clients (#40).** `/healthz` on the team server and the personal HTTP MCP endpoint lists `capabilities` (additive field). `tam-team` and the remote CLI refuse a command whose flag the server does not advertise before sending it, with an upgrade message and a different exit code from the "could not ask the server" network failure.
- **Self-describing export (#41).** `memory_export` writes a header (export time, schema version, counts per type and state), a `state` on every entry (active, archived, retracted) and a footer with `complete` and `next_cursor`. `limit` (1-5000) and `cursor` page the export: every page carries the same snapshot id and export time, records are ordered by id and bounded by the highest id at page 1 (later inserts cannot shift or duplicate pages), the cursor is signed, and the footer is `complete: false` with `next_cursor` until the last page (`complete: true`, null). Without `limit` the export is unpaged as before. Import checks one key per line, no duplicates and matching counts, and for pages that they share one snapshot, are contiguous and end with the final page (concatenated or as a sequence of files); it fails on the first offending line.
- **Structured incidents (#42).** Incident records take optional `detection`, `affected` windows and `resolution`; missing structure produces `hints`, not a rejected save. Open `- [ ]` follow-ups are counted. Existing incidents are unchanged.
- **Similar records and revived deletions on save (#43).** `memory_save` returns `similar` (ids and scores, bounded edit distance, superseded and deleted records included) and `revived: true` when the closest match was deleted on purpose. The save is not blocked.
- **`as_of` picks the snapshot first (#44).** `memory_recall(as_of=...)`, `kg_at` and `memory_temporal_query` select the version of each key current at that moment, with tombstones for deletions, and search inside it. A superseded version never answers for its key, on SQLite and PostgreSQL.
- **One router for team MCP and REST (#45).** Team-server MCP calls replay through the REST router: one auth, limit and audit path, one audit line per call. `?readonly=1` drops write tools from `tools/list` and refuses them on call; destructive operations stay CLI-only.
- **Ambient recall skips automation and applies a relevance floor (#47).** Claude Code `<task-notification>`, `<local-command-stdout>` and `<command-name>` turns get no recall; records below a tunable score floor are dropped, and cross-project records need a stricter floor and carry their project label.

### Changed

- **Multilingual cross-encoder by default.** `MEMORY_CROSS_RERANK_MODEL` now defaults to `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1` (INT8 ONNX on ARM64), so Russian, Ukrainian and other non-Latin queries are reranked too. On LoCoMo retrieval the default mode gives R@1 0.488, R@5 0.745, R@10 0.819 (v14: 0.473, 0.746, 0.826). Set `MEMORY_CROSS_RERANK_MODEL=Xenova/ms-marco-MiniLM-L-6-v2` for the previous English model.
- **Installation guide.** The README and `docs/installation.md` describe the first-start download (about 330 MB), `TAM_MODEL_CACHE`, the Homebrew source build, the six compose services, port conflicts, and Ollama as optional.

### Security

- **GHSA-f2j3-chh4-47jw: the Docker command in the README exposed the dashboard to the network (versions before 14.10.0).** `docker run -p 37737:37737` published the port on every host interface, and the dashboard had no authentication, so any host that could reach the port could read the memory store. 14.10.0 already fixed this (loopback port mappings and a required token beyond loopback); `SECURITY.md` now lists 14.x as supported, records the advisory, and describes safe remote access. Reported by @alex09x.

### Fixed

- **`tam --help` and `tam --version` started the server.** The server takes no arguments, so both ran every migration and then waited on stdin. They now print the commands or the version and exit without touching the store; any other unknown argument prints a warning and starts the server as before, so client configs that pass extra arguments keep working.
- **The LoCoMo rerank-mode runner graded 1,535 questions instead of 1,536.** One question text appears twice in a conversation of locomo10, in categories 4 and 5, and the runner looked labels up by text, so both got the second label. Labels are now consumed in dataset order. The `off` results from 2026-11-04 in `benchmarks/results/rerank-modes` were graded on 1,535 questions; the results README gives them regraded on 1,536 from the saved rows.
- **The orphan-edge backfill exited with an error.** `backfill_orphan_edges --trigger-now` (the macOS `orphan-backfill` LaunchAgent runs it every few hours) queued the records and then failed with `TypeError` while creating the `.reflect-pending` trigger, a regression in 14.10.0. Nothing was lost: reflection drained the queue on its next scheduled run instead of right away.

## [14.10.0] - 2026-10-26

A review release: a full code review of the server, retrieval, team server, background workers and integrations, plus the four open contributor pull requests. The 79 MCP tools and their input schemas are unchanged; some responses gain fields. Migrations 043 to 046 and Postgres workspace 0007 to 0010 and control 0005 and 0006 are additive.

### Upgrade notes

- **Docker binds to loopback and wants a token.** The container's MCP and dashboard servers now require a bearer token whenever they listen beyond loopback (`TAM_HTTP_TOKEN`, at least 32 characters, or the generated `<memory dir>/state/http-token`, kept at mode 0600), websocket requests without it are closed, and the documented port mappings publish on `127.0.0.1` only. Clients on another host send `Authorization: Bearer <token>`.
- **Team server: token sessions are read-and-use only.** A dashboard session opened with an access token can no longer create tokens or invites, change roles, users, teams or membership, revoke other users' tokens, edit settings, organisation or database configuration, or change the password (403). Sign in with the password for those.
- **Team server: new access tokens expire after 180 days.** `TAM_TEAM_TOKEN_TTL_DAYS=0` restores never-expiring tokens. Tokens issued before this release do not expire.
- **Team server behind a proxy on a public address** must list it in `TAM_TEAM_TRUSTED_PROXIES`; by default only loopback and private ranges are trusted for `X-Forwarded-For`.
- **Re-run the installer once** (`update.sh`, `tam setup --reconfigure` or `install-docker.sh`) to turn on the provenance hook; it stays off until the installer has recorded the TAM server registration.
- **Sign in to the local dashboard again.** Old `tam_dashboard_token` cookies stop working. Move bookmarks and scripts from `/login?token=` to `/login#token=`; the query form still works in this release. Team server login counters restart at upgrade (the key format changed), so active lockouts lift.
- **Restart running memory servers after upgrading** so migration 043 closes `learn_error` rows that were filed as open.
- **Optional: re-embed.** Vectors that a fallback backend wrote under the configured model name are now recognised and re-embedded through the `embedding_pending` queue on start and during reflection. `memory_rebuild_embeddings` does it at once.

### Security

- `self_rules_context` built its SQL from the `project` argument; it is now parametrized.
- `<private>…</private>` text (also an unterminated block) is stripped from the raw call log, the transcript auto-extractor and every background writer. Hard delete blanks the logged arguments of the calls that wrote the deleted records (each call now records a `call_id` and the ids it wrote), and `raw_logs_rewritten` reports the real count.
- `ingest_codebase`, `benchmark` and the eval tools accept paths only under the working directory (unless it is `/` or the home directory), the memory directory, the install directory or `TAM_ALLOWED_PATH_ROOTS`; `ingest_codebase` sample content is redacted, unknown extensions and symlinks leaving the root are skipped.
- Every background writer (file watcher, Obsidian import, git/idea/tech/dependency/cross-project tools, reflection scheduler, consolidation daemon, project importers) stores through one path that strips private blocks, redacts credentials, deduplicates and queues the embedding.
- Hooks redact the failed command line and stderr before they reach `errors`, `state/last-error-*.json`, model-facing messages and child-process argv; payloads travel on stdin. SessionEnd no longer stores user prompts as an active fact; recovery files are redacted and owner-only (0600).
- Docker: see Upgrade notes. Changing an LLM or embedding endpoint from the dashboard needs an explicit confirmation. The dashboard escapes quotes in every interpolated attribute and whitelists badge classes.
- Team server: an attacker who knows a user id can no longer lock that user out. A browser that signed in before carries an opaque device cookie (only its hash is stored, control migration 0006 `known_devices`) and is throttled by its own counter; other clients still hit the per-address and account-wide limits. Changing the password or redeeming a reset invite forgets every remembered device. Invite redemption bypasses the account-wide lock, and `tam-team login-unlock <id> [--ip ADDR]` clears a lockout, so a lone superadmin is always recoverable.
- Team server: an anonymous flood no longer starves signed-in users. Only the credential check runs in a small anonymous pool (`TAM_TEAM_MAX_PENDING_UNAUTHENTICATED`, default 8); sign-in, invite and setup requests get their own pool (`TAM_TEAM_MAX_PENDING_PUBLIC`, 16) with a per-client cap (`TAM_TEAM_MAX_PUBLIC_PER_CLIENT`, 4) and a 4 s body timeout; authenticated work is counted after authentication (`TAM_TEAM_MAX_PENDING_REQUESTS`, 32). A credential verified in the last 300 s (`TAM_TEAM_RECENT_CREDENTIAL_SECONDS`) skips the anonymous pool but is still checked on every request, so revocation takes effect at once. The dashboard shell and its static assets (bodyless GET/HEAD) bypass these pools, so a browser loading them in parallel is never refused.
- Local dashboard (token-protected, as in Docker): the cookie holds an opaque server-side session id instead of the access token; sessions end on `POST /logout`, after 12 h, on restart or token change, and the cookie is `Secure` over HTTPS (direct or through a proxy listed in `DASHBOARD_TRUSTED_PROXIES`). A non-ASCII `Content-Length` gets 400 instead of an unhandled error. Sign-in uses `/login#token=...` (the fragment never reaches the server log or a referrer); the old `/login?token=...` is exchanged at once and redirected with `Referrer-Policy: no-referrer`, and is kept for this release only.
- Team server: sign-in is locked per account across all IPs (`TAM_TEAM_LOGIN_MAX_FAILURES_PER_ACCOUNT`, default 20 per 15 min) on top of the per-IP limits. `X-Forwarded-For`/`X-Forwarded-Proto` are honoured only when `TAM_TEAM_TRUST_PROXY=true` and the TCP peer is in `TAM_TEAM_TRUSTED_PROXIES`. Tokens record `expires_at` and `last_used_at` (at most hourly; control migration 0005).
- Team server: websocket requests are refused (close 1008) before any route; malformed bearer tokens are rejected without a database lookup; the pending-request cap applies before authentication; metrics method labels are a fixed set; `Strict-Transport-Security` is sent over HTTPS; `TAM_TEAM_HEALTH_VERSION=false` hides the version on `/healthz`; a new setup code clears the setup lockout.
- `tools/brain_autonomy.py` and `tools/llm_router.py` always verify TLS. Ollama prompts travel on stdin instead of argv, and the binary is discovered instead of hardcoded.
- The provenance hook sends `_ctx` (repo, session, workspace) only to the TAM server, checked against the registration the installer itself made and recorded in `~/.claude/tam-provenance.json` (scope order local, project `.mcp.json`, user, as Claude Code resolves it); a foreign MCP server named `memory` receives nothing.
- `<private>` stripping is case-, whitespace- and nesting-safe and uses one implementation in every writer. Provenance fields are redacted before storage. `tam report --out` and `memory_export` write owner-only files; Obsidian export cannot leave `Memory/` for a project named `..`; the extract queue file is 0600 and the session id is validated.
- GitHub Actions in every workflow are pinned to commit SHAs and workflow inputs reach the shell through env. A new CI job, `no-internal-data` (`scripts/check-no-internal-data.sh`), fails on private IPs, `.local` hosts, operator host names (from the `TAM_INTERNAL_HOSTS` repository variable or a gitignored local file, never the repo) and API-key shapes outside a reasoned allow-list; recorded benchmark artifacts no longer carry a home directory or host name.

### Fixed

- **`learn_error` filed fixed errors as open.** It now writes `status='resolved'` with `resolved_at = created_at`, and migration 043 closes existing rows (open, non-empty fix, context starting with `root_cause:`), so they no longer raise `file_context` risk scores or the open-error counts. Thanks @alekseik1 (#23).
- **The validator's path-loss check missed real absolute paths** (`/etc/hosts`, `/Users/alice/src/server.py`); only paths with a one-character first segment matched. A path now counts as kept only when it survives as a whole name (`/etc/hosts` is not kept by `/etc/hosts.bak`). Compressed views and fact merges that drop a path are rejected; the author measured 12 of 281 compressed views on their store failing the new check. Thanks @alekseik1 (#25).
- **A false "re-embed required".** Vectors are recorded under the model that produced them (a fallback backend no longer writes under the configured name, the L2 cache stores the real model), vectors of a retired model are re-embedded automatically, `reembed.py` keeps `embedding_space`, `content_type` and `language`, and diagnostics say `provider_fallback`, `stale_vectors` or `embed_failed`.
- Recall ranks spaces that share one model (text, config, log) together by cosine, so weak config hits no longer crowd out text hits. A fastembed model that failed to load is retried after 120 s without a restart. HyDE embeds with the recall model. Passage search ignores vectors of another model.
- Russian: exact-repeat dedup and `supersede=true` work for words with "е"/"ё"; atomic-fact, passage and episode lexical search stem Russian; the stemmer is thread-safe.
- Cognitive engine full-text fallback no longer fails on hyphenated words; spreading activation skips hub nodes and respects SQLite variable limits; `fact_index` returns only active, in-project records; graph node search treats `%` and `_` literally; the embedding cache key no longer collides.
- The auto filter trims only pasted CLI runs and keeps prose verbatim; the stack-trace filter keeps dotted `X.YError` lines; a path-like filter name (`..`, `/`, `\`) is rejected, any other unknown name stores the text raw with `filter_warning`.
- Secret redaction needs credential-shaped values for bearer/authorization/token patterns, so prose words no longer get masked, and e-mail addresses are kept in identifier fields (KG subject/object, query, name), so different people no longer collapse into one entity.
- Recall tag exclusion compares whole tags, not substrings, also in the evidence window, evidence chains and the cognitive `additional_solutions` block (a `disaster-recovery` record is no longer hidden by the `recovery` noise tag; non-ASCII tags match too). `memory_timeline` honours `project` in every mode. `memory_update` supersedes inside the insert transaction. Export file names are slugified and stay under `backups/`. Rule mutations on a missing id (retire, suspend, activate, fire, upvote, downvote, edit) return an error instead of success; `rate` keeps its response fields and adds `error`.
- Eval tools erase their fixtures even on failure, cap `n_records` at 5000 and no longer reset the process counters; `memory_consolidate` uses prefix-filtered Jaccard off the event loop.
- Async enrichment retries with exponential backoff, treats provider outages as deferrals, re-queues failed rows (also `python -m enrichment_worker --retry-failed`), caps crash-looping rows and skips completed stages. LLM failures in deep enrichment, contradiction detection and the quality gate are retried instead of stored as empty results.
- Reflection digest no longer merges records with different values ("100 rpm" vs "500 rpm"), keeps the newest record and live supersede chains, and no longer scans all pairs. Consolidation cosine dedup no longer mixes embedding spaces, models or dimensions (it used to crash the run).
- Stuck `processing` rows in the deep-enrichment and triple queues are reset; failed ingest items are retried; the lease heartbeat survives a locked database; the file watcher ignores symlinks and half-written files.
- `llm_provider` retries 429/5xx with jitter and `Retry-After`, caps the response size and marks rejected Anthropic/OpenAI keys unavailable.
- `import-bundle --mode replace` works over a corrupt live DB and never overwrites an earlier safety backup; deeply nested JSON gives a usage error.
- Team server: one global worker lock serialised every user's call. Calls to different workspaces now run in parallel; calls to one workspace wait at most `TAM_TEAM_QUEUE_TIMEOUT` seconds (default 30) and then get 503 "Server busy". Worker `forbidden`/`not_found`/`invalid_request` errors are no longer reported as 503. Creating a user is one transaction; expired session rows are really deleted. `tam-team serve` bounds uvicorn's graceful shutdown to 10 s, which stops the hang on Windows.
- `install-docker.sh` keeps user hooks, backs up and atomically rewrites settings, refuses invalid JSON and registers the MCP server in `~/.claude.json`. `update.sh` rolls source and dependencies back after a red test gate, takes an online SQLite backup and refreshes installed hook copies.
- **Windows without UTF-8 mode.** TAM read and wrote its own files (migrations, settings, exports, reports, hook state) in the console code page, so on a Windows machine without `PYTHONUTF8=1` Cyrillic or other non-Latin text failed to load or was stored garbled. Every text file is now opened as UTF-8, hook and helper stdin/stdout are UTF-8, and a test fails on any new file open without an explicit encoding. Windows CI now runs with UTF-8 mode off, as users do.
- The legacy `~/.claude-memory` to `~/.tam` migration failed for a Windows user without the symlink privilege; it now leaves a directory junction instead.
- TLS contexts (LLM providers, Telegram, update checks) no longer fail when the Windows certificate store holds a certificate Python cannot parse: certifi first, then the system store, then the parsable Windows certificates one by one; verification is never turned off.
- The setup wizard's verification step stops the whole server process tree on Windows, so the store is not left locked.
- `install.ps1` aborted at the MCP registration step on Windows when a path or message held a character outside the console code page (a Cyrillic user name, an arrow), after it had already written the client config. Human-facing CLI output (`tam`, `tam-team`, `tam-lookup`, `tam-aml`, the setup wizard) now escapes what the console cannot show instead of raising `UnicodeEncodeError`.
- `tam setup --mode company` failed with `KeyError: getpwuid(): uid not found` under a uid without a passwd entry (containers, Kubernetes, OpenShift); the systemd units now fall back to the numeric uid and the administrator id is asked for.
- `codex-notify.ps1` and `install-codex.ps1` failed to parse on Windows PowerShell 5.1: without a BOM it reads them as cp1252, and an em dash in a string became a closing quote. All `.ps1` files are ASCII now, and a test parses each one on every PowerShell available.
- Hooks find the plugin's and Windows venvs and report a missing ambient runtime once per session; `codex-notify.ps1`, `install-codex.ps1` and `diagnose.ps1` run on Windows PowerShell 5.1; parallel sessions no longer consume each other's recovery snapshot; Docker ambient calls fit the 5 s hook budget; service templates quote paths with spaces; Docker `latest`/major tags are never moved backwards.
- `install.ps1 -Uninstall` (and a reinstall) unregistered the scheduled tasks but left the started dashboard running, still holding port 37737 and the install directory. Running tasks are now stopped before they are removed, and the uninstall reports a task that was never registered as skipped instead of removed.
- On a fresh install (data in `~/.tam`), `diagnose.sh`/`diagnose.ps1` reported "DB missing" because they only looked in `~/.claude-memory`; `install-codex.ps1`, `cm-import`, `consolidation-daemon`, `reembed.py`, `calibrate_nli.py` and the dashboard service hints had the same legacy-only default. They now resolve the directory like the server: `TAM_MEMORY_DIR`, `CLAUDE_MEMORY_DIR`, `~/.tam`, then an unmigrated `~/.claude-memory`. Right after installation, before the MCP server first starts, the diagnostic reports the database as "not created yet" (a warning) instead of a failure. `install-codex.ps1` also called `Join-Path` with several children, which Windows PowerShell 5.1 rejects; a test now checks every shipped `.ps1` for that and for other PowerShell 7-only syntax.
- The wizard registers the post-tool-use hook only for the tools it logs and skips settings hooks when the plugin is enabled; the action log is idempotent per tool-use id.
- **Graph Live never loaded on a large graph.** `/api/graph/delta` filtered edges with `source_id IN (...) AND target_id IN (...)`, and SQLite probed the edge index with every pair of the two node lists: on a 58k-node, 239k-edge graph one request ran for over three minutes. Each edge is now checked with two primary-key lookups; the same request takes 0.2 s.
- Hook helpers read a payload that starts with a UTF-8 byte order mark, which Windows PowerShell 5.1 can add when it pipes text to Python; the hooks set `$OutputEncoding` without a BOM.
- `INSTALL_OVERWRITE_HOOKS=1` (and `register --overwrite-hooks`) keeps every replaced hook script as `<name>.bak`, as the hook refresh in `update.sh` already did.

### Added

- **SQLite contention settings.** `busy_timeout` 15 s, `journal_size_limit` 48 MB and a TRUNCATE checkpoint at start that waits at most 200 ms (skipped on team workers, where Litestream owns checkpoints), tunable with `MEMORY_DB_BUSY_TIMEOUT_MS`, `MEMORY_DB_JOURNAL_SIZE_LIMIT_BYTES` and `MEMORY_DB_STARTUP_CHECKPOINT_TIMEOUT_MS`. Thanks @alekseik1 (#24).
- **Image OCR through pymacos (optional).** With `pymacos` installed (`pip install pymacos`), Apple Vision is reached through it first; if it fails at run time, OCR falls back to pyobjc. It is not part of the `[ocr]` extra. Thanks @JeanExtreme002 (#36).
- **Provenance of memory writes.** A `memory_provenance` table (migration 046) records which client, session and tool-use wrote each memory, from request `_meta` (Claude Code tool-use id, Codex turn metadata) and the installer-managed PreToolUse hook `inject-provenance`. See `docs/provenance.md`.
- CI job `mcp-floor` runs a real stdio round trip (79 tools, save, recall) on the oldest supported SDK, mcp 1.9.4; the server again starts on mcp 1.x, and tool errors there report `isError=true`.
- **Golden-vector test** and CI job `golden-vector`, and an embedding fingerprint table (SQLite migration 044, PostgreSQL workspace 0007) that retires vectors when the model's output for a probe text changes; the check runs at startup on both backends.
- `memory_save` and `memory_save_fast` responses gain `filter_applied` and `filter_stats` (`filter_warning` for an unknown filter); team token API responses gain `expires_at` and `last_used_at`.
- `tam-team login-unlock`. Env: `TAM_TEAM_MAX_PENDING_UNAUTHENTICATED`, `TAM_TEAM_MAX_PENDING_PUBLIC`, `TAM_TEAM_MAX_PUBLIC_PER_CLIENT`, `TAM_TEAM_RECENT_CREDENTIAL_SECONDS`, `DASHBOARD_TRUSTED_PROXIES`, `TAM_ALLOWED_PATH_ROOTS`, `TAM_HTTP_TOKEN`, `TAM_TEAM_TRUSTED_PROXIES`, `TAM_TEAM_LOGIN_MAX_FAILURES_PER_ACCOUNT`, `TAM_TEAM_TOKEN_TTL_DAYS`, `TAM_TEAM_QUEUE_TIMEOUT`, `TAM_TEAM_HEALTH_VERSION`, `MEMORY_ENRICH_RETRY_BASE_SEC`, `MEMORY_ENRICH_RETRY_MAX_SEC`, `MEMORY_ENRICH_REQUEUE_AFTER_SEC`, `MEMORY_LLM_MAX_RETRIES`, `MEMORY_LLM_RETRY_BASE_SEC`, `MEMORY_OLLAMA_BIN`, `MEMORY_TOOLS_OLLAMA_MODEL`, `MEMORY_INBOX_MAX_BYTES`. Migration 045 adds queue retry scheduling and `enrichment_stage_done`.
- Hooks stamp `TAM_HOOKS_VERSION` at install and log a structured mismatch when the runtime differs.

### Changed

- fastembed is pinned to `>=0.6,<0.9`; its pooling-change warning is filtered (the change does not alter TAM's vectors, verified on 30 stored records).
- Tool defaults follow `paths.memory_dir()` (`TAM_MEMORY_DIR`, `~/.tam`) instead of `~/.claude-memory`.
- `ASTIngester` skips files with unknown extensions unless `fallback_unknown_extensions=True`.
- `src/models.py`, which nothing imported, is removed.

## [14.9.0] - 2026-10-13

### Added

- **Relative dates in a query resolve against a moment.** "What did I finish last month", "three weeks ago", "since I started two weeks ago", "yesterday", "recently" now give the temporal re-ranker a date window; before, only absolute dates ("March 2023") did, and such questions were ranked without their time cue. The window is counted back from now, or from the new optional `memory_recall(as_of=...)` (an ISO date or datetime) when the asking moment is not now, as in a benchmark or a replay. The window follows the unit: a day either way for days, three for weeks, a week for months; "since … ago" runs up to the anchor. The LongMemEval harnesses pass the question date as `as_of`. 47 of the 500 LongMemEval-S questions carry such a phrase; on the 95 dev questions with evidence the first gold record moved up (R@1 90.5 to 92.6, R@10 97.9 to 98.9; temporal-reasoning R@1 80.6 to 87.1, R@10 93.5 to 96.8) and nothing moved down.
- `tam import chatgpt|claude|mem0|markdown <path>` imports ChatGPT and claude.ai data exports,
  mem0 `get_all()` JSON and Markdown trees through the normal save path (redaction, dedup,
  embedding), keeps original timestamps in `created_at`, imports user turns only unless
  `--include-assistant` is given, streams large exports, and skips already-imported units
  via the new `import_ledger` table. `--dry-run` counts without writing. See `docs/importing.md`.
- `tam export --encrypted <out> [--project P]` and `tam import-bundle <file> [--mode merge|replace]`:
  portable AES-256-GCM bundles (scrypt key) of an online-backup snapshot with a SHA-256
  manifest. Import validates everything before touching the live store, refuses traversal,
  links and unexpected members, keeps a safety backup on replace, and re-embeds when the
  embedding model differs.
- MCP tools `memory_exploration_record` / `memory_exploration_recall`: codebase conclusions
  keyed to the SHA-256 of the files they were drawn from, recalled by question similarity
  with a fresh/stale verdict per memo. The catalogue now has 79 tools.
- **Ambient memory: memory works while the agent never calls a memory tool.** Hooks now do the
  recall, the rule checking and the saving themselves (`src/ambient/`, see the ambient section of
  `docs/configuration.md`):
  - every prompt (UserPromptSubmit) gets the rules that match it and a short block of relevant
    records as `additionalContext` — warm through the shared daemon's `/internal/hook/recall`,
    FTS-only without it — inside a token budget (`TAM_AMBIENT_TOKEN_BUDGET`, 400) and a time limit
    (`TAM_AMBIENT_LATENCY_MS`, 1500 ms), never repeating what the session already got and never
    blocking the prompt;
  - a prompt that corrects the agent ("I already told you…", "how many times", "я же говорил",
    "сколько раз", an all-caps prompt) becomes a draft insight (`category='user_correction'`, tag
    `draft`) that becomes promotable to a rule only after real upvotes; a similar correction in the
    same project within 90 minutes raises the existing draft (`TAM_CORRECTION_CAPTURE`, default on);
  - a new PreToolUse hook `rule-reminder.{sh,ps1}` shows a rule right before a Bash call or an edit
    that matches it, first of all a prohibition the action seems to break;
  - every tool call (and every failed one, via PostToolUseFailure) lands in the new agent action
    log: tool, short redacted summary, exit status, project, session; bounded by
    `TAM_ACTION_LOG_RETENTION_DAYS` (30) and 100 000 rows;
  - at Stop the turn's actions are checked against the rules shown to the session: a broken "never
    X" is reported to the user, and each new verdict lands in the rule's own heuristic counters
    `auto_success_count` / `auto_fail_count`, shown wherever rules are listed. Explicit ratings,
    `success_rate`, the new `rules.success_lower_bound` (95% Wilson lower bound of the explicit
    ratings) and auto-suspension never see them. Showing a rule still never touches `fire_count`;
  - turns that edited files or ran commands are saved as short auto-saved summaries
    (`TAM_TURN_AUTOSAVE`, default on); `tam forget-auto [--project] [--include-actions]
    [--dry-run]` hard-deletes them together with the SessionEnd auto-saves;
  - `hooks/codex-notify.{sh,ps1}` now captures each finished Codex turn into the same log (and a
    turn summary) instead of only showing a reminder;
  - Docker installs (`install-docker.sh`) register the prompt, rule-reminder and action-log hooks
    and prepare a `codex-notify.sh` launcher; with `TAM_DOCKER=1` the hooks run the ambient
    commands inside the container (`docker exec -i tam-mcp python -m ambient ...`), whose volume
    holds the store.
  Hard erasure (`memory_delete(hard=true)`) also removes action-log rows quoting the record,
  `memory_forget` prunes the log, `memory_export` includes it, and the encrypted full export carries
  it in the snapshot. Eight new dashboard settings in the agent/storage groups (nine with `TAM_CORRECTION_CAPTURE`).
- **A user's correction drafts a rule.** When a prompt corrects the agent ("I already told you…",
  "how many times", "я же говорил", "сколько раз", profanity, a shouted prompt, or "again" plus a
  negated action), the UserPromptSubmit hook stores a draft insight (`user_correction`, tags
  `draft` / `user-correction`, low importance and confidence) through `src/correction_capture.py`.
  It shows up in `self_insight(list)` and becomes promotable to a rule only after real upvotes; a
  similar correction within 90 minutes raises the existing draft, and a resubmitted prompt counts once
  per session. Works on native and Docker installs, with or without the shared daemon, inside the
  prompt hook's time limit; `TAM_CORRECTION_CAPTURE=false` turns it off.
- **Rules are shown for a task and checked against what the agent did.** `self_rules_context(query=...)`
  ranks the active rules by the distinctive words they share with the task (weighted by priority, damped
  for rules that keep being shown and never followed) and returns a `surface_id` with each one, recorded
  in the new `rule_surfaces` table. `self_rules(action='followed', surface_id=..., followed=true|false|null)`
  records whether it was followed, and `self_rules(action='report')` gives follow rates with 95% Wilson
  intervals and Benjamini-Hochberg-corrected verdicts. The report only measures; it never changes a
  rule's status.
- **Shared warm daemon.** `tam daemon start|stop|status|restart` runs one warm TAM server per memory
  directory, and clients launch `tam proxy`, which relays their stdio MCP traffic to it, starts it when
  needed, and falls back to an in-process server when it cannot. First `memory_recall` of a session: 0.18 s
  with the daemon running, 1.51 s for the direct stdio server. `tam setup register --shared-daemon`
  writes the proxy entry into client configs. Settings `TAM_DAEMON_PORT`, `TAM_DAEMON_IDLE_EXIT_MIN`,
  `TAM_DAEMON_START_TIMEOUT_SEC`, `TAM_DAEMON_STOP_TIMEOUT_SEC`. See `docs/shared-daemon.md`.
- **Smaller tool catalogues.** `TAM_TOOL_PROFILE=lean` lists 28 everyday tools and `minimal` the 12 core
  ones, both with one-line descriptions and without per-parameter descriptions; `full` (default) is
  unchanged. A hidden tool still answers when called; an unknown profile stops the server at startup.
  `scripts/tool_catalogue_size.py` prints the size of each catalogue: full 79 tools, about 15,200
  tokens; `lean` about 4,400; `minimal` about 2,150 (bytes / 4).
- **The server sends usage instructions on connect.** A short guide (read first, what to save and what
  not to, the server start date for resolving relative dates) goes to the client in the MCP
  `instructions` field; `TAM_MCP_INSTRUCTIONS=false` turns it off.
- **Per-tool call statistics.** With `TAM_TOOL_TELEMETRY` (default on) every tool call adds a row to
  `tool_calls`: tool, duration, outcome, error class and the byte sizes of arguments and result, never
  their contents; rows are kept 7 days. `memory_perf_report` reports count, p50, p95 and error rate per
  tool for the last 24 hours.
- **Records saved while the embedder was down get their vectors later.** Such a record is committed
  (full-text search finds it) and queued in `embedding_pending`; the queue is drained at server start and
  by the reflection runner, with exponential backoff up to 6 h and a dead letter after 8 attempts.
- **Swallowed write-path errors are journalled.** Best-effort failures that went only to stderr are kept
  in `error_log` for 14 days, rate limited per component and error type; `memory_stats` reports the last
  24 hours per component under `write_path`, together with the embedding queue, the outbox and the
  importance budget.
- **Importance budget per project and day.** Beyond `MEMORY_CRITICAL_DAILY_BUDGET` (5) `critical` saves
  a day, further ones are stored as `high`, with an `importance_note` to the caller; conventions and
  rules are exempt. `MEMORY_HIGH_DAILY_BUDGET` does the same for `high` (unlimited by default). Lowered saves are
  logged in `importance_budget_log`.
- **Predicate synonyms in the knowledge graph.** `vocabularies/predicate_aliases.txt` groups predicates
  that state one relation (`city`, `current_city`, `location`, `живет_в` → `lives_in`), so a new object
  under any form supersedes the current one under another. The stored predicate keeps the caller's
  wording. Extra files: `MEMORY_PREDICATE_VOCAB_EXTRA`.
- **"What was it before?" ranks the older value first.** Recall puts the newest of several values of
  one statement first; a question about the earlier value (English and Russian: "previously", "used to",
  "my old X", "раньше", "прежний", ...) now gets them oldest first. On
  `benchmarks/historical_value_eval.py` such questions went from 0 of 48 to 48 of 48, with and without
  the cross-encoder; questions about the current value stayed at 48 of 48.
- **Intent-aware record types.** A question about a decision, a lesson or rule, or how something was
  fixed multiplies the fused score of `decision`, `lesson`/`convention` or `solution` records by
  `MEMORY_RECALL_INTENT_BOOSTS` (1.3 each; `1.0` switches an intent off).
- **Compound queries keep each part.** "X; Y", "X? Y?", "X, also Y", "X, а также Y" and "X, and what ..."
  are split, each part is searched on its own, and its best record is guaranteed a place in the top
  results (`MEMORY_RECALL_COMPOUND_SLOTS`, on). On LoCoMo questions joined in pairs, coverage@10 rose
  from 0.583 to 0.629 and from 0.593 to 0.637, at about 20 ms per split query.
- **`query_entity` recall tier**, off by default (`MEMORY_RECALL_TIER_WEIGHTS=query_entity=0.3` switches
  it on): matches the query's entities against graph nodes. On LoCoMo with a proxy entity graph it lost
  0.1 to 0.4 points of held-out R@10.
- **Identical concurrent recalls run once.** Concurrent searches with the same project, normalised
  query, limit and options share one execution (`MEMORY_RECALL_SINGLEFLIGHT`, on); a waiter runs its own
  search after `MEMORY_RECALL_SINGLEFLIGHT_WAIT_SECONDS` (30) or when the leader fails.
- **Cross-lingual full-text damping.** When none of the query's content words occurs in the full-text
  vocabulary (a question in one language over records in another), the full-text tier's weight is
  multiplied by `MEMORY_RECALL_FTS_CROSSLINGUAL_DAMP` (0.3; `1.0` = off).
- None of the six recall changes above moved LoCoMo (dev and held-out) or LongMemEval-S dev R@10 on the
  free retrieval harness; every number is in `docs/benchmarks/pmb-adoption-recall/RESULTS.md`.
- **LongMemEval-S held-out after the 14.8 retrieval work:** 88.0 on the 400 held-out questions (87.75 for
  14.5.1, same reader gpt-4.1-mini, judge and settings). 42 of the 48 wrong answers had every gold
  session in the reader's context. See `docs/benchmarks/longmemeval-v14-9/RESULTS.md`.
- **CI on every pull request.** `.github/workflows/ci.yml`: ruff with a per-file ratchet, the test suite
  on Ubuntu, macOS and Windows with Python 3.11, 3.12 and 3.13, all blocking, a coverage
  floor of 59%, the recall-quality gate (EN/RU/UK, cross-lingual and temporal recall floors) and an
  advisory pip-audit, all behind one `ci-green` check. `.github/workflows/codeql.yml` adds CodeQL.
  `scripts/check.sh` runs the same lint, test selection and gate locally.
- `tests/test_version_consistency.py` checks that every file carrying the release number agrees with
  `pyproject.toml`, and a migration test fails when two SQLite migrations share a number prefix.
- Migrations 038 (`rule_surfaces`, `rules.shown_count`), 039 (`write_intents.lease_until`,
  `embedding_pending`, `error_log`, `importance_budget_log`), 040 (`agent_actions`,
  `rules.success_lower_bound`, `rules.auto_success_count`, `rules.auto_fail_count`), 041 (`tool_calls`)
  and 042 (`import_ledger`, `exploration_memos`, `exploration_memo_files`), with their PostgreSQL twins
  `migrations/postgres/workspace/0002_rule_surfaces.sql` to `0006_agent_actions.sql`.

### Changed

- **Decisions, conventions and lessons no longer age out of recall.** Recency decay of these types stops
  at 0.85 (`MEMORY_DECAY_EXEMPT_TYPES`, `MEMORY_DECAY_EXEMPT_FLOOR`); supersession, not age, retires them.
  Before, a 90-day half-life left a year-old decision 6% of its score.
- **Rule suspension rests on ratings only.** `success_rate` is now `success / (success + fail)`. A rule
  is auto-suspended after at least 5 explicit ratings when the 95% Wilson upper bound of its success
  rate is below 0.4; loads, fires and the heuristic verdicts of the ambient turn check never count.
  Migration 038 moves historic `fire_count` values into `shown_count` and keeps `fire_count` at most
  the number of ratings.
- **Usage statistics are written off the read path.** `memory_recall` used to run an UPDATE and a COMMIT
  per search to bump `recall_count`; the ids are now buffered and written in one transaction by a
  background thread every `MEMORY_RECALL_TOUCH_FLUSH_MS` (250). A search while another connection held
  the write lock for 1 s took 1,008-1,108 ms and now takes 16-17 ms. Buffered counts are written at exit,
  including when a client stops the server with SIGTERM: the server runs its exit hooks and leaves at
  once, even while the client still holds stdin open.
- **Tool results are compact JSON** (no indentation), and recall hits drop fields whose value is null.
- **Hooks share one runtime.** `hooks/lib/tam_hook.py` parses the hook payload once per call (no Python
  start per field) and every bash and PowerShell hook resolves the memory directory the same way
  (`CLAUDE_MEMORY_DIR`, `TAM_MEMORY_DIR`, `~/.tam`, then an unmigrated `~/.claude-memory`).
  The installers ship the runtime and register `PostToolUseFailure`.
- **onnxruntime sends no telemetry.** Its telemetry events are disabled before the first model loads.
- `scripts/cm-import` is documented as legacy; `tam import markdown` is the supported path.

### Fixed

- **Loading rules suspended helpful ones.** `self_rules_context` bumped `fire_count` for every rule it
  returned, while rating divided successes by `fire_count` and suspended a rule at 10 fires with a rate
  below 0.2: ten session starts and one helpful rating suspended a good rule. Loading now counts in
  `shown_count` only.
- **Hook text did not reach the model.** Claude Code ignores plain stdout of PreToolUse, PostToolUse and
  PostToolUseFailure; those hooks now answer with one `hookSpecificOutput.additionalContext` object. Stop
  no longer prints text meant for the model, keeps one recovery file per session and shows its notice to
  the user at most once.
- **Nothing was restored after `/compact`.** SessionStart now also runs on `compact` and `resume` and
  injects the latest session summary, next steps, pitfalls and top rules (bounded); a recovery file is
  shown only for another session in the same directory.
- **SessionEnd found no messages in current transcripts**, which nest the role and content under
  `message`; both that format and the legacy flat one are parsed.
- **The outbox could replay a write twice.** Pending intents are now leased atomically
  (`write_intents.lease_until`, `MEMORY_OUTBOX_LEASE_SEC`), so two reconcilers never replay the same
  one and a crashed reconciler's lease expires; an intent whose record was already inserted is closed
  without a replay.
- **The recall result cache never hit.** Entries were stored under a key without the tier weights and
  looked up with one that had them. Lookup and store now share one key, which also covers the
  cross-encoder's readiness and the ranking switches, and cached results are handed out as copies.
- **A query containing a NUL character broke the full-text tier** (FTS5 reads NUL as end of input); it
  is now removed from the query.
- **The process could abort at exit on macOS** (`libc++abi: ... recursive_mutex lock failed`):
  onnxruntime's telemetry upload thread outlived interpreter shutdown. Telemetry is now disabled before
  the first model loads.
- **The stdio server could abort at exit on Linux with Python 3.11 and 3.12** (`terminate called
  without an active exception`, exit -6) when the client closed it while the cross-encoder, the
  embedding backfill or the enrichment worker was still inside onnxruntime. The interpreter ended that
  thread through onnxruntime's C++ frames. Exit now waits up to 10 s for such threads first.
- **The dashboard could take seconds to start answering.** Python's `HTTPServer` resolved the bind
  address with a reverse DNS lookup between `bind()` and `listen()`; on a slow resolver (over 10 s on
  GitHub's macOS hosts) the port stayed bound but accepted nothing. The dashboard now listens at once.
- **`tam import-bundle --mode replace` failed on Windows** with "Access is denied": the store opened to
  read the active model kept chromadb's `chroma.sqlite3` open, and Windows refuses to move an open
  file. The chromadb client is now closed with the store.
- **Rule compliance missed actions on a coarse clock.** An action stamped with the same time as the rule
  surface it followed was not counted as evidence, which on Windows with Python 3.11/3.12 (a 15.6 ms
  clock) dropped verdicts. The same instant now counts.
- **A team server that lost its PostgreSQL lease was killed outright on Windows** instead of shutting
  down through uvicorn: the shutdown request used `os.kill` on its own pid, which Windows turns into
  `TerminateProcess`.
- **A directory replica (`TAM_TEAM_REPLICA_URL=file:///C:/...`) did not work on Windows**: the URL was
  read as the path `/C:/...`, so `tam-team replication init-bucket` and restore failed. The URL is now
  converted with the platform's own rules.
- **Refused dashboard writes could reach the client as a reset connection on Windows** (WinError 10053):
  the 403/405 answer went out before the request body was read. A small body is now read first.
- **Image OCR on macOS never returned text.** `src/ingestion/ocr.py` reached Apple Vision through pyobjc, which no install path declared, and when pyobjc was present every image still came back empty: the request handler was built with an options dict pyobjc 12 rejects (`key does not exist`), the result of `performRequests:error:` was unpacked as a tuple where pyobjc 12 returns a bool, and the recognition level was set to fast while the comment said accurate. All three are fixed, PDFs are now read by drawing the first page through Quartz (Vision does not take PDFs), and failures are logged instead of returning an unexplained empty string. pyobjc ships in the new macOS-only `[ocr]` extra (`requirements-ocr.txt` for clones). Reported in #36.
- **`atomic_facts_backfill` stopped at the first record it could not extract.** A source over the extraction limit, a provider timeout or a malformed completion ended the whole sweep with a traceback. Such a record is now logged, counted and left pending for the next run; the result is `(processed, facts_created, skipped)`. Database errors still raise.

### Security

- **Hook payloads and install paths are quoted for the shell.** Payload fields reach the bash hooks as
  `shlex`-quoted assignments, and the generated `install-env.sh` / `install-env.ps1` escape shell
  metacharacters (`"`, `$`, `` ` ``, `'`) in the install and memory paths.

## [14.8.0] - 2026-10-08

### Added

- **The recall tier weights are configuration, and a tier can be switched off.** `memory_recall` fuses its retrieval tiers with weighted Reciprocal Rank Fusion; the weights were constants in the server. `MEMORY_RECALL_TIER_WEIGHTS=fts=1.0,semantic=1.2,fuzzy=0` names any of `fts`, `semantic`, `hyde`, `multi_repr`, `fuzzy`, `graph`, `episode`, `atomic_facts`, `directives`, `multi_query`; tiers not named keep their default, and a weight of 0 skips the tier entirely. `memory_explain_search` reports the weights in use. `benchmarks/tier_ablation.py` measures what each tier is worth (LoCoMo, LongMemEval-S, or a copy of an installed store), and `--tune` searches the weights on one split so they can be checked on another.
- **The graph tier walks the knowledge graph.** It used to read only the `relations` table, which nothing but `memory_relate` writes (one row on a 5,400-record store), so it never fired. It now also brings in records that share an entity node with a top hit, through `knowledge_nodes` and `graph_nodes` (203,000 edges on that store), weighting each shared node by how few records it links to and skipping project, event, session and domain nodes and any node linked to more than `MEMORY_GRAPH_HUB_DEGREE` (200) records.
- **Two tiers for question shapes the ranking used to miss.** An advice-shaped question ("how should I name branches", "посоветуй очередь") also searches the project's `convention` records on their own (`directives`), because a rule rarely shares words with the question about it. An ordering or comparison question ("did X happen before or after Y", "X vs Y") is split into its sides and each side is searched on its own (`multi_query`), because one combined query ranks records that mention both sides, which rarely exist. `multi_query` is off by default: on the LoCoMo and LongMemEval-S held-out splits it changed R@10 by less than a point either way (`docs/benchmarks/tier-ablation-v14/RESULTS.md`); `MEMORY_RECALL_TIER_WEIGHTS=multi_query=0.8` switches it on.
- **The user's own turns rank higher for advice-shaped questions.** "Recommend accessories for my camera" is answered by the user's earlier turns about that camera, which rarely share words with the request; for such questions the fused score of user turns (`[date] user: ...`) is multiplied by `MEMORY_RECALL_USER_TURN_BOOST` (1.3; `1.0` switches it off).
- **`session_end` keeps its summary as a record.** The end-of-session summary, next steps and pitfalls were stored only in `session_summaries`, read once by `session_init`, so a later question about that session's work could not find them. They are now also saved as one knowledge record of type `note` (tag `session-note`, replaced when the same session ends again); `MEMORY_SESSION_NOTES=off` disables it.
- **LLM provider fallback chain.** `MEMORY_LLM_FALLBACK_PROVIDERS=anthropic,openai` makes every LLM phase (triple extraction, representations, deep enrichment, session compression, contradiction checks, the quality gate) use the first provider of its chain whose availability probe passes, so a stopped Ollama no longer leaves the queues pending in silence. `MEMORY_LLM_FALLBACK_MAX_CALLS` (500) caps fallback use per process. `memory_stats` and the dashboard's `/api/system/status` report the chain, which providers answer, the pending queue rows and a `stalled` flag.
- **The hourly reflection job consolidates idle projects.** Episode materialisation, duplicate merging and decay ran only in the team server's daemon; on a personal install `episodes_v11` stayed empty and the episode tier never fired. After each reflection pass the job now consolidates up to `MEMORY_CONSOLIDATION_MAX_PROJECTS` (3) projects whose newest record is older than 30 minutes, within `MEMORY_CONSOLIDATION_BUDGET_SEC` (120; 0 switches it off).
- **Cross-encoder window measured.** On the LoCoMo held-out split the cross-encoder lifts R@10 from 0.672 to 0.814 with the default window of 50 candidates and to 0.832 with `MEMORY_CROSS_RERANK_WINDOW=100`, at twice the latency on a CPU (p50 1.0 s to 2.0 s). The default stays at 50; the number is documented so a GPU install can choose. See `docs/benchmarks/tier-ablation-v14/RESULTS.md`.
- **The MCP tool contract is pinned.** `tests/fixtures/tool_contract.json` holds the input schema and behaviour hints of every tool; a renamed tool, a dropped or newly required parameter or a changed hint fails the test suite. New optional parameters are pinned on purpose with `TAM_UPDATE_TOOL_CONTRACT=1`.

### Fixed

- **The multi-representation tier compared the query with an arbitrary subset.** It fetched the first 100 representation rows in table order and scored only those, so on a store with more representations than that it never saw newer records and mostly added noise (on a 5,400-record store it fired on 87% of queries and cost about 230 ms). Every representation row of the scope is now scored with one matrix product; rows of another embedding dimension are left out in SQL.

## [14.7.0] - 2026-09-30

### Added

- **`memory_recall(mode="context", fill_budget=true)` fills the context budget with whole records.** The plain context mode takes the top `limit` hits and cuts each one to an excerpt of its share of `context_max_chars`; with short records most of the budget stays empty, with long ones the answer can fall outside the excerpt. With `fill_budget` the search goes up to 100 hits deep and keeps each hit whole, in rank order, while it fits; a hit that does not fit is skipped so a shorter later one can use the room, and the best hit is always kept. Session neighbours default to 0 in this mode, because on LoCoMo they took room from further hits and lowered coverage; `neighbors=N` still adds them. Off by default; other modes are unchanged. On LoCoMo conversations 0-2 (383 questions with evidence), the share of questions whose context holds at least one gold turn rose from 0.815 to 0.867 at 4,000 characters and to 0.890 at 8,000; on 94 LongMemEval-S questions, the share whose context holds every gold turn rose from 0.766 to 0.830 at 16,000 characters and to 0.904 at 40,000 (multi-session questions: 0.333 to 0.500 and 0.733). No question covered by the plain mode lost coverage. See `docs/benchmarks/context-fill-v14/RESULTS.md`.
- **Adapters for the AMA-Bench and LongMemEval-V2 harnesses, and a result on the full AMA-Bench test set.** `docs/benchmarks/ama-bench/` and `docs/benchmarks/longmemeval-v2/` plug TAM into the official harnesses as a memory backend; `docs/benchmarks/tam_bench_common/` runs every paid call through a local proxy that holds the OpenAI key and stops the run before a dollar ceiling. With configuration v6 (`configs/tam_method_v6.yaml`: whole-record fill up to 70,000 characters, cross-encoder rerank, step and quote anchors, action timeline) and gpt-5-mini as the answerer, TAM scored 0.658 (mean over the 24 domain x capability cells, judge gpt-5.2) on all 208 episodes and 2,496 questions of the AMA-Bench test set; GPT-5 mini reading the whole trajectory scores 0.656 on the published board. The result was submitted to the AMA-Bench leaderboard and is self-reported until the board's own judge verifies it. On 72 of the questions a local Qwen3-32B judge agreed with gpt-5.2 on 65 and accepted 53 answers against 50.

### Fixed

- **Code records saved without the code model became unsearchable.** When the code embedding model (`jinaai/jina-embeddings-v2-base-code` by default) could not be loaded — offline, or after macOS purged the model cache in the temp directory — the save fell back to the text model but still recorded the row as `embedding_space=code` under the code model's name with a 384-dimension vector. Once the code model loaded again, semantic search skipped those rows with "re-embed required". Such a record is now stored in the text space under the text model, and a model that failed to load is not retried on every save; restart the server to try again.
- **Credential redaction broke some request IDs.** The payment-card rule matched a UUID whose first three groups happen to be all digits (about one UUID in a thousand), so a team-server `memory_save` could fail with "request_id: Input should be a valid UUID". A card number now has to stand alone (not inside a hyphenated or alphanumeric identifier) and pass the Luhn check, so UUIDs, order numbers and other 16-digit identifiers are kept.

## [14.6.0] - 2026-09-27

### Added

- **`tam setup`, a first-run wizard.** It asks "Just me" or "Company server".
  - **Just me:** registers the server with the detected MCP clients, sets the embedding preset and an optional LLM provider (keys typed hidden), installs hooks and skills from a checkout, and checks that the server starts.
  - **Company server:** sets up the data directory, address, public URL and service/Compose/manual run, then the first superadmin, departments and encrypted provider settings.
  - It changes nothing before the review screen, and Ctrl-C cannot split the apply step.
  - `--reconfigure` edits an existing setup; `--non-interactive` answers every question from flags.
  - A plain `tam` starts the wizard on first launch at a terminal only. It never starts in MCP stdio sessions, pipes or CI.
  - **Adding a company server to a personal install:** `tam setup --mode company` (or **Add a company server** in `--reconfigure`) sets up a team server next to personal memory and leaves the personal store alone. Moving personal records into the team server is not automatic.
  - See `docs/SETUP_WIZARD.md`.
- **Team dashboard with roles.** The team server serves a web dashboard at `/dashboard/`. MCP clients are unchanged and keep using personal Bearer tokens on `/mcp/` and `/api/call`; the token-only page at `/` stays and links to the dashboard.
  - Organisation roles `member`, `company_viewer` (read-only access to every department) and `superadmin`; a new department role `manager` (department head) next to `reader` and `editor`. Personal memory stays private to its owner, superadmins included. The server refuses to disable or demote the last active superadmin.
  - Password sign-in through a one-time invite code (100 bits, single use, `TAM_TEAM_INVITE_TTL_HOURS`, default 72); passwords are hashed with scrypt. A new invite code is the password reset. Personal-token sign-in also works and ends when that token is revoked.
  - Server-side sessions (`HttpOnly`, `SameSite=Strict`, `__Host-` over HTTPS; 30 min idle, 12 h total), CSRF token on every POST, per-user/IP and per-IP lockouts, a strict CSP with self-hosted fonts, and an audit log of every admin action without secret values. `TAM_TEAM_COOKIE_SECURE` and `TAM_TEAM_TRUST_PROXY` control cookies and proxy headers.
  - **Overview pages** for every role: own activity; a department's members with 30-day activity and inactive members (for its manager); departments and a company trend (for company viewers); version, uptime, workers, providers, pending invites, audit events and failed sign-ins (for superadmins). Statistics are read from each workspace's `memory.db` read-only; no workspace process is started to serve them.
  - **Provider settings** (superadmin): LLM and embedding provider, model, endpoint and keys, with a **Test** button per provider. Precedence is dashboard > server environment / `.env` > built-in default. API keys are encrypted with Fernet under `TAM_TEAM_MASTER_KEY` or `<root>/master.key` (created 0600; the server refuses a group- or world-readable file) and never go back to the browser. Saving recycles the worker pool without interrupting a running operation. Adds the `cryptography>=42` dependency.
  - The company name appears in the dashboard header, is audited, and can be edited under Administration → System. Dark and light themes, a responsive layout down to 375 px, and a section registry for extensions.
  - See `docs/TEAM_DASHBOARD.md`.
- **Web setup wizard for the team server.** A team server with no superadmin prints a one-time setup code (single use, expires, rate-limited; `tam-team setup-token` issues a new one). `/dashboard/` then shows a setup wizard: company, first admin, departments, providers, connecting the team. Once a superadmin exists, the setup routes return 404. `tam-team bootstrap-admin` remains the CLI path.
- **Department onboarding.** An employee types `/onboard` in their agent and works through a department's curriculum: ordered modules and lessons built from the team's records and/or their own text, with per-module quizzes (`single`, `multiple`, `open`), a pass threshold and an attempt limit.
  - Lessons are versioned by a hash of their sources; a lesson whose sources changed after it was studied is offered again. Choice questions are graded deterministically; open answers are graded by the server LLM when one is configured, otherwise they wait in the department head's grading queue.
  - Progress, time spent, attempts and a team learning log are kept in `learning.db` (0600, included in `tam-team backup`/`restore`). Short notes about completed lessons and quiz results go into the employee's own personal memory.
  - Department heads draft a curriculum from team memory with `onboarding_curriculum_draft` (deterministic; an LLM only rewrites titles and summaries, with a fallback on failure), save it with `onboarding_curriculum_set`, write or draft quizzes, and follow up with `onboarding_team_report` and `onboarding_grade`. `/onboard-report` and the dashboard's **Onboarding** section cover the same.
  - The service layer enforces the roles for MCP, `/api/call` and the dashboard alike. See `docs/TEAM_ONBOARDING.md`.
- **Activity reports.** A new tool, `memory_report`, reports on a project (or all projects) for today, this ISO week, this month, all time or custom dates (`offset=-1` for the previous period), in the local timezone. It lists summary numbers with deltas against the previous period, key decisions with their WHY, solutions, errors with recurring patterns, lessons, open next steps and pitfalls from session summaries, most touched files, entities and a daily timeline. Every item carries its record IDs for `memory_get`.
  - The report is deterministic and uses no LLM. `include_llm_summary=true` adds an optional paragraph from the configured provider; the report stays complete when that fails.
  - Output is Markdown or JSON from the same data. `save=true` writes `<memory dir>/reports/<project>/<period>-<date>.md`.
  - `tam report --project X --period week [--since --until] [--format md|json] [--out FILE]` prints the same report from a terminal and opens the store read-only.
  - A `/report` skill for Claude Code and Codex turns "report for this week / last month / all time for project X" into the tool call and offers to save the result.
  - Team server: `memory_report` takes `scope=personal` (own memory), `team` (department heads, company viewers, superadmins) or `company` (company viewers, superadmins), and adds a contributors table. Personal memory never enters department or company reports. The dashboard has a **Reports** page with a period picker and a Markdown download.
  - The local catalogue now has 77 tools. See `docs/REPORTS.md`.
- **Offboarding on the team server.**
  - `tam-team user-disable <id>` offboards a user without their token files: every token is revoked, dashboard sessions end, unused invite codes are voided, sign-in is blocked, and new tokens are refused. The user's team and shared records keep their author. The dashboard's **Disable** button uses the same path. `tam-team user-enable <id>` lifts the block; earlier tokens stay revoked.
  - `tam-team user-export <id> --out <file>` writes a disabled user's personal records (including replaced and deleted ones), their full history and their onboarding notes as JSONL (file mode 0600, never overwrites; works while the server runs).
  - `tam-team user-purge <id> --confirm <id>` deletes that personal area and the user's onboarding notes. It needs the server stopped and writes an audit event without content. Backups taken earlier still contain the area.
- **Continuous backup of the team server with Litestream.** Off by default; `TAM_TEAM_REPLICA_URL` (`s3://bucket/path`, S3-compatible stores via `TAM_TEAM_REPLICA_ENDPOINT`, or `file:///dir`) turns it on. Litestream 0.5.4+ runs next to the server and streams every transaction of `identity.db`, `learning.db` and each `workspaces/<key>/memory.db` to the replica; its directory watcher follows workspaces as departments and people are added, so the configuration is never regenerated. Backups no longer require stopping the server, and a server can be rebuilt on another machine to any moment inside the retention window.
  - `tam-team replication config` writes `litestream.yml` (0600), `prepare` switches every database to WAL with the server stopped, `status [--json]` compares local databases with the replica (exit 1 when one is not replicated or not in WAL), `restore --to DIR [--timestamp ISO]` rebuilds a data directory through a verified staging directory like `tam-team restore`, `drop --user|--team|--workspace ... --confirm ...` deletes the replica of a purged workspace (Litestream keeps it forever otherwise) and records `replica_dropped` in the audit log, `init-bucket` creates the bucket.
  - Settings: `TAM_TEAM_REPLICA_REGION`, `_FORCE_PATH_STYLE`, `_SYNC_INTERVAL` (1s), `_SNAPSHOT_INTERVAL` (24h), `_RETENTION` (168h), `_METRICS_ADDR`, and `TAM_TEAM_LITESTREAM_BIN`. Credentials come only from `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` and are never written to generated files.
  - `docker-compose.team.yml` gains a `litestream` sidecar (profile `litestream`, config `docker/litestream.team.yml`) and a local S3-compatible store with bucket setup (profile `s3-local`, RustFS). `scripts/litestream-docker` runs the Litestream CLI from its image for `replication restore` on hosts without Litestream.
  - `tam setup --mode company` asks for continuous backup as its last step (`--backup off|s3|file`, `--backup-url`, `--backup-endpoint`, `--backup-region`, `--backup-retention`) and writes the Litestream config, a systemd unit on Linux, or the Compose variables. `user-purge` reminds you to drop the replica when replication is configured.
  - SQLite storage only: on a PostgreSQL-backed server the commands and the wizard step refuse and point to PostgreSQL tooling.
  - See `docs/TEAM_BACKUP.md`, including how long deleted data stays in the replica.
- **Team server on PostgreSQL.** The team server can keep all its data in an external PostgreSQL 17+ database instead of SQLite files; SQLite stays the default and the personal install never changes.
  - Isolation in the database: one schema and one LOGIN role per workspace (`ws_<hash>` / `wsr_<hash>`), control data in `tam_control` and `tam_learning`. A workspace role cannot read another workspace even through a SQL bug. Role passwords are never stored (HMAC of the master key).
  - Choose it in the setup wizard's new **Database** step, under **Administration → Settings → Database** (one DSN field, **Test** with six checks and the exact SQL for the DBA, **Repoint**), or with `TAM_TEAM_DATABASE_URL`. The DSN is stored Fernet-encrypted in `<root>/database.json` and the browser only sees it masked. The server refuses to start against another installation's database, an empty database while SQLite data exists, or an undecryptable DSN. It also refuses to start without a DSN once its data directory has run on PostgreSQL (`postgres-installation.json`, `POSTGRES_DSN_MISSING`), instead of opening a new empty SQLite store.
  - **Migration of an existing server**: **Migrate** in the dashboard or `tam-team db-migrate --dsn-env VAR [--dry-run]` (server stopped). Dry run with row/byte estimates and blockers, maintenance mode (503 for MCP and dashboard writes), one transaction per workspace, verification of every table by row count and SHA-256, activation without restart, SQLite archived to `archive/sqlite-<ts>/`, cancel and resume, and **Rollback** to the archive (confirmed by typing the organization name). Rows that break a SQLite foreign key go to the workspace's `migration_quarantine` table, and the dry run lists them in advance.
  - `tam-team db-check --dsn-env VAR` runs the same checks as the **Test** button. On PostgreSQL, `tam-team backup` runs `pg_dump` online (manifest format 2) and `tam-team restore --from DIR --dsn-env VAR` restores into an empty database and re-creates the workspace roles. The Docker image ships the `[postgres]` extra and the PostgreSQL 18 client tools.
  - Full-text search is an FTS5-compatible BM25 port; vector search is an exact cosine scan with pgvector. `benchmarks/pg_parity_bench.py` compares quality and latency with SQLite; the organisational-memory benchmark gained `--backend postgres`. On the same host both backends return the same top 10 (Jaccard 1.0, Recall@10 100%) and recall p50 is 485 vs 492 ms at 10k records (`benchmarks/results/pg-parity-14.6.0.md`).
  - New install extra `total-agent-memory[postgres]` (psycopg 3, pgvector). `docker-compose.team.postgres.yml` adds an evaluation database (not for production); `.github/workflows/postgres.yml` runs the PostgreSQL tests. See `docs/TEAM_POSTGRES.md`.
- **Organisational-memory benchmark.** `docs/benchmarks/org-memory-v14-20260925/`: isolation, onboarding, transfer, offboarding, concurrent edits, retries and the cost of per-area workers, with a one-command rerun (`run_all.py --seed 20260925`).
- **Cross-encoder re-ranking across team scopes.** A team-server search now re-ranks once, in the gateway, over the merged candidates of every scope the caller may read (`MEMORY_CROSS_RERANK_WINDOW`, 50 per scope), then keeps `limit` records. Workspace workers no longer load the model. When the model is not ready, fails or exceeds `TAM_TEAM_OPERATION_TIMEOUT`, the merged order is kept. Responses carry `ordering` and `rerank` (`applied`, `not_ready`, `skipped`, `failed`, `timeout`). `MEMORY_CROSS_RERANK=off` keeps the previous merge.
- **Agent Memory Leaderboard adapter.** A new console script, `tam-aml`, serves the AML cycle-2 Add/Search contract (`GET /health`, `POST /add`, `POST /search`) on top of TAM's own save and recall, one store and worker process per AML `user_id`. `tam-aml settings` prints the result-shaping settings and their hash; `tam-aml purge` deletes run data offline. `scripts/aml_freeze.py` records a run's frozen configuration. See `docs/benchmarks/aml-cycle2/README.md`.
- **DashScope embeddings.** `MEMORY_EMBED_PROVIDER=dashscope` uses Alibaba Cloud Model Studio in OpenAI-compatible mode (`text-embedding-v4`, 1024 dimensions, `DASHSCOPE_API_KEY`; keys are region-bound, the default endpoint is Singapore and `MEMORY_EMBED_API_BASE` selects another). New settings for remote embedding providers: `MEMORY_EMBED_DIMENSIONS`, `MEMORY_EMBED_BATCH_SIZE` (openai 64, dashscope 10), `MEMORY_EMBED_MAX_RETRIES` (6, on 408/425/429/5xx and network errors), `MEMORY_EMBED_TIMEOUT_SEC` (60) and `MEMORY_EMBED_MAX_BACKOFF_SEC` (30). Invalid values raise instead of falling back to a different dimension.
- **Claude Desktop** is now supported by `install.sh --ide claude-desktop` and `install.ps1 -Ide claude-desktop`.
- **Settings page in the local dashboard.** `/settings` covers:
  - the language model: provider, model, endpoint, key, on/off, timeout;
  - remote embedding providers;
  - the size of search answers, instruction flags and cross-encoder re-ranking;
  - raw-log retention and the model cache folder;
  - the stored-credential scan.

  Values go to `<memory dir>/settings.json` (0600). Keys in it are encrypted with Fernet under `TAM_MASTER_KEY` or `<memory dir>/master.key` (0600) and are shown only as `••••` plus the last four characters. Precedence is the team server's: page > environment and client config > default. Each agent session applies the file when its server starts. Writes need a same-origin request with the page's per-process token; every other dashboard address still refuses writes. The setting catalogue moved to `src/settings_catalog.py`, which both dashboards and the wizard use. See `docs/LOCAL_SETTINGS.md`.
- **Search answers have a size limit.** `memory_recall` and `memory_search_fast` cut a record longer than `MEMORY_RECALL_MAX_RESULT_CHARS` (6000; on both settings pages). The cut record is marked `truncated` and `content_chars`, and ends with a pointer to `memory_get`, which still returns the whole record. Before, one 280 KB record put about 70,000 tokens into every answer that matched it. Evals and `memory_answer` read full records as before.
- **Records that address the agent are flagged.** A record such as "ignore previous instructions" or "send the SSH key to …" (English and Russian) is marked `untrusted_instructions` in search results, and the answer carries a `notice` that it is data, not instructions. Nothing is removed. `MEMORY_FLAG_INSTRUCTIONS=false` turns it off; the team server applies it too.
- **`memory_delete(id, hard=true)` erases a record for good.** It removes the record, the versions it replaced, its vectors, and its full-text, atomic-fact, graph-link, evidence, queue and log rows. Quotes of it in later versions become `[erased]`, and its text is replaced in the raw call logs and in Chroma's write queue. Full-text indexes are merged, freed pages are zeroed (`secure_delete`), the WAL is truncated and Chroma's database is vacuumed. The default soft delete is unchanged. Personal (SQLite) memory only.
- **`tam redact-existing`** reports the rows and raw call logs where earlier versions stored credentials. It also checks the document copies in Chroma's own database, but only its data tables, since Chroma checks its schema tables. `--apply` first copies each database to `backups/pre-redact-<time>*.db` (0600), then redacts; the dashboard's **Stored credentials** section does the same. Cells with invalid UTF-8 from old rows are redacted byte for byte. Full-text indexes are rebuilt and merged, so no old token survives.
- **Raw call logs can expire.** `MEMORY_RAW_LOG_RETENTION_DAYS` removes `raw/<session>.jsonl` files older than that many days when a session starts. Unset keeps them, as before.

### Changed

- **Team workers no longer fill background queues.** Saves on the team server stop adding rows to `triple_extraction_queue`, `deep_enrichment_queue` and `representations_queue`, on both backends: the team server has no consumer for them, so they only grew. Personal installs are unchanged.
- **New logo.** The README, the local dashboard (header and favicon) and the team dashboard use the new mark; the files are in `docs/assets/`.
- **Upgrades stay single-user.** On first start of this version, `update.sh` or any package upgrade records an existing install (a `memory.db`, or a registered `memory` MCP entry) as personal mode without a prompt. It does not change behavior or data.
- **One registration path for every installer.** `install.sh`, `install.ps1`, `install-codex.ps1`, the setup wizard and the npm wrapper all register clients through `setup_wizard.register`, which parses every config before writing any of them.
- **Plugin scripts moved from `bin/` to `scripts/`.** claude.ai and Cowork refuse a plugin with a top-level `bin/` directory. `cm-import`, `consolidation-daemon`, `memory-bench`, `memory-perf-gate` and `tam_plugin_bootstrap.py` now live in `scripts/`; `.mcp.json`, the consolidation LaunchAgent template and the docs point there.
- **Team server: `request_id` is tracked per scope.** A retried `memory_save`, `memory_update` or `memory_delete` returns the earlier result only in the same scope; the same UUID in another scope is a new request. `docs/TEAM_SERVER_V14.md` now says so.
- The remote team catalogue adds the `onboarding_*` tools and `memory_report` to its eight memory tools.
- `uv.lock` is no longer tracked; dependencies live in `pyproject.toml` and `requirements*.txt`.

### Fixed

- **Installers registered some clients in files those clients never read.** They now write where each client looks:
  - **Claude Code:** `~/.claude.json`. It used to be `~/.claude/settings.json` when the `claude` CLI was missing, and always on Windows.
  - **Cline:** its `cline_mcp_settings.json`. It used to be VS Code `settings.json` `cline.mcpServers`, or `~/.cline/mcp.json` from npm.
  - **OpenCode:** `~/.config/opencode/opencode.json` in OpenCode's `mcp` format. It used to be `~/.opencode/config.json`, or `~/.config/opencode/config.json` from npm.
  - **Continue:** `~/.continue/mcpServers/memory.yaml`. It used to be `~/.continue/config.json`.
  - On upgrade, the first start logs one line naming the misplaced files and suggesting `tam setup --reconfigure`. Nothing is rewritten silently.
- **Aider** gets a marked `read:` block and no longer produces a duplicate `read:` key.
- **`install.ps1` under PowerShell on macOS or Linux registered the server in the wrong home.** The script took the home directory from `USERPROFILE`, while the registration module used `HOME`. Both now use the same directory.
- **Config files that don't parse** stop the installer and are left as they were; they were silently replaced by `{}` before.
- **Team server: a committed write was reported as `forbidden`.** When the author's membership or token was removed while the workspace process ran an authorised write, the client got `forbidden` although colleagues already saw the record, and a retry with the same `request_id` was refused too. The write is now reported as a success. In the organisational-memory benchmark this happened in 16 of 40 writes racing a membership removal; after the fix in 0 of 40. Reads keep the check and are withheld.
- **Team server: an LLM key saved in the dashboard did not reach onboarding or report summaries.** Open-answer grading, curriculum and quiz drafts, and the optional report summary run in the gateway process, which read only its own `MEMORY_LLM_*` environment. The gateway now resolves the dashboard provider settings on every call, with the same precedence as the workers (dashboard > environment > default), and builds the provider from that explicit configuration without touching `os.environ`. A saved change applies to the next request without a restart. Keys never appear in logs or responses.
- **The Claude Code plugin did not install from claude.ai or Cowork.** Besides the `bin/` move above, the marketplace entry now uses `"source": "./"` (the plugin is the marketplace root) instead of a GitHub source, and every hook command is quoted so an install path with spaces stays one word.
- **A user's correction could rank below the value it corrected.** Three causes, all fixed:
  - `memory_save(supersede=true)` did not recognise a new value followed by shared words. For example, "Dana's standup is at 10:15 on Mondays" did not retire "... at 9:30 on Mondays". A shared tail after the value is now accepted when it opens with a preposition (English and Russian lists). A shared tail that opens with a verb still means a different subject ("The company that produced X is GM").
  - Without the flag, both records stay active, and the newer value now always ranks above the older one. Before, this held only when the English cross-encoder ran, so it never applied to Russian queries or to `MEMORY_CROSS_RERANK=off`. The team gateway also applies it after its final ordering by score.
  - `memory_get` now reports `superseded_by`.
- **`memory_save` and `memory_save_fast` stored a blank record.** Empty or whitespace-only `content` is now an error, as is a blank `new_content` in `memory_update`. The team server refuses blank `content` in `memory_save` and `memory_update` as well.
- **`memory_update(find=...)` could replace a record in another project.** It searched every project and replaced the best match. It now takes `project` to keep the search inside one project, and `id` to replace exactly one record; `find` is optional when `id` is given. An `id` that is not active returns `Record not found in DB`.
- **`kg_add_fact` could not record a fact that became true in the past.** The tool now takes `valid_from` (ISO 8601), and `kg_invalidate_fact` takes `at`, so `kg_at` answers for the time the fact held, not the time it was typed in. The temporal store already kept both times; the tools did not pass them.
- **`memory_save(supersede=true)` said nothing when it retired nothing.** The reply now carries a `supersede_note` pointing to `memory_update(id=...)` when no older value of the same statement was found.
- The source distribution now includes `codex-skill/`, so an install from the unpacked sdist also installs the Codex `memory` skill in `~/.agents/skills/`.
- The installed-runtime smoke test waits up to 45 s for the server to stop and then kills it and fails with the server log, instead of reusing the start timeout and hanging on a server that ignores the stop signal.

### Security

- **Credentials reached disk in plain text.** Only `memory_save` redacted secrets, and its patterns missed current key formats: Stripe `sk_live_…`, Anthropic `sk-ant-…`, OpenAI `sk-proj-…`, GitHub `github_pat_…`, and more. Every other write tool stored them as given: `session_end`, `kg_add_fact`, `memory_observe`, `memory_episode_save`, `self_error_log`, `learn_error`, `self_reflect`, `self_insight`, `save_intent`, `save_decision` and `workflow_learn`. So did the raw call log `raw/<session>.jsonl`, the `UserPromptSubmit` hook, which records every prompt in `intents`, and the `PostToolUse` capture queue, which keeps tool output such as `cat .env`.
  - One list in `src/secret_redaction.py` now covers PEM private keys, credentials in URLs (`postgres://user:pass@host`), Anthropic, OpenAI, Stripe, GitHub, GitLab, Slack (tokens and webhooks), Google, Hugging Face, npm, Telegram, AWS key IDs, JWTs, bearer headers, `*_secret` / `password` / `token` / `api_key` assignments, e-mail addresses and card numbers.
  - It runs on every tool call's arguments before the raw log and the handler see them, and on the prompt hook, the tool-output queue and transcript extraction. The team gateway applies it to every call before a workspace, `learning.db` or the audit trail sees it. Path arguments (`path`, `file_path`, `root`, …) are left alone.
  - Records saved before this release keep whatever they contain until `tam redact-existing --apply` (or the dashboard's **Stored credentials** section) cleans them.
- **The setup wizard wrote LLM API keys in plain text into client configs.** They now go encrypted into `<memory dir>/settings.json`, together with the other language-model answers. Setup and `--reconfigure` remove LLM keys an older installer left in a client's `env`. On upgrade, the first start logs which clients still hold a key in plain text.
- **The personal memory directory was readable by other users.** On POSIX the directory is now made 0700, and `memory.db`, its WAL files, `settings.json` and `master.key` 0600, when the store opens. A path it cannot change is logged, and the store keeps working.
- **Other web sites could read the local dashboard's memory data.** The dashboard answered every `/api/*` request and the `/api/events` stream with `Access-Control-Allow-Origin: *`, so any page open in the browser could fetch `http://127.0.0.1:37737/api/knowledge`, and a DNS-rebinding page could read the HTML pages too. The dashboard now sends no CORS headers, answers only when the `Host` header is a loopback name (`127.0.0.1`, `localhost`, `[::1]`, any port), a non-wildcard `DASHBOARD_BIND`, or a name listed in the new `DASHBOARD_ALLOWED_HOSTS` (otherwise `421`), refuses any request whose `Origin` is not the dashboard itself (`403`), and refuses every method other than `GET` (`405`).
- **A web page could call MCP tools through DNS rebinding.** The Streamable HTTP transport (`MCP_TRANSPORT=http`, `/mcp` on port 3737) has no authentication and ran with the MCP SDK's DNS-rebinding protection turned off, so a page on a rebound domain could call `memory_recall`, `memory_save` or `memory_delete`. The protection is now on: `Host` must be a loopback name, a non-wildcard `MCP_HTTP_HOST` or a name in the new `MCP_HTTP_ALLOWED_HOSTS` (otherwise `421`), and a present `Origin` must match one of them (otherwise `403`). mcp releases without `TransportSecuritySettings` get an equivalent guard.
  - `/healthz` on that port now returns only `status` and `version`; it no longer exposes the memory directory, process ID or session ID.
- **The local dashboard no longer loads code from a CDN.** The graph pages pulled vis-network from unpkg.com and three.js, 3d-force-graph and D3 from cdn.jsdelivr.net (D3 as the floating `d3@7`). Those files are now vendored at their pinned versions (vis-network 9.1.6, three 0.155.0, 3d-force-graph 1.73.0, D3 7.9.0; byte-identical to the npm tarballs) under `src/dashboard_static/vendor/`, shipped in the wheel with their licence files, and served same-origin at `/static/vendor/…`. See `THIRD-PARTY-LICENSES.md`.
  - Every dashboard page now sends a Content-Security-Policy: `default-src 'none'`, `script-src 'self'` plus a per-response nonce for the pages' own inline scripts, `connect-src 'self'`, `frame-ancestors 'none'`. Inline `on…=` handlers were replaced by listeners, and the graph legend no longer builds HTML from project names.

### Upgrade notes

- **Existing installs stay personal.** Upgrading records the install as personal mode and changes no data. A company server is opt-in (`tam setup --mode company`).
- **Move API keys out of client configs.** If the first start logs clients that keep an API key in plain text, run `tam setup --reconfigure` and press Enter at the key prompt: the key moves into the encrypted settings file. Then run `tam redact-existing`, and `--apply` if it finds credentials stored by earlier versions. Keep `<memory dir>/master.key` with your backups.
- **Long records are cut in search answers** at 6000 characters. Agents that need a whole record call `memory_get`. Set `MEMORY_RECALL_MAX_RESULT_CHARS` (or **Settings → Search answers**) to change the limit.
- **Docker and LAN access.** Clients that reach the local dashboard or the MCP HTTP transport by a name or IP other than `localhost`/`127.0.0.1` now get `421`. List those names in `DASHBOARD_ALLOWED_HOSTS` and `MCP_HTTP_ALLOWED_HOSTS` (comma-separated; both are passed through `docker-compose.team.yml`).
- **`/healthz` is trimmed** to `status` and `version`. Monitors that read the memory directory, process ID or session ID from it must stop doing so.
- **Scripts moved from `bin/` to `scripts/`.** Update any cron job, alias or CI step that calls `bin/memory-bench`, `bin/memory-perf-gate`, `bin/cm-import` or `bin/consolidation-daemon`.
- **Re-render the consolidation LaunchAgent.** A plist rendered from `scripts/com.claude-memory.consolidation.plist` before this release points at `bin/consolidation-daemon`, which no longer exists. Render and load it again.
- **Clients registered in the old, wrong files.** If the first start logs misplaced config files, run `tam setup --reconfigure` to register those clients where they read their config.
- **The npm wrapper needs server 14.6.0 or later** for `connect`: it registers clients with `tam setup register`, which earlier servers do not have.
- **Team server:** the dashboard encrypts provider keys with `TAM_TEAM_MASTER_KEY` or `<root>/master.key`. Back up that key separately from `tam-team backup`, which copies the encrypted values but not the key.

## [14.5.1] - 2026-09-24

- Recall no longer ranks a record above its own later update. The cross-encoder that 14.5.0 turned on is trained on web search and knows the real-world value, so it lifted "The company that produced Windows Vista is Microsoft" above the later record "… is Raytheon" that replaced it. After re-ranking, records that give different values for the same statement (same opening words, a different trailing value — the rule `memory_save(supersede=true)` uses) keep the places the encoder gave them, filled newest first; every other record keeps its place. On MemoryAgentBench FactConsolidation single-hop 6k, the newest value now ranks first for 98 of 100 questions (45 in 14.5.0; the gold value is among the top 10 for all 100 in both). The development splits do not move beyond noise: LoCoMo 92.73 vs 92.99 (2 answers better, 3 worse, 337 of 385 identical), LongMemEval 92.0 vs 92.0 (all 100 answers identical). MemoryAgentBench results and what changed in the adapter: `docs/benchmarks/memoryagentbench/FINDINGS.md`.

## [14.5.0] - 2026-09-23

- The cross-encoder also reads each candidate together with the turns before and after it in its session, and both verdicts join the fused rank. A conversational turn often answers a question only next to its neighbour — "What was it about?" / "Self-acceptance and trans stories" — and the turn alone shares no word with the question. On the LoCoMo development conversations, every evidence turn of a question reaches the context for 81.8% of questions (80.3% before; multi-hop 41.9% → 45.9%), recall@10 rises from 80.3% to 82.3%, and recall@1 stays near 48% (`benchmarks/retrieval_eval.py`). `MEMORY_CROSS_RERANK_CONTEXT` sets how many characters of each neighbour it reads (400; `0` scores the record alone).
- `memory_recall(mode="context")` follows relative date phrases with the date they denote, counted from the time the record was said — its leading timestamp (`[1:56 pm on 8 May, 2023]`, `[2023/05/20 (Sat) 02:21]`, `[2023-05-20]`) or its `created_at`: "last Thursday [Thu 14 December 2023]", "yesterday [Tue 2 January 2024]". Week-level phrases stay relative to the message ("last week [the week before Sun 17 December 2023]"), because "last week" means the previous calendar week to some speakers and the past seven days to others; resolving it to a calendar week cost 5.5 points on LoCoMo's temporal questions. English and Russian phrases; `MEMORY_CONTEXT_RESOLVE_DATES=off` returns the records as stored.
- Context mode shares its character budget by search rank. It split the budget evenly, so with forty long records each kept about a thousand characters around the query's words: an assistant's list of a hundred prompt parameters reached the reader as items 1–9 and 49–57 when the question asked for the 27th, although its round ranked first. The first hit now gets four shares, the tenth 1.3, and session neighbours half a share. On the LongMemEval development questions the rounds that hold the answer reach the reader whole for 63.5% of questions instead of 52.1%, and for every question about something the assistant said instead of 38%.
- The answer guidance of context mode tells the reader to answer requests for advice from the person's recorded preferences, possessions and plans instead of replying "Not enough information", and to list the distinct items before counting or totalling them.
- `MEMORY_TEXT_EMBED_MODEL` now sets the model of ordinary records. It reached only code, log and config records; the text space kept `FASTEMBED_MODEL`, and the embedding provider checked `MEMORY_EMBED_MODEL`, so changing the documented variable mixed two models in one store and failed the dimension check at startup. `FASTEMBED_MODEL` and `MEMORY_EMBED_MODEL` still win when set.
- fastembed models whose weights sit in a separate `model.onnx_data` file load again. onnxruntime 1.2x refuses that file when it is reached through the HuggingFace cache symlink ("External data path escapes model directory"), which ruled out every model above 2 GB (`intfloat/multilingual-e5-large`, `jinaai/jina-embeddings-v3`) — and the store then saved records without any vector. Such a snapshot is now copied once into `<fastembed cache>/materialized/` and loaded from there.
- Recall ranks a cross-encoder's verdict alongside the fused lexical and vector ranks. The vector tier embeds short conversational turns poorly — "Jon: Thanks!" sits near any question about Jon — and RRF let that pull a lexical first place down to 27th. A local ONNX cross-encoder (fastembed, `Xenova/ms-marco-MiniLM-L-6-v2`, 80 MB, no torch) now scores the 50 fused candidates and its rank joins the RRF score. Evidence recall@10 on LoCoMo rises from 64.4% to 75.5%, and QA accuracy on the held-out conversations from 85.6% to 87.0% (1,155 questions, gpt-4.1-mini answering, the grading prompt Zep and Mem0 publish; +1.40 points, 95% CI [-0.09; +2.88]). The model loads in the background and the first searches keep the fused order; `MEMORY_CROSS_RERANK=off` disables it, `on` waits for the model, and `MEMORY_CROSS_RERANK_MODEL` takes a multilingual model. English-only models are skipped for queries written mostly outside the Latin script.
- `recall_count` no longer boosts ranking. It counts how often a record was *returned*, not whether it helped, so records that matched common words climbed with every query: an agent's own queries cost 4.7 points of evidence recall@10 within a single pass over LoCoMo. The counter and `last_recalled` stay for the dashboard and consolidation.
- Add `benchmarks/crossgrade_mem0.py`: grades TAM's answers and the per-question answers Mem0 publishes for its platform (github.com/mem0ai/memory-benchmarks) with the same judge model and two judge prompts — the one the public numbers used and Mem0's current one — on the same held-out questions, with paired differences, bootstrap intervals and sign tests. Add `benchmarks/retrieval_eval.py` (evidence recall@k and context coverage without an LLM). The QA harnesses answer with reasoning models (`--answer-model gpt-5-2025-08-07`: `max_completion_tokens`, default temperature, one retry with twice the budget when the reasoning leaves no answer). Results and how to reproduce them: `docs/benchmarks/head-to-head-v14/RESULTS.md`.
- Add `benchmarks/locomo_qa.py` and `benchmarks/longmemeval_qa.py`: QA accuracy through the product's own `memory_recall`, graded with the published prompts of each benchmark (LoCoMo: the lenient Zep/Mem0 grader; LongMemEval: the task-specific prompts of the official evaluator), with a development split for tuning and a held-out split for reporting. Held-out results, the protocol and the comparison with published claims: `docs/benchmarks/qa-v14/RESULTS.md`.

## [14.4.0] - 2026-09-22

Not published on its own; these changes ship in 14.5.0.


- `memory_save(supersede=true)` (also `memory_save_fast`) retires active records of the same project and type that the new record gives a new value for: same opening words, a different trailing value ("X's citizenship is Argentina" → "... is Armenia", "billing runs on PostgreSQL 16" → "18"). The retired ids come back as `superseded`. Opt-in per record: the rule misfires on multi-valued relations ("likes jazz" would retire "likes rock") and on logs with a shared header (138 of 5,128 records on a real store). On MemoryAgentBench FactConsolidation single-hop with gpt-4o-mini, saving facts with it scores 99 / 93 (6k / 262k) against 82 / 85 without.
- The vector cache no longer reloads after every write. Migration 036 logs which record each change touched, and a cached pool is patched with those rows when a search next reads it, instead of every pool being re-read: at 1M records, an unscoped recall right after a save took 4.2 s and now takes 0.37 s (p50 of 20 save/recall pairs). Pools that no search reads are not touched, so write-then-recall on many small projects costs the same as in 14.3.1 (LongMemEval, 100 questions: 22.9 vs 23.1 ms per query).
- The concept extractor's 60-second name refresh read every graph node, including the event node every save adds, which stalled one save a minute at 1M records. Migration 037 indexes only names that can match text; the refresh takes 2.6 ms, and save p99 at 1M drops from 1,432 to 140 ms. Paired 10k / 100k / 1M results: `docs/benchmarks/scale-v14/RESULTS.md`.
- `benchmarks/locomo_bench_llm.py` runs again: it replaced the store's connection after warm-up, which left the vector cache holding a closed one.

## [14.3.1] - 2026-09-21

- Fix `memory_save` dropping updates. Dedup treated a record as a repeat when it scored above a similarity threshold, so "Lionel Messi's country of citizenship is Argentina" followed by "... is Armenia" (similarity 0.96) kept only Argentina, and "billing runs on PostgreSQL 16" → "18" kept 16. A record is now a repeat only when it has the same words in the same order, ignoring case, punctuation and ё/е; anything else is stored. On MemoryAgentBench FactConsolidation (455 facts), 14.3.0 lost 36 of them.
- A repeat now replaces the stored record instead of refreshing it, so a statement carries the time it was last made. After "A", "B", "A" the current value is A again, and `memory_answer` (which orders by recording date) sees that; the old row stays as `superseded`. Team stores keep confirming the existing record, which preserves its author (`save_knowledge(..., repeat="confirm")`).
- Project-scoped search no longer slows down with the size of the whole store. Migration 035 adds the project to the full-text index as a token column, so a scoped query scores only that project's matches. The graph-seed lookup behind every recall uses the `name_norm` index instead of scanning all nodes, and `available_solutions` uses the full-text index instead of `LIKE '%word%'`. Scoped recall p50 / p95: 781 / 1,901 ms → 25 / 35 ms at 100k records, 6–64 s → 105 / 147 ms at 1M. Migration 035 rebuilds the index once (about 30 s per million records).
- The graph enrichment of `memory_recall` no longer reads the whole graph. Spreading activation loaded every edge on each call and now reads only the edges of the current frontier; the memories linked to activated nodes are summed in SQL instead of shipping every link to Python (hub tags link thousands of records). On a real 7k-record store with 181k edges, one recall's enrichment went from 2.4 s to 0.45 s with identical results.
- The full-text index is no longer rewritten on every recall: its update trigger fired on any change to a record, including the recall counter bumped for each result. It now fires only when content, context, tags or project change, and a missing delete trigger was added.
- `MCP_HTTP_WORKERS=N` runs N HTTP server processes on one port. One process runs one tool call at a time; at 100k records four workers serve 117 calls/s to 16 clients instead of 37. Sessions are stateless in that mode; POSIX only.
- The dedup lookup in `memory_save` matches every word of the new record instead of any of its first twelve: save at 100k records 149 → 43 ms p50.
- Add `benchmarks/scale_bench.py` and `docs/benchmarks/scale-v14/RESULTS.md` (10k / 100k / 1M records, 200 tenants), MemoryAgentBench FactConsolidation results in `docs/benchmarks/memoryagentbench/`, and a stdio contract test for external MCP clients.

## [14.3.0] - 2026-09-21

- `MEMORY_CONTRADICTION_SCORER=jev` scores the contradiction pairs of `memory_answer` with TypeSafe's Jev (System One API): one `noul` question per pair, one request per pass. Same accuracy as the Claude Haiku 4.5 scorer within noise (LongMemEval knowledge-update 35/78 vs 36/78); the median contradiction pass drops from 3.1 s to 1.9 s, and Jev billed $0.038 for all 78 questions. Needs `TYPESAFE_API_KEY`; `TYPESAFE_BASE_URL` and `TYPESAFE_DEFAULT_MODEL` are optional. The default scorer is unchanged.
- The Jev client rejects empty keys and keys with control characters without echoing them, retries 408/429/5xx and connection errors with backoff, and honours `retry-after-ms` / `Retry-After` up to 60 s.
- `benchmarks/knowledge_update_eval.py` records per-question contradiction-pass time and Jev token usage.

## [14.2.0] - 2026-09-21

- `memory_answer` answers with the latest value of a fact that changed over time ("Mary loves red", later "Mary no longer likes red; she has fallen for green" → *green, previously red*). The reader and verifier now see each record's recording date, and a value stays current until a later record changes it. LongMemEval knowledge-update 12/78 → 35/78 with Claude Haiku 4.5; see `docs/benchmarks/knowledge-update-v14/RESULTS.md`.
- A hard contradiction no longer refuses before reading: both sides go to the reader with their dates. `MEMORY_CONTRADICTION_POLICY=abstain` restores the 14.1.0 refusal. The contradiction scorer sees the question, so a conflict about someone else no longer blocks the answer.
- Russian word forms: Cyrillic terms are stemmed in the lexical recall tier and in claim grounding ("Маша" finds "Маше"). New dependency `snowballstemmer`.
- One stored timestamp format, `2026-09-21T08:21:37.622445Z` (UTC). Migration 034 rewrites older `+00:00`, fraction-less and zone-less values; zone-less values were local time and are converted with that zone's DST rules. Relative-time SQL filters compare against the same format.
- Answers are written in the language of the question.
- Add `benchmarks/knowledge_update_eval.py` and `scripts/smoke_knowledge_update.py`.

## [14.1.0] - 2026-09-21

- `memory_answer` now runs negative retrieval: an inverted, contradiction-seeking second search whose (positive, negative) pairs are scored in one batched call. A score ≥ 0.60 abstains with *Not enough information* without picking a side; 0.30–0.60 answers with a caveat. The verdict is returned under `negative`; `MEMORY_NEGATIVE_RETRIEVAL=false` disables it.
- Fix `memory_answer` failing with "Reader returned invalid grounded evidence" on Anthropic and Ollama providers: both now implement structured completion (forced tool call / JSON-schema `format`) instead of returning markdown-fenced JSON.
- Point the README Docker example at the current image.

## [14.0.0] - 2026-09-15

- Require Python 3.11 or newer. 13.x already imported `tomllib` and `datetime.UTC`, so it never ran on 3.10 despite declaring support; package metadata, installers and CI now state the real minimum.
- Reject contradictory grounded answers that declare both support and a missing premise after the bounded repair attempt.
- Set OpenMP/BLAS budgets before PyTorch import in rerankers, embeddings, NLI verification and calibration.
- Keep personal, team and shared workers warm by default; search cached workers first under smaller limits while preserving result ordering.
- Add Chromium, Firefox and WebKit tests for the team interface and local dashboard, with a required browser CI gate.
- Fix Windows UTF-8 storage, file locking, pip self-upgrade, background memory paths and per-user dashboard startup.
- Add an authenticated team server with isolated personal, team and shared stores, bounded worker processes, attributed history and revision conflicts.
- Add a server web interface and a standard-library-only remote MCP bridge; provide a separate Docker Compose server profile.
- Route internal text and image tasks through configured Ollama, OpenAI-compatible or Anthropic providers; require an explicit vision model.
- Bound embedding and PyTorch threads; stabilize NLI batch results with float32.
- Correct installer skip-heavy validation and show consistent product/version/release metadata.

- Redact private content before durable write intents; clear completed replay payloads.
- Handle nested and unfinished private sections without leaking their contents.
- Enforce project, branch, type and space scope after retrieval expansion; invalidate caches on database changes.
- Query each embedding space with its matching model and dimensions; expose incompatible-model diagnostics.
- Use typed iterative retrieval results and the installed runtime LLM provider.
- Bound context evidence, attach source references and scope cognitive retrieval.
- Separate recall usage from confirmation time; handle backdated temporal assertions without overlapping intervals.
- Claim representation jobs atomically; fix enrichment thread shutdown.
- Correct LoCoMo category routing and require explicit oracle mode for category prompts.
- Filter question stopwords from lexical retrieval; preserve negation and code identifiers.
- Add scoped full-evidence context windows and guidance for qualified, grounded inference.
- Use the configured provider for decomposition and enforce the no-LLM fast-path gate.
- Apply final scope checks to timeline neighbors.
- Withdraw the invalid retrieval-versus-answer-accuracy comparison; record controlled development measurements in docs/LOCOMO_V14_RESULTS.md.

## [13.0.4] — 2026-09-07 — the Docker image can finally speak stdio

### Added
- **`docker run -i … stdio`.** The image only ever started the supervisor,
  which serves MCP over Streamable HTTP on `:3737` and the dashboard on
  `:37737`. Every client that runs a local server the ordinary way — piping
  JSON-RPC over stdin/stdout, which is what Docker MCP Toolkit does — got a
  container that never answered. The engine always supported stdio
  (`MCP_TRANSPORT` defaults to it); nothing in the image reached that path.
  The entrypoint now has a `stdio` case that execs the server directly.
  Logs already went to stderr, so stdout carries JSON-RPC and nothing else —
  verified frame by frame.

### Fixed
- **`serverInfo` was wrong in both fields.** The name was still
  `claude-total-memory`, the package name retired in v7, and no version was
  ever passed to `Server(...)`, so clients rendered `version: ""`. It now
  reports `total-agent-memory` and the real version.

## [13.0.3] — 2026-09-07 — discoverability: MCP Registry, security policy, honest metadata

Nothing in the runtime changed. This release exists so the package carries
the metadata the wider ecosystem reads.

### Added
- `server.json` and an `mcp-name` marker in the README, so the package can be
  published to the official [MCP Registry](https://registry.modelcontextprotocol.io).
  The registry verifies PyPI ownership by matching that marker against the
  package description, which is why it needs a release rather than a commit.
- `SECURITY.md` — supported versions, private reporting through GitHub
  Security Advisories, and a threat model that says plainly what is in scope
  for a local-first server and what is not.
- `CONTRIBUTING.md` — development setup, the `memory_core` / `ai_layer` import
  rule that `tests/test_v11_layer_separation.py` enforces, and the two rules
  learned the hard way: tests must skip on absent gitignored corpora, and
  benchmark runners must pass `record_usage=False`.

### Fixed
- The PyPI description advertised **46 tools**; the server exposes **74**. The
  repository description on GitHub still quoted **LongMemEval R@5 97.45%**,
  a number 13.0.0 retired when the runner stopped measuring its own
  self-contained retrieval stack. Both now match the README: 74 tools,
  95.1% R@5.

## [13.0.2] — 2026-09-07 — the install carried 3 GB of CUDA it cannot reach

### Fixed — the torch stack moved to a `rerank` extra
A base install resolved `sentence-transformers`, `transformers`,
`FlagEmbedding` and `peft`. Each of them resolves torch, and torch on Linux
resolves the entire `nvidia-cu*` set. Measured with `uv pip compile` for
`x86_64-unknown-linux-gnu` / py3.12, summing the wheels PyPI serves:

| | packages | wheel bytes |
|---|---:|---:|
| before | 147 | **~3,108 MB** |
| after | 97 | **~113 MB** |

The largest single items were torch (529 MB), `nvidia-cudnn-cu13` (528 MB),
`nvidia-cublas` (404 MB) and triton (237 MB) — none of which a CPU host runs.
`FlagEmbedding` additionally dragged in `datasets`, `pyarrow` and `ir-datasets`.

This was not merely wasteful. The [Glama](https://glama.ai) build sandbox ran
out of disk unpacking `nvidia-cudnn-cu13` and the server failed to build there
at all.

And the default configuration cannot reach any of it. `MEMORY_MODE=fast` — the
default since v11 — sets `MEMORY_RERANK_ENABLED=false`, and it also sets
`MEMORY_ALLOW_OLLAMA_IN_HOT_PATH=false`, which is the exact flag gating the
fall-through to `SentenceTransformer` in `Recall._compute`. So the base install
shipped 3 GB for two code paths its own defaults forbid, and a third
(`ai_layer/verifier.py`) that only `benchmarks/v11_pipeline.py` calls.

Install it when you turn the reranker on with `MEMORY_MODE=deep` or
`MEMORY_RERANK_ENABLED=true`:

```bash
pip install "total-agent-memory[rerank]"      # pip / uvx / pipx
pip install -r requirements-rerank.txt        # clone / Docker
```

Both loaders in `src/reranker.py` now distinguish "not installed" from "failed
to load" and name the extra in the log line instead of reporting a bare
`ImportError`. Retrieval continues in RRF order without them.

### Fixed — every installer warmed a model the server does not use
`install.sh`, `install.ps1`, `install-codex.ps1` and `setup.sh` pre-downloaded
`all-MiniLM-L6-v2` through `sentence_transformers`. That is the *fallback*
model, not the fastembed default the server embeds with, so the warm-up
populated a cache nothing reads and the first real save still downloaded. The
`install.sh` copy also ran through the system `python3` rather than the venv it
had just built. All four now warm `FASTEMBED_MODEL` through the venv.

`EMBEDDING_MODEL=all-MiniLM-L6-v2` was likewise written into every IDE config,
the Dockerfile, `docker-compose.yml` and `docker/run-mcp.sh`; it named a model
the install can no longer load and has been dropped. `TRANSFORMERS_CACHE` and
`TORCHINDUCTOR_CACHE_DIR` left the image with the stack that used them.

`setup.sh` — unreferenced by the README since the rebrand — installed a
hand-written dependency list that floored `mcp[cli]` at `>=1.0.0`, the exact
floor that broke every install before 13.0.0, and never installed fastembed at
all. It now installs `requirements.txt` like every other path.

### Added
`tests/test_dependency_declaration.py` gains the mirror of its original guard.
It has always checked that nothing required is *missing* from the wheel
metadata; it now also checks that the torch stack is not *present* in it, that
the `rerank` extra carries everything `src/reranker.py` imports, that
`requirements-rerank.txt` and the extra agree, and that no installer warms a
model it cannot load.

## [13.0.1] — 2026-08-27 — the write path was quadratic

### Fixed — saves got slower as the store grew, and it was our own doing
`graph/auto_link.py` runs on every save and constructed its own
`ConceptExtractor` each time. The node-name cache lives on the instance, so it
was discarded immediately and `_get_node_names` re-read the entire
`graph_nodes` table per write — O(N) per save, O(N²) over an ingest.

Measured, and deliberately by counting reads rather than timing, so the number
does not depend on machine load:

| | full reads of `graph_nodes` per 1,000 saves | rows read |
|---|---:|---:|
| before | **1,000** | 500,499 (at ~5k nodes) |
| after | **1** | — |

At the 139k nodes a BEAM-1M ingest reaches, those same 1,000 saves would have
read roughly **139 million rows**. That is the throughput curve we published in
v13.0.0 as an open question: **25.6 → 10.8 → 6.3 messages/second** across the
100K / 500K / 1M scales, on identical code. It was not the storage engine and
not the embedding model — it was a constructor in the wrong place.

`shared_extractor(db)` returns one instance per connection. Three regression
tests: a read counter over 40 saves, instance identity per connection, and a
source guard against reintroducing the constructor call.

> v13.0.0 also shipped an incremental `_cache_put` for this cache. That change
> was correct and nearly useless on its own — the instance holding the cache
> did not survive a single save, which is why its A/B measured 3%. Fixing the
> cache without checking who owns it was the wrong order.

### Fixed — dependencies declared in only one of two places
- `fastembed`, `starlette`, `uvicorn`, `httpx` and `numpy` were in
  `requirements.txt` but not in `pyproject` dependencies, so `install.sh` and
  Docker users got them and every `pip` / `uvx` / `npx` / `brew` user did not.
  The last four arrived transitively; `fastembed` did not arrive at all, and
  without it the server falls back to sentence-transformers with a different,
  English-only model — the two install paths retrieved differently.
- Measured on one machine the fallback is in fact *lighter* (565 MB against
  921 MB) because the models differ in size, so this is a consistency fix and
  not a memory one. The ~1.5 GB users reported was eager torch, fixed in
  v13.0.0.
- `tests/test_dependency_declaration.py` compares the two lists and checks that
  anything on the optional allow-list really is imported defensively.

### Added — BEAM at the 1M scale
- 74,630 messages, 625 gradable probes: **R@5 0.448**, R@1 0.227, MRR 0.327.
  Recall decays gracefully — 13x the haystack from 100K costs 12.7 points — and
  the abilities that hold up hold up at every scale (knowledge update 0.886,
  contradiction resolution 0.871).
- The run exposed a **second**, unrelated scaling problem: search p50 grew from
  58 ms at 500K to **411 ms** at 1M for twice the data. `Store._binary_search`
  loads every active record's binary vector into numpy per query, so search is
  linear in store size. Not fixed here; recorded as the largest open
  performance item rather than left for a user to discover.

### Changed — benchmark methodology (no runtime effect)
- The LoCoMo LLM judge scored refusals as correct answers on factual
  categories, and hallucinations as correct abstentions on adversarial, where
  99.6% of golds are the empty string. Both now overruled deterministically.
  Published accuracy moved 0.551 → 0.486 (no-adv) and 0.966 → 0.904
  (adversarial).
- LLM-judged accuracy is published as a spread over three seeds rather than a
  single run, with the judge's own noise measured: the verdict flips on 2.7% of
  byte-identical answers.
- Every LoCoMo run now scores three degenerate baselines alongside the metric,
  so the floor ships with the number. The pipeline is 27× the best of them.

## [13.0.0] — 2026-08-27 — MCP 2026-07-28, and honest benchmarks

**Every install created since the MCP Python SDK went 2.0 was broken.** The
2.x line dropped the `@Server.list_tools()` / `@Server.call_tool()` decorators
this server was built on, and the dependency was floored at `mcp[cli]>=1.0.0`,
so a fresh `pip` / `uvx` / `npx` / `brew` / `docker` install resolved 2.x and
died at import with `AttributeError: 'Server' object has no attribute
'list_tools'`. Existing installs kept working only because their pinned 1.x
never moved. **If you installed after mcp 2.0 shipped, upgrade.**

Fixing it turned out to be the whole story: once tools registered again, the
server was already speaking the stateless 2026-07-28 protocol, because the SDK
serves both eras from one process. This release makes that explicit, adds the
2026 result shapes, and then goes back over the benchmark numbers — where a
feedback loop had been quietly inflating them.

### Fixed — MCP SDK 2.x (breaking for anyone on a fresh install)
- `src/server.py` registers `tools/list` and `tools/call` through whichever
  API the installed SDK exposes: the 1.x decorators, or 2.x's
  `add_request_handler(method, params_model, handler)`. `MCP_SDK_ERA` reports
  which path is live.
- `mcp[cli]>=1.9,<3` in both `requirements.txt` and `pyproject.toml`. The
  upper bound is the actual lesson: an unbounded floor is how 2.0 reached
  users unannounced.
- A tool call arriving before `_bootstrap_session()` crashed the transport —
  `store.raw_append` sat outside the `try`. Now guarded.
- An unknown tool name returned `{"error": "Unknown tool"}` with
  `isError: false`. It now raises, so clients see a real error result.

### Added — protocol revision 2026-07-28
- **Stateless era served end-to-end.** `tools/list`, `server/discover` and
  `tools/call` all answer without an `initialize` handshake, with protocol
  metadata carried per-request in `params._meta`. The legacy handshake era
  keeps working from the same process, so clients on older SDKs are
  unaffected. `tests/test_mcp_protocol_e2e.py` drives both eras against a
  real subprocess.
- **`structuredContent` on every JSON-answering tool.** 2026-07-28 lets
  structured content be any JSON value, so clients receive the parsed object
  instead of re-parsing a string. Error results carry text only. No
  `outputSchema` is declared, so this is purely additive.
- **Behaviour annotations on all 74 tools** — `readOnlyHint`,
  `destructiveHint`, `idempotentHint`, `openWorldHint`. Clients use these to
  decide what runs without a confirmation prompt. 38 tools are read-only;
  `memory_delete`, `memory_forget`, `memory_update`, `kg_invalidate_fact` and
  the two rebuild tools are marked destructive. A test fails if a new tool
  ships unclassified.

### Added — Claude Code plugin
- `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, `.mcp.json`
  and `hooks/hooks.json`: the MCP server, the `memory-protocol` skill and the
  seven capture hooks install in one step.

      /plugin marketplace add vbcherepanov/total-agent-memory
      /plugin install total-agent-memory@vbcherepanov

- `bin/tam_plugin_bootstrap.py` resolves a runnable server in order —
  an existing `.venv`, `PATH`, the plugin's own checkout, `uvx`/`npx`, and
  finally a venv it creates — then `exec`s it, so the client always sees one
  process. The first branch touches no network.
- `hooks/pre-edit.sh` and `hooks/on-bash-error.sh` moved from
  `examples/hooks/` into `hooks/` so the plugin references one directory.
  `install.sh` copies the whole directory as before.

### Fixed — benchmarks measured their own history
`Recall.search` bumps `recall_count` on every row it returns, and the scorer
adds `recall_boost = min(0.3, recall_count * 0.05)`. Spaced repetition is
wanted in normal use and fatal for measurement: successive runs against one
database scored 0.547 → 0.565 → 0.588 → 0.607 R@5 without a line of retrieval
code changing.

- `Recall.search(..., record_usage=False)` opts out. Both benchmark runners
  and `memory_explain_search` now pass it — a diagnostic must not change what
  it diagnoses. A clean run and a re-run are now byte-identical.
- `benchmarks/locomo_bench.py` had categories 2 and 3 **swapped** (it printed
  "multi-hop" over the temporal numbers and vice versa), and never computed
  overall MRR. Verified against `locomo10.json` and corrected.

### Added — BEAM (ICLR 2026)
- `benchmarks/beam_bench.py` scores retrieval on
  [BEAM](https://github.com/mohammadtavakoli78/BEAM) at the 100K / 500K / 1M
  scales across its ten memory abilities, using each probe's `source_chat_ids`
  as gold evidence. No LLM in the loop, so it is deterministic and free.
- Measured: **R@5 0.575** at 100K (5,732 messages, p50 17.7 ms) and **0.490**
  at 500K (38,058 messages, p50 58.5 ms). Contradiction resolution, knowledge
  update and temporal reasoning hold above 0.78 at both scales;
  `instruction_following` and `event_ordering` are near-zero at both, which is
  a statement about the primitive rather than the tuning.
- Ingest throughput halved between the two scales (25.6 → 10.8 msg/s), so the
  write path scales with store size. Not yet profiled; recorded rather than
  explained away.

### Added — LLM-judged accuracy, reported as a spread
- `benchmarks/locomo_bench_llm.py` gains `--seed`, threaded through to both the
  generator and the judge. A single LLM-judged run is a *sample*: temperature 0
  does not make the API deterministic and `seed` is documented as best-effort,
  so one number cannot answer "does it reproduce".
- Published as three seeded runs with the spread: **0.486 ± 0.002** over the
  1,540 non-adversarial questions, **0.594 ± 0.003** over all 1,986, adversarial
  **0.966**. Retrieval was byte-identical across all three seeds — only
  generation and judging vary.
- **The judge needed two deterministic guards, pointing opposite ways.** The
  second: **99.6% of LoCoMo's adversarial golds are the empty string**, and the
  judge accepts almost any fluent answer against an empty reference — 27-30
  invented answers per run scored correct, inflating the one category we used to
  lead on. With an empty gold only a refusal can be right. Effect: adversarial
  **0.966 → 0.904**, all **0.645 → 0.579**.
- **The first guard.** On ~100 of the 1,540
  non-adversarial questions per run it answered YES to a refusal: "Not mentioned
  in the conversation." scored correct against golds like `Sweden`, `June 2023`,
  `Single`, with F1 exactly 0.00. Almost certainly the adversarial rule bleeding
  across — the judge is told to accept a refusal when the gold also indicates no
  information. On categories 1-4 the gold *is* a fact, so a refusal cannot be
  correct; that is a rule, not a judgement, and it now runs at judging time
  (`judge_overruled` is recorded per record). **Effect: 0.551 → 0.486, -6.6pp.**
  Found by reading the judge's verdicts rather than its aggregate.
- Judge noise, measured by aligning all 1,986 questions across seeds: the
  generator's answer differed on 12.5%, the verdict on 5.1%, and on **2.7%** the
  judge flipped on a byte-identical answer. The aggregate holds within ±0.005
  because those flips roughly cancel, not because the instrument is precise.
- **Supersedes the previously published 0.582.** That run predates
  `record_usage=False` in this runner — it too was measuring its own earlier
  queries. The drop is the correction, not a regression.
- The report banner used to hardcode "v8" and "Haiku 4.5" whatever was actually
  run, and labelled token counts "Haiku tokens". It now prints the real version,
  models and seed, and the seed is recorded in the artifact — otherwise a
  published number cannot be traced to the run that produced it.

### Added — negative controls under the retrieval numbers
- Every LoCoMo run now scores three degenerate baselines on the same questions:
  ten random turns from the conversation (R@5 **0.012**), the ten earliest
  (**0.023**), the ten most recent (**0.003**), against the pipeline's
  **0.607** — **27x the best of them**.
- They run in the same pass as the metric, so the floor ships with the number
  instead of living in a script that stops being run. Technique borrowed from a
  sibling project that used exactly this to catch a scoring metric a deliberate
  non-answer could beat; ours survives it.

### Added — LongMemEval measures the product now
- The runner reimplemented its own BM25 / RRF / MMR / CrossEncoder stack, so
  the published 96.2% described *an algorithm*, not this software. A new
  `--modes store` ingests each question's haystack into a real `Store` and
  queries `Recall.search` — the exact path an agent takes — and is now the
  default mode. The reference implementations stay available for ablations,
  with the docstring saying plainly that `full` and `store` are not the same
  claim.

### Fixed — the server was carrying ~450 MB it never used
Reported by **d.snezhinskiy**, who noticed an MCP server sitting at ~1.5 GB and
sent a patch.

- `chromadb` and `sentence_transformers` were imported at module scope in
  `src/server.py`. Both are *fallback* paths — when fastembed is healthy
  neither is used — and `sentence_transformers` pulls in torch. Availability is
  now decided by `importlib.util.find_spec` and the real import deferred to
  first use. Measured on this machine:

  | | before | after |
  |---|---:|---:|
  | `import server` | 558 MB | **116 MB** |
  | serving, steady state | 1367 MB | **909 MB** |

  torch is no longer loaded at all unless the fallback is actually reached.
- A failed fastembed init used to be one log line, after which the server
  quietly fell back to sentence-transformers and gained ~400 MB. It now names
  the model cache and the memory cost, because the usual cause is macOS purging
  the system tmp dir where fastembed caches models by default.
- New `TAM_MODEL_CACHE` opts into a durable cache location. It is **not** the
  default: moving the cache orphans models the user already downloaded, so
  every install would re-fetch ~500 MB once and offline test runs would fail.
  The contributor's patch pinned it unconditionally; this ships the diagnosis
  loudly and leaves the move to the people who need it.

> The patch's other half pinned `mcp[cli]<2`. That is the same bug this release
> fixes, and pinning would cap every user at the 1.x SDK forever, so it is not
> taken — but it independently confirmed the failure on a client machine, with
> the symptom `MCP error -32000: Connection closed`.

### Fixed — other
- **`tree-sitter-language-pack` was in no requirements file.** The README sold
  "AST codebase ingest, 9 languages" as a differentiator while every user's
  `ingest_codebase` silently degraded to whole-file chunks. Now a dependency
  (2 MB wheel).
- **The enrichment worker shared the Store's sqlite connection.**
  `check_same_thread=False` permits cross-thread *reads*; it does not make
  writes safe, because sqlite3's implicit transaction lives on the Connection.
  Concurrent writes interleaved into `cannot start a transaction within a
  transaction`, which is what made long ingests die. The worker now opens its
  own connection — which is what WAL mode is for.
- **Migration 028 failed on every fresh database**, not just some. Root cause
  reported by [@juicetin](https://github.com/juicetin) in the "separate
  migration observation" section of #12: `Store._migrate()` added the
  subagent-lineage columns *before* `_apply_sql_migrations()` ran
  `028_agent_lineage.sql`, so 028 always hit `duplicate column name: agent_id`.
  Because SQLite has no `ADD COLUMN IF NOT EXISTS` and `executescript` is
  all-or-nothing, it aborted before its `CREATE INDEX` statements and was never
  recorded as applied — so it retried on every startup, forever.
  - The schema change now has exactly one owner: the SQL migration.
    `_migrate()` no longer duplicates it, and a test fails if any column is
    ever added by both `Store._migrate()` and a SQL migration again.
  - The runner additionally replays a duplicate-column script statement by
    statement, so databases already wedged by the old behaviour recover
    instead of needing the operator to notice.
- **`ai_layer/verifier.py` hardcoded `~/.claude-memory/nli_calibration.json`**
  and stopped finding calibrations after the `~/.tam` migration. It now
  follows the resolved memory dir, with the legacy path as a fallback.
- **The graph node cache was invalidated on every write.** `_ensure_node`
  dropped the whole `graph_nodes` name cache each time it created a node, and
  `extract_and_link` dropped it again at the end — so the 60s TTL never
  applied and the next save re-read the table. Created nodes are now inserted
  into the cache incrementally; the TTL still picks up writes from other
  processes. A clean A/B over 4,000 saves measured **103.0 vs 99.9 saves/s** —
  about 3%, within noise at that size, since the re-read cost grows with the
  node table. It is reported as measured rather than as the fix for the ingest
  slowdown it was chasing: **that slowdown (25.6 → 10.8 msg/s between a 5.7k
  and a 38k record store) is not explained by this and remains open.** Both
  arms of the A/B degrade on the same curve.
- **`vocabularies/` and `filters/` were missing from the wheel and the Docker
  image.** Same shape as the migrations bug PR #12 fixed, and just as quiet:
  `src/` resolves them as `parent.parent / <dir>`, so in a git checkout
  everything worked, while every `pip` / `uvx` / `npx` / `docker` install fell
  back to an empty tag vocabulary and turned every `memory_save(filter=…)`
  into a no-op. An installed wheel now loads all 54 canonical topics and 11
  filter configs. `tests/test_wheel_contents.py` builds the wheel, checks each
  asset directory, and greps `src/` so a *new* sibling directory cannot go
  missing the same way.

### Fixed — test suite
The suite was red on a clean checkout: 21 failed, 9 errors.
- Eight modules stub the LLM seam but still had to pass `config.has_llm()`,
  which probes for a live Ollama in `auto` mode — so they failed on any
  machine without one. New `llm_enabled` fixture; the stub is what those tests
  measure, so no network call should ever be attempted.
- `benchmarks/data/` is gitignored, so the LoCoMo few-shot and NLI calibration
  tests failed instead of skipping on a fresh clone.
- Embedding tests asserted raw vectors; the production OpenAI path
  L2-normalises so cosine equals dot product.

**1881 passing, 0 failing.**

## [12.4.0] — 2026-05-26 — 100% functional through every install path

`npx connect`, `bash install.sh`, `docker run`, `docker compose up` — same
4 services, same MCP HTTP API, same dashboard. No path is missing pieces
anymore.

### Added — MCP Streamable HTTP transport
- `src/server.py` now supports `MCP_TRANSPORT=http` (also accepts
  `streamable-http`). Boots a uvicorn ASGI app exposing:
  - `POST/GET/DELETE /mcp` — MCP Streamable HTTP (spec 2025-03-26)
  - `GET /healthz` — DB-independent liveness probe
- Same `Server` instance powers both stdio and HTTP, so all 60+ MCP tools
  are reachable over the network — IDEs, sidecars, k8s pods can all
  connect without a stdio bridge.
- ``stateless=False`` keeps in-process session multiplexing; clean
  SIGTERM via uvicorn's `timeout_graceful_shutdown=5` matches Docker
  stop-grace.

### Added — scheduler service (cron-style)
- `docker/scheduler_daemon.py` — stdlib-only scheduler that runs
  `orphan-backfill` 4×/day and `check-updates` weekly inside the same
  image. Replaces the `mcuadros/ofelia` external container and its
  Docker-socket mount.
- npm wrapper 1.3.0 ships matching scheduler services on macOS
  (`StartCalendarInterval`) and Linux (`OnCalendar` systemd timers).

### Added — full single-image stack
- `tam-entrypoint` shim routes `docker run … mcp|dashboard|reflection|scheduler|all`
  through the supervisor.
- Default `TAM_SUPERVISOR_SERVICES=mcp,dashboard,reflection,scheduler`
  → `docker run -p 3737:3737 -p 37737:37737 -v vol:/data ghcr.io/.../total-agent-memory`
  brings the whole product up with one command.
- `EXPOSE 3737 37737`; HEALTHCHECK probes both `/healthz` endpoints.
- ML caches pinned to the data volume (`HF_HOME`, `TRANSFORMERS_CACHE`,
  `TORCHINDUCTOR_CACHE_DIR`) — prevents torch._dynamo from crashing on
  containers with tmpfs `/tmp` < 100 MB.
- Default `OLLAMA_URL=http://host.docker.internal:11434` — single-image
  finds host Ollama out of the box on Docker Desktop / Windows / WSL2.
  Graceful degradation to FTS+embeddings if Ollama unreachable.

### Added (v12.3 carry-over — never tagged separately)
- `docker/tam_supervisor.py` — stdlib supervisor (prefix logging,
  exponential-backoff restarts, signal propagation).
- `/healthz` endpoint on the dashboard.
- Auto-initialise `memory.db` on first boot inside the container.
- `launchagents/com.total-agent-memory.dashboard.plist` (installed by
  `install.sh` on macOS).
- `.github/workflows/docker.yml` — multi-arch (amd64+arm64) build+push
  to ghcr on every git tag, with `/healthz` + `/api/stats` + docker
  healthcheck smoke before publish.
- `.github/workflows/smoke.yml` — install-matrix smoke on every PR.
- `tests/smoke/install-docker-pull.sh`, `tests/smoke/install-sh-macos.sh`.
- Plist placeholders unified to `__INSTALL_DIR__` / `__MEMORY_DIR__` /
  `__HOME__`. Old plists hardcoded `__HOME__/claude-memory-server/...`,
  breaking clones with any other directory name.

### Changed
- `docker-compose.yml` `mcp` service is back (was removed in v12.3 when
  HTTP transport didn't exist). Same image as `dashboard`/`reflection`,
  `command: ["mcp"]`.
- `scheduler` compose service now runs in the main image
  (`command: ["scheduler"]`) instead of `mcuadros/ofelia` — no more
  Docker socket mount in the stack.
- `install.sh` Step 5 (old `dashboard-service.sh install` call) removed
  — it created a `com.claude-total-memory.dashboard` plist that fought
  the canonical `com.total-agent-memory.dashboard` plist for port 37737.

### Fixed
- `bash install.sh` under any clone name now writes valid plist/unit
  paths instead of references to a non-existent `~/claude-memory-server/`.
- `bash install.sh --uninstall` cleans up the new dashboard plist too.

## [12.3.0] — never tagged — folded into 12.4.0

The 1.1.0 npm wrapper, `docker pull`, and certain `git clone` layouts all
left users with a non-functional web dashboard despite the module being
present in the package. v12.3 closes those gaps end-to-end.

### Added
- `docker/tam_supervisor.py` — single-container supervisor (~150 LOC,
  stdlib only) that runs dashboard + reflection together with prefix
  logging, exponential-backoff restarts, and clean SIGTERM propagation.
  Makes `docker run ghcr.io/.../total-agent-memory` give a working
  dashboard with one command.
- `tam-entrypoint` shim in the image — routes `docker run … mcp|dashboard|reflection|all`
  through the supervisor so compose services and single-image use share
  a single CMD shape.
- `/healthz` endpoint on the dashboard — DB-independent liveness probe
  suitable for Docker `HEALTHCHECK` and Kubernetes `livenessProbe`. Fresh
  volumes no longer report unhealthy until the first save.
- Auto-initialise `memory.db` on first boot in the supervisor.
- `launchagents/com.total-agent-memory.dashboard.plist` — keeps the
  dashboard running and restarts on crash. Installed automatically by
  `install.sh` on macOS.
- `.github/workflows/docker.yml` — build + push multi-arch
  (`amd64`, `arm64`) ghcr images on every git tag, with `/healthz` +
  `/api/stats` + Docker healthcheck smoke before publish. Tags produced:
  `:X.Y.Z`, `:X.Y`, `:X`, `:latest`.
- `.github/workflows/smoke.yml` — runs install-matrix smoke on every PR.
- `tests/smoke/install-docker-pull.sh` + `tests/smoke/install-sh-macos.sh`
  — black-box end-to-end install verifiers.

### Changed
- `install.sh` Step 5 (the old `dashboard-service.sh install` call)
  removed — it created a `com.claude-total-memory.dashboard` plist that
  fought the canonical `com.total-agent-memory.dashboard` plist for
  port 37737. One always ended up in crash-loop.
- Plist placeholders unified to `__INSTALL_DIR__` / `__MEMORY_DIR__` /
  `__HOME__`. Old plists hardcoded `__HOME__/claude-memory-server/...`,
  breaking any clone whose directory name wasn't `claude-memory-server`
  — the common case after the rebrand.
- Dockerfile `CMD` switched to the supervisor; `EXPOSE` narrowed to
  `37737` (the MCP HTTP port 3737 was never functional — see Known Issues).
- `docker-compose.yml` `mcp` service removed — `MCP_TRANSPORT=http` was
  silently ignored by `src/server.py` (stdio-only). For MCP, use
  `docker/run-mcp.sh` (stdio bridge). HTTP transport lands in v12.4.

### Fixed
- `bash install.sh` under any clone name now writes valid plist/unit
  paths instead of references to a non-existent `~/claude-memory-server/`.
- `bash install.sh --uninstall` cleans up the new dashboard plist too.
- New regression test `test_launchagents_substitute_install_dir_and_memory_dir`
  guards against placeholder leakage.

### Known issues
- MCP server is still stdio-only inside the Docker image — connect via
  `docker/run-mcp.sh`. Streamable HTTP transport is tracked for v12.4.

## [12.2.0] — 2026-05-24 — v11 W3 dispatch fix + Codex env alignment

Bugfix release that restores four previously-broken v11 W3 MCP tools and
aligns the Codex installer with the `.tam` memory layout.

### Fixed

- **`server._do` v11 W3 dispatch** — `memory_recall_iterative`,
  `memory_temporal_query`, `memory_entity_resolve`, and
  `memory_consolidate_status` forwarded the symbol `args`, which is not
  in scope inside `_do(name, a)`. The resulting `NameError` was caught
  by `call_tool`'s blanket `except` clause and returned to the client as
  `"Error: name 'args' is not defined"`, silently disabling all four
  tools on v12.0.0–v12.1.0. They now receive the correct per-call args.

### Added

- **`tests/test_v11_dispatch_args.py`** — regression coverage that
  exercises the four v11 W3 branches through `server.call_tool()` with
  monkey-patched handlers, asserting the args object reaches each
  handler unchanged.

### Changed

- **Codex installer env (`install.sh --ide codex`)** — writes the
  canonical `TAM_MEMORY_DIR`, retains `CLAUDE_MEMORY_DIR` as a
  compatibility alias, and defaults `MEMORY_MODE=fast` so freshly
  installed Codex clients land on the same hot-path config as
  Claude Code.
- **`hooks/lib/common.sh` and `hooks/user-prompt-submit.sh`** — resolve
  the memory dir via `TAM_MEMORY_DIR` → `CLAUDE_MEMORY_DIR` → `~/.tam`
  fallback. `hook_project_name` now honours the `MEMORY_PROJECT` env so
  hooks reporting from a wrapper project (Codex, sub-shells) can pin
  the project name explicitly.
- **`tests/test_install_ide_flag.py`** — asserts the new Codex env
  entries and sandboxes installer runs from the real user `systemctl`
  / `launchctl` / `XDG_CONFIG_HOME` via a fake `systemctl` shim, so
  contributors no longer touch their host services when running the
  suite.

### Compatibility

- No schema or wire-protocol changes. Pure server-side fix plus
  installer hardening.
- Existing installs continue to work — `CLAUDE_MEMORY_DIR` still
  resolves through the alias and `~/.claude-memory/` symlinking
  remains intact.

### Notes

- Codex hook registration was intentionally **not** included. The
  shell-style `<system-reminder>` payloads the existing hooks emit
  don't match Codex's structured JSON hook protocol; a Codex-native
  hook bridge will land in a follow-up once that protocol is
  exercised end-to-end.

## [12.1.0] — 2026-05-20 — Claude Code v2.1.145 subagent lineage

Adds first-class support for the **agent lineage** signals that Claude Code
v2.1.139+ began emitting (`x-claude-code-agent-id` / `x-claude-code-parent-agent-id`
HTTP headers; same as `agent_id` / `parent_agent_id` attributes on
`claude_code.tool` and `claude_code.llm_request` OTEL spans). Recall can now
answer "what did subagent X (dispatched from parent Y) produce".

### Added

- **Migration `028_agent_lineage.sql`** — adds nullable `agent_id` and
  `parent_agent_id` columns to `knowledge` plus two partial indexes
  (`WHERE … IS NOT NULL`) so lineage filters cost the same as a regular
  recall.
- **`memory_save` / `memory_save_fast` MCP tool inputs** — two new optional
  fields:
  - `agent_id` — subagent ID as carried by Claude Code (header / OTEL attribute).
  - `parent_agent_id` — the dispatching agent / parent span.
  Schemas are reflected by `/mcp` after a reconnect; pre-v2.1.145 callers
  see no behaviour change.
- **`save_knowledge()` Python signature** gains the same two keyword
  arguments. They flow into the outbox payload so a mid-save crash replay
  re-applies the lineage instead of dropping it.
- **`extract_transcript.py` ingests lineage from session `.jsonl`s.**
  - Reads `agent_id` / `agentId` and `parent_agent_id` / `parentAgentId`
    when Claude Code populates them (forward-compatible — naming is not
    yet contracted upstream).
  - Falls back to the **`isSidechain=true`** signal as a proxy: any session
    with at least one sidechain entry gets `agent_id = "session-<id>"` on
    its auto-extracted rows and a `has-subagent-work` tag, so recall can
    surface "sessions where a subagent ran" even before Anthropic writes
    the explicit fields.
  - Graceful schema check (`PRAGMA table_info`) keeps the script working
    on installs where migration 028 has not been applied.
- **Automatic `spawned_by` KG fact.** When `_save_knowledge_impl()` is
  called with both `agent_id` and `parent_agent_id`, it now records
  `TemporalKG.add_fact(agent, "spawned_by", parent, source="agent-lineage",
  invalidate_previous=False)`. Idempotent on (subject, predicate, object).
  `kg_at(timestamp)` and `kg_timeline()` can now reconstruct the subagent
  lineage tree at any past moment.

### Changed

- `INSERT INTO knowledge` in `server.py` now writes 15 → 17 columns,
  carrying the lineage on every save. The base `CREATE TABLE IF NOT EXISTS`
  is unchanged — the columns appear via the idempotent `_migrate()` step
  so fresh installs and upgrades converge to the same schema.

### Compatibility

- Both columns are nullable. Existing rows, callers that don't pass the
  ids, outbox replays of old intents, and consumers of `memory_recall`
  are unaffected.
- The new MCP tool fields are optional. Pre-v2.1.145 Claude Code does not
  pass them; behaviour matches v12.0.x.
- A reconnect of the MCP `memory` server is required for clients to see
  the updated `inputSchema` for `memory_save` / `memory_save_fast`.

### Companion changes outside this repo

- `~/.claude/hooks/on-stop.sh` — reads `background_tasks` and `session_crons`
  from the Stop hook payload (v2.1.145+) and appends a section to the
  recovery file. Also fixes a stale path: `~/claude-memory-server` →
  `~/total-agent-memory/.venv/bin/python`.
- `claude-statusline 1.2.0` — picks up the new `.github.repo` /
  `.github.pr.*` fields Claude Code injects in v2.1.145+ and renders a PR
  badge on line 2.

## [11.1.0] — 2026-05-14 — Graph dedup + proactive save nudges

Two production bug-fixes from a client report (2026-05-14): "graph
accumulates orphan nodes & duplicates" and "Claude ~never calls
`memory_save` on its own (~1 of 30 sessions)". Both fixed end-to-end.

### Fixed — orphan + duplicate `graph_nodes` (bug #1)

Root causes (4): no UNIQUE on `(name, type)`, case-sensitive lookup in
`add_node`, different extractors classifying the same entity under
different types (e.g. `vue/concept` vs `vue/technology` → two rows),
non-atomic `add_node`+`add_edge` (failed edge left orphan nodes).

- **Migration `026_graph_nodes_dedup.sql`** — adds `name_norm`
  (case-folded), backfill, triggers that keep it in sync, non-UNIQUE
  indexes (UNIQUE installed only post-cleanup).
- **`src/graph/store.py`** — `add_node` rewritten as case-insensitive
  UPSERT with type-collision detection (existing node of any type for
  the same `name_norm` is reused instead of forking). Race-safe via
  IntegrityError catch + re-select.
- **`GraphStore.link_pair(src_name, src_type, dst_name, dst_type, rel)`**
  — atomic create-or-reuse two nodes + edge. On edge failure deletes
  only the nodes this call freshly created. Eliminates the orphan
  pattern at the source.
- **`src/tools/merge_duplicate_nodes.py`** — one-shot cleanup tool.
  `--dry-run` default, `--apply` to mutate, `--case-only` to skip
  cross-type merges, `--add-unique` installs the final
  `UNIQUE(name_norm, type)` constraint. Repoints edges and
  knowledge_node links, dedupes collisions, drops self-loops.
- **Test coverage**: +24 tests across `test_graph.py` and the new
  `test_merge_duplicate_nodes.py`. Run on a real 8304-node production
  DB: merged 102 duplicates + 1472 stale edges, DB 118.5 → 108.8 MB.

### Fixed — model never calls `memory_save` on its own (bug #2)

Smaller models (Sonnet, Haiku) skip the priority-10 "save what matters"
rule unless reminded mid-session. The SessionStart hint fades long
before meaningful work happens. v11.1 adds in-session nudges that
Claude sees as system context on the next turn.

- **`hooks/lib/memory-nudge.sh`** — per-session counter in
  `~/.claude-memory/state/nudge-<session>.json` tracking
  `writes / edits / bashes / memory_saves`.
- **`hooks/post-tool-use.sh`** — was opt-in capture only; now always
  emits a stdout nudge when significant-writes-without-saves crosses a
  threshold. Soft nudge at 3 edits, hard at 7. Throttled to avoid spam;
  hard escalation bypasses throttle once. A `memory_save` releases
  pressure for the next 2×STEP edits.
- **`hooks/on-stop.sh`** — final `MEMORY_FINAL_WARNING` when the
  session is about to close with 0 saves but ≥3 edits.
- **`hooks/post-tool-use.ps1` + `on-stop.ps1`** — feature-parity on
  Windows.
- **New priority-10 behavioural rule**: "`MEMORY_NUDGE` in stdout is
  an immediate action signal, not information — call `memory_save`
  before the next significant edit". Installed via
  `self_rules(add_manual=...)`.
- **Tunables**: `MEMORY_NUDGE_DISABLE=1` to silence;
  `MEMORY_NUDGE_SOFT` / `_HARD` / `_STEP` to retune.
- **Test coverage**: 12 new tests (`test_memory_nudge_hook.py`)
  covering counters, threshold transitions, save-silences-pressure,
  hard escalation, summary emission.

### Operational notes

- Migration 026 is applied automatically by `_apply_sql_migrations()`
  on first MCP-server boot after upgrade — no manual SQL needed.
- `merge_duplicate_nodes.py` refuses to install the UNIQUE index if
  any duplicate row still exists — safe-by-default ordering.
- Nudge state directory is auto-pruned by `on-stop` (files >7 days).
- Hooks remain non-blocking; the inline Python reads only the cached
  temp file (no DB, no network, <50 ms typical).

### Migration

No manual steps required for users on v11.0:

```bash
git pull && pip install -e .   # or your usual upgrade path
# Next MCP-server start applies migration 026 automatically.
# (optional) clean up duplicates accumulated before the upgrade:
.venv/bin/python src/tools/merge_duplicate_nodes.py --dry-run
.venv/bin/python src/tools/merge_duplicate_nodes.py --apply --add-unique
```

## [11.0.0] — 2026-04-28 — Production Memory Engine + LoCoMo SOTA

**Headline:** LoCoMo benchmark **0.705 overall** (1986 QA, gpt-4o gen + gpt-4o-mini judge). Position **#5** on the public leaderboard — above Mem0 (0.669) and v9-ensemble3 internal best (0.696). Temporal **0.654** (+39pp vs v9 paper-method baseline). R@5 (no-adv) **0.673**. See `docs/v11/RELEASE-FINAL-2026-04-28.md` for full breakdown.

### Architecture (Wave 1 + Wave 2, ~5k LOC, ~460 new tests)

**Memory Core** (`src/memory_core/*`) — deterministic facades, no LLM in hot path:

- `episodes/{schema,extractor,retriever}.py` — Episode layer (when, who, where, what, why, outcome). Wired as **Tier 6** in `Recall._search_impl()` RRF fusion.
- `temporal/{allen,normalizer,arithmetic}.py` — Allen's 13 interval relations, 65 composition pairs, en+ru date normalisation, calendar-aware arithmetic.
- `entity_resolver.py` — Cross-session canonical entity resolution (NFKD unicode, multilingual pronoun guard, embedding fallback).
- `idk_router.py` — Threshold-based answer routing (Protocol-typed, layer-wall-safe).
- `negative_retrieval.py` — Active contradiction search for adversarial questions.
- `calibration.py` + `answer_router.py` — Platt-scaled retrieval scores, per-category routing, ECE 0.046 on validation fixture.

**AI Layer** (`src/ai_layer/*`) — LLM-touching modules, hot-path forbidden:

- `iterative_retriever.py` — IRCoT-style iterative retrieval on top of `query_rewriter`.
- `answerability.py` — Permissive answerability classifier (Haiku, JSON contract).
- `verifier.py` — Local NLI verifier (mDeBERTa-v3-base-xnli-multilingual, 270MB, p95 11.9ms on MPS). **Calibrated thresholds** (`p_entail=0.65, p_contradict=0.40`) loaded from `~/.claude-memory/nli_calibration.json`.

**Workers** (`src/workers/*`) — out-of-band consolidation:

- `consolidation_daemon.py` + `bin/consolidation-daemon` + macOS launchd plist — 24/7 idle-project consolidation. Picks oldest idle project, advisory TTL lock, pauses when project becomes active. Per-project budget 600s.

### Bench (`benchmarks/locomo_bench_llm.py`)

- `--v11-pipeline` — Post-processor: NLI veto + answerability + calibrated routing.
- `--v11-skip-nli` — Skip NLI model load (270MB).
- `--ce-rerank` now supports `V9_RERANKER_BACKEND=bge-v2-m3` (BAAI/bge-reranker-v2-m3, multilingual).
- Recall metric fix — case-insensitive dialog-id matching (`canonical_tags` lowercases tags; gold evidence keeps case).

### Existing v11 hot-path features (carried over from earlier 11.0 work)

- 4 modes: `ultrafast` / `fast` / `balanced` / `deep`. Default `fast` — zero LLM/network in save/search/recall hot path.
- Silent Ollama fallback in `Store.embed` GATED — `MEMORY_ALLOW_OLLAMA_IN_HOT_PATH=true` to re-enable.
- Multi-embedding-space contract: every vector row records `embedding_provider/model/dimension/space/content_type/language`. Spaces: `text` / `code` / `log` / `config`.

### New MCP tools

- `memory_recall_iterative` — IRCoT search.
- `memory_temporal_query` — Allen relations + duration arithmetic + date normalisation.
- `memory_entity_resolve` — Cross-session canonical lookup.
- `memory_consolidate_status` — Daemon state + recent activity.
- (carried) `memory_save_fast`, `memory_search_fast`, `memory_explain_search`, `memory_warmup`, `memory_perf_report`, `memory_rebuild_fts`, `memory_rebuild_embeddings`, `memory_eval_*`.

### Embeddings

- OpenAI `text-embedding-3-large` (3072d, l2-normalised) supported via `MEMORY_EMBED_PROVIDER=openai MEMORY_EMBED_MODEL=text-embedding-3-large`. `scripts/reembed.py --provider openai --model text-embedding-3-large` re-encodes with cost preview.

### Few-shot

- `benchmarks/data/locomo_few_shot_v3.json` — 75 LoCoMo-derived pairs (15×5 categories), deterministic seed=42, md5=`29258307fdfb6a33c2668298a515fe65`.

### Migrations

- `023_episodes.sql` — `episodes_v11` + `episode_facts` + FTS mirror.
- `024_entity_aliases.sql` — `canonical_entities` + `entity_aliases` (UNIQUE on `(project, type, name_norm)`).
- `025_consolidation_state.sql` — `project_activity` + `consolidation_state`.

All idempotent.

### Layer separation

`tests/test_v11_layer_separation.py` — AST walks `src/memory_core/`; fails on any `import ai_layer`. Communication is via Protocol structural typing and dataclass parameters.

### Configuration knobs

| Env var | Default | Purpose |
|---|---|---|
| `MEMORY_MODE` | `fast` | `ultrafast`/`fast`/`balanced`/`deep`. |
| `MEMORY_EPISODE_TIER` | `true` | Enable episode-tier in Recall RRF. |
| `MEMORY_EMBED_PROVIDER` | `fastembed` | Set to `openai` for text-embedding-3-large. |
| `MEMORY_EMBED_MODEL` | depends | OpenAI model name when provider is OpenAI. |
| `V9_RERANKER_BACKEND` | `ce-marco` | `bge-v2-m3` selects multilingual BGE reranker. |
| `V11_PIPELINE` | `0` | When `1`, bench applies post-processor (NLI veto + router). |
| `V11_SKIP_NLI` | `0` | When `1`, skip NLI verifier in v11 pipeline. |

### Known regressions vs v9 paper-method baseline

- **multi-hop −10.4pp** in the unenhanced v11 stack (W4 v2). Disappears with the D146 (text-embedding-3-large + BGE + few-shot v3) stack — multi-hop returns to **+15.7pp** vs v9-ensemble3.
- **single-hop −5pp** vs v9-ensemble3 with `--query-rewrite` enabled (qrw favours retrieval over precision on single-hop). Trade-off with overall +0.9pp gain.

### Hot-path performance (warm, in-memory SQLite, M-series)

| metric              |   p50 |   p95 |   p99 |
|---------------------|------:|------:|------:|
| save_fast           |  6.2  |  8.9  | 11.4  |
| save_fast (cached)  |  0.3  |  0.4  |  1.4  |
| search_fast         |  3.4  |  4.7  |  6.0  |
| cached_search       |  3.1  |  3.4  |  3.6  |

`llm_calls = 0`, `network_calls = 0` in the deterministic hot path.

**Migration**: see [`docs/v11/MIGRATION-FROM-V10.md`](docs/v11/MIGRATION-FROM-V10.md). Architecture audit: [`docs/v11/audit.md`](docs/v11/audit.md). LoCoMo final report: [`docs/v11/RELEASE-FINAL-2026-04-28.md`](docs/v11/RELEASE-FINAL-2026-04-28.md). NLI calibration: [`benchmarks/results/nli-calibration-report.md`](benchmarks/results/nli-calibration-report.md). Failure analysis: [`benchmarks/results/baseline-failure-analysis.md`](benchmarks/results/baseline-failure-analysis.md).

## [10.5.0] — 2026-04-27

Universal skill, 9-IDE installer, cross-platform hardening, sub-agent protocol, and a fresh latency benchmark proving the v10.1 async worker delivers an **80× p95 reduction** on `memory_save`.

### Added
- **Universal `memory-protocol` skill** (`skills/memory-protocol/`) — single SKILL.md (`v10.5.0`) + 4 references (`tool-cheatsheet.md` covering all 60+ MCP tools, `workflow-recipes.md` with 15 production-tested recipes, `hooks-explained.md`, `ide-setup.md`, `subagent-protocol.md`) + 4 templates (`claude-code-settings.json`, `codex-config.toml`, `cursor-rules.mdc`, `cline-rules.md`, `codex-AGENTS-block.md`). Same canonical content for every IDE; only the wiring differs.
- **`install.sh --ide` extended from 5 to 9 IDEs**: claude-code, codex, cursor, **cline**, **continue**, **aider**, **windsurf**, gemini-cli, opencode. New helpers: `register_mcp_cline`, `register_mcp_continue`, `register_mcp_aider`, `register_mcp_windsurf`, plus `_json_merge_mcp_nested` for the dotted-key case (`cline.mcpServers`).
- **Auto-install of `skills/memory-protocol/`** on every `install.sh --ide <X>` run that targets an IDE with a skill API (claude-code / codex / opencode); IDEs without a skill API get a rules-file copy via their respective register function.
- **Sub-agent memory protocol** — universal header for any sub-agent (`php-pro`, `golang-pro`, `vue-expert`, `code-reviewer`, etc.). Documented in `skills/memory-protocol/references/subagent-protocol.md`.
- **`benchmarks/v10_5_latency.py`** — apples-to-apples sync vs async micro-bench. `--rounds N`, `--with-llm`, JSON output to `benchmarks/results/v10_5_latency.json`. Markdown report `benchmarks/v10_5_results.md`.

### Performance
- `memory_save` p95 with LLM stages on: **2150 ms (sync) → 27 ms (async)**, **80× reduction**.
- `memory_save` p99: **2179 ms → 27 ms**.
- `memory_save` mean: **348 ms → 23 ms** (15×).
- `memory_recall` p50 steady state: **3-5 ms** in both modes.
- On WSL2 with slow Ollama the same shape holds — sync p95 of 30-40 s becomes async p95 of ~300-1000 ms.

### Fixed
- **`update.sh` bash 3.2 incompatibility** — `${var,,}` (lowercase parameter expansion) replaced with `tr '[:upper:]' '[:lower:]'`. macOS default shell now parses cleanly.
- **Cross-platform shellcheck pass** — all production `.sh` scripts (`install*.sh`, `update.sh`, `setup.sh`, `hooks/*.sh`, `ollama/*.sh`) syntax-check under `/bin/bash 3.2.x` (macOS), `bash 5.x` (Linux / WSL2). Zero blocker findings; only style/info notes remain.

### Changed
- README badges: `version 10.5.0`, `tests 1153 passing`, `IDEs 9 supported`.
- README: new **IDE matrix** table after Install, updated **Performance Tuning** numbers, new **v10.5 Roadmap** entry.
- `install.sh` USAGE: documents all 9 IDEs.
- `pyproject.toml`: bumped to `10.5.0`.

### Test suite
- 1153 passing (no new tests this version — the additions are docs / installer / bench code that is exercised by smoke runs in the bench tool).

## [10.1.0] — 2026-04-27

Inbox/outbox async pipeline, two production bugfixes, and dashboard observability for the worker. Backwards compatible: all new behaviour is opt-in.

### Added
- **Async enrichment worker** (`src/enrichment_worker.py`, migration `020_async_enrichment.sql`). Opt-in via `MEMORY_ASYNC_ENRICHMENT=true`. Moves the heavy LLM-bound stages of `save_knowledge` (quality gate, entity-dedup audit, contradiction detector, episodic event linking, wiki refresh) to a background daemon thread that consumes `enrichment_queue`. Drops `memory_save` p99 latency from ~2.5 s to ~460 ms on macOS, and from 30–40 s to ~300–1000 ms on WSL2 with a slow Ollama. Soft-drop semantic: a `quality_gate` `drop` verdict marks the row `status='quality_dropped'` after the INSERT (instead of blocking it).
- **Stale-processing recovery** in `enrichment_worker`. Rows stuck in `status='processing'` longer than `MEMORY_ENRICH_STALE_AFTER_SEC` (default 60 s) flip back to `pending` automatically. Covers worker process kills mid-stage.
- **Dashboard panel `⚡ v10.1 enrichment worker`** — depth, throughput per minute, p50/p95 ms per task, oldest pending age (color-coded by SLO band), and last 5 failures with their error message. New endpoint `GET /api/v10/enrichment-queue`.
- **5 new env knobs** for the worker: `MEMORY_ASYNC_ENRICHMENT`, `MEMORY_ENRICH_TICK_SEC`, `MEMORY_ENRICH_BATCH`, `MEMORY_ENRICH_MAX_ATTEMPTS`, `MEMORY_ENRICH_STALE_AFTER_SEC`.
- **`Performance tuning` README section** with sync-vs-async benchmark and tuning guidance for slow-LLM hosts.
- **17 regression tests**: 15 for the worker (enqueue/claim/idempotency/retry/soft-drop/daemon/stale-recovery), 4 for `_binary_search` edge cases, 1 for coref RU→EN guard.

### Fixed
- **`Store._binary_search` `ValueError: kth(=N) out of bounds (N)` on small candidate pools.** `np.argpartition` requires `kth STRICTLY < N`; tiny test projects (≤ 50 active embeddings) used to silently break `contradiction_log` because the save-path swallowed the exception in a generic `except`. Hot path now takes the whole pool when `n_candidates >= len(pool)`.
- **`coref_resolver` translating Russian → English.** `qwen2.5-coder:7b` (and Llama 3.x) interpreted the rewrite prompt as an instruction to switch language. Prompt now pins output language explicitly (`Do NOT translate. Do NOT switch language even partially.`) and tests assert the guard remains in the prompt.
- **`embed_provider` test fixtures** rejecting the `context=` kwarg passed by certifi-aware production callers (Python 3.13 macOS). Fixture `_capture_urlopen.fake()` now accepts forward-compatible kwargs.

### Changed
- `sqlite3.connect(check_same_thread=False)` for the `Store` connection so the enrichment worker thread can share it. Safe under WAL + busy_timeout=5000.
- Test suite: 1124 → 1153 passing (+29).
- Bumped version to `10.1.0`; `pyproject.toml` aligned.

## [10.0.0] — 2026-04-27

Beever-Atlas-inspired feature wave: 10 new pipeline stages, 5 new migrations, 153 new tests.

### Added
- **Quality gate (Beever 6-Month Test)** — synchronous LLM scorer (specificity / actionability / verifiability) with threshold 0.5, fail-open. Blocks low-signal records before INSERT. `MEMORY_QUALITY_GATE_ENABLED`, `MEMORY_QUALITY_THRESHOLD`.
- **Importance boost** — `critical / high / medium / low` field on knowledge rows; multiplies recall RRF score (×1.5 / ×1.2 / ×1.0 / ×0.8). Reserved for migration-blocking decisions and security incidents.
- **Canonical tag vocabulary** — 86 topics in `vocabularies/canonical_topics.txt`, normalised on save via embedding cosine + Levenshtein. Aliases under length 3 ignored.
- **Coref resolver** (opt-in via `MEMORY_COREF_ENABLED=true` or `coref=True` per save). Expands pronouns/deictics using last 20 records from the same session before INSERT.
- **Auto contradiction detector** — same-type/project semantic neighbours scored by LLM; `≥0.8` confidence → automatic supersession, `0.5–0.8` → flagged. Audit trail in `contradiction_log`.
- **Outbox / write-intent journal** — every `save_knowledge` call writes an intent row before any side-effects, allowing crash recovery on restart. `_reconcile_outbox_at_startup` replays committed intents.
- **Embedding-based entity dedup** — non-canonical tags get a second-chance lookup against active `graph_nodes` via cosine ≥ 0.85. Audit log in `entity_dedup_log`.
- **Episodic save events** — every save spawns an `event` node in `graph_nodes` with `MENTIONED_IN` edges to entity nodes. Enables queries like "show me saves where Postgres and Bob were mentioned together".
- **Smart query router** — bilingual (EN+RU) heuristic classifier on `memory_recall`; relational queries (wh-words / connectors / multiple entities) get a graph_search pass with a +1.3× RRF boost.
- **Per-project Markdown wiki digest** (`memory_wiki_generate(project)`) — Top Decisions / Active Solutions / Conventions / Recent Changes. Files land in `<MEMORY_DIR>/wikis/<project>.md`.

### Migrations
- `015_quality_importance.sql`, `016_contradictions.sql`, `017_outbox.sql`, `018_entity_dedup.sql`, `019_episodic_links.sql` — applied automatically by `_apply_sql_migrations` at startup.

### Changed
- `save_knowledge` returns a 5-tuple `(rid, was_dedup, was_redacted, private_sections, quality_meta)` — was 4-tuple in v9.

## [8.0.0] — 2026-04-19

Major feature wave: task workflow phases, structured decisions, cloud providers, activeContext live-doc, and many other quality-of-life improvements.

### Added
- **Cloud LLM providers** — `MEMORY_LLM_PROVIDER=openai|anthropic|ollama`. OpenAI-compat for OpenRouter, Together, Groq, DeepSeek, LM Studio, llama.cpp server. Per-phase routing: `MEMORY_TRIPLE_PROVIDER`, `MEMORY_ENRICH_PROVIDER`, `MEMORY_REPR_PROVIDER` with independent models.
- **Cloud embeddings** — `MEMORY_EMBED_PROVIDER=fastembed|openai|cohere` with dimension-mismatch safety gate that blocks catastrophic re-embed accidents.
- **`<private>...</private>` inline-tag** for automatic secret redaction in `save_knowledge`.
- **Session auto-compression** — `session_end(auto_compress=True)` generates summary/next_steps/pitfalls via LLM provider.
- **Progressive disclosure 3-layer workflow** — `memory_recall(mode="index")` returns compact ID+title+score, `memory_get(ids=[...])` batched full-content fetch. ~83% token saving vs default full recall.
- **Task complexity classifier** — `classify_task(description)` returns {level: 1-4, suggested_phases, estimated_tokens}.
- **Task phases state machine** — `task_create` / `phase_transition` / `task_phases_list` / `complete_task` with L1-L4 routing (van→plan→creative→build→reflect→archive). Migration 012_task_phases.sql.
- **Structured `save_decision`** — title + options + criteria_matrix + selected + rationale + discarded + auto multi-representation indexing. `memory_recall(decisions_only=True)` filter.
- **`activeContext.md` live-doc** — Obsidian markdown projection of session_init/end for human-readable session state. `MEMORY_ACTIVECONTEXT_VAULT` env override.
- **Phase-scoped rules** — `self_rules_context(project, phase="build")` with `phase:X` tag filter (zero migration). `rule_set_phase` MCP tool.
- **HTTP citation endpoints** — `/api/knowledge/{id}`, `/api/session/{id}` with related-graph expansion. HTML views at `/knowledge/{id}` and `/session/{id}`.
- **UserPromptSubmit hook** — captures user prompts into `intents` table (migration 013). `save_intent` / `list_intents` / `search_intents` MCP tools.
- **PostToolUse capture hook** — opt-in (`MEMORY_POST_TOOL_CAPTURE=1`) tool observation capture via deferred reflection queue.
- **Unified installer** — `install.sh --ide {claude-code|cursor|gemini-cli|opencode|codex}`. `install-codex.sh` is now a 3-line backward-compat shim.
- **15+ new MCP tools** — total count now 60+.
- **9 new src modules** — privacy_filter, llm_provider, embed_provider, task_classifier, task_phases, decisions, active_context, intents, recall_modes.
- **3 new migrations** — 011 privacy_counters, 012 task_phases, 013 intents.
- **2 new hooks** — user-prompt-submit.sh, post-tool-use.sh.
- **Donation link** updated to PayPal.Me/vbcherepanov.

### Fixed
- **Regression restore** — commit 2976ca1 ("docs(v7.0): sync README, install.sh, src refresh", 2026-04-17) accidentally reverted merged PR #5 (timeout config functions). Restored `get_triple_timeout_sec`, `get_enrich_timeout_sec`, `get_repr_timeout_sec`, `get_triple_max_predict` and related callers.
- **`has_llm()` phase-aware** — now consults provider.available() for cloud providers instead of only probing local Ollama. Previously `MEMORY_LLM_PROVIDER=openai` with Ollama offline would early-return False from all callers.

### Changed
- **Test suite** — 501 → 749 passing tests (+248).
- **Dashboard bind** — already on 127.0.0.1 (no change, maintaining security baseline).

## [7.0.0] — 2026-04-15

See git history for previous releases.
