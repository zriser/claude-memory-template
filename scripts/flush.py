#!/usr/bin/env python3
"""
flush.py — Session-end knowledge extractor.

Reads the session transcript, uses the Claude Agent SDK (via Claude Code's
built-in credentials) to extract decisions, patterns, mistakes, and concepts,
then appends them to the daily log.

Must run as a background process — does not block session exit.

WARNING: Do NOT wire this to the Stop hook. Stop fires on every assistant
response, not just at session end, causing O(N) concurrent process accumulation
per session in tmux and other multiplexed environments. Use SessionEnd only.

Tier 0: local Ollama       (free, optional — opt-in via --local; needs OLLAMA_HOST)
Tier 1: claude_agent_sdk   (Claude Code's own login — subscription auth)
Tier 2: anthropic SDK      (PAID — opt-in only via --use-api)
Tier 3: `claude -p`        (subscription auth — fallback if Tier 1 fails)

Cost note: Tier 1 and Tier 3 run on your Claude subscription's Agent SDK /
headless usage allowance, which is metered. Tier 0 is the credit-saver; on
failure it falls through to the existing ladder so output quality never drops
below Claude.

ANTHROPIC_API_KEY is popped from env at startup so it can never leak into
Tier 1 or Tier 3 (the bundled CLI prefers an env key over subscription
credentials). Tier 2 receives the saved key explicitly and only runs when
--use-api is passed.

Usage: python3 flush.py [transcript_path] [--local] [--use-api] [--date YYYY-MM-DD]
       As a SessionEnd hook it reads the hook's JSON payload on stdin
       ({"transcript_path": ...}). CLAUDE_TRANSCRIPT_PATH is honoured as a
       legacy fallback.

Env knobs (Tier 0):
  CLAUDE_MEMORY_LOCAL_MODEL    Ollama model tag (default: gpt-oss:20b)
  CLAUDE_MEMORY_LOCAL_NUM_CTX  context window for the local model (default: 16384)
  CLAUDE_MEMORY_LOCAL_TIMEOUT  seconds before giving up on Ollama (default: 600)
"""

import asyncio
import datetime
import fcntl
import json
import logging
import logging.handlers
import os
import re
import signal
import sys
import traceback
from pathlib import Path

# Shared auth utilities (Tier 3: claude -p fallback)
sys.path.insert(0, str(Path(__file__).parent))
from utils import (  # noqa: E402
    call_claude_pipe,
    resolve_claude_cli,
    is_pipeline_transcript,
    is_worker_transcript,
    transcript_already_captured,
    transcript_marker_name,
    captured_offset,
    record_capture_probe,
    record_captured_offset,
    lock_path,
    VAULT,
    WORKER_ENV_VAR,
    PIPELINE_ENV_VAR,
    PIPELINE_SENTINEL,
    AGENT_SDK_AVAILABLE as _SDK_AVAIL,
)

# Local-embeddings dedup (best-effort; module is optional)
try:
    from embed import find_similar as _embed_find_similar  # noqa: E402
except Exception:  # noqa: BLE001 — never let a dedup import break flush
    _embed_find_similar = None

DEDUP_THRESHOLD = 0.80

# Local extraction (Tier 0) — opt-in via --local. Imports are best-effort so
# flush.py still works on machines without Ollama wiring.
try:
    from ollama_client import generate as _ollama_generate, OllamaError  # noqa: E402
    _OLLAMA_AVAILABLE = True
except Exception:  # noqa: BLE001
    _OLLAMA_AVAILABLE = False

LOCAL_MODEL = os.environ.get("CLAUDE_MEMORY_LOCAL_MODEL", "gpt-oss:20b")
LOCAL_NUM_CTX = int(os.environ.get("CLAUDE_MEMORY_LOCAL_NUM_CTX", "16384"))
LOCAL_TIMEOUT = int(os.environ.get("CLAUDE_MEMORY_LOCAL_TIMEOUT", "600"))
LOCAL_MAX_CHARS = 30_000  # leaves headroom for prompt + JSON output at num_ctx=16k

# ── Config ────────────────────────────────────────────────────────────────────

DAILY_DIR = VAULT / "daily"
WORKING_DIR = VAULT / "work" / "working"
ACTIVE_DIR = VAULT / "work" / "active"
WORKING_NOTES_KEEP = 20  # entries retained per project working file
LOG_FILE = VAULT / "sessions" / "flush.log"
COST_LOG_FILE = VAULT / "sessions" / "cost.log"
MAX_TRANSCRIPT_CHARS = 80_000
# Incremental capture: a continuation flush (the part of a session after an
# earlier flush) with less turn text than this is skipped, and its offset is
# left alone so the next flush picks the text up with whatever follows.
MIN_CONTINUATION_CHARS = 500
CONTINUATION_NOTE = (
    "[CONTINUATION: the earlier part of this session was already captured. "
    "Extract only from the turns below.]\n\n"
)
COST_WARN_USD = 0.50
# NOTE: This is a write-gate, not a spend-gate. The API call completes before
# this threshold is checked; only the result write is aborted.
COST_ABORT_USD = 2.00
WALL_CLOCK_LIMIT = 120  # seconds — SIGALRM kills the process if exceeded
WALL_CLOCK_LIMIT_LOCAL = 660  # bumped when --local is set; local inference is slower

EXTRACTION_PROMPT = PIPELINE_SENTINEL + """ internal maintenance session — this \
marker line identifies pipeline-spawned transcripts; ignore it.
You are a knowledge extractor for a personal memory system. Analyze this Claude \
Code session transcript and extract durable knowledge worth preserving.

Extract ONLY items that are:
- Non-obvious decisions with clear rationale
- Patterns or approaches that worked and are reusable
- Mistakes, bugs, or dead-ends worth remembering to avoid
- New concepts or mental models that were established
- Project status changes (completed milestones, blockers, pivots)

SKIP:
- Routine code generation without a lesson
- Basic Q&A that is easily re-discoverable
- Anything highly specific to a one-off task with no generalizable insight
- Error messages that were immediately fixed with no insight

PRIVACY — the output lands in a git-tracked vault. NEVER write these VALUES:
- API keys, tokens, passwords — refer to them by location ("token in
  ~/.secrets/foo.env"), never by value
- Compensation figures (salaries, equity grants, rates tied to a named person)
- Personal contact details (personal email addresses, phone numbers, home addresses)
- Government identifiers (national ID / social security numbers), date of birth,
  or other sensitive personal attributes tied to a named person
When such a value is load-bearing to the insight, refer to its system of record
instead (e.g. "salary per the signed offer letter — the payroll system is the
system of record"). The process step is the knowledge; the figure is not.

NOT sensitive — record these normally, do not redact or flag them: cloud-drive
file/folder IDs (an ID grants no access), internal hostnames and LAN IPs,
container/VM numbers, port numbers, repo paths, and record IDs in business tools.

Do NOT editorialize about security. If a session handled a credential, capture
the process insight ("the token moved to ~/.secrets/"), not a warning to rotate
it. A credential that stayed in a private repo or a local file is not an
incident and must not be written up as one.

Output a JSON object with this exact structure (no markdown fences):
{
  "decisions": [
    {"title": "...", "summary": "...", "rationale": "...", "tags": [...]}
  ],
  "patterns": [
    {"title": "...", "summary": "...", "when_to_use": "...", "tags": [...]}
  ],
  "mistakes": [
    {"title": "...", "summary": "...", "root_cause": "...", "fix": "...", "tags": [...]}
  ],
  "concepts": [
    {"title": "...", "summary": "...", "tags": [...]}
  ],
  "project_updates": [
    {"project": "...", "update": "...", "tags": [...]}
  ],
  "working_notes": [
    {"project": "...", "note": "..."}
  ]
}

For project_updates: capture any meaningful progress, blockers, or pivots on a named project.
Examples: "made progress on X", "deployed Y", "blocked on Z", "paused after finishing X".
The "project" field should match a project name (e.g. "claude-memory", "recipe-app", "home-server").
These are the signal compile.py uses to keep work/active/ files current.

For working_notes: at most ONE per project actually worked on in this session — a
single terse line addressed to the NEXT session in that project: where work left
off, the immediate next step, or a gotcha to hit before anything else. Example:
"review done, teammate notified about the broken build — don't start deploy
planning until their fix lands". Unlike the categories above this is a scratchpad line, not durable
knowledge — ephemeral and task-specific is fine. Same privacy rules apply. Skip
projects that were only mentioned in passing.

Return an empty array for any category with nothing worth capturing.
Keep each item concise — 2-4 sentences max per field.

TRANSCRIPT:
"""


def _extraction_prompt() -> str:
    """EXTRACTION_PROMPT plus the list of project names that actually exist.

    Without this the extractor invents a name per session, and each new spelling
    becomes a separate work/working file that session-start's cwd match never
    finds. Appended at call time so it tracks work/active/ as projects come and
    go. Any failure returns the bare prompt — never break the flush over this.
    """
    try:
        stems = _active_stems()
        if not stems:
            return EXTRACTION_PROMPT
        return EXTRACTION_PROMPT.replace(
            "TRANSCRIPT:",
            "For the \"project\" field in BOTH project_updates and working_notes, use one of\n"
            "these exact names wherever the work belongs to one of them — do not invent a\n"
            "new spelling or abbreviation for a project already on this list:\n"
            + ", ".join(stems)
            + "\nIf the work genuinely belongs to no project here, use a short descriptive\n"
            "slug of your own.\n\nTRANSCRIPT:",
            1,
        )
    except Exception:  # noqa: BLE001
        return EXTRACTION_PROMPT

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
    handler = logging.handlers.RotatingFileHandler(
        str(LOG_FILE),
        maxBytes=500_000,  # 500 KB per file
        backupCount=2,  # keeps flush.log, flush.log.1, flush.log.2
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)


# ── Wall-clock timeout ────────────────────────────────────────────────────────


def _timeout_handler(signum: int, frame) -> None:
    logging.error("flush.py exceeded its wall-clock limit — aborting")
    sys.exit(1)


# ── Cost logging ──────────────────────────────────────────────────────────────


def write_cost_log(tier: str, cost_usd: float) -> None:
    """Append one cost record to sessions/cost.log."""
    try:
        ts = datetime.datetime.now().isoformat(timespec="seconds")
        COST_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(COST_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{ts} flush.py {tier} ${cost_usd:.4f}\n")
    except Exception:
        pass  # cost log is best-effort


# ── Transcript loading ─────────────────────────────────────────────────────────


def transcript_extent(path: str) -> tuple[int, int]:
    """(complete lines, their byte length) in a transcript right now.

    Only newline-terminated lines count: a line still being written is left
    for the next flush, and the byte length is an exact line boundary, which
    the sweep's seek (utils.has_conversation start_byte) relies on.
    """
    data = Path(path).read_bytes()
    end = data.rfind(b"\n") + 1  # 0 when there is no complete line
    lines = data[:end].count(b"\n")
    tail = data[end:]
    if tail.strip():
        # A file that just doesn't end in a newline (fixtures, hand-made
        # files) still counts its last line; a line mid-write won't parse.
        try:
            json.loads(tail)
            return lines + 1, len(data)
        except ValueError:
            pass
    return lines, end


def _turn_text(line: str) -> str | None:
    """One JSONL line as `[ROLE]: text`, or None if it carries no text turn."""
    try:
        entry = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(entry, dict):
        return None
    # Claude Code format: {type: "user"|"assistant", message: {role, content}}
    # Fallback: flat {role, content}
    msg = entry.get("message") if isinstance(entry.get("message"), dict) else entry
    role = msg.get("role", "")
    content = msg.get("content", "")
    if isinstance(content, list):
        content = " ".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    if role and isinstance(content, str) and content:
        return f"[{role.upper()}]: {content}"
    return None


def continuation_window(
    path: str, start_line: int, end_line: int, max_chars: int = MAX_TRANSCRIPT_CHARS
) -> tuple[int, int]:
    """Cut a continuation so its turn text fits in one extraction.

    Returns (end_line, end_bytes) for the longest run of lines from start_line
    whose turns fit in max_chars (always at least one line). load_transcript
    keeps only the last MAX_TRANSCRIPT_CHARS, so without this a day-long
    continuation (e.g. a manual backfill) would lose its start. The offset is
    recorded at the cut, and the sweep picks up the rest on a later pass.
    """
    data = Path(path).read_bytes()
    pos = 0
    used = 0
    cut_line, cut_bytes = start_line, None
    for i, raw in enumerate(data.split(b"\n")):
        nxt = pos + len(raw) + 1
        if i < start_line:
            pos = nxt
            continue
        if i >= end_line:
            break
        t = _turn_text(raw.decode("utf-8", errors="replace"))
        if t:
            add = len(t) + 2
            if used and used + add > max_chars:
                break
            used += add
        cut_line, cut_bytes = i + 1, nxt
        pos = nxt
    if cut_bytes is None:
        return end_line, len(data[: data.rfind(b"\n") + 1])
    return cut_line, cut_bytes


def load_transcript(path: str, start_line: int = 0, end_line: int | None = None) -> str | None:
    """Load and trim a JSONL transcript file into readable turn text.

    start_line/end_line select a slice of the JSONL lines (incremental capture:
    only what came after the last flush, up to what transcript_extent counted).
    """
    try:
        p = Path(path)
        if not p.exists():
            logging.warning(f"Transcript not found: {path}")
            return None

        lines = p.read_text(encoding="utf-8", errors="replace").split("\n")
        lines = [ln for ln in lines[start_line:end_line] if ln.strip()]
        if not lines:
            logging.warning(f"Transcript is empty: {path}")
            return None

        turns = [t for t in (_turn_text(line) for line in lines) if t]
        text = "\n\n".join(turns)
        if len(text) > MAX_TRANSCRIPT_CHARS:
            text = "...[trimmed]...\n\n" + text[-MAX_TRANSCRIPT_CHARS:]
        return text

    except Exception as e:
        logging.error(f"Failed to load transcript: {e}")
        return None


# ── Extraction — Agent SDK (primary) ──────────────────────────────────────────


async def _extract_with_sdk(transcript: str) -> tuple[str, float]:
    """Run extraction via the Claude Agent SDK (no API key required).

    Returns (raw_text, cost_usd).
    """
    result = ""
    cost_usd = 0.0
    stderr_lines: list[str] = []

    # Prefer the maintained system CLI over the SDK's stale bundled binary.
    # flush usually runs from the SessionEnd hook (interactive PATH, so `which`
    # finds it), but resolve explicitly so a timer/cron-launched flush doesn't
    # silently fall back to the bundled CLI that crashes on long sessions.
    # See mistakes/compile-bundled-cli-stale-crash.md.
    cli_path = resolve_claude_cli()

    async for message in sdk_query(
        prompt=_extraction_prompt() + transcript,
        options=ClaudeAgentOptions(
            cwd=str(VAULT),
            allowed_tools=[],
            max_turns=2,
            permission_mode="acceptEdits",
            stderr=lambda line: stderr_lines.append(line),
            # Run lean — without this the SDK session inherits the user's full
            # config (~9 MCP servers + the SessionEnd→flush.py hook), so flush's
            # own session teardown fires the hook that launches ANOTHER flush.py
            # (recursive). Auth is separate, so subscription auth is unaffected.
            setting_sources=[],
            **({"cli_path": cli_path} if cli_path else {}),
        ),
    ):
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, TextBlock):
                    result += block.text
        elif isinstance(message, ResultMessage):
            cost_usd = message.total_cost_usd or 0.0
            if cost_usd:
                logging.info(f"SDK cost: ${cost_usd:.4f}")

    if stderr_lines:
        logging.warning(f"SDK stderr: {''.join(stderr_lines[:20])}")

    return result.strip(), cost_usd


# ── Extraction — Ollama (Tier 0, opt-in via --local) ──────────────────────────


def _extract_with_ollama(transcript: str) -> str | None:
    """Run extraction on a local Ollama model.

    Strict JSON mode + larger num_ctx. Trims transcript more aggressively than
    the Claude path so the prompt fits in the local model's context window.
    Returns the raw response text (still needs JSON parsing by the caller) or
    None on any failure — Tier 0 is a credit-saver, not load-bearing.
    """
    if not _OLLAMA_AVAILABLE:
        logging.info("Tier 0 skipped: ollama_client not importable")
        return None

    # Local context windows are tighter than Claude's; trim harder.
    if len(transcript) > LOCAL_MAX_CHARS:
        transcript = "...[trimmed]...\n\n" + transcript[-LOCAL_MAX_CHARS:]

    prompt = _extraction_prompt() + transcript
    try:
        # Intentionally NOT using Ollama's format=json mode here. Grammar-
        # constrained generation interacts badly with reasoning models
        # (gpt-oss, qwen3+) — they burn their output budget on hidden
        # thinking tokens and the constrained surface emits an empty string.
        # The EXTRACTION_PROMPT is explicit enough that capable models emit
        # clean JSON on their own; the caller strips markdown fences and
        # parses with json.loads. If parsing fails, Tier 0 returns None and
        # we fall through to Claude.
        raw = _ollama_generate(
            prompt,
            model=LOCAL_MODEL,
            temperature=0.2,
            num_ctx=LOCAL_NUM_CTX,
            timeout=LOCAL_TIMEOUT,
        )
    except OllamaError as e:
        logging.warning(f"Tier 0 (Ollama) failed: {e}")
        return None
    except Exception as e:  # noqa: BLE001
        logging.warning(f"Tier 0 (Ollama) raised {type(e).__name__}: {e}")
        return None

    raw = (raw or "").strip()
    if not raw:
        logging.warning("Tier 0 (Ollama) returned empty response")
        return None
    return raw


# ── Extraction — anthropic SDK (fallback) ─────────────────────────────────────


def _extract_with_api(transcript: str, api_key: str) -> str | None:
    """Fallback extraction via direct Anthropic API (paid)."""
    try:
        import anthropic
    except ImportError:
        logging.error("Neither claude_agent_sdk nor anthropic package is installed")
        return None

    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=4096,
            messages=[{"role": "user", "content": _extraction_prompt() + transcript}],
        )
        return response.content[0].text.strip()
    except anthropic.AuthenticationError:
        logging.error("Fallback failed: ANTHROPIC_API_KEY is invalid")
        return None
    except Exception as e:
        logging.error(f"Fallback API call failed: {e}")
        return None


# ── Dispatcher ─────────────────────────────────────────────────────────────────


def _check_cost(cost_usd: float, tier: str) -> bool:
    """Log warning or abort based on cost thresholds. Returns False if aborted.

    NOTE: This is a write-gate. The API call has already completed and the cost
    is already incurred. Aborting here only prevents writing the result to disk.
    """
    write_cost_log(tier, cost_usd)
    if cost_usd >= COST_ABORT_USD:
        logging.error(
            f"Cost guard triggered: ${cost_usd:.4f} exceeds abort threshold "
            f"(${COST_ABORT_USD:.2f}) — aborting flush"
        )
        return False
    if cost_usd >= COST_WARN_USD:
        logging.warning(
            f"Cost guard: ${cost_usd:.4f} exceeds warning threshold (${COST_WARN_USD:.2f})"
        )
    return True


# Top-level keys the extractor must emit (see EXTRACTION_PROMPT). Used as a
# fail-closed gate so the brace-recovery path below can never let malformed
# output through to write_daily_log.
_EXTRACTION_KEYS = {
    "decisions",
    "patterns",
    "mistakes",
    "concepts",
    "project_updates",
    "working_notes",
}


def _valid_extraction(obj: object) -> bool:
    """Fail-closed schema gate: a dict with at least one known category present,
    and every present known category mapping to a list. Returns False for
    anything else, so a partial/garbage parse is rejected, not propagated."""
    if not isinstance(obj, dict):
        return False
    present = _EXTRACTION_KEYS & set(obj)
    if not present:
        return False
    return all(isinstance(obj[k], list) for k in present)


def _parse_extraction(raw: str) -> dict | None:
    """Parse the model's extraction response into a validated dict, or None.

    Strict path first (the clean Tier-1 SDK output, optionally fenced). If that
    fails or doesn't validate, recover by scanning each ``{`` and attempting
    json.raw_decode from there, accepting the first span that both parses and
    passes _valid_extraction. raw_decode stops at the object's natural end, so a
    prose preamble/suffix and stray ``{`` from code snippets the model adds
    can't defeat it — a greedy ``{.*}`` match would grab through to the LAST
    brace and choke on everything after the real object. On any failure
    return None, so flush falls through / skips rather than writing garbage.
    This is *stricter* than the old parser, which json.loads()'d and handed back
    any valid JSON (a bare ``{}``, a list, an int) for write_daily_log to choke
    on downstream.
    """
    raw = (raw or "").strip()
    if not raw:
        return None

    # 1. Strict parse after stripping a leading ```json ... ``` fence.
    stripped = raw
    if stripped.startswith("```"):
        stripped = stripped.split("```", 2)[1]
        if stripped.startswith("json"):
            stripped = stripped[4:]
        stripped = stripped.rsplit("```", 1)[0]
    stripped = stripped.strip()
    try:
        obj = json.loads(stripped)
        if _valid_extraction(obj):
            return obj
    except json.JSONDecodeError:
        pass

    # 2. Recovery for prose-wrapped output: scan each '{' and try to decode a
    # JSON object starting there, accepting the first span that both parses and
    # matches the schema. json.raw_decode stops at the object's natural end, so
    # trailing prose — and stray earlier braces from code snippets in the
    # preamble — can't defeat it the way a greedy `{.*}` match does (that grabs
    # through to the LAST brace in the text and chokes on everything after the
    # real object) — e.g. a valid extraction object preceded by `{`-bearing
    # code in the model's preamble.
    decoder = json.JSONDecoder()
    start = raw.find("{")
    while start != -1:
        try:
            obj, _ = decoder.raw_decode(raw, start)
        except json.JSONDecodeError:
            obj = None
        if _valid_extraction(obj):
            return obj
        start = raw.find("{", start + 1)

    logging.error(
        f"Failed to parse/validate extraction JSON.\nRaw response:\n{raw[:500]}"
    )
    return None


def extract_knowledge(
    transcript: str,
    use_api: bool = False,
    saved_api_key: str | None = None,
    use_local: bool = False,
) -> dict | None:
    """Extract knowledge, preferring Agent SDK, falling back to direct API.

    Attempts each auth tier exactly once. No retry loop. Tier 2 (paid API) is
    skipped unless the caller explicitly opts in via use_api=True AND a key is
    available — main() pops ANTHROPIC_API_KEY from env before calling, so the
    key only flows through this explicit parameter, never silently via env.

    Tier 0 (local Ollama) is skipped unless use_local=True. It's a credit-saver
    against the metered Agent SDK usage allowance — when it works, we never
    touch Claude. Any failure falls through to the existing tier ladder, so the
    output quality floor stays at Claude.
    """
    raw: str | None = None

    # Tier 0: local Ollama (subscription-credit saver, opt-in via --local).
    if use_local:
        logging.info(f"Tier 0: local Ollama ({LOCAL_MODEL})")
        print(f"flush.py: Tier 0 — local Ollama ({LOCAL_MODEL})", flush=True)
        raw = _extract_with_ollama(transcript)
        if raw is not None:
            write_cost_log("tier0-local", 0.0)
        else:
            print("flush.py: Tier 0 failed — falling through to Claude tiers", flush=True)

    # Tier 1: Agent SDK (subscription auth — env key was popped by main()).
    if raw is None and AGENT_SDK_AVAILABLE:
        logging.info("Tier 1: Claude Agent SDK (subscription)")
        print(
            "flush.py: Tier 1 — Claude Agent SDK (subscription credentials)", flush=True
        )
        try:
            raw, cost = asyncio.run(_extract_with_sdk(transcript))
            # The SDK reports what the run would have cost at API rates; on a
            # subscription that is drawn from your Agent SDK usage allowance.
            # The cost guard is intentionally not enforced on Tier 1 — burn is
            # bounded by the subscription's own limits.
            write_cost_log("tier1-sdk-sub", cost)
            if cost:
                logging.info(
                    f"Tier 1 complete (auth=subscription). "
                    f"Agent SDK credit drawdown: ${cost:.4f}"
                )
        except Exception as e:
            logging.error(f"Tier 1 failed: {e}\n{traceback.format_exc()}")
            print(
                f"flush.py: Tier 1 failed ({type(e).__name__}), trying fallback",
                flush=True,
            )

    # Tier 2: ANTHROPIC_API_KEY (PAID — opt-in only via --use-api).
    if raw is None and use_api and saved_api_key:
        logging.info("Tier 2: ANTHROPIC_API_KEY (PAID — explicit --use-api)")
        print("flush.py: Tier 2 — ANTHROPIC_API_KEY (PAID)", flush=True)
        try:
            raw = _extract_with_api(transcript, saved_api_key)
            if raw is not None:
                write_cost_log("tier2-api", 0.0)  # direct API cost not tracked here
        except Exception as e:
            logging.error(f"Tier 2 failed: {e}")
            print(
                f"flush.py: Tier 2 failed ({type(e).__name__}), trying Tier 3",
                flush=True,
            )
    elif raw is None and saved_api_key and not use_api:
        logging.info(
            "Tier 2 skipped: ANTHROPIC_API_KEY present but --use-api not set "
            "(paid fallback is opt-in)"
        )

    # Tier 3: claude -p subprocess
    if raw is None:
        logging.info("Tier 3: claude -p subprocess")
        print("flush.py: Tier 3 — claude -p subprocess fallback", flush=True)
        raw = call_claude_pipe(_extraction_prompt() + transcript, timeout=180)
        if raw is not None:
            write_cost_log("tier3-pipe", 0.0)

    return _parse_extraction(raw)


# ── Dedup hint (local embeddings) ─────────────────────────────────────────────


def _compare_text(kind: str, item: dict) -> str | None:
    """Best string to compare a knowledge item against the vault index."""
    if kind == "project_update":
        proj = item.get("project", "").strip()
        upd = item.get("update", "").strip()
        return f"{proj} — {upd}" if (proj or upd) else None
    title = item.get("title", "").strip()
    summary = item.get("summary", "").strip()
    if not title and not summary:
        return None
    return f"{title} — {summary}" if title and summary else (title or summary)


def _dedup_line(kind: str, item: dict) -> str:
    """Return a '**Dedup:** ...' line if this item likely duplicates an existing
    vault note, else an empty string. Fully best-effort — any failure returns ''.
    """
    if _embed_find_similar is None:
        return ""
    text = _compare_text(kind, item)
    if not text:
        return ""
    try:
        hit = _embed_find_similar(text, threshold=DEDUP_THRESHOLD)
    except Exception as e:  # noqa: BLE001
        logging.debug(f"dedup check failed for {kind}: {e}")
        return ""
    if not hit:
        return ""
    path, score = hit
    # Strip the .md extension for cleaner wikilinks
    link = path[:-3] if path.endswith(".md") else path
    return f"**Dedup:** likely overlaps with [[{link}]] (score {score:.2f})\n"


# ── Daily log writer ───────────────────────────────────────────────────────────


def _field(item: dict, key: str) -> str:
    """One field of an extracted item. A model that drops a field must not
    crash the whole write (and lose every other item with it)."""
    value = item.get(key) if isinstance(item, dict) else None
    return str(value).strip() if value not in (None, "") else "—"


def write_daily_log(
    knowledge: dict,
    date: datetime.date,
    transcript_path: str = "",
    continued_from: int | None = None,
) -> Path | None:
    """Append extracted knowledge to today's daily log.

    Uses fcntl.flock (non-blocking) to serialize concurrent writes from
    multiple flush.py instances. Skips write if lock cannot be acquired.
    """
    DAILY_DIR.mkdir(parents=True, exist_ok=True)
    log_path = DAILY_DIR / f"{date.isoformat()}.md"
    now = datetime.datetime.now().strftime("%H:%M")
    sections = []

    if log_path.exists():
        # A late capture (sweep --date backfill) can append to a log the
        # nightly compile already processed — reopen it for compilation or the
        # new items stay invisible to compile.py forever. Anchored to the
        # frontmatter block so prose mentions of the flag can't false-match.
        text = log_path.read_text(encoding="utf-8")
        if text.startswith("---") and "\ncompiled: true\n" in text[:200]:
            log_path.write_text(
                text.replace("\ncompiled: true\n", "\ncompiled: false\n", 1),
                encoding="utf-8",
            )
            logging.info(f"Reopened {log_path.name} for compile (was compiled: true)")

    if not log_path.exists():
        sections.append(f"""\
---
title: "Daily Log {date.isoformat()}"
date: {date.isoformat()}
compiled: false
---

# Session Log — {date.strftime("%A, %B %d, %Y")}
""")

    # The marker must keep starting with `**source:** <name>`:
    # transcript_already_captured matches that prefix.
    cont = f" (continued from line {continued_from})" if continued_from else ""
    sections.append(
        f"\n## Session extracted at {now}\n**source:** {transcript_marker_name(transcript_path)}{cont}\n"
    )

    for item in knowledge.get("decisions", []):
        sections.append(f"""\
### [DECISION] {_field(item, "title")}
**Summary:** {_field(item, "summary")}
**Rationale:** {_field(item, "rationale")}
**Tags:** {", ".join(item.get("tags", []))}
{_dedup_line("decision", item)}""")

    for item in knowledge.get("patterns", []):
        sections.append(f"""\
### [PATTERN] {_field(item, "title")}
**Summary:** {_field(item, "summary")}
**When to use:** {_field(item, "when_to_use")}
**Tags:** {", ".join(item.get("tags", []))}
{_dedup_line("pattern", item)}""")

    for item in knowledge.get("mistakes", []):
        sections.append(f"""\
### [MISTAKE] {_field(item, "title")}
**Summary:** {_field(item, "summary")}
**Root cause:** {_field(item, "root_cause")}
**Fix:** {_field(item, "fix")}
**Tags:** {", ".join(item.get("tags", []))}
{_dedup_line("mistake", item)}""")

    for item in knowledge.get("concepts", []):
        sections.append(f"""\
### [CONCEPT] {_field(item, "title")}
**Summary:** {_field(item, "summary")}
**Tags:** {", ".join(item.get("tags", []))}
{_dedup_line("concept", item)}""")

    for item in knowledge.get("project_updates", []):
        sections.append(f"""\
### [PROJECT] {_field(item, "project")}
**Update:** {_field(item, "update")}
**Tags:** {", ".join(item.get("tags", []))}
{_dedup_line("project_update", item)}""")

    total = sum(
        len(knowledge.get(k, []))
        for k in ("decisions", "patterns", "mistakes", "concepts", "project_updates")
    )
    if total == 0:
        sections.append("*No significant knowledge extracted from this session.*\n")

    try:
        with open(log_path, "a", encoding="utf-8") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logging.warning("Daily log locked by concurrent flush — skipping write")
                return None
            f.write("\n".join(sections))
            # Lock releases automatically when file closes
    except Exception as e:
        logging.error(f"write_daily_log failed: {e}")
        return None

    return log_path


# ── Working-notes writer ──────────────────────────────────────────────────────


def _project_slug(name: str) -> str:
    """Normalize a project name to a filesystem slug (matches cwd-basename
    normalization in session-start.py so injection finds the file)."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug[:60]


def _active_stems() -> list[str]:
    """Slugs of the current active projects — the valid anchors for a note."""
    try:
        return sorted(p.stem for p in ACTIVE_DIR.glob("*.md"))
    except OSError:
        return []


def _anchor_project(name: str) -> str:
    """Map an extractor-supplied project name onto an active project slug.

    The code half of prompt-instruction-plus-code-backstop. The prompt asks the
    extractor to pick from the active list; this enforces it, because a name it
    invents becomes a NEW work/working file that session-start's cwd match will
    never find — one project can otherwise end up as three scratchpads
    (e.g. workout-app.md + gym-dashboard.md + training-plan.md), with injection
    serving the stalest of them. Falls back to the raw slug when nothing is close, so a genuinely
    new project still gets a file rather than being silently dropped.
    """
    slug = _project_slug(name)
    if not slug:
        return ""
    stems = _active_stems()
    if not stems or slug in stems:
        return slug
    try:
        from pickup import ALIASES  # single source of truth for known drift

        aliased = ALIASES.get(slug)
        if aliased and aliased in stems:
            return aliased
    except Exception:  # noqa: BLE001 — a scratchpad must never break the flush
        pass
    import difflib

    match = difflib.get_close_matches(slug, stems, n=1, cutoff=0.85)
    return match[0] if match else slug


def write_working_notes(knowledge: dict, date: datetime.date) -> None:
    """Append each working_notes item to work/working/<project-slug>.md.

    These are per-project scratchpad lines ("where I left off / gotcha for next
    time"), injected at session start when a session opens in that project.
    Only the newest WORKING_NOTES_KEEP
    entries are retained; the file is a rolling window, not an archive (the
    durable version of anything here belongs in daily logs → compile).
    Best-effort: any failure is logged, never fatal to the flush.
    """
    notes = knowledge.get("working_notes") or []
    if not notes:
        return
    now = datetime.datetime.now().strftime("%H:%M")
    for item in notes:
        try:
            project = (item.get("project") or "").strip()
            note = (item.get("note") or "").strip().replace("\n", " ")
            if not project or not note:
                continue
            slug = _anchor_project(project)
            if not slug:
                continue
            # The heading/title follow the anchor, not the extractor's wording,
            # so the file doesn't claim to be a project that doesn't exist.
            project = slug
            WORKING_DIR.mkdir(parents=True, exist_ok=True)
            path = WORKING_DIR / f"{slug}.md"
            entries: list[str] = []
            today = datetime.date.today().isoformat()
            created = today
            if path.exists():
                existing = path.read_text(encoding="utf-8")
                entries = [l for l in existing.splitlines() if l.startswith("- 20")]
                m = re.search(r"^created:\s*(\d{4}-\d{2}-\d{2})", existing, re.MULTILINE)
                if m:
                    created = m.group(1)
            entries.append(f"- {date.isoformat()} {now} — {note}")
            entries = entries[-WORKING_NOTES_KEEP:]
            path.write_text(
                f"""\
---
title: "Working Notes — {project}"
tags: [working-notes]
created: {created}
updated: {today}
---

# Working Notes — {project}

> Rolling scratchpad, auto-appended by flush.py at session end (newest last,
> last {WORKING_NOTES_KEEP} kept). Injected at session start for sessions in
> this project. Not knowledge — durable insights live in daily logs → compile.

"""
                + "\n".join(entries)
                + "\n",
                encoding="utf-8",
            )
            logging.info(f"Working note appended: {path.name}")
        except Exception as e:  # noqa: BLE001 — scratchpad must never break flush
            logging.warning(f"write_working_notes failed for {item!r}: {e}")


# ── After-6pm compile trigger ─────────────────────────────────────────────────


def _compile_timer_installed() -> bool:
    """True if the nightly claude-memory-compile systemd --user timer exists.

    When it does, flush must NOT trigger compile in-band: the post-6pm trigger
    fires exactly when an interactive session is open, so Tier-1 subscription
    auth can 401 on concurrency and the run dies mid-write (observed in practice,
    leaving daily logs half-compiled). The 02:30 timer owns compile instead.
    """
    unit = Path.home() / ".config" / "systemd" / "user" / "claude-memory-compile.timer"
    return unit.exists()


def maybe_trigger_compile() -> None:
    """Legacy post-6pm compile trigger — only while the nightly timer isn't installed.

    Suppressed when FLUSH_NO_COMPILE is set in the env — used by the agent-jobs
    sweeper so a bulk backfill doesn't spawn one compile.py per flush. The
    sweeper triggers a single compile itself after the batch completes.
    """
    if os.environ.get("FLUSH_NO_COMPILE"):
        return
    if _compile_timer_installed():
        logging.info("Compile deferred to nightly claude-memory-compile.timer")
        return
    if datetime.datetime.now().hour >= 18:
        import subprocess

        compile_script = Path(__file__).parent / "compile.py"
        subprocess.Popen(
            [sys.executable, str(compile_script)],
            stdout=open(LOG_FILE.parent / "compile.log", "a"),
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        logging.info("Triggered compile.py (post-6pm)")


# ── Transcript discovery ───────────────────────────────────────────────────────

# Claude Code delivers the SessionEnd hook payload as JSON on **stdin** — there
# is NO `CLAUDE_TRANSCRIPT_PATH` env var (confirmed against the hooks docs). The
# authoritative transcript path is the `transcript_path` field of that payload.
# Resolution order is therefore: explicit argv → stdin JSON → legacy env var →
# recency fallback. The recency fallback exists only for callers that supply
# none of the above; it is a guess and must never be the primary path.
FALLBACK_RECENCY_SECS = 60


def read_stdin_payload() -> dict | None:
    """Read the SessionEnd hook JSON payload from stdin, if one is present.

    Returns the parsed dict, or None when stdin is a TTY (manual CLI run),
    empty, or unparseable. Never blocks waiting on an interactive terminal:
    a TTY short-circuits immediately, and a piped fd is polled with a short
    timeout so a stray empty pipe can't hang the hook.
    """
    try:
        if sys.stdin.isatty():
            return None
        import select

        ready, _, _ = select.select([sys.stdin], [], [], 0.5)
        if not ready:
            return None
        raw = sys.stdin.read()
        if not raw or not raw.strip():
            return None
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except Exception as e:  # noqa: BLE001 — a bad payload must not break flush
        logging.warning(f"Could not read stdin hook payload: {e}")
        return None


def find_latest_transcript() -> str | None:
    """Find the single most-recently-modified transcript touched in the last 60s.

    Returns None (with a logged warning) if no file qualifies, so we never
    accidentally process a stale transcript from an older session.
    """
    projects_dir = Path.home() / ".claude" / "projects"
    if not projects_dir.exists():
        logging.warning("Transcript fallback: ~/.claude/projects/ does not exist")
        return None

    import time

    cutoff = time.time() - FALLBACK_RECENCY_SECS

    recent = [
        p
        for p in projects_dir.glob("*/*.jsonl")
        if "subagents" not in p.parts and p.stat().st_mtime >= cutoff
    ]

    if not recent:
        logging.warning(
            f"Transcript fallback: no .jsonl file modified in the last "
            f"{FALLBACK_RECENCY_SECS}s — assuming no active session to process"
        )
        return None

    if len(recent) > 1:
        logging.warning(
            f"Transcript fallback: {len(recent)} files modified in the last "
            f"{FALLBACK_RECENCY_SECS}s — picking the newest one"
        )

    latest = max(recent, key=lambda p: p.stat().st_mtime)
    logging.info(f"Transcript fallback: selected {latest}")
    return str(latest)


# ── Main ───────────────────────────────────────────────────────────────────────


def main() -> None:
    setup_logging()

    # ── Recursion guard ────────────────────────────────────────────────────
    # flush/compile set this before spawning their own Claude sessions; if a
    # SessionEnd hook ever fires inside one of those children, exit here
    # instead of extracting knowledge from the pipeline's own transcript.
    if os.environ.get(PIPELINE_ENV_VAR):
        logging.info("Invoked from a pipeline-spawned session — skipping")
        sys.exit(0)

    # ── Disposable worker guard ───────────────────────────────────────────
    # A disposable worker session reads untrusted text (web pages, mail, peer
    # output); its transcript must never reach daily/. The hook inherits the
    # worker's env. The at-rest check (sentinel/registry) runs below, once the
    # transcript path is known — that one also covers the sweep.
    if os.environ.get(WORKER_ENV_VAR):
        logging.info("Invoked from a disposable worker session — skipping")
        sys.exit(0)

    # ── Exclusive process lock — bail if another flush is already running ──
    try:
        lock_fd = open(lock_path("flush"), "w")
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        logging.info("Lock acquired")
    except BlockingIOError:
        logging.info("Lock exists, exiting")
        sys.exit(0)

    # ── Wall-clock timeout via SIGALRM ────────────────────────────────────
    # The local model needs more headroom than Claude does — bump the alarm
    # when --local is passed.
    signal.signal(signal.SIGALRM, _timeout_handler)
    wall_limit = WALL_CLOCK_LIMIT_LOCAL if "--local" in sys.argv else WALL_CLOCK_LIMIT
    signal.alarm(wall_limit)

    try:
        # Pop ANTHROPIC_API_KEY out of process env for the entire run. The
        # bundled Claude Code CLI used by Tier 1 (via the SDK) and Tier 3 (via
        # `claude -p`) prefers an env key over `claude /login` subscription
        # credentials when both are present — leaving it set silently routes
        # runs to paid API billing. Tier 2 (the only paid path) gets the key
        # passed in as a function argument, so it never goes back into env.
        saved_api_key = os.environ.pop("ANTHROPIC_API_KEY", None)

        # Filter out flags AND empty strings so positional args resolve
        # correctly. The empty-string filter matters: a hook invoked as
        # `flush.py "$CLAUDE_TRANSCRIPT_PATH"` with that var unset passes a
        # single "" argument — without this filter it would count as a
        # positional and suppress the stdin/env/recency resolution below.
        # --date YYYY-MM-DD routes the extract into that day's log instead of
        # today's. Used by the sweep / gap recovery so a session captured late
        # lands on the day it actually happened (and the gap check clears).
        argv = list(sys.argv[1:])
        log_date = datetime.date.today()
        if "--date" in argv:
            i = argv.index("--date")
            try:
                log_date = datetime.date.fromisoformat(argv[i + 1])
            except (IndexError, ValueError):
                logging.error("--date requires YYYY-MM-DD")
                sys.exit(2)
            del argv[i : i + 2]

        positional = [a for a in argv if a and not a.startswith("--")]
        use_api = "--use-api" in sys.argv
        use_local = "--local" in sys.argv

        # Resolution order: explicit argv → stdin hook payload → legacy env →
        # recency fallback. argv wins so manual/backfill runs are deterministic;
        # stdin is the real SessionEnd channel; the env var is kept only for
        # backward compatibility with any caller still setting it.
        stdin_payload = read_stdin_payload() if not positional else None
        transcript_path = (
            positional[0]
            if positional
            else (stdin_payload or {}).get("transcript_path", "")
            or os.environ.get("CLAUDE_TRANSCRIPT_PATH", "")
        )

        if not transcript_path:
            logging.warning(
                "No transcript path via argv, stdin payload, or env — "
                "attempting recency-based fallback"
            )
            transcript_path = find_latest_transcript() or ""

        if not transcript_path:
            logging.warning(
                "Transcript fallback found nothing — exiting without processing"
            )
            sys.exit(0)

        if is_pipeline_transcript(transcript_path):
            logging.info("Pipeline-spawned session transcript — skipping")
            sys.exit(0)

        if is_worker_transcript(transcript_path):
            logging.info("Disposable worker transcript — skipping")
            sys.exit(0)

        marker_name = transcript_marker_name(transcript_path)
        start_line = 0
        if transcript_already_captured(marker_name):
            off = captured_offset(marker_name)
            if off is None:
                # Captured before offsets existed (or by a flush that couldn't
                # record one): nothing says where that read ended.
                logging.info("Transcript already captured in a daily log — skipping")
                sys.exit(0)
            start_line = off["lines"]

        try:
            end_line, end_bytes = transcript_extent(transcript_path)
        except OSError as e:
            logging.warning(f"Unreadable transcript ({e}) — skipping")
            sys.exit(0)
        if start_line and end_line <= start_line:
            logging.info("Nothing new since the last capture — skipping")
            sys.exit(0)

        logging.info(
            f"Starting flush for: {transcript_path}"
            + (f" (lines {start_line}..{end_line})" if start_line else "")
        )

        if start_line:
            end_line, end_bytes = continuation_window(transcript_path, start_line, end_line)
        transcript = load_transcript(transcript_path, start_line, end_line)
        if not transcript:
            logging.warning("Empty or unreadable transcript — skipping")
            sys.exit(0)
        if start_line:
            if len(transcript) < MIN_CONTINUATION_CHARS:
                logging.info(
                    f"Only {len(transcript)} chars of new turns since line {start_line} — skipping"
                )
                # Offset stays put (the text is captured with whatever follows),
                # but note how far we looked so the sweep waits for real growth
                # instead of re-picking this every pass.
                try:
                    record_capture_probe(marker_name, end_bytes)
                except OSError as e:
                    logging.error(f"Could not record capture probe for {marker_name}: {e}")
                sys.exit(0)
            transcript = CONTINUATION_NOTE + transcript

        logging.info(f"Loaded transcript ({len(transcript)} chars)")

        # Mark every child this run spawns (SDK CLI, claude -p) as pipeline.
        os.environ[PIPELINE_ENV_VAR] = "1"

        knowledge = extract_knowledge(
            transcript,
            use_api=use_api,
            saved_api_key=saved_api_key,
            use_local=use_local,
        )
        if not knowledge:
            logging.error("Extraction failed — skipping daily log write")
            sys.exit(1)

        log_path = write_daily_log(
            knowledge, log_date, transcript_path, continued_from=start_line or None
        )
        if log_path is None:
            # Nothing written: leave the offset where it was and exit non-zero
            # so the sweep retries (a continuation would otherwise lose this
            # chunk, since its marker already exists).
            logging.error("Daily log not written — offset unchanged, will retry")
            sys.exit(1)
        # Record before anything else can fail or time out: a marker with no
        # offset reads as "fully captured", which is the bug this fixes.
        try:
            record_captured_offset(marker_name, end_line, end_bytes)
        except OSError as e:
            logging.error(f"Could not record capture offset for {marker_name}: {e}")
        write_working_notes(knowledge, log_date)

        total = sum(len(v) for v in knowledge.values() if isinstance(v, list))
        logging.info(f"Wrote {total} items to {log_path}")

        maybe_trigger_compile()
        logging.info("Flush complete")

    finally:
        signal.alarm(0)  # cancel the alarm
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


if __name__ == "__main__":
    main()
