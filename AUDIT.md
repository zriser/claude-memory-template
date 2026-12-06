# Cost & Runaway Audit — status

The first audit of this template (a read-only "paranoid mode" pass over the
original scripts and hooks) found thirteen issues. The full write-up is in this
file's git history; this page records where each one stands in the current
version, so it stays useful instead of describing code that no longer exists.

To re-audit after you change a script, hook or timer, ask Claude to run the
**memory-auditor** agent (`.claude/agents/memory-auditor.md`). It is read-only
and returns its findings; record them here if you want a history.

| # | Original finding | Status now |
|---|---|---|
| 01 | `flush.py` wired to the Stop hook (fires every turn) | **Fixed.** Flush runs from `SessionEnd` (once per session) and the 30-minute sweep. The snippet warns never to wire Stop. |
| 02 | `flush.py` spawned `compile.py` as an orphan | **Fixed.** Compile runs from the nightly `claude-memory-compile.timer`; flush only falls back to spawning it when the timer isn't installed, and never during a sweep (`FLUSH_NO_COMPILE`). |
| 03 | No cost ceiling | **Bounded.** Per-run cost guards (`COST_WARN_USD` / `COST_ABORT_USD`) in flush and compile, a cost log at `sessions/cost.log`, at most 5 flushes per sweep, and subscription auth by default — the paid API is used only with `--use-api`. |
| 04 | Tier cascade tripled cost on failure | **Fixed.** Tier 2 (paid API) is opt-in; the default cascade is Agent SDK → `claude -p`, both on your subscription. A Tier 1 run that already wrote its notes is not re-run by Tier 3. |
| 05 | Transcript backups grew without bound | **Fixed.** `session-start.py` deletes `sessions/backup-*.jsonl` older than 30 days (`CLAUDE_MEMORY_BACKUP_KEEP_DAYS`). |
| 06 | Compile agent had no wall-clock limit | **Fixed.** Idle and wall-clock limits on every tier (`IDLE_TIMEOUT`, `WALL_CLOCK_LIMIT`); the turn cap sits above real work so the clock binds first. |
| 07 | Recursion: pipeline sessions captured by their own hooks | **Fixed.** `CLAUDE_MEMORY_PIPELINE` env var on every spawn plus the `[claude-memory-pipeline]` sentinel as the first line of every pipeline prompt; session-start is silent and flush/sweep skip them (`scripts/tests/test_pipeline_guard.py`). |
| 08 | MEMORY.md injected with no size limit | **Fixed.** Only the ~4 KB head is injected, the whole brief fits a 9.5 KB budget, and the drift check enforces 40 KB / 400 chars per line. |
| 09 | `_update_memory()` miscounted lines | **Fixed** (counts every non-blank line). |
| 10 | `query.py --file-back` write tool not scoped | **Open, low.** The prompt tells the agent to write only under `wiki/`, but nothing enforces it: the PreToolUse PII guard screens the agent's Write and Edit calls for secrets, not for location, and the Tier 2/3 fallback saves the answer with a plain Python write that no hook sees. Use `--file-back` only when you want the answer filed. |
| 11 | Cost check was post-hoc | **Documented.** It gates the *write*, not the spend; the hard bounds are the wall-clock limits and per-sweep cap. |
| 12 | `claude -p` timeout without a kill on parent exit | **Bounded.** `call_claude_pipe` uses `subprocess.run(timeout=…)`, which kills the child on a timeout or on any exception in the parent (including flush's wall-clock `SystemExit`); under systemd, stopping a unit kills its whole cgroup. |
| 13 | Unsanitized transcript path | **Fixed.** Paths are passed as argv lists, never through a shell; the hook payload is read as JSON on stdin. |

Concurrency: flush, compile, curate and the sweep each take a file lock under
`$CLAUDE_MEMORY_STATE_DIR` (default `~/.local/state/claude-memory`); daily-log
writes take an `flock`; the sweep reaps a stale `.git/index.lock` older than 10
minutes.
