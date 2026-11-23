"""Apply Spyder's active syntax colors to source in a diff document."""

from __future__ import annotations

# Standard library imports
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from itertools import accumulate

# Third party imports
from pygments.lexer import Lexer
from pygments.token import Comment, Keyword, Name, Number, String
from qtpy.QtCore import QTimer
from qtpy.QtGui import (
    QColor,
    QFont,
    QPalette,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextDocument,
)
from qtpy.QtWidgets import QTextEdit
from spyder.config.manager import CONF
from spyder.plugins.editor.utils.editor import get_file_language
from spyder.plugins.editor.widgets.codeeditor import CodeEditor
from spyder.plugins.languageservices.api.languages import Language
from spyder.utils import syntaxhighlighters as sh
from spyder.utils.palette import SpyderPalette
from spyder.utils.theme_manager import THEME_MANAGER

# Local imports
from spyder_gitlens.diff_colors import blend, readable_foreground

type ColorScheme = dict[str, str | tuple[str, bool, bool]]
type TextFormat = tuple[int, int, QTextCharFormat]


class _FormatProjection(QSyntaxHighlighter):
    """Apply source formats to the corresponding displayed rows."""

    def __init__(self, document: QTextDocument) -> None:
        self.rows: list[list[TextFormat]] = []
        super().__init__(document)

    def highlightBlock(self, text: str) -> None:
        row = self.currentBlock().blockNumber()
        if row < len(self.rows):
            for start, length, format_ in self.rows[row]:
                self.setFormat(start, length, format_)


class DiffHighlight:
    """Highlight a source editor with optional alignment padding rows."""

    def __init__(
        self,
        editor: QTextEdit,
        filename: str,
        scheme: ColorScheme | None,
        line_numbers: Sequence[int | None] = (),
        *,
        change_color: str | None = None,
    ) -> None:
        self._editor = editor
        self._padding = {
            row for row, number in enumerate(line_numbers) if number is None
        }
        document = editor.document()
        extension = get_file_language(filename, document.toPlainText())
        language = Language.find(name=extension) or Language.find(extension=extension)
        native = CodeEditor.LANGUAGES.get(language.name) if language else None
        highlighter = native[0] if native else sh.guess_pygments_highlighter(filename)
        self._native: sh.BaseSH | None = None
        self._source: QTextDocument | None = None
        self._projection: _FormatProjection | None = None
        self._timer: QTimer | None = None
        self._lexer: Lexer | None = None
        self._change_color = change_color
        self._scheme = self._readable_scheme(scheme)

        if issubclass(highlighter, sh.PygmentsSH):
            self._lexer = highlighter._lexer
            self._projection = _FormatProjection(document)
            if not line_numbers:
                self._timer = QTimer(editor)
                self._timer.setSingleShot(True)
                self._timer.setInterval(150)
                self._timer.timeout.connect(self._update_projection)
                document.contentsChange.connect(self._queue_update)
        else:
            if self._padding:
                # Multiline syntax must see the source without diff alignment rows.
                self._source = QTextDocument(editor)
                self._projection = _FormatProjection(document)
            self._native = highlighter(
                self._source if self._source is not None else document,
                editor.font(),
                self._scheme,
            )
        self._apply_scheme()

    def set_color_scheme(self, scheme: ColorScheme | None) -> None:
        """Recolor the current document when Spyder's scheme changes."""
        self._scheme = self._readable_scheme(scheme)
        if self._native is not None:
            self._native.set_color_scheme(self._scheme)
        self._apply_scheme()

    def close(self) -> None:
        """Detach the formats and release anything connected to the editor."""
        if self._timer is not None:
            self._editor.document().contentsChange.disconnect(self._queue_update)
            self._timer.stop()
            self._timer.deleteLater()
        if self._native is not None:
            self._native.setDocument(None)
            self._native.deleteLater()
        if self._source is not None:
            self._source.deleteLater()
        if self._projection is not None:
            self._projection.setDocument(None)
            self._projection.deleteLater()

    def _readable_scheme(self, scheme: ColorScheme | None) -> ColorScheme:
        if scheme is None:
            scheme = THEME_MANAGER.get_color_scheme(CONF.get("appearance", "selected"))
        base = QColor(scheme["background"])
        self.gutter_background = QColor(scheme["sideareas"])
        self.changed_background = (
            blend(base, QColor(self._change_color), 0.45)
            if self._change_color is not None
            else base
        )
        return {
            name: (
                (
                    readable_foreground(
                        QColor(value[0]), base, self.changed_background
                    ).name(),
                    value[1],
                    value[2],
                )
                if isinstance(value, tuple)
                else value
            )
            for name, value in scheme.items()
        }

    def _apply_scheme(self) -> None:
        base = QColor(self._scheme["background"])
        foreground = QColor(self._scheme["normal"][0])
        selection = readable_foreground(
            QColor(SpyderPalette.COLOR_ACCENT_2),
            base,
            self.changed_background,
            minimum_contrast=1.35,
        )
        selected_text = readable_foreground(
            QColor(SpyderPalette.COLOR_TEXT_1), selection
        )
        palette = self._editor.palette()
        palette.setColor(QPalette.Base, base)
        palette.setColor(QPalette.Text, foreground)
        palette.setColor(QPalette.Highlight, selection)
        palette.setColor(QPalette.HighlightedText, selected_text)
        self._editor.setPalette(palette)
        # Spyder's application stylesheet can otherwise override the editor palette.
        self._editor.setStyleSheet(
            f"""QTextEdit {{
                background-color: {base.name()};
                color: {foreground.name()};
                selection-background-color: {selection.name()};
                selection-color: {selected_text.name()};
            }}"""
        )
        if self._projection is not None:
            self._update_projection()
        elif self._native is not None:
            # Spyder's override expects a full CodeEditor. Qt can rehighlight
            # directly here because this document uses its own undo history.
            QSyntaxHighlighter.rehighlight(self._native)

    def _queue_update(self, position: int, removed: int, added: int) -> None:
        if (removed or added) and self._timer is not None:
            self._timer.start()

    def _update_projection(self) -> None:
        document = self._editor.document()
        lines = []
        block = document.firstBlock()
        while block.isValid():
            if block.blockNumber() not in self._padding:
                lines.append(block.text())
            block = block.next()
        if self._lexer is not None:
            formats = _lex_formats(
                self._lexer, lines, self._scheme, self._editor.font()
            )
        else:
            self._source.setPlainText("\n".join(lines))
            QSyntaxHighlighter.rehighlight(self._native)
            formats = []
            block = self._source.firstBlock()
            while block.isValid():
                formats.append(
                    [
                        (run.start, run.length, QTextCharFormat(run.format))
                        for run in block.layout().formats()
                    ]
                )
                block = block.next()
        real_rows = iter(formats)
        self._projection.rows = [
            [] if row in self._padding else next(real_rows)
            for row in range(document.blockCount())
        ]
        self._projection.rehighlight()


def _lex_formats(
    lexer: Lexer, lines: list[str], scheme: ColorScheme, font: QFont
) -> list[list[TextFormat]]:
    """Tokenize the full source while retaining its exact Qt text offsets."""
    formats = {}
    for token, role in (
        (Keyword, "keyword"),
        (Name.Builtin, "builtin"),
        (Comment, "comment"),
        (String, "string"),
        (Number, "number"),
    ):
        color, bold, italic = scheme[role]
        format_ = QTextCharFormat()
        format_.setFont(font)
        format_.setForeground(QColor(color))
        if bold:
            format_.setFontWeight(QFont.Bold)
        format_.setFontItalic(italic)
        formats[token] = format_

    rows: list[list[TextFormat]] = [[] for _ in lines]
    starts = tuple(accumulate((len(line) + 1 for line in lines), initial=0))
    astral = [
        (
            ()
            if line.isascii()
            else tuple(i for i, char in enumerate(line) if ord(char) > 0xFFFF)
        )
        for line in lines
    ]
    # Pygments' get_tokens() can strip leading empty lines. The raw lexer
    # positions preserve those lines and Qt counts non-BMP characters twice.
    source = "\n".join(lines) + "\n"
    previous_end = 0
    for start, token, value in lexer.get_tokens_unprocessed(source):
        # Some lexers report offsets relative to a nested token. Use the
        # previous end when it matches the actual source at this position.
        if start < previous_end or not source.startswith(value, start):
            if not source.startswith(value, previous_end):
                continue
            start = previous_end
        previous_end = start + len(value)
        format_ = next(
            (fmt for category, fmt in formats.items() if token in category), None
        )
        if format_ is None:
            continue
        row = bisect_right(starts, start) - 1
        column = start - starts[row]
        for part in value.split("\n"):
            if row >= len(lines):
                break
            if part:
                end = column + len(part)
                qt_start = column + bisect_left(astral[row], column)
                qt_end = end + bisect_left(astral[row], end)
                rows[row].append((qt_start, qt_end - qt_start, format_))
            row += 1
            column = 0
    return rows
