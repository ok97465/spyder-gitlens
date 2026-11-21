"""Spyder's GitLens window layout."""

from __future__ import annotations

# Standard library imports
from typing import TYPE_CHECKING

# Third party imports
from qtpy.QtCore import Qt
from spyder.api.plugins import Plugins
from spyder.plugins.layout.api import BaseGridLayoutType

if TYPE_CHECKING:
    # Third party imports
    from qtpy.QtWidgets import QMainWindow
    from spyder.api.plugins import SpyderDockablePlugin
    from spyder.plugins.layout.plugin import Layout


SOURCE_CONTROL = "gitlens"
GRAPH = "gitlens_graph"
SOURCE_DIFF = "gitlens_diff"
TERMINAL = "terminal"


class GitLensLayout(BaseGridLayoutType):
    """Arrange source control, history, diffs, and the existing terminal."""

    ID = "gitlens"

    def __init__(self, parent_plugin: Layout) -> None:
        super().__init__(parent_plugin)
        self.add_area([SOURCE_CONTROL], row=0, column=0)
        self.add_area([GRAPH], row=1, column=0, row_span=2)
        self.add_area(
            [SOURCE_DIFF, Plugins.Editor],
            row=0,
            column=1,
            row_span=2,
            default=True,
            hidden_plugin_ids=[Plugins.Editor],
        )
        self.add_area([TERMINAL], row=2, column=1)
        self.set_column_stretch(0, 1)
        self.set_column_stretch(1, 3)

    def get_name(self) -> str:
        """Return the name displayed in Spyder's layout menu."""
        return "GitLens"

    def set_main_window_layout(
        self, main_window: QMainWindow, dockable_plugins: list[SpyderDockablePlugin]
    ) -> None:
        """Split and size the two columns in Spyder's main window."""
        docks = {plugin.NAME: plugin.dockwidget for plugin in dockable_plugins}
        # Spyder discovers tab bars on every dock location change. Defer that
        # discovery until Spyder reinstalls the filters after the layout switch,
        # since Qt can delete intermediate tab bars while rebuilding the docks.
        tab_filter_states = [(dock, dock.is_shown) for dock in docks.values()]
        for dock, _ in tab_filter_states:
            dock.is_shown = False
            dock.dock_tabbar = None
        try:
            super().set_main_window_layout(main_window, dockable_plugins)
        finally:
            for dock, is_shown in tab_filter_states:
                dock.is_shown = is_shown

        quarter_height = max(1, main_window.height() // 4)
        for top, bottom, top_quarters in (
            (SOURCE_CONTROL, GRAPH, 2),
            (SOURCE_DIFF, TERMINAL, 3),
        ):
            if top not in docks or bottom not in docks:
                continue
            main_window.resizeDocks(
                [docks[top], docks[bottom]],
                [top_quarters * quarter_height, (4 - top_quarters) * quarter_height],
                Qt.Vertical,
            )
