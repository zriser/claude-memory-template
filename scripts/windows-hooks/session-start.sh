#!/usr/bin/env bash
# OPTIONAL Windows bridge: Windows Claude Code → WSL, SessionStart hook.
# Invoked from the Windows-side settings.json via:
#   wsl.exe -e bash -lc 'bash ~/claude-memory/scripts/windows-hooks/session-start.sh'
#
# Prints the memory-context JSON that Claude Code injects at session start.
# The hook payload arrives on stdin and is passed straight through.
#
# Configurable (export in ~/.profile, or set in ~/.config/claude-memory/env):
#   CLAUDE_MEMORY_DIR     — vault path (default: ~/claude-memory)
#   CLAUDE_MEMORY_PYTHON  — interpreter (default: $CLAUDE_MEMORY_DIR/.venv/bin/python,
#                           else python3)

CLAUDE_MEMORY_DIR="${CLAUDE_MEMORY_DIR:-$HOME/claude-memory}"
PY="${CLAUDE_MEMORY_PYTHON:-$CLAUDE_MEMORY_DIR/.venv/bin/python}"
[ -x "$PY" ] || PY=python3

exec "$PY" "$CLAUDE_MEMORY_DIR/scripts/session-start.py"
