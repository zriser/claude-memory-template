# Claude Memory Vault — Identity, Context, and Rules

> **Template.** Fill in the sections marked `YOUR_…`, delete what doesn't apply,
> and keep it short: this file is loaded into **every** Claude Code session
> (`setup-new-vault.sh --link-claude-md` symlinks it to `~/.claude/CLAUDE.md`).
> Vault authoring mechanics (frontmatter, taxonomy, lifecycle, capture model)
> live in `.claude/CLAUDE.md`, which loads only in sessions inside the vault.

## Who This Is

**YOUR_NAME** — YOUR_ROLE at YOUR_ORG. One or two sentences on background and
how you like to work (e.g. "builds things to understand them, thinks in
systems").

- Accounts and handles: say where they live rather than listing personal details
- Current projects: see the `work/active/` notes

## Communication Style

- **Direct.** Skip the preamble, get to the answer.
- **Show the work** — show the output, not a description of it.
- **Give a clear recommendation** when presenting options.
- **Don't repeat back** what was said before answering.
- YOUR_PREFERENCES (prose vs bullets, length, tone)

## Tools & Platforms

- YOUR_TOOLS (editor, cloud, task tracker, docs) — one line each, with the conventions to apply

## Technical Context

- YOUR_DEV_ENVIRONMENT (OS / WSL / remote hosts, shell, language managers)
- Where things run: see `brain/reference/structure-map.md` (injected every session)

---

## What This Vault Is

A persistent knowledge base for Claude Code sessions: plain markdown, git-tracked,
Obsidian-friendly, with hooks and timers that capture and compile what you learn.
Lives at `~/claude-memory/` (or wherever you cloned it).

**The cycle:**
1. Work in a Claude Code session as normal
2. The `SessionStart` hook (`scripts/session-start.py`) injects context, fitted to
   a ~9.5 KB budget: pipeline alerts, the pickup count, the head of MEMORY.md,
   the structure map, this project's working notes, the last 3 days of daily
   logs, and active-project heads
3. At session end (and every 30 minutes via the sweep), `flush.py` extracts
   insights into `daily/YYYY-MM-DD.md`
4. Nightly, `compile.py` synthesizes daily logs into `brain/`, `patterns/`,
   `mistakes/` and `wiki/` notes
5. The next session starts with updated context; `/recall` searches everything

## Rules for Interacting With This Vault

### MEMORY.md is an INDEX only
- One-line pointers, no content
- **Budget: under 40 KB, no line over 400 characters** (~150–200 lines is fine).
  Bytes are the real budget: a line cap alone lets entries grow into paragraphs.
  `scripts/check-vault-drift.py` enforces all three limits every morning.
- Update it whenever a note is created, merged, or retired

### Never Delete Without Asking
- "Retire" over "remove" — move to an archive folder, or fold into a durable
  note and mark the old one `superseded-by:`
- `lint.py` flags stale material; the owner decides on removal

### Active Projects
- After significant work on a project, update `work/active/<slug>.md` — keep it
  under ~20 lines, overwrite stale info, don't append forever
- Update MEMORY.md if new notes were created

### Privacy — proportionate handling, by reachability

Sort material by **who can actually reach the value**, not by how sensitive it
feels. That decides whether rotation is the remedy or theater.

**Tier A — genuinely exposed. Stop and rotate.**
The secret reached something that **indexes, publishes, or is read by people
outside your control**: a public repo, a public artifact or paste, an issue
tracker, a vendor support ticket, a shared screenshot, or a repo with
collaborators you don't administer. Automated scanners find public-GitHub
secrets in seconds. Rotate first, clean up second, and rewrite history if the
repo is public.

**Tier B — landed somewhere private. Fix forward. Do not rotate.**
The secret is in this (private) vault repo, a session transcript, a local file,
or a Claude session. Move the value to `~/.secrets/`, replace it with a pointer,
and note it. No rotation, no `filter-repo`, no interrupting the task in
progress. If the same secret later escalates to Tier A, rotate then.

**Tier C — not an incident.**
Cloud-drive file/folder IDs (an ID grants no access; sharing permissions do),
internal hostnames and LAN IPs, container/VM numbers and names, port numbers,
repo paths, and record IDs in business tools. These may appear in notes and
git history freely.

**Writing rule, regardless of tier:** don't write person-tied compensation
figures, government identifiers, dates of birth, or similar sensitive personal
attributes. Point at the system of record instead ("salary per the signed offer
letter — the payroll system is the system of record"). The process step is the
knowledge; the figure is not.

**Prefer not to, but not an emergency:** personal contact details, and resumes
or similar documents about other people.

**The one carve-out — context-injected files.** MEMORY.md's head,
`work/active/*`, `work/working/*`, `work/pickup/*`, the structure map and the
last 3 days of `daily/` are re-sent into *every* session. Keep credentials out
of those files specifically, even under Tier B.

**Working rule for Claude:** don't interrupt work for a Tier B or C item. Handle
it inline (write the pointer, keep going) and mention it in one line at the
end. Never propose rotating a credential that only reached this private repo, a
local file or a Claude session. Stop the task only for Tier A. When unsure which
tier applies, ask in one sentence.

**Where secrets live:** `~/.secrets/` — outside every git repo, `chmod 600` per
file, one file per service. Notes reference secrets **by location, never by
value**: "token in `~/.secrets/example-service.env`".

#### The five enforcement places

Changing the prose above alone changes nothing. When you change a privacy rule,
update all five (`grep -rniE 'rotat|privacy|never write|redact' CLAUDE.md scripts/*.py scripts/*.sh .claude/agents/*.md`):

1. **This file** — drives Claude's in-session behavior
2. **`scripts/precommit-pii-check.sh` + `.pii-denylist`** — the deterministic
   commit gate. `## BLOCK` patterns (credential shapes, live values) refuse the
   commit; `## WARN` patterns (comp phrasing, contact details) print an advisory
   and proceed. The real `.pii-denylist` is gitignored; it starts as a copy of
   the tracked `.pii-denylist.example`. **`scripts/pretooluse-pii-guard.py`**
   applies the same list at write time (PreToolUse on Write|Edit|MultiEdit), so a BLOCK
   value never lands in a file at all. Neither guard echoes the matched value.
3. **`scripts/flush.py` EXTRACTION_PROMPT** — autonomous daily-log capture
4. **`scripts/curate.py` PROMPT** — the weekly curation pass
5. **`.claude/agents/security-reviewer.md`** — on-demand review verdicts

Two of these are structural and neither covers the other: the text guards (2)
grep plaintext, and the **office-file gitignore** (`*.docx`, `*.xlsx`, `*.pptx`,
…) keeps documents the guards can't read (they're zips) out of git entirely.
`git add -f` tracks one deliberately, knowing it won't be screened.

**Retroactive purge rule:** rewrite history only for Tier A. A `filter-repo`
run costs hours, invalidates every clone, and doesn't evict the blob from
GitHub until their GC runs.

## Session End Behavior

- `flush.py` runs via the `SessionEnd` hook and the 30-minute sweep, extracts
  insights from the transcript, and appends to `daily/YYYY-MM-DD.md`
- The `PreCompact` hook backs up transcripts to `sessions/backup-*.jsonl` (gitignored)
- If a session covers MCP setup, slash commands or skills, flush tags it so
  `compile.py` routes it to the right catalog (`brain/mcp-servers/`, `brain/skills/`)

When the user says "save this session" or similar:
1. Write `sessions/YYYY-MM-DD-topic.md` with what was covered, decisions made, next steps
2. Update any affected `work/active/`, decision, or pattern notes
3. Update MEMORY.md

Session summaries are human-written artifacts — **separate from `daily/` logs**
(auto-generated) and **separate from `sessions/backup-*.jsonl`** (raw
transcripts, gitignored).
