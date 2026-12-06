#!/usr/bin/env python3
"""recall.py — hybrid retrieval over the vault for the /recall command.

Progressive disclosure, stage 1: given a free-form query, return a RANKED LIST
of vault notes (path + title + snippet) — cheap pointers, not content. The
calling session (already Claude) reads the few notes that matter and answers
itself. This replaces query.py's spawn-a-whole-agent model for in-session use:
no second session, no extra cost, no auth-tier gymnastics.

Two retrieval legs, merged by reciprocal rank fusion:
  semantic — cosine over the local nomic-embed-text index (.embeddings.db,
             maintained by embed.py). OPTIONAL: only when Ollama is configured
             (OLLAMA_HOST or CLAUDE_MEMORY_OLLAMA=auto); otherwise skipped
             without any network call.
  keyword  — BM25 scan of the durable note dirs, so results stay useful with
             no Ollama at all, when it is unreachable, or when the index lags
             a few days behind (post-compile refresh is best-effort)

Usage:
    recall.py "query text" [-k 8]

Output is plain text designed to be injected into a session's context.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from embed import (  # noqa: E402
    DB_PATH,
    INDEXED_DIRS,
    QUERY_PREFIX,
    VAULT,
    _topk,
    _walk_notes,
)
from ollama_client import OllamaError, embed, enabled as ollama_enabled  # noqa: E402

RRF_K = 60  # standard reciprocal-rank-fusion constant
SNIPPET_LEN = 140
STOPWORDS = frozenset(
    "the and for with that this from what when where how does have has was were "
    "are you your not can could should would about into over under between".split()
)

_TITLE_RE = re.compile(r'^title:\s*"?([^"\n]+)"?\s*$', re.MULTILINE)
_FRONTMATTER_RE = re.compile(r"^---\n.*?\n---\n", re.DOTALL)
_VALID_UNTIL_RE = re.compile(r"^valid-until:\s*(\d{4}-\d{2}-\d{2})", re.MULTILINE)
_SUPERSEDED_BY_RE = re.compile(r"^superseded-by:\s*\"?\[\[([^\]]+)\]\]", re.MULTILINE)


def expiry_info(rel_path: str) -> tuple[str, str] | None:
    """Return (valid-until date, superseded-by path or '') if the note's
    `valid-until:` frontmatter has passed — i.e. the fact was retired. Such
    notes stay listed (audit trail) but are down-ranked below live results."""
    import datetime

    try:
        head = (VAULT / rel_path).read_text(encoding="utf-8", errors="replace")[:600]
    except OSError:
        return None
    m = _VALID_UNTIL_RE.search(head)
    if not m:
        return None
    try:
        until = datetime.date.fromisoformat(m.group(1))
    except ValueError:
        return None
    if until > datetime.date.today():
        return None
    sup = _SUPERSEDED_BY_RE.search(head)
    return (m.group(1), sup.group(1) if sup else "")


def _terms(query: str) -> list[str]:
    return [
        t for t in re.findall(r"[a-z0-9][a-z0-9-]{2,}", query.lower())
        if t not in STOPWORDS
    ]


def semantic_leg(query: str, k: int) -> tuple[list[str], str]:
    """(ranked rel-paths, status). status is "ok", "disabled" (Ollama not
    configured — no network call is made), "unreachable" (configured but down),
    or "no-match" (reachable, nothing above the 0.55 cutoff)."""
    if not ollama_enabled():
        return [], "disabled"
    try:
        vec = embed(QUERY_PREFIX + query)
    except OllamaError:
        return [], "unreachable"
    paths = [path for path, score in _topk(vec, k) if score >= 0.55]
    return paths, ("ok" if paths else "no-match")


INDEX_STALE_S = 36 * 3600  # the index refreshes nightly; older than this is a miss


def index_freshness() -> str:
    """One line when the semantic index is behind the notes, else ''. Reads the
    index's newest `indexed` stamp and counts notes modified after it."""
    import sqlite3
    import time

    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        newest = conn.execute("SELECT MAX(indexed) FROM notes").fetchone()[0] or 0
        conn.close()
    except sqlite3.Error:
        return "(semantic index missing or unreadable)"
    newer = sum(1 for p in _walk_notes() if p.stat().st_mtime > newest)
    age = time.time() - newest
    if age < INDEX_STALE_S and not newer:
        return ""
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(newest)) if newest else "never"
    return f"(semantic index last built {when}; {newer} note(s) changed since, not yet indexed)"


BM25_K1, BM25_B = 1.2, 0.75
TITLE_BOOST = 1.5      # extra idf-weighted credit for a term in the first 300 chars
ARCHIVE_FACTOR = 0.5   # work/archive/ notes (long dated logs) rank below live notes


def keyword_leg(query: str, k: int) -> list[str]:
    """Ranked rel-paths by BM25 over word-start matches, title hits boosted.

    Raw substring counts (the old scorer) let long archive logs win on volume
    and matched terms inside other words ("port" in "support"). BM25 saturates
    repeats and normalizes for length; IDF stops common terms dominating."""
    import math

    terms = list(dict.fromkeys(_terms(query)))
    if not terms:
        return []
    pats = {t: re.compile(r"(?<![a-z0-9])" + re.escape(t)) for t in terms}
    docs: list[tuple[str, int, dict[str, int], str]] = []  # (rel, length, tf, head)
    df = dict.fromkeys(terms, 0)
    total_len = n = 0
    for p in _walk_notes():
        if p.name == "index.md":  # catalogs match every query
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        n += 1
        length = max(len(text.split()), 1)
        total_len += length
        tf = {t: len(pats[t].findall(text)) for t in terms}
        if not any(tf.values()):
            continue
        for t, c in tf.items():
            df[t] += bool(c)
        docs.append((str(p.relative_to(VAULT)), length, tf, text[:300]))
    if not docs:
        return []
    avg = total_len / n
    idf = {t: math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) for t in terms}
    scored: list[tuple[float, str]] = []
    for rel, length, tf, head in docs:
        norm = BM25_K1 * (1 - BM25_B + BM25_B * length / avg)
        s = sum(idf[t] * c * (BM25_K1 + 1) / (c + norm) for t, c in tf.items() if c)
        s += sum(idf[t] * TITLE_BOOST for t in terms if pats[t].search(head))
        if rel.startswith("work/archive/"):
            s *= ARCHIVE_FACTOR
        scored.append((s, rel))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [path for _, path in scored[:k]]


def rrf_merge(rankings: dict[str, list[str]], k: int) -> list[tuple[str, list[str]]]:
    """Fuse ranked lists; returns [(path, [legs that found it])] best-first."""
    scores: dict[str, float] = {}
    sources: dict[str, list[str]] = {}
    for leg, paths in rankings.items():
        for rank, path in enumerate(paths):
            scores[path] = scores.get(path, 0.0) + 1.0 / (RRF_K + rank + 1)
            sources.setdefault(path, []).append(leg)
    ranked = sorted(scores, key=lambda p: -scores[p])
    return [(p, sources[p]) for p in ranked[:k]]


def describe(rel_path: str, terms: list[str]) -> tuple[str, str]:
    """Return (title, snippet) for a note — snippet prefers a term-matching line."""
    try:
        raw = (VAULT / rel_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ("(unreadable)", "")
    m = _TITLE_RE.search(raw[:400])
    title = m.group(1).strip() if m else Path(rel_path).stem
    body = _FRONTMATTER_RE.sub("", raw, count=1)
    snippet = ""
    if terms:
        for line in body.splitlines():
            low = line.lower()
            if any(t in low for t in terms) and len(line.strip()) > 20:
                snippet = line.strip()
                break
    if not snippet:
        snippet = next((l.strip() for l in body.splitlines() if l.strip() and not l.startswith("#")), "")
    return (title, snippet[:SNIPPET_LEN])


def main() -> int:
    ap = argparse.ArgumentParser(description="Hybrid vault retrieval for /recall")
    ap.add_argument("query")
    ap.add_argument("-k", type=int, default=8)
    args = ap.parse_args()

    terms = _terms(args.query)
    # Over-fetch per leg so fusion has real signal to work with.
    sem, sem_status = semantic_leg(args.query, args.k * 2)
    kw = keyword_leg(args.query, args.k * 2)

    rankings = {}
    if sem:
        rankings["sem"] = sem
    if kw:
        rankings["kw"] = kw
    if not rankings:
        why = {
            "disabled": "semantic search is not configured",
            "unreachable": "the semantic index was unreachable",
        }.get(sem_status, "no semantic match either")
        print(f"No matches in the vault ({why}).")
        return 1

    notes = []
    if sem_status == "disabled":
        notes.append("(keyword search only — semantic search is off; set OLLAMA_HOST to enable it)")
    elif sem_status == "unreachable":
        notes.append("(semantic index unreachable (Ollama down?) — keyword-only results)")
    elif sem_status == "no-match":
        notes.append("(no semantic match above the cutoff — keyword results only)")
    if sem_status not in ("unreachable", "disabled"):
        fresh = index_freshness()
        if fresh:
            notes.append(fresh)
    if notes:
        print("\n".join(notes) + "\n")

    # Over-fetch, then drop catalogs and redirect stubs from the final list.
    # Notes whose `valid-until:` has passed (retired/superseded facts) are
    # down-ranked below every live result rather than hidden — audit trail
    # stays reachable, but stale answers can't outrank current ones.
    merged = rrf_merge(rankings, args.k * 2)
    live: list[tuple[str, str, str, str]] = []  # (path, tag, title, snippet)
    expired: list[tuple[str, str, str, str, str, str]] = []  # + (until, sup)
    for path, legs in merged:
        if len(live) >= args.k:
            break
        if Path(path).name == "index.md":
            continue
        title, snippet = describe(path, terms)
        if snippet.startswith("<!-- Redirect:"):
            continue
        tag = "+".join(sorted(legs))
        exp = expiry_info(path)
        if exp:
            expired.append((path, tag, title, snippet, exp[0], exp[1]))
        else:
            live.append((path, tag, title, snippet))
    shown = 0
    for path, tag, title, snippet in live:
        shown += 1
        print(f"{shown}. {path}  [{tag}]")
        print(f"   {title} — {snippet}")
    for path, tag, title, snippet, until, sup in expired[: max(0, args.k - shown)]:
        shown += 1
        sup_note = f" → superseded by [[{sup}]]" if sup else ""
        print(f"{shown}. {path}  [{tag}] [EXPIRED {until}{sup_note}]")
        print(f"   {title} — {snippet}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
