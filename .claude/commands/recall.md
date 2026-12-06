---
description: Search the memory vault (hybrid semantic + keyword) and answer with cited notes
argument-hint: <question or topic>
allowed-tools: Bash(python3 ~/claude-memory/scripts/recall.py:*), Read, Grep, Glob
---

# Recall

## Retrieval results (ranked pointers, not content)

!`python3 ~/claude-memory/scripts/recall.py "$ARGUMENTS" -k 8`

## Your task

Answer **"$ARGUMENTS"** from the vault using progressive disclosure — the list
above is stage 1 (cheap ranked pointers from `scripts/recall.py`: a BM25 keyword
leg, fused with a semantic leg over the local embeddings index when Ollama is
configured; `[sem+kw]` means both legs agree and is the strongest signal). Do
NOT treat snippets as answers.

1. **Read the 2–4 most relevant notes in full** (paths are relative to
   `~/claude-memory/`). Skip obviously off-topic hits.
2. If the list looks thin or off, run one targeted Grep over `brain/ patterns/
   mistakes/ work/ wiki/` with better terms before concluding the vault is
   silent.
3. **Answer concisely, citing each load-bearing claim** with its note as a
   `[[vault/relative/path]]` link.
4. Trust hygiene: if a note shows a `~~superseded~~` marker, a `superseded-by:`
   field, an expired `review-by:` / `valid-until:`, or two notes contradict each
   other, say which is current and flag the conflict — never present stale state
   as fact.
5. If the vault genuinely doesn't cover it, say so plainly and name the closest
   related notes instead of guessing.
