#!/usr/bin/env python3
"""
compile.py — Turns daily session logs into structured wiki articles.

Primary:  claude_agent_sdk  — agent reads logs and writes articles directly
          using file tools (no JSON round-trip, no API key required).
Fallback: anthropic SDK     — JSON-based article generation (PAID; only with --use-api).
Last resort: `claude -p`    — JSON-based article generation on subscription auth.

After a run that wrote notes it also runs archive-mover.py (lifecycle moves)
and refreshes the embeddings index (embed.py; a no-op unless Ollama is set up).

Usage: python3 compile.py [--dry-run] [--use-api]
"""

import asyncio
import datetime
import fcntl
import json
import logging
import os
import re
import signal
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from utils import (  # noqa: E402
    call_claude_pipe,
    resolve_claude_cli,
    lock_path,
    VAULT,
    PIPELINE_ENV_VAR,
    PIPELINE_SENTINEL,
    AGENT_SDK_AVAILABLE as _SDK_AVAIL,
)

DAILY_DIR = VAULT / "daily"
WIKI_DIR = VAULT / "wiki"
BRAIN_DIR = VAULT / "brain"
PATTERNS_DIR = VAULT / "patterns"
MISTAKES_DIR = VAULT / "mistakes"
WORK_ACTIVE_DIR = VAULT / "work" / "active"
WORK_ARCHIVE_DIR = VAULT / "work" / "archive"
COMPILE_LOG = VAULT / "sessions" / "compile-log.md"
LOG_FILE = VAULT / "sessions" / "compile.log"
COST_LOG_FILE = VAULT / "sessions" / "cost.log"
COST_WARN_USD = 0.50
# NOTE: This is a write-gate, not a spend-gate. Cost is already incurred before
# this threshold is checked; only the result write is aborted.
COST_ABORT_USD = 1.00
# Activity-based timeout: SIGALRM fires if no SDK message arrives for IDLE_TIMEOUT
# seconds. Each message (tool use, streamed text, result) resets the alarm, so an
# agent that's actively writing files never gets killed. WALL_CLOCK_LIMIT is an
# absolute cap checked inline as a safety net against runaway loops.
# 300, not 180: the CLI runs its OWN stall detector on the model's response
# stream with idleDeadlineMs=180000. Matching that number meant our SIGALRM and
# its recovery fired at the same instant and we always won — killing the process
# during a transient stream stall instead of letting the CLI handle it.  A watchdog wrapping another watchdog has to be
# strictly slower than it, or the inner one never gets to work.
IDLE_TIMEOUT = 300
WALL_CLOCK_LIMIT = 1800
SDK_TIMEOUT = 1800  # asyncio.wait_for safety net
# Turn budget for the Tier 1 agent. A low cap (30) caused a run of
# "Tier 1 failed: Command failed with exit code 1" failures: a normal compile (1-2 daily logs → ~15 notes, each Read+Write, plus
# index/MEMORY.md edits) needs more than 30 turns, and the CLI *exits 1 with an
# empty stderr* when --max-turns is exhausted (it emits a result message with
# subtype=error_max_turns first, then dies — see the handler below). The turn cap
# is a runaway guard, not a workload limit; IDLE_TIMEOUT and WALL_CLOCK_LIMIT are
# the real cost bounds, so set it well above what real work needs. The intent is
# that the 1800s wall clock binds first, so the cap must exceed WALL_CLOCK_LIMIT
# divided by the FASTEST observed pace. 200 never did that: it was sized off
# "~5.3s/turn", and 200 × 5.3 ≈ 1060s, already under 1800 — the turn cap
# always tripped first. Measured per-turn pace has ranged from about 1.9s to
# 6.6s. At 1000, 1000 × 1.9 ≈ 1900s > 1800, so the clock binds at every
# observed pace.
MAX_TURNS = 1000
TURN_WARN_THRESHOLD = 120  # ~1.4× the measured baseline
# The CLI's own debug log for the Tier 1 subprocess. The SDK's stderr callback
# captures nothing when the CLI exits on its own, so this file is the only place a silent Tier 1 death is
# diagnosable. Overwritten each run; gitignored. Its own directory because the
# CLI drops a `latest` symlink beside whatever --debug-file it's given, and
# `sessions/latest` is too generic a name to leave lying in a tracked dir.
CLI_DEBUG_LOG = VAULT / "sessions" / "cli-debug" / "compile.log"

# ── SDK availability ───────────────────────────────────────────────────────────

AGENT_SDK_AVAILABLE = _SDK_AVAIL
if AGENT_SDK_AVAILABLE:
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ResultMessage,
        TextBlock,
        query as sdk_query,
    )

# ── Logging ───────────────────────────────────────────────────────────────────


def setup_logging() -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(LOG_FILE),
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )


# ── Wall-clock timeout ────────────────────────────────────────────────────────


def _timeout_handler(signum: int, frame) -> None:
    logging.error(
        f"compile.py idle for {IDLE_TIMEOUT}s (no SDK progress) — aborting"
    )
    sys.exit(1)


# ── Cost guard ────────────────────────────────────────────────────────────────


def write_cost_log(tier: str, cost_usd: float) -> None:
    """Append one cost record to sessions/cost.log."""
    try:
        ts = datetime.datetime.now().isoformat(timespec="seconds")
        COST_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(COST_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{ts} compile.py {tier} ${cost_usd:.4f}\n")
    except Exception:
        pass  # cost log is best-effort


def _check_cost(cost_usd: float, tier: str) -> bool:
    """Log warning or abort based on cost thresholds. Returns False if aborted.

    NOTE: This is a write-gate. The API call has already completed and the cost
    is already incurred. Aborting here only prevents writing results to disk.
    """
    write_cost_log(tier, cost_usd)
    if cost_usd >= COST_ABORT_USD:
        logging.error(
            f"Cost guard triggered: ${cost_usd:.4f} exceeds abort threshold "
            f"(${COST_ABORT_USD:.2f}) — aborting compile"
        )
        return False
    if cost_usd >= COST_WARN_USD:
        logging.warning(
            f"Cost guard: ${cost_usd:.4f} exceeds warning threshold (${COST_WARN_USD:.2f})"
        )
    return True


# ── Uncompiled log detection ───────────────────────────────────────────────────


def _frontmatter(content: str) -> str:
    """Return the YAML frontmatter block, or '' if none."""
    if not content.startswith("---"):
        return ""
    parts = content.split("---", 2)
    return parts[1] if len(parts) >= 3 else ""


INSIGHT_TAGS = ("[DECISION]", "[PATTERN]", "[MISTAKE]", "[CONCEPT]", "[PROJECT]")


def get_uncompiled_logs() -> list[Path]:
    """Return daily log files that have content but haven't been compiled.

    `compiled:` is checked in frontmatter only — postmortem prose elsewhere in
    the body legitimately mentions "compiled: false" and would otherwise flag
    the log as uncompiled forever.
    """
    logs = []
    for log_file in sorted(DAILY_DIR.glob("*.md")):
        content = log_file.read_text(encoding="utf-8")
        has_content = any(tag in content for tag in INSIGHT_TAGS)
        fm = _frontmatter(content)
        is_uncompiled = (
            re.search(r"^\s*compiled:\s*false\b", fm, re.MULTILINE) is not None
            or re.search(r"^\s*compiled:\s*", fm, re.MULTILINE) is None
        )
        if has_content and is_uncompiled:
            logs.append(log_file)
    return logs


def mark_empty_logs_compiled(dry_run: bool = False) -> list[str]:
    """Flip `compiled: false` → `compiled: true` on logs with no insight tags.

    A log with nothing to extract never enters get_uncompiled_logs(), so its
    frontmatter would stay `compiled: false` forever and check-vault-drift.py
    (which looks only at the frontmatter flag) would alert on it every night.
    There is nothing to compile — mark it done so both scripts agree.
    """
    marked = []
    for log_file in sorted(DAILY_DIR.glob("*.md")):
        content = log_file.read_text(encoding="utf-8")
        if any(tag in content for tag in INSIGHT_TAGS):
            continue
        fm = _frontmatter(content)
        if re.search(r"^\s*compiled:\s*false\b", fm, re.MULTILINE) is None:
            continue
        if not dry_run:
            new_fm = re.sub(
                r"^(\s*compiled:\s*)false\b", r"\1true", fm, count=1, flags=re.MULTILINE
            )
            log_file.write_text(content.replace(f"---{fm}---", f"---{new_fm}---", 1), encoding="utf-8")
        marked.append(log_file.name)
    if marked:
        logging.info(f"Marked {len(marked)} empty log(s) compiled (no insight tags): {marked}")
    return marked


def extract_log_content(log_file: Path) -> str:
    """Strip frontmatter and return the body of a daily log."""
    content = log_file.read_text(encoding="utf-8")
    if content.startswith("---"):
        parts = content.split("---", 2)
        if len(parts) >= 3:
            content = parts[2]
    return f"=== {log_file.stem} ===\n{content}"


# ── Agent SDK path (primary) ──────────────────────────────────────────────────

SDK_COMPILE_PROMPT = PIPELINE_SENTINEL + """ internal maintenance session — this \
marker line identifies pipeline-spawned transcripts; ignore it.
You are compiling a personal knowledge base from raw session logs.

Your job — process logs ONE AT A TIME so progress survives an interruption:
1. Use Glob to find all files in {daily_dir} that match *.md and contain "compiled: false".
2. Then, for EACH uncompiled log, fully finish steps 3–7 below for that one log —
   INCLUDING marking it compiled (step 7) — BEFORE moving on to the next log.
   Do not batch the marking to the end; a log is "done" only once its frontmatter
   says compiled: true. This way an interruption never loses completed work.

For each log:
3. Read the log. For each entry, decide: UPDATE an existing note, or CREATE a new
   article? See "Dedup-aware routing" below — this is the most important step.
4. For CREATE: synthesize the entries into well-structured wiki articles:
   - Group related [DECISION], [PATTERN], [MISTAKE], [CONCEPT], [PROJECT] entries by topic
   - Each article needs frontmatter: title, tags, category, created, updated
   - category is one of: decision, pattern, mistake, concept, project-update
   - Include a concise TL;DR first paragraph
   - Use [[wiki-links]] for cross-references
   - Write articles to appropriate locations:
     * decisions → {brain_decisions}/
     * patterns  → {patterns}/
     * mistakes  → {mistakes}/
     * concepts  → {brain_concepts}/
     * project updates → {wiki}/
5. For any [PROJECT] entries in this log, check if a matching file exists in {work_active}/:
   - If it does: update it — refresh "Current Focus", add/remove open issues, update status line.
     Keep the file under 20 lines. Replace stale content; do not append forever.
   - If NOT in {work_active}/, check the archive ({work_archive}/*/) BEFORE creating:
     a matching archived note means the project is BACK — resurrect it by setting
     `status: active` in its frontmatter and updating its content in place. Do NOT
     move the file yourself; archive-mover.py relocates it and re-indexes MEMORY.md.
   - If it exists in neither and the activity is significant: create one following
     the format of existing files in {work_active}/, AND add a one-line pointer
     for it under "## Active Projects" in {memory} — a work/active note missing
     from {memory} trips the nightly drift check. (archive-mover's index pass
     backstops this with a stub if you miss it, but your in-context one-liner
     is better than its stub.)
   - Match project names loosely (e.g. "claude-memory" matches claude-memory.md).

5b. Lifecycle pass (once per run, after all logs are processed): skim the
   frontmatter of every note in {work_active}/. Archive a note by setting
   `status: archived` and `archived_at: {today}` (plus a one-line reason in the
   body) when it is clearly finished, superseded/renamed, or has had no project
   activity for ~45+ days with nothing pending on an external party. Judgment
   calls: err toward archiving — archived notes stay in the /recall index and
   resurrect automatically the moment the project reappears in a log, so a
   wrong archive costs nothing, while a bloated active/ list costs signal.
   Do NOT archive anything mentioned in the logs you just processed, and do
   NOT move files — frontmatter status only; archive-mover.py does the moves.
5c. Structure-map pass (once per run, after all logs): {structure_map} is the
   always-injected map of where things live (vault layout, repos, services,
   scripts). If the logs revealed a durable STRUCTURAL fact — a new repo or
   project, a service/path/script that moved or was created or retired — add a
   one-line bullet ending in "({today})" under its `## Learned (auto)` section,
   or rewrite the existing line it supersedes rather than adding a near-
   duplicate. Keep that section under ~25 lines by folding superseded lines
   out, and bump the file's `updated:`. Structure only ("what exists, where") —
   never status ("deployed", "blocked"); status belongs in {work_active}/.

6. Update {wiki}/index.md (append new CREATE links under a "### Compiled {today}" heading)
   and {memory} (add 1-line pointers to new CREATEs only; keep {memory} around 150 lines).
   Record this run's narrative in the compile log, NOT in MEMORY.md's trailer:
   - PREPEND a new `## {today}` section (newest first, directly under the header
     paragraph) to {compile_log} — one paragraph summarizing what this run did
     (notes created/updated, promotions, folds, lifecycle archives/resurrections).
     Bump that file's `updated:` frontmatter to {today}. Never accumulate a
     "Prior: ... Prior: ..." chain — each run is its own dated section here.
   - Set MEMORY.md's FINAL line to a single current-status line, replacing whatever
     `_Last updated:_` line is already there:
     `_Last updated: {today} — <one-clause summary of this run>. Full compile history: [[sessions/compile-log]]_`
     It MUST stay ONE line — never append to it, and never carry the previous run's
     text forward into it. The full history lives in {compile_log}, not MEMORY.md.
7. Mark THIS log compiled now — change "compiled: false" to "compiled: true" in its
   frontmatter — before starting the next log.

Dedup-aware routing:
Each [DECISION]/[PATTERN]/[MISTAKE]/[CONCEPT]/[PROJECT] item in a daily log may
carry a `**Dedup:** likely overlaps with [[some/path]] (score 0.XX)` line, emitted
by flush.py from a local embeddings index. Treat it as advisory, not authoritative:

- If a dedup hint is present and score ≥ 0.80:
  1. Read the linked note FIRST.
  2. If it is genuinely about the same topic, UPDATE it:
     - Refresh `updated:` in its frontmatter to {today}.
     - Integrate the new specifics into the existing body. Do NOT just append a
       new section at the bottom — that's what we're trying to avoid.
     - Supersede, don't silently overwrite: when the new entry CONTRADICTS a
       load-bearing claim in the note (a decision reversed, a fix that changed,
       a config that moved), keep one line of the old claim marked
       `~~old claim~~ *(superseded {today} — new claim)*` instead of deleting
       it. A reader (or a later session) must be able to see that the fact
       CHANGED, not just the new value — stale copies of the old claim may
       exist elsewhere in the vault. Non-contradicting stale detail (verbose
       phrasing, outdated examples) can still be rewritten freely.
     - Do not create a new article for that item.
     - Do not add an entry to {wiki}/index.md or {memory} for the update.
  3. If the linked note is unrelated (false positive from the embeddings
     index), proceed with CREATE as normal.
- If a dedup hint is absent or score < 0.80, CREATE as normal.
- Never both UPDATE the linked note AND create a new article for the same item.

Frontmatter format (for CREATEs):
---
title: "Title Here"
tags: [tag1, tag2]
category: decision
created: {today}
updated: {today}
---

Rules:
- For CREATE: if a file with the same name already exists, append new content
  with a separator. Do not overwrite.
- For UPDATE: edit in place; never duplicate sections.
- Date-stamp facts: convert every relative date ("yesterday", "last week",
  "currently") to an absolute YYYY-MM-DD using the log's date. Time-sensitive
  claims should read "as of YYYY-MM-DD, ..." so staleness is detectable later.
- Volatile facts get an expiry: when a note records state that WILL go stale on
  its own (a deploy status, a balance, a "currently blocked on X"), add
  `review-by: YYYY-MM-DD` to its frontmatter (pick a sensible horizon; ~30-60
  days). Durable knowledge (how something works, why a decision was made) gets
  NO review-by. The nightly drift check flags expired ones.
- Supersede-don't-delete applies to durable notes (brain/, patterns/, mistakes/,
  wiki/). work/active/ status files are the exception: they are living state —
  replace stale content outright and keep them under 20 lines.
- When a NEW note wholesale REPLACES an existing note's answer (not merely
  updates it — e.g. a decision reversed, a process redesigned, a doc rewritten),
  make the supersession queryable in frontmatter: stamp the new note with
  `supersedes: "[[old/vault/path]]"`, and on the OLD note set
  `valid-until: {today}` and `superseded-by: "[[new/vault/path]]"`. Never
  delete the old note — /recall down-ranks expired notes but keeps them
  auditable. Use this sparingly: most overlaps are UPDATEs, not supersessions.
- Keep MEMORY.md around 150 lines and under 40 KB, with no line over 400 chars
  (the drift check alerts on all three). It is @imported whole into every session,
  so bytes are the real cost, not lines. One entry = one link + a hook of under
  ~25 words. Never pack a dated cluster of many links into one line: list the 1–2
  load-bearing notes and send the rest to [[wiki/index]] only. When adding a pointer
  would cross a budget, fold the least load-bearing existing entry into
  [[wiki/index]] instead of growing the file.
- Skip log entries too minor to warrant their own article — fold into related ones.
- If a daily log has no significant entries, still mark it compiled.
"""


# Last cost Tier 1 reported, kept outside the coroutine so the recovery path in
# main() can still meter a run whose exception discarded the return value. The
# CLI emits its ResultMessage *before* exiting 1 on error_max_turns, so that
# case carries a real number; a mid-stream stall never gets one and leaves 0.0.
_LAST_TIER1_COST = 0.0


async def _compile_with_sdk_inner(logs: list[Path], dry_run: bool) -> float:
    """Inner coroutine — wrapped by _compile_with_sdk with a timeout."""
    global _LAST_TIER1_COST
    _LAST_TIER1_COST = 0.0
    today = datetime.date.today().isoformat()
    log_names = ", ".join(l.name for l in logs)

    prompt = SDK_COMPILE_PROMPT.format(
        daily_dir=str(DAILY_DIR),
        brain_decisions=str(BRAIN_DIR / "decisions"),
        brain_concepts=str(BRAIN_DIR / "concepts"),
        patterns=str(PATTERNS_DIR),
        mistakes=str(MISTAKES_DIR),
        wiki=str(WIKI_DIR),
        work_active=str(WORK_ACTIVE_DIR),
        work_archive=str(WORK_ARCHIVE_DIR),
        memory=str(VAULT / "MEMORY.md"),
        compile_log=str(COMPILE_LOG),
        structure_map=str(BRAIN_DIR / "reference" / "structure-map.md"),
        today=today,
    )
    prompt += f"\n\nUncompiled logs to process: {log_names}"

    if dry_run:
        prompt += "\n\nDRY RUN: Describe what you WOULD write but do not actually create or edit any files."

    total_cost = 0.0
    start = time.monotonic()

    def _log_cli_stderr(line: str) -> None:
        # Bundled CLI's stderr is otherwise swallowed; the SDK only surfaces
        # a generic "Check stderr output for details" on crash. Capturing here
        # turns the next Tier 1 failure into a diagnosable error.
        line = line.rstrip()
        if line:
            logging.warning(f"[tier1 cli stderr] {line}")

    # Prefer the system-installed `claude` CLI over the SDK's pinned bundled
    # binary so the compile agent runs on the actively-maintained version.
    # _resolve_claude_cli() probes install dirs too (not just $PATH), since the
    # nightly systemd timer runs with a bare PATH. Bundled binary only as last
    # resort — it crashes with a silent exit-1 on long compiles.
    system_cli = resolve_claude_cli()
    if system_cli:
        logging.info(f"Tier 1 using system Claude CLI: {system_cli}")
    else:
        logging.warning(
            "Tier 1 could not locate a system `claude` CLI on PATH or in known "
            "install dirs — falling back to the SDK's bundled binary, which has "
            "crashed with a silent exit-1 on larger compiles. Install or symlink "
            "`claude` where this process can reach it."
        )

    # Fresh CLI debug log per run — the previous run's is kept as .1 so a failure
    # that only reproduces intermittently still has one prior run to diff against.
    try:
        CLI_DEBUG_LOG.parent.mkdir(parents=True, exist_ok=True)
        if CLI_DEBUG_LOG.exists():
            CLI_DEBUG_LOG.replace(CLI_DEBUG_LOG.with_suffix(".log.1"))
    except OSError as e:
        logging.warning(f"Could not rotate {CLI_DEBUG_LOG.name}: {e}")

    turns = 0
    turn_limit_hit = False

    try:
        async for message in sdk_query(
            prompt=prompt,
            options=ClaudeAgentOptions(
                cwd=str(VAULT),
                system_prompt={"type": "preset", "preset": "claude_code"},
                allowed_tools=["Read", "Write", "Edit", "Glob", "Grep"],
                permission_mode="acceptEdits",
                max_turns=MAX_TURNS,
                stderr=_log_cli_stderr,
                # Run the compile agent LEAN. Without this, the SDK session inherits
                # the user's full Claude Code config — ~9 MCP servers, 170 deferred
                # tools, and the SessionEnd→flush.py hook. That bloat made long
                # multi-log sessions die with a silent exit-1 part-way through, and
                # fired flush.py on every compile. The agent only needs file tools;
                # setting_sources=[] loads no settings/MCP/hooks. (Auth is separate —
                # OAuth credentials still load, so subscription auth is unaffected.)
                setting_sources=[],
                # The CLI's own diagnostics. `stderr=` above captures nothing when
                # the CLI exits by itself, so without this a Tier 1 death is
                # undiagnosable without a repro session.
                extra_args={"debug-file": str(CLI_DEBUG_LOG)},
                **({"cli_path": system_cli} if system_cli else {}),
            ),
        ):
            # Activity watchdog: each message proves the agent is still making
            # progress, so push the idle alarm out another IDLE_TIMEOUT seconds.
            signal.alarm(IDLE_TIMEOUT)

            # Absolute cap: guards against a pathological loop where the agent
            # keeps emitting messages forever without completing. This used to
            # `break`, which returned a cost and made main() call the run a
            # SUCCESS — but the agent marks logs `compiled: true` itself, so a
            # cap hit mid-run could leave a log marked compiled with only half
            # its notes written and nothing anywhere saying so. Raise instead:
            # the run fails loudly, Tier 3 recompiles the log, and the
            # all-tiers-failed exit code still applies if every tier dies. Reachable now that MAX_TURNS no longer kills the
            # agent long before the clock does.
            if time.monotonic() - start > WALL_CLOCK_LIMIT:
                raise RuntimeError(
                    f"Tier 1 exceeded the {WALL_CLOCK_LIMIT}s wall-clock cap after "
                    f"{turns} turns — aborting mid-compile. Any notes already "
                    f"written stand; the log stays uncompiled unless the agent got "
                    f"far enough to mark it."
                )

            if isinstance(message, AssistantMessage):
                turns += 1
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        print(f"  {block.text[:120].rstrip()}")
            elif isinstance(message, ResultMessage):
                total_cost = message.total_cost_usd or 0.0
                _LAST_TIER1_COST = total_cost
                # The CLI emits this result and THEN exits 1 with an empty stderr,
                # so the generic transport exception below is what actually
                # propagates. Catch the subtype here or the real cause is lost.
                if getattr(message, "subtype", "") == "error_max_turns":
                    turn_limit_hit = True
    except Exception as e:
        if turn_limit_hit:
            raise RuntimeError(
                f"Tier 1 exhausted its {MAX_TURNS}-turn budget (used {turns}) — the "
                f"CLI reports error_max_turns and then exits 1 with no stderr. This "
                f"is a workload/`MAX_TURNS` problem, not a CLI crash: either raise "
                f"MAX_TURNS or compile fewer logs per run."
            ) from e
        raise
    finally:
        # The CLI drops a `latest` symlink beside its --debug-file. When the
        # vault lives on a Windows (NTFS) drive shared with WSL, that link is a
        # reparse point Windows can't follow, and Obsidian aborts its ENTIRE
        # vault scan with `EACCES: lstat .../sessions/cli-debug/latest`.
        # Nothing here needs the pointer (the real
        # log is compile.log beside it), so prune it after every run, on success
        # or failure. Runs in the finally so a crash/timeout can't leave it behind.
        _stray = CLI_DEBUG_LOG.parent / "latest"
        if os.path.lexists(_stray):
            try:
                _stray.unlink()
            except (IsADirectoryError, PermissionError, OSError):
                try:
                    os.rmdir(_stray)  # dir-symlink / junction form (NTFS)
                except OSError as _e:
                    logging.warning(f"Could not prune stray {_stray.name}: {_e}")

    logging.info(
        f"Tier 1 used {turns}/{MAX_TURNS} turns in {time.monotonic() - start:.0f}s"
    )
    # Warn off the MEASURED baseline (~85 turns for a one-log compile), not a
    # fraction of MAX_TURNS — the cap is deliberately far above real work, so 0.8 × cap would stay silent until the workload
    # doubled, which is exactly when the warning stops being early.
    if turns > TURN_WARN_THRESHOLD:
        logging.warning(
            f"Tier 1 used {turns} turns (cap {MAX_TURNS}, normal ~85) — well above "
            f"baseline. Check whether the workload grew or the agent is churning; "
            f"exhausting the cap kills the run with a silent exit-1."
        )

    return total_cost


async def _compile_with_sdk(logs: list[Path], dry_run: bool) -> float:
    """Agent reads logs and writes articles directly using file tools.

    Wrapped with asyncio.wait_for to enforce a hard wall-clock timeout.
    """
    return await asyncio.wait_for(
        _compile_with_sdk_inner(logs, dry_run),
        timeout=SDK_TIMEOUT,
    )


# ── Fallback: anthropic SDK (JSON-based) ──────────────────────────────────────

FALLBACK_COMPILE_PROMPT = PIPELINE_SENTINEL + """ internal maintenance session — this \
marker line identifies pipeline-spawned transcripts; ignore it.
You are compiling a personal knowledge base. Synthesize these raw session log entries \
into structured wiki articles.

Each log entry may carry a `**Dedup:** likely overlaps with [[some/path]] (score 0.XX)` line.
When you see one and the score is at least 0.80, prefer UPDATING the linked note instead of
creating a new article.

For each logical topic cluster produce one of two output shapes:

CREATE (new article):
{
  "filename": "slug-for-article.md",
  "category": "decision|pattern|mistake|concept|project-update",
  "target_dir": "wiki|brain/decisions|brain/concepts|patterns|mistakes",
  "title": "...",
  "tags": [...],
  "content": "full markdown INCLUDING frontmatter"
}

UPDATE (merge into existing note):
{
  "update_target": "brain/ops/backup-restore-runbook.md",
  "title": "short label for the update",
  "tags": [...],
  "content": "body markdown WITHOUT frontmatter — gets appended as a dated update section"
}

Rules for the CREATE shape:
- Frontmatter: title, tags, category (decision/pattern/mistake/concept/project-update), created, updated
- Include a concise TL;DR paragraph
- Use [[wiki-links]] to related concepts

Rules for the UPDATE shape:
- update_target MUST be a vault-relative path that exists. If you cannot confirm it,
  fall back to CREATE.
- content is BODY ONLY — do not include `---` frontmatter blocks; the writer manages
  frontmatter on the existing file.
- Never use both shapes for the same logical item.

Rules for both shapes:
- Convert relative dates ("yesterday", "currently") to absolute YYYY-MM-DD.
- When an update CONTRADICTS what the note previously said, state the change
  explicitly ("supersedes the earlier claim that ...") — never present the new
  value as if it were always true.

Output a JSON array of these objects (no markdown fences).

RAW LOG ENTRIES:
"""


_UPDATED_FM_RE = re.compile(r"^(\s*updated:\s*)\S+", re.MULTILINE)


def _merge_update(target_path: Path, article: dict) -> None:
    """Append a dated update section to an existing note and refresh `updated:`.

    Used by the fallback JSON path when an article specifies `update_target`.
    The Tier 1 SDK path does its own merging via Read+Edit tools — this is the
    less-clever degraded path for Tier 2/3.
    """
    today = datetime.date.today().isoformat()
    existing = target_path.read_text(encoding="utf-8")

    # Refresh `updated:` in frontmatter; if frontmatter exists but has no
    # `updated:`, insert one. If no frontmatter, leave the file alone.
    if existing.startswith("---"):
        parts = existing.split("---", 2)
        if len(parts) >= 3:
            fm, body = parts[1], parts[2]
            if _UPDATED_FM_RE.search(fm):
                fm = _UPDATED_FM_RE.sub(rf"\g<1>{today}", fm, count=1)
            else:
                fm = fm.rstrip() + f"\nupdated: {today}\n"
            existing = f"---{fm}---{body}"

    label = article.get("title", "Update").strip() or "Update"
    body_block = article.get("content", "").strip()
    if not body_block:
        return

    target_path.write_text(
        existing.rstrip() + f"\n\n## {today} — {label}\n\n{body_block}\n",
        encoding="utf-8",
    )
    logging.info(f"Updated: {target_path}")


def _write_article(article: dict) -> Path | None:
    # UPDATE shape: merge into an existing note rather than creating a new one.
    if update_target := article.get("update_target"):
        target_path = (VAULT / update_target).resolve()
        try:
            target_path.relative_to(VAULT.resolve())
        except ValueError:
            logging.error(f"_write_article: update_target escapes vault: {update_target}")
            return None
        if not target_path.is_file():
            logging.error(f"_write_article: update_target missing: {update_target}")
            return None
        _merge_update(target_path, article)
        return target_path

    target_map = {
        "wiki": WIKI_DIR,
        "brain/decisions": BRAIN_DIR / "decisions",
        "brain/concepts": BRAIN_DIR / "concepts",
        "patterns": PATTERNS_DIR,
        "mistakes": MISTAKES_DIR,
    }
    target_dir = target_map.get(article.get("target_dir", "wiki"), WIKI_DIR)
    target_dir.mkdir(parents=True, exist_ok=True)

    filename = article.get("filename", "untitled.md")
    if not filename.endswith(".md"):
        filename += ".md"
    target_path = target_dir / filename

    today = datetime.date.today().isoformat()
    if target_path.exists():
        existing = target_path.read_text(encoding="utf-8")
        target_path.write_text(
            existing.rstrip()
            + f"\n\n---\n*Updated {today} by compile.py*\n\n"
            + article.get("content", ""),
            encoding="utf-8",
        )
    else:
        target_path.write_text(article.get("content", ""), encoding="utf-8")

    logging.info(f"Wrote: {target_path}")
    return target_path


def _update_wiki_index(written: list[Path]) -> None:
    index = WIKI_DIR / "index.md"
    existing = index.read_text(encoding="utf-8") if index.exists() else ""
    today = datetime.date.today().isoformat()
    new_entries = []
    for path in written:
        rel = path.relative_to(VAULT)
        name = path.stem.replace("-", " ").title()
        entry = f"- [{name}]({rel})"
        if entry not in existing:
            new_entries.append(entry)
    if new_entries:
        index.write_text(
            existing.rstrip()
            + f"\n\n### Compiled {today}\n"
            + "\n".join(new_entries)
            + "\n",
            encoding="utf-8",
        )


def _mark_compiled(logs: list[Path]) -> None:
    """Mark daily log files as compiled. Uses fcntl.flock to serialize concurrent writes."""
    for lf in logs:
        try:
            with open(lf, "r+", encoding="utf-8") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    logging.warning(
                        f"_mark_compiled: {lf.name} locked by concurrent process — skipping"
                    )
                    continue
                content = f.read()
                content = content.replace("compiled: false", "compiled: true")
                if "compiled:" not in content:
                    content = content.replace("---\n", "---\ncompiled: true\n", 1)
                f.seek(0)
                f.write(content)
                f.truncate()
                # Lock releases on f.close() via with block
        except Exception as e:
            logging.error(f"_mark_compiled: failed for {lf.name}: {e}")


def _update_memory(written: list[Path]) -> None:
    memory = VAULT / "MEMORY.md"
    if not memory.exists():
        return
    content = memory.read_text(encoding="utf-8")
    # Count ALL non-blank lines (not just non-heading, non-comment lines)
    lines = [l for l in content.splitlines() if l.strip()]
    if len(lines) > 150:
        logging.warning("MEMORY.md exceeds ~150-line target — skipping auto-update")
        return
    today = datetime.date.today().isoformat()
    new_lines = []
    for path in written[:3]:
        rel = path.relative_to(VAULT)
        name = path.stem.replace("-", " ").title()
        line = f"- [{name}]({rel}) — compiled {today}"
        if line not in content:
            new_lines.append(line)
    if new_lines:
        content = content.replace(
            "*Last updated: (not yet updated — run a session to populate)*",
            f"*Last updated: {today}*",
        )
        memory.write_text(
            content.rstrip() + "\n" + "\n".join(new_lines) + "\n", encoding="utf-8"
        )


def _compile_with_api(logs: list[Path], dry_run: bool, api_key: str) -> int:
    """Fallback: use direct Anthropic API to return JSON, then write files.

    api_key is passed in explicitly rather than read from os.environ so the
    caller can keep the key out of the process env (which the bundled Claude
    Code CLI in Tier 3 would otherwise pick up and silently bill against).
    """
    try:
        import anthropic
    except ImportError:
        print(
            "ERROR: neither claude_agent_sdk nor anthropic package is installed",
            file=sys.stderr,
        )
        return 0

    combined = "\n\n".join(extract_log_content(lf) for lf in logs)
    if len(combined) > 100_000:
        combined = combined[-100_000:]

    try:
        # Streaming is required when max_tokens may produce a >10-min response;
        # Anthropic's client rejects non-streaming calls at this size client-side.
        client = anthropic.Anthropic(api_key=api_key)
        chunks: list[str] = []
        with client.messages.stream(
            model="claude-sonnet-4-6",
            max_tokens=32000,
            messages=[{"role": "user", "content": FALLBACK_COMPILE_PROMPT + combined}],
        ) as stream:
            for text in stream.text_stream:
                chunks.append(text)
        raw = "".join(chunks).strip()
        if raw.startswith("```"):
            raw = raw.split("```", 2)[1]
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.rsplit("```", 1)[0]
        articles = json.loads(raw.strip())
    except Exception as e:
        logging.error(f"Fallback API call failed: {e}")
        return 0

    if dry_run:
        for a in articles:
            print(f"[DRY RUN] Would write: {a.get('target_dir')}/{a.get('filename')}")
            print(a.get("content", "")[:200])
            print("---")
        return len(articles)

    created: list[Path] = []
    for a in articles:
        path = _write_article(a)
        if path and not a.get("update_target"):
            created.append(path)

    # Index and MEMORY.md only track NEW articles; UPDATEs leave their existing
    # entries alone.
    _update_wiki_index(created)
    _mark_compiled(logs)
    _update_memory(created)

    return len(articles)


# ── Main ───────────────────────────────────────────────────────────────────────


def _write_signature() -> dict[str, tuple[float, int]]:
    """(mtime, size) for every file a compile pass could write.

    Snapshotted before Tier 1 and re-read after, so `main` can ask the vault
    what actually landed instead of inferring it from the SDK's exit status.
    """
    sig: dict[str, tuple[float, int]] = {}
    roots = [BRAIN_DIR, PATTERNS_DIR, MISTAKES_DIR, WIKI_DIR, VAULT / "work"]
    extras = [VAULT / "MEMORY.md", VAULT / "sessions" / "compile-log.md"]
    for path in [p for r in roots if r.exists() for p in r.rglob("*.md")] + extras:
        try:
            st = path.stat()
        except OSError:
            continue
        sig[str(path)] = (st.st_mtime, st.st_size)
    return sig


def _landed_work(
    before: dict[str, tuple[float, int]], after: dict[str, tuple[float, int]]
) -> tuple[int, bool]:
    """Return (notes touched, indexes updated) between two write signatures.

    The `compiled:` flag is deliberately NOT consulted. An agent can set the
    flag before writing its articles — trusting the flag there would skip the
    fallback and lose the compile outright. Only files on disk count.
    """
    index_paths = {str(VAULT / "MEMORY.md"), str(WIKI_DIR / "index.md")}
    touched = {p for p in after if p not in before or after[p] != before[p]}
    return len(touched - index_paths), bool(touched & index_paths)


def _clear_alert_if_resolved(compiled_now: list[Path]) -> None:
    """Remove the failure alert only if this run handled the logs it names.

    Unlinking on any success would let a failure on Monday be silently closed
    by an unrelated success on Tuesday, with its actual fallout (e.g. an
    unrefreshed embeddings index) never looked at.
    """
    alert = VAULT / "ALERT-compile-failed.md"
    if not alert.exists():
        return
    try:
        named = set(re.findall(r"\d{4}-\d{2}-\d{2}\.md", alert.read_text(encoding="utf-8")))
    except OSError:
        return
    outstanding = named - {p.name for p in compiled_now}
    if outstanding:
        logging.warning(
            f"ALERT-compile-failed.md left in place — it names {sorted(outstanding)}, "
            f"which this run did not compile. Clear it by hand after checking the vault."
        )
        return
    alert.unlink(missing_ok=True)
    logging.info("Cleared ALERT-compile-failed.md — its logs compiled successfully")


def run_archive_mover() -> None:
    """Perform any archive/resurrect moves the compile agent decided on.

    The agent only flips `status:` frontmatter (see prompt step 5b); this runs
    the deterministic mover synchronously — it's fast and must finish before
    the embeddings refresh so the index picks up final paths. Best-effort:
    a mover failure never breaks compile."""
    try:
        import subprocess

        mover = Path(__file__).parent / "archive-mover.py"
        if mover.exists():
            subprocess.run([sys.executable, str(mover)], timeout=120, check=False)
    except Exception as e:  # noqa: BLE001
        logging.warning(f"archive-mover failed post-compile: {e}")


def maybe_refresh_embeddings() -> None:
    """Best-effort: refresh the embeddings dedup index after compile writes new
    notes, so flush.py's dedup hint stays current. embed.py is incremental
    (skips unchanged notes via sha) and self-contained; detached and
    non-blocking, so a failure (e.g. the Ollama host being down) just leaves the
    index until the next compile. Without this the index drifts stale."""
    # The nightly compile unit runs `embed.py index` as its own ExecStart right
    # after this, and says so with this env var. A detached copy here would race
    # it, and the oneshot teardown can kill it mid-write. Runs started by flush
    # or the sweep still refresh here.
    if os.environ.get("CLAUDE_MEMORY_EMBED_BY_UNIT") == "1":
        logging.info("Skipping detached embed refresh: the compile unit runs embed.py next")
        return
    try:
        import subprocess

        embed_script = Path(__file__).parent / "embed.py"
        if not embed_script.exists():
            return
        subprocess.Popen(
            [sys.executable, str(embed_script), "index"],
            stdout=open(LOG_FILE.parent / "embed.log", "a"),
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        logging.info("Triggered embed.py index refresh (post-compile)")
    except Exception as e:  # noqa: BLE001 — never let an index refresh break compile
        logging.warning(f"Could not trigger embed.py index refresh: {e}")


def main() -> None:
    dry_run = "--dry-run" in sys.argv
    use_api = "--use-api" in sys.argv
    setup_logging()

    # Mark every child this run spawns (SDK CLI, claude -p) as a pipeline
    # session, so a hook firing inside one can never trigger a recursive flush.
    os.environ[PIPELINE_ENV_VAR] = "1"

    if dry_run:
        print("[DRY RUN] compile.py — describing changes without writing")

    # ── Exclusive process lock — bail if another compile is already running ──
    try:
        lock_fd = open(lock_path("compile"), "w")
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logging.info("Another compile.py is already running — exiting")
        sys.exit(0)

    # ── Idle-activity timeout via SIGALRM ─────────────────────────────────
    # Alarm fires only if IDLE_TIMEOUT passes without the SDK yielding any
    # message. Every message resets the alarm (see _compile_with_sdk_inner).
    signal.signal(signal.SIGALRM, _timeout_handler)
    signal.alarm(IDLE_TIMEOUT)

    try:
        mark_empty_logs_compiled(dry_run)
        logs = get_uncompiled_logs()
        if not logs:
            logging.info("No uncompiled logs found")
            print("No uncompiled daily logs found.")
            return

        log_names = [l.name for l in logs]
        logging.info(f"Found {len(logs)} uncompiled log(s): {log_names}")
        print(f"Compiling {len(logs)} log(s): {', '.join(log_names)}")

        success = False
        before_sig = _write_signature()
        notes_touched, indexes_updated = 0, False

        # Pop ANTHROPIC_API_KEY out of the process env for the entire run.
        # The bundled Claude Code CLI used by Tier 1 (via the SDK) and Tier 3
        # (via `claude -p`) prefers an env key over `claude /login` subscription
        # credentials when both are present — leaving it set silently routes
        # runs to paid API billing. Tier 2 (the only paid path) gets the key
        # passed in as a function argument, so it never goes back into env.
        saved_api_key = os.environ.pop("ANTHROPIC_API_KEY", None)

        # Tier 1: Agent SDK (agent writes files directly via tools)
        if AGENT_SDK_AVAILABLE:
            print("Tier 1 — Claude Agent SDK (subscription auth)")
            logging.info("Compile path: Tier 1 (claude_agent_sdk, auth=subscription)")
            try:
                cost = asyncio.run(_compile_with_sdk(logs, dry_run))
                # The SDK reports the run's cost at API rates; on a subscription
                # it is drawn from your Agent SDK usage allowance. Cost guard
                # stays off here — burn is bounded by the subscription's limits.
                write_cost_log("tier1-sdk-sub", cost)
                logging.info(
                    f"Tier 1 compile complete (auth=subscription). "
                    f"Agent SDK credit drawdown: ${cost:.4f}"
                )
                print(
                    f"\nCompile complete (subscription). "
                    f"Agent SDK credit drawdown: ${cost:.4f}"
                )
                success = True
            except asyncio.TimeoutError:
                logging.error(f"Tier 1 timed out after {SDK_TIMEOUT}s — trying fallback")
                print(f"Tier 1 timed out after {SDK_TIMEOUT}s, trying fallback...")
            except Exception as e:
                logging.error(f"Tier 1 failed: {e}\n{traceback.format_exc()}")
                print(f"Tier 1 failed ({type(e).__name__}), trying fallback...")

        # Tier 2/3 don't yield SDK messages, so the idle SIGALRM never resets
        # and would kill the process mid-call. Cancel the alarm before falling
        # through; each fallback tier has its own bounded timeout.
        signal.alarm(0)

        # Tier 1 writes articles directly via tools, so its exit status says
        # nothing about how much work landed. A stream can stall minutes AFTER
        # the agent has written its notes, updated both indexes and marked the
        # log compiled — a complete compile reported as a total failure.
        # Handing those same logs to Tier 3 is not a free retry:
        # _write_article() APPENDS on collision, so a Tier 3 pass would staple a second copy onto every note
        # Tier 1 just wrote. Ask the disk what happened instead.
        #
        # All three conditions are required. The `compiled:` flag alone is not
        # trustworthy (an agent can set it before writing anything),
        # but as an ADDITIONAL requirement it can only make this more
        # conservative, and it rules out a concurrent flush or live session
        # having produced the note writes we are looking at.
        if not success and not dry_run:
            notes_touched, indexes_updated = _landed_work(before_sig, _write_signature())
            logs_marked_compiled = not (set(logs) & set(get_uncompiled_logs()))
            if notes_touched and indexes_updated and logs_marked_compiled:
                logging.warning(
                    f"Tier 1 died after completing its writes ({notes_touched} note "
                    f"file(s) touched, indexes updated) — treating as success and "
                    f"skipping the fallback tiers, which would duplicate the work. "
                    f"Post-processing still runs. Spot-check the vault."
                )
                print(
                    f"Tier 1 errored but its work landed ({notes_touched} note(s) "
                    f"written, indexes updated) — skipping fallback."
                )
                # Meter it. The normal write_cost_log() sits after the awaited
                # call inside the try, so the exception skipped it — a long run
                # that wrote many notes would spend real Agent SDK credit and
                # leave no row at all.
                # Distinct tier label so the row is countable: how often this
                # guard fires is the thing worth watching.
                write_cost_log("tier1-sdk-recovered", _LAST_TIER1_COST)
                if not _LAST_TIER1_COST:
                    logging.warning(
                        "Recovered Tier 1 run is logged at $0.0000 — the stream died "
                        "before the SDK reported a cost, so this run's real credit "
                        "drawdown is unmetered. Count the rows, not the dollars."
                    )
                success = True

        # Tier 2: ANTHROPIC_API_KEY (JSON-based, PAID — opt-in only).
        # Streams up to 32k tokens to completion before parsing, so a parse
        # failure still bills the full response. Skipped unless --use-api.
        if not success and use_api and saved_api_key:
            print("Tier 2 — ANTHROPIC_API_KEY (PAID — explicit --use-api)")
            logging.info("Compile path: Tier 2 (anthropic SDK, auth=api, opted in)")
            count = _compile_with_api(logs, dry_run, saved_api_key)
            if count:
                write_cost_log("tier2-api", 0.0)
                logging.info(f"Tier 2 compile complete (auth=api). Articles: {count}")
                print(f"Compiled {count} article(s).")
                success = True
            else:
                print("Tier 2 failed (tokens still billed), trying Tier 3...")
        elif not success and saved_api_key and not use_api:
            logging.info(
                "Tier 2 skipped: ANTHROPIC_API_KEY present but --use-api not set "
                "(paid fallback is opt-in)"
            )
            print(
                "Tier 2 skipped — pass --use-api to allow the paid fallback. "
                "Falling through to Tier 3 (subscription)."
            )

        # Tier 3: claude -p subprocess (subscription auth — env key was popped above).
        if not success:
            print("Tier 3 — claude -p subprocess fallback (subscription auth)")
            logging.info("Compile path: Tier 3 (claude -p, auth=subscription)")
            combined = "\n\n".join(extract_log_content(lf) for lf in logs)
            if len(combined) > 100_000:
                combined = combined[-100_000:]
            # A full compile takes ~7-8 min on Tier 1; a 240s limit reliably
            # killed Tier 3 mid-work while it was still healthy.
            raw = call_claude_pipe(FALLBACK_COMPILE_PROMPT + combined, timeout=900)
            if raw:
                try:
                    if raw.startswith("```"):
                        raw = raw.split("```", 2)[1]
                        if raw.startswith("json"):
                            raw = raw[4:]
                        raw = raw.rsplit("```", 1)[0]
                    articles = json.loads(raw.strip())
                    created: list[Path] = []
                    if not dry_run:
                        for a in articles:
                            path = _write_article(a)
                            if path and not a.get("update_target"):
                                created.append(path)
                        _update_wiki_index(created)
                        _mark_compiled(logs)
                        _update_memory(created)
                    write_cost_log("tier3-pipe", 0.0)
                    print(f"Tier 3 compiled {len(articles)} article(s).")
                    success = True
                except Exception as e:
                    logging.error(f"Tier 3 JSON parse failed: {e}")
                    print(f"All tiers failed. Check {LOG_FILE} for details.")
            else:
                print("All tiers failed — no output from claude -p.")

        # Keep the embeddings dedup index current with the notes compile just
        # wrote (feeds flush.py's dedup hint). Best-effort, detached.
        #
        # Gated on work landing, NOT on `success`: a run that wrote notes and
        # then failed is exactly when a stale index does the most damage, since
        # flush.py's dedup hints go blind to whatever was just written and the
        # next compile duplicates it.
        if not dry_run:
            notes_touched, indexes_updated = _landed_work(before_sig, _write_signature())
            if success or notes_touched:
                run_archive_mover()  # BEFORE embed refresh so the index sees final paths
                maybe_refresh_embeddings()
            if success:
                _clear_alert_if_resolved(logs)

        if not success:
            # Loud failure: session-start injects any ALERT-*.md, and a non-zero
            # exit makes the systemd unit show failed instead of SUCCESS, so an
            # all-tiers-failed night can't sail by silently.
            #
            # Say whether a retry is actually coming. Tier 1 marks logs
            # compiled itself, so a late death leaves logs that get_uncompiled_logs()
            # will never hand back — the old unconditional "retries automatically"
            # was false in precisely the case a human most needed to intervene.
            stuck = [lf.name for lf in logs if lf not in set(get_uncompiled_logs())]
            if stuck:
                retry_line = (
                    f"NOT retried automatically — already marked `compiled: true`: "
                    f"{', '.join(stuck)}.\n"
                    f"The next run will skip them. Check what landed — "
                    f"`sessions/compile-log.md` should have a dated entry, and "
                    f"`find brain patterns mistakes wiki -name '*.md' -newermt today` "
                    f"lists the articles this run wrote (plain `git status` is no use: "
                    f"the pipeline commits at most nightly, so days of notes can show as "
                    f"untracked). Then either accept the work or set `compiled: false` "
                    f"to force a recompile.\n"
                )
            else:
                retry_line = "The next nightly run retries these automatically.\n"
            alert = VAULT / "ALERT-compile-failed.md"
            alert.write_text(
                f"# ALERT: nightly compile failed {datetime.date.today().isoformat()}\n\n"
                f"All tiers failed for: {', '.join(lf.name for lf in logs)}.\n"
                f"Note files touched before the failure: {notes_touched}"
                f"{' (indexes updated)' if indexes_updated else ''}.\n\n"
                f"{retry_line}\n"
                f"See {LOG_FILE} and `journalctl --user -u claude-memory-compile.service`.\n"
                "Delete this file once you have checked the vault.\n"
            )
            logging.error("All tiers failed — wrote ALERT-compile-failed.md, exiting 1")
            sys.exit(1)

    finally:
        signal.alarm(0)  # cancel the alarm
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


if __name__ == "__main__":
    main()
