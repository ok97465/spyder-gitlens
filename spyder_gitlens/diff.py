"""Expose Git diffs and working file edits as a Spyder pane."""

# Standard library imports
from collections.abc import Callable

# Third party imports
from qtpy.QtGui import QIcon
from qtpy.QtWidgets import QTextEdit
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

    def _edit(self, action: Callable[[QTextEdit], None], *, writable: bool) -> None:
        editor = self.get_widget().focused_text_view()
        if editor is not None and (not writable or not editor.isReadOnly()):
            action(editor)

    def undo(self) -> None:
        self._edit(QTextEdit.undo, writable=True)

    def redo(self) -> None:
        self._edit(QTextEdit.redo, writable=True)

    def cut(self) -> None:
        self._edit(QTextEdit.cut, writable=True)

    def copy(self) -> None:
        self._edit(QTextEdit.copy, writable=False)

    def paste(self) -> None:
        self._edit(QTextEdit.paste, writable=True)

    def select_all(self) -> None:
        self._edit(QTextEdit.selectAll, writable=False)

    def update_font(self) -> None:
        # Appearance also calls this hook when editing the active syntax scheme.
        self.get_widget().set_color_scheme(self.get_color_scheme())

    @on_conf_change(section="appearance", option="selected")
    def _update_color_scheme(self, _selected: str) -> None:
        self.update_font()
