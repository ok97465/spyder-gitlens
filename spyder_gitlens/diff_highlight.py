"""Apply Spyder's active syntax colors to source in a diff document."""

from __future__ import annotations

# Standard library imports
import logging
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from itertools import accumulate
from os.path import splitext

# Third party imports
from pygments.lexer import Lexer
from pygments.token import Comment, Keyword, Name, Number, String
from qtpy.QtCore import QSizeF, QTimer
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
type TokenSpan = tuple[int, int, str]
type ProjectedLine = list[TextFormat] | list[TokenSpan]

_TOKEN_ROLES = (
    (Keyword, "keyword"),
    (Name.Builtin, "builtin"),
    (Comment, "comment"),
    (String, "string"),
    (Number, "number"),
)
_lexer_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gitlens-syntax")
_logger = logging.getLogger(__name__)


class _FormatProjection(QSyntaxHighlighter):
    """Apply source formats to the corresponding displayed rows."""

    def __init__(self, document: QTextDocument) -> None:
        self.rows: Sequence[ProjectedLine] = ()
        self.token_formats: dict[str, QTextCharFormat] = {}
        super().__init__(document)

    def highlightBlock(self, text: str) -> None:
        row = self.currentBlock().blockNumber()
        if row < len(self.rows):
            for start, length, format_ in self.rows[row]:
                if isinstance(format_, str):
                    format_ = self.token_formats[format_]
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
        self._padding = frozenset(
            row for row, number in enumerate(line_numbers) if number is None
        )
        document = editor.document()
        extension = splitext(filename)[1]
        language_name = (
            extension[1:]
            if extension
            else get_file_language(filename, document.toPlainText())
        )
        language = Language.find(name=language_name) or Language.find(
            extension=language_name
        )
        native = CodeEditor.LANGUAGES.get(language.name) if language else None
        highlighter = native[0] if native else sh.guess_pygments_highlighter(filename)
        self._native: sh.BaseSH | None = None
        self._source: QTextDocument | None = None
        self._projection: _FormatProjection | None = None
        self._timer: QTimer | None = None
        self._lexer: Lexer | None = None
        self._pending: Future[list[list[TokenSpan]]] | None = None
        self._lexer_text: str | None = None
        self._check_source = True
        self._live = not line_numbers
        self._change_color = change_color
        self._scheme = self._readable_scheme(scheme)

        if issubclass(highlighter, sh.PygmentsSH):
            self._lexer = highlighter._lexer
            self._projection = _FormatProjection(document)
            self._timer = QTimer(editor)
            self._timer.setSingleShot(True)
            self._timer.timeout.connect(self._refresh_lexer_projection)
            if self._live:
                document.contentsChange.connect(self._queue_update)
            self._timer.start(0)
        else:
            if self._padding:
                # Multiline syntax must see the source without diff alignment rows.
                self._source = QTextDocument(editor)
                self._source.setPlainText(
                    "\n".join(_source_lines(document.toRawText(), self._padding))
                )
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
            if self._live:
                self._editor.document().contentsChange.disconnect(self._queue_update)
            self._timer.stop()
            self._timer.deleteLater()
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None
        with suspend_document_layout(self._editor.document()):
            for highlighter in (self._native, self._projection):
                if highlighter is not None:
                    highlighter.setDocument(None)
                    highlighter.deleteLater()
        if self._source is not None:
            self._source.deleteLater()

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

        if self._native is not None:
            _rehighlight(self._native)
            if self._projection is not None:
                self._project_native_formats()
        else:
            self._projection.token_formats = _token_formats(
                self._scheme, self._editor.font()
            )
            if self._projection.rows:
                _rehighlight(self._projection)

    def _queue_update(self, position: int, removed: int, added: int) -> None:
        if removed or added:
            self._check_source = True
            self._timer.start(150)

    def _refresh_lexer_projection(self) -> None:
        if self._check_source:
            self._check_source = False
            text = self._editor.document().toRawText()
            # Qt also reports block formatting (diff alignment) as a change.
            if text != self._lexer_text:
                if self._pending is not None:
                    self._pending.cancel()
                self._lexer_text = text
                self._pending = _lexer_executor.submit(
                    _lex_spans, self._lexer, text, self._padding
                )

        if self._pending is None:
            return
        if not self._pending.done():
            self._timer.start(16)
            return

        finished, self._pending = self._pending, None
        try:
            formats = finished.result()
        except Exception:
            _logger.exception("Could not update Source Diff syntax highlighting")
        else:
            self._project(formats)

    def _project_native_formats(self) -> None:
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
        self._project(formats)

    def _project(self, formats: Sequence[ProjectedLine]) -> None:
        if self._padding:
            real_rows = iter(formats)
            formats = [
                [] if row in self._padding else next(real_rows)
                for row in range(self._editor.document().blockCount())
            ]
        self._projection.rows = formats
        _rehighlight(self._projection)


@contextmanager
def suspend_document_layout(document: QTextDocument) -> Iterator[None]:
    """Batch Qt document layout until the current changes are complete."""
    if not hasattr(document, "isLayoutEnabled"):
        # Qt versions before 6.4 skip layout when the page size is null.
        page_size = document.pageSize()
        document.setPageSize(QSizeF(0, 0))
        try:
            yield
        finally:
            document.setPageSize(page_size)
        return

    layout_enabled = document.isLayoutEnabled()
    if layout_enabled:
        document.setLayoutEnabled(False)
    try:
        yield
    finally:
        if layout_enabled:
            document.setLayoutEnabled(True)


def _rehighlight(highlighter: QSyntaxHighlighter) -> None:
    with suspend_document_layout(highlighter.document()):
        # Spyder's own rehighlight() expects a full CodeEditor.
        QSyntaxHighlighter.rehighlight(highlighter)


def _token_formats(scheme: ColorScheme, font: QFont) -> dict[str, QTextCharFormat]:
    formats = {}
    for _, role in _TOKEN_ROLES:
        color, bold, italic = scheme[role]
        format_ = QTextCharFormat()
        format_.setFont(font)
        format_.setForeground(QColor(color))
        if bold:
            format_.setFontWeight(QFont.Bold)
        format_.setFontItalic(italic)
        formats[role] = format_
    return formats


def _source_lines(text: str, padding: frozenset[int]) -> list[str]:
    lines = text.split("\u2029")
    if padding:
        return [line for row, line in enumerate(lines) if row not in padding]
    return lines


def _lex_spans(
    lexer: Lexer, text: str, padding: frozenset[int]
) -> list[list[TokenSpan]]:
    """Tokenize the full source while retaining its exact Qt text offsets."""
    lines = _source_lines(text, padding)
    rows: list[list[TokenSpan]] = [[] for _ in lines]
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
    roles = {}
    for start, token, value in lexer.get_tokens_unprocessed(source):
        # Some lexers report offsets relative to a nested token. Use the
        # previous end when it matches the actual source at this position.
        if start < previous_end or not source.startswith(value, start):
            if not source.startswith(value, previous_end):
                continue
            start = previous_end
        previous_end = start + len(value)
        if token not in roles:
            roles[token] = next(
                (role for category, role in _TOKEN_ROLES if token in category), None
            )
        role = roles[token]
        if role is None:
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
                rows[row].append((qt_start, qt_end - qt_start, role))
            row += 1
            column = 0
    return rows
