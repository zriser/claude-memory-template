#!/usr/bin/env python3
"""capture-offset.py: show or backfill incremental-capture offsets.

flush.py records how far into a transcript each flush read
(utils.CAPTURE_OFFSETS_FILE), and the sweep re-flushes only what came after.
Transcripts captured before offsets existed have a `**source:**` marker but no
offset, so they count as fully captured. This backfills an offset for one of
those, from the time its first flush ran, so the sweep picks up the rest.

Usage:
  capture-offset.py show [<transcript.jsonl>]
  capture-offset.py set <transcript.jsonl> --at "YYYY-MM-DD HH:MM"   # local time

`set` places the offset at the first line whose timestamp is at or after --at.
That's the line just past what the first flush could have read. The next sweep
then flushes from there, once the rest of the transcript is idle and big
enough (sweep-agent-jobs.py TRANSCRIPT_DELTA_MIN_BYTES). Refuses a transcript
with no marker (it was never captured, so the sweep takes it whole anyway) or
one that already has an offset.

Exit codes: 0 ok, 1 refused, 2 bad arguments.
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from utils import (  # noqa: E402
    CAPTURE_OFFSETS_FILE,
    _read_capture_offsets,
    captured_offset,
    record_captured_offset,
    transcript_already_captured,
    transcript_marker_name,
)


def offset_at(path: Path, at_utc: datetime.datetime) -> tuple[int, int] | None:
    """(line index, byte offset) of the first complete line stamped >= at_utc."""
    pos = 0
    with open(path, "rb") as f:
        for i, raw in enumerate(f):
            if not raw.endswith(b"\n"):
                break  # line still being written
            try:
                ts = json.loads(raw).get("timestamp")
            except (ValueError, AttributeError):
                ts = None
            if ts:
                try:
                    t = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
                except ValueError:
                    t = None
                if t and t >= at_utc:
                    return i, pos
            pos += len(raw)
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sh = sub.add_parser("show")
    sh.add_argument("transcript", nargs="?")
    st = sub.add_parser("set")
    st.add_argument("transcript")
    st.add_argument("--at", required=True, help='local time, "YYYY-MM-DD HH:MM"')
    a = ap.parse_args()

    if a.cmd == "show":
        if a.transcript:
            name = transcript_marker_name(a.transcript)
            print(f"{name}: {captured_offset(name)}")
        else:
            print(f"{CAPTURE_OFFSETS_FILE}:")
            for k, v in sorted(_read_capture_offsets().items()):
                print(f"  {k}: {v}")
        return 0

    path = Path(a.transcript)
    if not path.is_file():
        print(f"not a file: {path}", file=sys.stderr)
        return 2
    try:
        at_local = datetime.datetime.strptime(a.at, "%Y-%m-%d %H:%M").astimezone()
    except ValueError:
        print('--at must be "YYYY-MM-DD HH:MM"', file=sys.stderr)
        return 2
    name = transcript_marker_name(path)
    if not transcript_already_captured(name):
        print(f"{name}: no source marker; the sweep captures it whole already", file=sys.stderr)
        return 1
    if captured_offset(name) is not None:
        print(f"{name}: already has an offset {captured_offset(name)}", file=sys.stderr)
        return 1
    hit = offset_at(path, at_local.astimezone(datetime.timezone.utc))
    if hit is None:
        print(f"{name}: no line stamped at or after {a.at}", file=sys.stderr)
        return 1
    line, nbytes = hit
    record_captured_offset(name, line, nbytes)
    print(f"{name}: offset set to line {line}, byte {nbytes} (first line at/after {a.at})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
