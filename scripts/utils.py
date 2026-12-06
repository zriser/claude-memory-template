#!/usr/bin/env python3
"""
utils.py — Shared utilities for claude-memory scripts.

Auth tier summary:
  Tier 1: claude_agent_sdk  — uses Claude Code's own login (subscription)
  Tier 2: anthropic SDK     — requires ANTHROPIC_API_KEY (pay-per-token, opt-in only)
  Tier 3: claude -p         — shells out to the Claude Code CLI (any Claude subscription)

Each script tries Tier 1 first, then falls through automatically. This module
provides the Tier 3 implementation, the vault/transcript layout, the pipeline
and worker guards, and the incremental-capture offset store.

Nothing here is hardcoded to one machine. The vault is the parent of this
script's folder; everything else comes from environment variables, which can
also be set in a config file (see load_config below and the README's
"Configuration" section).
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


# ── Configuration file ───────────────────────────────────────────────────────
#
# Hooks inherit the shell's environment, but systemd --user timers do not. To
# keep both seeing the same settings, KEY=VALUE lines in this file are loaded
# into os.environ at import time. A variable that is already set in the real
# environment always wins. The systemd units read the same file through
# EnvironmentFile=, so either path gives the same answer.
CONFIG_FILE = Path(
    os.environ.get("CLAUDE_MEMORY_CONFIG")
    or Path.home() / ".config" / "claude-memory" / "env"
).expanduser()


def load_config(path: Path | None = None) -> dict:
    """Load KEY=VALUE lines into os.environ (setdefault). Returns what was read.

    Blank lines and `#` comments are ignored; an optional `export ` prefix and
    matching surrounding quotes are stripped. A missing or unreadable file is
    not an error: every setting has a default.
    """
    f = Path(path) if path else CONFIG_FILE
    read: dict = {}
    try:
        text = f.read_text(encoding="utf-8")
    except OSError:
        return read
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        read[key] = value
        os.environ.setdefault(key, value)
    return read


load_config()


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name, "").strip()
    return Path(value).expanduser() if value else default


# ── Vault layout & transcript surfaces ────────────────────────────────────────

# The vault is always the parent of scripts/. Deliberately not an env var: a
# stray variable pointing at another vault would make every script write there.
VAULT = Path(__file__).resolve().parent.parent
DAILY_DIR = VAULT / "daily"

# Machine-local state (capture offsets, process locks). Not knowledge, so it
# lives outside the repo.
STATE_DIR = _env_path(
    "CLAUDE_MEMORY_STATE_DIR", Path.home() / ".local" / "state" / "claude-memory"
)


def lock_path(name: str) -> Path:
    """Path of a process lock file (flush, compile, sweep, curate)."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return STATE_DIR / f"{name}.lock"


def _split_paths(value: str) -> list[Path]:
    return [Path(p).expanduser() for p in value.split(os.pathsep) if p.strip()]


# Transcript roots for every capture surface. Shared by the sweep, the gap
# check and capture-latest.sh (`utils.py --roots`) so they can never disagree
# about what exists. Add more with CLAUDE_MEMORY_EXTRA_TRANSCRIPT_ROOTS (a
# ':'-separated list) — e.g. the Windows-side Claude Code projects folder when
# you run both WSL and Windows Claude Code: /mnt/c/Users/<you>/.claude/projects
TRANSCRIPT_ROOTS = [Path.home() / ".claude" / "projects"] + _split_paths(
    os.environ.get("CLAUDE_MEMORY_EXTRA_TRANSCRIPT_ROOTS", "")
)

# Optional: Claude Desktop's agent-mode ("Cowork") session folder, which nests
# one `<session>/audit.jsonl` transcript per session arbitrarily deep. OFF unless
# CLAUDE_MEMORY_COWORK_ROOT points at the `local-agent-mode-sessions` folder.
_COWORK = os.environ.get("CLAUDE_MEMORY_COWORK_ROOT", "").strip()
COWORK_ROOT: Path | None = Path(_COWORK).expanduser() if _COWORK else None
# The marker Claude Desktop leaves behind in a data dir it moved away from.
COWORK_MOVED_MARKER = ".user-data-left"

# Headless service runners that keep a private cwd (e.g. ~/.local/state/<svc>/cwd)
# produce one transcript per `claude -p` call. Those are not your sessions and
# must never be flushed into context-injected daily/. Matched by the shape of
# the Claude Code project-folder name, so the next such runner is excluded too.
# Override the pattern with CLAUDE_MEMORY_EXCLUDE_PROJECT_RE; set it to an
# empty string to exclude nothing.
_SERVICE_PROJECT_RE_SRC = os.environ.get(
    "CLAUDE_MEMORY_EXCLUDE_PROJECT_RE", r"--local-state-[\w.-]+-cwd$"
)
_SERVICE_PROJECT_RE = re.compile(_SERVICE_PROJECT_RE_SRC) if _SERVICE_PROJECT_RE_SRC else None


def is_service_transcript(path) -> bool:
    """True if this transcript belongs to an excluded headless service cwd."""
    if _SERVICE_PROJECT_RE is None:
        return False
    return bool(_SERVICE_PROJECT_RE.search(Path(path).parent.name))


def cowork_root_problem(root: Path | None = None) -> str | None:
    """Why the configured Cowork transcript root can't be trusted, or None.

    Returns None when the root is not configured at all (the feature is off).
    Three ways a configured root goes silently blind: the folder is gone,
    Claude Desktop left a `.user-data-left*` marker beside it (its data moved),
    or it exists but holds no session transcript at all. Any of them means a
    sweep that "found nothing" proved nothing.
    """
    root = COWORK_ROOT if root is None else Path(root)
    if root is None:
        return None
    for d in (root, root.parent):
        try:
            moved = next(d.glob(COWORK_MOVED_MARKER + "*"), None)
        except OSError:
            moved = None
        if moved is not None:
            return f"Claude Desktop marked its data as moved away: {moved}"
    if not root.is_dir():
        return f"Cowork session folder is missing: {root}"
    try:
        found = next(root.rglob("audit.jsonl"), None)
    except OSError as e:
        return f"Cowork session folder is unreadable: {root} ({e})"
    if found is None:
        return f"Cowork session folder holds no audit.jsonl transcripts: {root}"
    return None


def iter_transcripts():
    """Yield every session transcript across all configured surfaces.

    Claude Code projects keep transcripts at fixed depth (projects/<proj>/*.jsonl),
    which naturally excludes subagent transcripts (deeper). A Cowork root, when
    configured, nests per-session dirs arbitrarily deep, and each session dir
    holds BOTH the canonical record (audit.jsonl) AND the local agent's internal
    Claude Code sessions under a nested .claude/ tree covering the same work.
    Only the former is yielded, or every such session would be captured twice.

    Excluded headless service runs (is_service_transcript) are never yielded.
    """
    for root in TRANSCRIPT_ROOTS:
        if root.exists():
            for p in root.glob("*/*.jsonl"):
                if not is_service_transcript(p):
                    yield p
    if COWORK_ROOT is not None and COWORK_ROOT.exists():
        for p in COWORK_ROOT.rglob("*.jsonl"):
            if "subagents" in p.parts or ".claude" in p.parts:
                continue
            yield p


# ── Pipeline session identification ──────────────────────────────────────────
#
# flush.py and compile.py spawn their own Claude sessions (Agent SDK / claude -p)
# with cwd=VAULT, so those transcripts land in ~/.claude/projects/ looking like
# ordinary sessions. They must never be re-flushed (recursion / noise). Two
# guards, both belt-and-suspenders:
#   1. PIPELINE_ENV_VAR — set by flush/compile before spawning children, so a
#      hook that fires inside a pipeline-spawned session sees it and exits.
#   2. PIPELINE_SENTINEL — embedded at the start of every pipeline prompt, so
#      the transcript itself is identifiable at rest (sweep / gap-check).
#
# The sentinel is checked ONLY against the transcript's FIRST USER MESSAGE —
# a raw substring scan would false-positive on any real session that merely
# Reads these scripts (the prompt text lands in its tool results).

PIPELINE_ENV_VAR = "CLAUDE_MEMORY_PIPELINE"
PIPELINE_SENTINEL = "[claude-memory-pipeline]"

# Pipeline transcripts written by older versions of this template start with these.
_LEGACY_PIPELINE_PREFIXES = (
    "You are a knowledge extractor for a personal memory system",
    "You are compiling a personal knowledge base",
)


def first_user_message(path, max_lines: int = 200) -> str:
    """Return the text of the transcript's first user message ('' if none)."""
    try:
        with open(path, encoding="utf-8") as f:
            for i, line in enumerate(f):
                if i >= max_lines:
                    break
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if entry.get("type") != "user":
                    continue
                msg = entry.get("message") or {}
                content = msg.get("content", "")
                if isinstance(content, list):
                    content = " ".join(
                        b.get("text", "")
                        for b in content
                        if isinstance(b, dict) and b.get("type") == "text"
                    )
                return content if isinstance(content, str) else ""
    except OSError:
        pass
    return ""


def is_pipeline_transcript(path) -> bool:
    """True if this transcript is a flush/compile-spawned pipeline session."""
    head = first_user_message(path)
    if not head:
        return False
    if PIPELINE_SENTINEL in head[:500]:
        return True
    return head.lstrip().startswith(_LEGACY_PIPELINE_PREFIXES)


# ── Disposable worker sessions ───────────────────────────────────────────────
#
# If you run an orchestrator that starts throwaway agent sessions which read
# untrusted text (web pages, mail, another agent's output), their transcripts
# must never be extracted into daily/, which every session re-reads. Three
# guards, each enough on its own:
#   1. WORKER_ENV_VAR — your orchestrator sets it in the worker's environment;
#      session-start and flush exit on it (hooks inherit the agent's env).
#   2. WORKER_SENTINEL — session-start emits it as the worker's whole
#      SessionStart context, which Claude Code records in the transcript as a
#      hook attachment, so the transcript identifies itself at rest.
#   3. An optional registry (CLAUDE_MEMORY_WORKER_REGISTRY): a JSON file your
#      orchestrator writes, listing worker session IDs either as
#      {"sessions": {"<id>": ...}} or {"workers": {"<name>": {"session_id": "<id>"}}}.
# A missing or corrupt registry reads as "no workers" (fail open for normal
# sessions); guards 1–2 don't depend on it (fail closed for workers).
# Nothing here does anything unless you set the env var or the registry.
WORKER_ENV_VAR = "CLAUDE_MEMORY_WORKER"
WORKER_SENTINEL = "[claude-memory-worker]"
_REG = os.environ.get("CLAUDE_MEMORY_WORKER_REGISTRY", "").strip()
WORKER_REGISTRY: Path | None = Path(_REG).expanduser() if _REG else None
_worker_ids_cache: dict = {}


def worker_session_ids(registry: Path | None = None) -> set[str]:
    """Session IDs your orchestrator recorded for its workers; empty on any error."""
    reg = WORKER_REGISTRY if registry is None else Path(registry)
    if reg is None:
        return set()
    try:
        mtime = reg.stat().st_mtime
        hit = _worker_ids_cache.get(str(reg))
        if hit and hit[0] == mtime:
            return hit[1]
        data = json.loads(reg.read_text(encoding="utf-8"))
        ids = {str(k) for k in (data.get("sessions") or {})}
        ids |= {str(w["session_id"]) for w in (data.get("workers") or {}).values()
                if isinstance(w, dict) and w.get("session_id")}
        _worker_ids_cache[str(reg)] = (mtime, ids)
        return ids
    except Exception:  # noqa: BLE001 — a bad registry must never block normal capture
        return set()


def has_worker_sentinel(path, max_lines: int = 60) -> bool:
    """True if the transcript's SessionStart hook output carries WORKER_SENTINEL.

    Matches only the recorded hook result (an `attachment` record whose
    attachment.hookEvent is SessionStart), never a raw substring: a normal
    session that reads this file or session-start.py must not look like a worker."""
    try:
        with open(path, encoding="utf-8") as f:
            for i, line in enumerate(f):
                if i >= max_lines:
                    break
                if WORKER_SENTINEL not in line:
                    continue
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                att = entry.get("attachment") if entry.get("type") == "attachment" else None
                if not isinstance(att, dict) or att.get("hookEvent") != "SessionStart":
                    continue
                out = f"{att.get('stdout') or ''}{att.get('content') or ''}"
                if WORKER_SENTINEL in out:
                    return True
    except OSError:
        pass
    return False


def is_worker_transcript(path, registry: Path | None = None) -> bool:
    """True if this transcript belongs to a disposable worker (registry ID or sentinel)."""
    p = Path(path)
    stem = p.parent.name if p.name == "audit.jsonl" else p.stem
    return stem in worker_session_ids(registry) or has_worker_sentinel(p)


def transcript_marker_name(path) -> str:
    """Identifier written to / matched against the daily-log source marker.

    Usually the filename (session UUIDs are unique), but every Cowork session
    names its transcript `audit.jsonl` — a bare-filename marker would mark ALL
    of them captured after the first one. Disambiguate with the parent dir.
    """
    p = Path(path)
    if p.name == "audit.jsonl":
        return f"{p.parent.name}/audit.jsonl"
    return p.name


def has_conversation(path, max_lines: int = 400, start_byte: int = 0) -> bool:
    """True if the transcript contains at least one real user/assistant turn.

    A session that was opened but never used still writes a metadata-only
    transcript (mode, attachments, file-history snapshots) that can exceed the
    size threshold. Byte size alone is not evidence of a conversation.
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            if start_byte:
                # Only the part after a previous flush (incremental capture).
                # Seek lands mid-line unless it is exactly on a boundary; the
                # partial first line fails json.loads and is skipped below.
                f.seek(start_byte)
            for i, line in enumerate(f):
                if i >= max_lines:
                    break
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if entry.get("type") not in ("user", "assistant"):
                    continue
                msg = entry.get("message") or {}
                content = msg.get("content", "")
                if isinstance(content, str) and content.strip():
                    return True
                if isinstance(content, list) and any(
                    isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip()
                    for b in content
                ):
                    return True
    except OSError:
        pass
    return False


def transcript_already_captured(transcript_name: str) -> bool:
    """True if any daily log records this transcript as a flushed source.

    Matches the exact `**source:** <name>` marker write_daily_log emits, where
    <name> is transcript_marker_name(). Scans ALL daily logs (not just today's)
    so a transcript flushed into an earlier date's log — or backfilled via
    --date — is never re-processed.
    """
    marker = f"**source:** {transcript_name}"
    if not DAILY_DIR.exists():
        return False
    for f in DAILY_DIR.glob("*.md"):
        try:
            if marker in f.read_text(encoding="utf-8"):
                return True
        except OSError:
            continue
    return False


# ── Incremental capture ──────────────────────────────────────────────────────
# The `**source:**` marker alone means "captured", so a long-lived session that
# is flushed at its first idle gap would never have the rest of it captured.
# Each flush therefore also records how far into the transcript it read, and a
# later flush reads only what came after. Machine-local state, not knowledge,
# so it lives in STATE_DIR, outside the repo.
CAPTURE_OFFSETS_FILE = STATE_DIR / "capture-offsets.json"


def _read_capture_offsets(path: Path | None = None) -> dict:
    f = path or CAPTURE_OFFSETS_FILE
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def captured_offset(transcript_name: str, path: Path | None = None) -> dict | None:
    """How far a previous flush read this transcript: {"lines": n, "bytes": n}.

    None when no flush recorded an offset: either never captured, or captured
    before offsets existed. Callers treat a marker with no offset as fully
    captured, since nothing says where the last read ended.
    """
    rec = _read_capture_offsets(path).get(transcript_name)
    if not isinstance(rec, dict):
        return None
    try:
        out = {"lines": int(rec["lines"]), "bytes": int(rec["bytes"])}
    except (KeyError, TypeError, ValueError):
        return None
    try:
        out["probed"] = int(rec.get("probed", 0))
    except (TypeError, ValueError):
        out["probed"] = 0
    return out


def record_captured_offset(
    transcript_name: str, lines: int, nbytes: int, path: Path | None = None
) -> None:
    """Record that flushes have now read `lines` lines (`nbytes` bytes).

    Atomic replace, so a crash mid-write leaves the old file. Never moves an
    offset backwards. Callers serialise through flush.py's process lock.
    """
    f = path or CAPTURE_OFFSETS_FILE
    data = _read_capture_offsets(f)
    old = data.get(transcript_name)
    if isinstance(old, dict) and int(old.get("lines", 0)) >= lines:
        return
    import datetime as _dt

    data[transcript_name] = {
        "lines": int(lines),
        "bytes": int(nbytes),
        "at": _dt.datetime.now().isoformat(timespec="seconds"),
    }
    _write_capture_offsets(data, f)


def record_capture_probe(transcript_name: str, nbytes: int, path: Path | None = None) -> None:
    """Note that a flush looked up to `nbytes` and found too little to capture.

    The capture offset doesn't move (that text is captured later, with what
    follows); the sweep measures growth from max(bytes, probed) so it doesn't
    re-pick the same small tail every pass. No-op without a capture offset.
    """
    f = path or CAPTURE_OFFSETS_FILE
    data = _read_capture_offsets(f)
    rec = data.get(transcript_name)
    if not isinstance(rec, dict):
        return
    if int(rec.get("probed", 0)) >= nbytes:
        return
    rec["probed"] = int(nbytes)
    _write_capture_offsets(data, f)


def _write_capture_offsets(data: dict, f: Path) -> None:
    """Atomic replace, so a crash mid-write leaves the old file."""
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, f)


# ── Tier 1 detection ──────────────────────────────────────────────────────────

try:
    from claude_agent_sdk import (  # noqa: F401 — imported for availability check
        AssistantMessage,
        ClaudeAgentOptions,
        ResultMessage,
        TextBlock,
        query as sdk_query,
    )

    AGENT_SDK_AVAILABLE = True
except ImportError:
    AGENT_SDK_AVAILABLE = False


# ── CLI resolution ────────────────────────────────────────────────────────────


def resolve_claude_cli() -> str | None:
    """Locate the `claude` CLI, preferring the actively-maintained system
    install over the Agent SDK's pinned bundled binary.

    `shutil.which` only sees $PATH, which is bare under the systemd timers that
    run these scripts (no nvm bin, no ~/.local/bin) — there it returns None and
    callers silently fall back to the bundled CLI (which can be stale) or fail
    outright. When $PATH misses it, probe CLAUDE_MEMORY_CLAUDE_CLI, then the
    usual install locations. Newest nvm node first so a node upgrade doesn't
    strand us on an old CLI.
    """
    explicit = os.environ.get("CLAUDE_MEMORY_CLAUDE_CLI", "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    found = shutil.which("claude")
    if found:
        return found
    candidates = [Path.home() / ".local" / "bin" / "claude"]
    candidates += sorted(
        (Path.home() / ".nvm" / "versions" / "node").glob("*/bin/claude"),
        reverse=True,
    )
    candidates += [Path("/usr/local/bin/claude"), Path("/opt/homebrew/bin/claude")]
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    return None


# ── Tier 2 detection ──────────────────────────────────────────────────────────


def api_key_available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


# ── Tier 3: claude -p subprocess ─────────────────────────────────────────────


def call_claude_pipe(prompt: str, timeout: int = 120) -> str | None:
    """
    Tier 3 fallback: shell out to `claude -p` (Claude Code headless/print mode).

    Works with any Claude subscription. No API key or SDK auth required; uses
    whatever credentials the `claude` CLI is already authenticated with.

    Args:
        prompt:  The prompt text to send to Claude.
        timeout: Seconds to wait before giving up (default 120).

    Returns:
        Response text, or None if the subprocess fails or times out.
    """
    # Resolve the CLI explicitly — under the systemd timers' bare PATH a plain
    # "claude" isn't found and this last-resort tier would fail too.
    cli = resolve_claude_cli() or "claude"
    try:
        # Marked as a pipeline child: it runs the user's SessionStart hook,
        # which must stay silent for it, and flush must never capture it as a
        # real session. ANTHROPIC_API_KEY is stripped here, whatever the
        # caller did, so `claude -p` always bills the subscription.
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        env[PIPELINE_ENV_VAR] = "1"
        result = subprocess.run(
            [cli, "-p", prompt],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            env=env,
        )
        output = result.stdout.strip()
        if result.returncode != 0:
            _warn(
                f"claude -p exited {result.returncode}: {result.stderr.strip()[:200]}"
            )
            return None
        if not output:
            _warn("claude -p returned empty output")
            return None
        return output

    except FileNotFoundError:
        _warn("`claude` not found in PATH — is Claude Code installed?")
        return None
    except subprocess.TimeoutExpired:
        _warn(f"claude -p timed out after {timeout}s")
        return None
    except Exception as e:
        _warn(f"claude -p subprocess error: {e}")
        return None


def _warn(msg: str) -> None:
    print(f"  [Tier 3] {msg}", file=sys.stderr, flush=True)


# ── Convenience: print active tier ───────────────────────────────────────────


def print_auth_status() -> None:
    """Print which auth tiers are available (useful for debugging)."""
    print(
        f"  Tier 1 (Agent SDK):    {'✓ available' if AGENT_SDK_AVAILABLE else '✗ not installed'}"
    )
    print(
        f"  Tier 2 (API key):      {'✓ set (used only with --use-api)' if api_key_available() else '✗ ANTHROPIC_API_KEY not set'}"
    )
    cli = resolve_claude_cli()
    try:
        subprocess.run([cli or "claude", "--version"], capture_output=True, timeout=5)
        cli_ok = True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        cli_ok = False
    print(
        f"  Tier 3 (claude -p):    {'✓ available' if cli_ok else '✗ claude not found'}"
    )


def print_config() -> None:
    """Print the resolved layout and optional features."""
    print(f"  vault:              {VAULT}")
    print(f"  config file:        {CONFIG_FILE} ({'found' if CONFIG_FILE.exists() else 'not present'})")
    print(f"  state dir:          {STATE_DIR}")
    print("  transcript roots:   " + ", ".join(str(r) for r in TRANSCRIPT_ROOTS))
    print(f"  cowork root:        {COWORK_ROOT or 'off'}")
    print(f"  worker registry:    {WORKER_REGISTRY or 'off'}")
    print(f"  excluded projects:  {_SERVICE_PROJECT_RE_SRC or 'none'}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--roots"]:  # capture-latest.sh reads the roots here
        for r in TRANSCRIPT_ROOTS:
            print(r)
        sys.exit(0)
    if sys.argv[1:] == ["--cowork-root"]:
        if COWORK_ROOT is not None:
            print(COWORK_ROOT)
        sys.exit(0)
    print("Claude Memory — configuration:")
    print_config()
    print("Claude Memory — auth tier status:")
    print_auth_status()
