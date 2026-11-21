"""Expose the Git history as a Spyder pane."""

# Third party imports
from qtpy.QtGui import QIcon
from spyder.api.plugins import Plugins, SpyderDockablePlugin

# Local imports
from spyder_gitlens.graph_widget import GraphWidget
from spyder_gitlens.layout import GRAPH


class Graph(SpyderDockablePlugin):
    """Dock the Git history and commit files in Spyder."""

    NAME = GRAPH
    CONF_SECTION = NAME
    WIDGET_CLASS = GraphWidget
    TABIFY = [Plugins.Projects]

    @staticmethod
    def get_name() -> str:
        return "Graph"

    @staticmethod
    def get_description() -> str:
        return "Browse Git branches and commits."

    @classmethod
    def get_icon(cls) -> QIcon:
        return cls.create_icon("history")

    def on_initialize(self) -> None:
        pass
