#!/usr/bin/env python3
"""
embed.py — Local-embeddings index for vault dedup.

Walks the durable note folders, embeds each note with nomic-embed-text (via
a local Ollama server), and stores vectors in a sqlite index (.embeddings.db,
gitignored, rebuildable). Skips unchanged files by sha256 so re-indexing is
cheap.

Optional: when Ollama is not configured (see ollama_client.py), `index` prints
a one-line notice and exits 0, so the nightly compile unit stays green, and
/recall uses its keyword leg alone. When Ollama IS configured but unreachable,
`index` exits 1 so the failure shows up in the unit status.

Subcommands:
    index               (re)build the index over INDEXED_DIRS
    query "<text>"      top-N notes most similar to a free-form query
    check <file>        flag existing notes that overlap a candidate file
                        (suggests UPDATE instead of CREATE)
    stats               row count + dim + last-indexed times

Examples:
    python3 embed.py index
    python3 embed.py query "postgres backup restore procedure"
    python3 embed.py check /tmp/draft.md --threshold 0.80
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sqlite3
import struct
import sys
import time
from math import sqrt
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from ollama_client import DEFAULT_EMBED_MODEL, OllamaError, embed, embed_batch, enabled  # noqa: E402

VAULT = Path(__file__).parent.parent
DB_PATH = VAULT / ".embeddings.db"

INDEXED_DIRS = [
    "brain",
    "patterns",
    "mistakes",
    "work/active",
    "work/archive",  # archived projects stay recallable — archiving must not mean forgetting
    "wiki",
]

FRONTMATTER_RE = re.compile(r"^---\n.*?\n---\n", re.DOTALL)
MAX_CHARS = 4000  # ~1k tokens; well under nomic-embed-text's 2k-8k context window
DEFAULT_THRESHOLD = 0.80  # calibrated: exact-dup ~0.99, paraphrase ~0.86, adjacent-topic ~0.71

# nomic-embed-text was trained with task-specific prefixes. Using them widens
# the score gap between true matches and merely-related notes.
DOC_PREFIX = "search_document: "
QUERY_PREFIX = "search_query: "


# ── DB helpers ────────────────────────────────────────────────────────────────


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS notes (
            path     TEXT PRIMARY KEY,
            sha256   TEXT NOT NULL,
            dim      INTEGER NOT NULL,
            vector   BLOB NOT NULL,
            indexed  REAL NOT NULL
        )
        """
    )
    return conn


def _pack(vec: list[float]) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def _unpack(blob: bytes, dim: int) -> list[float]:
    return list(struct.unpack(f"{dim}f", blob))


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sqrt(sum(x * x for x in a))
    nb = sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


# ── Content prep ──────────────────────────────────────────────────────────────


def _read_for_embedding(path: Path) -> str:
    """Return the embed-ready text for a note (no prefix — caller adds it)."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    body = FRONTMATTER_RE.sub("", raw, count=1).strip()
    return body[:MAX_CHARS]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _walk_notes() -> list[Path]:
    paths: list[Path] = []
    for d in INDEXED_DIRS:
        root = VAULT / d
        if not root.exists():
            continue
        for p in root.rglob("*.md"):
            if p.is_file() and not p.name.startswith("_"):
                paths.append(p)
    return paths


# ── Subcommands ───────────────────────────────────────────────────────────────


def cmd_index(args: argparse.Namespace) -> int:
    if not enabled():
        print("embed.py: Ollama not configured — semantic index skipped "
              "(recall runs keyword-only). Set OLLAMA_HOST to enable.")
        return 0
    conn = _connect()
    existing = {
        row[0]: row[1]
        for row in conn.execute("SELECT path, sha256 FROM notes").fetchall()
    }

    paths = _walk_notes()
    to_embed: list[tuple[str, str, str]] = []  # (rel_path, sha, text)
    unchanged = 0
    for p in paths:
        rel = str(p.relative_to(VAULT))
        text = _read_for_embedding(p)
        if not text:
            continue
        h = _sha(text)
        if existing.get(rel) == h:
            unchanged += 1
            continue
        to_embed.append((rel, h, text))

    # Drop notes that no longer exist on disk
    current_rels = {str(p.relative_to(VAULT)) for p in paths}
    stale = [r for r in existing if r not in current_rels]
    if stale:
        conn.executemany("DELETE FROM notes WHERE path = ?", [(r,) for r in stale])

    if not to_embed:
        conn.commit()
        conn.close()
        print(f"up-to-date: {unchanged} notes, {len(stale)} removed")
        return 0

    print(f"embedding {len(to_embed)} notes ({unchanged} unchanged, {len(stale)} removed)...")
    BATCH = 16
    now = time.time()
    skipped: list[str] = []
    for i in range(0, len(to_embed), BATCH):
        chunk = to_embed[i : i + BATCH]
        try:
            vectors = embed_batch([DOC_PREFIX + c[2] for c in chunk])
            pairs = list(zip(chunk, vectors))
        except OllamaError:
            # Retry one-by-one so a single bad note doesn't poison the batch
            pairs = []
            for item in chunk:
                try:
                    v = embed_batch([DOC_PREFIX + item[2]])[0]
                    pairs.append((item, v))
                except OllamaError as e:
                    skipped.append(f"{item[0]}: {e}")
        conn.executemany(
            "INSERT OR REPLACE INTO notes (path, sha256, dim, vector, indexed) VALUES (?, ?, ?, ?, ?)",
            [(rel, h, len(v), _pack(v), now) for (rel, h, _), v in pairs],
        )
        conn.commit()
        print(f"  {min(i + BATCH, len(to_embed))}/{len(to_embed)}")

    if skipped:
        print(f"skipped {len(skipped)}:")
        for s in skipped[:10]:
            print(f"  {s}")

    conn.close()
    print("done.")
    # Non-zero when anything was skipped: exiting 0 here would let the compile
    # unit look green while the index silently went stale.
    return 1 if skipped else 0


def _topk(query_vec: list[float], k: int) -> list[tuple[str, float]]:
    conn = _connect()
    rows = conn.execute("SELECT path, dim, vector FROM notes").fetchall()
    conn.close()
    scored = [(path, _cosine(query_vec, _unpack(blob, dim))) for path, dim, blob in rows]
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:k]


# ── Public API (importable by other scripts) ──────────────────────────────────


def find_similar(
    text: str, threshold: float = DEFAULT_THRESHOLD
) -> tuple[str, float] | None:
    """Return the single best vault note for `text` if its score is at or above
    `threshold`, else None.

    Best-effort: returns None if the index is empty or Ollama is unreachable.
    Callers are expected to use this for advisory/annotation purposes — never
    in a code path where failure should propagate.
    """
    try:
        vec = embed(QUERY_PREFIX + text)
    except OllamaError:
        return None
    hits = _topk(vec, 1)
    if not hits:
        return None
    path, score = hits[0]
    return (path, score) if score >= threshold else None


def cmd_query(args: argparse.Namespace) -> int:
    vec = embed(QUERY_PREFIX + args.text)
    results = _topk(vec, args.k)
    if not results:
        print("(empty index — run `embed.py index` first)")
        return 1
    for path, score in results:
        print(f"  {score:.3f}  {path}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    src = Path(args.file).expanduser()
    if not src.is_file():
        print(f"not a file: {src}", file=sys.stderr)
        return 2
    text = _read_for_embedding(src)
    if not text:
        print("file is empty after stripping frontmatter", file=sys.stderr)
        return 2

    # Resolve both sides so symlinks (e.g. a vault symlinked from another drive) don't break
    # the self-match filter.
    src_real = src.resolve()
    vault_real = VAULT.resolve()
    self_rel: str | None = None
    try:
        self_rel = str(src_real.relative_to(vault_real))
    except ValueError:
        pass

    # `check` compares a draft note against the indexed corpus. The corpus
    # was embedded as documents; the draft is the "query" for that retrieval.
    vec = embed(QUERY_PREFIX + text)
    hits = [
        (p, s)
        for p, s in _topk(vec, args.k)
        if s >= args.threshold and p != self_rel
    ]

    if not hits:
        print(f"no notes above {args.threshold:.2f} — safe to CREATE")
        return 0

    print(f"UPDATE candidates above {args.threshold:.2f}:")
    for path, score in hits:
        print(f"  {score:.3f}  {path}")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    conn = _connect()
    row = conn.execute(
        "SELECT COUNT(*), MIN(indexed), MAX(indexed), MAX(dim) FROM notes"
    ).fetchone()
    conn.close()
    count, oldest, newest, dim = row
    print(f"notes:  {count}")
    print(f"dim:    {dim}")
    print(f"model:  {DEFAULT_EMBED_MODEL}")
    if count:
        print(f"oldest: {time.strftime('%Y-%m-%d %H:%M', time.localtime(oldest))}")
        print(f"newest: {time.strftime('%Y-%m-%d %H:%M', time.localtime(newest))}")
    print(f"db:     {DB_PATH}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("index", help="rebuild index")

    pq = sub.add_parser("query", help="top-N similar notes for a free-form query")
    pq.add_argument("text")
    pq.add_argument("-k", type=int, default=5)

    pc = sub.add_parser("check", help="flag UPDATE candidates for a draft file")
    pc.add_argument("file")
    pc.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    pc.add_argument("-k", type=int, default=10)

    sub.add_parser("stats", help="index summary")

    args = p.parse_args()
    return {
        "index": cmd_index,
        "query": cmd_query,
        "check": cmd_check,
        "stats": cmd_stats,
    }[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
