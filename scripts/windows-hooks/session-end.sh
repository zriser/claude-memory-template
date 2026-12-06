#!/usr/bin/env bash
# OPTIONAL Windows bridge: Windows Claude Code → WSL, SessionEnd hook.
# Runs flush.py in the background so the hook returns quickly.
#
# Claude Code delivers the hook payload as JSON on stdin; its
# `transcript_path` is a Windows path (C:\Users\<you>\.claude\projects\...)
# when the session ran on Windows. We pull it out, convert it with wslpath,
# and hand flush.py a POSIX path.
#
# Configurable:
#   CLAUDE_MEMORY_DIR     — vault path (default: ~/claude-memory)
#   CLAUDE_MEMORY_PYTHON  — interpreter (default: $CLAUDE_MEMORY_DIR/.venv/bin/python,
#                           else python3)

set -u

CLAUDE_MEMORY_DIR="${CLAUDE_MEMORY_DIR:-$HOME/claude-memory}"
PY="${CLAUDE_MEMORY_PYTHON:-$CLAUDE_MEMORY_DIR/.venv/bin/python}"
[ -x "$PY" ] || PY=python3

# Subscription auth only for hook runs: SessionEnd fires after the session
# exits, so there is no concurrent-session conflict, and a key left in your
# shell profile must never silently bill pay-per-token.
unset ANTHROPIC_API_KEY

PAYLOAD=$(cat)
P=$(printf '%s' "$PAYLOAD" | "$PY" -c 'import json, sys
try:
    print(json.load(sys.stdin).get("transcript_path", ""))
except Exception:
    print("")' 2>/dev/null)

# Translate Windows-style paths to WSL format; leave POSIX paths alone.
case "$P" in
    [A-Za-z]:\\* | [A-Za-z]:/*)
        P=$(wslpath -a "$P" 2>/dev/null || echo "$P")
        ;;
    /[a-z]/*)
        # Git-Bash-style path — convert the leading /c/ → /mnt/c/
        P="/mnt$P"
        ;;
esac

if [ -z "$P" ]; then
    echo "$(date -Is) windows session-end: no transcript_path in hook payload" \
        >> "$CLAUDE_MEMORY_DIR/sessions/flush.log"
    exit 0
fi

# Background flush.py; disown so it survives the wsl.exe parent exiting.
nohup "$PY" "$CLAUDE_MEMORY_DIR/scripts/flush.py" "$P" </dev/null \
    >> "$CLAUDE_MEMORY_DIR/sessions/flush.log" 2>&1 &
disown
