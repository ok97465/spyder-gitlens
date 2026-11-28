"""Spyder's commit history and changed-file browser."""

from __future__ import annotations

# Standard library imports
from collections.abc import Sequence
from html import escape
from typing import TYPE_CHECKING

# Third party imports
from qtpy.QtCore import QEvent, QPointF, QRect, QSignalBlocker, Qt, Signal
from qtpy.QtGui import QColor, QFont, QFontMetrics, QPainter, QPalette, QPen
from qtpy.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLabel,
    QSizePolicy,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from spyder.api.translations import _
from spyder.api.widgets.main_widget import PluginMainWidget
from spyder.utils.palette import SpyderPalette

# Local imports
from spyder_gitlens.widgets import _single_line, change_status_label, display_path

if TYPE_CHECKING:
    # Third party imports
    from qtpy.QtCore import QModelIndex, QObject
    from spyder.api.plugins import SpyderPluginV2

    # Local imports
    from spyder_gitlens.git import Change, Commit, Status


GRAPH_ROLE = Qt.UserRole + 1
REFS_ROLE = Qt.UserRole + 2
LANE_WIDTH = 12
LANES, HASH, SUBJECT, AUTHOR, REFS = range(5)
REF_ORDER = {"head": 0, "upstream": 1, "local": 2, "other": 3}


class _LaneDelegate(QStyledItemDelegate):
    """Paint the commit topology over the native row background."""

    def __init__(self, parent: QTreeWidget) -> None:
        super().__init__(parent)
        self.lane_count = 1
        background = QColor(SpyderPalette.COLOR_BACKGROUND_1).lightnessF()
        self.accent = max(
            map(
                QColor,
                (
                    SpyderPalette.COLOR_ACCENT_3,
                    SpyderPalette.COLOR_ACCENT_4,
                    SpyderPalette.COLOR_ACCENT_5,
                ),
            ),
            key=lambda color: abs(color.lightnessF() - background),
        )

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex
    ) -> None:
        super().paint(painter, option, index)
        graph = index.data(GRAPH_ROLE)
        if graph is None:
            return

        lane, incoming_count, outgoing, is_head = graph
        rect = option.rect
        spacing = min(LANE_WIDTH, rect.width() / self.lane_count)
        lane_x = rect.left() + spacing / 2
        center = rect.center().y() + 0.5
        selected = option.state & QStyle.State_Selected
        accent = (
            option.palette.color(QPalette.HighlightedText) if selected else self.accent
        )

        painter.save()
        painter.setClipRect(rect)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(accent, 1.25))
        for incoming_lane in range(incoming_count):
            x = lane_x + incoming_lane * spacing
            painter.drawLine(QPointF(x, rect.top()), QPointF(x, center))
        for start, end in outgoing:
            painter.drawLine(
                QPointF(lane_x + start * spacing, center),
                QPointF(lane_x + end * spacing, rect.bottom() + 1),
            )
        node = QPointF(lane_x + lane * spacing, center)
        if is_head:
            painter.setBrush(
                option.palette.color(QPalette.Highlight if selected else QPalette.Base)
            )
            radius = min(4.5, spacing * 0.45)
            painter.drawEllipse(node, radius, radius)
        painter.setBrush(accent)
        radius = min(2.5, spacing * 0.28)
        painter.drawEllipse(node, radius, radius)
        painter.restore()


class _RefDelegate(QStyledItemDelegate):
    """Draw compact reference labels aligned to the end of a history row."""

    _padding = 5
    _gap = 4

    def __init__(self, parent: QTreeWidget, accent: QColor) -> None:
        super().__init__(parent)
        self._accent = accent
        self._muted = QColor(SpyderPalette.COLOR_TEXT_2)

    def total_width(
        self,
        refs: Sequence[tuple[str, str]],
        metrics: QFontMetrics,
        head_metrics: QFontMetrics,
    ) -> int:
        """Measure the space for the complete set of reference labels."""
        if not refs:
            return 0
        return (
            sum(
                (head_metrics if kind == "head" else metrics).horizontalAdvance(label)
                + 2 * self._padding
                + self._gap
                for label, kind in refs
            )
            + self._gap
        )

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex
    ) -> None:
        styled = QStyleOptionViewItem(option)
        self.initStyleOption(styled, index)
        styled.text = ""
        widget = self.parent()
        widget.style().drawControl(QStyle.CE_ItemViewItem, styled, painter, widget)

        refs = index.data(REFS_ROLE)
        if not refs:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setClipRect(styled.rect)
        font = styled.font
        head_font = QFont(font)
        head_font.setBold(True)
        metrics = styled.fontMetrics
        head_metrics = QFontMetrics(head_font)
        remaining_width = styled.rect.width() - 2 * self._gap
        shown = []
        for label, kind in refs:
            label_metrics = head_metrics if kind == "head" else metrics
            available = remaining_width - 2 * self._padding
            if available < label_metrics.horizontalAdvance("…"):
                break
            text = label_metrics.elidedText(label, Qt.ElideRight, available)
            width = label_metrics.horizontalAdvance(text) + 2 * self._padding
            shown.append((text, kind, width))
            remaining_width -= width + self._gap

        right = styled.rect.right() + 1 - self._gap
        height = max(1, styled.rect.height() - self._gap)
        selected = styled.state & QStyle.State_Selected
        for text, kind, width in reversed(shown):
            rect = QRect(right - width, styled.rect.top() + 2, width, height)
            painter.setFont(head_font if kind == "head" else font)
            color = styled.palette.color(QPalette.Text)
            if selected:
                color = styled.palette.color(QPalette.HighlightedText)
            elif kind == "other":
                color = self._muted

            if kind != "other":
                accent = color if selected or kind == "local" else self._accent
                fill = QColor(accent)
                fill.setAlpha(35 if kind == "head" else 20)
                outline = QColor(accent)
                outline.setAlpha(130 if kind in ("head", "upstream") else 45)
                painter.setBrush(fill)
                painter.setPen(outline)
                painter.drawRoundedRect(rect.adjusted(0, 0, -1, -1), 3, 3)
            painter.setPen(color)
            painter.drawText(rect, Qt.AlignCenter, text)
            right -= width + self._gap
        painter.restore()


class GraphWidget(PluginMainWidget):
    """Browse branches, commit relationships, and the selected commit's files."""

    ENABLE_SPINNER = True

    sig_commit_selected = Signal(object)
    sig_file_selected = Signal(object)
    sig_refresh = Signal()

    def __init__(
        self, name: str, plugin: SpyderPluginV2, parent: QWidget | None = None
    ) -> None:
        super().__init__(name, plugin, parent)
        self._busy = False
        self._has_repository = False
        self._head_item: QTreeWidgetItem | None = None
        self._hash_width = 0
        self._author_width = 0
        self._refs_width = 0

        self.tracking_label = QLabel(self)
        self.tracking_label.setTextFormat(Qt.PlainText)
        self.tracking_label.setAccessibleName(_("Branch tracking"))
        self.tracking_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.tracking_label.hide()

        self.history = QTreeWidget(self)
        self.history.setHeaderLabels(
            ["", _("Hash"), _("Commit"), _("Author"), _("Refs")]
        )
        self.history.setHeaderHidden(True)
        self.history.setRootIsDecorated(False)
        self.history.setUniformRowHeights(True)
        self.history.setAccessibleName(_("Commit history"))
        self.history.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.history.setSelectionBehavior(QAbstractItemView.SelectRows)
        header = self.history.header()
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(0)
        header.setSectionResizeMode(QHeaderView.Fixed)
        header.setSectionResizeMode(SUBJECT, QHeaderView.Stretch)
        self._lane_delegate = _LaneDelegate(self.history)
        self._refs_delegate = _RefDelegate(self.history, self._lane_delegate.accent)
        self.history.setItemDelegateForColumn(LANES, self._lane_delegate)
        self.history.setItemDelegateForColumn(REFS, self._refs_delegate)

        self.files = QTreeWidget(self)
        self.files.setHeaderLabels([_("Changed files"), ""])
        self.files.setRootIsDecorated(False)
        self.files.setUniformRowHeights(True)
        self.files.setAccessibleName(_("Commit files"))
        file_header = self.files.header()
        file_header.setStretchLastSection(False)
        file_header.setSectionResizeMode(0, QHeaderView.Stretch)
        file_header.setSectionResizeMode(1, QHeaderView.ResizeToContents)

        splitter = QSplitter(Qt.Vertical, self)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self.history)
        splitter.addWidget(self.files)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)

        layout = QVBoxLayout()
        layout.addWidget(self.tracking_label)
        layout.addWidget(splitter)
        self.setLayout(layout)

        self.history.viewport().installEventFilter(self)
        self.history.itemSelectionChanged.connect(self._on_commit_selected)
        self.files.itemSelectionChanged.connect(self._on_file_selected)

    def get_title(self) -> str:
        return _("Graph")

    def get_focus_widget(self) -> QWidget:
        return self.history

    def setup(self) -> None:
        """Add history actions and the current branch's tracking status."""
        self.refresh_action = self.create_action(
            "refresh_graph",
            text=_("Refresh Git history"),
            icon=self.create_icon("refresh"),
            triggered=self.sig_refresh.emit,
        )
        self.head_action = self.create_action(
            "show_graph_head",
            text=_("Show HEAD in Git history"),
            icon=self.create_icon("history"),
            triggered=self._reveal_head,
        )
        toolbar = self.get_main_toolbar()
        for item in (self.refresh_action, self.head_action):
            self.add_item_to_toolbar(item, toolbar=toolbar, section="history")
        self.update_actions()

    def update_actions(self) -> None:
        """Update the actions for the current repository and commit range."""
        self.refresh_action.setEnabled(self._has_repository and not self._busy)
        self.head_action.setEnabled(self._head_item is not None and not self._busy)

    def _set_tracking(self, status: Status | None) -> None:
        """Show the difference from the locally known upstream branch."""
        if status is None:
            text, tooltip = "", ""
        elif status.upstream is None:
            text = _("No upstream")
            tooltip = _("The current branch has no upstream tracking branch.")
        else:
            text = (
                f"↑{status.ahead}  ↓{status.behind}  ·  {_single_line(status.upstream)}"
            )
            tooltip = _(
                "{branch} tracks {upstream}. {ahead} ahead, {behind} behind "
                "the locally known upstream."
            ).format(
                branch=status.branch,
                upstream=status.upstream,
                ahead=status.ahead,
                behind=status.behind,
            )

        self.tracking_label.setText(text)
        self.tracking_label.setVisible(status is not None)
        self.tracking_label.setToolTip(f"<span>{escape(_single_line(tooltip))}</span>")
        self.tracking_label.setAccessibleDescription(tooltip)

    def set_history(
        self,
        status: Status | None,
        commits: Sequence[Commit],
        selected: Commit | None = None,
    ) -> None:
        """Set topologically ordered history and connect rows by Git parent ID."""
        self._has_repository = status is not None
        self._set_tracking(status)
        upstream = status.upstream if status is not None else None
        upstream_ref = self._find_upstream_ref(commits, upstream)
        visible_commits = {commit.oid for commit in commits}
        lanes: list[str] = []
        lane_count = 1
        rows = []
        selected_item = None
        self._head_item = None
        self._hash_width = 0
        self._author_width = 0
        self._refs_width = 0
        metrics = self.history.fontMetrics()
        head_font = self.history.font()
        head_font.setBold(True)
        head_metrics = QFontMetrics(head_font)
        muted = QColor(SpyderPalette.COLOR_TEXT_2)

        for commit in commits:
            incoming_count = len(lanes)
            if commit.oid not in lanes:
                lanes.append(commit.oid)
            node_lane = lanes.index(commit.oid)
            parents = dict.fromkeys(
                parent for parent in commit.parents if parent in visible_commits
            )
            # Replace the node's lane with its new parents. Existing parents
            # stay in their lanes so branches converge at the same node.
            next_lanes = lanes.copy()
            next_lanes.pop(node_lane)
            next_lanes[node_lane:node_lane] = [
                parent for parent in parents if parent not in next_lanes
            ]
            positions = {oid: index for index, oid in enumerate(next_lanes)}
            outgoing = [
                (index, positions[oid])
                for index, oid in enumerate(lanes)
                if index != node_lane
            ]
            outgoing.extend((node_lane, positions[parent]) for parent in parents)

            subject = _single_line(commit.subject)
            author = _single_line(commit.author)
            item = QTreeWidgetItem(["", commit.short_oid, subject, author, ""])
            refs = self._set_references(item, commit, upstream, upstream_ref)
            is_head = any(kind == "head" for _label, kind in refs)
            item.setData(LANES, Qt.UserRole, commit)
            item.setData(
                LANES, GRAPH_ROLE, (node_lane, incoming_count, outgoing, is_head)
            )
            item.setForeground(HASH, muted)
            item.setForeground(AUTHOR, muted)
            if is_head:
                self._head_item = item
                item.setFont(SUBJECT, head_font)
            if selected is not None and selected.oid == commit.oid:
                selected_item = item

            self._hash_width = max(
                self._hash_width, metrics.horizontalAdvance(commit.short_oid) + 8
            )
            if author:
                self._author_width = max(
                    self._author_width, metrics.horizontalAdvance(author) + 8
                )
            self._refs_width = max(
                self._refs_width,
                self._refs_delegate.total_width(refs, metrics, head_metrics),
            )
            lane_count = max(lane_count, len(lanes), len(next_lanes))
            lanes = next_lanes
            rows.append(item)

        self._lane_delegate.lane_count = lane_count
        with QSignalBlocker(self.history):
            self.history.clear()
            self.history.addTopLevelItems(rows)
            if selected_item is not None:
                self.history.setCurrentItem(selected_item)

        self._size_history_columns(self.history.viewport().width())
        self.update_actions()

    @staticmethod
    def _find_upstream_ref(
        commits: Sequence[Commit], upstream: str | None
    ) -> str | None:
        if upstream is None:
            return None
        candidates = (
            upstream,
            f"refs/{upstream}",
            f"refs/heads/{upstream}",
            f"refs/remotes/{upstream}",
            f"refs/remotes/{upstream}/HEAD",
        )
        refs = {ref for commit in commits for ref in commit.refs}
        # Git qualifies ambiguous short names with a namespace. Prefer the
        # matching ref before expanding the name with another namespace.
        return next((ref for ref in candidates if ref in refs), None)

    @staticmethod
    def _set_references(
        item: QTreeWidgetItem,
        commit: Commit,
        upstream: str | None,
        upstream_ref: str | None,
    ) -> list[tuple[str, str]]:
        refs = []
        for ref in commit.refs:
            label = ref
            kind, description = "other", _("Reference")
            if ref == "HEAD" or ref.startswith("HEAD -> "):
                kind, description = "head", _("Current checkout")
                if ref != "HEAD":
                    target = ref.removeprefix("HEAD -> ").removeprefix("refs/heads/")
                    label = f"HEAD → {target}"
            elif ref == upstream_ref:
                kind, description = "upstream", _("Upstream")
                label = upstream or ref
            elif ref.startswith("refs/heads/"):
                kind, description = "local", _("Local branch")
                label = ref.removeprefix("refs/heads/")
            elif ref.startswith("refs/remotes/"):
                label = ref.removeprefix("refs/remotes/")
            elif ref.startswith("tag: refs/tags/"):
                label = f"tag: {ref.removeprefix('tag: refs/tags/')}"
            refs.append((_single_line(label), kind, description))
        refs.sort(key=lambda ref: REF_ORDER[ref[1]])
        labels = [(label, kind) for label, kind, _description in refs]
        descriptions = [
            f"{description} · {label}" for label, _kind, description in refs
        ]
        item.setText(REFS, " · ".join(label for label, _kind in labels))
        item.setData(REFS, REFS_ROLE, labels)
        item.setData(REFS, Qt.AccessibleDescriptionRole, ". ".join(descriptions))
        details = [item.text(AUTHOR), commit.oid, *descriptions]
        item.setData(
            SUBJECT, Qt.AccessibleDescriptionRole, ". ".join(filter(None, details))
        )
        tooltip = (
            "<qt>"
            + "<br>".join(
                escape(text) for text in [item.text(SUBJECT), *details] if text
            )
            + "</qt>"
        )
        for column in (LANES, HASH, SUBJECT, AUTHOR, REFS):
            item.setToolTip(column, tooltip)
        return labels

    def _size_history_columns(self, width: int) -> None:
        lane_width = self._lane_delegate.lane_count * LANE_WIDTH + 2
        self.history.setColumnWidth(LANES, min(lane_width, max(LANE_WIDTH, width // 3)))
        # Keep enough room for a subject in the narrow GitLens dock. All of
        # the metadata remains available through the row's tooltip.
        self.history.setColumnWidth(
            HASH, min(self._hash_width, width // 5) if width >= 320 else 0
        )
        self.history.setColumnWidth(
            AUTHOR, min(self._author_width, width // 6) if width >= 235 else 0
        )
        refs_budget = width // 3 if width >= 320 else 2 * width // 5
        self.history.setColumnWidth(REFS, min(self._refs_width, refs_budget))

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Resize and watched is self.history.viewport():
            self._size_history_columns(event.size().width())
        return super().eventFilter(watched, event)

    def set_files(
        self, files: Sequence[Change], selected: Change | None = None
    ) -> None:
        """Set files changed in the current commit."""
        rows = []
        selected_item = None
        for change in files:
            path = display_path(change)
            status = change_status_label(change.code)
            item = QTreeWidgetItem([path, status])
            item.setData(0, Qt.UserRole, change)
            item.setToolTip(0, f"<span>{escape(path)}</span>")
            item.setToolTip(1, status)
            if change.code == "D":
                font = item.font(0)
                font.setStrikeOut(True)
                item.setFont(0, font)
            if selected == change:
                selected_item = item
            rows.append(item)

        with QSignalBlocker(self.files):
            self.files.clear()
            self.files.addTopLevelItems(rows)
            if selected_item is not None:
                self.files.setCurrentItem(selected_item)

    def set_busy(self, busy: bool) -> None:
        """Show that commit history or changed files are being loaded."""
        if busy == self._busy:
            return
        self._busy = busy
        if busy:
            self.start_spinner()
        else:
            self.stop_spinner()
        self.update_actions()

    def select_file(self, change: Change | None) -> None:
        """Select the file shown in Source Diff without requesting another diff."""
        current = self.files.currentItem()
        if current is None and change is None:
            return
        if (
            current is not None
            and current.isSelected()
            and current.data(0, Qt.UserRole) == change
        ):
            return

        item = None
        if change is not None:
            for index in range(self.files.topLevelItemCount()):
                candidate = self.files.topLevelItem(index)
                if candidate.data(0, Qt.UserRole) == change:
                    item = candidate
                    break
        with QSignalBlocker(self.files):
            self.files.setCurrentItem(item)

    def _reveal_head(self) -> None:
        if self._head_item is not None:
            self.history.setCurrentItem(self._head_item)
            self.history.scrollToItem(
                self._head_item, QAbstractItemView.PositionAtCenter
            )
            self.history.setFocus()

    def _on_commit_selected(self) -> None:
        selected = self.history.selectedItems()
        self.sig_commit_selected.emit(
            selected[0].data(LANES, Qt.UserRole) if selected else None
        )

    def _on_file_selected(self) -> None:
        selected = self.files.selectedItems()
        self.sig_file_selected.emit(
            selected[0].data(0, Qt.UserRole) if selected else None
        )
