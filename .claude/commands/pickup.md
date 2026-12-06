---
description: Resume work — show every open loop across projects, or save a pickup note for this session
argument-hint: "[blank = where did we leave off] | save | clear <project>"
allowed-tools: Bash(python3 ~/claude-memory/scripts/pickup.py:*), Bash(git status:*), Bash(git -C:*), Read, Grep, Glob, Write
---

# Pickup

## Current open loops

!`python3 ~/claude-memory/scripts/pickup.py`

## Valid project anchors

!`python3 ~/claude-memory/scripts/pickup.py --slugs`

## Your task

Mode is **"$ARGUMENTS"** — blank means resume, `save` means write, `clear <project>` means drop one.

### Blank — "where did we leave off?"

Present the open loops above as a short, scannable briefing so the user can choose.

1. **Lead with the saved pickups.** Those are stated intent — the user ended a
   session meaning to come back. Give each its resume point, what was in flight,
   and the blocker. Auto rows are a weaker signal: one line each, grouped after,
   and say they're auto.
2. **Rank by what's actually waiting**, not just recency — something blocked on an
   external party moves when they move; something blocked on the user's decision
   moves the moment they answer. Say which is which.
3. **Flag anything marked ⚠ stale** (>7 days). A week-old resume point usually
   describes a world that has moved; re-verify before acting on it.
4. **End with a numbered list of 3–5 concrete options** and a recommendation of
   which to take first, with the reason in one line. Don't start work until the
   user picks.
5. Once they pick and the work is genuinely resumed, clear that pickup:
   `python3 ~/claude-memory/scripts/pickup.py --clear <slug>`. An open loop nobody
   can close becomes the red everyone skips.

### `save` — write a pickup note for this session

Only for a session that genuinely continues later. A finished session needs no pickup.

1. **Pick the anchor** from the "Valid project anchors" list above. Never invent a
   name — an unanchored note re-creates the slug fragmentation this view exists to
   collapse (`workout-app` / `gym-dashboard` / `training-plan` turning out to be
   one project). If the work spans two projects, write two notes. **If this is
   genuinely a new project with no anchor yet**, create
   `~/claude-memory/work/active/<slug>.md` first — the vault requires that note
   anyway — then save against it.
2. **Write `~/claude-memory/work/pickup/<slug>.md`** — always that absolute path,
   never a relative one: this command is global and usually runs from a project
   directory, where `work/pickup/` would land the note in the wrong repo.
   Overwrite any existing pickup for that project:

   ```markdown
   ---
   project: <slug>
   saved: <YYYY-MM-DDTHH:MM>
   branch: <branch, or omit>
   ---

   **Resume point:** the one sentence that gets a cold session back to speed.
   **In flight:** files/branches/PRs actually touched and their state.
   **Blocker:** what has to be true before this moves, and who owns it.
   **Verify first:** any claim here a next session must re-check before trusting.
   ```

3. **Session state, not a to-do list.** Resume points, in-flight files, blockers.
   Anything actionable that outlives this session belongs in your task tracker.
   This is a bookmark, not a shadow backlog; if it starts growing tasks, move them.
4. **Privacy:** pickups feed session-start's nudge line, so treat them as
   context-injected — no credentials, ever. Reference secrets by location
   (`~/.secrets/foo.token`), never by value.
5. Confirm in one line what you wrote and where.

### `clear <project>` — drop a pickup

Run `python3 ~/claude-memory/scripts/pickup.py --clear <slug>` and confirm. Use
when work landed or was abandoned.
