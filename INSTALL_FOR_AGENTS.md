# Installing total-agent-memory: a runbook for a coding agent

This file is written for an AI coding agent that a person asked to install
total-agent-memory (TAM). Follow the steps in order and report the result of
each one. If a step fails, stop and show the person the command and its output;
do not improvise a different install method.

Rules for the whole run:

- Do not edit client configuration files by hand. `tam setup` writes them, keeps
  a copy of the previous file next to it and checks the result.
- Do not print API keys or tokens. When a report includes a configuration file,
  leave credential values out.
- Do not delete or move an existing memory directory (`~/.tam` by default). It
  holds the person's data.

## 1. Check the requirements

```bash
python3 --version
```

TAM needs Python 3.11 or newer. If the version is older, tell the person and
stop.

## 2. Install the package

Use one of these, in this order of preference:

```bash
pipx install total-agent-memory
```

```bash
uv tool install total-agent-memory
```

```bash
python3 -m venv ~/.tam/.venv && ~/.tam/.venv/bin/pip install total-agent-memory
```

With the third form the commands below are `~/.tam/.venv/bin/tam`.

Check the install:

```bash
tam --version
```

## 3. Preview what setup will change

```bash
tam setup --non-interactive --mode personal --clients detected --dry-run
```

This lists the clients that were found and the entry that would be written to
each configuration file. Nothing is written. Show the list to the person.

## 4. Register the server

```bash
tam setup --non-interactive --mode personal --clients detected
```

For Claude Code this also installs the capture hooks and the memory skills;
add `--no-hooks` or `--no-skills` if the person does not want them.

The command prints the path of every backup it made. If it reports a
configuration file it could not parse, it has not changed that file: show the
message to the person.

To register one client only, replace `detected` with its id: `claude-code`,
`claude-desktop`, `codex`, `cursor`, `windsurf`, `gemini-cli`, `cline` or
`opencode`.

## 5. Keep the models out of the temporary directory

The first start downloads about 370 MB of models. By default they land in the
system temporary directory, which macOS clears from time to time. Tell the
person to add this to their shell profile, or add it for them if they ask:

```bash
export TAM_MODEL_CACHE=~/.tam/models
```

## 6. Verify

```bash
tam doctor
```

`doctor` reports each check as OK, WARN, FAIL or skip, with the command that
fixes it. Report every WARN and FAIL line to the person. A warning about the
shared daemon is expected on a new install: prompt hints work without it, only
more slowly.

## 7. Tell the person what to do next

- Restart the client (Claude Code, Codex, Cursor and so on). A running client
  keeps the old configuration until it restarts.
- In the client, ask the agent to remember one fact, start a new session and
  ask for it back.
- `tam uninstall --dry-run` shows what removing TAM would change. The memory
  directory is kept unless the person asks for it to be deleted.

More detail: [installation guide](docs/installation.md),
[configuration](docs/configuration.md).
