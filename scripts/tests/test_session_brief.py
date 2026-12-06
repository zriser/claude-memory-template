"""session-start.py: the SessionStart brief.

Pins the contract: alerts come first and are trimmed last, the drift alert is
collapsed to one line, the pickup count is a single line, the per-project
working notes appear only for the matching cwd, the whole output fits the byte
budget (trimming the least load-bearing sections first), a CLAUDE.md that
@imports MEMORY.md suppresses the head, and housekeeping prunes only what it
should.

Every test runs session-start.py as a subprocess inside a temp vault (its
VAULT is derived from the script's location). Synthetic notes only.

Run: python3 -m unittest discover -s scripts/tests
"""
from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _env  # noqa: E402

SCRIPTS = _env.SCRIPTS
ss = _env.load("session_start_t", "session-start.py")


class Vault:
    def __init__(self, name: str = "claude-memory"):
        self.root = Path(tempfile.mkdtemp(prefix="brief-test-"))
        self.vault = self.root / name
        (self.vault / "scripts").mkdir(parents=True)
        for s in ("session-start.py", "pickup.py"):
            shutil.copy(SCRIPTS / s, self.vault / "scripts" / s)
        self.write("MEMORY.md", "# Memory Index\n\n## Active Projects\n- [recipe-app](work/active/recipe-app.md) — demo\n")

    def write(self, rel: str, text: str) -> Path:
        p = self.vault / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def run(self, cwd: str = "/tmp/elsewhere", env: dict | None = None) -> str:
        e = {k: v for k, v in os.environ.items()
             if k not in ("CLAUDE_MEMORY_PIPELINE", "CLAUDE_MEMORY_WORKER")}
        e.update(env or {})
        proc = subprocess.run([sys.executable, str(self.vault / "scripts" / "session-start.py")],
                              input=json.dumps({"cwd": cwd, "source": "startup"}),
                              capture_output=True, text=True, timeout=60, env=e)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]

    def close(self):
        shutil.rmtree(self.root, ignore_errors=True)


class Brief(unittest.TestCase):
    def setUp(self):
        self.v = Vault()
        self.addCleanup(self.v.close)

    def test_basic_sections(self):
        self.v.write("brain/reference/structure-map.md",
                     "---\ntitle: map\n---\n# Structure Map\n- repos live in ~/code\n\n## Learned (auto)\n")
        self.v.write("work/active/recipe-app.md", "---\ntitle: recipe-app\n---\nStatus: building the importer\n")
        ctx = self.v.run()
        self.assertTrue(ctx.startswith("# Claude Memory Context"))
        for section in ("## Memory Index", "## Structure Map", "## Active Projects"):
            self.assertIn(section, ctx)
        self.assertIn("building the importer", ctx)

    def test_alerts_first_and_drift_collapsed(self):
        self.v.write("ALERT-capture-gap.md", "---\ntitle: gap\n---\n# Capture gap\n3 uncaptured transcripts\n")
        self.v.write("ALERT-vault-drift.md", "---\ntitle: drift\n---\n**Expired review-by:**\n- a\n- b\n"
                                             "**Index drift:**\n- c\n")
        ctx = self.v.run()
        body = ctx.split("\n\n", 1)[1]
        self.assertTrue(body.startswith("## ⚠ PIPELINE ALERTS"), body[:80])
        self.assertIn("3 uncaptured transcripts", ctx)
        self.assertIn("Vault drift: 3 issues (Expired review-by 2, Index drift 1)", ctx)
        self.assertNotIn("- a\n", ctx)

    def test_pickup_count_is_one_line(self):
        self.v.write("work/active/recipe-app.md", "---\ntitle: recipe-app\n---\nx\n")
        self.v.write("work/pickup/recipe-app.md",
                     f"---\nproject: recipe-app\nsaved: {datetime.date.today().isoformat()}T09:00\n---\n"
                     "**Resume point:** finish the importer\n")
        ctx = self.v.run()
        self.assertIn("## ⏩ Resume\n1 saved pickup — ask", ctx)
        self.assertNotIn("finish the importer", ctx)

    def test_working_notes_only_for_matching_cwd(self):
        self.v.write("work/working/recipe-app.md", "- 2026-01-10 10:00 — next: wire the parser\n")
        self.assertIn("wire the parser", self.v.run(cwd="/home/u/projects/Recipe_App"))
        self.assertNotIn("wire the parser", self.v.run(cwd="/home/u/projects/other"))

    def test_fits_budget_and_never_trims_alerts(self):
        alert = "IMPORTANT-ALERT-LINE " * 40
        self.v.write("ALERT-compile-failed.md", f"# Compile failed\n{alert}\n")
        for i in range(12):
            self.v.write(f"work/active/project-{i}.md", "---\ntitle: p\n---\n" + ("status text " * 60))
        today = datetime.date.today()
        for d in range(3):
            day = (today - datetime.timedelta(days=d)).isoformat()
            self.v.write(f"daily/{day}.md", "---\ncompiled: false\n---\n" + ("log line " * 400))
        ctx = self.v.run(env={"CLAUDE_MEMORY_CONTEXT_BUDGET": "4000"})
        header = len("# Claude Memory Context\n\n".encode())
        self.assertLessEqual(len(ctx.encode()) - header, 4000)
        self.assertIn(alert.strip(), ctx)
        self.assertIn("trimmed", ctx)

    def test_fit_budget_trim_order(self):
        sections = ["## ⚠ PIPELINE ALERTS\n" + "a" * 300, "## Memory Index\n" + "m" * 3000,
                    "## Active Projects\n" + "p" * 3000]
        out = ss._fit_budget(list(sections), budget=4000)
        self.assertLessEqual(len(out.encode()), 4000)
        self.assertIn("a" * 300, out)
        self.assertIn("m" * 3000, out)  # Active Projects goes first
        self.assertIn("## Active Projects", out)

    def test_omitted_line_never_longer_than_the_section(self):
        alert = "## ⚠ PIPELINE ALERTS\n" + "a" * 100
        tiny = "## Active Projects\nshort"
        budget = len(alert.encode()) + 3
        out = ss._fit_budget([alert, tiny], budget=budget)
        self.assertLessEqual(len(out.encode()), budget)
        self.assertNotIn("omitted", out)
        self.assertIn("a" * 100, out)

    def test_never_trimmed_sections_alone_over_budget(self):
        alert = "## ⚠ PIPELINE ALERTS\n" + "a" * 5000
        resume = "## ⏩ Resume\n" + "r" * 100
        out = ss._fit_budget([alert, resume, "## Vault Status\n" + "v" * 300], budget=1000)
        self.assertLessEqual(len(out.encode()), 1000)
        self.assertTrue(out.startswith("## ⚠ PIPELINE ALERTS"))
        self.assertIn("trimmed to fit", out)

    def test_multibyte_text_stays_within_budget(self):
        out = ss._fit_budget(["## ⚠ PIPELINE ALERTS\n" + "—" * 2000], budget=500)
        self.assertLessEqual(len(out.encode()), 500)
        out.encode("utf-8")  # still valid text

    def test_memory_import_suppresses_head(self):
        proj = self.v.root / "proj"
        proj.mkdir()
        (proj / "CLAUDE.md").write_text("@~/claude-memory/MEMORY.md\n")
        ctx = self.v.run(cwd=str(proj))
        self.assertIn("head injection skipped", ctx)
        # A prose mention in backticks is not an import.
        (proj / "CLAUDE.md").write_text("See `@~/claude-memory/MEMORY.md` for details.\n")
        self.assertNotIn("head injection skipped", self.v.run(cwd=str(proj)))

    def test_pipeline_session_is_silent(self):
        self.assertEqual(self.v.run(env={"CLAUDE_MEMORY_PIPELINE": "1"}), "")


GIT_IDENT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


class Housekeeping(unittest.TestCase):
    def setUp(self):
        self.v = Vault()
        self.addCleanup(self.v.close)
        self.old = time.time() - 90 * 86400
        self.done = self.v.write("daily/2025-01-01.md", "---\ncompiled: true\n---\nold\n")
        self.open = self.v.write("daily/2025-01-02.md", "---\ncompiled: false\n---\nold\n")
        self.backup = self.v.write("sessions/backup-20250101-000000.jsonl", "{}\n")
        self.age(self.done, self.open, self.backup)

    def age(self, *paths):
        for p in paths:
            os.utime(p, (self.old, self.old))

    def git(self, *args):
        r = subprocess.run(["git", "-C", str(self.v.vault), *args], capture_output=True,
                           text=True, env=dict(os.environ, **GIT_IDENT))
        self.assertEqual(r.returncode, 0, r.stderr)

    def commit_all(self):
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")

    def test_prunes_only_committed_compiled_logs_and_old_backups(self):
        self.commit_all()
        self.v.run()
        self.assertFalse(self.done.exists())
        self.assertTrue(self.open.exists())
        self.assertFalse(self.backup.exists())

    def test_never_deletes_outside_git(self):
        self.v.run()
        self.assertTrue(self.done.exists())
        self.assertFalse(self.backup.exists())  # backups are gitignored anyway

    def test_keeps_compiled_log_never_committed(self):
        self.commit_all()
        late = self.v.write("daily/2025-01-03.md", "---\ncompiled: true\n---\nnever committed\n")
        staged = self.v.write("daily/2025-01-04.md", "---\ncompiled: true\n---\nstaged only\n")
        self.git("add", "daily/2025-01-04.md")
        self.age(late, staged)
        self.v.run()
        self.assertTrue(late.exists())
        self.assertTrue(staged.exists())
        self.assertFalse(self.done.exists())

    def test_keeps_committed_log_with_local_changes(self):
        self.commit_all()
        self.done.write_text("---\ncompiled: true\n---\nold, plus an uncommitted edit\n")
        self.age(self.done)
        self.v.run()
        self.assertTrue(self.done.exists())

    def test_zero_disables_pruning(self):
        self.commit_all()
        self.v.run(env={"CLAUDE_MEMORY_PRUNE_DAILY_DAYS": "0", "CLAUDE_MEMORY_BACKUP_KEEP_DAYS": "0"})
        self.assertTrue(self.done.exists())
        self.assertTrue(self.backup.exists())

    def test_pipeline_session_does_no_housekeeping(self):
        self.commit_all()
        self.v.run(env={"CLAUDE_MEMORY_PIPELINE": "1"})
        self.assertTrue(self.done.exists())


if __name__ == "__main__":
    unittest.main()
