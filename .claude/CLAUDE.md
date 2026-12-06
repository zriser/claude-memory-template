# Vault Authoring Mechanics

Loaded only in sessions working inside the vault (Claude Code reads
`<cwd>/.claude/CLAUDE.md`). These procedures stay out of the always-loaded root
`CLAUDE.md` so they cost no context in unrelated projects. Identity, privacy
rules and session-end behavior live in the root `CLAUDE.md`.

---

## Before Creating a New Note
1. Search for existing notes on the topic: `grep -ri "keyword" brain/ patterns/ mistakes/ work/ wiki/` (or `/recall keyword`)
2. If a related note exists, UPDATE it rather than creating a duplicate
3. Only create a new note if nothing existing covers the topic
4. Start from a template in `templates/` — it stamps consistent frontmatter

## Required Frontmatter
```yaml
---
title: "Title Here"
tags: [tag1, tag2]
created: YYYY-MM-DD
updated: YYYY-MM-DD
---
```

`category` is **not required** — the folder encodes the category. Keep `category:` as an optional field for notes that span folders.

**Optional: `review-by: YYYY-MM-DD`** — for notes recording **volatile state** (deploy status, balances, "currently blocked on X"), with a sensible horizon (~30–60 days). Durable knowledge (how something works, why a decision was made) gets no `review-by`. The morning drift check (`scripts/check-vault-drift.py`) flags expired ones in `ALERT-vault-drift.md`; on expiry, re-verify the fact, then bump or remove the field. Decay is for state, not knowledge.

**Optional: supersession fields** — when a new note wholesale REPLACES an old note's answer (decision reversed, process redesigned — not a mere update), stamp the new note with `supersedes: "[[old/path]]"` and set on the old note `valid-until: YYYY-MM-DD` + `superseded-by: "[[new/path]]"`. `valid-until` is terminal ("this stopped being true then") — unlike `review-by`, never bump it. `/recall` down-ranks expired notes below live results but keeps them listed for audit. This makes retire-don't-delete queryable. compile.py stamps these automatically when a compile supersedes a note; apply them by hand too.

## Wiki Links
- Use `[[Note Title]]` for cross-references; Obsidian auto-resolves if unique
- For disambiguation, use folder paths: `[[brain/people/alex-example]]`
- When creating a note, add backlinks from related existing notes

## What Goes Where

| Content | Folder |
|---|---|
| Individual contact | `brain/people/` |
| Vendor / partner company | `brain/vendors/` |
| Business or technical decision | `brain/decisions/` |
| Architectural choice (system design) | `brain/architecture/` |
| Process / SOP / procedure | `brain/ops/` |
| Domain concept (how it works) | `brain/concepts/` |
| Reference card (IDs, addresses, where things live) | `brain/reference/` |
| MCP server catalog entry | `brain/mcp-servers/` |
| Slash command / skill | `brain/skills/index.md` + linked file |
| Reusable approach | `patterns/` |
| Anti-pattern / lesson learned | `mistakes/` |
| Active project status | `work/active/` |
| Per-project rolling scratchpad (auto, flush.py) | `work/working/` |
| Saved "resume here" session state (`/pickup save`) | `work/pickup/` |
| Completed project | `work/archive/YYYY/` |
| Structure map (always injected, self-growing) | `brain/reference/structure-map.md` |
| Compiled wiki article (LLM) | `wiki/` |
| Daily extract (auto) | `daily/YYYY-MM-DD.md` |
| Ingested source material | `raw/` |
| Working-file handoff (transit, not storage) | `dropzone/` tracked; `dropzone/private/` gitignored |
| Transcript backups (gitignored) | `sessions/backup-*.jsonl` |
| Human session summary | `sessions/YYYY-MM-DD-topic.md` |
| Obsidian view | `dashboard/` |
| Note template | `templates/` |

**Mental model:** who / what-happened / how-to / what-something-is.
- Who → `brain/people/` or `brain/vendors/`
- What-happened → `brain/decisions/` / `mistakes/` / `sessions/` / `daily/`
- How-to → `brain/ops/` (specific to you) or `patterns/` (general)
- What-something-is → `brain/concepts/` / `brain/architecture/` / `brain/mcp-servers/` / `brain/skills/`

## Project Lifecycle (auto-archive)

`work/active/` is **agent-curated** — you don't have to curate it by hand. Split of duties:

- **Decide (LLM):** the nightly compile agent archives a note by setting `status: archived` + `archived_at: YYYY-MM-DD` in frontmatter (finished, superseded/renamed, or ~45+ days dormant with nothing pending externally), and **resurrects** an archived note by setting `status: active` when its project reappears in daily logs. Frontmatter only — it never moves files.
- **Move (deterministic):** `scripts/archive-mover.py` (post-compile + the 09:00 check) relocates `work/active/ ↔ work/archive/{year}/` in both directions, rewrites path-style wikilinks vault-wide, and keeps MEMORY.md's `## Active Projects` section in sync.

Archiving is a shelf, not a shredder: `work/archive/` is in the `/recall` index, and mentioning an archived project in a session brings it back on the next compile. Manual override is just setting `status:` yourself — the mover honors it either way. Statuses `archived`, `complete` and `renamed` all archive.

## Capture Model: the sweep guarantees, hooks accelerate

- **The 30-minute sweep (`claude-memory-sweep.timer`) is the capture guarantor** for every transcript under the configured roots (`~/.claude/projects` plus `CLAUDE_MEMORY_EXTRA_TRANSCRIPT_ROOTS`, plus the optional Cowork root). It flushes a transcript once it is ≥10 KB, idle ≥30 min, modified in the last 72 h, and holds a real conversation. Late captures land on the session's own date via `flush.py --date`.
- **Incremental capture:** a captured transcript that keeps growing (a long-lived session) is re-swept once it grows by ≥100 KB; flush reads only what came after its recorded offset (`scripts/capture-offset.py show` lists the offsets).
- **SessionEnd hooks are best-effort accelerants.** A killed terminal never fires one; the sweep catches it anyway.
- **Excluded from capture:** pipeline-spawned sessions (the `CLAUDE_MEMORY_PIPELINE` env var + the `[claude-memory-pipeline]` sentinel), disposable worker sessions (`CLAUDE_MEMORY_WORKER` + the `[claude-memory-worker]` sentinel), and headless service runs matched by `CLAUDE_MEMORY_EXCLUDE_PROJECT_RE`.
- `capture-latest.sh` / `/capture-latest` only force an immediate flush instead of waiting for the sweep.
- **Verification is layered:** the 09:00 `check-capture-gap.py` (uncaptured transcripts → `ALERT-capture-gap.md`) and `check-vault-drift.py` (index drift, expired `review-by:`, uncompiled backlog, MEMORY.md budget, dropzone residents → `ALERT-vault-drift.md`); session-start injects any `ALERT-*.md`.

## Working Files & Structure Map

- **`work/working/<project-slug>.md`** — rolling per-project scratchpad. flush.py appends one "where I left off / next step / gotcha" line per session (last 20 kept); session-start injects it only when the session's cwd basename matches the slug. Scratchpad, not knowledge — durable insights still flow through daily logs → compile. Not in the `/recall` index.
- **`work/pickup/<project-slug>.md`** — saved "resume here" state, written only by `/pickup save` and deleted when the work resumes. Never automatic: "this needs picking up" is your intent and no extractor can infer it. `/pickup` merges these with the newest `work/working/` line per project, **anchored to `work/active/*.md` stems** so a project whose slug drifted still reads as one row (known drift goes in `work/project-aliases.json`). Session start injects a **count only** — still treat the files as context-injected (no credential values).
- **`brain/reference/structure-map.md`** — always-injected "where things live" map (vault layout, repos, services). compile.py appends durable structural facts to its `## Learned (auto)` section (deduped, ≤25 lines). Structure only, never status — status lives in `work/active/`.

## Catalogs

- **MCP servers:** new or updated servers → `brain/mcp-servers/<server>.md` plus a one-line entry in `brain/mcp-servers/index.md`
- **Skills & slash commands:** new or updated → entry in `brain/skills/index.md` with scope (project vs global), file path, MCP dependencies. Link only; don't copy skill contents into the index.

## Obsidian Integration (optional)

- Open the vault folder as an Obsidian vault. If you work from WSL and Windows, keep the vault on the Windows drive and symlink it into WSL (`ln -s /mnt/c/Users/<you>/claude-memory ~/claude-memory`) so Obsidian reads it at native speed.
- Dataview plugin for `dashboard/` views — `community-plugins.json` tracked; `plugins/` gitignored (reinstall per machine)
- Templates plugin (core) should point at the `templates/` folder
- Views live in `dashboard/` — Obsidian-only, never imported into Claude sessions
