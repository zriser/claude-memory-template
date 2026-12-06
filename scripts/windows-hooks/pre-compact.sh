#!/usr/bin/env bash
# OPTIONAL Windows bridge: Windows Claude Code → WSL, PreCompact hook.
# Backs up the transcript being compacted to <vault>/sessions/ first.
#
# Uses the hook payload's `transcript_path` (stdin JSON) when present, else
# the newest transcript under the Windows projects folder.
#
# Configurable:
#   WIN_USER              — Windows username (default: $USER — works when the
#                           Windows and WSL usernames match)
#   CLAUDE_MEMORY_DIR     — vault path (default: ~/claude-memory)

set -u

WIN_USER="${WIN_USER:-$USER}"
CLAUDE_MEMORY_DIR="${CLAUDE_MEMORY_DIR:-$HOME/claude-memory}"

PAYLOAD=$(cat)
TRANSCRIPT=$(printf '%s' "$PAYLOAD" | python3 -c 'import json, sys
try:
    print(json.load(sys.stdin).get("transcript_path", ""))
except Exception:
    print("")' 2>/dev/null)
case "$TRANSCRIPT" in
    [A-Za-z]:\\* | [A-Za-z]:/*) TRANSCRIPT=$(wslpath -a "$TRANSCRIPT" 2>/dev/null || echo "") ;;
esac

if [ -z "$TRANSCRIPT" ] || [ ! -f "$TRANSCRIPT" ]; then
    # Windows Claude Code keeps transcripts at C:\Users\<you>\.claude\projects\,
    # which WSL sees under /mnt/c/Users/<you>/.claude/projects/.
    WIN_PROJECTS="/mnt/c/Users/${WIN_USER}/.claude/projects"
    TRANSCRIPT=$(ls -t "$WIN_PROJECTS"/*/*.jsonl 2>/dev/null | head -1)
fi

if [ -n "$TRANSCRIPT" ]; then
    mkdir -p "$CLAUDE_MEMORY_DIR/sessions"
    DEST="$CLAUDE_MEMORY_DIR/sessions/backup-$(date +%Y%m%d-%H%M%S).jsonl"
    cp "$TRANSCRIPT" "$DEST" 2>/dev/null || true
fi
