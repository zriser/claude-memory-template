# claude-memory

A persistent, self-maintaining memory for Claude Code. Plain markdown in a git
repo (Obsidian-friendly), with hooks and timers that capture what you learn in
each session, compile it into durable notes overnight, and inject the right
slice of it into the next session.

Every Claude Code session produces knowledge — decisions, patterns, mistakes,
project state. Without a memory system it evaporates when the session ends.
This captures it automatically, keeps it tidy, and makes it searchable.

## Features

- **Automatic capture** — `SessionEnd` hook plus a 30-minute sweep that catches every idle session, even when no hook fired
- **Incremental capture** — long-running sessions are re-captured as they grow; only the new part is read
- **Nightly compile** — daily logs become decision / pattern / mistake / concept notes, with supersession fields and a self-growing structure map
- **Fit-to-budget session brief** — alerts, a resume nudge, the MEMORY.md head, the structure map, this project's working notes, recent logs and active projects, trimmed to a byte budget
- **`/recall`** — hybrid search (BM25 keyword leg, plus an optional semantic leg via a local Ollama) that answers with cited notes
- **`/pickup`** — "where did we leave off?" across all projects; `/pickup save` writes a resume note
- **Self-checks** — morning capture-gap and vault-drift alerts (MEMORY.md byte budget, expired `review-by:`, index drift) shown in the next session
- **Lifecycle** — the compile agent decides when a project is done; a deterministic mover archives (and resurrects) it
- **Weekly curation** — an LLM pass merges duplicates and fixes orphans, then commits with fixed pathspecs
- **Two privacy guards** — a write-time PreToolUse guard and a git pre-commit guard sharing one BLOCK/WARN denylist; office documents kept out of git
- **Subagents** — memory-vault-linter, memory-auditor, security-reviewer, architect, code-reviewer, deploy-verifier, repo-auditor
- **Optional extras** — Windows-native Claude Code bridge (WSL), weekly repo audit, Claude Desktop "Cowork" transcript capture

## How it works

```
  Claude Code session
        │ SessionStart ──► session-start.py ──► context injected (≤ 9.5 KB)
        │ PreToolUse   ──► pretooluse-pii-guard.py (Write|Edit|MultiEdit into the vault)
        │ PreCompact   ──► pre-compact-backup.py ──► sessions/backup-*.jsonl
        │ SessionEnd   ──► flush.py (background) ──┐
        ▼                                           │
  every 30 min: sweep-agent-jobs.py ──► flush.py ───┴──► daily/YYYY-MM-DD.md
                                                         work/working/<project>.md
  02:30 nightly: compile.py ──► brain/ patterns/ mistakes/ wiki/ MEMORY.md,
                 structure-map "Learned (auto)"; then embed.py index (if Ollama),
                 archive-mover.py, curate.py --commit-only (nightly git commit)
  09:00 daily:   check-capture-gap.py ──► ALERT-capture-gap.md
                 archive-mover.py; check-vault-drift.py ──► ALERT-vault-drift.md
  Sun 03:30:     curate.py ──► duplicate merges, orphans, links ──► commit
                 (+ push, only with CLAUDE_MEMORY_PUSH=1)
```

**Capture.** Claude Code passes the `SessionEnd` hook a JSON payload on stdin
with `transcript_path`. `flush.py` extracts insights and appends them to
`daily/YYYY-MM-DD.md` under a `**source:** <transcript>` marker (the dedup
key), plus one "where I left off" line to `work/working/<project>.md`. Hooks
are best-effort — a killed terminal never fires one — so the **sweep timer is
the guarantee**: it flushes any transcript that is at least 10 KB, idle 30
minutes, modified in the last 72 hours and not yet captured (at most 5 per
sweep). A captured transcript that grows by 100 KB of new conversation is
captured again from its recorded offset.

**Compile.** At 02:30, `compile.py` turns uncompiled daily logs into notes,
updates MEMORY.md and `wiki/index.md`, appends structural facts to the
structure map's `## Learned (auto)`, and stamps `supersedes:` /
`superseded-by:` / `valid-until:` when a new note replaces an old one.

**Inject.** At session start, `session-start.py` builds the brief. When it is
over budget, sections shrink in this order: Active Projects, Recent Session
Logs, Structure Map, Memory Index, Working Notes. Pipeline alerts and the
pickup count are kept whole unless they alone exceed the budget; then the
lowest-priority sections are cut first, alerts last, each with a
`[trimmed …]` marker, so the brief never exceeds the budget.

**Feedback-loop guards.** Every Claude session the pipeline starts carries
`CLAUDE_MEMORY_PIPELINE=1` and a `[claude-memory-pipeline]` first line;
session-start stays silent for it and capture skips it. Sessions started by an
agent orchestrator can be marked as disposable workers (`CLAUDE_MEMORY_WORKER`)
so their untrusted input is never captured.

## Prerequisites

- **Linux or WSL2** with **systemd** for the timers (WSL: `[boot] systemd=true` in `/etc/wsl.conf`). macOS works for the hooks and scripts; schedule the timers' commands with launchd or cron yourself.
- **Python 3.10+**, **git**, **bash**
- **Claude Code** installed and logged in (`claude` on your PATH)
- Optional: **Ollama** with `nomic-embed-text` for semantic `/recall`
- Optional: **Obsidian** (+ Dataview) to browse the vault and `dashboard/`

## Install

### 1. Clone

Use this repo as a template (GitHub "Use this template") so your vault is your
own **private** repo, then clone it:

```bash
git clone git@github.com:your-org/claude-memory.git ~/claude-memory
cd ~/claude-memory
```

> **Warning: use your own PRIVATE repo.** Your vault will hold your notes,
> decisions and session extracts. Never push it to this public template or
> to a public fork. The pipeline commits locally and **never pushes unless you
> set `CLAUDE_MEMORY_PUSH=1`** in `~/.config/claude-memory/env`, and even then
> it refuses any `origin` push URL containing `claude-memory-template` (so give
> your private repo a different name). If you cloned the
> template directly, repoint it first:
> `git remote set-url origin git@github.com:<you>/<your-private-repo>.git`.

`~/claude-memory` is the default everywhere. Another location works too —
setup rewrites the paths for you — as long as the path has no spaces, tabs,
`&`, `|`, backslashes or newlines.

### 2. Run setup

```bash
bash setup-new-vault.sh                          # asks a few questions
bash setup-new-vault.sh --yes --owner "Your Name"   # non-interactive
```

It is idempotent (safe to re-run) and:

- creates the full folder taxonomy, `MEMORY.md`, the structure map, the catalogs and `dashboard/Home.md`
- copies `.pii-denylist.example` → `.pii-denylist` (gitignored, `chmod 600`) and installs the git **pre-commit guard**
- writes `~/.config/claude-memory/env` from `config.example.env` (every setting commented out)
- creates `.venv` and installs `requirements.txt` (skip with `--no-venv`)
- writes `hooks/settings.generated.json` — the hook block with your real paths

Other options: `--vault PATH` (set up a vault in another folder, copying the
system files there), `--update` (refresh scripts, agents, commands and
templates from a newer clone — never touches your notes), `--link-claude-md`,
`--link-commands`, `--merge-settings`, `--install-timers`. On a second
machine, clone your vault and run `bash bootstrap-memory.sh`.

### 3. Wire the hooks

Merge `hooks/settings.generated.json` into `~/.claude/settings.json` by hand,
or rerun setup with `--merge-settings`. It backs the file up first and keeps
your other hooks. Hooks from an earlier claude-memory install, such as an old
vault path, are replaced, and each one is printed. If nothing changed, the
file isn't rewritten. A malformed `settings.json` is left untouched, with a
warning. The generic version, with
`~/claude-memory` paths, is `hooks/settings-snippet.json`:

| Event | Runs |
|---|---|
| `SessionStart` | `session-start.py` — injects the brief |
| `PreCompact` | `pre-compact-backup.py` — backs up the transcript |
| `SessionEnd` | `flush.py` in the background, payload piped on stdin, `ANTHROPIC_API_KEY` unset |
| `PreToolUse` (`Write\|Edit\|MultiEdit`) | `pretooluse-pii-guard.py` — denies BLOCK-pattern writes into the vault |

Never wire `flush.py` to the `Stop` hook: Stop fires after every assistant
turn, so a long session would start dozens of concurrent flushes.

Optional: `--link-claude-md` symlinks `~/.claude/CLAUDE.md` to the vault's
`CLAUDE.md` (loaded in every session), and `--link-commands` symlinks
`/recall`, `/pickup`, `/capture-latest` and the agents into `~/.claude/`. Then
fill in the `YOUR_…` sections of `CLAUDE.md`.

### 4. Install the timers

```bash
bash scripts/install-timers.sh                  # sweep, compile, gapcheck, curate
bash scripts/install-timers.sh --render /tmp/u  # only render the units, to review them
sudo loginctl enable-linger "$USER"             # keep them running when logged out
```

Run this yourself: enabling recurring jobs is persistence, which Claude Code's
auto mode will rightly refuse to do for you.

### 5. Optional: Ollama (semantic `/recall`)

```bash
ollama pull nomic-embed-text
echo 'OLLAMA_HOST=http://localhost:11434' >> ~/.config/claude-memory/env
.venv/bin/python scripts/embed.py index
```

Off by default, and off means **no network call at all**: `/recall` uses its
keyword leg and says so. `CLAUDE_MEMORY_OLLAMA=auto` probes localhost,
`host.docker.internal` and the WSL default gateway (for Ollama on the Windows
host). Once enabled, the nightly compile unit refreshes the index.

### 6. Optional: Windows-native Claude Code

If you also run Claude Code natively on Windows with the vault in WSL, see
[`scripts/windows-hooks/README.md`](scripts/windows-hooks/README.md): three
small hooks that call into WSL, plus
`CLAUDE_MEMORY_EXTRA_TRANSCRIPT_ROOTS=/mnt/c/Users/<you>/.claude/projects` so
the sweep sees Windows transcripts.

### 7. Verify

```bash
python3 scripts/utils.py                        # config, transcript roots, auth tiers
systemctl --user list-timers 'claude-memory-*'
```

Open a Claude Code session, do some work, exit. Within a minute
`sessions/flush.log` shows the flush and `daily/` has today's log.

## Auth tiers

The LLM steps (flush, compile, curate, `lint.py --contradictions`, `query.py`)
try, in order:

| Tier | Method | Cost |
|---|---|---|
| 0 | `flush.py --local` only: a local Ollama model | free |
| 1 | Claude Agent SDK (`claude-agent-sdk`), using your Claude Code login | your subscription |
| 2 | Anthropic API (`anthropic`), **only with `--use-api`** and `ANTHROPIC_API_KEY` set | pay per token |
| 3 | `claude -p` (headless Claude Code) | your subscription |

Every one of them drops `ANTHROPIC_API_KEY` from its environment before
starting Claude (Tier 2 gets the key passed explicitly), so a key in your
shell profile is never billed by accident. Runs are logged to `sessions/cost.log`, with per-run warn/abort
thresholds. `python3 scripts/utils.py` shows which tiers are available.

## Privacy model

The vault is meant to be a **private** repo. The full rules are in
`CLAUDE.md`; in short, material is tiered by **who can reach it**:

- **Tier A — exposed** (public repo, paste, ticket, screenshot): rotate the secret.
- **Tier B — private** (this repo, a transcript, a local file): move the value to `~/.secrets/`, leave a pointer, no rotation.
- **Tier C — not an incident**: hostnames, LAN IPs, container numbers, ports, repo paths, document and record IDs.

Never written, whatever the tier: person-tied compensation figures, government
identifiers, dates of birth. Context-injected files (MEMORY.md, `work/active/`,
`work/working/`, `work/pickup/`, the structure map, recent `daily/`) never
hold credentials, because they are re-sent into every session.

Enforcement lives in five places, which must change together: `CLAUDE.md`;
the two guards and `.pii-denylist` (`## BLOCK` refuses, `## WARN` advises;
neither guard ever prints the matched value); `flush.py`'s extraction prompt;
`curate.py`'s prompt; and the security-reviewer agent. `*.docx`, `*.xlsx`,
`*.pptx` and similar files are gitignored, because the guards can't read
inside zips.

## Configuration

Settings come from the environment, else from `~/.config/claude-memory/env`
(`KEY=value` lines; every systemd unit reads it too). All are optional;
`config.example.env` lists them with comments.

| Variable | Default | Purpose |
|---|---|---|
| `CLAUDE_MEMORY_CONFIG` | `~/.config/claude-memory/env` | Path of the config file itself |
| `CLAUDE_MEMORY_STATE_DIR` | `~/.local/state/claude-memory` | Locks and capture offsets |
| `CLAUDE_MEMORY_EXTRA_TRANSCRIPT_ROOTS` | — | Extra transcript folders for the sweep and gap check, `:`-separated |
| `CLAUDE_MEMORY_COWORK_ROOT` | off | Claude Desktop Cowork session root (`<session>/audit.jsonl`) |
| `CLAUDE_MEMORY_EXCLUDE_PROJECT_RE` | `--local-state-[\w.-]+-cwd$` | Project-folder names never captured (headless services); empty disables |
| `CLAUDE_MEMORY_CLAUDE_CLI` | auto | Explicit path to `claude` (timers run with a bare PATH) |
| `CLAUDE_MEMORY_CONTEXT_BUDGET` | `9500` | Session brief budget, bytes |
| `CLAUDE_MEMORY_RECENT_DAYS` | `3` | Days of daily logs in the brief |
| `CLAUDE_MEMORY_BACKUP_KEEP_DAYS` | `30` | Delete transcript backups after N days (0 = keep) |
| `CLAUDE_MEMORY_PRUNE_DAILY_DAYS` | `60` | Delete *compiled* daily logs after N days, only once git has them committed unchanged (0 = keep) |
| `OLLAMA_HOST` | off | Ollama server for embeddings and Tier 0 |
| `CLAUDE_MEMORY_OLLAMA` | off | `auto` probes for Ollama; `off` forces it off even with `OLLAMA_HOST` set |
| `CLAUDE_MEMORY_EMBED_MODEL` | `nomic-embed-text` | Embedding model |
| `CLAUDE_MEMORY_LOCAL_MODEL`, `CLAUDE_MEMORY_LOCAL_NUM_CTX`, `CLAUDE_MEMORY_LOCAL_TIMEOUT` | `gpt-oss:20b`, `16384`, `600` | `flush.py --local` (Tier 0) |
| `CLAUDE_MEMORY_PUSH` | `0` | `1` = the weekly curation also runs `git push origin HEAD` (your **private** repo); refused if an origin push URL contains `claude-memory-template` |
| `CLAUDE_MEMORY_PROJECTS_DIR` | off | Folder of repos for the weekly repo audit |
| `CLAUDE_MEMORY_REPO_AUDIT_LLM` | `0` | `1` = also ask the repo-auditor agent for a verdict per repo |
| `CLAUDE_MEMORY_WORKER` | — | Set by an orchestrator in a disposable worker's env: no context, never captured |
| `CLAUDE_MEMORY_WORKER_REGISTRY` | off | JSON file of worker session ids, same effect |
| `CLAUDE_MEMORY_PIPELINE` | — | Set by the pipeline on its own spawns (don't set it yourself) |
| `FLUSH_NO_COMPILE` | — | Set by the sweep so a batch of flushes doesn't start compiles |
| `CLAUDE_MEMORY_EMBED_BY_UNIT` | — | Set by the compile unit, which refreshes embeddings itself, so compile doesn't start a second refresh |
| `CLAUDE_MEMORY_PYTHON` | `.venv/bin/python`, else `python3` | Interpreter for `capture-latest.sh` and the Windows hooks |
| `CLAUDE_MEMORY_DIR`, `WIN_USER` | `~/claude-memory`, `$USER` | Windows bridge only |

**Weekly repo audit:** set `CLAUDE_MEMORY_PROJECTS_DIR=~/projects`, then run
`bash scripts/install-timers.sh --with-repo-audit`. It writes a triage table
to `dashboard/repo-audit.md` every Monday.

**Project aliases for `/pickup`:** if a project's folder name differs from its
`work/active/` note, map it in `work/project-aliases.json`
(`{"old-name": "active-slug"}`).

## Daily use

- Just work. Capture, compile and curation run themselves.
- `/recall <question>` — search the vault and get a cited answer.
- `/pickup` — open loops across projects; `/pickup save` before you stop mid-task.
- "save this session" — Claude writes `sessions/YYYY-MM-DD-topic.md`.
- `/capture-latest` — flush the newest transcript now instead of waiting for the sweep.
- `⚠ PIPELINE ALERTS` in the brief means something needs a look; each `ALERT-*.md` clears itself when its check passes again.

## Layout

```
brain/{people,vendors,decisions,architecture,ops,concepts,reference,mcp-servers,skills}/
patterns/  mistakes/  wiki/          durable notes (compiled + hand-written)
work/active/  work/archive/YYYY/     project status, lifecycle-managed
work/working/  work/pickup/          per-project scratchpads, saved resume points
daily/                               raw extracts (pruned 60 days after compile, once committed)
sessions/                            logs, human session summaries, backups (gitignored)
raw/  dropzone/  dashboard/  templates/   sources, transit, Obsidian views, note templates
scripts/ (+ systemd/, tests/, windows-hooks/)   the pipeline
.claude/ (CLAUDE.md, agents/, commands/)        vault-only rules, subagents, slash commands
MEMORY.md  CLAUDE.md                 the index (head injected) and the identity/rules file
```

## Troubleshooting

| Symptom | Check |
|---|---|
| Nothing in `daily/` | `tail sessions/flush.log sessions/sweep.log`; `systemctl --user list-timers 'claude-memory-*'`; `python3 scripts/utils.py` shows the roots and tiers |
| `ALERT-capture-gap.md` | The sweep didn't run or every tier failed; the alert lists the transcripts and the recovery command |
| No memory context in sessions | `echo '{"cwd":"'$PWD'"}' \| python3 scripts/session-start.py` must print JSON with `hookSpecificOutput`; check the hook path in `~/.claude/settings.json` |
| Timers fail with "claude not found" | Set `CLAUDE_MEMORY_CLAUDE_CLI` in the config file |
| `/recall` says keyword-only | Expected without Ollama; set `OLLAMA_HOST` and run `scripts/embed.py index` |
| Commit refused by the PII guard | It names the denylist line and the files, never the value. Move the value to `~/.secrets/` and commit a pointer; bypass deliberately with `git commit --no-verify` |
| A long session's later work is missing | Incremental capture waits for 100 KB of growth; `python3 scripts/capture-offset.py show` lists the offsets |
| Compile failed | `ALERT-compile-failed.md` says what landed; `journalctl --user -u claude-memory-compile.service -n 50` |

## Tests

```bash
python3 -m unittest discover -s scripts/tests    # or: python3 -m pytest -q scripts/tests
```

Standard library only, synthetic data, temp dirs and temp git repos; no
network and no real `claude` calls.

## What's new

Since the previous version of this template:

- **Capture you can trust**: a 30-minute sweep timer (the guarantee), incremental capture with offsets for long sessions (`capture-offset.py`), a morning capture-gap alert, and a `SessionEnd` hook that reads the real stdin payload (the old `$CLAUDE_TRANSCRIPT_PATH` variable never existed).
- **Timers**: nightly compile (plus embeddings refresh and nightly commit), morning checks, weekly curation, optional weekly repo audit — `scripts/install-timers.sh` renders them for your paths.
- **Session brief**: fit-to-budget with a trim order, ALERT files, the pickup count, per-project working notes, the structure map, and only the MEMORY.md head (skipped when a CLAUDE.md already @imports it).
- **Retrieval**: `/recall` with a BM25 keyword leg and an optional Ollama semantic leg; `/pickup`.
- **Upkeep**: `check-vault-drift.py` (40 KB / 400-character MEMORY.md budget, expired `review-by:`, index drift, uncompiled backlog, dropzone residents), the `archive-mover.py` lifecycle, `curate.py` weekly curation, supersession fields.
- **Privacy**: the PreToolUse write guard and the pre-commit guard on a BLOCK/WARN denylist that never echoes values; office files gitignored; the reachability-based tier model.
- **Safety**: pipeline and worker guards against capture feedback loops; the paid API only with `--use-api`, and `ANTHROPIC_API_KEY` never handed to a Claude child process.
- **Setup**: non-interactive, idempotent `setup-new-vault.sh`; `bootstrap-memory.sh` for new machines; a config file instead of hardcoded paths.
- Seven subagents, three slash commands and a unittest suite.

## Credits

Based on Andrej Karpathy's LLM-wiki pattern: plain markdown that an LLM keeps
compiled. See `LICENSE`.
