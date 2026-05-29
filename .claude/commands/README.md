# Custom slash commands

Drop a `<name>.md` file here to define a `/name` slash command available in
every Claude Code session. After running `setup-new-vault.sh`, this directory is
symlinked to `~/.claude/commands`, so commands live in the vault (version-controlled)
while Claude Code reads them from `~/.claude`.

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
