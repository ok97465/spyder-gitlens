"""Exercise Vim search results across text edits and failed searches."""

# Standard library imports
import os
import unittest
from unittest.mock import patch

# Third party imports
from qtpy.QtCore import QRegularExpression
from qtpy.QtWidgets import QApplication, QTextEdit

# Local imports
from spyder_gitlens.vim_search import VimSearch, VimSearchPattern


class VimSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def test_search_that_times_out_keeps_previous_pattern(self) -> None:
        editor = QTextEdit("start\nfirst\nsecond\nfirst")
        shared = VimSearchPattern()
        search = VimSearch(editor, shared=shared)
        self.assertTrue(search.submit("first", backward=True))

        with patch("spyder_gitlens.vim_search.monotonic", side_effect=(0, 1)):
            self.assertFalse(search.submit("second"))
        self.assertIn("matching limit", search.message)

        other_editor = QTextEdit(editor.toPlainText())
        repeat = VimSearch(other_editor, shared=shared)
        self.assertTrue(repeat.repeat(reverse=False, position=0))
        self.assertEqual(repeat.match, (19, 24))

    def test_cancel_after_edit_cannot_restore_stale_highlights(self) -> None:
        editor = QTextEdit("first\nsecond\nfirst")
        search = VimSearch(editor)
        self.assertTrue(search.submit("first"))
        self.assertTrue(search.preview("second", backward=False, position=0, count=1))

        editor.setPlainText("start\nfirst")
        self.assertEqual(search.matches, ())
        search.restore()
        self.assertEqual(search.matches, ())
        self.assertIsNone(search.match)
        search.refresh(position=0)
        self.assertEqual(search.matches, ((6, 11),))

    def test_regex_cannot_select_half_of_a_surrogate_pair(self) -> None:
        if not QRegularExpression(r"\C").isValid():
            self.skipTest("Qt's regex engine rejects code-unit matching")
        editor = QTextEdit("🙂xy")
        search = VimSearch(editor)

        self.assertTrue(search.submit(r"\C"))
        self.assertEqual(search.matches, ((2, 3), (3, 4)))
        self.assertEqual(search.match, (2, 3))
