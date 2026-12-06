"""Disposable worker guard: a worker session's transcript never reaches daily/.

Workers started by an orchestrator read untrusted text (web pages, mail, other
agents' output). Capturing them would put that text into daily/, which every
later session re-reads. Three guards, each enough on its own: the
CLAUDE_MEMORY_WORKER env var, the [claude-memory-worker] sentinel that
session-start writes into the transcript, and an optional JSON registry.
A broken registry must never stop normal capture.

Run: python3 -m unittest discover -s scripts/tests   (synthetic data, temp dirs only)
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _env  # noqa: E402

flush = _env.load("flush_worker", "flush.py")
sweep = _env.load("sweep_worker", "sweep-agent-jobs.py")
gap = _env.load("gap_worker", "check-capture-gap.py")
import utils  # noqa: E402

SCRIPTS = _env.SCRIPTS
WORKER_ID = "11111111-2222-4333-8444-555555555555"
NORMAL_ID = "99999999-8888-4777-8666-555555555555"


def _hook_record(context: str) -> dict:
    """The shape Claude Code records for a SessionStart hook result."""
    stdout = json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                "additionalContext": context}})
    return {"parentUuid": None, "isSidechain": False, "type": "attachment",
            "attachment": {"type": "hook_success", "hookName": "SessionStart:startup",
                           "toolUseID": "x", "hookEvent": "SessionStart", "content": "",
                           "stdout": stdout, "stderr": "", "exitCode": 0,
                           "command": "python session-start.py", "durationMs": 5},
            "uuid": "u0", "timestamp": "2026-01-10T20:00:00Z", "sessionId": "s"}


def _turns(text: str = "hello") -> list[dict]:
    return [{"type": "user", "message": {"role": "user", "content": text}},
            {"type": "assistant", "message": {"role": "assistant",
                                              "content": [{"type": "text", "text": "x" * 12000}]}}]


class Fixtures(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="worker-guard-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.proj = self.tmp / "projects" / "-home-user-projects-x"
        self.proj.mkdir(parents=True)
        self.registry = self.tmp / "workers.json"
        utils._worker_ids_cache.clear()
        self.addCleanup(utils._worker_ids_cache.clear)
        p = mock.patch.object(utils, "WORKER_REGISTRY", self.registry)
        p.start()
        self.addCleanup(p.stop)

    def transcript(self, sid: str, records: list[dict], age_s: int = 3600) -> Path:
        path = self.proj / f"{sid}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        t = time.time() - age_s
        os.utime(path, (t, t))
        return path

    def worker_tx(self, sid=WORKER_ID) -> Path:
        ctx = "[claude-memory-worker] profile=reader: disposable worker; no vault context is injected."
        return self.transcript(sid, [_hook_record(ctx)] + _turns())

    def normal_tx(self, sid=NORMAL_ID) -> Path:
        return self.transcript(sid, [_hook_record("# Claude Memory Context\n\n## Active Projects")] + _turns())

    def write_registry(self, obj) -> None:
        self.registry.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")


class Literals(unittest.TestCase):
    def test_session_start_spells_the_same_names_as_utils(self):
        # session-start.py deliberately doesn't import utils; its copies must match.
        src = (SCRIPTS / "session-start.py").read_text(encoding="utf-8")
        for name in ("PIPELINE_ENV_VAR", "WORKER_ENV_VAR", "WORKER_SENTINEL"):
            m = re.search(rf'^{name} = "([^"]+)"', src, re.MULTILINE)
            self.assertIsNotNone(m, name)
            self.assertEqual(m.group(1), getattr(utils, name), name)


class Detection(Fixtures):
    def test_sentinel_in_hook_record(self):
        self.assertTrue(utils.has_worker_sentinel(self.worker_tx()))
        self.assertFalse(utils.has_worker_sentinel(self.normal_tx()))

    def test_sentinel_in_conversation_is_not_a_worker(self):
        # A normal session that reads session-start.py has the sentinel in a tool result.
        rec = {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t",
             "content": 'WORKER_SENTINEL = "[claude-memory-worker]"'}]}}
        tx = self.transcript(NORMAL_ID, [_hook_record("# Claude Memory Context")] + _turns() + [rec])
        self.assertFalse(utils.has_worker_sentinel(tx))
        self.assertFalse(utils.is_worker_transcript(tx))

    def test_registry_ids(self):
        self.write_registry({"workers": {"w1": {"state": "done", "session_id": WORKER_ID}},
                             "sessions": {"aaaa": {"job": "old"}}})
        self.assertEqual(utils.worker_session_ids(), {WORKER_ID, "aaaa"})
        tx = self.transcript(WORKER_ID, _turns())  # no sentinel: e.g. the hook timed out
        self.assertTrue(utils.is_worker_transcript(tx))

    def test_registry_missing_or_corrupt_reads_as_empty(self):
        self.assertEqual(utils.worker_session_ids(), set())
        self.write_registry("{not json")
        self.assertEqual(utils.worker_session_ids(), set())
        self.write_registry({"workers": "nope", "sessions": None})
        self.assertEqual(utils.worker_session_ids(), set())

    def test_corrupt_registry_fails_open_for_normal_closed_for_worker(self):
        self.write_registry("{not json")
        self.assertFalse(utils.is_worker_transcript(self.normal_tx()))
        self.assertTrue(utils.is_worker_transcript(self.worker_tx()))


class SessionStartHook(unittest.TestCase):
    def run_hook(self, extra_env: dict) -> str:
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_MEMORY_WORKER", "CLAUDE_MEMORY_PIPELINE")}
        env.update(extra_env)
        proc = subprocess.run([sys.executable, str(SCRIPTS / "session-start.py")],
                              input=json.dumps({"cwd": "/tmp", "source": "startup"}),
                              capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
        return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]

    def test_worker_gets_only_the_sentinel(self):
        ctx = self.run_hook({"CLAUDE_MEMORY_WORKER": "reader"})
        self.assertTrue(ctx.startswith("[claude-memory-worker] profile=reader:"))
        self.assertEqual(len(ctx.splitlines()), 1)
        self.assertNotIn("Claude Memory Context", ctx)

    def test_worker_profile_is_sanitized(self):
        ctx = self.run_hook({"CLAUDE_MEMORY_WORKER": "x\n## Injected"})
        self.assertEqual(len(ctx.splitlines()), 1)
        self.assertIn("profile=xInjected:", ctx)

    def test_pipeline_session_gets_nothing(self):
        self.assertEqual(self.run_hook({"CLAUDE_MEMORY_PIPELINE": "1"}), "")


class Flush(Fixtures):
    def run_flush(self, argv: list[str], env: dict) -> tuple[int, mock.Mock]:
        extract = mock.Mock(return_value=None)  # None → "extraction failed", exit 1
        base = {k: v for k, v in os.environ.items()
                if k not in ("CLAUDE_MEMORY_WORKER", "CLAUDE_MEMORY_PIPELINE")}
        with mock.patch.dict(os.environ, {**base, **env}, clear=True), \
                mock.patch.object(sys, "argv", ["flush.py", *argv]), \
                mock.patch.object(flush, "setup_logging"), \
                mock.patch.object(flush, "transcript_already_captured", return_value=False), \
                mock.patch.object(flush, "extract_knowledge", extract), \
                mock.patch("signal.alarm"):
            with self.assertRaises(SystemExit) as cm:
                flush.main()
        return cm.exception.code, extract

    def test_env_skips_before_anything(self):
        rc, extract = self.run_flush([str(self.normal_tx())], {"CLAUDE_MEMORY_WORKER": "reader"})
        self.assertEqual(rc, 0)
        extract.assert_not_called()

    def test_sentinel_transcript_skipped_without_env(self):
        rc, extract = self.run_flush([str(self.worker_tx())], {})
        self.assertEqual(rc, 0)
        extract.assert_not_called()

    def test_registry_transcript_skipped(self):
        self.write_registry({"workers": {}, "sessions": {NORMAL_ID: {"job": "w"}}})
        rc, extract = self.run_flush([str(self.normal_tx())], {})
        self.assertEqual(rc, 0)
        extract.assert_not_called()

    def test_normal_transcript_still_extracted_with_corrupt_registry(self):
        self.write_registry("{garbage")
        rc, extract = self.run_flush([str(self.normal_tx())], {})
        self.assertEqual(rc, 1)  # reached extraction (mocked to fail)
        extract.assert_called_once()


class SweepAndGap(Fixtures):
    def patched(self, mod):
        txs = [self.worker_tx(), self.normal_tx(), self.worker_tx(sid="22222222-2222-4222-8222-222222222222")]
        self.write_registry({"workers": {}, "sessions": {}})
        return mock.patch.multiple(mod, iter_transcripts=lambda: iter(txs),
                                   transcript_already_captured=lambda _m: False)

    def test_sweep_skips_workers(self):
        with self.patched(sweep):
            got = [Path(c[1]).stem for c in sweep.find_transcript_candidates()]
        self.assertEqual(got, [NORMAL_ID])

    def test_sweep_skips_registry_worker_jobs_too(self):
        jobs = self.tmp / "jobs" / "j1"
        jobs.mkdir(parents=True)
        tx = self.transcript(WORKER_ID, _turns())  # no sentinel, registry only
        (jobs / "state.json").write_text(json.dumps({"state": "done", "linkScanPath": str(tx),
                                                     "sessionId": WORKER_ID, "name": "w"}))
        self.write_registry({"workers": {"w": {"session_id": WORKER_ID}}})
        with mock.patch.multiple(sweep, JOBS_DIR=self.tmp / "jobs",
                                 transcript_already_captured=lambda _m: False):
            self.assertEqual(sweep.find_job_candidates(), [])

    def test_gap_check_does_not_flag_workers(self):
        day = time.localtime(time.time() - 3600)
        with self.patched(gap):
            got = [p.stem for p in gap.uncaptured_transcripts_on(
                datetime.date(day.tm_year, day.tm_mon, day.tm_mday))]
        self.assertEqual(got, [NORMAL_ID])


if __name__ == "__main__":
    unittest.main()
