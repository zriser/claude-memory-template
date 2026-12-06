#!/usr/bin/env bash
# Manual capture of the most recent Claude Code transcript.
#
# You rarely need this: the 30-minute sweep timer captures every idle session
# on its own. Use it to force an immediate flush instead of waiting, or on a
# surface that doesn't fire SessionEnd hooks.
#
# Usage:
#   bash scripts/capture-latest.sh              newest transcript across every configured root
#   bash scripts/capture-latest.sh --cowork     newest Cowork session (needs CLAUDE_MEMORY_COWORK_ROOT)
#   bash scripts/capture-latest.sh --root DIR   newest transcript under DIR (e.g. a Windows-side
#                                               /mnt/c/Users/<you>/.claude/projects)
#
# The roots come from scripts/utils.py (`utils.py --roots`), so this, the sweep
# and the gap check always agree on where transcripts live. Configure extra
# roots with CLAUDE_MEMORY_EXTRA_TRANSCRIPT_ROOTS (see README "Configuration").
#
# Prefer closing the Claude Code session first: subscription auth can reject a
# concurrent headless call. This script unsets ANTHROPIC_API_KEY so a key left
# in your shell profile never silently bills pay-per-token.
#
# Python: $CLAUDE_MEMORY_PYTHON, else the vault's .venv, else python3.
# Portable: no GNU-only find/stat flags (works on Linux, WSL and macOS).

set -u

VAULT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -n "${CLAUDE_MEMORY_PYTHON:-}" ]; then
    PY="$CLAUDE_MEMORY_PYTHON"
elif [ -x "$VAULT/.venv/bin/python" ]; then
    PY="$VAULT/.venv/bin/python"
else
    PY="python3"
fi

MODE="${1:---auto}"
case "$MODE" in
    --auto)
        ROOTS=$("$PY" "$VAULT/scripts/utils.py" --roots)
        DEEP=$("$PY" "$VAULT/scripts/utils.py" --cowork-root)
        ;;
    --cowork)
        ROOTS=""
        DEEP=$("$PY" "$VAULT/scripts/utils.py" --cowork-root)
        if [ -z "$DEEP" ]; then
            echo "CLAUDE_MEMORY_COWORK_ROOT is not set — no Cowork root configured." >&2
            exit 1
        fi
        ;;
    --root)
        if [ -z "${2:-}" ]; then
            echo "Usage: $0 --root DIR" >&2
            exit 1
        fi
        ROOTS="$2"
        DEEP=""
        ;;
    *)
        echo "Usage: $0 [--auto | --cowork | --root DIR]" >&2
        exit 1
        ;;
esac

# Newest *.jsonl: projects roots at fixed depth (<root>/<project>/<id>.jsonl,
# which skips subagent transcripts); the Cowork root walked fully, minus its
# nested .claude/ and subagents/ trees.
TRANSCRIPT=$(ROOTS="$ROOTS" DEEP="$DEEP" "$PY" - <<'PYEOF'
import os
from pathlib import Path

cands = []
for r in filter(None, os.environ.get("ROOTS", "").splitlines()):
    root = Path(r)
    if root.is_dir():
        cands += [p for p in root.glob("*/*.jsonl") if p.is_file()]
deep = os.environ.get("DEEP", "").strip()
if deep and Path(deep).is_dir():
    cands += [p for p in Path(deep).rglob("*.jsonl")
              if "subagents" not in p.parts and ".claude" not in p.parts]
if cands:
    print(max(cands, key=lambda p: p.stat().st_mtime))
PYEOF
)

if [ -z "$TRANSCRIPT" ]; then
    echo "No transcripts found."
    exit 1
fi

INFO=$("$PY" -c 'import os, sys, time
p = sys.argv[1]; st = os.stat(p)
print(f"{st.st_size // 1024} KB, modified {time.strftime(\"%Y-%m-%d %H:%M:%S\", time.localtime(st.st_mtime))}")' "$TRANSCRIPT")

echo "Processing: $(basename "$TRANSCRIPT")"
echo "Location:   $TRANSCRIPT"
echo "Size/mtime: $INFO"
echo ""

# Back up the transcript (PreCompact equivalent — keep the raw file before flushing).
mkdir -p "$VAULT/sessions"
BACKUP="$VAULT/sessions/backup-$(date +%Y%m%d-%H%M%S).jsonl"
cp "$TRANSCRIPT" "$BACKUP" 2>/dev/null && echo "Backup:     $(basename "$BACKUP")"
echo ""

# Subscription auth only — the paid tier is opt-in (flush.py --use-api).
unset ANTHROPIC_API_KEY

echo "Running flush.py (subscription auth)..."
echo ""
"$PY" "$VAULT/scripts/flush.py" "$TRANSCRIPT" </dev/null
