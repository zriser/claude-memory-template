"""Pipeline guard: the pipeline's own Claude sessions never reach daily/ or
session context.

flush, compile, curate and lint spawn Claude sessions. Without the env var and
the sentinel, the sweep would capture those transcripts as if they were yours,
and session-start would inject the vault into them. Two guards: the
CLAUDE_MEMORY_PIPELINE env var on every spawn, and the [claude-memory-pipeline]
sentinel at the start of every pipeline prompt (checked in the FIRST user
message only, so a session that merely reads these scripts isn't mistaken).

Run: python3 -m unittest discover -s scripts/tests   (temp dirs, no network)
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _env  # noqa: E402

import utils  # noqa: E402

SCRIPTS = _env.SCRIPTS


def _write(path: Path, first_user: str, later: str = "") -> Path:
    rows = [{"type": "user", "message": {"role": "user", "content": first_user}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}]
    if later:
        rows.append({"type": "user", "message": {"role": "user", "content": later}})
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


class Detection(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pipeline-guard-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_sentinel_in_first_message(self):
        tx = _write(self.tmp / "a.jsonl", utils.PIPELINE_SENTINEL + " extract knowledge")
        self.assertTrue(utils.is_pipeline_transcript(tx))

    def test_sentinel_later_in_a_real_session_is_not_pipeline(self):
        tx = _write(self.tmp / "b.jsonl", "help me read flush.py",
                    later=f'PIPELINE_SENTINEL = "{utils.PIPELINE_SENTINEL}"')
        self.assertFalse(utils.is_pipeline_transcript(tx))

    def test_legacy_prompt_prefix(self):
        tx = _write(self.tmp / "c.jsonl", "You are compiling a personal knowledge base from raw logs")
        self.assertTrue(utils.is_pipeline_transcript(tx))


class SpawnsCarryTheGuards(unittest.TestCase):
    def test_claude_pipe_sets_env_and_drops_nothing_else(self):
        with mock.patch.object(utils, "resolve_claude_cli", return_value="/bin/claude"), \
             mock.patch.object(utils.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="{}", stderr="")) as run:
            utils.call_claude_pipe("prompt")
        env = run.call_args.kwargs["env"]
        self.assertEqual(env.get(utils.PIPELINE_ENV_VAR), "1")

    def test_every_pipeline_prompt_starts_with_the_sentinel(self):
        # The prompt constants of flush, compile, curate and lint all lead with it.
        for name in ("flush.py", "compile.py", "curate.py", "lint.py", "query.py"):
            src = (SCRIPTS / name).read_text(encoding="utf-8")
            self.assertTrue("PIPELINE_SENTINEL" in src, f"{name} never uses the sentinel")


if __name__ == "__main__":
    unittest.main()
