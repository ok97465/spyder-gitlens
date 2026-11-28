"""The Source Diff pane and shared file display helpers."""

from __future__ import annotations

# Standard library imports
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from html import escape
from itertools import groupby, pairwise, zip_longest
from operator import itemgetter
from typing import TYPE_CHECKING, Literal, cast

# Third party imports
from qtpy.QtCore import QEvent, QPoint, QRect, Qt, QTimer, Signal
from qtpy.QtGui import (
    QColor,
    QFont,
    QImage,
    QInputMethodEvent,
    QPainter,
    QPalette,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
)
from qtpy.QtWidgets import (
    QApplication,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from spyder.api.fonts import SpyderFontsMixin, SpyderFontType
from spyder.api.translations import _
from spyder.api.widgets.main_widget import PluginMainWidget
from spyder.config.manager import CONF
from spyder.utils.palette import SpyderPalette
from spyder.widgets.tabs import BaseTabs

# Local imports
from spyder_gitlens.diff_colors import contrast_ratio, readable_foreground
from spyder_gitlens.diff_highlight import DiffHighlight
from spyder_gitlens.git import CONFLICT_CODES, DraftHunks, GitError, draft_hunks
from spyder_gitlens.vim_keys import VimKeys, VimRegister
from spyder_gitlens.vim_search import Match, VimSearch, VimSearchPattern

try:
    # Third party imports
    from spyder_okvim.utils.key_helpers import latin_command_key
except ImportError:
    latin_command_key = None

if TYPE_CHECKING:
    # Standard library imports
    from collections.abc import Iterator

    # Third party imports
    from qtpy.QtCore import QObject
    from qtpy.QtGui import (
        QFocusEvent,
        QKeyEvent,
        QMouseEvent,
        QPaintEvent,
        QResizeEvent,
        QWheelEvent,
    )
    from qtpy.QtWidgets import QScrollBar
    from spyder.api.plugins import SpyderPluginV2

    # Local imports
    from spyder_gitlens.diff_highlight import ColorScheme
    from spyder_gitlens.git import Change, DiffComparison, DiffRow


# These controls sit over the tree and diff surfaces, separate from the theme's
# primary buttons. Pair their foreground with their own background in each state.
ACTION_BUTTON_STYLE = f"""
    QToolButton {{
        color: {SpyderPalette.COLOR_TEXT_1};
        background-color: {SpyderPalette.COLOR_BACKGROUND_2};
    }}
    QToolButton:enabled:hover {{
        background-color: {SpyderPalette.COLOR_BACKGROUND_3};
    }}
    QToolButton:enabled:pressed {{
        background-color: {SpyderPalette.COLOR_BACKGROUND_1};
    }}
    QToolButton:disabled {{
        color: {SpyderPalette.COLOR_TEXT_2};
        background-color: {SpyderPalette.COLOR_BACKGROUND_1};
        border-color: {SpyderPalette.COLOR_BACKGROUND_4};
    }}
"""

_CHANGE_MARKS = {
    "addition": ("+", "SUCCESS"),
    "deletion": ("−", "ERROR"),
}
_DRAFT_DIFF_WORKER = ThreadPoolExecutor(max_workers=1)
type Spacers = tuple[int, int, dict[int, int]]
_CHANGE_STATUS_LABELS = {
    "A": _("Added"),
    "C": _("Copied"),
    "D": _("Deleted"),
    "M": _("Modified"),
    "R": _("Renamed"),
    "T": _("Type changed"),
    "U": _("Unmerged"),
    "X": _("Unknown"),
    "?": _("Untracked"),
}


def _single_line(value: str) -> str:
    """Display unusual Git paths without breaking a row's layout."""
    return (
        value.encode("utf-8", errors="backslashreplace")
        .decode("utf-8")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def display_path(change: Change) -> str:
    """Show the file path, including the source path of a rename or copy."""
    path = _single_line(change.path)
    if change.old_path is None:
        return path
    return f"{_single_line(change.old_path)} → {path}"


def change_status_label(code: str) -> str:
    """Describe a Git change in the Changes and Graph panes."""
    status = "U" if code in CONFLICT_CODES else code
    return _CHANGE_STATUS_LABELS.get(status, _("Unknown status"))


def _alignment_spacers(positions: Sequence[int], row_count: int) -> Spacers:
    top = positions[0] if positions else 0
    bottom = max(0, row_count - 1 - (positions[-1] if positions else 0))
    gaps = {
        number: current - previous - 1
        for number, (previous, current) in enumerate(pairwise(positions), start=1)
        if current > previous + 1
    }
    return top, bottom, gaps


class _DiffLineNumbers(QWidget):
    """Paint file line numbers and noninteractive change markers."""

    def __init__(self, editor: _DiffEditor) -> None:
        super().__init__(editor)
        self.editor = editor
        self.background = QColor()
        self.number_color = QColor()
        self.mark_color = QColor()
        self.active_number_color = QColor()

    def set_colors(self, background: QColor, accents: Sequence[str]) -> None:
        self.background = background
        self.number_color = readable_foreground(
            QColor(
                getattr(
                    SpyderPalette,
                    "COLOR_EDITOR_LINE_NUMBER",
                    SpyderPalette.COLOR_TEXT_3,
                )
            ),
            background,
        )
        self.active_number_color = readable_foreground(
            self.editor.palette().color(QPalette.Text), background
        )
        if accents:
            accent = max(
                map(QColor, accents),
                key=lambda color: contrast_ratio(color, background),
            )
            self.mark_color = readable_foreground(accent, background)
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        if self.background.isValid():
            painter.fillRect(event.rect(), self.background)
        font = self.editor.font()
        bold_font = QFont(font)
        bold_font.setBold(True)
        active = self.editor.active_row()
        for row, top, height in self.editor.visible_lines():
            number = self.editor.line_number(row)
            if number is None:
                continue
            if self.editor.is_changed(row):
                painter.fillRect(self.width() - 3, top, 3, height, self.mark_color)
                painter.setFont(bold_font)
                painter.setPen(self.mark_color)
                painter.drawText(
                    0,
                    top,
                    self.editor.marker_width,
                    height,
                    Qt.AlignCenter,
                    self.editor.change_marker,
                )
            painter.setFont(bold_font if row == active else font)
            painter.setPen(
                self.active_number_color if row == active else self.number_color
            )
            painter.drawText(
                0,
                top,
                self.width() - 4,
                height,
                Qt.AlignRight | Qt.AlignVCenter,
                str(number),
            )


class _DiffEditor(QTextEdit):
    """Show file contents with line numbers and optional changed rows."""

    sig_viewport_changed = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.line_numbers: list[int | None] = []
        self._change_ranges: list[tuple[QTextCursor, QTextCursor]] = []
        self._spacers: dict[int, int] = {}
        self.change_marker = ""
        self.marker_width = 0
        self._change_colors: tuple[str, ...] = ()
        self._highlight: DiffHighlight | None = None
        self._editing = False
        self._line_height = 0
        self._number_gutter = _DiffLineNumbers(self)
        self.setAcceptRichText(False)
        self.setLineWrapMode(QTextEdit.NoWrap)
        self.setFont(SpyderFontsMixin.get_font(SpyderFontType.Monospace))
        super().setReadOnly(True)
        # Reserve equal horizontal-scrollbar space when only one side has long lines.
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.verticalScrollBar().valueChanged.connect(self._position_numbers)
        self.document().blockCountChanged.connect(self._resize_gutter)
        self.cursorPositionChanged.connect(self._number_gutter.update)

    def set_rows(
        self,
        lines: Sequence[str | None],
        numbers: list[int | None],
        changed_lines: Sequence[int] = (),
        *,
        change: Literal["addition", "deletion"] | None = None,
        path: str,
        scheme: ColorScheme | None,
    ) -> None:
        """Fill the read-only editor with source text and any padding rows."""
        self.clear_rows()
        self.document().setUndoRedoEnabled(False)
        self.line_numbers = numbers
        self.setPlainText(
            "\n".join(
                (line or "")
                .replace("\r", "\\r")
                .replace("\u2028", "\\u2028")
                .replace("\u2029", "\\u2029")
                for line in lines
            )
        )

        self._set_line_height()
        self._set_change_marks(change, changed_lines)
        self._highlight_source(path, scheme)

    def set_edit_text(
        self,
        text: str,
        path: str,
        scheme: ColorScheme | None,
        rows: Sequence[DiffRow],
    ) -> list[int]:
        """Load the file's text with alignment spacing outside the text buffer."""
        self.clear_rows()
        self._editing = True
        document = self.document()
        document.setUndoRedoEnabled(False)
        self.setPlainText(text)
        self._set_line_height()
        positions = []
        changed_lines = []
        for position, row in enumerate(rows):
            if row.current_number is not None:
                if row.hunk_index is not None:
                    changed_lines.append(len(positions))
                positions.append(position)
        self._set_change_marks("addition", changed_lines)
        if positions:
            row_count = len(rows)
            if document.blockCount() > len(positions):
                # Put the empty block after a final newline below any deleted lines.
                positions.append(row_count)
                row_count += 1
            self.set_spacers(*_alignment_spacers(positions, row_count))
        document.setUndoRedoEnabled(True)
        document.setModified(False)
        self._highlight_source(path, scheme)
        return changed_lines

    def _set_line_height(self) -> None:
        cursor = QTextCursor(self.document())
        cursor.select(QTextCursor.Document)
        block_format = QTextBlockFormat()
        # Font fallback for Unicode can give the two sides different natural line heights.
        self._line_height = round(self.fontMetrics().lineSpacing() * 1.2)
        fixed_height = QTextBlockFormat.FixedHeight
        block_format.setLineHeight(
            self._line_height, getattr(fixed_height, "value", fixed_height)
        )
        cursor.mergeBlockFormat(block_format)

    def set_spacers(self, top: int, bottom: int, gaps: dict[int, int]) -> None:
        """Lay out empty rows outside the original source text."""
        document = self.document()
        root = document.rootFrame()
        frame_format = root.frameFormat()
        margin = document.documentMargin()
        top_margin = margin + top * self._line_height
        bottom_margin = margin + bottom * self._line_height
        frame_changed = (
            frame_format.topMargin() != top_margin
            or frame_format.bottomMargin() != bottom_margin
        )
        if not frame_changed and gaps == self._spacers:
            return
        batch = QTextCursor(document)
        batch.beginEditBlock()
        try:
            if frame_changed:
                frame_format.setTopMargin(top_margin)
                frame_format.setBottomMargin(bottom_margin)
                root.setFrameFormat(frame_format)
            for number in self._spacers.keys() | gaps.keys():
                missing = gaps.get(number, 0)
                if self._spacers.get(number, 0) != missing:
                    cursor = QTextCursor(document.findBlockByNumber(number))
                    block_format = cursor.blockFormat()
                    block_format.setTopMargin(missing * self._line_height)
                    cursor.setBlockFormat(block_format)
        finally:
            batch.endEditBlock()
        self._spacers = gaps
        self._position_numbers()

    def layout_spacers(self) -> Iterator[tuple[int, int]]:
        """Yield the current visual gaps, including margins moved by edits."""
        document = self.document()
        frame = document.rootFrame().frameFormat()
        margin = document.documentMargin()
        bottom = round((frame.bottomMargin() - margin) / self._line_height)
        blocks = range(document.blockCount())
        layout = document.documentLayout()

        def padding_before(row: int) -> int:
            block = document.findBlockByNumber(row)
            position = layout.blockBoundingRect(block).top()
            return round((position - margin) / self._line_height) - row

        # Find only the blocks after gaps, even when the file is long.
        last_padding = padding_before(blocks[-1])
        row, padding = 0, 0
        while padding < last_padding:
            row = bisect_right(blocks, padding, lo=row, key=padding_before)
            next_padding = padding_before(row)
            yield row, next_padding - padding
            padding = next_padding
        if bottom:
            yield len(blocks), bottom

    def _set_change_marks(
        self, change: Literal["addition", "deletion"] | None, lines: Sequence[int]
    ) -> None:
        if change is not None:
            self.change_marker, role = _CHANGE_MARKS[change]
            self._change_colors = tuple(
                getattr(SpyderPalette, f"COLOR_{role}_{shade}") for shade in range(1, 6)
            )
        self.set_changed_lines(lines)

    def set_changed_lines(self, lines: Sequence[int]) -> None:
        ranges = []
        for row in lines:
            if ranges and row == ranges[-1][1]:
                ranges[-1] = (ranges[-1][0], row + 1)
            else:
                ranges.append((row, row + 1))
        self.set_change_ranges(ranges)

    def set_change_ranges(self, ranges: Sequence[tuple[int, int]]) -> None:
        document = self.document()
        self._change_ranges = []
        for first, stop in ranges:
            start = QTextCursor(document.findBlockByNumber(first))
            end = QTextCursor(document.findBlockByNumber(stop - 1))
            if not start.isNull() and not end.isNull():
                end.movePosition(QTextCursor.EndOfBlock)
                self._change_ranges.append((start, end))
        self.refresh_change_marks()

    def is_changed(self, row: int) -> bool:
        index = bisect_left(
            self._change_ranges, row, key=lambda span: span[1].blockNumber()
        )
        return (
            index < len(self._change_ranges)
            and self._change_ranges[index][0].blockNumber() <= row
        )

    def _highlight_source(self, path: str, scheme: ColorScheme | None) -> None:
        self._highlight = DiffHighlight(
            self,
            path,
            scheme,
            self.line_numbers,
            change_color=self._change_colors[1] if self._change_colors else None,
        )
        self._refresh_colors()
        self._resize_gutter()

    def set_color_scheme(self, scheme: ColorScheme | None) -> None:
        if self._highlight is not None:
            self._highlight.set_color_scheme(scheme)
            self._refresh_colors()

    def _refresh_colors(self) -> None:
        highlight = self._highlight
        if highlight is None:
            return
        self._number_gutter.set_colors(highlight.gutter_background, self._change_colors)
        self.refresh_change_marks()

    def refresh_change_marks(self) -> None:
        self.setExtraSelections(list(self._visible_selections()))
        self._number_gutter.update()

    def _visible_selections(self) -> Iterator[QTextEdit.ExtraSelection]:
        if self._highlight is not None and self._change_ranges:
            for row, _, _ in self.visible_lines():
                if self.is_changed(row):
                    selection = QTextEdit.ExtraSelection()
                    selection.cursor = QTextCursor(
                        self.document().findBlockByNumber(row)
                    )
                    selection.format.setBackground(self._highlight.changed_background)
                    selection.format.setProperty(QTextFormat.FullWidthSelection, True)
                    yield selection

    def raw_text(self) -> str:
        """Return file text with Qt's paragraph separators restored to LF."""
        return self.document().toRawText().replace("\u2029", "\n")

    def clear_rows(self) -> None:
        """Release the previous text, line numbers, and highlighting."""
        if self._highlight is not None:
            self._highlight.close()
            self._highlight = None
        self._editing = False
        self._spacers = {}
        self.setReadOnly(True)
        self.line_numbers = []
        self._change_ranges.clear()
        self.change_marker = ""
        self._change_colors = ()
        self.setExtraSelections([])
        self.clear()

    def line_number(self, row: int) -> int | None:
        if self._editing:
            return row + 1
        return self.line_numbers[row] if row < len(self.line_numbers) else None

    def active_row(self) -> int:
        """Return the current row in the working file editor."""
        return self.textCursor().blockNumber() if self._editing else -1

    def visible_lines(self) -> Iterator[tuple[int, int, int]]:
        """Yield each visible block's row, top, and height in viewport coordinates."""
        block = self.cursorForPosition(QPoint()).block()
        layout = self.document().documentLayout()
        scroll = self.verticalScrollBar().value()
        while block.isValid():
            rect = layout.blockBoundingRect(block)
            top = rect.top() - scroll
            if top >= self.viewport().height():
                break
            yield block.blockNumber(), round(top), self._line_height
            block = block.next()

    def _resize_gutter(self) -> None:
        last = (
            self.document().blockCount()
            if self._editing
            else next((n for n in reversed(self.line_numbers) if n is not None), 0)
        )
        metrics = self.fontMetrics()
        self.marker_width = (
            metrics.horizontalAdvance(self.change_marker) + 6
            if self.change_marker
            else 0
        )
        width = metrics.horizontalAdvance("9") * len(str(last)) + 9 + self.marker_width
        self.setViewportMargins(width, 0, 0, 0)
        self._position_numbers()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._position_numbers()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not self.isReadOnly() and event.modifiers() in (
            Qt.NoModifier,
            Qt.KeypadModifier,
        ):
            if event.key() == Qt.Key_Tab:
                self._indent_with_tab()
                event.accept()
                return
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                self._insert_indented_line()
                event.accept()
                return
        super().keyPressEvent(event)

    def _indent_with_tab(self) -> None:
        # Spyder wraps the indentation setting in '*' to preserve whitespace.
        indent = CONF.get("editor", "indent_chars")[1:-1]
        cursor = self.textCursor()
        if not cursor.hasSelection():
            self.insertPlainText(indent)
            return
        document = self.document()
        first = document.findBlock(cursor.selectionStart()).blockNumber()
        last = document.findBlock(cursor.selectionEnd() - 1).blockNumber()
        cursor.beginEditBlock()
        for number in range(first, last + 1):
            QTextCursor(document.findBlockByNumber(number)).insertText(indent)
        cursor.endEditBlock()

    def _insert_indented_line(self) -> None:
        cursor = self.textCursor()
        cursor.beginEditBlock()
        cursor.removeSelectedText()
        prefix = QTextCursor(cursor)
        prefix.movePosition(QTextCursor.StartOfBlock, QTextCursor.KeepAnchor)
        text = prefix.selectedText()
        indent = text[: len(text) - len(text.lstrip(" \t"))]
        block_format = cursor.blockFormat()
        # A deletion gap belongs above the existing block only.
        block_format.setTopMargin(0)
        cursor.insertBlock(block_format)
        cursor.insertText(indent)
        cursor.endEditBlock()
        self.setTextCursor(cursor)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if event.modifiers() & Qt.ControlModifier:
            event.ignore()
            return
        super().wheelEvent(event)

    def _position_numbers(self) -> None:
        area = self.viewport().geometry()
        width = self.viewportMargins().left()
        self._number_gutter.setGeometry(
            area.left() - width, area.top(), width, area.height()
        )
        self.refresh_change_marks()
        self.sig_viewport_changed.emit()


class _VimDiffEditor(_DiffEditor):
    """Handle Vim keys, searches, and commands in a working-tree editor."""

    def __init__(
        self,
        parent: QWidget,
        register: VimRegister,
        pattern: VimSearchPattern,
        *,
        diff_command: Callable[[str, int], None] | None = None,
        ex_command: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__(parent)
        self._ex_command = ex_command
        self.vim_bar = QWidget(parent)
        self.vim_bar.hide()
        self._mode_label = QLabel(self.vim_bar)
        self._mode_label.setAccessibleName(_("Vim mode"))
        self._search_input = QLineEdit(self.vim_bar)
        self._search_input.setAccessibleName(_("Vim search"))
        self._search_input.setPlaceholderText(_("Search with / or ?"))
        self._search_input.setMaxLength(512)
        self._command_input = QLineEdit(self.vim_bar)
        self._command_input.setAccessibleName(_("Vim command"))
        self._command_input.setMaxLength(512)
        self._command_input.hide()
        self._vim_status = QLabel(self.vim_bar)
        self._vim_status.setAccessibleName(_("Vim status"))
        self._vim_status.setTextFormat(Qt.PlainText)
        self._vim_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._vim_status.hide()

        layout = QHBoxLayout(self.vim_bar)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._mode_label)
        layout.addWidget(self._search_input, 1)
        layout.addWidget(self._command_input, 1)
        layout.addWidget(self._vim_status, 1)

        self._search = VimSearch(self, shared=pattern)
        self._search_origin: tuple[QTextCursor, int, int] | None = None
        self._search_count = 1
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self._update_search)
        self._yank: QTextCursor | None = None
        self._yank_timer = QTimer(self)
        self._yank_timer.setSingleShot(True)
        self._yank_timer.timeout.connect(self._clear_yank)
        self._vim = VimKeys(
            self,
            self._insert_indented_line,
            self._set_vim_mode,
            self._highlight_yank,
            register=register,
            repeat_search=self._repeat_search,
            open_search=self._start_search,
            open_command=self._start_command,
            diff_command=diff_command,
        )
        self._search_input.installEventFilter(self)
        self._search_input.textChanged.connect(self._queue_search)
        self._search_input.returnPressed.connect(self._submit_search)
        self._command_input.installEventFilter(self)
        self._command_input.returnPressed.connect(self._submit_command)
        self.textChanged.connect(self._on_text_changed)
        self.cursorPositionChanged.connect(self._update_search_marks)

    @property
    def can_run_diff_command(self) -> bool:
        """Return whether delayed Vim commands still belong to Normal mode."""
        return not self.isReadOnly() and self._vim.mode == "NORMAL"

    def obtain_diff(self, start: int, stop: int, text: str) -> None:
        """Obtain original lines as an edit in the working draft."""
        self._vim.obtain_diff(start, stop, text)

    def setReadOnly(self, read_only: bool) -> None:
        if self.isReadOnly() == read_only:
            return
        super().setReadOnly(read_only)
        if read_only:
            self.reset_vim_input()
        else:
            self._search_timer.start()
        self.vim_bar.setVisible(not read_only)
        self._update_vim_input(self._vim.mode)
        self.refresh_change_marks()

    def _set_vim_mode(self, mode: str) -> None:
        label = "V-LINE" if mode == "VISUAL LINE" else mode
        self._mode_label.setText(label)
        self._mode_label.setAccessibleDescription(
            _("Current Vim mode: {}").format(label)
        )
        self._update_vim_input(mode)

    def _update_vim_input(self, mode: str) -> None:
        read_only = self.isReadOnly()
        if read_only or mode == "INSERT":
            width = 1
        elif mode == "NORMAL":
            width = max(1, self.fontMetrics().horizontalAdvance("M"))
        else:
            # The Visual selection already includes the character under the caret.
            width = 0
        self.setCursorWidth(width)
        ime_enabled = mode == "INSERT" and not read_only
        if ime_enabled != self.testAttribute(Qt.WA_InputMethodEnabled):
            self.setAttribute(Qt.WA_InputMethodEnabled, ime_enabled)
            if self.hasFocus():
                input_method = QApplication.inputMethod()
                if not ime_enabled:
                    input_method.reset()
                    super().inputMethodEvent(QInputMethodEvent())
                input_method.update(Qt.ImEnabled)

    def reset_vim_input(self) -> None:
        """Clear transient input before leaving this working-tree editor."""
        self._cancel_search()
        self._close_command()
        self._vim.reset()
        self._show_vim_status("")
        self._yank_timer.stop()
        self._clear_yank()

    def refresh_vim_search(self) -> None:
        """Show matches for the shared pattern when returning to this editor."""
        if not self.isReadOnly():
            self._search.refresh(position=self._vim.cursor().position())
            self.refresh_change_marks()

    def _start_command(self) -> None:
        if self._ex_command is not None:
            self._command_input.setText(":")
            self._search_input.hide()
            self._command_input.show()
            self._command_input.setFocus(Qt.ShortcutFocusReason)
            self._command_input.setCursorPosition(1)

    def _close_command(self, *, focus_editor: bool = False) -> None:
        self._command_input.clear()
        self._command_input.hide()
        self._search_input.show()
        if focus_editor:
            self.setFocus(Qt.ShortcutFocusReason)

    def _submit_command(self) -> None:
        QApplication.inputMethod().commit()
        command = self._command_input.text().removeprefix(":").strip()
        self._close_command(focus_editor=True)
        if command and self._ex_command is not None:
            if message := self._ex_command(command):
                self._show_vim_status(message)

    def _start_search(self, prefix: str, count: int) -> None:
        self._search_count = count
        self._search_input.setText(prefix)
        self._search_input.setFocus(Qt.ShortcutFocusReason)
        self._search_input.setCursorPosition(len(prefix))

    def _queue_search(self, command: str) -> None:
        if self.isReadOnly():
            return
        if not command.startswith(("/", "?")):
            if self._search_origin is not None:
                self._cancel_search(focus_editor=True)
            return
        if self._search_origin is None:
            self._search_origin = (
                self._vim.cursor(),
                self.horizontalScrollBar().value(),
                self.verticalScrollBar().value(),
            )
        self._search_timer.start()

    def _update_search(self) -> None:
        if self._search_origin is None:
            self.refresh_vim_search()
            return
        command = self._search_input.text()
        matched = self._search.preview(
            command[1:],
            backward=command[0] == "?",
            position=self._search_origin[0].position(),
            count=self._search_count,
        )
        if not matched:
            self._restore_search_position()
        self._show_search_result(matched)

    def _restore_search_position(self) -> None:
        if self._search_origin is not None:
            cursor, horizontal, vertical = self._search_origin
            self._vim.set_cursor(cursor)
            self.horizontalScrollBar().setValue(horizontal)
            self.verticalScrollBar().setValue(vertical)

    def _close_search(self, focus_editor: bool) -> None:
        self._search_timer.stop()
        self._search_origin = None
        self._search_count = 1
        self._search_input.clear()
        if focus_editor:
            self.setFocus(Qt.ShortcutFocusReason)

    def _cancel_search(self, *, focus_editor: bool = False) -> None:
        if self._search_origin is not None:
            self._search.restore()
            self._restore_search_position()
            self._show_search_result(False)
        self._close_search(focus_editor)

    def _submit_search(self) -> None:
        QApplication.inputMethod().commit()
        command = self._search_input.text()
        if not command:
            self._cancel_search(focus_editor=True)
            return
        if self._search_origin is None:
            self._show_vim_status(_("Start a search with / or ?."))
            return
        matched = self._search.submit(
            command[1:],
            backward=command[0] == "?",
            position=self._search_origin[0].position(),
            count=self._search_count,
        )
        if not matched:
            self._restore_search_position()
        self._close_search(focus_editor=True)
        self._show_search_result(matched)

    def _repeat_search(self, reverse: bool, count: int) -> None:
        self._show_search_result(
            self._search.repeat(
                reverse=reverse, count=count, position=self._vim.cursor().position()
            )
        )

    def _show_search_result(self, matched: bool) -> None:
        self._show_vim_status(self._search.message)
        if matched and (match := self._search.match) is not None:
            cursor = QTextCursor(self.document())
            cursor.setPosition(match[0])
            self._vim.set_cursor(cursor)
        self.refresh_change_marks()

    def _show_vim_status(self, message: str) -> None:
        if message != self._vim_status.text():
            self._vim_status.setText(message)
            self._vim_status.setToolTip(
                f"<span>{escape(message)}</span>" if message else ""
            )
            self._vim_status.setVisible(bool(message))

    def _highlight_yank(self, selection: QTextCursor) -> None:
        section = "spyder_okvim"
        if not CONF.get(section, "highlight_yank", default=True):
            return
        duration = CONF.get(section, "highlight_yank_duration", default=400)
        try:
            milliseconds = min(2**31 - 1, max(0, int(duration)))
        except (TypeError, ValueError, OverflowError):
            milliseconds = 400
        self._yank = QTextCursor(selection)
        self._yank_timer.start(milliseconds)
        self.refresh_change_marks()

    def _clear_yank(self) -> None:
        if self._yank is not None:
            self._yank = None
            self.refresh_change_marks()

    def _on_text_changed(self) -> None:
        if not self.isReadOnly():
            if self._search_origin is not None:
                self._cancel_search()
            self._vim.leave_visual_mode()
            self._yank_timer.stop()
            self._yank = None
            self.refresh_change_marks()
            self._search_timer.start()

    def active_row(self) -> int:
        return self._vim.cursor().blockNumber() if self._editing else -1

    def _update_search_marks(self) -> None:
        if not self.isReadOnly() and self._search.matches:
            self.refresh_change_marks()

    def _visible_selections(self) -> Iterator[QTextEdit.ExtraSelection]:
        yield from super()._visible_selections()
        if self.isReadOnly():
            return
        matches = self._search.matches
        if not matches and self._yank is None:
            return
        palette = self.palette()
        selected = QTextCharFormat()
        selected.setBackground(palette.brush(QPalette.Highlight))
        selected.setForeground(palette.brush(QPalette.HighlightedText))
        if matches:
            yield from self._search_selections(
                matches, palette.color(QPalette.Base), selected
            )
        if self._yank is not None:
            selection = QTextEdit.ExtraSelection()
            selection.cursor = self._yank
            selection.format = selected
            yield selection

    def _search_selections(
        self, matches: tuple[Match, ...], base: QColor, selected: QTextCharFormat
    ) -> Iterator[QTextEdit.ExtraSelection]:
        top = self.cursorForPosition(QPoint()).block()
        bottom = self.cursorForPosition(QPoint(0, self.viewport().height() - 1)).block()
        first = bisect_left(matches, top.position(), key=itemgetter(0))
        stop = bisect_left(
            matches, bottom.position() + bottom.length(), key=itemgetter(0)
        )
        if first == stop:
            return

        changed = self._highlight.changed_background if self._highlight else base
        background = readable_foreground(
            QColor(SpyderPalette.COLOR_HIGHLIGHT_4), base, changed, minimum_contrast=1.5
        )
        normal_match = QTextCharFormat()
        normal_match.setBackground(background)
        normal_match.setForeground(
            readable_foreground(QColor(SpyderPalette.COLOR_TEXT_1), background)
        )
        current_match = QTextCharFormat(selected)
        current_match.setFontWeight(QFont.Bold)
        current_match.setUnderlineStyle(QTextCharFormat.SingleUnderline)
        caret = self._vim.cursor().position()
        for start, end in matches[first:stop]:
            if start != end:
                selection = QTextEdit.ExtraSelection()
                selection.cursor = QTextCursor(self.document())
                selection.cursor.setPosition(start)
                selection.cursor.setPosition(end, QTextCursor.KeepAnchor)
                selection.format = (
                    current_match if start <= caret < end else normal_match
                )
                yield selection

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        search = getattr(self, "_search_input", None)
        command = getattr(self, "_command_input", None)
        if watched is search or watched is command:
            kind = event.type()
            if kind == QEvent.ShortcutOverride and event.key() in (
                Qt.Key_Escape,
                Qt.Key_Return,
                Qt.Key_Enter,
            ):
                event.accept()
                return True
            if kind == QEvent.KeyPress and event.key() == Qt.Key_Escape:
                if watched is search:
                    self._cancel_search(focus_editor=True)
                else:
                    self._close_command(focus_editor=True)
                event.accept()
                return True
            if kind == QEvent.FocusOut and event.reason() != Qt.PopupFocusReason:
                if watched is command and not command.isHidden():
                    self._close_command()
                elif watched is search and (
                    self._search_origin is not None or search.text()
                ):
                    self._cancel_search()
        return super().eventFilter(watched, event)

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.ShortcutOverride and self._vim.wants_shortcut(event):
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not self.isReadOnly():
            self._show_vim_status("")
            command = event
            if latin_command_key is not None and not self._vim.in_insert_mode:
                command = latin_command_key(event)
            if self._vim.handle_key(command):
                event.accept()
                return
            with self._vim.insert_edit(event):
                super().keyPressEvent(event)
            return
        super().keyPressEvent(event)

    def inputMethodQuery(self, query: Qt.InputMethodQuery) -> object:
        if query == Qt.ImEnabled:
            return self._vim.in_insert_mode and not self.isReadOnly()
        return super().inputMethodQuery(query)

    def inputMethodEvent(self, event: QInputMethodEvent) -> None:
        if self._vim.in_insert_mode and not self.isReadOnly():
            with self._vim.insert_edit():
                super().inputMethodEvent(event)
        else:
            event.accept()

    def focusOutEvent(self, event: QFocusEvent) -> None:
        self._vim.clear_pending()
        super().focusOutEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self._vim.leave_visual_mode()
            self._vim.clear_pending()
        super().mousePressEvent(event)


class _ImagePreview(QWidget):
    """Center an image at its natural size or fit it inside the available pane."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._image = QImage()
        self.setAccessibleName(_("Image preview"))
        self.setFocusPolicy(Qt.ClickFocus)

    def set_image(self, image: QImage) -> None:
        self._image = image
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        bounds = self.rect().adjusted(8, 8, -8, -8)
        if self._image.isNull() or bounds.isEmpty():
            return
        size = self._image.size() / self._image.devicePixelRatio()
        if size.width() > bounds.width() or size.height() > bounds.height():
            size.scale(bounds.size(), Qt.KeepAspectRatio)
        target = QRect(QPoint(), size)
        target.moveCenter(bounds.center())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.drawImage(target, self._image)


class _DiffView(QWidget):
    """Display one file comparison or snapshot."""

    sig_revert_hunk = Signal(int)
    sig_stage_hunk = Signal(int)
    sig_edit_modified = Signal(bool)
    sig_can_save_edit = Signal(bool)
    sig_save_edit = Signal(str)
    sig_save_and_close_edit = Signal(str)
    sig_cancel_edit = Signal()
    sig_close_edit = Signal()

    def __init__(
        self,
        parent: QWidget,
        *,
        read_only: bool = False,
        vim_register: VimRegister | None = None,
        vim_pattern: VimSearchPattern | None = None,
    ) -> None:
        super().__init__(parent)
        self._read_only = read_only
        self._scheme: ColorScheme | None = None
        self.title = QLabel(self)
        self.title.setTextFormat(Qt.PlainText)
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

        self.status = QLabel(self)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._image_preview = _ImagePreview(self)
        self.snapshot = _DiffEditor(self)
        self.snapshot.setAccessibleName(_("Read-only file contents"))
        self.snapshot.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        self.comparison = QWidget(self)
        self.original = _DiffEditor(self.comparison)
        self.original.setAccessibleName(_("Original file contents"))
        self.original.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        if not read_only and vim_register is not None and vim_pattern is not None:
            self.current = _VimDiffEditor(
                self.comparison,
                vim_register,
                vim_pattern,
                diff_command=self._run_vim_diff_command,
                ex_command=self._run_vim_ex_command,
            )
        else:
            self.current = _DiffEditor(self.comparison)
        self.current.setAccessibleName(_("Current file contents"))
        self.current.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.original_heading = QLabel(_("Original"), self.comparison)
        self.current_heading = QLabel(_("Current"), self.comparison)
        self._comparison_message = QLabel(self.comparison)
        self._comparison_message.setTextFormat(Qt.PlainText)
        self._comparison_message.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._comparison_message.setWordWrap(True)
        self._comparison_message.setSizePolicy(
            QSizePolicy.Ignored, QSizePolicy.Preferred
        )
        self._action_gutter = QWidget(self.comparison)
        self._action_gutter.setFixedWidth(0)
        self._action_gutter.setStyleSheet(ACTION_BUTTON_STYLE)
        self._hunk_controls: dict[int, QWidget] = {}
        self._visible_hunk_rows: set[int] = set()
        self._busy = False
        self._saving = False
        self._edit_available = False
        self._scroll_linked = False
        self._saved_scroll_linked = False
        self._syncing_scroll = False
        self._original_text: str | None = None
        self._saved_marks: tuple[Sequence[int], Sequence[int]] = ((), ())
        self._saved_spacers: Spacers = (0, 0, {})
        self._saved_hunks: DraftHunks = ()
        self._draft_hunks: DraftHunks | None = None
        self._pending_vim_commands: tuple[QTextCursor, list[tuple[str, int]]] | None = (
            None
        )
        self._draft_job: Future[DraftHunks] | None = None
        self._draft_timer = QTimer(self)
        self._draft_timer.setSingleShot(True)
        self._draft_timer.setInterval(150)
        self._draft_timer.timeout.connect(self._compare_draft)
        self._draft_poll = QTimer(self)
        self._draft_poll.setInterval(15)
        self._draft_poll.timeout.connect(self._finish_draft_diff)
        self._saved_message = ""

        sides = self._comparison_layout = QGridLayout(self.comparison)
        sides.setContentsMargins(0, 0, 0, 0)
        sides.setHorizontalSpacing(4)
        for column, heading, editor in (
            (0, self.original_heading, self.original),
            (2, self.current_heading, self.current),
        ):
            heading.setTextFormat(Qt.PlainText)
            heading.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            heading.setBuddy(editor)
            sides.addWidget(heading, 1, column)
            sides.addWidget(editor, 2, column)
            sides.setColumnStretch(column, 1)
        sides.addWidget(self._comparison_message, 0, 0, 1, 3)
        sides.addWidget(self._action_gutter, 2, 1)
        sides.setRowStretch(2, 1)
        if isinstance(self.current, _VimDiffEditor):
            sides.addWidget(self.current.vim_bar, 3, 2)

        self._pages = QStackedWidget(self)
        for page in (self.status, self._image_preview, self.snapshot, self.comparison):
            self._pages.addWidget(page)

        self._edit_error = QLabel(self)
        self._edit_error.setTextFormat(Qt.PlainText)
        self._edit_error.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._edit_error.setWordWrap(True)
        self.current.document().modificationChanged.connect(self._edit_modified)
        self.current.textChanged.connect(self._queue_draft_diff)
        self._save_button = QPushButton(_("Save"), self)
        self._save_button.clicked.connect(self.save_edit)
        self._cancel_button = QPushButton(_("Cancel Edits"), self)
        self._cancel_button.clicked.connect(self.sig_cancel_edit)
        header = QHBoxLayout()
        header.addWidget(self.title, 1)
        header.addWidget(self._save_button)
        header.addWidget(self._cancel_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(header)
        layout.addWidget(self._edit_error)
        layout.addWidget(self._pages, 1)

        original_scroll = self.original.verticalScrollBar()
        current_scroll = self.current.verticalScrollBar()
        original_scroll.valueChanged.connect(
            partial(self._sync_vertical_scroll, current_scroll)
        )
        current_scroll.valueChanged.connect(
            partial(self._sync_vertical_scroll, original_scroll)
        )
        self.original.sig_viewport_changed.connect(self._position_actions)
        self.clear_diff()
        self._update_edit_actions()

    def get_focus_widget(self) -> QWidget:
        page = self._pages.currentWidget()
        return self.current if page is self.comparison else page

    def focused_text_view(self) -> QTextEdit | QLineEdit | None:
        """Return the visible text view for Spyder's Edit actions."""
        focused = self.focusWidget()
        if isinstance(focused, (_DiffEditor, QLineEdit)) and focused.isVisibleTo(self):
            return focused
        default = self.get_focus_widget()
        return default if isinstance(default, _DiffEditor) else None

    def set_color_scheme(self, scheme: ColorScheme | None) -> None:
        """Use Spyder's selected syntax theme for every text view."""
        if self._scheme == scheme:
            return
        self._scheme = scheme
        for editor in (self.original, self.current, self.snapshot):
            editor.set_color_scheme(scheme)

    def _sync_vertical_scroll(self, target: QScrollBar, value: int) -> None:
        if not self._scroll_linked or self._syncing_scroll:
            return
        # A shorter document can clamp the value without moving the source back.
        self._syncing_scroll = True
        try:
            target.setValue(value)
        finally:
            self._syncing_scroll = False

    def _set_scroll_linked(self, linked: bool) -> None:
        self._scroll_linked = linked
        self.original.setVerticalScrollBarPolicy(
            Qt.ScrollBarAlwaysOff if linked else Qt.ScrollBarAsNeeded
        )

    def set_diff(
        self,
        title: str,
        comparison: DiffComparison,
        *,
        path: str,
        old_path: str | None = None,
        keep_scroll: bool = False,
        worktree_text: str | None = None,
        revisions: tuple[str, str] | None = None,
    ) -> None:
        """Show aligned original and current lines and the permitted hunk actions."""
        if self._read_only:
            worktree_text = None
        rows = comparison.rows
        self.finish_edit()
        if not rows and worktree_text is None:
            self.set_file_status(
                title, comparison.message or _("No diff for this file.")
            )
            return

        original_scroll = self.original.verticalScrollBar()
        current_scroll = self.current.verticalScrollBar()
        scrollbars = (
            original_scroll,
            current_scroll,
            self.original.horizontalScrollBar(),
            self.current.horizontalScrollBar(),
        )
        positions = tuple(bar.value() if keep_scroll else 0 for bar in scrollbars)
        matches_worktree = worktree_text is None or self._worktree_rows_match(
            rows, worktree_text
        )
        self._saved_scroll_linked = matches_worktree and worktree_text != ""
        self._set_scroll_linked(self._saved_scroll_linked)
        self._set_title(title)
        self.clear_hunk_actions()
        self._set_comparison_headings(
            old_path, path if old_path is not None else None, revisions
        )
        self.original.setVisible(bool(rows))
        self.original_heading.setVisible(bool(rows))
        self._comparison_layout.setColumnStretch(0, int(bool(rows)))
        self._saved_message = comparison.message
        self._set_comparison_message(comparison.message)
        self._show_page(self.comparison)
        self._load_comparison_rows(
            comparison, old_path or path, path, worktree_text, matches_worktree
        )
        if not self._read_only and matches_worktree:
            self._set_actions(comparison)
        for bar, position in zip(scrollbars, positions):
            bar.setValue(position)
        self._sync_vertical_scroll(original_scroll, current_scroll.value())

    def _load_comparison_rows(
        self,
        comparison: DiffComparison,
        original_path: str,
        path: str,
        worktree_text: str | None,
        matches_worktree: bool,
    ) -> None:
        rows = comparison.rows
        original_positions = []
        original_lines = []
        original_numbers = []
        original_marks = []
        live_diff = worktree_text is not None and matches_worktree and bool(rows)
        for position, row in enumerate(rows):
            if row.original is not None:
                if live_diff:
                    original_positions.append(position)
                if row.hunk_index is not None:
                    original_marks.append(len(original_lines))
            elif live_diff:
                continue
            original_lines.append(row.original)
            original_numbers.append(row.original_number)

        self.original.set_rows(
            original_lines,
            original_numbers,
            original_marks,
            change="deletion",
            path=original_path,
            scheme=self._scheme,
        )
        if worktree_text is None:
            self.current.set_rows(
                [row.current for row in rows],
                [row.current_number for row in rows],
                [
                    i
                    for i, row in enumerate(rows)
                    if row.hunk_index is not None and row.current is not None
                ],
                change="addition",
                path=path,
                scheme=self._scheme,
            )
            return

        current_marks = self.current.set_edit_text(
            worktree_text, path, self._scheme, rows if matches_worktree else ()
        )
        if live_diff:
            ends_with_newline = comparison.original_ends_with_newline
            if ends_with_newline is None:
                ends_with_newline = worktree_text.endswith("\n")
            self._original_text = "\n".join(
                line.removesuffix("\r") for line in original_lines if line is not None
            ).removeprefix("\ufeff")
            if original_lines and ends_with_newline:
                self._original_text += "\n"
            row_count = len(rows) + int(worktree_text.endswith("\n"))
            self._saved_spacers = _alignment_spacers(original_positions, row_count)
            self._saved_marks = original_marks, current_marks
            self.original.set_spacers(*self._saved_spacers)
            if isinstance(self.current, _VimDiffEditor):
                self._saved_hunks = self._comparison_change_ranges(rows)
        self._edit_available = True
        self._update_edit_actions()

    @staticmethod
    def _comparison_change_ranges(rows: Sequence[DiffRow]) -> DraftHunks:
        # Vim moves between contiguous changes, even when Git puts them in one
        # hunk together with unchanged context for staging or reverting.
        original = current = 0
        ranges = []
        for changed, lines in groupby(rows, key=lambda row: row.hunk_index is not None):
            old_count = new_count = 0
            for line in lines:
                old_count += line.original_number is not None
                new_count += line.current_number is not None
            if changed:
                ranges.append((original, old_count, current, new_count))
            original += old_count
            current += new_count
        return tuple(ranges)

    def _run_vim_diff_command(self, command: str, count: int) -> None:
        editor = self.current
        if (
            not isinstance(editor, _VimDiffEditor)
            or not editor.can_run_diff_command
            or self._original_text is None
        ):
            return
        cursor = editor.textCursor()
        hunks = self._draft_hunks if self.has_unsaved_edit else self._saved_hunks
        if hunks is None:
            pending = self._pending_vim_commands
            if pending is None or pending[0] != cursor:
                pending = self._pending_vim_commands = cursor, []
            pending[1].append((command, count))
            if self._draft_job is None:
                self._draft_timer.stop()
                self._compare_draft()
            return

        row = cursor.blockNumber()
        last = editor.document().lastBlock()
        last_row = max(0, last.blockNumber() - (last.length() == 1))
        if command == "do":
            self._obtain_vim_diff(editor, hunks, min(row, last_row), last_row)
            return

        # A deletion has no editable line of its own. Use the line below it,
        # or the last file line for a deletion at EOF.
        starts = list(dict.fromkeys(min(start, last_row) for _, _, start, _ in hunks))
        if command == "[c":
            first = bisect_left(starts, row) - 1
            if first < 0:
                return
            target = starts[max(0, first - count + 1)]
        else:
            first = bisect_right(starts, row)
            if first == len(starts):
                return
            target = starts[min(len(starts) - 1, first + count - 1)]
        editor.setTextCursor(QTextCursor(editor.document().findBlockByNumber(target)))

    def _obtain_vim_diff(
        self, editor: _VimDiffEditor, hunks: DraftHunks, row: int, last_row: int
    ) -> None:
        target = None
        for hunk in hunks:
            _, _, start, size = hunk
            if start <= row < start + max(1, size):
                target = hunk
                break
            if size and start + size == row:
                target = hunk
            elif start > row:
                if target is None and size == 0 and row == last_row == start - 1:
                    target = hunk
                break
        if target is None:
            return
        original, size, start, count = target
        assert self._original_text is not None
        lines = self._original_text.split("\n")
        end = original + size
        text = "\n".join(lines[original:end])
        if size and end < len(lines):
            text += "\n"
        editor.obtain_diff(start, start + count, text)

    def _cancel_draft_diff(self) -> None:
        self._draft_timer.stop()
        self._draft_poll.stop()
        self._draft_hunks = None
        self._pending_vim_commands = None
        if self._draft_job is not None:
            self._draft_job.cancel()
            self._draft_job = None

    def _queue_draft_diff(self) -> None:
        if self.has_unsaved_edit and self._original_text is not None:
            self._cancel_draft_diff()
            self._draft_timer.start()

    def _compare_draft(self) -> None:
        if self.has_unsaved_edit and self._original_text is not None:
            self._draft_job = _DRAFT_DIFF_WORKER.submit(
                draft_hunks, self._original_text, self.current.raw_text()
            )
            self._draft_poll.start()

    def _finish_draft_diff(self) -> None:
        future = self._draft_job
        if future is None or not future.done():
            return
        self._draft_job = None
        self._draft_poll.stop()
        pending, self._pending_vim_commands = self._pending_vim_commands, None
        try:
            hunks = future.result()
        except (GitError, OSError, UnicodeError) as error:
            self._set_comparison_message(
                _("Could not update the draft diff: {error}").format(error=error)
            )
            return
        self._draft_hunks = hunks
        self._set_comparison_message(self._saved_message)
        self.original.set_change_ranges(
            [(old, old + count) for old, count, _, _ in hunks if count]
        )
        self.current.set_change_ranges(
            [(new, new + count) for _, _, new, count in hunks if count]
        )
        self._align_draft(hunks)
        if (
            pending is not None
            and self.current.hasFocus()
            and self.current.textCursor() == pending[0]
        ):
            for command, count in pending[1]:
                self._run_vim_diff_command(command, count)

    def _align_draft(self, hunks: DraftHunks) -> None:
        # Use the editable document's actual gaps. Edits and undo can move those
        # margins, and changing them separately would alter Qt's undo history.
        gaps: dict[int, int] = defaultdict(int)
        for old, old_count, _, new_count in hunks:
            gaps[old + old_count] += new_count - old_count
        current = self.current.document()
        original_count = len(self.original.line_numbers) if self._original_text else 0
        final_empty_block = (
            current.blockCount() > 1 and current.lastBlock().length() == 1
        )
        current_count = current.blockCount() - final_empty_block
        for row, padding in self.current.layout_spacers():
            original_row = original_count if row >= current_count else row
            if row < current_count:
                preceding = bisect_right(hunks, row, key=itemgetter(2))
                if preceding:
                    old, old_count, new, new_count = hunks[preceding - 1]
                    offset = row - new
                    if offset < new_count:
                        original_row = old + min(offset, old_count)
                    else:
                        original_row = old + old_count + offset - new_count
            gaps[original_row] += padding

        # A new deletion can leave rows without space on the editable side.
        # Keep both scrollbars available so every original line remains reachable.
        linked = not current.isEmpty() and all(gap >= 0 for gap in gaps.values())
        if original_count:
            top = max(0, gaps.pop(0, 0))
            bottom = max(0, gaps.pop(original_count, 0)) + final_empty_block
        else:
            top = 0
            # QTextDocument always has one block, even for an empty original.
            bottom = max(0, gaps.pop(0, 0) + final_empty_block - 1)
        spacers = top, bottom, {row: gap for row, gap in gaps.items() if gap > 0}
        self._apply_alignment(spacers, linked)

    def _apply_alignment(self, spacers: Spacers, linked: bool) -> None:
        self._syncing_scroll = True
        try:
            self._set_scroll_linked(linked)
            self.original.set_spacers(*spacers)
        finally:
            self._syncing_scroll = False
        self._sync_vertical_scroll(
            self.original.verticalScrollBar(), self.current.verticalScrollBar().value()
        )

    def _set_comparison_message(self, message: str) -> None:
        self._comparison_message.setText(message)
        self._comparison_message.setVisible(bool(message))

    @staticmethod
    def _worktree_rows_match(rows: Sequence[DiffRow], text: str) -> bool:
        # Qt renders U+2028 as a line break inside the same text block.
        if "\u2028" in text:
            return False
        if not text and len(rows) == 1:
            row = rows[0]
            if row.original == row.current == "" and row.hunk_index is None:
                return True
        lines = text.split("\n")
        if not lines[-1]:
            lines.pop()
        current_lines = (
            (row.current_number, row.current) for row in rows if row.current is not None
        )
        for git_line, line in zip_longest(current_lines, enumerate(lines, start=1)):
            if git_line is None or line is None:
                return False
            git_number, git_text = git_line
            number, source = line
            if git_number != number:
                return False
            git_text = git_text.removesuffix("\r")
            if number == 1 and git_text != source:
                # The editable text stores a byte order mark separately.
                git_text = git_text.removeprefix("\ufeff")
            if git_text != source:
                return False
        return True

    def set_snapshot(self, title: str, lines: Sequence[str], *, path: str) -> None:
        """Show the saved file in one read-only editor without diff markings."""
        self._set_title(title)
        self.snapshot.setAccessibleDescription(_single_line(title))
        contents = lines or ("",)
        self.snapshot.set_rows(
            contents, list(range(1, len(contents) + 1)), path=path, scheme=self._scheme
        )
        self._show_page(self.snapshot)

    def set_file_status(self, title: str, message: str) -> None:
        """Show a centered message for a file without a text or image preview."""
        self._set_title(title)
        self.status.setAlignment(Qt.AlignCenter)
        self.status.setText(message)
        self._show_page(self.status)

    def set_image(self, title: str, image: QImage) -> None:
        """Preview an image without enlarging it or changing its aspect ratio."""
        if image.isNull():
            self.set_file_status(title, _("This image could not be opened."))
            return
        self._set_title(title)
        self._image_preview.setAccessibleDescription(_single_line(title))
        self._image_preview.set_image(image)
        self._show_page(self._image_preview)

    def clear_diff(self, message: str = "") -> None:
        """Clear the diff and show an optional prompt or status message."""
        self._set_title("")
        self.status.setAlignment(Qt.AlignTop)
        self.status.setText(message or _("Select a changed file to view its diff."))
        self._show_page(self.status)

    def _set_title(self, title: str) -> None:
        text = _single_line(title)
        self.title.setText(text)
        self.title.setToolTip(f"<span>{escape(text)}</span>")
        self.title.setVisible(bool(text))

    @property
    def has_unsaved_edit(self) -> bool:
        return self._edit_available and self.current.document().isModified()

    @property
    def can_save_edit(self) -> bool:
        return self.has_unsaved_edit and not self._saving and not self._busy

    def finish_edit(self) -> None:
        self._edit_available = False
        self._original_text = None
        self._saved_marks = (), ()
        self._saved_spacers = 0, 0, {}
        self._saved_hunks = ()
        self._cancel_draft_diff()
        self.set_edit_error("")
        self._update_edit_actions()

    def set_edit_error(self, message: str) -> None:
        self._edit_error.setText(message)
        self._edit_error.setVisible(bool(message))

    def set_saving(self, saving: bool) -> None:
        self._saving = saving
        self._update_edit_actions()

    def _edit_modified(self, modified: bool) -> None:
        if self._edit_available:
            if not modified and self._original_text is not None:
                self._cancel_draft_diff()
                self._set_comparison_message(self._saved_message)
                self.original.set_changed_lines(self._saved_marks[0])
                self.current.set_changed_lines(self._saved_marks[1])
                self._apply_alignment(self._saved_spacers, self._saved_scroll_linked)
            self._update_edit_actions()
            self.sig_edit_modified.emit(modified)

    def _update_edit_actions(self) -> None:
        dirty = self.has_unsaved_edit
        self.current.setReadOnly(
            not self._edit_available or self._saving or (self._busy and not dirty)
        )
        self._save_button.setVisible(self._edit_available)
        self._cancel_button.setVisible(self._edit_available)
        can_save = self.can_save_edit
        self._save_button.setEnabled(can_save)
        self._cancel_button.setEnabled(dirty and not self._saving)
        self._action_gutter.setEnabled(not self._busy and not dirty)
        self._position_actions()
        self.sig_can_save_edit.emit(can_save)

    def save_edit(self, *, close_after_save: bool = False) -> None:
        """Request a save for the current working file draft."""
        if self.can_save_edit:
            signal = (
                self.sig_save_and_close_edit if close_after_save else self.sig_save_edit
            )
            signal.emit(self.current.raw_text())

    def _run_vim_ex_command(self, command: str) -> str:
        """Run a file command for this tab and return any Vim status message."""
        if command in {"q", "quit", "q!", "quit!"}:
            if self.has_unsaved_edit and not command.endswith("!"):
                return _("Unsaved changes. Use :wq to save or :q! to discard.")
            self.sig_close_edit.emit()
        elif command in {"w", "write", "wq", "x", "exit"}:
            close_after_save = command in {"wq", "x", "exit"}
            if self.has_unsaved_edit:
                if not self.can_save_edit:
                    return _("Cannot save while another operation is in progress.")
                self.save_edit(close_after_save=close_after_save)
            elif close_after_save:
                self.sig_close_edit.emit()
        else:
            return _("Unknown Vim command: :{}").format(command)
        return ""

    def _set_comparison_headings(
        self,
        original_path: str | None,
        current_path: str | None,
        revisions: tuple[str, str] | None,
    ) -> None:
        original_label, current_label = _("Original"), _("Current")
        if revisions is not None:
            original_label = _("Parent {revision}").format(revision=revisions[0])
            current_label = _("Commit {revision}").format(revision=revisions[1])
        for heading, editor, side, path in (
            (self.original_heading, self.original, original_label, original_path),
            (self.current_heading, self.current, current_label, current_path),
        ):
            display_path = _single_line(path) if path else ""
            heading.setText(f"{side} · {display_path}" if display_path else side)
            heading.setToolTip(
                f"<span>{escape(display_path)}</span>" if display_path else ""
            )
            editor.setAccessibleDescription(display_path)

    def _show_page(self, page: QWidget) -> None:
        previous = self._pages.currentWidget()
        if page is previous:
            return
        self._pages.setCurrentWidget(page)
        if previous is self._image_preview:
            self._image_preview.set_image(QImage())
        elif previous is self.snapshot:
            self.snapshot.clear_rows()
        elif previous is self.comparison:
            self.finish_edit()
            self.clear_hunk_actions()
            self.original.clear_rows()
            self.current.clear_rows()

    def set_busy(self, busy: bool) -> None:
        """Disable hunk actions until the current write finishes."""
        if self._busy == busy:
            return
        self._busy = busy
        self._update_edit_actions()

    def clear_hunk_actions(self) -> None:
        """Remove controls when the comparison no longer matches Git state."""
        for controls in self._hunk_controls.values():
            controls.hide()
            controls.deleteLater()
        self._hunk_controls.clear()
        self._visible_hunk_rows.clear()
        self._action_gutter.setFixedWidth(0)

    def _set_actions(self, comparison: DiffComparison) -> None:
        editable = {
            index: hunk
            for index, hunk in enumerate(comparison.hunks)
            if hunk.can_revert or hunk.can_stage
        }
        if not editable:
            return

        gutter_width = 0
        for row, line in enumerate(comparison.rows):
            hunk_index = line.hunk_index
            if hunk_index is None:
                continue
            hunk = editable.pop(hunk_index, None)
            if hunk is None:
                continue
            controls = QWidget(self._action_gutter)
            buttons = QHBoxLayout(controls)
            buttons.setContentsMargins(0, 0, 0, 0)
            buttons.setSpacing(2)
            actions = (
                (
                    "→",
                    _("Restore original lines in this hunk"),
                    self.sig_revert_hunk,
                    hunk.can_revert,
                ),
                ("+", _("Stage this hunk"), self.sig_stage_hunk, hunk.can_stage),
            )
            for text, label, signal, available in actions:
                button = QToolButton(controls)
                button.setText(text)
                button.setAccessibleName(label)
                button.setToolTip(label)
                button.setEnabled(available)
                button.clicked.connect(
                    lambda checked=False, signal=signal, index=hunk_index: signal.emit(
                        index
                    )
                )
                buttons.addWidget(button)
            controls.adjustSize()
            controls.hide()
            self._hunk_controls[row] = controls
            gutter_width = max(gutter_width, controls.width())
            if not editable:
                break

        self._action_gutter.setFixedWidth(gutter_width)
        self._position_actions()

    def _position_actions(self) -> None:
        if not self._hunk_controls:
            return
        visible_rows = set()
        if not self.has_unsaved_edit:
            viewport = self.original.viewport()
            height = self.original._line_height
            offset = (
                round(self.original.document().documentMargin())
                - self.original.verticalScrollBar().value()
            )
            for row in range(
                max(0, -offset // height), (viewport.height() - offset) // height + 1
            ):
                controls = self._hunk_controls.get(row)
                if controls is not None:
                    top = offset + row * height + viewport.geometry().top()
                    controls.move(0, top + (height - controls.height()) // 2)
                    controls.show()
                    visible_rows.add(row)
        for row in self._visible_hunk_rows - visible_rows:
            self._hunk_controls[row].hide()
        self._visible_hunk_rows = visible_rows


class SourceDiffWidget(PluginMainWidget):
    """Keep each open file comparison and its edits in a separate tab."""

    sig_can_save_edit = Signal(bool)
    sig_close_view = Signal(object)

    def __init__(
        self, name: str, plugin: SpyderPluginV2, parent: QWidget | None = None
    ) -> None:
        super().__init__(name, plugin, parent)
        self._scheme: ColorScheme | None = None
        self._vim_register: VimRegister | None = None
        self._vim_pattern: VimSearchPattern | None = None
        self._active_vim_editor: _VimDiffEditor | None = None
        self.tabs = BaseTabs(self)
        self.tabs.setAccessibleName(_("Open file diffs"))
        self.tabs.set_close_function(self._close_tab)
        self._empty = QLabel(_("Select a changed file to view its diff."), self)
        self._empty.setAlignment(Qt.AlignTop)
        self._empty.setWordWrap(True)

        layout = QVBoxLayout()
        layout.addWidget(self._empty, 1)
        layout.addWidget(self.tabs, 1)
        self.setLayout(layout)

        self.tabs.currentChanged.connect(self._update_view_actions)
        self.tabs.tabBar().tabBarClicked.connect(self._focus_tab)
        self._update_view_actions()

    def get_title(self) -> str:
        return _("Source Diff")

    def setup(self) -> None:
        pass

    def update_actions(self) -> None:
        pass

    def get_focus_widget(self) -> QWidget:
        view = self.current_view
        return view.get_focus_widget() if view is not None else self

    def focused_text_view(self) -> QTextEdit | QLineEdit | None:
        view = self.current_view
        return view.focused_text_view() if view is not None else None

    def set_color_scheme(self, scheme: ColorScheme | None) -> None:
        if self._scheme == scheme:
            return
        self._scheme = scheme
        for index in range(self.tabs.count()):
            view = cast(_DiffView, self.tabs.widget(index))
            view.set_color_scheme(scheme)

    def set_vim_enabled(self, enabled: bool) -> None:
        """Set whether new working-tree editors use Vim keys."""
        if enabled and self._vim_register is None:
            self._vim_register = VimRegister()
            self._vim_pattern = VimSearchPattern()
        elif not enabled:
            self._vim_register = self._vim_pattern = None

    @property
    def current_view(self) -> _DiffView | None:
        return cast(_DiffView | None, self.tabs.currentWidget())

    def add_view(
        self, label: str, tooltip: str, *, read_only: bool = False
    ) -> _DiffView:
        """Create a comparison tab and leave any current tab selected."""
        view = _DiffView(
            self.tabs,
            read_only=read_only,
            vim_register=self._vim_register,
            vim_pattern=self._vim_pattern,
        )
        view.set_color_scheme(self._scheme)
        label = _single_line(label).replace("&", "&&")
        index = self.tabs.addTab(view, label)
        self.tabs.setTabToolTip(index, f"<span>{escape(_single_line(tooltip))}</span>")
        view.sig_can_save_edit.connect(partial(self._update_tab, view, label))
        return view

    def remove_view(self, view: _DiffView) -> None:
        index = self.tabs.indexOf(view)
        if index != -1:
            self.tabs.removeTab(index)
            view.finish_edit()
            view.deleteLater()

    def _close_tab(self, index: int) -> None:
        view = self.tabs.widget(index)
        if view is not None:
            self.sig_close_view.emit(view)

    def _focus_tab(self, index: int) -> None:
        # Right and middle presses emit tabBarClicked without selecting a tab.
        if not QApplication.mouseButtons() & Qt.LeftButton:
            return
        view = cast(_DiffView | None, self.tabs.widget(index))
        if view is not None and (editor := view.focused_text_view()) is not None:
            editor.setFocus(Qt.MouseFocusReason)

    def _update_tab(self, view: _DiffView, label: str, can_save: bool) -> None:
        index = self.tabs.indexOf(view)
        if index == -1:
            return
        text = f"{label}*" if view.has_unsaved_edit else label
        if text != self.tabs.tabText(index):
            self.tabs.setTabText(index, text)
        if view is self.current_view:
            self.sig_can_save_edit.emit(can_save)

    @property
    def can_save_edit(self) -> bool:
        view = self.current_view
        return view is not None and view.can_save_edit

    def save_edit(self) -> None:
        view = self.current_view
        if view is not None:
            view.save_edit()

    def _update_view_actions(self) -> None:
        view = self.current_view
        editor = (
            view.current
            if view is not None and isinstance(view.current, _VimDiffEditor)
            else None
        )
        if editor is not self._active_vim_editor:
            if self._active_vim_editor is not None:
                self._active_vim_editor.reset_vim_input()
            self._active_vim_editor = editor
            if editor is not None:
                editor.refresh_vim_search()
        has_tabs = self.tabs.count() > 0
        self._empty.setVisible(not has_tabs)
        self.tabs.setVisible(has_tabs)
        self.sig_can_save_edit.emit(self.can_save_edit)
