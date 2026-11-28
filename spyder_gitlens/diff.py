"""Expose Git diffs and working file edits as a Spyder pane."""

# Standard library imports
from importlib.metadata import PackageNotFoundError, version

# Third party imports
from qtpy.QtGui import QIcon
from spyder.api.config.decorators import on_conf_change
from spyder.api.plugin_registration.decorators import (
    on_plugin_available,
    on_plugin_teardown,
)
from spyder.api.plugins import Plugins, SpyderDockablePlugin
from spyder.plugins.application.container import ApplicationActions

# Local imports
from spyder_gitlens.layout import SOURCE_DIFF
from spyder_gitlens.widgets import SourceDiffWidget

_DIFF_ACTIONS = (
    ApplicationActions.SaveFile,
    ApplicationActions.Undo,
    ApplicationActions.Redo,
    ApplicationActions.Cut,
    ApplicationActions.Copy,
    ApplicationActions.Paste,
    ApplicationActions.SelectAll,
)


class SourceDiff(SpyderDockablePlugin):
    """Dock the diff and working file editor in Spyder."""

    NAME = SOURCE_DIFF
    CONF_SECTION = NAME
    WIDGET_CLASS = SourceDiffWidget
    TABIFY = [Plugins.Editor]
    OPTIONAL = [Plugins.Application]
    CAN_HANDLE_FILE_ACTIONS = True
    CAN_HANDLE_EDIT_ACTIONS = True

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
        try:
            version("spyder-okvim")
        except PackageNotFoundError:
            pass
        else:
            self.get_widget().set_vim_enabled(True)
        self.update_font()

    @on_plugin_available(plugin=Plugins.Application)
    def on_application_available(self) -> None:
        application = self.get_plugin(Plugins.Application)
        widget = self.get_widget()
        # Associate the shared actions with the pane so shortcuts also work undocked.
        for action in _DIFF_ACTIONS:
            widget.addAction(application.get_action(action))
        for action in (
            ApplicationActions.NewFile,
            ApplicationActions.OpenLastClosed,
            ApplicationActions.SaveAll,
            ApplicationActions.SaveAs,
            ApplicationActions.SaveCopyAs,
            ApplicationActions.RevertFile,
            ApplicationActions.CloseFile,
            ApplicationActions.CloseAll,
        ):
            application.enable_file_action(action, False, self.NAME)
        self._update_save_action(widget.can_save_edit)
        widget.sig_can_save_edit.connect(self._update_save_action)

    @on_plugin_teardown(plugin=Plugins.Application)
    def on_application_teardown(self) -> None:
        application = self.get_plugin(Plugins.Application)
        widget = self.get_widget()
        widget.sig_can_save_edit.disconnect(self._update_save_action)
        for action in _DIFF_ACTIONS:
            widget.removeAction(application.get_action(action))

    def _update_save_action(self, enabled: bool) -> None:
        application = self.get_plugin(Plugins.Application)
        application.enable_file_action(ApplicationActions.SaveFile, enabled, self.NAME)

    def save_file(self) -> None:
        """Save the working file using Spyder's File menu or its shortcut."""
        self.get_widget().save_edit()

    def _edit(self, method: str, *, requires_writable: bool = True) -> None:
        editor = self.get_widget().focused_text_view()
        if editor is not None and (not requires_writable or not editor.isReadOnly()):
            getattr(editor, method)()

    def undo(self) -> None:
        self._edit("undo")

    def redo(self) -> None:
        self._edit("redo")

    def cut(self) -> None:
        self._edit("cut")

    def copy(self) -> None:
        self._edit("copy", requires_writable=False)

    def paste(self) -> None:
        self._edit("paste")

    def select_all(self) -> None:
        self._edit("selectAll", requires_writable=False)

    def update_font(self) -> None:
        # Appearance also calls this hook when editing the active syntax scheme.
        self.get_widget().set_color_scheme(self.get_color_scheme())

    @on_conf_change(section="appearance", option="selected")
    def _update_color_scheme(self, _selected: str) -> None:
        self.update_font()
