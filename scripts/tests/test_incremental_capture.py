"""Incremental capture: a captured session that keeps going gets its later
part captured too.

A long-lived session idles 30+ minutes early in its life, the sweep flushes it,
and without offsets the `**source:**` marker would hide everything after that
from daily/ for good. These tests pin the fix: flush records how far it read,
the sweep re-picks a transcript that has grown with real conversation, and a
continuation flush reads only the new part.

Run: python3 -m unittest discover -s scripts/tests   (synthetic data, temp dirs only)
"""
from __future__ import annotations

import datetime
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _env  # noqa: E402  (must come before any script import)

flush = _env.load("flush_incr", "flush.py")
sweep = _env.load("sweep_incr", "sweep-agent-jobs.py")
capoff = _env.load("capture_offset_incr", "capture-offset.py")
import utils  # noqa: E402


def _turn(role: str, text: str, ts: str = "2026-12-01T12:00:00Z") -> str:
    return json.dumps(
        {"type": role, "timestamp": ts, "message": {"role": role, "content": [{"type": "text", "text": text}]}}
    )


def _tool_result(ts: str = "2026-12-01T12:00:00Z", size: int = 200) -> str:
    return json.dumps(
        {
            "type": "user",
            "timestamp": ts,
            "message": {"role": "user", "content": [{"type": "tool_result", "content": "x" * size}]},
        }
    )


class OffsetStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Path(self.tmp.name) / "state" / "offsets.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip_and_missing(self):
        self.assertIsNone(utils.captured_offset("a.jsonl", self.f))
        utils.record_captured_offset("a.jsonl", 10, 1234, self.f)
        self.assertEqual(utils.captured_offset("a.jsonl", self.f), {"lines": 10, "bytes": 1234, "probed": 0})
        self.assertIsNone(utils.captured_offset("b.jsonl", self.f))

    def test_never_moves_backwards(self):
        utils.record_captured_offset("a.jsonl", 10, 1234, self.f)
        utils.record_captured_offset("a.jsonl", 5, 600, self.f)
        self.assertEqual(utils.captured_offset("a.jsonl", self.f)["lines"], 10)

    def test_corrupt_file_reads_as_empty(self):
        self.f.parent.mkdir(parents=True)
        self.f.write_text("{not json", encoding="utf-8")
        self.assertIsNone(utils.captured_offset("a.jsonl", self.f))
        utils.record_captured_offset("a.jsonl", 3, 30, self.f)  # recovers
        self.assertEqual(utils.captured_offset("a.jsonl", self.f)["lines"], 3)


class ExtentAndSlice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Path(self.tmp.name) / "s.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_partial_last_line_is_not_counted(self):
        full = _turn("user", "first") + "\n" + _turn("assistant", "second") + "\n"
        self.p.write_text(full + '{"type": "user", "mess', encoding="utf-8")
        lines, nbytes = flush.transcript_extent(str(self.p))
        self.assertEqual(lines, 2)
        self.assertEqual(nbytes, len(full.encode()))

    def test_unterminated_complete_last_line_counts(self):
        one = _turn("user", "single line, no newline")
        self.p.write_text(one, encoding="utf-8")
        self.assertEqual(flush.transcript_extent(str(self.p)), (1, len(one.encode())))
        self.assertIn("single line", flush.load_transcript(str(self.p), 0, 1))

    def test_slice_reads_only_new_lines(self):
        rows = [_turn("user", "old question"), _turn("assistant", "old answer"),
                _turn("user", "garden layout"), _turn("assistant", "here are three versions")]
        self.p.write_text("\n".join(rows) + "\n", encoding="utf-8")
        text = flush.load_transcript(str(self.p), start_line=2, end_line=4)
        self.assertIn("garden layout", text)
        self.assertNotIn("old question", text)

    def test_continuation_window_cuts_to_fit_and_keeps_the_start(self):
        rows = [_turn("user", "already captured")] + [_turn("user", f"chunk{i} " + "z" * 400) for i in range(10)]
        self.p.write_text("\n".join(rows) + "\n", encoding="utf-8")
        end, nbytes = flush.continuation_window(str(self.p), 1, 11, max_chars=1000)
        self.assertEqual(end, 3)  # two ~415-char turns fit in 1000, a third doesn't
        self.assertEqual(nbytes, len(("\n".join(rows[:3]) + "\n").encode()))
        text = flush.load_transcript(str(self.p), 1, end)
        self.assertIn("chunk0", text)
        self.assertNotIn("chunk2", text)
        # Everything fits: the window is the whole range.
        self.assertEqual(flush.continuation_window(str(self.p), 1, 11, max_chars=10**6)[0], 11)

    def test_has_conversation_from_byte_offset(self):
        head = _turn("user", "early chat") + "\n"
        self.p.write_text(head + _tool_result() + "\n" + _tool_result() + "\n", encoding="utf-8")
        self.assertTrue(utils.has_conversation(self.p))
        # After the offset there are only tool results: no conversation.
        self.assertFalse(utils.has_conversation(self.p, start_byte=len(head.encode())))
        with open(self.p, "a", encoding="utf-8") as f:
            f.write(_turn("assistant", "later reply") + "\n")
        self.assertTrue(utils.has_conversation(self.p, start_byte=len(head.encode())))


class SweepCandidates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Path(self.tmp.name) / "long-session.jsonl"
        self.head = _turn("user", "morning check-in") + "\n" + _tool_result(size=20_000) + "\n"
        self.p.write_text(self.head, encoding="utf-8")
        old = time.time() - 2 * 3600  # idle, inside lookback
        os.utime(self.p, (old, old))

    def tearDown(self):
        self.tmp.cleanup()

    def _grow(self, *rows: str):
        with open(self.p, "a", encoding="utf-8") as f:
            for r in rows:
                f.write(r + "\n")
        old = time.time() - 2 * 3600
        os.utime(self.p, (old, old))

    def _candidates(self, captured: bool, offset: dict | None):
        with mock.patch.object(sweep, "iter_transcripts", return_value=[self.p]), \
             mock.patch.object(sweep, "is_pipeline_transcript", return_value=False), \
             mock.patch.object(sweep, "is_worker_transcript", return_value=False), \
             mock.patch.object(sweep, "transcript_already_captured", return_value=captured), \
             mock.patch.object(sweep, "captured_offset", return_value=offset):
            return [c[1] for c in sweep.find_transcript_candidates()]

    def test_uncaptured_is_a_candidate(self):
        self.assertEqual(self._candidates(False, None), [str(self.p)])

    def test_captured_without_offset_stays_skipped(self):
        self._grow(*[_turn("user", "x" * 1000)] * 150)
        self.assertEqual(self._candidates(True, None), [])

    def test_captured_and_grown_with_conversation_is_a_candidate(self):
        off = {"lines": 2, "bytes": len(self.head.encode())}
        self._grow(_turn("user", "help me split the budget"), _tool_result(size=120_000))
        self.assertEqual(self._candidates(True, off), [str(self.p)])

    def test_grown_with_only_tool_output_is_skipped(self):
        off = {"lines": 2, "bytes": len(self.head.encode())}
        self._grow(_tool_result(size=120_000))
        self.assertEqual(self._candidates(True, off), [])

    def test_small_growth_is_skipped(self):
        off = {"lines": 2, "bytes": len(self.head.encode())}
        self._grow(_turn("user", "short follow-up"))
        self.assertEqual(self._candidates(True, off), [])


class FlushContinuation(unittest.TestCase):
    """flush.main on a captured transcript with an offset reads only the tail,
    marks the log entry as a continuation and advances the offset."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.p = d / "long-session.jsonl"
        rows = [_turn("user", "morning check-in"), _turn("assistant", "notes read"),
                _turn("user", "help me split the budget into categories " + "y" * 600),
                _turn("assistant", "three versions; I'd pick the middle one")]
        self.p.write_text("\n".join(rows) + "\n", encoding="utf-8")
        self.offsets = d / "offsets.json"
        self.lock = d / "flush.lock"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, captured: bool, offset_lines: int | None, write_ok: bool = True,
             offset_bytes: int = 1):
        if offset_lines is not None:
            utils.record_captured_offset(self.p.name, offset_lines, offset_bytes, self.offsets)
        seen = {}

        def fake_extract(transcript, **kw):
            seen["transcript"] = transcript
            return {"decisions": [], "patterns": []}

        def fake_write(knowledge, date, path, continued_from=None):
            seen["continued_from"] = continued_from
            return (Path(self.tmp.name) / "daily.md") if write_ok else None

        off = lambda name, path=None: utils.captured_offset(name, self.offsets)  # noqa: E731
        rec = lambda name, l, b, path=None: utils.record_captured_offset(name, l, b, self.offsets)  # noqa: E731
        probe = lambda name, b, path=None: utils.record_capture_probe(name, b, self.offsets)  # noqa: E731
        with mock.patch.object(sys, "argv", ["flush.py", str(self.p)]), \
             mock.patch.object(flush, "setup_logging"), \
             mock.patch.object(flush, "is_pipeline_transcript", return_value=False), \
             mock.patch.object(flush, "is_worker_transcript", return_value=False), \
             mock.patch.object(flush, "transcript_already_captured", return_value=captured), \
             mock.patch.object(flush, "captured_offset", side_effect=off), \
             mock.patch.object(flush, "record_captured_offset", side_effect=rec), \
             mock.patch.object(flush, "record_capture_probe", side_effect=probe), \
             mock.patch.object(flush, "extract_knowledge", side_effect=fake_extract), \
             mock.patch.object(flush, "write_daily_log", side_effect=fake_write), \
             mock.patch.object(flush, "write_working_notes"), \
             mock.patch.object(flush, "maybe_trigger_compile"), \
             mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(flush.PIPELINE_ENV_VAR, None)
            os.environ.pop(flush.WORKER_ENV_VAR, None)
            code = 0
            try:
                flush.main()
            except SystemExit as e:
                code = e.code or 0
            os.environ.pop(flush.PIPELINE_ENV_VAR, None)
        return code, seen

    def test_first_capture_records_offset(self):
        code, seen = self._run(captured=False, offset_lines=None)
        self.assertEqual(code, 0)
        self.assertIn("morning check-in", seen["transcript"])
        self.assertIsNone(seen["continued_from"])
        self.assertEqual(utils.captured_offset(self.p.name, self.offsets)["lines"], 4)

    def test_continuation_reads_only_the_tail(self):
        code, seen = self._run(captured=True, offset_lines=2)
        self.assertEqual(code, 0)
        self.assertTrue(seen["transcript"].startswith("[CONTINUATION"))
        self.assertIn("split the budget", seen["transcript"])
        self.assertNotIn("morning check-in", seen["transcript"])
        self.assertEqual(seen["continued_from"], 2)
        self.assertEqual(utils.captured_offset(self.p.name, self.offsets)["lines"], 4)

    def test_captured_without_offset_is_skipped(self):
        code, seen = self._run(captured=True, offset_lines=None)
        self.assertEqual(code, 0)
        self.assertNotIn("transcript", seen)

    def test_nothing_new_is_skipped(self):
        code, seen = self._run(captured=True, offset_lines=4)
        self.assertEqual(code, 0)
        self.assertNotIn("transcript", seen)

    def test_tiny_continuation_is_skipped_and_offset_kept(self):
        with open(self.p, "a", encoding="utf-8") as f:
            f.write(_turn("user", "ok") + "\n")
        code, seen = self._run(captured=True, offset_lines=4)
        self.assertEqual(code, 0)
        self.assertNotIn("transcript", seen)
        self.assertEqual(utils.captured_offset(self.p.name, self.offsets)["lines"], 4)


    def test_skipped_daily_write_keeps_offset_and_exits_nonzero(self):
        code, seen = self._run(captured=True, offset_lines=2, write_ok=False)
        self.assertEqual(code, 1)
        self.assertIn("transcript", seen)  # it did try
        self.assertEqual(utils.captured_offset(self.p.name, self.offsets)["lines"], 2)

    def test_tiny_continuation_probe_stops_the_sweep_repicking_it(self):
        head = self.p.read_bytes()
        with open(self.p, "a", encoding="utf-8") as f:
            f.write(_tool_result(size=150_000) + "\n" + _turn("user", "ok") + "\n")
        code, seen = self._run(captured=True, offset_lines=4, offset_bytes=len(head))
        self.assertEqual(code, 0)
        self.assertNotIn("transcript", seen)
        off = utils.captured_offset(self.p.name, self.offsets)
        self.assertEqual(off["lines"], 4)  # capture offset unchanged
        self.assertEqual(off["probed"], self.p.stat().st_size)

        def candidates():
            old = time.time() - 2 * 3600
            os.utime(self.p, (old, old))
            with mock.patch.object(sweep, "iter_transcripts", return_value=[self.p]), \
                 mock.patch.object(sweep, "is_pipeline_transcript", return_value=False), \
                 mock.patch.object(sweep, "is_worker_transcript", return_value=False), \
                 mock.patch.object(sweep, "transcript_already_captured", return_value=True), \
                 mock.patch.object(sweep, "captured_offset",
                                   side_effect=lambda n: utils.captured_offset(n, self.offsets)):
                return sweep.find_transcript_candidates()

        # 150 KB past the capture offset, but nothing new past the probe.
        self.assertEqual(candidates(), [])
        # Real growth after the probe brings it back.
        with open(self.p, "a", encoding="utf-8") as f:
            f.write(_turn("user", "new question " + "q" * 600) + "\n" + _tool_result(size=110_000) + "\n")
        self.assertEqual(len(candidates()), 1)


class BackfillHelper(unittest.TestCase):
    def test_offset_at_finds_first_line_at_or_after(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.jsonl"
            rows = [_turn("user", "a", "2026-12-01T10:00:00Z"), _turn("user", "b", "2026-12-01T11:05:00Z"),
                    _turn("user", "c", "2026-12-01T17:02:00Z")]
            p.write_text("\n".join(rows) + "\n", encoding="utf-8")
            at = datetime.datetime(2026, 12, 1, 11, 2, tzinfo=datetime.timezone.utc)
            line, nbytes = capoff.offset_at(p, at)
            self.assertEqual(line, 1)
            self.assertEqual(nbytes, len((rows[0] + "\n").encode()))


if __name__ == "__main__":
    unittest.main()
