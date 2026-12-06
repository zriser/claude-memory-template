#!/usr/bin/env python3
"""
session-start.py — Called by the SessionStart hook.

Injects the vault's working context into a new Claude Code session, in this
order (the rest is shrunk, least load-bearing first, until the whole fits the
budget; alerts and the pickup count are cut only if they alone exceed it, and
then last):

  1. ⚠ Pipeline alerts      — every ALERT-*.md at the vault root (capture gap,
                               compile failure, vault drift, ...)
  2. ⏩ Resume               — a one-line count of saved /pickup notes
  3. Memory Index           — the head (~4 KB) of MEMORY.md, unless a CLAUDE.md
                               on the cwd's path already @imports the whole file
  4. Structure Map          — brain/reference/structure-map.md (where things live)
  5. Working Notes          — work/working/<cwd-basename>.md, the per-project
                               rolling scratchpad flush.py writes
  6. Recent Session Logs    — the last 3 days of daily/
  7. Active Projects        — the head of each work/active/ note
  8. Urgent items, vault git status

Claude Code replaces hook context over 10,000 characters with a file path and
a short preview, so everything is fitted to CONTEXT_BUDGET (default 9,500
bytes). Trim order, first to last: Active Projects, Recent Session Logs,
Structure Map, Memory Index, Working Notes.

Housekeeping on each run: deletes sessions/backup-*.jsonl older than 30 days
and (configurable, default 60 days) compiled daily logs. Compiled logs are a
pipeline intermediate — their content lives on in the compiled notes and in
git history. Set CLAUDE_MEMORY_PRUNE_DAILY_DAYS=0 to keep them forever.

Silent (empty context, no housekeeping) inside pipeline-spawned sessions; a
disposable worker session gets only the worker sentinel line.

Outputs JSON for Claude Code hooks:
  {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "..."}}

Deliberately stdlib-only and import-light (it does not import utils.py), so a
broken helper module can never fail a session start.

Usage: python3 session-start.py   (reads the hook payload JSON on stdin, if any)
"""

import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path

VAULT = Path(__file__).resolve().parent.parent
DAILY_DIR = VAULT / "daily"
ACTIVE_DIR = VAULT / "work" / "active"
WORKING_DIR = VAULT / "work" / "working"
STRUCTURE_MAP = VAULT / "brain" / "reference" / "structure-map.md"
MEMORY_FILE = VAULT / "MEMORY.md"


def _load_config() -> None:
    """Same KEY=VALUE config file utils.py reads (real env wins). Never raises."""
    try:
        path = Path(
            os.environ.get("CLAUDE_MEMORY_CONFIG")
            or Path.home() / ".config" / "claude-memory" / "env"
        ).expanduser()
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                os.environ.setdefault(key, value)
    except Exception:  # noqa: BLE001 — config is optional
        pass


_load_config()


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


MAX_DAILY_CHARS = 2000
MAX_PROJECT_CHARS = 500
MAX_MAP_CHARS = 2500
MAX_WORKING_CHARS = 1200
MEMORY_HEAD_CHARS = 4000
RECENT_DAYS = _env_int("CLAUDE_MEMORY_RECENT_DAYS", 3)
BACKUP_KEEP_DAYS = _env_int("CLAUDE_MEMORY_BACKUP_KEEP_DAYS", 30)
PRUNE_DAILY_DAYS = _env_int("CLAUDE_MEMORY_PRUNE_DAILY_DAYS", 60)
# Claude Code replaces hook context over 10,000 chars with a file path and a
# 2KB preview. Stay under it with room for the "# Claude Memory Context" header.
CONTEXT_BUDGET = _env_int("CLAUDE_MEMORY_CONTEXT_BUDGET", 9500)
# Shrunk first-to-last when over budget. Alerts and the resume nudge are cut
# only if they alone exceed the budget, and then last (see _fit_budget).
TRIM_ORDER = (
    "## Active Projects",
    "## Recent Session Logs",
    "## Structure Map",
    "## Memory Index",
    "## Working Notes",
)
TRIM_MARKER = "\n...[trimmed to fit the session-start budget]"
# Same names as utils.PIPELINE_ENV_VAR / WORKER_ENV_VAR / WORKER_SENTINEL;
# spelled out so this hook never fails a session start on a utils import.
# tests/test_worker_guard.py asserts they stay equal.
PIPELINE_ENV_VAR = "CLAUDE_MEMORY_PIPELINE"
WORKER_ENV_VAR = "CLAUDE_MEMORY_WORKER"
WORKER_SENTINEL = "[claude-memory-worker]"


def read_hook_payload() -> dict:
    """Read the SessionStart hook JSON payload from stdin (carries cwd).

    Never blocks: a TTY (manual run) short-circuits, and a piped fd is polled
    with a short timeout. Returns {} on any failure.
    """
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        import select

        ready, _, _ = select.select([sys.stdin], [], [], 0.5)
        if not ready:
            return {}
        raw = sys.stdin.read()
        obj = json.loads(raw) if raw and raw.strip() else None
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _strip_frontmatter(content: str) -> str:
    if content.startswith("---"):
        sections = content.split("---", 2)
        if len(sections) >= 3:
            return sections[2]
    return content


def get_structure_map() -> str:
    """Always-injected map of where things live (vault, repos, services).

    Un-gated by relevance on purpose — the point is that no session re-derives
    structure. compile.py grows its '## Learned (auto)' section over time.
    """
    if not STRUCTURE_MAP.exists():
        return ""
    content = _strip_frontmatter(STRUCTURE_MAP.read_text(encoding="utf-8")).strip()
    if len(content) > MAX_MAP_CHARS:
        content = content[:MAX_MAP_CHARS] + "\n...[truncated]"
    return content


def project_slug(name: str) -> str:
    """Normalize a folder/project name exactly as flush.py's _project_slug does."""
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")[:60]


def get_working_notes(cwd: str) -> str:
    """Rolling per-project scratchpad for the project this session opened in.

    Written by flush.py (work/working/<slug>.md, newest last). Keyed by the
    cwd basename normalized the same way flush.py slugifies project names.
    """
    if not cwd:
        return ""
    slug = project_slug(Path(cwd).name)
    if not slug:
        return ""
    path = WORKING_DIR / f"{slug}.md"
    if not path.exists():
        return ""
    content = _strip_frontmatter(path.read_text(encoding="utf-8")).strip()
    if len(content) > MAX_WORKING_CHARS:
        # Newest entries are at the bottom — keep the tail.
        content = "...[older entries trimmed]\n" + content[-MAX_WORKING_CHARS:]
    return content


def get_recent_daily_logs(days: int = RECENT_DAYS) -> str:
    """Return content from the last N daily logs (newest kept when trimmed)."""
    today = datetime.date.today()
    parts = []

    for i in range(days):
        date = today - datetime.timedelta(days=i)
        log_file = DAILY_DIR / f"{date.isoformat()}.md"
        if log_file.exists():
            content = _strip_frontmatter(log_file.read_text(encoding="utf-8"))
            parts.append(f"**{date.isoformat()}:**\n{content.strip()}")

    if not parts:
        return ""

    combined = "\n\n".join(parts)
    if len(combined) > MAX_DAILY_CHARS:
        combined = combined[-MAX_DAILY_CHARS:]
        combined = "...[trimmed]\n\n" + combined

    return combined


def get_active_projects() -> str:
    """Return the head of each active project note."""
    if not ACTIVE_DIR.exists():
        return ""

    parts = []
    for project_file in sorted(ACTIVE_DIR.glob("*.md")):
        content = _strip_frontmatter(project_file.read_text(encoding="utf-8"))
        summary = content.strip()[:MAX_PROJECT_CHARS]
        parts.append(f"**{project_file.stem}:**\n{summary}")

    return "\n\n".join(parts)


def get_urgent_items() -> str:
    """Extract list items tagged 'urgent' from MEMORY.md."""
    if not MEMORY_FILE.exists():
        return ""

    content = MEMORY_FILE.read_text(encoding="utf-8")
    urgent_lines = [
        line.strip()
        for line in content.splitlines()
        if "urgent" in line.lower() and line.strip().startswith("-")
    ]

    return "\n".join(urgent_lines)


def get_git_status() -> str:
    """Return a brief git status of the memory vault."""
    try:
        result = subprocess.run(
            ["git", "-C", str(VAULT), "status", "--short"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            lines = result.stdout.strip().splitlines()
            return f"{len(lines)} uncommitted change(s) in memory vault"
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    return ""


def get_memory_index_preview(max_chars: int = MEMORY_HEAD_CHARS) -> str:
    """Return the head of MEMORY.md, capped at max_chars to prevent context bloat."""
    if not MEMORY_FILE.exists():
        return ""
    content = MEMORY_FILE.read_text(encoding="utf-8")
    content = re.sub(r"<!--.*?-->", "", content, flags=re.DOTALL)
    content = content.strip()
    if len(content) > max_chars:
        content = content[:max_chars] + "\n...[truncated]"
    return content


def full_memory_loads_via_import(cwd: str) -> bool:
    """True when this session already receives the FULL MEMORY.md through a
    CLAUDE.md @import somewhere on the cwd's ancestor chain — in which case the
    hook's head injection would be a pure duplicate.

    Matches a real `@.../<vault-folder>/MEMORY.md` import line; the backtick
    lookbehind excludes prose mentions like "`@~/claude-memory/MEMORY.md`",
    which Claude Code does not process as imports.

    Deliberately conservative: walks the cwd AS GIVEN (no symlink resolution),
    because Claude Code's own CLAUDE.md discovery walks the literal path. A
    false negative just re-injects the head (harmless duplicate); a false
    positive would silently drop memory context, so we only skip on a
    positively-identified import line.
    """
    if not cwd:
        return False
    import_re = re.compile(
        r"(?<![`\w])@[^\s`]*" + re.escape(VAULT.name) + r"/MEMORY\.md"
    )
    try:
        cur = Path(cwd)
        if not cur.is_absolute():
            return False
    except (OSError, ValueError):
        return False
    for d in [cur, *cur.parents]:
        for candidate in (d / "CLAUDE.md", d / ".claude" / "CLAUDE.md"):
            try:
                if candidate.is_file() and import_re.search(
                    candidate.read_text(encoding="utf-8", errors="ignore")
                ):
                    return True
            except OSError:
                continue
    return False


def rotate_session_backups(max_age_days: int = BACKUP_KEEP_DAYS) -> None:
    """Delete sessions/backup-*.jsonl files older than max_age_days (0 = keep)."""
    if max_age_days <= 0:
        return
    sessions_dir = VAULT / "sessions"
    if not sessions_dir.exists():
        return
    cutoff = datetime.datetime.now().timestamp() - max_age_days * 86400
    for backup in sessions_dir.glob("backup-*.jsonl"):
        try:
            if backup.stat().st_mtime < cutoff:
                backup.unlink()
        except OSError:
            pass


def _committed_unchanged(paths_under: str) -> set[str] | None:
    """Vault-relative paths under `paths_under` that HEAD has and that have no
    staged or unstaged change against it. None when the vault isn't a git repo
    (or git fails), which the caller treats as "delete nothing"."""
    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(VAULT), *args], capture_output=True,
                              text=True, timeout=5)
    try:
        top = git("rev-parse", "--show-toplevel")
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != VAULT.resolve():
            return None
        tree = git("ls-tree", "-r", "--name-only", "-z", "HEAD", "--", paths_under)
        changed = git("diff", "--name-only", "-z", "HEAD", "--", paths_under)
    except (OSError, subprocess.SubprocessError):
        return None
    if tree.returncode != 0 or changed.returncode != 0:
        return None
    return set(filter(None, tree.stdout.split("\0"))) - set(filter(None, changed.stdout.split("\0")))


def prune_compiled_daily_logs(max_age_days: int = PRUNE_DAILY_DAYS) -> None:
    """Delete daily/*.md files older than max_age_days that compile.py marked done.

    Daily logs are a pipeline intermediate — once compiled, their content lives
    in wiki/brain/patterns/mistakes notes. Only logs whose frontmatter says
    `compiled: true` AND that git has committed with unchanged content are
    deleted, so the text always survives in git history. Outside a git repo, or
    if git fails, nothing is deleted. 0 disables pruning.
    """
    if max_age_days <= 0 or not DAILY_DIR.exists():
        return
    cutoff = datetime.datetime.now().timestamp() - max_age_days * 86400
    candidates = []
    for log in DAILY_DIR.glob("*.md"):
        try:
            if log.stat().st_mtime >= cutoff:
                continue
            head = log.read_text(encoding="utf-8")[:300]
        except OSError:
            continue
        if head.startswith("---") and "\ncompiled: true\n" in head:
            candidates.append(log)
    if not candidates:
        return
    safe = _committed_unchanged("daily")
    if safe is None:
        return
    for log in candidates:
        if log.relative_to(VAULT).as_posix() in safe:
            try:
                log.unlink()
            except OSError:
                pass


def get_alerts() -> str:
    """Surface any ALERT-*.md files at the vault root.

    Written by the checkers (check-capture-gap.py, check-vault-drift.py) and by
    compile.py on failure; injecting them here is what makes a silent pipeline
    failure visible the next time a session opens.
    """
    parts = []
    for alert in sorted(VAULT.glob("ALERT-*.md")):
        try:
            content = alert.read_text(encoding="utf-8")
        except OSError:
            continue
        content = _strip_frontmatter(content)
        if alert.name == "ALERT-vault-drift.md":
            parts.append(_collapse_drift(content))
            continue
        parts.append(content.strip())
    return "\n\n".join(parts)


def _collapse_drift(content: str) -> str:
    """The drift ALERT as one line: a count per group, and where the rest is.

    Drift is housekeeping, not an incident. Injected in full it can run to a
    screen of bullets at the top of every session and crowd out what is
    actually urgent; the file still holds every item for when you ask.
    """
    groups: list[list] = []
    for line in content.splitlines():
        m = re.match(r"^\*\*(.+?):\*\*\s*$", line.strip())
        if m:
            groups.append([m.group(1).strip(), 0])
        elif line.startswith("- "):
            if not groups:
                groups.append(["Other", 0])
            groups[-1][1] += 1
    total = sum(n for _, n in groups)
    detail = ", ".join(f"{name} {n}" for name, n in groups if n)
    return (f"Vault drift: {total} issue{'s' if total != 1 else ''}"
            f"{f' ({detail})' if detail else ''} — ALERT-vault-drift.md; fix only if asked")


def get_pickup_nudge() -> str:
    """One line when saved pickups exist, nothing otherwise.

    Deliberately a count and not the content: the pickups themselves can run to
    paragraphs per project, and this is injected into EVERY session. `/pickup`
    (or "where did we leave off") loads the full view on demand.
    """
    script = VAULT / "scripts" / "pickup.py"
    if not script.exists():
        return ""
    try:
        result = subprocess.run(
            [sys.executable, str(script), "--count"],
            capture_output=True,
            text=True,
            # Well under the hook's own budget on purpose: if this stalls, the
            # hook must still return, or Claude Code drops the ENTIRE memory
            # injection over a one-line nudge.
            timeout=3,
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def build_context(cwd: str = "", payload: dict | None = None) -> str:
    """Assemble the full context string: alerts first, then the rest."""
    sections = []

    alerts = get_alerts()
    if alerts:
        sections.append(f"## ⚠ PIPELINE ALERTS — surface these to the user\n{alerts}")

    pickup = get_pickup_nudge()
    if pickup:
        sections.append(f"## ⏩ Resume\n{pickup}")

    memory_imported = full_memory_loads_via_import(cwd)
    if memory_imported:
        sections.append(
            "## Memory Index\n(full MEMORY.md already loaded via CLAUDE.md @import — head injection skipped)"
        )
    else:
        memory_index = get_memory_index_preview()
        if memory_index:
            sections.append(f"## Memory Index\n{memory_index}")

    structure_map = get_structure_map()
    if structure_map:
        sections.append(f"## Structure Map (where things live)\n{structure_map}")

    working = get_working_notes(cwd)
    if working:
        sections.append(
            f"## Working Notes — this project (newest last)\n{working}"
        )

    recent_logs = get_recent_daily_logs()
    if recent_logs:
        sections.append(f"## Recent Session Logs (last {RECENT_DAYS} days)\n{recent_logs}")

    # MEMORY.md's Active Projects section is one curated line per project, and
    # an @import already loaded it; the raw note heads would only duplicate it.
    active_projects = "" if memory_imported else get_active_projects()
    if active_projects:
        sections.append(f"## Active Projects\n{active_projects}")

    urgent = get_urgent_items()
    if urgent:
        sections.append(f"## Urgent Items\n{urgent}")

    git_status = get_git_status()
    if git_status:
        sections.append(f"## Vault Status\n{git_status}")

    if not sections:
        return "Memory vault is empty. No prior session context available."

    return _fit_budget(sections)


def _fit_budget(sections: list[str], budget: int | None = None) -> str:
    """Join sections, shrinking the least load-bearing ones until the whole fits
    the budget. Over Claude Code's inline limit the entire output is swapped for
    a short preview, so everything after the first ~2 KB would be silently
    dropped from every session.

    Pass 1 shrinks the TRIM_ORDER sections, first to last; a section is only
    replaced by an "omitted" line when that line is shorter than the section.
    Pass 2 runs only if the remaining sections (alerts, resume, urgent items,
    vault status) still don't fit: it truncates from the lowest priority (the
    end of the list) upward, alerts last, each with a marker. A final byte cap
    guarantees the result never exceeds the budget.
    """
    budget = CONTEXT_BUDGET if budget is None else budget
    sep = "\n\n---\n\n"
    marker_bytes = len(TRIM_MARKER.encode("utf-8"))
    parts = list(sections)

    def nbytes(s: str) -> int:
        # Bytes, not chars: the context is dense with —, · and ⚠, and whether
        # the host limit counts bytes or code points is unverified. Bytes are
        # the safe side.
        return len(s.encode("utf-8"))

    def size() -> int:
        return nbytes(sep.join(p for p in parts if p is not None))

    def cut(s: str, max_bytes: int) -> str:
        return s.encode("utf-8")[:max(0, max_bytes)].decode("utf-8", "ignore")

    # Pass 1: the trimmable sections, least load-bearing first.
    for prefix in TRIM_ORDER:
        over = size() - budget
        if over <= 0:
            break
        for i, s in enumerate(parts):
            if s is None or not s.startswith(prefix):
                continue
            keep = nbytes(s) - over - marker_bytes
            if keep >= 200:
                parts[i] = cut(s, keep) + TRIM_MARKER
            else:
                omitted = f"{prefix} — omitted to fit the session-start budget"
                if nbytes(omitted) < nbytes(s):
                    parts[i] = omitted
            break

    # Pass 2: the never-trimmed sections alone are over budget. Truncate from
    # the end (lowest priority) so the alerts at the top survive longest.
    for i in reversed(range(len(parts))):
        over = size() - budget
        if over <= 0:
            break
        s = parts[i]
        if s is None:
            continue
        keep = nbytes(s) - over - marker_bytes
        parts[i] = cut(s, keep) + TRIM_MARKER if keep >= 80 else None

    out = sep.join(p for p in parts if p is not None)
    if nbytes(out) > budget:  # only reachable with a budget of a few bytes
        out = cut(out, budget - marker_bytes) + TRIM_MARKER
        out = cut(out, budget)
    return out


def _emit(context: str) -> None:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "SessionStart", "additionalContext": context}}))


def main():
    # A session spawned by the pipeline itself (flush, compile, curate, lint)
    # is not yours: injecting the vault into it costs tokens and teaches it
    # nothing. Empty context, and none of the housekeeping below either.
    if os.environ.get(PIPELINE_ENV_VAR):
        _emit("")
        return
    # A disposable worker (your orchestrator sets CLAUDE_MEMORY_WORKER) reads
    # untrusted text, so it gets no vault context, and the one line below is
    # the sentinel that marks its transcript at rest: the sweep and the gap
    # check skip it (utils.has_worker_sentinel).
    worker = os.environ.get(WORKER_ENV_VAR)
    if worker:
        profile = "".join(c for c in worker if c.isalnum() or c in "-_")[:32] or "?"
        _emit(f"{WORKER_SENTINEL} profile={profile}: disposable worker; "
              "no vault context is injected into this session.")
        return
    rotate_session_backups()
    prune_compiled_daily_logs()
    try:
        payload = read_hook_payload()
        context = build_context(payload.get("cwd", ""), payload)

        # The additionalContext MUST be nested under hookSpecificOutput with
        # hookEventName "SessionStart" — a bare top-level {"additionalContext":
        # ...} is parsed and silently ignored, so nothing reaches the model.
        _emit(f"# Claude Memory Context\n\n{context}")

    except Exception as e:
        # On any failure, say so rather than breaking the session start.
        _emit(f"(Memory vault context unavailable: {e})")
        sys.exit(0)  # Never block a session start


if __name__ == "__main__":
    main()
