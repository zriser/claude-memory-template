#!/usr/bin/env python3
"""check-capture-gap.py — detect silent capture failures.

Capture fails quietly: a hook that 401s, a sweep timer that stopped running, a
transcript root that moved. Nothing errors where you would see it, and the gap
is usually found weeks later during a manual review. This check closes that
class of failure: if there was session activity YESTERDAY (substantial
transcripts on any configured surface) but no daily log records it as
captured, it writes a visible alert at the vault root. session-start.py
injects any ALERT-*.md into the next session's context, so the gap is seen the
next time Claude is opened — same day, not weeks later.

Checks yesterday, not today: run from a morning systemd timer, after every
SessionEnd/sweep that could legitimately still be pending has had time to fire.

When a Cowork transcript root is configured (CLAUDE_MEMORY_COWORK_ROOT), it
also checks that the root is still real (utils.cowork_root_problem). A missing,
moved or empty root means the sweep is scanning nothing and this check — which
only ever sees what iter_transcripts yields — would report "no gap" forever. It
writes its own ALERT-cowork-root.md: a separate file on purpose, since the
healthy branch below unlinks ALERT_FILE and would clear a root alert on any day
with no gap.

Exit codes: 0 = no gap (or no activity), 1 = gap detected or Cowork root
unusable (alert written).
"""

from __future__ import annotations

import datetime
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import utils  # noqa: E402
from utils import (  # noqa: E402
    VAULT,
    has_conversation,
    is_pipeline_transcript,
    is_worker_transcript,
    iter_transcripts,
    transcript_already_captured,
    transcript_marker_name,
)

DAILY_DIR = VAULT / "daily"
ALERT_FILE = VAULT / "ALERT-capture-gap.md"
COWORK_ALERT_FILE = VAULT / "ALERT-cowork-root.md"

# Ignore trivial transcripts (a quick /model check shouldn't demand a log).
# Same floor as the sweep — has_conversation() carries the triviality filter,
# so the size floor only needs to skip noise.
MIN_TRANSCRIPT_BYTES = 10_000


def uncaptured_transcripts_on(day: datetime.date) -> list[Path]:
    """Substantial transcripts modified on `day` that no daily log records.

    Applies the SAME filters as flush.py/the sweep — pipeline-spawned sessions
    (flush/compile's own SDK transcripts) and disposable workers are excluded,
    and a transcript whose `**source:**` marker appears in ANY daily log counts
    as captured, whichever date it was filed under. Without the shared filters
    this check would flag the nightly compile's own transcript forever.
    """
    hits = []
    start = datetime.datetime.combine(day, datetime.time.min).timestamp()
    end = start + 86400
    for tx in iter_transcripts():
        try:
            st = tx.stat()
        except OSError:
            continue
        if not (start <= st.st_mtime < end and st.st_size >= MIN_TRANSCRIPT_BYTES):
            continue
        if is_pipeline_transcript(tx):
            continue
        if is_worker_transcript(tx):  # disposable worker: never captured
            continue
        if transcript_already_captured(transcript_marker_name(tx)):
            continue
        if not has_conversation(tx):
            continue
        hits.append(tx)
    return hits


def check_cowork_root() -> bool:
    """Write (or clear) ALERT-cowork-root.md. True when the root is usable or off."""
    problem = utils.cowork_root_problem()
    if problem is None:
        if COWORK_ALERT_FILE.exists():
            COWORK_ALERT_FILE.unlink()
        return True
    today = datetime.date.today().isoformat()
    COWORK_ALERT_FILE.write_text(
        f"""---
title: "ALERT — Cowork transcript root unusable"
tags: [alert, capture-gap]
created: {today}
updated: {today}
---

# ⚠ Cowork capture is blind

{problem}

The sweep and the capture-gap check only see Cowork sessions under
CLAUDE_MEMORY_COWORK_ROOT (`{utils.COWORK_ROOT}`). Until that points at a folder
that holds `<session>/audit.jsonl` transcripts, no Cowork session is captured
and the gap check cannot notice. Find where Claude Desktop keeps
`local-agent-mode-sessions/` now and update the setting in your config file
(`{utils.CONFIG_FILE}`), or unset it to turn Cowork capture off.

This file is auto-removed by the next healthy check.
""",
        encoding="utf-8",
    )
    print(f"ALERT: {problem}")
    return False


def main() -> int:
    yesterday = datetime.date.today() - datetime.timedelta(days=1)

    cowork_ok = check_cowork_root()
    activity = uncaptured_transcripts_on(yesterday)

    if not activity:
        # Healthy (or idle) — clear any stale alert so it doesn't nag forever.
        if ALERT_FILE.exists():
            ALERT_FILE.unlink()
        print(f"Capture gap check: clean for {yesterday.isoformat()}.")
        return 0 if cowork_ok else 1

    lines = "\n".join(f"- `{t}` ({t.stat().st_size // 1024} KB)" for t in activity[:10])
    ALERT_FILE.write_text(
        f"""---
title: "ALERT — capture gap on {yesterday.isoformat()}"
tags: [alert, capture-gap]
created: {datetime.date.today().isoformat()}
updated: {datetime.date.today().isoformat()}
---

# ⚠ Capture gap: {yesterday.isoformat()}

{len(activity)} substantial transcript(s) were written on {yesterday.isoformat()}
but no daily log records them as captured. The half-hourly sweep timer should
have recovered them within ~30 minutes of the session going idle — this alert
firing means the sweep failed too (or isn't running). Check `sessions/sweep.log`
and `sessions/flush.log` for the root cause, and
`systemctl --user list-timers 'claude-memory-*'` to confirm the timers run.

**Recover manually with:**
```bash
{sys.executable} {VAULT}/scripts/sweep-agent-jobs.py   # or flush each transcript below with --date {yesterday.isoformat()}
```

**Uncaptured transcripts:**
{lines}

This file is auto-removed by the next healthy check.
""",
        encoding="utf-8",
    )
    print(f"ALERT: capture gap on {yesterday.isoformat()} — {len(activity)} uncaptured transcript(s)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
