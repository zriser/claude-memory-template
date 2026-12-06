#!/usr/bin/env python3
"""archive-mover.py — deterministic half of the auto-archive lifecycle.

Policy: work/active/ is agent-curated, not human-curated. The nightly compile agent DECIDES lifecycle by editing
frontmatter only — `status: archived|complete|renamed` to retire a note,
`status: active` on an archived note to resurrect it when the project shows
up in session logs again. This script PERFORMS the resulting moves, so the
LLM never touches the filesystem layout:

  archive:   work/active/<slug>.md  →  work/archive/<year>/<slug>.md
  resurrect: work/archive/**/<slug>.md with status: active  →  work/active/

Both directions also rewrite path-style wikilinks vault-wide and keep the
MEMORY.md Active Projects section in sync (remove the line on archive, add a
stub pointer on resurrect — the next compile refreshes its description).

A third pass backstops indexing: a note born
directly in work/active/ never moves, so neither pass above touches
MEMORY.md for it, and the compile prompt's indexing instruction is only
probabilistic — index_pass() deterministically adds a stub for any active
note MEMORY.md doesn't mention.

Archived notes stay searchable: work/archive is in embed.py's INDEXED_DIRS,
so /recall finds them, and a [PROJECT] log entry matching an archived note
makes the compile agent resurrect it. Archiving is a shelf, not a shredder.

Runs post-compile (triggered by compile.py) and daily at 09:00 via the
gapcheck service. Idempotent; logs to sessions/archive.log.
"""

from __future__ import annotations

import datetime
import logging
import re
import sys
from pathlib import Path

VAULT = Path(__file__).parent.parent
ACTIVE = VAULT / "work" / "active"
ARCHIVE = VAULT / "work" / "archive"
MEMORY = VAULT / "MEMORY.md"
LOG_FILE = VAULT / "sessions" / "archive.log"

ARCHIVABLE = {"archived", "complete", "renamed"}

_STATUS_RE = re.compile(r"^status:\s*(\S+)\s*$", re.MULTILINE)
_ARCHIVED_AT_RE = re.compile(r"^archived_at:\s*(\S+)\s*$", re.MULTILINE)

# Dirs whose markdown should never be link-rewritten.
SKIP_PARTS = {".git", ".obsidian", ".claude", "dropzone", "templates"}


def setup_logging() -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler(sys.stdout)],
    )


def _frontmatter(text: str) -> str:
    if not text.startswith("---"):
        return ""
    end = text.find("\n---", 3)
    return text[: end + 4] if end != -1 else ""


def _status(path: Path) -> str:
    m = _STATUS_RE.search(_frontmatter(path.read_text(encoding="utf-8")))
    return m.group(1).lower() if m else ""


def _target_re(rel: str) -> re.Pattern:
    """Match `rel` (with or without .md) only as a whole link target.

    A bare substring test would treat work/active/app as a prefix of
    work/active/app-v2 and rewrite or delete the wrong project's links. The
    target must start at a boundary and end at .md, ], ), |, #, a quote, a
    backtick, whitespace, a backslash (the escaped pipe of a link inside an
    Obsidian table: [[path\\|alias]]) or the end of the line.
    """
    no_ext = rel.removesuffix(".md")
    return re.compile(
        r"(?<![\w.-])" + re.escape(no_ext) + r"(?=\.md(?![\w-])|[\])|#`'\"\s\\]|$)",
        re.MULTILINE,
    )


def _mentions(text: str, rel: str) -> bool:
    return _target_re(rel).search(text) is not None


def _rewrite_links(old_rel: str, new_rel: str) -> int:
    """Replace path-style references vault-wide (covers [[...]] and (...) links)."""
    pattern = _target_re(old_rel)
    new_no_ext = new_rel.removesuffix(".md")
    touched = 0
    for f in VAULT.rglob("*.md"):
        if SKIP_PARTS & set(f.relative_to(VAULT).parts):
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except OSError:
            continue
        new_text = pattern.sub(lambda _m: new_no_ext, text)
        if new_text != text:
            f.write_text(new_text, encoding="utf-8")
            touched += 1
    return touched


def _memory_remove(rel: str) -> None:
    text = MEMORY.read_text(encoding="utf-8")
    pattern = _target_re(rel)
    lines = text.splitlines(keepends=True)
    kept = [l for l in lines if not pattern.search(l)]
    if len(kept) != len(lines):
        MEMORY.write_text("".join(kept), encoding="utf-8")


def _memory_add_stub(name: str, rel: str, reason: str = "resurrected from archive") -> None:
    text = MEMORY.read_text(encoding="utf-8")
    if _mentions(text, rel):
        return
    stub = (
        f"- [{name}]({rel}) — {reason} "
        f"{datetime.date.today().isoformat()}; description refreshes on next compile\n"
    )
    marker = "## Active Projects\n"
    idx = text.find(marker)
    if idx == -1:
        return
    insert_at = idx + len(marker)
    MEMORY.write_text(text[:insert_at] + stub + text[insert_at:], encoding="utf-8")


def archive_pass() -> int:
    moved = 0
    if not ACTIVE.exists():
        return 0
    for f in sorted(ACTIVE.glob("*.md")):
        status = _status(f)
        if status not in ARCHIVABLE:
            continue
        fm = _frontmatter(f.read_text(encoding="utf-8"))
        m = _ARCHIVED_AT_RE.search(fm)
        year = (m.group(1)[:4] if m and re.match(r"\d{4}", m.group(1))
                else str(datetime.date.today().year))
        dest_dir = ARCHIVE / year
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f.name
        if dest.exists():
            logging.warning(f"collision: {dest} exists — skipping {f.name}")
            continue
        old_rel = f"work/active/{f.name}"
        new_rel = f"work/archive/{year}/{f.name}"
        _memory_remove(old_rel)
        f.rename(dest)
        n = _rewrite_links(old_rel, new_rel)
        logging.info(f"archived {f.name} (status={status}) → {new_rel}; {n} file(s) relinked")
        moved += 1
    return moved


def resurrect_pass() -> int:
    moved = 0
    if not ARCHIVE.exists():
        return 0
    for f in sorted(ARCHIVE.rglob("*.md")):
        if _status(f) != "active":
            continue
        dest = ACTIVE / f.name
        if dest.exists():
            logging.warning(f"collision: {dest} exists — skipping resurrect of {f.name}")
            continue
        old_rel = str(f.relative_to(VAULT))
        new_rel = f"work/active/{f.name}"
        # Clear the stale archived_at so the next lifecycle pass isn't confused.
        text = f.read_text(encoding="utf-8")
        f.write_text(_ARCHIVED_AT_RE.sub("", text, count=1), encoding="utf-8")
        f.rename(dest)
        n = _rewrite_links(old_rel, new_rel)
        _memory_add_stub(f.stem, new_rel)
        logging.info(f"resurrected {f.name} ← {old_rel}; {n} file(s) relinked")
        moved += 1
    return moved


def index_pass() -> int:
    """Add a MEMORY.md stub for any active note the index doesn't mention.

    Backstop for notes born directly in work/active/: they never
    move, so archive_pass/resurrect_pass never index them, and the compile
    agent's indexing instruction is prompt-enforced only.
    """
    added = 0
    if not ACTIVE.exists() or not MEMORY.exists():
        return 0
    for f in sorted(ACTIVE.glob("*.md")):
        rel = f"work/active/{f.name}"
        if _mentions(MEMORY.read_text(encoding="utf-8"), rel):
            continue
        _memory_add_stub(f.stem, rel, reason="auto-indexed (was missing from MEMORY.md)")
        logging.info(f"indexed {f.name} — active note was missing from MEMORY.md")
        added += 1
    return added


def main() -> int:
    setup_logging()
    archived = archive_pass()
    resurrected = resurrect_pass()
    indexed = index_pass()
    if not archived and not resurrected and not indexed:
        print("archive-mover: nothing to move.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
