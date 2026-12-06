#!/usr/bin/env python3
"""pre-compact-backup.py — PreCompact hook: copy the transcript before compaction.

Reads the hook payload (JSON on stdin) for `transcript_path` and copies that
file to <vault>/sessions/backup-<timestamp>.jsonl. session-start.py deletes
backups older than CLAUDE_MEMORY_BACKUP_KEEP_DAYS (default 30).

Never fails the hook: any problem is a silent no-op (exit 0).
Stdlib only.
"""

import datetime
import json
import select
import shutil
import sys
from pathlib import Path

VAULT = Path(__file__).resolve().parent.parent


def main() -> int:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return 0
        ready, _, _ = select.select([sys.stdin], [], [], 1.0)
        if not ready:
            return 0
        payload = json.loads(sys.stdin.read() or "{}")
        src = Path(str(payload.get("transcript_path") or "")).expanduser()
        if not src.is_file():
            return 0
        dest_dir = VAULT / "sessions"
        dest_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(src, dest_dir / f"backup-{stamp}.jsonl")
    except Exception:  # noqa: BLE001 — a backup must never block compaction
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
