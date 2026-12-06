# claude-memory — roadmap

Shipped since the first version (see README "What's new"): incremental capture
with a 30-minute sweep, nightly compile + weekly curation timers, hybrid
`/recall` (keyword + optional Ollama embeddings), `/pickup`, the agent-decides /
script-moves archive lifecycle, the fit-to-budget session brief, both privacy
guards, the drift and capture-gap alerts, and nightly auto-commit.

## Your first week
- [ ] Work normally; after the first session, check `sessions/flush.log` and `daily/`
- [ ] `systemctl --user list-timers 'claude-memory-*'` — all four timers scheduled
- [ ] After the first 02:30 compile: new notes under `brain/`, `patterns/`, `mistakes/`; MEMORY.md updated
- [ ] Fill in CLAUDE.md's `YOUR_…` sections and the structure map's "Repos and services"
- [ ] Add your own values (names, issued token prefixes) to `.pii-denylist`
- [ ] Optional: set `OLLAMA_HOST` and run `scripts/embed.py index` for semantic `/recall`

## Open ideas
- [ ] macOS: launchd plists equivalent to `scripts/systemd/` (the ExecStart lines are the contract)
- [ ] An MCP server exposing `/recall` to claude.ai chat sessions
- [ ] `raw/` ingestion: drop articles or papers in, compile them into wiki notes
- [ ] Per-project scoping for `/recall` (filter by `work/active/<slug>` links)
- [ ] Team vault: shared patterns and decisions compiled from several people's flushes
- [ ] A weekly "what did I work on" digest built from `daily/` before it is pruned
