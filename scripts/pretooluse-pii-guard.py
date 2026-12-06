#!/usr/bin/env python3
"""pretooluse-pii-guard.py — PreToolUse hook (Write|Edit) for Claude Code.

Runs the vault's PII denylist against content BEFORE it is written, moving the
same check `scripts/precommit-pii-check.sh` does at commit time upstream of the
write — a credential never lands in a vault file at all. Wired in
~/.claude/settings.json as a PreToolUse hook on Write|Edit (see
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


def load_denylist():
    """Return (block, warn) lists of (line_number, compiled_pattern).

    Same format as precommit-pii-check.sh: one extended regex per line,
    '## BLOCK' / '## WARN' section markers, pre-marker lines default to BLOCK.
    Falls back to the tracked .pii-denylist.example on a clone without the
    real (gitignored) list.
    """
    global DENYLIST_NAME
    path = VAULT / ".pii-denylist"
    if not path.exists():
        path = VAULT / ".pii-denylist.example"
    DENYLIST_NAME = path.name
    if not path.exists():
        return [], []
    block, warn = [], []
    section = "BLOCK"
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.startswith("## BLOCK"):
            section = "BLOCK"
            continue
        if line.startswith("## WARN"):
            section = "WARN"
            continue
        if not line.strip() or line.startswith("#"):
            continue
        try:
            pat = re.compile(line)
        except re.error:
            continue  # commit guard will still see it via grep -E
        (block if section == "BLOCK" else warn).append((lineno, pat))
    return block, warn


def written_content(tool_input: dict) -> str:
    """The text this tool call would add to the file."""
    return "\n".join(
        str(tool_input.get(k, ""))
        for k in ("content", "new_string")
        if tool_input.get(k)
    )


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

    block, warn = load_denylist()
    name = DENYLIST_NAME
    for lineno, pat in block:
        if pat.search(content):
            print(json.dumps({
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        f"PII write-guard: credential-shaped content matches the BLOCK "
                        f"pattern on {name} line {lineno}. Move the value to "
                        f"~/.secrets/ and write a pointer to it instead (Tier B "
                        f"handling, see CLAUDE.md privacy tiers)."
                    ),
                }
            }))
            return
    for lineno, pat in warn:
        if pat.search(content):
            print(json.dumps({
                "systemMessage": (
                    f"PII write-guard advisory: content matches the WARN pattern on "
                    f"{name} line {lineno} — prefer pointing at the system of "
                    f"record (write proceeds)."
                )
            }))
            return


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # visible-but-open: never wedge writes on a guard bug
        print(json.dumps({
            "systemMessage": f"PII write-guard errored ({type(e).__name__}); write allowed unchecked."
        }))
        sys.exit(0)
