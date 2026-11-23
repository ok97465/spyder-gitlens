"""Exercise syntax formatting on the documents used in Source Diff."""

# Standard library imports
import os
import unittest

# Third party imports
from qtpy.QtGui import QColor, QImage, QPalette, QTextCursor
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication, QTextEdit, QWidget
from spyder.utils.palette import SpyderPalette
from spyder.utils.theme_manager import THEME_MANAGER

# Local imports
from spyder_gitlens.diff_colors import blend, contrast_ratio
from spyder_gitlens.diff_highlight import DiffHighlight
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

        self.assertIn((0, 5, comment), formats(editor, 1))
        self.assertIn((0, 8, keyword), formats(editor, 2))

        cursor = QTextCursor(editor.document())
        cursor.insertText("let value = 1;")
        QTest.qWait(250)

        self.assertIn((0, 3, keyword), formats(editor, 0))
        self.assertIn((0, 8, keyword), formats(editor, 2))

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
        self.assertEqual(editor.changed_rows, {0})
        self.assertEqual(editor.change_marker, "+")

        editor.set_color_scheme(self.light)
        self.app.processEvents()
        recolored = editor.viewport().grab().toImage()
        self.assertEqual(
            fill_at(recolored, 0),
            blend(QColor(self.light["background"]), addition, 0.45),
        )
        self.assertEqual(editor.changed_rows, {0})
        editor.clear_rows()
        self.assertFalse(editor.changed_rows)
