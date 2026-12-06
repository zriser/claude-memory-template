"""check-vault-drift.py MEMORY.md budget: lines, bytes, and per-line length.

A line budget alone stays green while MEMORY.md more than doubles in bytes at a
constant 200 lines (entries packed into 2,000-char lines), so bytes and line
length are checked too.

Run: python3 -m unittest discover -s scripts/tests
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _env  # noqa: E402

drift = _env.load("vault_drift", "check-vault-drift.py")


class MemoryBudget(unittest.TestCase):
    def test_small_index_is_clean(self):
        self.assertEqual(drift.check_memory_budget("# Memory Index\n- [a](a.md) — hook\n"), [])

    def test_two_hundred_long_lines_trip_bytes_and_line_length_not_line_count(self):
        text = "\n".join("- " + "x" * 500 for _ in range(200))
        issues = drift.check_memory_budget(text)
        self.assertEqual(len(issues), 2, issues)
        self.assertIn("KB", issues[0])
        self.assertIn("200 line(s) over", issues[1])
        self.assertIn("+190 more", issues[1])

    def test_line_count_still_checked(self):
        issues = drift.check_memory_budget("- x\n" * (drift.MEMORY_LINE_BUDGET + 1))
        self.assertEqual(len(issues), 1)
        self.assertIn("lines (budget", issues[0])

    def test_limits(self):
        self.assertEqual(drift.MEMORY_BYTE_BUDGET, 40 * 1024)
        self.assertEqual(drift.MEMORY_LINE_MAX_CHARS, 400)


if __name__ == "__main__":
    unittest.main()
