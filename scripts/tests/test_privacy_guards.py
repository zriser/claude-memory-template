"""Both privacy guards: the git pre-commit check and the PreToolUse write guard.

BLOCK patterns refuse; WARN patterns advise and proceed. Neither guard may echo
a denylist value or the text that matched it: BLOCK patterns can be live
credential values, and guard output lands in session transcripts (which flush
reads) and, via curate.py, in sessions/curate.log.

The fake values below are assembled at runtime so this file never contains a
credential-shaped string itself.

Run: python3 -m unittest discover -s scripts/tests   (temp git repos only)
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _env  # noqa: E402

SCRIPTS = _env.SCRIPTS
GUARD = SCRIPTS / "precommit-pii-check.sh"
WRITE_GUARD = SCRIPTS / "pretooluse-pii-guard.py"
EXAMPLE = SCRIPTS.parent / ".pii-denylist.example"

SECRET = "zz" + "SECRET" + "zz9f3a1c77"       # a fake BLOCK value
DASHED = "--" + "zzDASHEDzz"                  # a BLOCK pattern starting with '-'
WARN_VALUE = "zz" + "WARNVALUE" + "zz4421"    # a fake WARN value
FAKE_KEY = "sk-" + "ant-" + "A" * 24          # matches the example's credential shape


def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, env=env)


class GuardRepo:
    """A throwaway repo with the real guard installed.

    With a denylist: line 2 = SECRET (BLOCK), line 3 = DASHED (BLOCK),
    line 5 = WARN_VALUE (WARN). Without one, only the tracked example."""

    def __init__(self, denylist: bool = True):
        self.repo = tempfile.mkdtemp(prefix="pii-guard-test-")
        git(self.repo, "init", "-q")
        Path(self.repo, ".git/hooks/pre-commit").symlink_to(GUARD)
        if denylist:
            Path(self.repo, ".pii-denylist").write_text(
                f"## BLOCK\n{SECRET}\n{DASHED}\n## WARN\n{WARN_VALUE}\n")
        else:
            shutil.copy(EXAMPLE, Path(self.repo, ".pii-denylist.example"))
        Path(self.repo, ".gitignore").write_text(".pii-denylist\n")
        git(self.repo, "add", ".gitignore")
        if not denylist:
            git(self.repo, "add", ".pii-denylist.example")
        assert git(self.repo, "commit", "-qm", "init").returncode == 0

    def stage(self, name, text):
        p = Path(self.repo, name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        git(self.repo, "add", name)

    def commit(self):
        return git(self.repo, "commit", "-m", "x")

    def close(self):
        shutil.rmtree(self.repo, ignore_errors=True)


class CommitGuard(unittest.TestCase):
    def setUp(self):
        self.g = GuardRepo()
        self.addCleanup(self.g.close)

    def test_block_refuses_without_echoing_value_or_line(self):
        self.g.stage("notes/a.md", f"harmless\nkey = {SECRET}\n")
        self.g.stage("b.md", "nothing here\n")
        r = self.g.commit()
        self.assertNotEqual(r.returncode, 0)
        out = r.stdout + r.stderr
        self.assertIn("BLOCKED", out)
        self.assertIn("pattern on .pii-denylist line 2: 1 staged line(s) in notes/a.md", out)
        self.assertNotIn(SECRET, out)
        self.assertNotIn("key =", out)
        self.assertNotIn("b.md", out)

    def test_dash_pattern_still_matches_and_is_not_echoed(self):
        self.g.stage("k.txt", f"x {DASHED} y\n")
        r = self.g.commit()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("line 3: 1 staged line(s) in k.txt", r.stderr)
        self.assertNotIn(DASHED, r.stderr)

    def test_warn_proceeds_without_echoing_value(self):
        self.g.stage("c.md", f"figure {WARN_VALUE}\n")
        r = self.g.commit()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("advisory", r.stderr)
        self.assertIn("line 5: 1 staged line(s) in c.md", r.stderr)
        self.assertNotIn(WARN_VALUE, r.stderr)

    def test_multiple_files_and_lines(self):
        self.g.stage("x.md", f"{SECRET}\n{SECRET} again\n")
        self.g.stage("y.md", f"{SECRET}\n")
        r = self.g.commit()
        self.assertIn("3 staged line(s) in x.md, y.md", r.stderr)
        self.assertNotIn(SECRET, r.stderr)

    def test_clean_commit_is_silent(self):
        self.g.stage("ok.md", "nothing sensitive\n")
        r = self.g.commit()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("PII guard", r.stderr)


class CommitGuardFreshClone(unittest.TestCase):
    """No real .pii-denylist yet: the tracked example's credential shapes still apply."""

    def test_example_shapes_block_a_key(self):
        g = GuardRepo(denylist=False)
        self.addCleanup(g.close)
        g.stage("note.md", f"token: {FAKE_KEY}\n")
        r = g.commit()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pattern on .pii-denylist.example line", r.stderr)
        self.assertNotIn(FAKE_KEY, r.stderr)


class WriteGuard(unittest.TestCase):
    """pretooluse-pii-guard.py, run as Claude Code runs it: payload on stdin."""

    def setUp(self):
        self.vault = Path(tempfile.mkdtemp(prefix="write-guard-test-"))
        self.addCleanup(shutil.rmtree, self.vault, True)
        (self.vault / "scripts").mkdir()
        shutil.copy(WRITE_GUARD, self.vault / "scripts" / WRITE_GUARD.name)
        (self.vault / ".pii-denylist").write_text(f"## BLOCK\n{SECRET}\n## WARN\n{WARN_VALUE}\n")

    def run_guard(self, file_path: str, content: str) -> str:
        payload = {"tool_name": "Write", "tool_input": {"file_path": file_path, "content": content}}
        proc = subprocess.run([sys.executable, str(self.vault / "scripts" / WRITE_GUARD.name)],
                              input=json.dumps(payload), capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_block_denies_without_echo(self):
        out = self.run_guard(str(self.vault / "brain" / "n.md"), f"key {SECRET}")
        decision = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn(".pii-denylist line 2", decision["permissionDecisionReason"])
        self.assertNotIn(SECRET, out)

    def test_warn_advises_without_echo(self):
        out = self.run_guard(str(self.vault / "brain" / "n.md"), f"figure {WARN_VALUE}")
        self.assertIn("advisory", json.loads(out)["systemMessage"])
        self.assertNotIn(WARN_VALUE, out)

    def test_outside_vault_and_clean_writes_pass_silently(self):
        self.assertEqual(self.run_guard("/tmp/elsewhere.md", f"key {SECRET}"), "")
        self.assertEqual(self.run_guard(str(self.vault / "brain" / "n.md"), "nothing here"), "")

    def test_falls_back_to_the_example(self):
        (self.vault / ".pii-denylist").unlink()
        shutil.copy(EXAMPLE, self.vault / ".pii-denylist.example")
        out = self.run_guard(str(self.vault / "daily" / "d.md"), f"token {FAKE_KEY}")
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertNotIn(FAKE_KEY, out)


def _load_safe_commit_stderr():
    """curate.py imports the Agent SDK; pull out just the function under test."""
    src = (SCRIPTS / "curate.py").read_text(encoding="utf-8")
    start = src.index("_SAFE_STDERR_PREFIXES")
    end = src.index("# What the pipeline commits")
    ns: dict = {}
    exec(compile(src[start:end], "curate.py", "exec"), ns)
    return ns["safe_commit_stderr"]


class CurateLog(unittest.TestCase):
    def test_unsafe_lines_are_dropped(self):
        safe = _load_safe_commit_stderr()
        stderr = ("── PII guard: BLOCKED — credential shape in staged additions ──\n"
                  "pattern on .pii-denylist line 2: 1 staged line(s) in notes/a.md\n"
                  f"pattern: {SECRET}\n"            # a hook that echoes would look like this
                  f"  + 2:key = {SECRET}\n"
                  "Move the value to ~/.secrets/ and commit a pointer to it instead.\n")
        out = safe(stderr)
        self.assertNotIn(SECRET, out)
        self.assertIn("line 2: 1 staged line(s) in notes/a.md", out)
        self.assertIn("2 other stderr line(s) not logged", out)

    def test_real_guard_output_round_trip(self):
        safe = _load_safe_commit_stderr()
        g = GuardRepo()
        self.addCleanup(g.close)
        g.stage("a.md", f"{SECRET}\n")
        out = safe(g.commit().stderr)
        self.assertIn("pattern on .pii-denylist line 2", out)
        self.assertNotIn(SECRET, out)


if __name__ == "__main__":
    unittest.main()
