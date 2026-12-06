#!/usr/bin/env python3
"""repo-audit.py — weekly health table for the git repos in your projects folder.

OPTIONAL (off until configured). Set CLAUDE_MEMORY_PROJECTS_DIR to the folder
that holds your repos (e.g. ~/projects); without it this prints a notice and
exits 0. Enable the Monday timer with `install-timers.sh --with-repo-audit`.

For every git repo directly under that folder it records cheap, deterministic
facts — branch, uncommitted changes, ahead/behind its upstream, days since the
last commit — and writes a triage table to dashboard/repo-audit.md (an
Obsidian view; never injected into sessions).

With CLAUDE_MEMORY_REPO_AUDIT_LLM=1 it also asks Claude (headless `claude -p`,
subscription auth, run inside each repo) for the repo-auditor agent's verdict
(CLEAN / MINOR / STALE / BUG) per repo. That spends usage, one call per repo,
and the agent is read-only by instruction.

Usage: python3 repo-audit.py [--dry-run]
"""

from __future__ import annotations

import datetime
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from utils import PIPELINE_ENV_VAR, VAULT, resolve_claude_cli  # noqa: E402

OUT_FILE = VAULT / "dashboard" / "repo-audit.md"
AGENT_FILE = VAULT / ".claude" / "agents" / "repo-auditor.md"
STALE_DAYS = 30


def projects_dir() -> Path | None:
    raw = os.environ.get("CLAUDE_MEMORY_PROJECTS_DIR", "").strip()
    return Path(raw).expanduser() if raw else None


def _git(repo: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                           text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def repo_facts(repo: Path) -> dict:
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "?"
    dirty = len([ln for ln in _git(repo, "status", "--porcelain").splitlines() if ln.strip()])
    ahead = behind = None
    counts = _git(repo, "rev-list", "--left-right", "--count", "@{upstream}...HEAD")
    if counts:
        b, a = counts.split()
        ahead, behind = int(a), int(b)
    last = _git(repo, "log", "-1", "--format=%ct")
    age = None
    if last.isdigit():
        age = (datetime.datetime.now().timestamp() - int(last)) // 86400
    return {"branch": branch, "dirty": dirty, "ahead": ahead, "behind": behind,
            "age_days": None if age is None else int(age)}


def triage(f: dict) -> str:
    if f["ahead"] is None:
        upstream = "no upstream"
    else:
        upstream = ""
    flags = []
    if f["dirty"]:
        flags.append(f"{f['dirty']} uncommitted")
    if f["ahead"]:
        flags.append(f"{f['ahead']} unpushed")
    if f["behind"]:
        flags.append(f"{f['behind']} behind")
    if upstream:
        flags.append(upstream)
    if f["age_days"] is not None and f["age_days"] > STALE_DAYS:
        flags.append(f"idle {f['age_days']}d")
    return ", ".join(flags) or "clean"


def llm_verdict(repo: Path) -> str:
    """The repo-auditor agent's verdict line for one repo, or a short failure note."""
    try:
        text = AGENT_FILE.read_text(encoding="utf-8")
        body = text.split("---", 2)[2] if text.startswith("---") else text
    except OSError:
        return "(agent file missing)"
    cli = resolve_claude_cli()
    if not cli:
        return "(claude CLI not found)"
    prompt = f"{body.strip()}\n\nThe repo to audit is the current directory: {repo}"
    try:
        r = subprocess.run(
            [cli, "-p", prompt, "--model", "haiku",
             "--allowedTools", "Read,Grep,Glob,Bash(git status:*),Bash(git log:*)"],
            cwd=str(repo), capture_output=True, text=True, timeout=600,
            env={**{k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"},
                 PIPELINE_ENV_VAR: "1"},
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"(failed: {type(e).__name__})"
    m = re.search(r"VERDICT:\s*(\w+)", r.stdout)
    nxt = re.search(r"NEXT:\s*(.+)", r.stdout)
    if not m:
        return "(no verdict)"
    return m.group(1) + (f" — {nxt.group(1).strip()[:120]}" if nxt else "")


def main() -> int:
    root = projects_dir()
    if root is None:
        print("repo-audit: CLAUDE_MEMORY_PROJECTS_DIR is not set — nothing to audit.")
        return 0
    if not root.is_dir():
        print(f"repo-audit: {root} is not a directory.", file=sys.stderr)
        return 1
    use_llm = os.environ.get("CLAUDE_MEMORY_REPO_AUDIT_LLM") == "1"
    repos = sorted(p for p in root.iterdir() if (p / ".git").exists())

    today = datetime.date.today().isoformat()
    header = "| repo | branch | triage | last commit |" + (" verdict |" if use_llm else "")
    sep = "|---|---|---|---|" + ("---|" if use_llm else "")
    rows = []
    for repo in repos:
        f = repo_facts(repo)
        age = "?" if f["age_days"] is None else f"{f['age_days']}d ago"
        row = f"| {repo.name} | {f['branch']} | {triage(f)} | {age} |"
        if use_llm:
            row += f" {llm_verdict(repo)} |"
        rows.append(row)

    body = f"""---
title: "Repo audit"
tags: [dashboard, repo-audit]
created: {today}
updated: {today}
---

# Repo audit — {today}

{len(repos)} repo(s) under `{root}`. Generated by `scripts/repo-audit.py`; overwritten each run.

{header}
{sep}
""" + "\n".join(rows) + "\n"

    if "--dry-run" in sys.argv:
        print(body)
        return 0
    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(body, encoding="utf-8")
    print(f"repo-audit: {len(repos)} repo(s) → {OUT_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
