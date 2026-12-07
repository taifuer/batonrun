import unittest

from batonrun.adapters.base import trim_messages
from batonrun.models import SessionMessage


class TestTranscriptBudget(unittest.TestCase):
    def test_clipping_fits_marker_and_newest_text_within_budget(self) -> None:
        marker = "...[earlier text truncated]\n"
        message = SessionMessage("assistant", "0123456789" * 25 + "完", "now", "final")
        for budget in (1, 7, len(marker), len(marker) + 1, 64, 120):
            with self.subTest(budget=budget):
                kept, truncated = trim_messages([message], max_chars=budget)
                self.assertTrue(truncated)
                self.assertEqual(len(kept), 1)
                if budget <= len(marker):
                    expected = message.text[-budget:]
                else:
                    expected = marker + message.text[-(budget - len(marker)):]
                self.assertEqual(kept[0], SessionMessage("assistant", expected, "now", "final"))

    def test_budget_counts_whitespace_in_messages_kept_intact(self) -> None:
        older = SessionMessage("assistant", "1234567890", "yesterday", "final")
        latest = SessionMessage("user", "  继续  ")
        kept, truncated = trim_messages([older, latest], max_chars=len(latest.text) + 2)
        self.assertTrue(truncated)
        self.assertEqual(kept, [SessionMessage("assistant", "90", "yesterday", "final"), latest])
        self.assertEqual(older.text, "1234567890")

    def test_exact_and_unlimited_budgets_keep_original_text(self) -> None:
        message = SessionMessage("user", "  保留换行\n")
        for budget in (len(message.text), 0):
            with self.subTest(budget=budget):
                self.assertEqual(trim_messages([message], max_chars=budget), ([message], False))

    def test_trailing_whitespace_cannot_crowd_out_clipped_content(self) -> None:
        for text, budget, expected in (("重要X  ", 1, "X"), ("Y" + " " * 120, 32, "Y")):
            with self.subTest(budget=budget):
                message = SessionMessage("user", text)
                self.assertEqual(trim_messages([message], max_chars=budget),
                                 ([SessionMessage("user", expected)], True))
                self.assertEqual(message.text, text)

    def test_budget_freed_by_trailing_whitespace_keeps_an_earlier_message(self) -> None:
        decision = SessionMessage("user", "earlier decision")
        padded = SessionMessage("assistant", "Y" + " " * 120)
        kept, truncated = trim_messages([decision, padded], max_chars=32)
        self.assertTrue(truncated)
        self.assertEqual(kept, [decision, SessionMessage("assistant", "Y")])
