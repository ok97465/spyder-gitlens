"""The Source Diff pane and shared file display helpers."""

from __future__ import annotations

# Standard library imports
from collections.abc import Sequence
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Literal

# Third party imports
from qtpy.QtCore import QPoint, QRect, Qt, Signal
from qtpy.QtGui import (
    QColor,
    QFont,
    QImage,
    QKeySequence,
    QPainter,
    QPalette,
    QShortcut,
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
from spyder.utils.palette import SpyderPalette

# Local imports
from spyder_gitlens.diff_colors import contrast_ratio, readable_foreground
from spyder_gitlens.diff_highlight import DiffHighlight

if TYPE_CHECKING:
    # Standard library imports
    from collections.abc import Iterator

    # Third party imports
    from qtpy.QtGui import QPaintEvent, QResizeEvent, QWheelEvent
    from spyder.api.plugins import SpyderPluginV2

    # Local imports
    from spyder_gitlens.diff_highlight import ColorScheme
    from spyder_gitlens.git import Change, DiffComparison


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

CONFLICT_CODES = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})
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
        for row, top, height in self.editor.visible_lines():
            number = self.editor.line_number(row)
            if number is None:
                continue
            if row in self.editor.changed_rows:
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
        if change is not None and changed_lines:
            self.changed_rows = frozenset(changed_lines)
            self.change_marker, role = _CHANGE_MARKS[change]
            self._change_colors = tuple(
                getattr(SpyderPalette, f"COLOR_{role}_{shade}") for shade in range(1, 6)
            )
        self.setPlainText(
            "\n".join(
                (line or "")
                .replace("\r", "\\r")
                .replace("\u2028", "\\u2028")
                .replace("\u2029", "\\u2029")
                for line in lines
            )
        )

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
        self._highlight = DiffHighlight(
            self,
            path,
            scheme,
            numbers,
            change_color=self._change_colors[1] if self._change_colors else None,
        )
        self._refresh_colors()
        self._resize_gutter()

    def set_edit_text(self, text: str, path: str, scheme: ColorScheme | None) -> None:
        """Load the working file in its own document without alignment rows."""
        self.clear_rows()
        self._editing = True
        self._line_height = self.fontMetrics().lineSpacing()
        self.setPlainText(text)
        self._highlight = DiffHighlight(self, path, scheme)
        self._refresh_colors()
        self.document().setModified(False)
        self.setReadOnly(False)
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
        if self.changed_rows:
            selections = []
            for row in sorted(self.changed_rows):
                selection = QTextEdit.ExtraSelection()
                selection.cursor = QTextCursor(self.document().findBlockByNumber(row))
                selection.format.setBackground(highlight.changed_background)
                selection.format.setProperty(QTextFormat.FullWidthSelection, True)
                selections.append(selection)
            self.setExtraSelections(selections)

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
            height = round(rect.height()) if self._editing else self._line_height
            yield block.blockNumber(), round(top), height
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


class SourceDiffWidget(PluginMainWidget):
    """Compare file versions, edit the working file, and request hunk actions."""

    sig_revert_hunk = Signal(int)
    sig_stage_hunk = Signal(int)
    sig_edit_requested = Signal()
    sig_save_edit = Signal(str)
    sig_cancel_edit = Signal()

    def __init__(
        self, name: str, plugin: SpyderPluginV2, parent: QWidget | None = None
    ) -> None:
        super().__init__(name, plugin, parent)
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

        sides = QGridLayout(self.comparison)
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

        self._preview = QWidget(self)
        self._edit_button = QPushButton(_("Edit Working File"), self._preview)
        self._edit_button.clicked.connect(self.sig_edit_requested)
        preview_header = QHBoxLayout()
        preview_header.addWidget(self.title, 1)
        preview_header.addWidget(self._edit_button)
        preview_layout = QVBoxLayout(self._preview)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.setSpacing(6)
        preview_layout.addLayout(preview_header)
        preview_layout.addWidget(self._pages, 1)

        self._edit_page = QWidget(self)
        self._edit_title = QLabel(self._edit_page)
        self._edit_title.setTextFormat(Qt.PlainText)
        self._edit_title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._edit_error = QLabel(self._edit_page)
        self._edit_error.setTextFormat(Qt.PlainText)
        self._edit_error.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._edit_error.setWordWrap(True)
        self._edit_editor = _DiffEditor(self._edit_page)
        self._edit_editor.setAccessibleName(_("Working file editor"))
        self._edit_editor.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._edit_editor.document().modificationChanged.connect(
            self._update_edit_actions
        )
        self._save_button = QPushButton(_("Save"), self._edit_page)
        self._save_button.clicked.connect(self._save_edit)
        self._save_shortcut = QShortcut(QKeySequence.Save, self._edit_page)
        self._save_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self._save_shortcut.activated.connect(self._save_edit)
        self._cancel_button = QPushButton(_("Cancel"), self._edit_page)
        self._cancel_button.clicked.connect(self.sig_cancel_edit)
        edit_header = QHBoxLayout()
        edit_header.addWidget(self._edit_title, 1)
        edit_header.addWidget(self._save_button)
        edit_header.addWidget(self._cancel_button)
        edit_layout = QVBoxLayout(self._edit_page)
        edit_layout.setContentsMargins(0, 0, 0, 0)
        edit_layout.setSpacing(6)
        edit_layout.addLayout(edit_header)
        edit_layout.addWidget(self._edit_error)
        edit_layout.addWidget(self._edit_editor, 1)

        self._views = QStackedWidget(self)
        self._views.addWidget(self._preview)
        self._views.addWidget(self._edit_page)
        layout = QVBoxLayout(self)
        layout.addWidget(self._views)

        original_scroll = self.original.verticalScrollBar()
        current_scroll = self.current.verticalScrollBar()
        original_scroll.valueChanged.connect(current_scroll.setValue)
        current_scroll.valueChanged.connect(original_scroll.setValue)
        self.original.sig_viewport_changed.connect(self._position_actions)
        self.clear_diff()
        self._update_edit_actions()

    def get_title(self) -> str:
        return _("Source Diff")

    def get_focus_widget(self) -> QWidget:
        if self._views.currentWidget() is self._edit_page:
            return self._edit_editor
        page = self._pages.currentWidget()
        return self.current if page is self.comparison else page

    def setup(self) -> None:
        pass

    def update_actions(self) -> None:
        pass

    def set_color_scheme(self, scheme: ColorScheme | None) -> None:
        """Use Spyder's selected syntax theme for every text view."""
        if self._scheme == scheme:
            return
        self._scheme = scheme
        for editor in (self.original, self.current, self.snapshot, self._edit_editor):
            editor.set_color_scheme(scheme)

    def set_diff(
        self,
        title: str,
        comparison: DiffComparison,
        *,
        path: str,
        old_path: str | None = None,
        keep_scroll: bool = False,
    ) -> None:
        """Show aligned original and current lines and the permitted hunk actions."""
        rows = comparison.rows
        if not rows:
            self.set_file_status(
                title, comparison.message or _("No diff for this file.")
            )
            return

        scrollbars = (
            self.current.verticalScrollBar(),
            self.original.horizontalScrollBar(),
            self.current.horizontalScrollBar(),
        )
        positions = (
            tuple(bar.value() for bar in scrollbars) if keep_scroll else (0, 0, 0)
        )
        self._set_title(title)
        self.clear_hunk_actions()
        self._set_comparison_paths(old_path, path if old_path is not None else None)
        self._comparison_message.setText(comparison.message)
        self._comparison_message.setVisible(bool(comparison.message))
        self._show_page(self.comparison)
        self.original.set_rows(
            [row.original for row in rows],
            [row.original_number for row in rows],
            [
                i
                for i, row in enumerate(rows)
                if row.hunk_index is not None and row.original is not None
            ],
            change="deletion",
            path=old_path if old_path is not None else path,
            scheme=self._scheme,
        )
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
        self._set_actions(comparison)
        for bar, position in zip(scrollbars, positions):
            bar.setValue(position)
        self.original.verticalScrollBar().setValue(scrollbars[0].value())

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

    def set_edit_available(self, available: bool) -> None:
        self._edit_available = available
        self._update_edit_actions()

    @property
    def has_unsaved_edit(self) -> bool:
        return self._edit_editor.document().isModified()

    def start_edit(self, path: str, text: str) -> None:
        """Open the working file and keep its draft while previews refresh."""
        self._edit_title.setText(
            _("Editing {file}").format(file=_single_line(Path(path).name))
        )
        self._edit_title.setToolTip(f"<span>{escape(_single_line(path))}</span>")
        self.set_edit_error("")
        self._edit_editor.set_edit_text(text, path, self._scheme)
        if self._pages.currentWidget() is self.comparison:
            first_row = self.current.cursorForPosition(QPoint()).blockNumber()
            line = next(
                (n for n in self.current.line_numbers[first_row:] if n is not None), 1
            )
            block = self._edit_editor.document().findBlockByNumber(line - 1)
            if block.isValid():
                self._edit_editor.setTextCursor(QTextCursor(block))
        self._views.setCurrentWidget(self._edit_page)
        self._edit_editor.setFocus()
        self._edit_editor.ensureCursorVisible()
        self._update_edit_actions()

    def finish_edit(self) -> None:
        self._views.setCurrentWidget(self._preview)
        self._edit_editor.clear_rows()
        self._edit_editor.document().setModified(False)
        self.get_focus_widget().setFocus()

    def set_edit_error(self, message: str) -> None:
        self._edit_error.setText(message)
        self._edit_error.setVisible(bool(message))

    def set_saving(self, saving: bool) -> None:
        self._saving = saving
        self._edit_editor.setReadOnly(saving)
        self._update_edit_actions()

    def _update_edit_actions(self) -> None:
        self._edit_button.setVisible(self._edit_available)
        self._edit_button.setEnabled(not self._busy)
        can_save = self.has_unsaved_edit and not self._saving and not self._busy
        self._save_button.setEnabled(can_save)
        self._save_shortcut.setEnabled(can_save)
        self._cancel_button.setEnabled(not self._saving)

    def _save_edit(self) -> None:
        if self._save_button.isEnabled():
            # Keep literal spaces such as NBSP while restoring paragraph breaks.
            self.sig_save_edit.emit(
                self._edit_editor.document().toRawText().replace("\u2029", "\n")
            )

    def _set_comparison_paths(
        self, original_path: str | None, current_path: str | None
    ) -> None:
        for heading, editor, side, path in (
            (self.original_heading, self.original, _("Original"), original_path),
            (self.current_heading, self.current, _("Current"), current_path),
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
            self.clear_hunk_actions()
            self.original.clear_rows()
            self.current.clear_rows()

    def set_busy(self, busy: bool) -> None:
        """Disable hunk actions until the current write finishes."""
        if self._busy == busy:
            return
        self._busy = busy
        for controls in self._hunk_controls.values():
            controls.setEnabled(not busy)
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
            controls.setEnabled(not self._busy)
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
