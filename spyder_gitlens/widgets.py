"""The Source Diff pane and shared file display helpers."""

from __future__ import annotations

# Standard library imports
from collections.abc import Sequence
from html import escape
from typing import TYPE_CHECKING

# Third party imports
from qtpy.QtCore import QPoint, QRect, Qt, Signal
from qtpy.QtGui import (
    QColor,
    QImage,
    QPainter,
    QTextBlockFormat,
    QTextCursor,
    QTextFormat,
)
from qtpy.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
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

if TYPE_CHECKING:
    # Standard library imports
    from collections.abc import Iterator

    # Third party imports
    from qtpy.QtGui import QPaintEvent, QResizeEvent, QWheelEvent
    from spyder.api.plugins import SpyderPluginV2

    # Local imports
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
    """Paint file line numbers beside the selectable editor text."""

    def __init__(self, editor: _DiffEditor) -> None:
        super().__init__(editor)
        self.editor = editor

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setFont(self.editor.font())
        painter.setPen(QColor(SpyderPalette.COLOR_TEXT_3))
        for row, top, height in self.editor.visible_lines():
            if row < len(self.editor.line_numbers):
                number = self.editor.line_numbers[row]
                if number is not None:
                    painter.drawText(
                        0,
                        top,
                        self.width() - 4,
                        height,
                        Qt.AlignRight | Qt.AlignVCenter,
                        str(number),
                    )


class _DiffEditor(QTextEdit):
    """Show read-only file contents with line numbers and optional changed rows."""

    sig_viewport_changed = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.line_numbers: list[int | None] = []
        self._line_height = 0
        self._number_gutter = _DiffLineNumbers(self)
        self.setReadOnly(True)
        self.setLineWrapMode(QTextEdit.NoWrap)
        self.setFont(SpyderFontsMixin.get_font(SpyderFontType.Monospace))
        # Reserve equal horizontal-scrollbar space when only one side has long lines.
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.verticalScrollBar().valueChanged.connect(self._position_numbers)

    def set_rows(
        self,
        lines: Sequence[str | None],
        numbers: list[int | None],
        changed_lines: Sequence[int] = (),
        color: str = SpyderPalette.COLOR_TEXT_1,
    ) -> None:
        """Fill the editor while keeping missing lines aligned with the other side."""
        self.line_numbers = numbers
        digits = len(
            str(max((number for number in numbers if number is not None), default=0))
        )
        width = self.fontMetrics().horizontalAdvance("9") * digits + 9
        self.setViewportMargins(width, 0, 0, 0)
        self.setExtraSelections([])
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

        if changed_lines:
            background = QColor(color)
            background.setAlpha(80)
            selections = []
            for row in changed_lines:
                selection = QTextEdit.ExtraSelection()
                selection.cursor = QTextCursor(self.document().findBlockByNumber(row))
                selection.format.setBackground(background)
                selection.format.setProperty(QTextFormat.FullWidthSelection, True)
                selections.append(selection)
            self.setExtraSelections(selections)
        self._position_numbers()

    def clear_rows(self) -> None:
        """Release the previous text, line numbers, and highlighting."""
        self.line_numbers = []
        self.setExtraSelections([])
        self.clear()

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
    """Compare original and current file contents and request hunk actions."""

    sig_revert_hunk = Signal(int)
    sig_stage_hunk = Signal(int)

    def __init__(
        self, name: str, plugin: SpyderPluginV2, parent: QWidget | None = None
    ) -> None:
        super().__init__(name, plugin, parent)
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

        layout = QVBoxLayout()
        layout.addWidget(self.title)
        layout.addWidget(self._pages, 1)
        self.setLayout(layout)
        layout.setSpacing(6)

        original_scroll = self.original.verticalScrollBar()
        current_scroll = self.current.verticalScrollBar()
        original_scroll.valueChanged.connect(current_scroll.setValue)
        current_scroll.valueChanged.connect(original_scroll.setValue)
        self.original.sig_viewport_changed.connect(self._position_actions)
        self.clear_diff()

    def get_title(self) -> str:
        return _("Source Diff")

    def get_focus_widget(self) -> QWidget:
        page = self._pages.currentWidget()
        return self.current if page is self.comparison else page

    def setup(self) -> None:
        pass

    def update_actions(self) -> None:
        pass

    def set_diff(
        self,
        title: str,
        comparison: DiffComparison,
        *,
        keep_scroll: bool = False,
        original_path: str | None = None,
        current_path: str | None = None,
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
        self._set_comparison_paths(original_path, current_path)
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
            SpyderPalette.COLOR_ERROR_2,
        )
        self.current.set_rows(
            [row.current for row in rows],
            [row.current_number for row in rows],
            [
                i
                for i, row in enumerate(rows)
                if row.hunk_index is not None and row.current is not None
            ],
            SpyderPalette.COLOR_SUCCESS_2,
        )
        self._set_actions(comparison)
        for bar, position in zip(scrollbars, positions):
            bar.setValue(position)
        self.original.verticalScrollBar().setValue(scrollbars[0].value())

    def set_snapshot(self, title: str, lines: Sequence[str]) -> None:
        """Show the saved file in one read-only editor without diff markings."""
        self._set_title(title)
        self.snapshot.setAccessibleDescription(_single_line(title))
        contents = lines or ("",)
        self.snapshot.set_rows(contents, list(range(1, len(contents) + 1)))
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
