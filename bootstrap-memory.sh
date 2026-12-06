#!/usr/bin/env bash
# bootstrap-memory.sh — re-bootstrap an EXISTING vault on a new machine.
#
# Clone your vault repo, then run this from inside it. It is
# `setup-new-vault.sh --yes` aimed at this folder: it recreates whatever is
# machine-local and missing — the folder taxonomy, the .venv, .pii-denylist
# (from the example; copy your real one over it if you keep one elsewhere), the
# config file, the git pre-commit guard and hooks/settings.generated.json — and
# never touches your notes, CLAUDE.md or MEMORY.md. Idempotent.
#
# Extra options are passed through, e.g.:
#   bash bootstrap-memory.sh --merge-settings --link-claude-md --install-timers
#   bash bootstrap-memory.sh --no-venv
#
# For a brand-new vault, run setup-new-vault.sh instead.
set -euo pipefail

VAULT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "$VAULT/setup-new-vault.sh" ] || { echo "setup-new-vault.sh not found next to this script" >&2; exit 1; }

exec bash "$VAULT/setup-new-vault.sh" --vault "$VAULT" --yes "$@"
