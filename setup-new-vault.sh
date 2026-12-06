#!/usr/bin/env bash
# setup-new-vault.sh — set up a claude-memory vault. Idempotent: safe to re-run.
#
# Run it from a clone of this template. With no options it asks a few questions;
# with --yes it uses defaults and asks nothing.
#
#   bash setup-new-vault.sh                      interactive
#   bash setup-new-vault.sh --yes                vault = this clone, no questions
#   bash setup-new-vault.sh --vault ~/notes/mem  set up a vault somewhere else
#                                                (copies scripts/, .claude/, templates/, …)
# Options:
#   --vault PATH        where the vault lives (default: this clone's folder)
#   --owner NAME        your name, written into CLAUDE.md (default: leave YOUR_NAME)
#   --yes               non-interactive; skip every optional step not asked for
#   --no-venv           don't create .venv or pip install (scripts fall back to python3)
#   --update            refresh scripts/, .claude/agents, .claude/commands and
#                       templates/ from this clone (never touches your notes,
#                       CLAUDE.md, MEMORY.md or .pii-denylist)
#   --link-claude-md    symlink ~/.claude/CLAUDE.md → <vault>/CLAUDE.md (if absent)
#   --link-commands     symlink each vault command and agent into ~/.claude/{commands,agents}/
#                       (never replaces an existing file)
#   --merge-settings    add the vault's hooks to ~/.claude/settings.json (backup
#                       first; this system's earlier entries, even from an old
#                       vault path, are replaced and listed; other hooks kept)
#   --install-timers    run scripts/install-timers.sh at the end
#
# Nothing here pushes anywhere or creates remote repos.
set -euo pipefail

SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

ok()   { echo "  ✓ $*"; }
skip() { echo "  · $* (already done)"; }
warn() { echo "  ⚠  $*"; }
die()  { echo "  ✗ $*" >&2; exit 1; }
step() { echo ""; echo "── $*"; }
note() { echo "  · $*"; }

VAULT=""
OWNER=""
YES=0
NO_VENV=0
UPDATE=0
LINK_CLAUDE_MD=0
LINK_COMMANDS=0
MERGE_SETTINGS=0
INSTALL_TIMERS=0

while [ $# -gt 0 ]; do
  case "$1" in
    --vault) VAULT="${2:?--vault needs a path}"; shift 2 ;;
    --owner) OWNER="${2:?--owner needs a name}"; shift 2 ;;
    --yes|-y) YES=1; shift ;;
    --no-venv) NO_VENV=1; shift ;;
    --update) UPDATE=1; shift ;;
    --link-claude-md) LINK_CLAUDE_MD=1; shift ;;
    --link-commands) LINK_COMMANDS=1; shift ;;
    --merge-settings) MERGE_SETTINGS=1; shift ;;
    --install-timers) INSTALL_TIMERS=1; shift ;;
    -h|--help) sed -n '2,27p' "$0"; exit 0 ;;
    *) die "Unknown option: $1 (see --help)" ;;
  esac
done

ask() {  # ask VAR "question" default
  local __var="$1" __q="$2" __def="$3" __ans=""
  if [ "$YES" = 1 ]; then printf -v "$__var" '%s' "$__def"; return; fi
  read -rp "$__q [$__def]: " __ans || true
  printf -v "$__var" '%s' "${__ans:-$__def}"
}
yesno() {  # yesno "question" → 0 for yes; --yes answers no (opt-in steps need their flag)
  local __ans=""
  [ "$YES" = 1 ] && return 1
  read -rp "$1 [y/N]: " __ans || true
  [[ "$__ans" =~ ^[Yy] ]]
}

echo "claude-memory · vault setup"

if [ -z "$VAULT" ]; then ask VAULT "Vault location" "$SOURCE"; fi
VAULT="${VAULT/#\~/$HOME}"
check_vault_path() {  # hooks, sed and systemd units can't carry these safely
  case "$1" in
    *" "*|*"&"*|*"|"*|*\\*|*$'\n'*|*$'\t'*)
      die "The vault path must not contain spaces, tabs, '&', '|', backslashes or newlines: $1" ;;
  esac
}
check_vault_path "$VAULT"   # before mkdir, so a bad path creates nothing
mkdir -p "$VAULT"
VAULT="$(cd "$VAULT" && pwd)"
check_vault_path "$VAULT"   # again after resolving symlinks
VAULT_SED="$(printf '%s' "$VAULT" | sed -e 's/[\\&|]/\\&/g')"
if [ -z "$OWNER" ] && [ "$YES" = 0 ]; then ask OWNER "Your name (for CLAUDE.md; blank to fill in later)" ""; fi

# ── Platform + Python ──────────────────────────────────────────────────────────
step "Platform"
PLATFORM="linux"
[[ "$(uname -s)" == "Darwin" ]] && PLATFORM="macos"
grep -qi microsoft /proc/version 2>/dev/null && PLATFORM="wsl2"
ok "$PLATFORM"

step "Python"
PYTHON=""
for _c in python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$_c" >/dev/null 2>&1 \
     && "$_c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
    PYTHON="$(command -v "$_c")"; break
  fi
done
[ -n "$PYTHON" ] || die "Python 3.10+ required"
ok "$PYTHON"

# ── Folder taxonomy ────────────────────────────────────────────────────────────
step "Folders"
DIRS=(
  brain/people brain/vendors brain/decisions brain/architecture brain/ops
  brain/concepts brain/reference brain/mcp-servers brain/skills
  patterns mistakes wiki daily raw
  work/active work/archive work/working work/pickup
  sessions templates dashboard dropzone dropzone/private
  scripts hooks .claude/agents .claude/commands
)
for _d in "${DIRS[@]}"; do mkdir -p "$VAULT/$_d"; done
# Keep empty content folders in git.
for _d in brain/people brain/vendors brain/decisions brain/architecture brain/ops \
          brain/concepts patterns mistakes daily raw work/active work/archive \
          work/working work/pickup dropzone; do
  [ -n "$(ls -A "$VAULT/$_d" 2>/dev/null)" ] || : > "$VAULT/$_d/.gitkeep"
done
ok "taxonomy ready under $VAULT"

# ── Copy the system into a separate vault ─────────────────────────────────────
copy_tree() {  # copy_tree <rel dir> <overwrite 0|1>
  local rel="$1" over="$2" f dest
  [ -d "$SOURCE/$rel" ] || return 0
  while IFS= read -r -d '' f; do
    dest="$VAULT/${f#"$SOURCE"/}"
    mkdir -p "$(dirname "$dest")"
    if [ ! -e "$dest" ] || [ "$over" = 1 ]; then cp -p "$f" "$dest"; fi
  done < <(find "$SOURCE/$rel" -type f ! -path '*/__pycache__/*' ! -name '*.pyc' -print0)
}
copy_file() {  # copy_file <rel> <overwrite 0|1>
  [ -f "$SOURCE/$1" ] || return 0
  if [ ! -e "$VAULT/$1" ] || [ "$2" = 1 ]; then cp -p "$SOURCE/$1" "$VAULT/$1"; fi
}

step "System files"
if [ "$VAULT" != "$SOURCE" ]; then
  copy_tree scripts "$UPDATE"
  copy_tree .claude/agents "$UPDATE"
  copy_tree .claude/commands "$UPDATE"
  copy_file .claude/CLAUDE.md "$UPDATE"
  copy_tree templates "$UPDATE"
  copy_file hooks/settings-snippet.json "$UPDATE"
  copy_file requirements.txt "$UPDATE"
  copy_file .pii-denylist.example "$UPDATE"
  copy_file config.example.env "$UPDATE"
  copy_file bootstrap-memory.sh "$UPDATE"
  copy_file setup-new-vault.sh "$UPDATE"
  copy_file README.md 0
  copy_file .gitignore 0
  ok "copied from $SOURCE$([ "$UPDATE" = 1 ] && echo ' (refreshed)')"
else
  ok "vault is this clone — nothing to copy"
fi
chmod +x "$VAULT"/scripts/*.py "$VAULT"/scripts/*.sh "$VAULT"/scripts/windows-hooks/*.sh 2>/dev/null || true

# Commands and the hooks snippet name ~/claude-memory; point them at this vault.
if [ "$VAULT" != "$HOME/claude-memory" ]; then
  for _f in "$VAULT"/.claude/commands/*.md; do
    [ -f "$_f" ] || continue
    if grep -q '~/claude-memory' "$_f"; then
      _tmp="$(mktemp)"
      sed "s|~/claude-memory|$VAULT_SED|g" "$_f" > "$_tmp" && cat "$_tmp" > "$_f" && rm -f "$_tmp"
      ok "commands: $(basename "$_f") → $VAULT"
    fi
  done
fi

# ── CLAUDE.md ──────────────────────────────────────────────────────────────────
step "CLAUDE.md"
if [ ! -f "$VAULT/CLAUDE.md" ]; then
  cp "$SOURCE/CLAUDE.md" "$VAULT/CLAUDE.md"
  ok "created from the template"
fi
if [ -n "$OWNER" ] && grep -q 'YOUR_NAME' "$VAULT/CLAUDE.md"; then
  _tmp="$(mktemp)"
  _esc="$(printf '%s' "$OWNER" | sed -e 's/[\\&|]/\\&/g')"
  sed "s|YOUR_NAME|$_esc|g" "$VAULT/CLAUDE.md" > "$_tmp" && cat "$_tmp" > "$VAULT/CLAUDE.md" && rm -f "$_tmp"
  ok "owner set to $OWNER"
else
  note "CLAUDE.md (edit the YOUR_… sections by hand)"
fi

# ── Seed notes ─────────────────────────────────────────────────────────────────
step "Seed notes"
TODAY="$(date +%Y-%m-%d)"
seed() {  # seed <rel path>  (content on stdin; never overwrites)
  if [ -s "$VAULT/$1" ]; then cat >/dev/null; skip "$1"; return; fi
  mkdir -p "$(dirname "$VAULT/$1")"
  cat > "$VAULT/$1"
  ok "$1"
}

seed MEMORY.md <<EOF
# Memory Index

> Index only: one link and a short hook per line. **Budget: under 40 KB, no line over 400 chars** — the head is injected into every session and \`check-vault-drift.py\` enforces the limits. Full catalog: [[wiki/index]]; search with \`/recall\`.

## Quick Reference
- [structure-map](brain/reference/structure-map.md) — always-injected "where things live" map; compile.py grows its Learned section.

## Active Projects

## Key People

## Recent Decisions

## Ops & Processes

## Key Patterns

## Key Mistakes

## Concepts

## Infrastructure & Tooling
- [mcp-servers](brain/mcp-servers/index.md) — configured MCP servers
- [skills](brain/skills/index.md) — custom slash commands, skills, subagents

---

_Last updated: $TODAY — vault created. Compile history: [[sessions/compile-log]]_
EOF

seed brain/reference/structure-map.md <<EOF
---
title: "Structure Map — where things live"
tags: [reference, structure]
created: $TODAY
updated: $TODAY
---

# Structure Map — where things live

> Always injected at session start so no session re-derives structure. Durable
> "what exists, where" only — no status (that's work/active/). compile.py
> appends discovered structural facts to \`## Learned (auto)\`.

## Vault (\`$VAULT\`)
- Knowledge: \`brain/\` (people, vendors, decisions, architecture, ops, concepts, reference, mcp-servers, skills) · \`patterns/\` · \`mistakes/\` · \`wiki/\` (compiled)
- Projects: \`work/active/\` ↔ \`work/archive/{year}/\` (archive-mover) · \`work/working/\` (per-project scratchpads, auto) · \`work/pickup/\` (/pickup save)
- Pipeline: \`daily/\` (flush extracts) · \`sessions/\` (summaries, logs, backups) · \`scripts/\` (+ \`systemd/\` units) · \`templates/\` · \`dashboard/\` · \`dropzone/\` (transit)

## Repos and services
- (add where your projects and services live, one line each)

## Learned (auto)
EOF

seed sessions/compile-log.md <<EOF
---
title: "Compile log"
tags: [pipeline, compile]
created: $TODAY
updated: $TODAY
---

# Compile log

One dated entry per compile run (written by compile.py).
EOF

seed dashboard/Home.md <<EOF
---
title: "Home"
tags: [dashboard]
created: $TODAY
updated: $TODAY
---

# Home

Obsidian view (needs the Dataview plugin). Never injected into Claude sessions.

## Active projects
\`\`\`dataview
TABLE updated, status FROM "work/active" SORT updated DESC
\`\`\`

## Review-by due
\`\`\`dataview
TABLE review-by FROM "brain" OR "patterns" OR "mistakes" OR "work"
WHERE review-by AND date(review-by) <= date(today) SORT review-by ASC
\`\`\`
EOF

seed wiki/index.md <<EOF
---
title: "Wiki Index"
tags: [index]
created: $TODAY
updated: $TODAY
---

# Wiki Index

> Exhaustive catalog of compiled notes, maintained by compile.py.

## Concepts
## Decisions
## Patterns
## Mistakes
EOF

seed brain/mcp-servers/index.md <<EOF
---
title: "MCP Servers Catalog"
tags: [mcp, catalog]
created: $TODAY
updated: $TODAY
---

# MCP Servers Catalog

Every MCP server you configure gets a one-line entry here, plus a
\`brain/mcp-servers/<server>.md\` note when its config or gotchas are non-trivial.
See [[brain/skills/index]] for skills that depend on these.

## Configured Servers
<!-- name | what it does | scope | auth | environments | link to detail note -->

## Quick Config
\`\`\`bash
claude mcp add --scope user <name> <command> [args...]  # user scope
claude mcp list                                          # verify
\`\`\`
EOF

seed brain/skills/index.md <<EOF
---
title: "Skills Catalog"
tags: [skills, catalog]
created: $TODAY
updated: $TODAY
---

# Skills Catalog

Custom slash commands, skills and subagents. Link to the file; don't copy it.
See [[brain/mcp-servers/index]] for MCP dependencies.

| Type | Location | Invoked |
|------|----------|---------|
| Vault command | \`.claude/commands/<name>.md\` | \`/<name>\` in vault sessions |
| Global command | \`~/.claude/commands/<name>.md\` | \`/<name>\` everywhere |
| Subagent | \`.claude/agents/<name>.md\` | by name, or via the Agent tool |

## Shipped with the vault
- \`/recall\`, \`/pickup\`, \`/capture-latest\` — see \`.claude/commands/README.md\`
- Agents: memory-vault-linter, memory-auditor, security-reviewer, architect, code-reviewer, deploy-verifier, repo-auditor

## Custom Skills
<!-- name | what it does | scope | file path | MCP deps -->
EOF

# ── Privacy: denylist + config ─────────────────────────────────────────────────
step "Privacy guard"
if [ -f "$VAULT/.pii-denylist" ]; then
  skip ".pii-denylist"
elif [ -f "$VAULT/.pii-denylist.example" ]; then
  cp "$VAULT/.pii-denylist.example" "$VAULT/.pii-denylist"
  chmod 600 "$VAULT/.pii-denylist"
  ok ".pii-denylist created from the example (add your own values to it)"
else
  warn ".pii-denylist.example missing — the guards have nothing to check"
fi

step "Config"
CONF="${CLAUDE_MEMORY_CONFIG:-$HOME/.config/claude-memory/env}"
if [ -f "$CONF" ]; then
  skip "$CONF"
else
  mkdir -p "$(dirname "$CONF")"
  cp "$VAULT/config.example.env" "$CONF" 2>/dev/null || cp "$SOURCE/config.example.env" "$CONF"
  ok "$CONF (every setting commented out; edit as needed)"
fi

# ── Python venv ────────────────────────────────────────────────────────────────
step "Python venv"
VENV="$VAULT/.venv"
if [ "$NO_VENV" = 1 ]; then
  note "venv (--no-venv; scripts run with $PYTHON)"
  PYBIN="$PYTHON"
else
  [ -d "$VENV" ] && skip "venv" || { "$PYTHON" -m venv "$VENV" && ok "created $VENV"; }
  PYBIN="$VENV/bin/python"
  if "$PYBIN" -m pip install --quiet --upgrade pip \
     && "$PYBIN" -m pip install --quiet -r "$VAULT/requirements.txt"; then
    ok "dependencies installed"
  else
    warn "pip install failed — Tier 1 (claude-agent-sdk) unavailable until it succeeds; Tier 3 (claude -p) still works"
  fi
fi

# ── Git + pre-commit guard ─────────────────────────────────────────────────────
step "Git"
if git -C "$VAULT" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
   && [ "$(git -C "$VAULT" rev-parse --show-toplevel)" = "$VAULT" ]; then
  skip "git repo"
else
  git -C "$VAULT" init -q -b main 2>/dev/null || git -C "$VAULT" init -q
  ok "initialized"
fi
HOOK="$(git -C "$VAULT" rev-parse --git-path hooks/pre-commit)"
case "$HOOK" in /*) ;; *) HOOK="$VAULT/$HOOK" ;; esac
MARK="# claude-memory: PII pre-commit guard"
if [ -f "$HOOK" ] && grep -q "$MARK" "$HOOK"; then
  skip "pre-commit guard"
elif [ -f "$HOOK" ]; then
  warn "a pre-commit hook already exists at $HOOK — add this line to it: \"\$(git rev-parse --show-toplevel)/scripts/precommit-pii-check.sh\""
else
  mkdir -p "$(dirname "$HOOK")"
  printf '#!/bin/sh\n%s\nexec "$(git rev-parse --show-toplevel)/scripts/precommit-pii-check.sh"\n' "$MARK" > "$HOOK"
  chmod +x "$HOOK"
  ok "pre-commit guard installed"
fi

# ── Hooks: render the snippet with real paths ─────────────────────────────────
step "Claude Code hooks"
GEN="$VAULT/hooks/settings.generated.json"
"$PYTHON" - "$VAULT/hooks/settings-snippet.json" "$GEN" "$VAULT" "$PYBIN" <<'PYEOF'
import json, sys
src, out, vault, py = sys.argv[1:5]
data = json.load(open(src, encoding="utf-8"))
def fix(cmd: str) -> str:
    cmd = cmd.replace("~/claude-memory/.venv/bin/python", py)
    cmd = cmd.replace("python3 ~/claude-memory/", py + " ~/claude-memory/")
    return cmd.replace("~/claude-memory", vault)
for groups in data["hooks"].values():
    for g in groups:
        for h in g["hooks"]:
            h["command"] = fix(h["command"])
data["_comment"] = "Generated by setup-new-vault.sh with this machine's paths. Merge 'hooks' into ~/.claude/settings.json."
data.pop("_notes", None)
with open(out, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
    f.write("\n")
PYEOF
ok "hooks/settings.generated.json (your paths)"

SETTINGS="$HOME/.claude/settings.json"
if [ "$MERGE_SETTINGS" = 1 ] || { [ "$YES" = 0 ] && yesno "  Merge these hooks into $SETTINGS now (a backup is made)?"; }; then
  mkdir -p "$HOME/.claude"
  "$PYTHON" - "$SETTINGS" "$GEN" "$VAULT" <<'PYEOF'
import json, os, re, shutil, sys, tempfile, time
settings, gen, vault = sys.argv[1:4]
new_hooks = json.load(open(gen, encoding="utf-8"))["hooks"]

s, before = {}, None
backup = f"{settings}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
if os.path.exists(settings):
    try:
        with open(settings, encoding="utf-8") as f:
            s = json.load(f)
        if not isinstance(s, dict):
            raise ValueError("top level is not a JSON object")
        before = json.loads(json.dumps(s))
    except ValueError as e:
        shutil.copy2(settings, backup)
        where = f" (line {e.lineno})" if hasattr(e, "lineno") else ""
        print(f"  ⚠  {settings} is not valid JSON{where} — left unchanged (copy: {backup}).")
        print(f"     Fix it, then rerun with --merge-settings, or merge {gen} by hand.")
        sys.exit(0)

_SCRIPT_REF = re.compile(r"""((?:~|/)[^\s'"]*?)/scripts/([\w.-]+\.(?:py|sh))""")
this_vault = os.path.realpath(vault)

def script_names(groups):
    """The vault scripts a list of hook groups runs (e.g. flush.py)."""
    return {name for _, name in _SCRIPT_REF.findall(json.dumps(groups))}

def is_claude_memory_dir(root: str) -> bool:
    """Is `root` (the folder holding scripts/) an install of this system?

    - this vault itself (resolved), or
    - a folder that still exists and carries the template's markers
      (scripts/utils.py, scripts/session-start.py and setup-new-vault.sh), or
    - a folder that no longer exists (a moved or deleted vault) whose path
      names claude-memory.
    A path that exists without the markers is someone else's project and is
    never touched, whatever its scripts are called.
    """
    root = os.path.expanduser(root)
    real = os.path.realpath(root)
    if real == this_vault:
        return True
    if os.path.exists(root):
        return all(os.path.isfile(os.path.join(root, m)) for m in
                   ("scripts/utils.py", "scripts/session-start.py", "setup-new-vault.sh"))
    return "claude-memory" in root

def runs_our_script(command: str, names: set) -> bool:
    return any(name in names and is_claude_memory_dir(root)
               for root, name in _SCRIPT_REF.findall(command))

hooks = s.setdefault("hooks", {})
replaced, added, replaced_cmds = [], [], []
for event, groups in new_hooks.items():
    ours = script_names(groups)
    kept, dropped = [], 0
    for g in hooks.get(event, []):
        entries = g.get("hooks", []) if isinstance(g, dict) else []
        # A hook entry is this vault's (from this or a previous vault path)
        # when its command runs one of the same scripts from a claude-memory
        # install. Every other entry, and every other key, is kept as is.
        mine = [h for h in entries
                if isinstance(h, dict) and runs_our_script(str(h.get("command", "")), ours)]
        if not mine:
            kept.append(g)
            continue
        dropped += len(mine)
        replaced_cmds += [f"{event}: {h.get('command', '')}" for h in mine]
        rest = [h for h in entries if h not in mine]
        if rest:
            kept.append({**g, "hooks": rest})
    hooks[event] = kept + groups
    (replaced if dropped else added).append(event)

if s == before:
    print("  ✓ merged: nothing new (already wired)")
    sys.exit(0)
if before is not None:
    shutil.copy2(settings, backup)
# Write beside the REAL file: if settings.json is a symlink (dotfiles repos),
# replacing the link itself would silently detach it from its target.
target = os.path.realpath(settings)
d = os.path.dirname(target) or "."
fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".tmp", dir=d)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump(s, f, indent=2)
    f.write("\n")
if os.path.exists(target):
    shutil.copymode(target, tmp)
os.replace(tmp, target)  # atomic: a crash never leaves a half-written file
msg = []
if added:
    msg.append("added " + ", ".join(added))
if replaced:
    msg.append("replaced this vault's earlier hooks for " + ", ".join(replaced))
print("  ✓ merged: " + "; ".join(msg))
for cmd in replaced_cmds:
    print(f"     replaced  {cmd}")
PYEOF
else
  note "settings merge (do it by hand from hooks/settings.generated.json, or rerun with --merge-settings)"
fi

# ── Optional links into ~/.claude ──────────────────────────────────────────────
link_one() {  # link_one <target> <link>
  if [ -L "$2" ] && [ "$(readlink "$2")" = "$1" ]; then skip "$2"
  elif [ -e "$2" ] || [ -L "$2" ]; then warn "$2 exists — left alone"
  else ln -s "$1" "$2" && ok "$2 → $1"; fi
}
if [ "$LINK_CLAUDE_MD" = 1 ] || { [ "$YES" = 0 ] && yesno "  Symlink ~/.claude/CLAUDE.md to the vault's CLAUDE.md?"; }; then
  step "~/.claude/CLAUDE.md"
  mkdir -p "$HOME/.claude"
  link_one "$VAULT/CLAUDE.md" "$HOME/.claude/CLAUDE.md"
fi
if [ "$LINK_COMMANDS" = 1 ] || { [ "$YES" = 0 ] && yesno "  Make the vault's slash commands and agents global (~/.claude symlinks)?"; }; then
  step "~/.claude commands and agents"
  for _sub in commands agents; do
    mkdir -p "$HOME/.claude/$_sub"
    for _f in "$VAULT/.claude/$_sub"/*.md; do
      [ -f "$_f" ] || continue
      [ "$(basename "$_f")" = README.md ] && continue
      link_one "$_f" "$HOME/.claude/$_sub/$(basename "$_f")"
    done
  done
fi

# ── Timers ─────────────────────────────────────────────────────────────────────
if [ "$INSTALL_TIMERS" = 1 ] || { [ "$YES" = 0 ] && yesno "  Install and enable the systemd timers now?"; }; then
  step "Timers"
  bash "$VAULT/scripts/install-timers.sh" --python "$PYBIN"
fi

# ── Auth check (read-only) ─────────────────────────────────────────────────────
step "Auth"
if command -v claude >/dev/null 2>&1; then
  ok "claude CLI found — Tier 1 (Agent SDK) and Tier 3 (claude -p) use its subscription login"
else
  warn "claude CLI not on PATH — install Claude Code and log in; the pipeline needs it"
fi
[ -n "${ANTHROPIC_API_KEY:-}" ] && warn "ANTHROPIC_API_KEY is set — the pipeline ignores it unless you pass --use-api"

echo ""
echo "Done. Vault: $VAULT   Python: $PYBIN"
echo "Next:"
echo "  1. Edit $VAULT/CLAUDE.md (the YOUR_… sections)."
echo "  2. Hooks: merge $GEN into ~/.claude/settings.json (or rerun with --merge-settings)."
echo "  3. Timers: bash $VAULT/scripts/install-timers.sh"
echo "  4. Open a Claude Code session, work, exit; check $VAULT/daily/ and sessions/flush.log."
