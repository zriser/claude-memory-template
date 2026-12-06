# Custom slash commands

Drop a `<name>.md` file here to define a `/name` slash command. Claude Code
loads `.claude/commands/` for sessions opened inside the vault; to make them
global, `setup-new-vault.sh --link-commands` symlinks each command into
`~/.claude/commands/` (it never replaces a file already there), so commands live
in the vault (version-controlled) while Claude Code reads them from `~/.claude`.

Shipped commands:

| Command | What it does |
|---|---|
| `/recall <question>` | Hybrid search (`scripts/recall.py`), then reads 2–4 notes and answers with `[[citations]]` |
| `/pickup` | Ranked open loops across projects; `save` writes a resume note, `clear <slug>` drops one |
| `/capture-latest` | Flush the newest transcript now instead of waiting for the sweep |

The commands call `python3 ~/claude-memory/scripts/...` (both scripts are
stdlib-only). If your vault lives elsewhere, `setup-new-vault.sh` rewrites that
path for you.

## Format

```markdown
---
description: One-line description shown in /help
---

Instructions for Claude. Use $ARGUMENTS for text passed after the command name.
```

## Conventions

- Encode hard-won guardrails directly in the command so you stop re-explaining them.
- Cite the source-of-record note(s) at the bottom (`patterns/...`, `brain/ops/...`).
- Add an entry to `brain/skills/index.md` when you create one.

Project-specific commands belong in *your* vault, not in this shared template.
