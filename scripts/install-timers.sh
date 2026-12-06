#!/usr/bin/env bash
# Install + enable the claude-memory systemd --user timers.
#
# Renders the unit templates in scripts/systemd/ (filling in @VAULT@ and
# @PYTHON@), copies them to ~/.config/systemd/user/, and enables the timers.
# Idempotent — safe to re-run after moving the vault or changing the venv.
#
# Usage:
#   bash scripts/install-timers.sh                    install + enable the core timers
#   bash scripts/install-timers.sh --with-repo-audit  also the weekly repo audit
#                                                     (set CLAUDE_MEMORY_PROJECTS_DIR first)
#   bash scripts/install-timers.sh --render DIR       only write the rendered units to DIR
#                                                     (no systemctl; review them first)
#   bash scripts/install-timers.sh --python PATH      interpreter for the units
#                                                     (default: <vault>/.venv/bin/python)
#
# Core timers:
#   claude-memory-sweep.timer     every 30 min: capture idle sessions the
#                                 SessionEnd hook missed (the capture guarantee)
#   claude-memory-compile.timer   02:30 nightly: compile daily logs into notes,
#                                 refresh embeddings, commit the pipeline's paths
#   claude-memory-gapcheck.timer  09:00 daily: capture-gap alert, archive moves,
#                                 vault-drift alert
#   claude-memory-curate.timer    Sun 03:30: weekly LLM curation + commit (+ push
#                                 when the vault has an `origin` remote)
#
# Why you run this yourself instead of letting Claude do it: enabling a
# recurring job is persistence, which Claude Code's auto mode refuses by design.
#
# Linux/WSL with systemd only. On WSL, enable systemd in /etc/wsl.conf
# ([boot] systemd=true). On macOS, use launchd or cron with the same commands
# (the ExecStart lines in scripts/systemd/ are the whole contract).
set -euo pipefail

VAULT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$VAULT/scripts/systemd"
PYTHON="$VAULT/.venv/bin/python"
RENDER_DIR=""
WITH_REPO_AUDIT=0

while [ $# -gt 0 ]; do
  case "$1" in
    --render) RENDER_DIR="${2:?--render needs a directory}"; shift 2 ;;
    --python) PYTHON="${2:?--python needs a path}"; shift 2 ;;
    --with-repo-audit) WITH_REPO_AUDIT=1; shift ;;
    -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

TIMERS=(claude-memory-sweep claude-memory-compile claude-memory-gapcheck claude-memory-curate)
[ "$WITH_REPO_AUDIT" = 1 ] && TIMERS+=(claude-memory-repo-audit)

if [ -z "$RENDER_DIR" ] && [ ! -x "$PYTHON" ]; then
  echo "No interpreter at $PYTHON — create the venv (setup-new-vault.sh) or pass --python." >&2
  exit 1
fi

case "$VAULT$PYTHON" in
  *" "*) echo "The vault and interpreter paths must not contain spaces (systemd ExecStart)." >&2; exit 1 ;;
esac

OUT="${RENDER_DIR:-$HOME/.config/systemd/user}"
mkdir -p "$OUT"

# sed replacement-safe: escape \ & and the | delimiter.
esc() { printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'; }
V_ESC="$(esc "$VAULT")"
P_ESC="$(esc "$PYTHON")"

for t in "${TIMERS[@]}"; do
  for ext in service timer; do
    src="$SRC/$t.$ext"
    [ -f "$src" ] || { echo "Missing $src" >&2; exit 1; }
    sed -e "s|@VAULT@|$V_ESC|g" -e "s|@PYTHON@|$P_ESC|g" "$src" > "$OUT/$t.$ext.tmp"
    chmod 0644 "$OUT/$t.$ext.tmp"
    mv "$OUT/$t.$ext.tmp" "$OUT/$t.$ext"
    echo "Wrote $OUT/$t.$ext"
  done
done

if [ -n "$RENDER_DIR" ]; then
  echo "Rendered only (no systemctl). Review, then run without --render to install."
  exit 0
fi

systemctl --user daemon-reload
for t in "${TIMERS[@]}"; do
  systemctl --user enable --now "$t.timer"
done

echo
echo "Installed. Next runs:"
systemctl --user list-timers 'claude-memory-*' --no-pager || true

cat <<'MSG'

Recommended: keep timers running when you are not logged in:
  sudo loginctl enable-linger "$USER"

Manual controls:
  systemctl --user start claude-memory-gapcheck.service    # check now
  systemctl --user start claude-memory-compile.service     # compile now
  journalctl --user -u claude-memory-compile.service -n 50 # logs
MSG
