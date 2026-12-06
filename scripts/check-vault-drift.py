#!/usr/bin/env python3
"""check-vault-drift.py — deterministic nightly consistency checks.

The capture pipeline verifies by artifact (check-capture-gap.py); this does the
same for the KNOWLEDGE side. Indexes drift from the files they point at, volatile
facts outlive their shelf life, and daily logs pile up uncompiled — all silently,
because nothing else diffs the index against reality. Index drift and
stale-memory poisoning are the top failure modes of vault systems, and only a
mechanical daily diff catches them.

Checks (all deterministic, no LLM):
  1. MEMORY.md over its visibility budget (>200 lines, >40 KB, or any line over
     400 chars) — long indexes measurably reduce adherence, and every byte of the
     @import is paid on every session start.
  2. MEMORY.md pointing at files that don't exist (index drift).
  3. Expired `review-by:` frontmatter — volatile notes (deploy state, balances)
     carry an expiry; past-due means the fact may now be poisoning decisions.
  4. Daily logs still `compiled: false` after 2+ days — compile falling behind.
  5. work/active/ notes missing from MEMORY.md (unindexed active project).
  6. Files sitting in dropzone/ for more than 30 days (a transit folder).

Issues are written to ALERT-vault-drift.md at the vault root, which
session-start.py injects into the next session's context. Healthy runs remove
the alert. Exit codes: 0 = clean, 1 = drift found (alert written).
"""

from __future__ import annotations

import datetime
import re
import sys
from pathlib import Path

VAULT = Path(__file__).parent.parent
MEMORY = VAULT / "MEMORY.md"
DAILY_DIR = VAULT / "daily"
ALERT_FILE = VAULT / "ALERT-vault-drift.md"

MEMORY_LINE_BUDGET = 200
# A line budget alone lets MEMORY.md more than double in bytes at a constant
# 200 lines, by packing dated clusters into 2,000-char lines. Bytes are what
# each session pays; the per-line cap keeps entries pointer-shaped.
MEMORY_BYTE_BUDGET = 40 * 1024
MEMORY_LINE_MAX_CHARS = 400
UNCOMPILED_GRACE_DAYS = 2

# Dirs holding notes that may carry review-by frontmatter.
NOTE_DIRS = ["brain", "patterns", "mistakes", "work", "wiki"]

_MD_LINK_RE = re.compile(r"\]\(([^)#\s]+\.md)\)")
_WIKILINK_PATH_RE = re.compile(r"\[\[([^\]\|]+/[^\]\|]+)(?:\|[^\]]*)?\]\]")
_REVIEW_BY_RE = re.compile(r"^review-by:\s*(\d{4}-\d{2}-\d{2})\s*$", re.MULTILINE)


def _frontmatter(text: str) -> str:
    """Return the frontmatter block, or '' if the file has none."""
    if not text.startswith("---"):
        return ""
    end = text.find("\n---", 3)
    return text[: end + 4] if end != -1 else ""


def check_memory_budget(memory_text: str) -> list[str]:
    issues = []
    lines = memory_text.splitlines()
    n = len(lines)
    if n > MEMORY_LINE_BUDGET:
        issues.append(
            f"MEMORY.md is {n} lines (budget {MEMORY_LINE_BUDGET}). Content past the "
            "budget is effectively invisible — demote the least load-bearing entries "
            "to [[wiki/index]] pointers."
        )
    size = len(memory_text.encode("utf-8"))
    if size > MEMORY_BYTE_BUDGET:
        issues.append(
            f"MEMORY.md is {size // 1024} KB (budget {MEMORY_BYTE_BUDGET // 1024} KB). "
            "It is @imported whole into every session, so every byte is paid on every "
            "start — move dated clusters to [[wiki/index]]."
        )
    long_lines = [i for i, line in enumerate(lines, 1) if len(line) > MEMORY_LINE_MAX_CHARS]
    if long_lines:
        shown = ", ".join(str(i) for i in long_lines[:10])
        more = f" (+{len(long_lines) - 10} more)" if len(long_lines) > 10 else ""
        issues.append(
            f"MEMORY.md has {len(long_lines)} line(s) over {MEMORY_LINE_MAX_CHARS} chars "
            f"(lines {shown}{more}) — an index entry is a pointer and a hook, not the note."
        )
    return issues


def check_memory_targets(memory_text: str) -> list[str]:
    issues = []
    targets: set[str] = set(_MD_LINK_RE.findall(memory_text))
    for wl in _WIKILINK_PATH_RE.findall(memory_text):
        targets.add(wl if wl.endswith(".md") else wl + ".md")
    for t in sorted(targets):
        if t.startswith("http"):
            continue
        if not (VAULT / t).exists():
            issues.append(f"MEMORY.md points at missing file: `{t}`")
    return issues


def check_expired_review_by(today: datetime.date) -> list[str]:
    issues = []
    for d in NOTE_DIRS:
        root = VAULT / d
        if not root.exists():
            continue
        for f in sorted(root.rglob("*.md")):
            try:
                fm = _frontmatter(f.read_text(encoding="utf-8"))
            except OSError:
                continue
            m = _REVIEW_BY_RE.search(fm)
            if not m:
                continue
            try:
                due = datetime.date.fromisoformat(m.group(1))
            except ValueError:
                issues.append(f"`{f.relative_to(VAULT)}` has malformed review-by: {m.group(1)}")
                continue
            if due < today:
                issues.append(
                    f"`{f.relative_to(VAULT)}` review-by expired {due.isoformat()} — "
                    "re-verify the volatile facts, then bump or remove the field"
                )
    return issues


def check_uncompiled_backlog(today: datetime.date) -> list[str]:
    issues = []
    for f in sorted(DAILY_DIR.glob("*.md")):
        try:
            datetime.date.fromisoformat(f.stem)
        except ValueError:
            continue
        # Grace is measured from mtime, not the log's date: a sweep backfill
        # writes content into an old-dated log TODAY, and the nightly compile
        # hasn't had its shot at it yet.
        try:
            idle_days = (
                today - datetime.date.fromtimestamp(f.stat().st_mtime)
            ).days
            head = f.read_text(encoding="utf-8")[:200]
        except OSError:
            continue
        if idle_days < UNCOMPILED_GRACE_DAYS:
            continue
        # Anchored to frontmatter — prose mentions of the flag must not match.
        if "\ncompiled: false\n" in head:
            issues.append(
                f"`daily/{f.name}` is still uncompiled {idle_days} days after "
                f"its last update — check sessions/compile.log"
            )
    return issues


def check_dropzone_residents(today: datetime.date) -> list[str]:
    """Flag dropzone files older than 30 days — it's a transit folder, not storage."""
    issues = []
    dz = VAULT / "dropzone"
    if not dz.exists():
        return issues
    for f in sorted(dz.rglob("*")):
        if not f.is_file() or f.name == "README.md":
            continue
        age = (today - datetime.date.fromtimestamp(f.stat().st_mtime)).days
        if age > 30:
            issues.append(
                f"`{f.relative_to(VAULT)}` has sat in the dropzone {age} days — "
                "move it to its real home (document store / owning repo / raw/)"
            )
    return issues


def check_unindexed_active(memory_text: str) -> list[str]:
    issues = []
    active = VAULT / "work" / "active"
    if not active.exists():
        return issues
    for f in sorted(active.glob("*.md")):
        if f"work/active/{f.name}" not in memory_text:
            issues.append(
                f"`work/active/{f.name}` is not indexed in MEMORY.md — the nightly "
                "lifecycle pass (compile 5b + archive-mover) should index or archive "
                "it; persisting here means that loop is broken"
            )
    return issues


def main() -> int:
    today = datetime.date.today()
    memory_text = MEMORY.read_text(encoding="utf-8") if MEMORY.exists() else ""

    groups = [
        ("MEMORY.md budget", check_memory_budget(memory_text)),
        ("Index drift", check_memory_targets(memory_text)),
        ("Expired review-by", check_expired_review_by(today)),
        ("Uncompiled backlog", check_uncompiled_backlog(today)),
        ("Unindexed active projects", check_unindexed_active(memory_text)),
        ("Dropzone residents (>30d)", check_dropzone_residents(today)),
    ]
    total = sum(len(v) for _, v in groups)

    if total == 0:
        if ALERT_FILE.exists():
            ALERT_FILE.unlink()
        print("Vault drift check: clean.")
        return 0

    body = "\n".join(
        f"\n**{name}:**\n" + "\n".join(f"- {i}" for i in items)
        for name, items in groups
        if items
    )
    ALERT_FILE.write_text(
        f"""---
title: "ALERT — vault drift ({total} issue{'s' if total != 1 else ''})"
tags: [alert, vault-drift]
created: {today.isoformat()}
updated: {today.isoformat()}
---

# ⚠ Vault drift: {total} issue{'s' if total != 1 else ''} ({today.isoformat()})

Nightly consistency diff (scripts/check-vault-drift.py) found the index and the
files disagreeing. Fix in-session; this file is auto-removed by the next clean
check.
{body}
""",
        encoding="utf-8",
    )
    print(f"ALERT: vault drift — {total} issue(s), see ALERT-vault-drift.md")
    return 1


if __name__ == "__main__":
    sys.exit(main())
