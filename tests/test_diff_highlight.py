"""Exercise syntax formatting on the documents used in Source Diff."""

# Standard library imports
import os
import unittest
from collections.abc import Callable
from concurrent.futures import Future
from unittest.mock import patch

# Third party imports
from qtpy.QtGui import QColor, QImage, QPalette, QTextCursor
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication, QTextEdit, QWidget
from spyder.utils.palette import SpyderPalette
from spyder.utils.theme_manager import THEME_MANAGER

# Local imports
from spyder_gitlens.diff_colors import blend, contrast_ratio
from spyder_gitlens.diff_highlight import DiffHighlight, _lexer_executor
from spyder_gitlens.widgets import _DiffEditor


def formats(editor: QTextEdit, row: int) -> list[tuple[int, int, str]]:
    block = editor.document().findBlockByNumber(row)
    return [
        (run.start, run.length, run.format.foreground().color().name())
        for run in block.layout().formats()
    ]


class DiffHighlightTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])
        cls.dark = THEME_MANAGER.get_color_scheme("spyder_themes.spyder/dark")
        cls.light = THEME_MANAGER.get_color_scheme("spyder_themes.spyder/light")

    def wait_for(self, condition: Callable[[], bool]) -> None:
        for _ in range(100):
            if condition():
                return
            QTest.qWait(20)
        self.assertTrue(condition())

    def test_theme_colors_and_multiline_source_across_padding(self) -> None:
        editor = QTextEdit()
        editor.setPlainText("def sample():\n    value = 'first\\\n\nsecond'")
        highlight = DiffHighlight(editor, "sample.py", self.dark, (1, 2, None, 3))
        self.addCleanup(highlight.close)

        self.assertIn(
            (0, 3, QColor(self.dark["keyword"][0]).name()), formats(editor, 0)
        )
        self.assertEqual(formats(editor, 2), [])
        self.assertIn((0, 7, QColor(self.dark["string"][0]).name()), formats(editor, 3))

        highlight.set_color_scheme(self.light)

        self.assertIn(
            (0, 3, QColor(self.light["keyword"][0]).name()), formats(editor, 0)
        )
        self.assertEqual(
            editor.palette().color(QPalette.Base), QColor(self.light["background"])
        )

    def test_generic_lexer_keeps_offsets_and_highlights_live_edits(self) -> None:
        editor = QTextEdit()
        editor.setPlainText("\n// 🍑\nfunction sample() {}")
        highlight = DiffHighlight(editor, "sample.js", self.dark)
        self.addCleanup(highlight.close)
        keyword = QColor(self.dark["keyword"][0]).name()
        comment = QColor(self.dark["comment"][0]).name()

        self.wait_for(lambda: (0, 8, keyword) in formats(editor, 2))
        self.assertIn((0, 5, comment), formats(editor, 1))

        cursor = QTextCursor(editor.document())
        cursor.insertText("let value = 1;")

        self.wait_for(lambda: (0, 3, keyword) in formats(editor, 0))
        self.assertIn((0, 8, keyword), formats(editor, 2))

    def test_generic_lexer_discards_formats_from_an_older_source(self) -> None:
        editor = QTextEdit()
        editor.setPlainText("return 1;")
        older = Future()
        older.set_running_or_notify_cancel()
        newest = Future()
        with patch(
            "spyder_gitlens.diff_highlight._lexer_executor.submit",
            side_effect=(older, newest),
        ) as submit:
            highlight = DiffHighlight(editor, "sample.js", self.dark)
            self.addCleanup(highlight.close)
            submit.assert_not_called()
            self.wait_for(lambda: submit.call_count == 1)

            editor.setPlainText("const value = 1;")
            self.wait_for(lambda: submit.call_count == 2)
            older.set_result([[(0, 6, "keyword")]])
            keyword = QColor(self.dark["keyword"][0]).name()
            QTest.qWait(50)
            self.assertNotIn((0, 6, keyword), formats(editor, 0))

            newest.set_result([[(0, 5, "keyword")]])
            self.wait_for(lambda: (0, 5, keyword) in formats(editor, 0))

    def test_generic_lexer_ignores_spacing_but_tracks_same_length_edits(self) -> None:
        editor = QTextEdit()
        editor.setPlainText("return 1;")
        highlight = DiffHighlight(editor, "sample.js", self.dark)
        self.addCleanup(highlight.close)
        keyword = QColor(self.dark["keyword"][0]).name()
        self.wait_for(lambda: (0, 6, keyword) in formats(editor, 0))

        with patch(
            "spyder_gitlens.diff_highlight._lexer_executor.submit",
            wraps=_lexer_executor.submit,
        ) as submit:
            cursor = QTextCursor(editor.document())
            spacing = cursor.blockFormat()
            spacing.setTopMargin(24)
            cursor.setBlockFormat(spacing)
            QTest.qWait(250)
            submit.assert_not_called()

            cursor.select(QTextCursor.WordUnderCursor)
            cursor.insertText("typeof")
            self.wait_for(lambda: submit.call_count == 1)
            self.assertEqual(submit.call_args.args[-2], "typeof 1;")

    def test_changed_rows_follow_a_custom_scheme_over_the_application_style(
        self,
    ) -> None:
        parent = QWidget()
        parent.setStyleSheet("QTextEdit { background-color: #faefdd; }")
        editor = _DiffEditor(parent)
        editor.resize(300, 140)
        scheme = self.dark | {
            "background": "#262936",
            "sideareas": "#2d2e38",
            "comment": ("#43434f", False, True),
        }
        editor.set_rows(
            ["# changed", "# context", None],
            [1, 2, None],
            [0],
            change="addition",
            path="sample.py",
            scheme=scheme,
        )
        parent.show()
        self.addCleanup(parent.close)
        self.app.processEvents()

        rendered = editor.viewport().grab().toImage()
        rows = {row: (top, height) for row, top, height in editor.visible_lines()}

        def fill_at(image: QImage, row: int, right_margin: int = 10) -> QColor:
            top, height = rows[row]
            scale = image.devicePixelRatio()
            return image.pixelColor(
                image.width() - round(right_margin * scale),
                round((top + height / 2) * scale),
            )

        self.assertEqual(fill_at(rendered, 1), QColor(scheme["background"]))
        addition = QColor(SpyderPalette.COLOR_SUCCESS_2)
        self.assertEqual(
            fill_at(rendered, 0), blend(fill_at(rendered, 1), addition, 0.45)
        )
        gutter = editor._number_gutter
        rendered_gutter = gutter.grab().toImage()
        self.assertEqual(fill_at(rendered_gutter, 0, right_margin=1), gutter.mark_color)
        self.assertEqual(fill_at(rendered_gutter, 1, right_margin=1), gutter.background)
        for row in (0, 1):
            self.assertGreaterEqual(
                contrast_ratio(
                    QColor(formats(editor, row)[0][2]), fill_at(rendered, row)
                ),
                4.5,
            )
        self.assertTrue(editor.is_changed(0))
        self.assertFalse(editor.is_changed(1))
        self.assertEqual(editor.change_marker, "+")

        editor.set_color_scheme(self.light)
        self.app.processEvents()
        recolored = editor.viewport().grab().toImage()
        self.assertEqual(
            fill_at(recolored, 0),
            blend(QColor(self.light["background"]), addition, 0.45),
        )
        self.assertTrue(editor.is_changed(0))
        self.assertFalse(editor.is_changed(1))
        editor.clear_rows()
        self.assertFalse(editor.is_changed(0))
