"""The Changes pane for composing commits and acting on working tree files."""

from __future__ import annotations

# Standard library imports
from html import escape
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

# Third party imports
import qtawesome as qta
from qtpy import QT6
from qtpy.QtCore import QEvent, QRect, QSignalBlocker, QSize, Qt, Signal
from qtpy.QtGui import QColor, QFont, QKeySequence
from qtpy.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QShortcut,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from spyder.api.translations import _
from spyder.api.widgets.main_widget import PluginMainWidget
from spyder.utils.icon_manager import get_icon_by_extension_or_type
from spyder.utils.palette import SpyderPalette

# Local imports
from spyder_gitlens.git import CONFLICT_CODES
from spyder_gitlens.widgets import (
    ACTION_BUTTON_STYLE,
    _single_line,
    change_status_label,
    display_path,
)

if TYPE_CHECKING:
    # Standard library imports
    from collections.abc import Callable, Sequence

    # Third party imports
    from qtpy.QtCore import QModelIndex, QObject
    from qtpy.QtGui import QIcon, QPainter
    from spyder.api.plugins import SpyderPluginV2

    # Local imports
    from spyder_gitlens.git import Change, ChangeGroup, Status


PARENT_PATH_ROLE = Qt.UserRole + 1


def _status_color(family: str) -> QColor:
    """Choose a readable foreground from the theme's semantic colors."""
    background = QColor(SpyderPalette.COLOR_BACKGROUND_1).lightnessF()
    colors = (
        QColor(getattr(SpyderPalette, f"COLOR_{family}_{i}")) for i in range(1, 6)
    )
    return max(colors, key=lambda color: abs(color.lightnessF() - background))


class _ChangePathDelegate(QStyledItemDelegate):
    """Add a muted parent path when there is room after the native filename."""

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex
    ) -> None:
        super().paint(painter, option, index)
        parent = index.data(PARENT_PATH_ROLE)
        if not parent:
            return

        item = QStyleOptionViewItem(option)
        self.initStyleOption(item, index)
        style = item.widget.style()
        text_rect = style.subElementRect(QStyle.SE_ItemViewItemText, item, item.widget)
        margin = style.pixelMetric(QStyle.PM_FocusFrameHMargin, item, item.widget) + 1
        start = (
            text_rect.left()
            + margin
            + item.fontMetrics.horizontalAdvance(item.text)
            + 8
        )
        width = text_rect.right() - margin - start + 1
        if width < item.fontMetrics.horizontalAdvance("…"):
            return

        painter.save()
        font = QFont(item.font)
        font.setStrikeOut(False)
        painter.setFont(font)
        painter.setPen(QColor(SpyderPalette.COLOR_TEXT_3))
        painter.drawText(
            QRect(start, text_rect.top(), width, text_rect.height()),
            Qt.AlignLeft | Qt.AlignVCenter,
            item.fontMetrics.elidedText(parent, Qt.ElideMiddle, width),
        )
        painter.restore()


class SourceControlWidget(PluginMainWidget):
    """Compose commits and browse and act on changes in the active repository."""

    ENABLE_SPINNER = True

    sig_open_repository = Signal()
    sig_refresh = Signal()
    sig_open_terminal = Signal()
    sig_show_layout = Signal()
    sig_change_selected = Signal(object, bool)
    sig_stage = Signal(object)
    sig_stage_all = Signal()
    sig_unstage = Signal(object)
    sig_revert = Signal(object)
    sig_commit = Signal(str)

    def __init__(
        self, name: str, plugin: SpyderPluginV2, parent: QWidget | None = None
    ) -> None:
        super().__init__(name, plugin, parent)
        self._root: Path | None = None
        self._busy = False
        self._terminal_available = False
        self._has_staged_changes = False
        self._row_actions: list[QToolButton] = []
        self._pressed_item: QTreeWidgetItem | None = None

        self.repository_label = QLabel(_("No Git repository open"), self)
        self.repository_label.setTextFormat(Qt.PlainText)
        self.repository_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

        self.message = QPlainTextEdit(self)
        self.message.setAccessibleName(_("Commit message"))
        self.message.setFixedHeight(self.message.fontMetrics().lineSpacing() * 2 + 12)
        shortcut = QKeySequence("Ctrl+Return")
        self._shortcut_label = shortcut.toString(QKeySequence.NativeText)
        self.message.setPlaceholderText(_("Commit message"))
        self._commit_shortcuts = [
            QShortcut(key, self.message)
            for key in (shortcut, QKeySequence("Ctrl+Enter"))
        ]
        for commit_shortcut in self._commit_shortcuts:
            commit_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            commit_shortcut.activated.connect(self._commit)

        commit_label = _("Commit")
        self.commit_button = QPushButton(f"✓ {commit_label}", self)
        self.commit_button.setAccessibleName(commit_label)
        self.commit_button.setDefault(True)
        self.commit_button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.commit_button.setToolTip(
            _("Commit staged changes") + f" ({self._shortcut_label})"
        )
        self.commit_button.setStyleSheet(
            "QPushButton:disabled {"
            f"background-color: {SpyderPalette.COLOR_BACKGROUND_3};"
            f"border-color: {SpyderPalette.COLOR_BACKGROUND_4};"
            f"color: {SpyderPalette.COLOR_TEXT_1};"
            "}"
        )

        self.changes = QTreeWidget(self)
        self.changes.setStyleSheet(ACTION_BUTTON_STYLE)
        self.changes.setColumnCount(3)
        self.changes.setHeaderHidden(True)
        self.changes.setUniformRowHeights(True)
        self.changes.setIndentation(14)
        self.changes.setAccessibleName(_("Working tree changes"))
        self.changes.setItemDelegateForColumn(0, _ChangePathDelegate(self.changes))
        header = self.changes.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.setSectionResizeMode(1, QHeaderView.Fixed)
        header.setSectionResizeMode(2, QHeaderView.Fixed)
        header.resizeSection(1, 27)
        header.resizeSection(2, 48)
        self._row_height = max(24, self.changes.fontMetrics().height() + 6)
        icon_colors = {
            "color": SpyderPalette.ICON_1,
            "color_disabled": SpyderPalette.COLOR_TEXT_2,
        }
        self._stage_icon = qta.icon("mdi.plus-box", **icon_colors)
        self._unstage_icon = qta.icon("mdi.minus-box", **icon_colors)
        self._revert_icon = qta.icon("mdi.undo", **icon_colors)
        success = _status_color("SUCCESS")
        accent = _status_color("ACCENT")
        error = _status_color("ERROR")
        warn = _status_color("WARN")
        self._status_colors = {
            "A": success,
            "C": accent,
            "D": error,
            "M": warn,
            "R": accent,
            "T": warn,
            "U": success,
            "!": error,
        }
        self._default_status_color = QColor(SpyderPalette.COLOR_TEXT_1)

        self.error = QPlainTextEdit(self)
        self.error.setAccessibleName(_("Git error"))
        self.error.setReadOnly(True)
        self.error.setFixedHeight(self.error.fontMetrics().lineSpacing() * 3 + 12)
        self.error.hide()

        layout = QVBoxLayout()
        layout.addWidget(self.repository_label)
        layout.addWidget(self.message)
        layout.addWidget(self.commit_button)
        layout.addWidget(self.changes, 1)
        layout.addWidget(self.error)
        self.setLayout(layout)
        layout.setSpacing(6)

        self.changes.itemSelectionChanged.connect(self._on_selection_changed)
        self.changes.itemClicked.connect(self._on_item_clicked)
        self.changes.viewport().installEventFilter(self)
        self.commit_button.clicked.connect(self._commit)
        self.message.textChanged.connect(self._update_commit_action)

    def get_title(self) -> str:
        return _("Changes")

    def get_focus_widget(self) -> QWidget:
        return self.changes

    def setup(self) -> None:
        """Add repository, refresh, terminal and layout actions to the pane."""
        open_action = self.create_action(
            "open_repository",
            text=_("Open Git repository"),
            icon=self.create_icon("fileopen"),
            triggered=self.sig_open_repository.emit,
        )
        self.refresh_action = self.create_action(
            "refresh_repository",
            text=_("Refresh Git repository"),
            icon=self.create_icon("refresh"),
            triggered=self.sig_refresh.emit,
        )
        self.terminal_action = self.create_action(
            "open_repository_terminal",
            text=_("Open terminal at repository root"),
            icon=self.create_icon("ipython_console"),
            triggered=self.sig_open_terminal.emit,
        )
        layout_action = self.create_action(
            "show_gitlens_layout",
            text=_("Show GitLens layout"),
            icon=self.create_icon("GridFileIcon"),
            triggered=self.sig_show_layout.emit,
        )
        toolbar = self.get_main_toolbar()
        for action in (
            open_action,
            self.refresh_action,
            self.terminal_action,
            layout_action,
        ):
            self.add_item_to_toolbar(action, toolbar, section="repository")
        self.update_actions()

    def update_actions(self) -> None:
        """Update the enabled actions after changes to the worktree or message."""
        has_repository = self._root is not None
        can_change = has_repository and not self._busy
        self.refresh_action.setEnabled(can_change)
        self.terminal_action.setEnabled(has_repository and self._terminal_available)
        self.message.setEnabled(has_repository)
        self.message.setReadOnly(self._busy)
        for button in self._row_actions:
            button.setEnabled(can_change)
        self._update_commit_action()

    def _update_commit_action(self) -> None:
        can_commit = (
            self._root is not None
            and not self._busy
            and self._has_staged_changes
            and bool(self.message.toPlainText().strip())
        )
        self.commit_button.setEnabled(can_commit)
        for shortcut in self._commit_shortcuts:
            shortcut.setEnabled(can_commit)

    def set_repository(self, root: Path | None, branch: str = "") -> None:
        """Show the active repository and the commit destination branch."""
        self._root = root
        placeholder = _("Commit message")
        if root is None:
            self.repository_label.setText(_("No Git repository open"))
            self.repository_label.setToolTip("")
        else:
            name = _single_line(root.name or str(root))
            branch = _single_line(branch)
            self.repository_label.setText(f"{branch}  ·  {name}" if branch else name)
            self.repository_label.setToolTip(
                f"<span>{escape(_single_line(str(root)))}</span>"
            )
            if branch:
                placeholder = _("Commit on {branch} ({shortcut})").format(
                    branch=branch, shortcut=self._shortcut_label
                )
        self.message.setPlaceholderText(placeholder)
        self.update_actions()

    def set_changes(
        self,
        status: Status | None,
        selected: tuple[ChangeGroup, Change] | None = None,
        *,
        preserve_view: bool = False,
    ) -> None:
        """Replace the staged and current groups while restoring file selection."""
        staged_expanded = pending_expanded = True
        scrollbar = self.changes.verticalScrollBar()
        scroll_position = scrollbar.value()
        if preserve_view and self.changes.topLevelItemCount():
            if self._has_staged_changes:
                staged_expanded = self.changes.topLevelItem(0).isExpanded()
            pending = self.changes.topLevelItem(int(self._has_staged_changes))
            pending_expanded = pending.isExpanded()

        self._has_staged_changes = bool(status and status.staged)
        self._pressed_item = None
        with QSignalBlocker(self.changes):
            self._row_actions.clear()
            self.changes.clear()
            if status is not None:
                staged = [("staged", change) for change in status.staged]
                current = [("unstaged", change) for change in status.unstaged]
                current.extend(("untracked", change) for change in status.untracked)
                if staged:
                    heading = self._add_group(_("Staged Changes"), staged, selected)
                    heading.setExpanded(staged_expanded)
                pending = self._add_group(_("Changes"), current, selected)
                pending.setExpanded(pending_expanded)
                if current:
                    self._add_actions(
                        pending,
                        [
                            (
                                self._stage_icon,
                                _("Stage all changes"),
                                self.sig_stage_all.emit,
                            )
                        ],
                    )
        if preserve_view:
            self.changes.doItemsLayout()
            scrollbar.setValue(scroll_position)
        self.update_actions()

    def set_busy(self, busy: bool) -> None:
        """Indicate an ongoing Git operation and prevent further writes."""
        if self._busy == busy:
            return
        self._busy = busy
        if busy:
            self.start_spinner()
        else:
            self.stop_spinner()
        self.update_actions()

    def set_error(self, message: str) -> None:
        """Show the latest Git failure until the next refresh or operation."""
        self.error.setPlainText(message)
        self.error.setVisible(bool(message))

    def set_terminal_available(self, available: bool) -> None:
        """Enable the terminal action when Spyder Terminal is loaded."""
        self._terminal_available = available
        self.update_actions()

    def clear_commit_message(self) -> None:
        """Clear the editor after a successful commit."""
        self.message.clear()

    def clear_selection(self) -> None:
        """Clear file selection without requesting a new diff."""
        self._pressed_item = None
        with QSignalBlocker(self.changes):
            self.changes.setCurrentItem(None)
            self.changes.clearSelection()

    def select_change(self, selection: tuple[ChangeGroup, Change]) -> None:
        """Select a file whose comparison is already open."""
        for index in range(self.changes.topLevelItemCount()):
            group = self.changes.topLevelItem(index)
            for child in range(group.childCount()):
                item = group.child(child)
                if item.data(0, Qt.UserRole) == selection:
                    with QSignalBlocker(self.changes):
                        self.changes.setCurrentItem(item)
                    return

    def _add_group(
        self,
        title: str,
        entries: Sequence[tuple[ChangeGroup, Change]],
        selected: tuple[ChangeGroup, Change] | None,
    ) -> QTreeWidgetItem:
        heading = QTreeWidgetItem(self.changes, [f"{title} ({len(entries)})"])
        heading.setFlags(heading.flags() & ~Qt.ItemIsSelectable)
        heading.setSizeHint(0, QSize(0, self._row_height))
        font = self.changes.font()
        font.setBold(True)
        heading.setFont(0, font)
        for group, change in entries:
            item = self._add_file(heading, group, change)
            if selected == (group, change):
                self.changes.setCurrentItem(item)
        return heading

    def _add_file(
        self, heading: QTreeWidgetItem, group: ChangeGroup, change: Change
    ) -> QTreeWidgetItem:
        conflict = change.code in CONFLICT_CODES
        if conflict:
            code = "!"
        elif group == "untracked":
            code = "U"
        else:
            code = change.code
        label = change_status_label(change.code)
        color = self._status_colors.get(code, self._default_status_color)
        git_path = PurePosixPath(change.path)
        name = _single_line(git_path.name)
        path = display_path(change)

        item = QTreeWidgetItem(heading, [name, code])
        if code == "D":
            font = item.font(0)
            font.setStrikeOut(True)
            item.setFont(0, font)
        item.setData(0, Qt.UserRole, (group, change))
        if git_path.parent != PurePosixPath("."):
            item.setData(0, PARENT_PATH_ROLE, _single_line(str(git_path.parent)))
        item.setSizeHint(0, QSize(0, self._row_height))
        icon_path = (
            str(self._root / change.path) if self._root is not None else change.path
        )
        item.setIcon(0, get_icon_by_extension_or_type(icon_path, 1.0))
        item.setTextAlignment(1, Qt.AlignCenter)
        item.setForeground(1, color)
        item.setToolTip(0, f"<span>{escape(path)}</span>")
        item.setToolTip(1, label)
        item.setData(0, Qt.AccessibleTextRole, path)
        item.setData(1, Qt.AccessibleTextRole, label)

        if group == "staged":
            actions = [
                (
                    self._unstage_icon,
                    _("Unstage {file}").format(file=path),
                    lambda: self.sig_unstage.emit(change),
                )
            ]
        else:
            actions = []
            if not conflict:
                revert = (
                    _("Delete untracked file {file}")
                    if group == "untracked"
                    else _("Discard changes to {file}")
                )
                actions.append(
                    (
                        self._revert_icon,
                        revert.format(file=path),
                        lambda: self.sig_revert.emit((group, change)),
                    )
                )
            actions.append(
                (
                    self._stage_icon,
                    _("Stage {file}").format(file=path),
                    lambda: self.sig_stage.emit(change),
                )
            )
        self._add_actions(item, actions)
        return item

    def _add_actions(
        self,
        item: QTreeWidgetItem,
        actions: Sequence[tuple[QIcon, str, Callable[[], None]]],
    ) -> None:
        controls = QWidget(self.changes)
        layout = QHBoxLayout(controls)
        layout.setContentsMargins(0, 0, 2, 0)
        layout.setSpacing(1)
        layout.addStretch()
        for icon, label, callback in actions:
            button = QToolButton(controls)
            button.setIcon(icon)
            button.setFixedSize(21, 21)
            button.setIconSize(QSize(15, 15))
            button.setFocusPolicy(Qt.StrongFocus)
            button.setAccessibleName(label)
            button.setToolTip(f"<span>{escape(label)}</span>")
            button.clicked.connect(callback)
            layout.addWidget(button)
            self._row_actions.append(button)
        self.changes.setItemWidget(item, 2, controls)

    def _on_selection_changed(self) -> None:
        selected = self.changes.selectedItems()
        item = selected[0] if selected else None
        focus_diff = item is not None and item is self._pressed_item
        self._pressed_item = None
        selection = item.data(0, Qt.UserRole) if item is not None else None
        self.sig_change_selected.emit(selection, focus_diff)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """Identify mouse selections and clicks on an already selected row."""
        if (
            watched is self.changes.viewport()
            and event.type() == QEvent.MouseButtonPress
        ):
            self._pressed_item = None
            if event.button() == Qt.LeftButton:
                position = event.position().toPoint() if QT6 else event.pos()
                self._pressed_item = self.changes.itemAt(position)
        return super().eventFilter(watched, event)

    def _on_item_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        repeated_click = item is self._pressed_item and item.isSelected()
        self._pressed_item = None
        if repeated_click:
            self.sig_change_selected.emit(item.data(0, Qt.UserRole), True)

    def _commit(self) -> None:
        if self.commit_button.isEnabled():
            self.sig_commit.emit(self.message.toPlainText())
