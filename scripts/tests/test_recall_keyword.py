"""recall.py: the BM25 keyword leg works with no Ollama at all, and the semantic
leg reports its status honestly ("disabled" makes zero network calls).

Run: python3 -m unittest discover -s scripts/tests   (temp dirs, no network)
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _env  # noqa: E402

recall = _env.load("recall_kw", "recall.py")
ollama_client = _env.load("ollama_client_t", "ollama_client.py")


class KeywordLeg(unittest.TestCase):
    def setUp(self):
        self.vault = Path(tempfile.mkdtemp(prefix="recall-test-"))
        self.addCleanup(shutil.rmtree, self.vault, True)
        filler = " ".join(f"word{i}" for i in range(3000))
        self.notes = {
            "brain/concepts/port-forwarding.md": "# Port forwarding\nOpen a port on the router.\n",
            "brain/ops/support-desk.md": "# Support desk\n" + "support supported supporter " * 30,
            "work/archive/2025/ops-log.md": "# ops log\n" + ("backup job moved. " * 40) + filler,
            "brain/decisions/backup-move.md": "# Nightly backup jobs move to the NAS\nThe backup jobs run on the NAS.\n",
        }
        for rel, text in self.notes.items():
            p = self.vault / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        paths = [self.vault / r for r in self.notes]
        for p in (mock.patch.object(recall, "VAULT", self.vault),
                  mock.patch.object(recall, "_walk_notes", lambda: list(paths))):
            p.start()
            self.addCleanup(p.stop)

    def test_terms_match_at_word_start_only(self):
        # "port" must not match inside "support".
        self.assertEqual(recall.keyword_leg("port", 5), ["brain/concepts/port-forwarding.md"])

    def test_short_live_note_beats_long_archive_log(self):
        ranked = recall.keyword_leg("where do the backup jobs run", 5)
        self.assertEqual(ranked[0], "brain/decisions/backup-move.md")
        self.assertIn("work/archive/2025/ops-log.md", ranked)

    def test_no_terms_or_no_hits(self):
        self.assertEqual(recall.keyword_leg("the and for", 5), [])
        self.assertEqual(recall.keyword_leg("zebra", 5), [])

    def test_expired_note_is_flagged(self):
        p = self.vault / "brain/decisions/old.md"
        p.write_text('---\ntitle: "Old"\nvalid-until: 2020-01-01\n'
                     'superseded-by: "[[brain/decisions/backup-move]]"\n---\n# Old\n')
        info = recall.expiry_info("brain/decisions/old.md")
        self.assertIsNotNone(info)


class SemanticStatus(unittest.TestCase):
    def test_disabled_makes_no_call(self):
        with mock.patch.object(recall, "ollama_enabled", return_value=False), \
             mock.patch.object(recall, "embed") as embed:
            self.assertEqual(recall.semantic_leg("x", 4), ([], "disabled"))
        embed.assert_not_called()

    def test_unreachable_vs_no_match_vs_ok(self):
        with mock.patch.object(recall, "ollama_enabled", return_value=True):
            with mock.patch.object(recall, "embed", side_effect=recall.OllamaError("down")):
                self.assertEqual(recall.semantic_leg("x", 4), ([], "unreachable"))
            with mock.patch.object(recall, "embed", return_value=[0.0]), \
                 mock.patch.object(recall, "_topk", return_value=[("a.md", 0.3)]):
                self.assertEqual(recall.semantic_leg("x", 4), ([], "no-match"))
            with mock.patch.object(recall, "embed", return_value=[0.0]), \
                 mock.patch.object(recall, "_topk", return_value=[("a.md", 0.9)]):
                self.assertEqual(recall.semantic_leg("x", 4), (["a.md"], "ok"))


class OllamaOffByDefault(unittest.TestCase):
    """Off means no probe at all — flush calls this inside a wall-clock alarm."""

    def setUp(self):
        ollama_client._host_cache = None
        ollama_client._host_error = None
        self.addCleanup(setattr, ollama_client, "_host_cache", None)
        self.addCleanup(setattr, ollama_client, "_host_error", None)

    def test_unconfigured_raises_without_probing(self):
        with mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(ollama_client, "_probe") as probe:
            os.environ.pop("OLLAMA_HOST", None)
            os.environ.pop("CLAUDE_MEMORY_OLLAMA", None)
            self.assertFalse(ollama_client.enabled())
            with self.assertRaises(ollama_client.OllamaError):
                ollama_client.host()
            with self.assertRaises(ollama_client.OllamaError):
                ollama_client.host()  # cached failure
        probe.assert_not_called()

    def test_off_wins_over_host(self):
        with mock.patch.dict(os.environ, {"OLLAMA_HOST": "http://example.invalid:1",
                                          "CLAUDE_MEMORY_OLLAMA": "off"}):
            self.assertFalse(ollama_client.enabled())

    def test_explicit_host_is_authoritative(self):
        with mock.patch.dict(os.environ, {"OLLAMA_HOST": "http://example.invalid:1",
                                          "CLAUDE_MEMORY_OLLAMA": ""}), \
             mock.patch.object(ollama_client, "_probe", return_value=False) as probe:
            self.assertTrue(ollama_client.enabled())
            with self.assertRaises(ollama_client.OllamaError):
                ollama_client.host()
        self.assertEqual(probe.call_count, 1)


if __name__ == "__main__":
    unittest.main()
