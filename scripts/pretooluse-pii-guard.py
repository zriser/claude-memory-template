#!/usr/bin/env python3
"""pretooluse-pii-guard.py — PreToolUse hook (Write|Edit|MultiEdit) for Claude Code.

Runs the vault's PII denylist against content BEFORE it is written, moving the
same check `scripts/precommit-pii-check.sh` does at commit time upstream of the
write — a credential never lands in a vault file at all. Wired in
~/.claude/settings.json as a PreToolUse hook on Write|Edit|MultiEdit (see
hooks/settings-snippet.json); the commit guard stays as the second,
independent enforcement point.

Semantics mirror the commit guard:
  BLOCK -> permissionDecision "deny" (the write is refused, reason shown)
  WARN  -> systemMessage advisory, write proceeds

Scope: vault files only. Writes elsewhere are out of scope — credential-shaped
strings are legitimate in code repos (test fixtures, .env.example), and the
vault is where the privacy tiers apply.

Failure direction: an internal error emits a visible systemMessage and allows
the write. Visible-but-open beats silently-closed here — a buggy guard that
wedges every vault write trains reaching for workarounds, and the commit guard
still backstops. (A guard that reports clean because it errored is the failure
mode to avoid; this one reports that it errored.)

Like the commit guard, it never echoes the matched text or the pattern: BLOCK
patterns can be live credential values themselves, and hook output lands in
the session transcript, which flush.py reads. It names the denylist line only.
"""

import json
import re
import sys
from pathlib import Path

VAULT = Path(__file__).resolve().parent.parent


DENYLIST_NAME = ".pii-denylist"


# POSIX bracket classes are valid in grep -E (the commit guard) but mean
# something else to Python's re. Translate the common ones so one denylist
# pattern behaves the same in both guards.
_POSIX_CLASSES = {
    "[:alpha:]": "a-zA-Z", "[:digit:]": "0-9", "[:alnum:]": "a-zA-Z0-9",
    "[:upper:]": "A-Z", "[:lower:]": "a-z", "[:xdigit:]": "0-9A-Fa-f",
    "[:space:]": r" \t\r\n\f\v", "[:blank:]": r" \t",
}


def _translate_posix(pattern: str) -> str:
    for posix, py in _POSIX_CLASSES.items():
        pattern = pattern.replace(posix, py)
    return pattern


def load_denylist():
    """Return (block, warn, invalid): two lists of (line_number, compiled_pattern)
    and the line numbers of patterns that don't compile.

    Same format as precommit-pii-check.sh: one extended regex per line,
    '## BLOCK' / '## WARN' section markers, pre-marker lines default to BLOCK.
    CRLF endings are tolerated and whitespace-only lines are blank. Falls back
    to the tracked .pii-denylist.example on a clone without the real
    (gitignored) list.
    """
    global DENYLIST_NAME
    path = VAULT / ".pii-denylist"
    if not path.exists():
        path = VAULT / ".pii-denylist.example"
    DENYLIST_NAME = path.name
    if not path.exists():
        return [], [], []
    block, warn, invalid = [], [], []
    section = "BLOCK"
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.rstrip("\r")
        if line.startswith("## BLOCK"):
            section = "BLOCK"
            continue
        if line.startswith("## WARN"):
            section = "WARN"
            continue
        if not line.strip() or line.startswith("#"):
            continue
        try:
            pat = re.compile(_translate_posix(line))
        except re.error:
            invalid.append(lineno)  # reported by number, never by content
            continue
        (block if section == "BLOCK" else warn).append((lineno, pat))
    return block, warn, invalid


def written_content(tool_input: dict) -> str:
    """The text this tool call would add to the file (Write, Edit, MultiEdit)."""
    parts = [str(tool_input[k]) for k in ("content", "new_string") if tool_input.get(k)]
    for edit in tool_input.get("edits") or []:
        if isinstance(edit, dict) and edit.get("new_string"):
            parts.append(str(edit["new_string"]))
    return "\n".join(parts)


def in_vault(file_path: str) -> bool:
    try:
        return Path(file_path).resolve().is_relative_to(VAULT)
    except (OSError, ValueError):
        return False


def main() -> None:
    payload = json.load(sys.stdin)
    tool_input = payload.get("tool_input") or {}
    file_path = tool_input.get("file_path", "")
    if not file_path or not in_vault(file_path):
        return
    content = written_content(tool_input)
    if not content:
        return

    block, warn, invalid = load_denylist()
    name = DENYLIST_NAME
    note = ""
    if invalid:
        note = (f"PII write-guard: {name} " + ", ".join(f"pattern {n} invalid" for n in invalid)
                + " (skipped; patterns must be valid in both grep -E and Python re).")
    out: dict = {}
    for lineno, pat in block:
        if pat.search(content):
            out["hookSpecificOutput"] = {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"PII write-guard: credential-shaped content matches the BLOCK "
                    f"pattern on {name} line {lineno}. Move the value to "
                    f"~/.secrets/ and write a pointer to it instead (Tier B "
                    f"handling, see CLAUDE.md privacy tiers)."
                ),
            }
            break
    else:
        for lineno, pat in warn:
            if pat.search(content):
                out["systemMessage"] = (
                    f"PII write-guard advisory: content matches the WARN pattern on "
                    f"{name} line {lineno} — prefer pointing at the system of "
                    f"record (write proceeds)."
                )
                break
    if note:
        out["systemMessage"] = (out.get("systemMessage", "") + " " + note).strip()
    if out:
        print(json.dumps(out))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # visible-but-open: never wedge writes on a guard bug
        print(json.dumps({
            "systemMessage": f"PII write-guard errored ({type(e).__name__}); write allowed unchecked."
        }))
        sys.exit(0)
