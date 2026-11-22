"""Expose Git diffs and working file edits as a Spyder pane."""

# Third party imports
from qtpy.QtGui import QIcon
from spyder.api.config.decorators import on_conf_change
from spyder.api.plugins import Plugins, SpyderDockablePlugin

# Local imports
from spyder_gitlens.layout import SOURCE_DIFF
from spyder_gitlens.widgets import SourceDiffWidget


class SourceDiff(SpyderDockablePlugin):
    """Dock the diff and working file editor in Spyder."""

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
        self.update_font()

    def update_font(self) -> None:
        # Appearance also calls this hook when editing the active syntax scheme.
        self.get_widget().set_color_scheme(self.get_color_scheme())

    @on_conf_change(section="appearance", option="selected")
    def _update_color_scheme(self, _selected: str) -> None:
        self.update_font()
