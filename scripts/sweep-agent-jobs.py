#!/usr/bin/env python3
"""Sweep uncaptured session transcripts into the memory vault.

The SessionEnd hook is best-effort, not a guarantee: some surfaces (e.g. the
Windows Desktop app) don't fire it, background agent jobs may not fire it for
the real agent session, a killed terminal never fires it, and a hook that does
fire can race the transcript write and see an empty file. This sweeper is the
guarantor — hooks accelerate capture, the sweep guarantees it.

Two candidate sources, flushed sequentially (flush.py holds an exclusive lock):
  1. Background agent jobs — ~/.claude/jobs/*/state.json in state `done`.
  2. General transcripts — every *.jsonl across all configured transcript
     roots (utils.TRANSCRIPT_ROOTS, plus the optional Cowork root) that is
     substantial, recently modified but idle (so a live session isn't captured
     mid-flight), not pipeline-spawned, not a disposable worker, and not yet
     captured. Flushed with --date <mtime date> so a late capture lands on
     the day the session actually happened and the gap check clears itself.

Dedup is by the `**source:** <file>.jsonl` marker flush.py writes into the
daily logs, so a session captured by either the normal hook OR a prior sweep
is skipped. A hard extraction failure leaves no marker, so it retries next run.
Exception (incremental capture): a captured general transcript that has
since grown by TRANSCRIPT_DELTA_MIN_BYTES, with real conversation in the new
part, is swept again, and flush.py reads only what came after its recorded
offset (utils.captured_offset). A long-lived session otherwise loses
everything after its first idle gap.

Each pass also warns when a configured Cowork transcript root is missing,
moved or empty (utils.cowork_root_problem), since "no candidates" from a blind
root proves nothing. Excluded headless service runs are filtered out in
utils.iter_transcripts.

Also reaps a stale vault .git/index.lock (>10 min old with no live holder) so
an interrupted git operation can't wedge commits indefinitely.

Run OUT of an interactive session (e.g. via the systemd --user timer) so
flush.py's Tier-1 subscription auth is used ($0); inside a live session the
subscription rejects the concurrent call and flush falls back to paid API.

Usage:
    python sweep-agent-jobs.py [--dry-run] [--limit N] [--no-compile]
"""

from __future__ import annotations

import datetime
import fcntl
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from utils import (  # noqa: E402
    cowork_root_problem,
    has_conversation,
    is_pipeline_transcript,
    is_worker_transcript,
    iter_transcripts,
    transcript_already_captured,
    transcript_marker_name,
    captured_offset,
    lock_path,
    VAULT,
)

HOME = Path.home()
JOBS_DIR = HOME / ".claude" / "jobs"
PROJECTS_DIR = HOME / ".claude" / "projects"
DAILY_DIR = VAULT / "daily"
FLUSH = VAULT / "scripts" / "flush.py"
COMPILE = VAULT / "scripts" / "compile.py"
SWEEP_LOG = VAULT / "sessions" / "sweep.log"

# Per-flush wall-clock ceiling. flush.py has its own SIGALRM watchdog; this is
# a belt-and-suspenders subprocess timeout so one wedged job can't stall the batch.
PER_JOB_TIMEOUT = 300

# General-transcript sweep window. Substantial = same bar as check-capture-gap.
# Idle = mtime must be this old, so an in-progress session isn't flushed at its
# midpoint (the marker would then hide the second half forever). Lookback keeps
# the scan cheap and stops pre-marker history from being re-litigated.
# The size floor is deliberately low (10K): has_conversation() does the
# is-this-trivial filtering, and a higher floor drops real-but-short sessions
# (a terminal killed mid-session, reboot fragments).
TRANSCRIPT_MIN_BYTES = 10_000
TRANSCRIPT_IDLE_SECONDS = 30 * 60
TRANSCRIPT_LOOKBACK_SECONDS = 72 * 3600
# Re-sweep a captured transcript once it has grown this much since the last
# flush (incremental capture). Transcript bytes are mostly tool output, so the
# gate also requires a real user/assistant text turn in the new part.
TRANSCRIPT_DELTA_MIN_BYTES = 100_000
# Cost bound per run (~$0.2-0.6/flush). Overflow is logged and retried next
# sweep — never silently dropped.
MAX_FLUSHES_PER_SWEEP = 5

# Stale git-lock reaper: no legitimate git operation holds index.lock this long.
GIT_LOCK_STALE_SECONDS = 10 * 60

# Sweep-level lock. Without it, an overlapping timer fire (or manual run during
# a timer run) sees the same candidate list — the `**source:**` dedup marker
# isn't written until each flush completes — and re-queues every job.


def setup_logging() -> None:
    SWEEP_LOG.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.FileHandler(SWEEP_LOG), logging.StreamHandler(sys.stdout)],
    )


def _mtime_date(path: Path) -> datetime.date:
    return datetime.date.fromtimestamp(path.stat().st_mtime)


def _resolve_transcript(state: dict) -> str | None:
    """Prefer the job's recorded linkScanPath; fall back to a projects search."""
    tx = state.get("linkScanPath") or ""
    if tx and Path(tx).exists():
        return tx
    sid = state.get("sessionId") or ""
    if sid:
        hits = list(PROJECTS_DIR.glob(f"*/{sid}.jsonl"))
        if hits:
            return str(hits[0])
    return None


def find_job_candidates() -> list[tuple[str, str, str, datetime.date]]:
    """Return (sessionId, transcript_path, name, date) for each sweepable job."""
    candidates: list[tuple[str, str, str, datetime.date]] = []
    if not JOBS_DIR.exists():
        return candidates
    for state_path in sorted(JOBS_DIR.glob("*/state.json")):
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if state.get("state") != "done":
            continue
        tx = _resolve_transcript(state)
        if not tx:
            continue
        if is_pipeline_transcript(tx):
            continue
        if is_worker_transcript(tx):  # disposable worker: never captured
            continue
        if transcript_already_captured(transcript_marker_name(tx)):
            continue
        if not has_conversation(tx):
            continue
        candidates.append(
            (
                state.get("sessionId", "?"),
                tx,
                state.get("name", "?"),
                _mtime_date(Path(tx)),
            )
        )
    return candidates


def find_transcript_candidates() -> list[tuple[str, str, str, datetime.date]]:
    """Return uncaptured general transcripts across all surfaces.

    Same tuple shape as find_job_candidates so main() treats both uniformly.
    """
    candidates: list[tuple[str, str, str, datetime.date]] = []
    now = time.time()
    for tx in iter_transcripts():
        try:
            st = tx.stat()
        except OSError:
            continue
        if st.st_size < TRANSCRIPT_MIN_BYTES:
            continue
        age = now - st.st_mtime
        if age < TRANSCRIPT_IDLE_SECONDS or age > TRANSCRIPT_LOOKBACK_SECONDS:
            continue
        if is_pipeline_transcript(tx):
            continue
        if is_worker_transcript(tx):  # disposable worker: never captured
            continue
        start_byte = 0
        if transcript_already_captured(transcript_marker_name(tx)):
            off = captured_offset(transcript_marker_name(tx))
            # No offset = captured before offsets existed: treat as complete.
            # Growth is measured from the furthest a flush has looked: a
            # continuation too small to capture records a probe, so it isn't
            # re-picked every pass (it would hold one of the per-sweep slots).
            if off is None or st.st_size - max(off["bytes"], off.get("probed", 0)) < TRANSCRIPT_DELTA_MIN_BYTES:
                continue
            start_byte = off["bytes"]
        if not has_conversation(tx, start_byte=start_byte):
            continue
        candidates.append(
            (tx.stem, str(tx), tx.parent.name, _mtime_date(tx))
        )
    return candidates


def flush_one(transcript_path: str, date: datetime.date) -> int:
    """Invoke flush.py on one transcript, with compile suppressed. Returns rc.

    --date routes the extract into the log for the day the session actually
    happened (its mtime date), so check-capture-gap.py clears on recovery.
    """
    env = {**os.environ, "FLUSH_NO_COMPILE": "1"}
    try:
        proc = subprocess.run(
            [sys.executable, str(FLUSH), transcript_path, "--date", date.isoformat()],
            env=env,
            timeout=PER_JOB_TIMEOUT,
            stdin=subprocess.DEVNULL,  # so flush.py doesn't wait on a hook payload
        )
        return proc.returncode
    except subprocess.TimeoutExpired:
        logging.warning(f"flush.py timed out after {PER_JOB_TIMEOUT}s on {transcript_path}")
        return 124


def reap_stale_git_lock() -> None:
    """Remove the vault's .git/index.lock if it is stale.

    Interrupted git operations (killed process, WSL shutdown mid-commit) leave
    index.lock behind and every later commit fails until someone notices.
    `fuser` confirms no live process holds the file before removal; a holder
    in another OS (e.g. Windows git on a WSL-shared vault) is invisible to it,
    which is why the age threshold is generous — no legitimate git operation
    runs 10 minutes.
    """
    lock = VAULT / ".git" / "index.lock"
    try:
        age = time.time() - lock.stat().st_mtime
    except OSError:
        return  # no lock — the normal case
    if age < GIT_LOCK_STALE_SECONDS:
        return
    try:
        held = (
            subprocess.run(
                ["fuser", str(lock)], capture_output=True, timeout=10
            ).returncode
            == 0
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        held = False  # fuser unavailable — fall back to age-only
    if held:
        logging.warning(
            f".git/index.lock is {age / 60:.0f} min old but a process holds it — leaving"
        )
        return
    try:
        lock.unlink()
        logging.warning(
            f"Reaped stale .git/index.lock (age {age / 60:.0f} min, no live holder)"
        )
    except OSError as e:
        logging.warning(f"Could not remove stale index.lock: {e}")


def main() -> None:
    setup_logging()

    lock_fh = open(lock_path("sweep"), "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logging.info("Another sweep is already running — exiting.")
        return

    dry_run = "--dry-run" in sys.argv
    no_compile = "--no-compile" in sys.argv
    limit = None
    if "--limit" in sys.argv:
        try:
            limit = int(sys.argv[sys.argv.index("--limit") + 1])
        except (IndexError, ValueError):
            logging.error("--limit needs an integer")
            sys.exit(2)

    reap_stale_git_lock()

    problem = cowork_root_problem()  # None when the Cowork root is not configured
    if problem:
        logging.warning(f"Cowork capture is blind: {problem}")

    # Jobs first (they have human-readable names), then general transcripts —
    # deduped by transcript filename since a job's transcript also shows up in
    # the general scan.
    candidates = find_job_candidates()
    seen = {transcript_marker_name(tx) for _, tx, _, _ in candidates}
    candidates += [
        c
        for c in find_transcript_candidates()
        if transcript_marker_name(c[1]) not in seen
    ]

    cap = limit if limit is not None else MAX_FLUSHES_PER_SWEEP
    if len(candidates) > cap:
        logging.info(
            f"{len(candidates)} candidates exceed per-sweep cap {cap} — "
            f"deferring {len(candidates) - cap} to the next sweep"
        )
        candidates = candidates[:cap]

    if not candidates:
        logging.info("No uncaptured agent jobs to sweep.")
        return

    logging.info(f"{len(candidates)} session(s) to sweep:")
    for sid, tx, name, date in candidates:
        logging.info(f"  {sid.split('-')[0]}  {name[:40]:40}  [{date}]  {tx}")

    if dry_run:
        logging.info("--dry-run: nothing flushed.")
        return

    captured = 0
    for sid, tx, name, date in candidates:
        logging.info(f"Flushing {sid.split('-')[0]} ({name[:40]}) …")
        rc = flush_one(tx, date)
        if rc == 0:
            captured += 1
        else:
            logging.warning(f"flush.py exited {rc} for {sid.split('-')[0]} — will retry next sweep")

    logging.info(f"Sweep done: attempted {len(candidates)}, flush rc=0 on {captured}.")

    # One compile for the whole batch, instead of one per flush. Skipped when
    # the nightly compile timer is installed — it owns compile and runs at
    # 02:30 when no interactive session can steal the subscription auth slot.
    compile_timer = HOME / ".config" / "systemd" / "user" / "claude-memory-compile.timer"
    if compile_timer.exists():
        if captured:
            logging.info("Compile deferred to nightly claude-memory-compile.timer.")
        return

    if captured and not no_compile and datetime.datetime.now().hour >= 18:
        subprocess.Popen(
            [sys.executable, str(COMPILE)],
            stdout=open(VAULT / "sessions" / "compile.log", "a"),
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        logging.info("Triggered a single compile.py for the batch (post-6pm).")


if __name__ == "__main__":
    main()
