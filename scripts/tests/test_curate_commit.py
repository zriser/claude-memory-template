"""curate.py commit_and_push: commits COMMIT_PATHS only (explicit pathspecs),
leaves anything a session staged by hand alone, pushes only with
CLAUDE_MEMORY_PUSH=1 and an `origin` that isn't the public template, and
--commit-only never pushes.

Run: python3 -m unittest discover -s scripts/tests   (temp git repos only)
"""
from __future__ import annotations

import datetime
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _env  # noqa: E402

SCRIPTS = _env.SCRIPTS
IDENT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def load(vault: Path):
    """curate.py imports the Agent SDK; exec just the commit helpers against `vault`."""
    src = (SCRIPTS / "curate.py").read_text(encoding="utf-8")
    start, end = src.index("def reap_stale_lock"), src.index("def main")
    ns = {"VAULT": vault, "subprocess": subprocess, "logging": logging, "datetime": datetime,
          "time": __import__("time"), "os": os}
    exec(compile(src[start:end], "curate.py", "exec"), ns)
    return ns


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                          env=dict(os.environ, **IDENT))


class CommitPaths(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="curate-commit-test-"))
        self.addCleanup(shutil.rmtree, self.repo, True)
        git(self.repo, "init", "-q")
        for d in ("wiki", "brain", "patterns", "mistakes", "daily", "work", "sessions", "other"):
            (self.repo / d).mkdir()
            (self.repo / d / "keep.md").write_text("x\n")
        (self.repo / "MEMORY.md").write_text("# Memory Index\n")
        git(self.repo, "add", "-A")
        assert git(self.repo, "commit", "-qm", "init").returncode == 0
        p = mock.patch.dict(os.environ, IDENT)
        p.start()
        self.addCleanup(p.stop)

    def committed_files(self):
        return set(git(self.repo, "show", "--name-only", "--format=", "HEAD").stdout.split())

    def test_pipeline_paths_committed_hand_staged_file_left_alone(self):
        (self.repo / "patterns" / "new.md").write_text("p\n")
        (self.repo / "mistakes" / "new.md").write_text("m\n")
        (self.repo / "other" / "hand.md").write_text("h\n")
        git(self.repo, "add", "other/hand.md")          # staged by a session, not ours
        load(self.repo)["commit_and_push"](push=False, label="nightly commit")
        self.assertEqual(self.committed_files(), {"patterns/new.md", "mistakes/new.md"})
        self.assertIn("vault: nightly commit", git(self.repo, "log", "-1", "--format=%s").stdout)
        self.assertIn("other/hand.md", git(self.repo, "diff", "--cached", "--name-only").stdout)

    def test_only_hand_staged_changes_means_no_commit(self):
        (self.repo / "other" / "hand.md").write_text("h\n")
        git(self.repo, "add", "other/hand.md")
        head = git(self.repo, "rev-parse", "HEAD").stdout
        load(self.repo)["commit_and_push"](push=False)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout, head)

    def _push_attempted(self, env: dict) -> bool:
        (self.repo / "brain" / "n.md").write_text("n\n")
        ns = load(self.repo)
        real_run = subprocess.run
        calls = []

        def spy(cmd, *a, **kw):
            calls.append(cmd)
            return real_run(cmd, *a, **kw)

        ns["subprocess"] = mock.Mock(wraps=subprocess, run=spy)
        with mock.patch.dict(os.environ, env):
            ns["commit_and_push"](push=True)
        return any(c[:2] == ["git", "push"] for c in calls)

    def _origin(self, name: str = "vault.git") -> None:
        base = Path(tempfile.mkdtemp(prefix="curate-remote-"))
        self.addCleanup(shutil.rmtree, base, True)
        bare = base / name
        bare.mkdir()
        git(bare, "init", "-q", "--bare")
        git(self.repo, "remote", "add", "origin", str(bare))

    def test_no_origin_means_no_push(self):
        self.assertFalse(self._push_attempted({"CLAUDE_MEMORY_PUSH": "1"}))

    def test_default_is_no_push_even_with_origin(self):
        self._origin()
        self.assertFalse(self._push_attempted({}))

    def test_push_opt_in_pushes(self):  # positive control for the tests around it
        self._origin()
        self.assertTrue(self._push_attempted({"CLAUDE_MEMORY_PUSH": "1"}))

    def test_pushes_to_origin_not_to_the_branch_upstream(self):
        self._origin()                                   # the private repo
        base = Path(tempfile.mkdtemp(prefix="curate-remote-"))
        self.addCleanup(shutil.rmtree, base, True)
        tmpl = base / "claude-memory-template.git"
        tmpl.mkdir()
        git(tmpl, "init", "-q", "--bare")
        git(self.repo, "remote", "add", "upstream", str(tmpl))
        branch = git(self.repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
        git(self.repo, "config", f"branch.{branch}.remote", "upstream")
        git(self.repo, "config", f"branch.{branch}.merge", f"refs/heads/{branch}")
        self.assertTrue(self._push_attempted({"CLAUDE_MEMORY_PUSH": "1"}))
        self.assertEqual(git(tmpl, "for-each-ref").stdout.strip(), "")
        origin = git(self.repo, "remote", "get-url", "origin").stdout.strip()
        self.assertIn(branch, git(Path(origin), "for-each-ref").stdout)

    def test_template_push_url_is_refused(self):
        self._origin()
        base = Path(tempfile.mkdtemp(prefix="curate-remote-"))
        self.addCleanup(shutil.rmtree, base, True)
        tmpl = base / "claude-memory-template.git"
        tmpl.mkdir()
        git(tmpl, "init", "-q", "--bare")
        git(self.repo, "remote", "set-url", "--push", "origin", str(tmpl))
        self.assertFalse(self._push_attempted({"CLAUDE_MEMORY_PUSH": "1"}))

    def test_never_pushes_to_the_public_template(self):
        self._origin("claude-memory-template.git")
        self.assertFalse(self._push_attempted({"CLAUDE_MEMORY_PUSH": "1"}))

    def test_commit_only_never_pushes(self):
        src = (SCRIPTS / "curate.py").read_text(encoding="utf-8")
        main = src[src.index("def main"):]
        block = main[main.index('"--commit-only"'):main.index("return 0", main.index('"--commit-only"'))]
        self.assertIn("push=False", block)


if __name__ == "__main__":
    unittest.main()
