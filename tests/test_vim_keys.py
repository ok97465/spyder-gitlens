"""Exercise Vim mode transitions and line boundaries with Qt key events."""

# Standard library imports
import os
import sys
import unittest

# Third party imports
from qtpy.QtCore import Qt
from qtpy.QtGui import QTextCursor
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication, QWidget

# Local imports
from spyder_gitlens.vim_keys import VimRegister
from spyder_gitlens.vim_search import VimSearchPattern
from spyder_gitlens.widgets import _VimDiffEditor


class VimKeysTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        parent = QWidget()
        self.addCleanup(parent.deleteLater)
        self.editor = _VimDiffEditor(parent, VimRegister(), VimSearchPattern())

    def load_text(self, text: str) -> None:
        self.editor.set_edit_text(text, "sample.py", None, ())
        self.editor.setReadOnly(False)
        self.editor.moveCursor(QTextCursor.Start)

    def test_escape_returns_from_insert_to_the_last_inserted_character(self) -> None:
        self.load_text("word\n")
        QTest.keyClicks(self.editor, "iAB")
        QTest.keyClick(self.editor, Qt.Key_Escape)
        QTest.keyClicks(self.editor, "x")
        self.assertEqual(self.editor.raw_text(), "Aword\n")
        QTest.keyClicks(self.editor, "2u")
        self.assertEqual(self.editor.raw_text(), "word\n")

    def test_switching_visual_modes_preserves_the_start_of_selection(self) -> None:
        self.load_text("alpha\nbeta\ngamma\n")
        QTest.keyClicks(self.editor, "vjV")
        self.assertEqual(
            self.editor.textCursor().selectedText(), "alpha\u2029beta\u2029"
        )
        QTest.keyClicks(self.editor, "v")
        self.assertEqual(self.editor.textCursor().selectedText(), "alpha\u2029b")

    def test_visual_end_of_file_selection_retains_the_final_newline(self) -> None:
        self.load_text("first\nlast\n")
        QTest.keyClicks(self.editor, "Gv$d")
        self.assertEqual(self.editor.raw_text(), "first\n\n")

    def test_counted_line_motions_use_file_line_boundaries(self) -> None:
        self.load_text("line\n  second\n   \nlast\n")
        QTest.keyClicks(self.editor, "2$")
        cursor = self.editor.textCursor()
        self.assertEqual((cursor.blockNumber(), cursor.positionInBlock()), (1, 7))
        QTest.keyClicks(self.editor, "99G")
        self.assertEqual(self.editor.textCursor().blockNumber(), 3)
        QTest.keyClicks(self.editor, "3gg0^")
        cursor = self.editor.textCursor()
        self.assertEqual((cursor.blockNumber(), cursor.positionInBlock()), (2, 2))

    def test_vim_page_keys_scroll_the_view_and_move_the_caret(self) -> None:
        parent = self.editor.parentWidget()
        parent.resize(400, 280)
        self.editor.resize(parent.size())
        parent.show()
        original = "    sample text\n" * 120
        self.load_text(original)
        self.app.processEvents()
        QTest.keyClicks(self.editor, "7l")
        viewport_height = self.editor.viewport().height()
        scroll = self.editor.verticalScrollBar()
        control = Qt.ControlModifier
        if sys.platform == "darwin" and not self.app.testAttribute(
            Qt.AA_MacDontSwapCtrlAndMeta
        ):
            control = Qt.MetaModifier

        QTest.keyClick(self.editor, Qt.Key_D, control)
        self.assertEqual(scroll.value(), viewport_height // 2)
        half_page_row = self.editor.textCursor().blockNumber()
        self.assertGreater(half_page_row, 0)

        QTest.keyClick(self.editor, Qt.Key_F, control)
        self.assertEqual(scroll.value(), viewport_height // 2 + viewport_height)
        self.assertGreater(self.editor.textCursor().blockNumber(), half_page_row)
        self.assertEqual(self.editor.textCursor().positionInBlock(), 7)

        QTest.keyClick(self.editor, Qt.Key_B, control)
        self.assertEqual(scroll.value(), viewport_height // 2)
        self.assertLessEqual(
            abs(self.editor.textCursor().blockNumber() - half_page_row), 1
        )
        QTest.keyClick(self.editor, Qt.Key_U, control)
        self.assertEqual(scroll.value(), scroll.minimum())
        self.assertLessEqual(self.editor.textCursor().blockNumber(), 1)
        self.assertEqual(self.editor.raw_text(), original)

        QTest.keyClicks(self.editor, "G")
        QTest.keyClick(self.editor, Qt.Key_D, control)
        self.assertEqual(self.editor.textCursor().blockNumber(), 119)
