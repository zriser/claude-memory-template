#!/usr/bin/env python3
"""curate.py — weekly judgment-layer vault curation.

A weekly LLM cleanup earns its keep (semantic duplicate merges, orphan
promotion), but it has to run where it can also commit: a cleanup that edits
notes and leaves them uncommitted strands days of work. This runs the
judgment work locally, on the same infrastructure as compile.py, and then
commits deterministically.

Scope is ONLY what the daily automation can't do (deliberately trimmed):
  - semantic duplicate detection + merge (redirect stubs)
  - orphan absorption / promotion
  - vault-wide broken-link triage (drift check covers MEMORY.md only)
  - >=60-day stale-note judgment
  - session report + MEMORY.md footer
Explicitly NOT: archival (nightly lifecycle owns it), MEMORY.md index repair
(drift check), capture checks (sweep/gap-check), git (this wrapper owns it).

Division of labor mirrors the rest of the pipeline: the LLM edits notes; this
wrapper runs lint.py for it, then commits and pushes deterministically with
the PII pre-commit guard active. Runs Sundays 03:30 via
claude-memory-curate.timer (after the 02:30 compile).

  curate.py                 full weekly pass: lint, curation agent, commit, push
  curate.py --commit-only   commit the pipeline's paths, no agent, never pushes
                            (the nightly compile unit runs this as ExecStopPost)

Pushing: OFF by default. Only with CLAUDE_MEMORY_PUSH=1 and an `origin`
remote, and never to an origin whose URL names claude-memory-template (a
plain clone of the public template would otherwise publish your notes).
"""

from __future__ import annotations

import asyncio
import datetime
import fcntl
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from utils import (  # noqa: E402
    resolve_claude_cli,
    lock_path,
    VAULT,
    PIPELINE_ENV_VAR,
    PIPELINE_SENTINEL,
    AGENT_SDK_AVAILABLE,
)

LOG_FILE = VAULT / "sessions" / "curate.log"
WALL_CLOCK_LIMIT = 1800  # generous — duplicate passes read a lot of notes

PROMPT = PIPELINE_SENTINEL + """ internal maintenance session — this marker line
identifies pipeline-spawned transcripts; ignore it.
You are running the WEEKLY CURATION pass on the user's memory vault at {vault}.
Work unattended. lint.py has already been run for you — its report is at the
bottom. You have Read/Write/Edit/Glob/Grep only; git is handled by the wrapper
after you finish, so never attempt shell commands.

Your scope is ONLY the judgment work the daily automation cannot do. Daily
automation you must NOT duplicate or fight: capture (sweep timer), archival
(the nightly compile flips work/active frontmatter `status:` and
archive-mover.py relocates — do NOT archive, unarchive, or flag projects),
MEMORY.md index repair and budget (check-vault-drift.py alerts daily),
`review-by:` expiry (drift check).

Do these, in order:

1. SEMANTIC DUPLICATE PASS (your primary value): scan patterns/, mistakes/,
   brain/concepts/ for same-topic notes under different names. For each true
   duplicate pair: merge content into the better-named note, convert the other
   to a redirect stub (`<!-- Redirect: merged into <path> -->` as the body
   first line), and update inbound wikilinks. Related-but-distinct notes stay
   separate — record borderline pairs you deliberately kept in the report.
2. ORPHANS: from the lint report, promote real content orphans (add a pointer
   in the right MEMORY.md section if load-bearing, or a wikilink from a related
   note). sessions/*.md reports and work/archive/ notes are orphans by design —
   skip them.
3. BROKEN LINKS (vault-wide, from lint): fix links whose target exists under
   another name; leave aspirational links (deliberate todos for unwritten
   notes) alone and count them in the report.
4. STALE JUDGMENT: notes lint flags >=60 days stale — read each; if its facts
   look volatile add `review-by:` frontmatter, if superseded add a supersede
   pointer, if fine leave it. Do not delete anything.
5. REPORT: write sessions/{today}-weekly-curation.md summarizing counts and
   every merge/promotion/fix, in the style of prior weekly-cleanup reports.
   Update MEMORY.md's trailing `_Last updated:_` footer line with a one-line
   summary (keep the footer ONE line; do not grow MEMORY.md past 200 lines,
   40 KB, or any line past 400 chars — a pointer is a link plus a short hook).

Privacy rules apply to everything you write: no compensation figures, personal
contact details, government IDs, or secret VALUES — reference the system of
record instead (secrets by location, e.g. "~/.secrets/foo.env"). Cloud-drive
file IDs, internal hostnames, LAN IPs, container numbers and ports are NOT
sensitive — leave them alone. Do not open, flag, or write up security findings
during curation; a value already committed to this private repo is not an
incident (see the privacy tiers in CLAUDE.md).

LINT REPORT:
{lint_output}
"""


def setup_logging() -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler(sys.stdout)],
    )


def run_lint() -> str:
    try:
        proc = subprocess.run(
            [sys.executable, str(VAULT / "scripts" / "lint.py")],
            capture_output=True, text=True, timeout=300, cwd=str(VAULT),
        )
        return (proc.stdout or "") + (proc.stderr or "")
    except Exception as e:  # noqa: BLE001
        return f"(lint.py failed to run: {e})"


async def run_agent(prompt: str) -> float:
    from claude_agent_sdk import (
        AssistantMessage, ClaudeAgentOptions, ResultMessage, query as sdk_query,
    )

    cli_path = resolve_claude_cli()
    cost = 0.0
    async for message in sdk_query(
        prompt=prompt,
        options=ClaudeAgentOptions(
            cwd=str(VAULT),
            system_prompt={"type": "preset", "preset": "claude_code"},
            allowed_tools=["Read", "Write", "Edit", "Glob", "Grep"],
            permission_mode="acceptEdits",
            max_turns=120,
            setting_sources=[],  # lean session — no MCP servers, no hooks
            **({"cli_path": cli_path} if cli_path else {}),
        ),
    ):
        if isinstance(message, ResultMessage):
            cost = message.total_cost_usd or 0.0
    return cost


def reap_stale_lock() -> None:
    lock = VAULT / ".git" / "index.lock"
    try:
        if time.time() - lock.stat().st_mtime > 600:
            lock.unlink()
            logging.warning("Reaped stale .git/index.lock before commit")
    except OSError:
        pass


_SAFE_STDERR_PREFIXES = ("── PII guard", "pattern on .pii-denylist line ",
                         "pattern on .pii-denylist.example line ", "fatal: ", "error: ",
                         "Move the value", "Deliberate override", "note: ", "Fix them: ")
# The guard's "pattern N invalid" lines carry a line number and nothing else.
_SAFE_STDERR_EXACT = r"pattern \d+ invalid"


def safe_commit_stderr(stderr: str) -> str:
    """The lines of a failed commit's stderr that can't carry staged content or a
    denylist value. Everything else is counted, never logged (a hook may echo either)."""
    lines = (stderr or "").splitlines()
    import re as _re
    keep = [ln for ln in lines
            if ln.startswith(_SAFE_STDERR_PREFIXES) or _re.fullmatch(_SAFE_STDERR_EXACT, ln)]
    dropped = len([ln for ln in lines if ln.strip()]) - len(keep)
    if dropped:
        keep.append(f"({dropped} other stderr line(s) not logged; run `git commit` in the vault to see them)")
    return "\n".join(keep[-20:])


# What the pipeline commits. Explicit pathspecs, never a blanket add: untracked
# dropzone evidence folders (and anything else a session left lying around) must
# not be swept into a commit nobody reviewed. Everything compile and curate
# write is covered; anything else stays for you to commit by hand.
COMMIT_PATHS = ["wiki/", "brain/", "patterns/", "mistakes/", "daily/", "MEMORY.md",
                "work/", "sessions/*.md"]


def commit_and_push(push: bool = True, label: str = "weekly curation") -> None:
    """Deterministic commit with the PII guard active. Failure is loud, not
    silent — an uncommitted curation shows up in `git status` and the report
    still exists on disk either way. Commits COMMIT_PATHS only (`git commit --
    <paths>`), so anything else a session staged by hand is left staged."""
    reap_stale_lock()
    today = datetime.date.today().isoformat()
    try:
        subprocess.run(["git", "add", "--", *COMMIT_PATHS], cwd=str(VAULT), check=True, timeout=120)
        diff = subprocess.run(
            ["git", "diff", "--cached", "--quiet", "--", *COMMIT_PATHS], cwd=str(VAULT), timeout=60
        )
        if diff.returncode == 0:
            logging.info("No changes to commit.")
            return
        r = subprocess.run(
            ["git", "commit", "-m",
             f"vault: {label} {today}\n\nCo-Authored-By: Claude <noreply@anthropic.com>",
             "--", *COMMIT_PATHS],
            cwd=str(VAULT), capture_output=True, text=True, timeout=180,
        )
        if r.returncode != 0:
            # curate.log is tracked: log only lines known to carry no content. The
            # guard's own lines name the denylist line and files, never the value.
            logging.error(f"Commit failed (exit {r.returncode}, PII guard or git error):\n"
                          f"{safe_commit_stderr(r.stderr)}")
            return
        if not push:
            logging.info(f"{label}: committed (not pushed; the weekly run pushes).")
            return
        if os.environ.get("CLAUDE_MEMORY_PUSH") != "1":
            logging.info(f"{label}: committed (not pushed: set CLAUDE_MEMORY_PUSH=1 to push).")
            return
        # Check every URL `git push origin` would write to (push URLs can
        # differ from the fetch URL), then push to origin explicitly — a bare
        # `git push` follows the branch's upstream, which may be another remote.
        remote = subprocess.run(
            ["git", "remote", "get-url", "--push", "--all", "origin"], cwd=str(VAULT),
            capture_output=True, text=True, timeout=30,
        )
        if remote.returncode != 0 or not remote.stdout.strip():
            logging.info(f"{label}: committed (no `origin` remote, nothing to push).")
            return
        if "claude-memory-template" in remote.stdout.lower():
            logging.error(
                f"{label}: committed, NOT pushed: an `origin` push URL names "
                "claude-memory-template (the public template's name). Point origin "
                "at your own PRIVATE repo, under another name, to push your notes."
            )
            return
        p = subprocess.run(
            ["git", "push", "origin", "HEAD"], cwd=str(VAULT), capture_output=True,
            text=True, timeout=300,
        )
        if p.returncode != 0:
            logging.error(f"Push failed (commit is local):\n{p.stderr[-400:]}")
        else:
            logging.info("Curation committed and pushed.")
    except Exception as e:  # noqa: BLE001
        logging.error(f"commit_and_push error: {e}")


def main() -> int:
    setup_logging()
    lock_fd = open(lock_path("curate"), "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logging.info("Another curation run is active — exiting.")
        return 0

    # Nightly: the compile service's ExecStopPost commits the pipeline's paths
    # without curating or pushing, so the uncommitted window is a day, not a week.
    if "--commit-only" in sys.argv[1:]:
        commit_and_push(push=False, label="nightly commit")
        return 0

    if not AGENT_SDK_AVAILABLE:
        logging.error("claude_agent_sdk unavailable — curation needs Tier 1.")
        return 1

    os.environ[PIPELINE_ENV_VAR] = "1"          # children are pipeline sessions
    os.environ.pop("ANTHROPIC_API_KEY", None)   # subscription auth, $0

    logging.info("Weekly curation starting — running lint.py")
    lint_output = run_lint()[:20_000]
    prompt = PROMPT.format(
        vault=str(VAULT),
        today=datetime.date.today().isoformat(),
        lint_output=lint_output,
    )

    try:
        cost = asyncio.run(asyncio.wait_for(run_agent(prompt), timeout=WALL_CLOCK_LIMIT))
        logging.info(f"Curation agent finished (cost ${cost:.4f}, subscription drawdown)")
    except asyncio.TimeoutError:
        logging.error(f"Curation agent hit the {WALL_CLOCK_LIMIT}s ceiling — committing whatever landed")
    except Exception as e:  # noqa: BLE001
        logging.error(f"Curation agent failed: {e}")

    commit_and_push()
    logging.info("Weekly curation complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
