---
description: Capture the latest Claude Code transcript into the memory vault now (manual flush)
---

# Capture Latest

Force an immediate capture instead of waiting for the 30-minute sweep. Finds the
newest transcript across every configured transcript root, backs it up to
`sessions/`, unsets `ANTHROPIC_API_KEY` so subscription auth is used, and runs
`flush.py` to append insights to `daily/YYYY-MM-DD.md`.

Useful on a surface that doesn't fire `SessionEnd` reliably (e.g. a Windows
desktop app), or any time you want the capture now.

Run:

```bash
bash ~/claude-memory/scripts/capture-latest.sh
```

It takes about 1–2 minutes on a dense session. Report the tail of the output so
the user can confirm which transcript was captured and that flush succeeded. If
it errors, surface the actual error rather than retrying blindly. Note: run from
inside a live session, it captures that session's transcript as it stands so far;
the sweep picks up the rest later (incremental capture).
