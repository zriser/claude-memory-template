#!/usr/bin/env python3
"""
pickup.py — "where did we leave off?" across every active project.

Two kinds of open loop feed one ranked view:

  EXPLICIT  work/pickup/<slug>.md   written by /pickup save at the end of a
                                    session you mean to resume. Intent you
                                    stated — the strongest signal there is.
  AUTO      work/working/<slug>.md  the newest rolling scratchpad line flush.py
                                    already writes for every project touched.
                                    A weak signal, always labelled as such.

Every row is anchored to a `work/active/<stem>.md` project. That anchoring is
the point: flush.py lets the extractor invent a project name, so the same work
can land in workout-app.md / gym-dashboard.md / training-plan.md. Unanchored,
this view would reproduce that fragmentation instead of collapsing it.

Known drift that no string distance would connect goes in an optional alias
file, work/project-aliases.json: {"drifted-slug": "active-project-stem", ...}.

Commands:
    pickup.py                 ranked view of every open loop (default)
    pickup.py --count         one line for the SessionStart nudge, silent if 0
    pickup.py --slugs         valid anchors, for /pickup save to choose from
    pickup.py --clear <slug>  resume: drop the explicit pickup
    pickup.py --json          machine-readable, same ranking

Read-only except for --clear. Never writes a pickup: writing is the skill's
job, because "this needs picking up" is your intent and nothing can infer it.
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import json
import re
import sys
from pathlib import Path

VAULT = Path(__file__).resolve().parent.parent
ACTIVE_DIR = VAULT / "work" / "active"
WORKING_DIR = VAULT / "work" / "working"
PICKUP_DIR = VAULT / "work" / "pickup"

STALE_DAYS = 7
WORKING_LOOKBACK_DAYS = 21

# Slug drift flush.py's extractor has actually produced, mapped to the active
# project it belongs to. difflib catches near-misses (recipeapp → recipe-app);
# the alias file is for the ones no string distance would ever connect.
ALIASES_FILE = VAULT / "work" / "project-aliases.json"


def load_aliases(path: Path | None = None) -> dict[str, str]:
    """{drifted-slug: active-stem} from the optional alias file; {} on any error."""
    try:
        data = json.loads((path or ALIASES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


ALIASES = load_aliases()

LINE_RE = re.compile(r"^-\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s+—\s+(.*)$")


def _today() -> datetime.date:
    return datetime.date.today()


def active_stems() -> list[str]:
    if not ACTIVE_DIR.exists():
        return []
    return sorted(p.stem for p in ACTIVE_DIR.glob("*.md"))


def resolve_slug(name: str, stems: list[str]) -> str | None:
    """Map any project name onto an active project stem.

    exact → alias table → close string match. Returns None when nothing is
    close enough, which is how an archived or dead project drops out of the
    view rather than showing up as a phantom open loop.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    if not slug:
        return None
    if slug in stems:
        return slug
    aliased = ALIASES.get(slug)
    if aliased and aliased in stems:
        return aliased
    match = difflib.get_close_matches(slug, stems, n=1, cutoff=0.85)
    return match[0] if match else None


def _strip_frontmatter(text: str) -> tuple[dict, str]:
    meta: dict[str, str] = {}
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            for line in parts[1].splitlines():
                if ":" in line:
                    k, _, v = line.partition(":")
                    meta[k.strip()] = v.strip().strip('"')
            return meta, parts[2].strip()
    return meta, text.strip()


def _parse_date(value: str) -> datetime.date | None:
    if not value:
        return None
    try:
        return datetime.date.fromisoformat(value[:10])
    except ValueError:
        return None


def read_explicit(stems: list[str]) -> dict[str, dict]:
    """Explicit pickups, keyed by resolved active stem."""
    out: dict[str, dict] = {}
    if not PICKUP_DIR.exists():
        return out
    for path in PICKUP_DIR.glob("*.md"):
        # The folder's own docs are not an open loop.
        if path.stem.lower() == "readme" or path.name.startswith(("_", ".")):
            continue
        try:
            meta, body = _strip_frontmatter(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        slug = resolve_slug(meta.get("project") or path.stem, stems) or path.stem
        saved = _parse_date(meta.get("saved", "")) or datetime.date.fromtimestamp(
            path.stat().st_mtime
        )
        out[slug] = {
            "project": slug,
            "source": "explicit",
            "date": saved,
            "body": body,
            "path": str(path.relative_to(VAULT)),
            "branch": meta.get("branch", ""),
        }
    return out


def read_auto(stems: list[str], skip: set[str]) -> dict[str, dict]:
    """Newest working-note line per active project, for projects with no
    explicit pickup. Collapses every drifted slug onto its active stem and
    keeps the most recent line across all of them."""
    out: dict[str, dict] = {}
    if not WORKING_DIR.exists():
        return out
    cutoff = _today() - datetime.timedelta(days=WORKING_LOOKBACK_DAYS)
    for path in WORKING_DIR.glob("*.md"):
        slug = resolve_slug(path.stem, stems)
        if not slug or slug in skip:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        newest: tuple[datetime.date, str] | None = None
        for line in text.splitlines():
            m = LINE_RE.match(line.strip())
            if not m:
                continue
            d = _parse_date(m.group(1))
            if not d:
                continue
            if newest is None or d >= newest[0]:
                newest = (d, m.group(3).strip())
        if not newest or newest[0] < cutoff:
            continue
        prior = out.get(slug)
        if prior and prior["date"] >= newest[0]:
            continue
        out[slug] = {
            "project": slug,
            "source": "auto",
            "date": newest[0],
            "body": newest[1],
            "path": str(path.relative_to(VAULT)),
            "branch": "",
        }
    return out


def collect() -> list[dict]:
    stems = active_stems()
    explicit = read_explicit(stems)
    auto = read_auto(stems, skip=set(explicit))
    rows = list(explicit.values()) + list(auto.values())
    today = _today()
    for r in rows:
        r["age_days"] = (today - r["date"]).days
        r["stale"] = r["age_days"] > STALE_DAYS
    # Explicit intent first, then most recent.
    rows.sort(key=lambda r: (r["source"] != "explicit", -r["date"].toordinal()))
    return rows


def render(rows: list[dict]) -> str:
    if not rows:
        return (
            "No open pickups and no recent working notes.\n"
            "Nothing is mid-flight — start wherever you like."
        )
    explicit = [r for r in rows if r["source"] == "explicit"]
    auto = [r for r in rows if r["source"] == "auto"]
    out: list[str] = []

    if explicit:
        out.append("## Saved pickups — you asked to resume these")
        for r in explicit:
            flag = "  ⚠ stale" if r["stale"] else ""
            branch = f" · `{r['branch']}`" if r["branch"] else ""
            out.append(
                f"\n**{r['project']}** — saved {r['date']} "
                f"({r['age_days']}d ago){branch}{flag}"
            )
            for line in r["body"].splitlines():
                if line.strip():
                    out.append(f"  {line.rstrip()}")
        out.append("")

    if auto:
        out.append("## Recently touched — auto, from the rolling scratchpad")
        out.append("_Not a saved pickup: the last line flush.py wrote for that project._\n")
        for r in auto:
            flag = " ⚠" if r["stale"] else ""
            body = r["body"]
            if len(body) > 220:
                body = body[:217] + "..."
            out.append(f"- **{r['project']}** ({r['date']}, {r['age_days']}d){flag} — {body}")

    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="Where did we leave off?")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--count", action="store_true", help="one-line nudge; silent if none")
    g.add_argument("--slugs", action="store_true", help="valid project anchors")
    g.add_argument("--clear", metavar="SLUG", help="resume: drop that explicit pickup")
    g.add_argument("--json", action="store_true", help="machine-readable")
    args = ap.parse_args()

    if args.slugs:
        print("\n".join(active_stems()))
        return 0

    if args.clear:
        stems = active_stems()
        slug = resolve_slug(args.clear, stems) or args.clear
        hit = PICKUP_DIR / f"{slug}.md"
        if not hit.exists():
            # The note may sit under a drifted name (recipeapp.md) that
            # resolves to this project; read_explicit keys it by the stem.
            row = read_explicit(stems).get(slug)
            hit = VAULT / row["path"] if row else hit
        if not hit.exists():
            print(f"No saved pickup for '{slug}'.", file=sys.stderr)
            return 1
        hit.unlink()
        print(f"Cleared pickup for {slug}.")
        return 0

    if args.count:
        # Only explicit pickups are counted, so skip collect() entirely — it
        # walks every work/working file, and this runs on the SessionStart
        # critical path over drvfs.
        today = _today()
        explicit = read_explicit(active_stems()).values()
        n = len(explicit)
        if n:
            stale = sum(1 for r in explicit if (today - r["date"]).days > STALE_DAYS)
            tail = f" ({stale} stale)" if stale else ""
            print(
                f"{n} saved pickup{'s' if n != 1 else ''}{tail} — "
                f'ask "where did we leave off?" to resume.'
            )
        return 0

    rows = collect()

    if args.json:
        print(
            json.dumps(
                [{**r, "date": r["date"].isoformat()} for r in rows],
                indent=2,
            )
        )
        return 0

    print(render(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
