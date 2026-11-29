# ctfdash

`ctfdash` is a reusable terminal dashboard for CTFd contests and parallel solver runs. It synchronizes the challenge list and the first three competitor solves from CTFd. External runners report task state and structured logs through a small CLI event protocol.

## Install from Git

```bash
git clone https://github.com/1byteis8bit/ctfdash.git ctfdash
cd ctfdash
./install.sh
```

The installer creates a repository-local virtual environment and links `ctfdash` into `~/.local/bin`. It also registers that directory in `~/.profile` and the active Bash/Zsh startup file. To make the command work immediately in the shell that launched the installer, it places a second link in an already-active user-writable PATH directory. If none exists, it asks for `sudo` once and uses `/usr/local/bin`. No `source`, `export`, terminal restart, or `hash -r` step is required. Update with `git pull`; rerun the installer only after moving the repository or changing package metadata.

## Create a contest project

Run the interactive wizard. Contest settings are deliberately asked as questions rather than command-line flags.

```bash
mkdir ctf_name
cd ctf_name
ctfdash init
```

The wizard writes `ctfdash.toml` and creates `.ctfdash/state.sqlite3`. API token values are never written to configuration. Export the environment variable selected by the wizard, then synchronize:

```bash
export CTFD_TOKEN='...'
ctfdash sync
ctfdash dashboard
```

`sync` also writes each problem statement and its attachments under
`.ctfdash/challenges/<challenge-id>/`. Repeated synchronizations reuse an
already downloaded attachment when its CTFd source path has not changed.

## Live finals automation

Start the uploader watcher before the contest. It waits for `start_utc`, polls
CTFd every three seconds by default, downloads new attachments, and adds the
new tasks to the dashboard:

```bash
ctfdash watch --project ./whitcon-2026
```

Run the full solver orchestrator in a second terminal (or use this command by
itself, because it includes the watcher):

```bash
ctfdash automate --project ./whitcon-2026 --max-parallel 4
ctfdash dashboard --project ./whitcon-2026
```

Every initial or restarted primary Codex session is forced to the primary
profile regardless of the user's global Codex configuration. A fallback forks
the current thread so its conversation is retained while `fast` and Daybreak
are applied as fresh thread settings. The general flow opens one fresh primary
session before that fallback.

| Scope | Direct-refusal action | Model profile |
| --- | --- | --- |
| Every initial session | Start here | `gpt-6.2-sol`, `xhigh`, `ultrafast`, standard cyber access |
| General category, initial session | 10 direct refusals: open a fresh session with `이전문제 풀던거 마저 이어풀어` | Primary |
| General category, fresh session | 3 direct refusals: switch model | `gpt-5.6-sol`, `max`, `fast`, `daybreak_blue` |
| `pwn`, `pwnable`, or `web` | 5 direct refusals in the only primary session: switch model | Fallback |

A direct refusal and a stalled alternative answer both trigger the next
`continue` turn. Alternative answers have their own counter and do not advance
the direct-refusal thresholds. The dashboard shows `P` for the primary profile,
`D` for the Daybreak fallback, and `R<n>` for the current session's direct
refusal count.

Existing project files inherit these defaults without modification. New
projects include an `[automation]` section where the polling interval,
parallelism, prompts, thresholds, and both model profiles can be adjusted.

For a Cloudflare browser session, create the configured session file with mode `0600`:

```json
{
  "user_agent": "Mozilla/5.0 ...",
  "cookies": [
    {"name": "session", "value": "...", "domain": "play.example.com", "path": "/"},
    {"name": "cf_clearance", "value": "...", "domain": ".example.com", "path": "/"}
  ]
}
```

## Runner events

Challenges must be synchronized before events are accepted. Columns are defined by the setup wizard.

```bash
ctfdash emit task.started --challenge 25 --column D2
ctfdash emit task.session --challenge 25 --column D2 --index 2
ctfdash emit task.succeeded --challenge 25 --column D2 --candidate 'flag{example}'
ctfdash emit task.failed --challenge 26 --column D2 --reason timeout_30m

printf '%s\n' 'solver explanation' | \
  ctfdash emit log.codex --challenge 25 --column D2 --stdin

printf '%s\n' 'python solve.py' | \
  ctfdash emit log.command --challenge 25 --column D2 --stdin
```

Each event accepts `--event-id` for idempotent retry and `--at` with an offset-aware ISO 8601 timestamp. `ctfdash ingest --stdin` accepts the same version-1 events as NDJSON.

The dashboard reads SQLite in WAL mode directly, so the dashboard and runners do not need a shared daemon. Click a condition cell to open that task's structured transcript. Use `1` for focus mode, `2` for Codex-only mode, `3` for raw JSONL, and `q` or `Ctrl+C` to return.

## Local clean-room solver runs

For challenges that do not come from a live CTFd instance, create a local project and make each agent track a column:

```bash
ctfdash init-local ./dashboard --title MOBIUS_LINKER \
  --column SOLVER="GPT-5.6 Sol xhigh fast + Daybreak solver"
ctfdash add-challenge --project ./dashboard --id 1 --name MOBIUS_LINKER --category rev
ctfdash emit task.started --project ./dashboard --challenge 1 --column SOLVER
```

Use `log.pivot` for a reproducible foothold and `log.research` for reference or
writeup candidate notes. A pivot-only success does not need a flag candidate:

```bash
printf '%s\n' 'Recovered and validated the archive record layout' | \
  ctfdash emit log.pivot --project ./dashboard --challenge 1 --column SOLVER --stdin
ctfdash emit task.succeeded --project ./dashboard --challenge 1 --column SOLVER
```

Local projects intentionally reject `ctfdash sync`; challenges are managed with `add-challenge`.
Validation and reproduction are phases of the `SOLVER` task.
`ctfdash automate` opens configured solver columns as independent primary sessions using
`gpt-6.2-sol`, `xhigh`, and `ultrafast`. The configured refusal policy controls
the `gpt-5.6-sol` Daybreak fallback.

