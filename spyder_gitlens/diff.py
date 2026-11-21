"""Expose the read-only Git diff as a Spyder pane."""

# Third party imports
from qtpy.QtGui import QIcon
from spyder.api.plugins import Plugins, SpyderDockablePlugin

# Local imports
from spyder_gitlens.layout import SOURCE_DIFF
from spyder_gitlens.widgets import SourceDiffWidget


class SourceDiff(SpyderDockablePlugin):
    """Dock the read-only diff in Spyder."""

    NAME = SOURCE_DIFF
    CONF_SECTION = NAME
    WIDGET_CLASS = SourceDiffWidget
    TABIFY = [Plugins.Editor]

    @staticmethod
    def get_name() -> str:
        return "Source Diff"

    @staticmethod
    def get_description() -> str:
        return "Review file changes in the working tree or a commit."

    @classmethod
    def get_icon(cls) -> QIcon:
        return cls.create_icon("files")

    def on_initialize(self) -> None:
        pass
