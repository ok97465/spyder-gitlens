"""The Source Diff pane and shared file display helpers."""

from __future__ import annotations

# Standard library imports
from collections.abc import Sequence
from functools import partial
from html import escape
from itertools import pairwise, zip_longest
from typing import TYPE_CHECKING, Literal

# Third party imports
from qtpy.QtCore import QPoint, QRect, Qt, Signal
from qtpy.QtGui import (
    QColor,
    QFont,
    QImage,
    QPainter,
    QPalette,
    QTextBlockFormat,
    QTextCursor,
    QTextFormat,
)
from qtpy.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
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

# Local imports
from spyder_gitlens.diff_colors import contrast_ratio, readable_foreground
from spyder_gitlens.diff_highlight import DiffHighlight
from spyder_gitlens.git import CONFLICT_CODES

if TYPE_CHECKING:
    # Standard library imports
    from collections.abc import Iterator

    # Third party imports
    from qtpy.QtGui import QKeyEvent, QPaintEvent, QResizeEvent, QWheelEvent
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
        show_change_marks = self.editor.show_change_marks
        for row, top, height in self.editor.visible_lines():
            number = self.editor.line_number(row)
            if number is None:
                continue
            if show_change_marks and row in self.editor.changed_rows:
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
        self.changed_rows: frozenset[int] = frozenset()
        self.change_marker = ""
        self.marker_width = 0
        self._change_colors: tuple[str, ...] = ()
        self._highlight: DiffHighlight | None = None
        self._editing = False
        self._line_height = 0
        self._number_gutter = _DiffLineNumbers(self)
        self.setReadOnly(True)
        self.setAcceptRichText(False)
        self.setLineWrapMode(QTextEdit.NoWrap)
        self.setFont(SpyderFontsMixin.get_font(SpyderFontType.Monospace))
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
        """Fill the editor while keeping missing lines aligned with the other side."""
        self.clear_rows()
        self.line_numbers = numbers
        self._set_change_marks(change, changed_lines)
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
        self._highlight_source(path, scheme)

    def set_edit_text(
        self,
        text: str,
        path: str,
        scheme: ColorScheme | None,
        rows: Sequence[DiffRow],
    ) -> None:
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
            self._align_worktree_blocks(positions, len(rows))
        document.setUndoRedoEnabled(True)
        document.setModified(False)
        self._highlight_source(path, scheme)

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

    def _align_worktree_blocks(self, positions: list[int], row_count: int) -> None:
        document = self.document()
        root = document.rootFrame()
        frame_format = root.frameFormat()
        margin = document.documentMargin()
        frame_format.setTopMargin(margin + positions[0] * self._line_height)
        if document.blockCount() > len(positions):
            # The empty block after a final newline comes after any deleted lines.
            positions = [*positions, row_count]
        else:
            trailing_rows = row_count - positions[-1] - 1
            frame_format.setBottomMargin(margin + trailing_rows * self._line_height)
        root.setFrameFormat(frame_format)
        for number, (previous, current) in enumerate(pairwise(positions), start=1):
            missing = current - previous - 1
            if missing:
                cursor = QTextCursor(document.findBlockByNumber(number))
                block_format = cursor.blockFormat()
                block_format.setTopMargin(missing * self._line_height)
                cursor.setBlockFormat(block_format)

    def _set_change_marks(
        self, change: Literal["addition", "deletion"] | None, lines: Sequence[int]
    ) -> None:
        if change is not None and lines:
            self.changed_rows = frozenset(lines)
            self.change_marker, role = _CHANGE_MARKS[change]
            self._change_colors = tuple(
                getattr(SpyderPalette, f"COLOR_{role}_{shade}") for shade in range(1, 6)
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
        selections = []
        if self._highlight is not None and self.show_change_marks:
            for row in sorted(self.changed_rows):
                selection = QTextEdit.ExtraSelection()
                selection.cursor = QTextCursor(self.document().findBlockByNumber(row))
                selection.format.setBackground(self._highlight.changed_background)
                selection.format.setProperty(QTextFormat.FullWidthSelection, True)
                selections.append(selection)
        self.setExtraSelections(selections)
        self._number_gutter.update()

    @property
    def show_change_marks(self) -> bool:
        return not self._editing or not self.document().isModified()

    def clear_rows(self) -> None:
        """Release the previous text, line numbers, and highlighting."""
        if self._highlight is not None:
            self._highlight.close()
            self._highlight = None
        self._editing = False
        self.setReadOnly(True)
        self.line_numbers = []
        self.changed_rows = frozenset()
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
        self._number_gutter.update()
        self.sig_viewport_changed.emit()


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
    sig_cancel_edit = Signal()

    def __init__(self, parent: QWidget, *, read_only: bool = False) -> None:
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
        self._syncing_scroll = False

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

        self._pages = QStackedWidget(self)
        for page in (self.status, self._image_preview, self.snapshot, self.comparison):
            self._pages.addWidget(page)

        self._edit_error = QLabel(self)
        self._edit_error.setTextFormat(Qt.PlainText)
        self._edit_error.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._edit_error.setWordWrap(True)
        self.current.document().modificationChanged.connect(self._edit_modified)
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

    def focused_text_view(self) -> QTextEdit | None:
        """Return the visible text view for Spyder's Edit actions."""
        focused = self.focusWidget()
        if isinstance(focused, _DiffEditor) and focused.isVisibleTo(self):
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
        self._scroll_linked = matches_worktree and worktree_text != ""
        self.original.setVerticalScrollBarPolicy(
            Qt.ScrollBarAlwaysOff if self._scroll_linked else Qt.ScrollBarAsNeeded
        )
        self._set_title(title)
        self.clear_hunk_actions()
        self._set_comparison_headings(
            old_path, path if old_path is not None else None, revisions
        )
        self.original.setVisible(bool(rows))
        self.original_heading.setVisible(bool(rows))
        self._comparison_layout.setColumnStretch(0, int(bool(rows)))
        self._comparison_message.setText(comparison.message)
        self._comparison_message.setVisible(bool(comparison.message))
        self._show_page(self.comparison)
        original_lines = [row.original for row in rows]
        original_numbers = [row.original_number for row in rows]
        if self._scroll_linked and worktree_text and worktree_text.endswith("\n"):
            original_lines.append(None)
            original_numbers.append(None)
        self.original.set_rows(
            original_lines,
            original_numbers,
            [
                i
                for i, row in enumerate(rows)
                if row.hunk_index is not None and row.original is not None
            ],
            change="deletion",
            path=old_path if old_path is not None else path,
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
        else:
            self.current.set_edit_text(
                worktree_text, path, self._scheme, rows if matches_worktree else ()
            )
            self._edit_available = True
            self._update_edit_actions()
        if not self._read_only and matches_worktree:
            self._set_actions(comparison)
        for bar, position in zip(scrollbars, positions):
            bar.setValue(position)
        self._sync_vertical_scroll(original_scroll, current_scroll.value())

    @staticmethod
    def _worktree_rows_match(rows: Sequence[DiffRow], text: str) -> bool:
        # Qt renders U+2028 as a line break inside the same text block.
        if "\u2028" in text:
            return False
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
            self.current.refresh_change_marks()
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
        self.sig_can_save_edit.emit(can_save)

    def save_edit(self) -> None:
        """Request a save for the current working file draft."""
        if self.can_save_edit:
            # Keep literal spaces such as NBSP while restoring paragraph breaks.
            self.sig_save_edit.emit(
                self.current.document().toRawText().replace("\u2029", "\n")
            )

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
        offset = self.original.viewport().geometry().top()
        for row, top, height in self.original.visible_lines():
            controls = self._hunk_controls.get(row)
            if controls is not None:
                controls.move(0, top + offset + (height - controls.height()) // 2)
                controls.show()
                visible_rows.add(row)
        for row in self._visible_hunk_rows - visible_rows:
            self._hunk_controls[row].hide()
        self._visible_hunk_rows = visible_rows


class SourceDiffWidget(PluginMainWidget):
    """Keep the working draft available while reviewing a historical diff."""

    sig_can_save_edit = Signal(bool)
    sig_return_to_draft = Signal()

    def __init__(
        self, name: str, plugin: SpyderPluginV2, parent: QWidget | None = None
    ) -> None:
        super().__init__(name, plugin, parent)
        self._views = QStackedWidget(self)
        self.worktree = _DiffView(self._views)
        self.history = _DiffView(self._views, read_only=True)
        self._views.addWidget(self.worktree)
        self._views.addWidget(self.history)
        self._return_button = QPushButton(_("Back to Working Draft"), self)
        self._return_button.clicked.connect(self.sig_return_to_draft)

        layout = QVBoxLayout(self)
        layout.addWidget(self._return_button, alignment=Qt.AlignRight)
        layout.addWidget(self._views, 1)

        self.worktree.sig_can_save_edit.connect(self._update_view_actions)
        self._views.currentChanged.connect(self._update_view_actions)
        self._update_view_actions()

    def get_title(self) -> str:
        return _("Source Diff")

    def setup(self) -> None:
        pass

    def update_actions(self) -> None:
        pass

    def get_focus_widget(self) -> QWidget:
        return self._views.currentWidget().get_focus_widget()

    def focused_text_view(self) -> QTextEdit | None:
        return self._views.currentWidget().focused_text_view()

    def set_color_scheme(self, scheme: ColorScheme | None) -> None:
        self.worktree.set_color_scheme(scheme)
        self.history.set_color_scheme(scheme)

    @property
    def showing_history(self) -> bool:
        return self._views.currentWidget() is self.history

    def show_worktree(self) -> None:
        self._views.setCurrentWidget(self.worktree)

    def show_history(self) -> None:
        self._views.setCurrentWidget(self.history)

    @property
    def can_save_edit(self) -> bool:
        return not self.showing_history and self.worktree.can_save_edit

    def save_edit(self) -> None:
        if self.can_save_edit:
            self.worktree.save_edit()

    def _update_view_actions(self) -> None:
        self._return_button.setVisible(
            self.showing_history and self.worktree.has_unsaved_edit
        )
        self.sig_can_save_edit.emit(self.can_save_edit)
