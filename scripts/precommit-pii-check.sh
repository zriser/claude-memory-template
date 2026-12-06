#!/usr/bin/env bash
# Pre-commit PII guard for the claude-memory vault.
#
# Greps the STAGED ADDITIONS (not the whole tree) against a denylist of
# extended regexes in $VAULT/.pii-denylist — one pattern per line, '#' comments
# allowed. The denylist file is gitignored on purpose: the list of sensitive
# names/figures must not itself be tracked.
#
# TWO SEVERITIES, selected by `## BLOCK` / `## WARN` markers in the
# denylist. Patterns before the first marker default to BLOCK.
#
#   BLOCK — credential shapes and live tokens. Refuses the commit. Rotation is
#           the only remedy for these, and the patterns are precise enough that
#           a false positive is rare.
#   WARN  — comp figures, personal contact details. Prints an advisory and lets
#           the commit through. These false-positive on ordinary business
#           writing, and the remedy is "fix it forward", not "rotate". Blocking
#           here just trains you to reach for --no-verify, which then also
#           bypasses the credential patterns that actually matter.
#
# This is the deterministic boundary behind the advisory LLM rule in flush.py's
# EXTRACTION_PROMPT. flush.py writes daily logs autonomously; this hook is the
# last gate before anything reaches git history — redacting a value from a
# note doesn't stop the next session's extraction from re-capturing it.
#
# Note: unless you enable GitHub secret scanning on your (private) vault repo,
# the BLOCK tier is the only automated thing between a pasted key and git
# history.
#
# Install:  setup-new-vault.sh (writes .git/hooks/pre-commit), or by hand:
#           ln -sf ../../scripts/precommit-pii-check.sh .git/hooks/pre-commit
# Bypass (deliberate, rare):  git commit --no-verify

set -euo pipefail

VAULT="$(git rev-parse --show-toplevel)"
DENYLIST="$VAULT/.pii-denylist"
# A fresh clone has only the tracked example (generic credential shapes, no
# values). Screening against it beats screening against nothing.
[[ -f "$DENYLIST" ]] || DENYLIST="$VAULT/.pii-denylist.example"

[[ -f "$DENYLIST" ]] || exit 0  # no denylist at all — nothing to check
DL_NAME="$(basename "$DENYLIST")"

# Collect staged additions once rather than re-running git diff per pattern.
# Parsed with a small state machine: a `+++ ` line is a file header only
# between `diff --git` and the first `@@`; inside a hunk every `+` line is
# content, even one whose text itself starts with `+` or `++ `. The leading '+'
# is stripped so patterns match raw content. FILES holds the same lines' file
# names, line for line, so a hit can be reported by file without content.
# (Git appends a tab to a `+++ ` header whose path has a space; it is dropped,
# or it would shift the content column and break `^`-anchored patterns.)
DIFF=$(git diff --cached --unified=0 --no-color)
PARSED=$(printf '%s\n' "$DIFF" | awk '
    /^diff --git /      { inhunk = 0; next }
    !inhunk && /^\+\+\+ / { f = substr($0, 5); sub(/\t$/, "", f); sub(/^b\//, "", f); next }
    /^@@/               { inhunk = 1; next }
    inhunk && /^\+/     { print f "\t" substr($0, 2) }
')
[[ -n "$PARSED" ]] || exit 0
ADDED=$(printf '%s\n' "$PARSED" | cut -f2-)
FILES=$(printf '%s\n' "$PARSED" | cut -f1)

# A denylist with no section markers predates the BLOCK/WARN split and is
# treated as all-BLOCK — the old behavior. That is safe but noisy, and it
# silently contradicts CLAUDE.md's claim that comp patterns only advise, so say
# so rather than letting the clone diverge in the annoying direction.
if ! grep -q '^## ' "$DENYLIST"; then
    echo "note: $DENYLIST has no ## BLOCK / ## WARN markers — treating all" >&2
    echo "      patterns as BLOCK. See .pii-denylist.example to add them." >&2
fi

section="BLOCK"
block_hits=""
warn_hits=""
lineno=0

invalid=""

while IFS= read -r line || [[ -n "$line" ]]; do
    lineno=$((lineno + 1))
    line="${line%$'\r'}"   # a denylist saved with CRLF endings
    # Section markers are comments too, so match them before skipping comments.
    case "$line" in
        '## BLOCK'*) section="BLOCK"; continue ;;
        '## WARN'*)  section="WARN";  continue ;;
    esac
    [[ -z "${line//[[:space:]]/}" || "$line" == \#* ]] && continue

    # `--` is required: patterns may legitimately start with '-' (e.g. the
    # PEM header `-----BEGIN ... PRIVATE KEY-----`), and without it grep parses
    # the pattern as an option, errors, and `|| true` swallows the failure —
    # silently disabling that pattern rather than failing loudly.
    rc=0
    hits=$(printf '%s\n' "$ADDED" | grep -nE -- "$line" 2>/dev/null) || rc=$?
    if [[ $rc -eq 2 ]]; then
        # Never print the pattern itself, only its line number.
        invalid+="pattern $lineno invalid"$'\n'
        continue
    fi
    [[ -n "$hits" ]] || continue

    # Never print the pattern or the matched text: BLOCK patterns are the live
    # credential values themselves, and this stderr lands in session transcripts
    # (which flush reads) and in curate.log. Name the denylist line and files only.
    nums=$(printf '%s\n' "$hits" | cut -d: -f1 | paste -sd, -)
    count=$(printf '%s\n' "$hits" | wc -l | tr -d ' ')
    files=$(printf '%s\n' "$FILES" | awk -v want="$nums" \
        'BEGIN{n=split(want,a,","); for(i=1;i<=n;i++) w[a[i]]=1} (NR in w)' \
        | sort -u | head -5 | paste -sd, - | sed 's/,/, /g')
    entry="pattern on $DL_NAME line $lineno: $count staged line(s) in $files"$'\n'
    if [[ "$section" == "BLOCK" ]]; then
        block_hits+="$entry"
    else
        warn_hits+="$entry"
    fi
done < "$DENYLIST"

if [[ -n "$invalid" ]]; then
    echo "── PII guard: $DL_NAME has patterns that are not valid ERE (skipped) ──" >&2
    printf '%s' "$invalid" >&2
    echo "Fix them: those lines screen nothing until they compile." >&2
    echo "" >&2
fi

if [[ -n "$warn_hits" ]]; then
    echo "── PII guard: advisory (commit proceeds) ──" >&2
    printf '%s' "$warn_hits" >&2
    echo "Fix it forward if it matters — point to the system of record instead." >&2
    echo "" >&2
fi

if [[ -n "$block_hits" ]]; then
    echo "── PII guard: BLOCKED — credential shape in staged additions ──" >&2
    printf '%s' "$block_hits" >&2
    echo "" >&2
    echo "Move the value to ~/.secrets/ and commit a pointer to it instead." >&2
    echo "To see a match yourself (this prints it): git diff --cached | grep -nE -f <(sed -n 'Np' $DL_NAME)" >&2
    echo "Deliberate override: git commit --no-verify" >&2
    exit 1
fi

exit 0
