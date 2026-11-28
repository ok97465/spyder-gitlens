"""Spyder panes and coordination for Git operations."""

from __future__ import annotations

# Standard library imports
import logging
import os
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote
from weakref import WeakSet

# Third party imports
from qtpy.QtCore import Qt, QTimer
from qtpy.QtGui import QIcon, QImage
from qtpy.QtWidgets import QFileDialog, QMessageBox
from spyder.api.plugin_registration.decorators import (
    on_plugin_available,
    on_plugin_teardown,
)
from spyder.api.plugins import Plugins, SpyderDockablePlugin
from spyder.api.translations import _

# Local imports
from spyder_gitlens import git
from spyder_gitlens.changes_widget import SourceControlWidget
from spyder_gitlens.file_preview import inspect_untracked_file
from spyder_gitlens.git import (
    CONFLICT_CODES,
    Change,
    ChangeGroup,
    Commit,
    DiffAction,
    DiffComparison,
    Status,
)
from spyder_gitlens.graph_widget import GraphWidget
from spyder_gitlens.layout import (
    GRAPH,
    SOURCE_CONTROL,
    SOURCE_DIFF,
    TERMINAL,
    GitLensLayout,
)
from spyder_gitlens.widgets import SourceDiffWidget, _single_line
from spyder_gitlens.worktree_edit import WorktreeText, read_worktree_text

if TYPE_CHECKING:
    # Third party imports
    from spyder.plugins.editor.widgets.editorstack import EditorStack

    # Local imports
    from spyder_gitlens.widgets import _DiffView

logger = logging.getLogger(__name__)

type ChangeSelection = tuple[ChangeGroup, Change]
type RepositorySnapshot = tuple[Path, Status, tuple[Commit, ...]]
type GitJob = tuple[Future[Any], Callable[[Any], None], Callable[[str], None]]


@dataclass
class _WorktreeTab:
    """The Git comparison and save snapshot associated with one diff view."""

    root: Path
    group: ChangeGroup
    change: Change
    comparison: DiffComparison | None = None
    file: WorktreeText | None = None
    has_preview: bool = False
    stale: bool = True
    focus_editor: bool = False
    open_untracked: bool = False


@dataclass
class _HistoryTab:
    """A file comparison against a specific commit."""

    root: Path
    commit: Commit
    change: Change
    has_preview: bool = False


def _read_repository(root: Path) -> RepositorySnapshot:
    """Read the status and history displayed together after a refresh."""
    return root, git.read_status(root), git.read_history(root)


def _read_auto_status(root: Path, paths: set[Path]) -> tuple[Status, set[Path]] | None:
    """Read Git status if the event batch touched the active working tree."""
    changed: set[Path] = set()
    for path in paths:
        if not path.is_relative_to(root):
            # The explorer can reach the repository through a symlinked parent.
            # Keep a tracked symlink itself associated with its worktree path.
            try:
                path = path.parent.resolve() / path.name
            except OSError:
                continue
        if path.is_relative_to(root):
            changed.add(path.relative_to(root))
    if changed:
        return git.read_status(root, optional_locks=False), changed
    return None


def _change_touches_paths(change: Change, paths: set[Path]) -> bool:
    """Include refresh events for renamed files and their parent directories."""
    for name in (change.path, change.old_path):
        if name is not None:
            path = Path(name)
            if path in paths or any(parent in paths for parent in path.parents):
                return True
    return False


class SourceControl(SpyderDockablePlugin):
    """Coordinate the GitLens panes, project, and terminal."""

    NAME = SOURCE_CONTROL
    CONF_SECTION = NAME
    WIDGET_CLASS = SourceControlWidget
    REQUIRES = [Plugins.Layout, GRAPH, SOURCE_DIFF]
    OPTIONAL = [Plugins.Editor, Plugins.Explorer, Plugins.Projects, TERMINAL]
    TABIFY = [Plugins.Projects]
    CUSTOM_LAYOUTS = [GitLensLayout]

    @staticmethod
    def get_name() -> str:
        return "Source Control"

    @staticmethod
    def get_description() -> str:
        return "Review, stage, and commit Git changes."

    @classmethod
    def get_icon(cls) -> QIcon:
        return cls.create_icon("github")

    def on_initialize(self) -> None:
        self._root: Path | None = None
        self._status: Status | None = None
        self._changes: dict[tuple[ChangeGroup, str], Change] = {}
        self._auto_refresh_paths: set[Path] = set()
        self._observed_editor_stacks: WeakSet[EditorStack] = WeakSet()
        self._follows_project = True
        self._worktree_file: ChangeSelection | None = None
        self._worktree_tabs: dict[_DiffView, _WorktreeTab] = {}
        self._history_tabs: dict[_DiffView, _HistoryTab] = {}
        self._saving_view: _DiffView | None = None
        self._graph_commit: Commit | None = None

        # Serialize Git operations. Apply completed results only on the Qt thread.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gitlens")
        # A slow automatic read must not hold up a user-initiated Git action.
        self._auto_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="gitlens-auto-refresh"
        )
        self._jobs: dict[str | _DiffView, GitJob] = {}
        self._job_timer = QTimer(self)
        self._job_timer.setInterval(30)
        self._job_timer.timeout.connect(self._finish_jobs)
        self._auto_refresh_timer = QTimer(self)
        self._auto_refresh_timer.setSingleShot(True)
        self._auto_refresh_timer.setInterval(2000)
        self._auto_refresh_timer.timeout.connect(self._refresh_changed_paths)

        widget = self.get_widget()
        widget.sig_open_repository.connect(self._choose_repository)
        widget.sig_refresh.connect(self._refresh)
        widget.sig_open_terminal.connect(self._open_terminal)
        widget.sig_show_layout.connect(self._show_layout)
        widget.sig_change_selected.connect(self._select_worktree_file)
        widget.sig_stage.connect(self._stage)
        widget.sig_stage_all.connect(partial(self._mutate, git.stage_all))
        widget.sig_unstage.connect(self._unstage)
        widget.sig_revert.connect(self._revert_file)
        widget.sig_commit.connect(self._commit)

    @on_plugin_available(plugin=GRAPH)
    def on_graph_available(self) -> None:
        self._graph.sig_commit_selected.connect(self._select_commit)
        self._graph.sig_file_selected.connect(self._select_commit_file)
        self._graph.sig_refresh.connect(self._refresh)

    @on_plugin_available(plugin=SOURCE_DIFF)
    def on_source_diff_available(self) -> None:
        self._diff.tabs.currentChanged.connect(self._sync_diff_tab)
        self._diff.sig_close_view.connect(self._request_close_diff_tab)

    @on_plugin_available(plugin=Plugins.Explorer)
    def on_explorer_available(self) -> None:
        self._connect_explorer_signals(connect=True)

    @on_plugin_teardown(plugin=Plugins.Explorer)
    def on_explorer_teardown(self) -> None:
        self._connect_explorer_signals(connect=False)

    def _connect_explorer_signals(self, *, connect: bool) -> None:
        explorer = self.get_plugin(Plugins.Explorer)
        for signal in (
            explorer.sig_file_removed,
            explorer.sig_file_renamed,
            explorer.sig_folder_removed,
            explorer.sig_folder_renamed,
        ):
            update_connection = signal.connect if connect else signal.disconnect
            update_connection(self._queue_changes_refresh)

    @on_plugin_available(plugin=Plugins.Editor)
    def on_editor_available(self) -> None:
        editor = self.get_plugin(Plugins.Editor)
        editor.sig_codeeditor_created.connect(self._connect_editor_stacks)
        self._connect_editor_stacks()

    @on_plugin_teardown(plugin=Plugins.Editor)
    def on_editor_teardown(self) -> None:
        editor = self.get_plugin(Plugins.Editor)
        editor.sig_codeeditor_created.disconnect(self._connect_editor_stacks)
        for stack in getattr(editor.get_widget(), "editorstacks", ()):
            if stack in self._observed_editor_stacks:
                stack.file_saved.disconnect(self._editor_file_saved)
        self._observed_editor_stacks.clear()

    def _connect_editor_stacks(self) -> None:
        # EditorStack emits file_saved after writing, including from split views.
        editor = self.get_plugin(Plugins.Editor)
        for stack in getattr(editor.get_widget(), "editorstacks", ()):
            if stack not in self._observed_editor_stacks:
                signal = getattr(stack, "file_saved", None)
                if signal is not None:
                    signal.connect(self._editor_file_saved)
                    self._observed_editor_stacks.add(stack)

    def _editor_file_saved(
        self, _stack_id: str, _original_path: str, filename: str
    ) -> None:
        self._queue_changes_refresh(filename)

    @on_plugin_available(plugin=Plugins.Projects)
    def on_projects_available(self) -> None:
        projects = self.get_plugin(Plugins.Projects)
        projects.sig_project_loaded.connect(self._open_project)
        projects.sig_project_closed.connect(self._close_project)

    @on_plugin_teardown(plugin=Plugins.Projects)
    def on_projects_teardown(self) -> None:
        projects = self.get_plugin(Plugins.Projects)
        projects.sig_project_loaded.disconnect(self._open_project)
        projects.sig_project_closed.disconnect(self._close_project)

    @on_plugin_available(plugin=TERMINAL)
    def on_terminal_available(self) -> None:
        terminal = self.get_plugin(TERMINAL)
        self.get_widget().set_terminal_available(
            terminal.get_widget().server_is_ready()
        )
        terminal.sig_server_is_ready.connect(self._enable_terminal)

    @on_plugin_teardown(plugin=TERMINAL)
    def on_terminal_teardown(self) -> None:
        self.get_plugin(TERMINAL).sig_server_is_ready.disconnect(self._enable_terminal)
        self.get_widget().set_terminal_available(False)

    def on_mainwindow_visible(self) -> None:
        projects = self.get_plugin(Plugins.Projects, error=False)
        if projects is not None:
            project_path = projects.get_active_project_path()
            if project_path and self._root is None and not self._reading_repository:
                self._open_project(project_path)

    def can_close(self) -> bool:
        return self._saving_view is None and self._confirm_discard_edits(
            *self._worktree_tabs
        )

    def on_close(self, cancelable: bool = False) -> None:
        self._cancel_jobs()
        self._auto_executor.shutdown(wait=False, cancel_futures=True)
        self._executor.shutdown(wait=False, cancel_futures=True)

    @property
    def _graph(self) -> GraphWidget:
        return self.get_plugin(GRAPH).get_widget()

    @property
    def _diff(self) -> SourceDiffWidget:
        return self.get_plugin(SOURCE_DIFF).get_widget()

    @property
    def _reading_repository(self) -> bool:
        return "snapshot" in self._jobs or "manual_open" in self._jobs

    @property
    def _repository_busy(self) -> bool:
        return (
            self._reading_repository
            or "mutation" in self._jobs
            or "save_diff" in self._jobs
        )

    def _enable_terminal(self) -> None:
        self.get_widget().set_terminal_available(True)

    def _open_terminal(self) -> None:
        terminal = self.get_plugin(TERMINAL, error=False)
        if terminal is not None and self._root is not None:
            # The compatible Terminal fork passes the path as a URL query value.
            terminal.create_new_term(path=quote(self._root.as_posix(), safe="/:"))
            terminal.switch_to_plugin(force_focus=True)

    def _show_layout(self) -> None:
        self.get_plugin(Plugins.Layout).quick_layout_switch(GitLensLayout.ID)

    def _submit[T](
        self,
        name: str | _DiffView,
        task: Callable[[], T],
        finished: Callable[[T], None],
        failed: Callable[[str], None],
        *,
        executor: ThreadPoolExecutor | None = None,
    ) -> None:
        self._discard_job(name)
        worker = self._executor if executor is None else executor
        self._jobs[name] = worker.submit(task), finished, failed
        self._update_busy()
        self._job_timer.start()

    def _discard_job(self, name: str | _DiffView) -> None:
        job = self._jobs.pop(name, None)
        if job is not None:
            job[0].cancel()

    def _cancel_jobs(self) -> None:
        self._job_timer.stop()
        self._clear_auto_refresh()
        for name in tuple(self._jobs):
            self._discard_job(name)

    def _finish_jobs(self) -> None:
        if any(
            self.get_plugin(name, error=False) is None for name in (GRAPH, SOURCE_DIFF)
        ):
            self._cancel_jobs()
            return

        for name, job in tuple(self._jobs.items()):
            future, finished, failed = job
            if self._jobs.get(name) is not job or not future.done():
                continue
            del self._jobs[name]
            try:
                result = future.result()
            except git.GitError as error:
                failed(str(error))
            except Exception as error:
                logger.exception("GitLens background operation failed")
                failed(str(error))
            else:
                finished(result)

        self._update_busy()
        if not self._jobs:
            self._job_timer.stop()

    def _update_busy(self) -> None:
        busy = self._repository_busy
        self.get_widget().set_busy(busy)
        for view in self._worktree_tabs:
            view.set_busy(busy or view in self._jobs)
        self._graph.set_busy(self._reading_repository or "files" in self._jobs)

    def _choose_repository(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self.get_widget(), "Open Git repository", str(self._root or Path.home())
        )
        if directory:
            self._open_repository(directory, follows_project=False)

    def _open_project(self, directory: str) -> None:
        projects = self.get_plugin(Plugins.Projects, error=False)
        project_path = (
            projects.get_active_project_path() if projects is not None else None
        )
        self._open_repository(project_path or directory, follows_project=True)

    def _close_project(self, _directory: str) -> None:
        if self._follows_project:
            self._discard_job("snapshot")
            self._clear_repository()

    def _open_repository(self, directory: str, follows_project: bool) -> None:
        def read() -> RepositorySnapshot:
            return _read_repository(git.find_repository(directory))

        def opened(snapshot: RepositorySnapshot) -> None:
            self._follows_project = follows_project
            self._apply_snapshot(snapshot)

        def failed(message: str) -> None:
            if follows_project:
                self._clear_repository()
            else:
                # A write may have completed while this repository was opening.
                self._refresh_repository()
            self.get_widget().set_error(message)

        self.get_widget().set_error("")
        self._discard_job("auto_status")
        if follows_project:
            self._follows_project = True
            self._discard_job("manual_open")
            job = "snapshot"
        else:
            # Closing a project can cancel its read without canceling the picker.
            self._discard_job("snapshot")
            job = "manual_open"
        self._submit(job, read, opened, failed)

    def _refresh(self) -> None:
        self.get_widget().set_error("")
        self._refresh_repository()

    def _refresh_repository(self) -> None:
        if self._root is not None and not self._reading_repository:
            self._discard_job("auto_status")
            self._submit(
                "snapshot",
                partial(_read_repository, self._root),
                self._apply_snapshot,
                self.get_widget().set_error,
            )

    def _queue_changes_refresh(self, path: str, new_path: str = "") -> None:
        if self._root is not None:
            self._auto_refresh_paths.update(
                Path(os.path.abspath(name)) for name in (path, new_path) if name
            )
            self._auto_refresh_timer.start()

    def _clear_auto_refresh(self) -> None:
        self._auto_refresh_timer.stop()
        self._auto_refresh_paths.clear()
        self._discard_job("auto_status")

    def _refresh_changed_paths(self) -> None:
        root = self._root
        if root is None or not self._auto_refresh_paths:
            return
        if self._jobs:
            self._auto_refresh_timer.start()
            return
        paths = self._auto_refresh_paths
        self._auto_refresh_paths = set()

        def apply_status(result: tuple[Status, set[Path]] | None) -> None:
            if result is None or root != self._root:
                return
            if self._auto_refresh_timer.isActive() or self._reading_repository:
                self._auto_refresh_paths.update(paths)
                if not self._auto_refresh_timer.isActive():
                    self._auto_refresh_timer.start()
                return
            self._apply_worktree_status(*result)

        def failed(message: str) -> None:
            if (
                root == self._root
                and not self._reading_repository
                and not self._auto_refresh_timer.isActive()
            ):
                self.get_widget().set_error(message)

        self._submit(
            "auto_status",
            partial(_read_auto_status, root, paths),
            apply_status,
            failed,
            executor=self._auto_executor,
        )

    def _apply_worktree_status(
        self, status: Status, changed_paths: set[Path] | None = None
    ) -> None:
        """Refresh Changes and mark affected tabs for reload when displayed."""
        widget = self.get_widget()
        previous_status = self._status
        previous_changes = self._changes
        self._status = status
        if previous_status is None or previous_status.branch != status.branch:
            widget.set_repository(self._root, status.branch)
        if status != previous_status:
            self._changes = {
                (group, change.path): change
                for group, changes in (
                    ("staged", status.staged),
                    ("unstaged", status.unstaged),
                    ("untracked", status.untracked),
                )
                for change in changes
            }
            if self._worktree_file is not None:
                group, previous = self._worktree_file
                change = self._changes.get((group, previous.path))
                self._worktree_file = (group, change) if change is not None else None
            widget.set_changes(
                status, self._worktree_file, preserve_view=previous_status is not None
            )

        for view, tab in self._worktree_tabs.items():
            key = (tab.group, tab.change.path)
            if tab.root == self._root and (
                changed_paths is None
                or _change_touches_paths(tab.change, changed_paths)
                or self._changes.get(key) != previous_changes.get(key)
            ):
                self._discard_job(view)
                tab.stale = True
        view = self._diff.current_view
        if (tab := self._worktree_tabs.get(view)) is not None:
            self._reload_worktree_tab(view, tab)

    def _clear_selections(self) -> None:
        self._discard_job("files")
        self._changes = {}
        self._worktree_file = None
        self._graph_commit = None
        self._graph.set_files(())
        for view, tab in tuple(self._worktree_tabs.items()):
            self._discard_job(view)
            tab.stale = True
            if not view.has_unsaved_edit:
                self._close_diff_tab(view)

    def _clear_repository(self) -> None:
        self._root = None
        self._status = None
        self._clear_auto_refresh()
        self._clear_selections()
        widget = self.get_widget()
        widget.set_repository(None)
        widget.set_changes(None)
        widget.clear_commit_message()
        widget.set_error("")
        self._graph.set_history(None, ())

    def _apply_snapshot(self, snapshot: RepositorySnapshot) -> None:
        root, status, commits = snapshot
        if root != self._root:
            self._root = root
            self._status = None
            self._clear_auto_refresh()
            self._clear_selections()
            self.get_widget().clear_commit_message()
        self._apply_worktree_status(status)

        if self._graph_commit is not None:
            oid = self._graph_commit.oid
            self._graph_commit = next(
                (commit for commit in commits if commit.oid == oid), None
            )
            if self._graph_commit is None:
                self._discard_job("files")
                self._graph.set_files(())

        self._graph.set_history(status, commits, self._graph_commit)
        self._load_commit_files()
        view = self._diff.current_view
        if (tab := self._history_tabs.get(view)) is not None:
            self._load_commit_diff(view, tab)

    def _select_worktree_file(
        self, selection: ChangeSelection | None, focus_editor: bool = False
    ) -> None:
        root = self._root
        if root is None or selection is None:
            self._worktree_file = None
            return

        group, change = selection
        view = next(
            (
                view
                for view, tab in self._worktree_tabs.items()
                if (tab.root, tab.group, tab.change.path) == (root, group, change.path)
            ),
            None,
        )
        if view is None:
            name = Path(change.path).name
            if group == "staged":
                name = _("{name} (Index)").format(name=name)
            view = self._diff.add_view(name, str(root / change.path))
            self._worktree_tabs[view] = _WorktreeTab(root, group, change)
            view.sig_revert_hunk.connect(
                partial(self._apply_hunk, view, action="revert")
            )
            view.sig_stage_hunk.connect(partial(self._apply_hunk, view, action="stage"))
            view.sig_edit_modified.connect(partial(self._diff_edit_modified, view))
            view.sig_save_edit.connect(partial(self._save_diff_edit, view))
            view.sig_save_and_close_edit.connect(
                partial(self._save_diff_edit, view, close_after_save=True)
            )
            view.sig_cancel_edit.connect(partial(self._cancel_diff_edit, view))
            view.sig_close_edit.connect(
                partial(self._request_close_diff_tab, view, discard=True)
            )

        tab = self._worktree_tabs[view]
        tab.focus_editor = focus_editor
        tab.open_untracked = group == "untracked"
        self._activate_diff_tab(view)
        if view not in self._worktree_tabs or (
            tab.open_untracked and view in self._jobs
        ):
            return

        tab.open_untracked = False
        self.get_plugin(SOURCE_DIFF).switch_to_plugin()
        if view not in self._jobs:
            self._focus_worktree_editor(view, tab)

    def _activate_diff_tab(self, view: _DiffView) -> None:
        if view is self._diff.current_view:
            self._sync_diff_tab()
        else:
            self._diff.tabs.setCurrentWidget(view)

    def _sync_diff_tab(self) -> None:
        """Synchronize the file lists and load the active comparison if needed."""
        view = self._diff.current_view
        tab = self._worktree_tabs.get(view)
        history = self._history_tabs.get(view)
        if view is not None and tab is None and history is None:
            # The first tab becomes current before add_view returns to register it.
            return

        self._graph.select_file(self._current_commit_file())
        self._worktree_file = None
        widget = self.get_widget()
        if tab is not None and tab.root == self._root:
            change = self._changes.get((tab.group, tab.change.path))
            if change is not None:
                self._worktree_file = (tab.group, change)
                widget.select_change(self._worktree_file)
        if self._worktree_file is None:
            widget.clear_selection()

        if tab is not None:
            self._reload_worktree_tab(view, tab)
        elif history is not None:
            self._load_commit_diff(view, history)

    def _reload_worktree_tab(self, view: _DiffView, tab: _WorktreeTab) -> None:
        if (
            not tab.stale
            or tab.root != self._root
            or self._status is None
            or view is self._saving_view
            or view.has_unsaved_edit
        ):
            return

        tab.stale = False
        group, previous = tab.group, tab.change
        change = self._changes.get((group, previous.path))
        if change is None:
            if previous.code in CONFLICT_CODES:
                self._close_diff_tab(view)
                return
            keep_preview = (
                previous.code == "D"
                or previous.old_path is not None
                or (group == "staged" and previous.code == "A")
                or (group == "untracked" and ("staged", previous.path) in self._changes)
            )
            if keep_preview or group == "untracked":
                tab.comparison = tab.file = None
                # A discarded draft can still mark the document as modified.
                if (
                    keep_preview
                    and tab.has_preview
                    and not view.current.document().isModified()
                ):
                    view.finish_edit()
                    view.clear_hunk_actions()
                else:
                    tab.has_preview = False
                    view.set_file_status(
                        previous.path, _("This change is no longer available.")
                    )
                return
            change = Change(previous.path, "M")
        tab.change = change

        deleted = change.code == "D"
        if group == "untracked":
            self._load_untracked_file(view, tab)
        elif deleted or (group == "staged" and change.code == "A"):
            tab.comparison = tab.file = None
            title = _("{path} (Deleted)") if deleted else _("{path} (Index)")
            revision = "HEAD" if deleted and group == "staged" else None
            self._load_file_snapshot(
                view, tab, title.format(path=change.path), revision
            )
        else:
            title = (
                _("{path} (Index)") if group == "staged" else _("{path} (Working Tree)")
            )
            self._load_worktree_comparison(
                view, tab, title.format(path=change.path), editable=group == "unstaged"
            )

    def _load_file_snapshot(
        self,
        view: _DiffView,
        tab: _WorktreeTab | _HistoryTab,
        title: str,
        revision: str | None,
    ) -> None:
        path = tab.change.path

        def loaded(lines: tuple[str, ...] | None) -> None:
            tab.has_preview = True
            if lines is None:
                view.set_file_status(
                    title, _("This binary file cannot be displayed as text.")
                )
            else:
                view.set_snapshot(title, lines, path=path)

        if not tab.has_preview:
            view.clear_diff(_("Loading file version…"))
        self._submit(
            view,
            partial(git.read_blob_lines, tab.root, path, revision),
            loaded,
            partial(self._diff_load_failed, view, tab, title),
        )

    def _diff_load_failed(
        self, view: _DiffView, tab: _WorktreeTab | _HistoryTab, title: str, message: str
    ) -> None:
        tab.has_preview = False
        if isinstance(tab, _WorktreeTab):
            tab.comparison = tab.file = None
            tab.stale = True
        view.set_file_status(title, message)

    def _load_untracked_file(self, view: _DiffView, tab: _WorktreeTab) -> None:
        path = tab.root / tab.change.path
        title = tab.change.path

        def open_requested() -> bool:
            requested = tab.open_untracked
            tab.open_untracked = False
            return requested and self._diff.current_view is view

        def loaded(preview: Literal["text", "binary", "symlink"] | QImage) -> None:
            show = open_requested()
            if (
                preview == "text"
                and (editor := self.get_plugin(Plugins.Editor, error=False)) is not None
            ):
                self._close_diff_tab(view)
                if show:
                    self._worktree_file = ("untracked", tab.change)
                    self.get_widget().select_change(self._worktree_file)
                    changes = self.get_widget().changes
                    restore_focus = changes.hasFocus()
                    editor.load(str(path), processevents=False)
                    if restore_focus:
                        changes.setFocus()
                return

            if isinstance(preview, QImage) or preview == "binary":
                tab.comparison = tab.file = None
                tab.has_preview = True
                if isinstance(preview, QImage):
                    view.set_image(title, preview)
                else:
                    view.set_file_status(
                        title, _("This binary file cannot be displayed as text.")
                    )
            else:
                self._load_worktree_comparison(
                    view, tab, title, editable=preview == "text"
                )
            if show:
                self.get_plugin(SOURCE_DIFF).switch_to_plugin()

        def failed(message: str) -> None:
            self._diff_load_failed(view, tab, title, message)
            if open_requested():
                self.get_plugin(SOURCE_DIFF).switch_to_plugin()

        if not tab.has_preview:
            view.clear_diff(_("Opening file…"))
        self._submit(view, partial(inspect_untracked_file, path), loaded, failed)

    def _select_commit(self, commit: Commit | None) -> None:
        self._graph_commit = commit
        self._discard_job("files")
        self._graph.set_files(())
        self._load_commit_files()

    def _current_commit_file(self) -> Change | None:
        tab = self._history_tabs.get(self._diff.current_view)
        if (
            tab is not None
            and tab.root == self._root
            and self._graph_commit is not None
            and tab.commit.oid == self._graph_commit.oid
        ):
            return tab.change
        return None

    def _load_commit_files(self) -> None:
        if self._root is None or self._graph_commit is None:
            return

        def loaded(files: tuple[Change, ...]) -> None:
            self._graph.set_files(files, self._current_commit_file())

        self._submit(
            "files",
            partial(git.commit_files, self._root, self._graph_commit),
            loaded,
            self.get_widget().set_error,
        )

    def _select_commit_file(self, change: Change | None) -> None:
        root, commit = self._root, self._graph_commit
        if root is None or commit is None or change is None:
            return

        view = next(
            (
                view
                for view, tab in self._history_tabs.items()
                if (tab.root, tab.commit.oid, tab.change.path)
                == (root, commit.oid, change.path)
            ),
            None,
        )
        if view is None:
            name = Path(change.path).name
            view = self._diff.add_view(
                f"{name} ({commit.short_oid})",
                f"{root / change.path} ({commit.oid})",
                read_only=True,
            )
            self._history_tabs[view] = _HistoryTab(root, commit, change)
        self._activate_diff_tab(view)
        self.get_plugin(SOURCE_DIFF).switch_to_plugin()

    def _load_commit_diff(self, view: _DiffView, tab: _HistoryTab) -> None:
        if tab.has_preview or view in self._jobs:
            return

        commit, change = tab.commit, tab.change
        title = f"{commit.short_oid}  {change.path}"
        if change.code in ("A", "D"):
            revision = commit.oid
            if change.code == "D":
                title = _("{title} (Deleted)").format(title=title)
                revision = commit.parents[0]
            self._load_file_snapshot(view, tab, title, revision)
            return

        def loaded(comparison: DiffComparison) -> None:
            tab.has_preview = True
            revisions = None
            if commit.parents:
                parent = commit.parents[0][: len(commit.short_oid)]
                revisions = (parent, commit.short_oid)
            view.set_diff(
                title,
                comparison,
                path=change.path,
                old_path=change.old_path,
                revisions=revisions,
            )

        view.clear_diff(_("Loading diff…"))
        self._submit(
            view,
            partial(git.commit_comparison, tab.root, commit, change),
            loaded,
            partial(self._diff_load_failed, view, tab, title),
        )

    def _load_worktree_comparison(
        self,
        view: _DiffView,
        tab: _WorktreeTab,
        title: str,
        *,
        editable: bool,
    ) -> None:
        root, group, change = tab.root, tab.group, tab.change

        def read() -> tuple[DiffComparison, WorktreeText | None, str]:
            comparison = git.worktree_comparison(
                root, group, change, include_unchanged=True
            )
            if not editable:
                return comparison, None, ""
            try:
                return comparison, read_worktree_text(root, change.path), ""
            except (OSError, git.GitError) as error:
                return comparison, None, str(error)

        def loaded(result: tuple[DiffComparison, WorktreeText | None, str]) -> None:
            comparison, text, error = result
            tab.has_preview = True
            previous_comparison, previous_file = tab.comparison, tab.file
            tab.comparison, tab.file = comparison, text
            previous_text = previous_file.text if previous_file is not None else None
            worktree_text = text.text if text is not None else None
            if (
                comparison != previous_comparison
                or worktree_text != previous_text
                or view.current.document().isModified()
            ):
                view.set_diff(
                    title,
                    comparison,
                    path=change.path,
                    old_path=change.old_path,
                    keep_scroll=previous_comparison is not None,
                    worktree_text=worktree_text,
                )
            view.set_edit_error(error)
            if text is not None:
                self._check_editor_draft(view, text.path)
            self._focus_worktree_editor(view, tab)

        if not tab.has_preview:
            view.clear_diff(_("Loading diff…"))
        self._submit(
            view, read, loaded, partial(self._diff_load_failed, view, tab, title)
        )

    def _focus_worktree_editor(self, view: _DiffView, tab: _WorktreeTab) -> None:
        if (
            tab.focus_editor
            and tab.file is not None
            and self._diff.current_view is view
            and self.get_widget().changes.hasFocus()
        ):
            view.current.setFocus(Qt.MouseFocusReason)
        tab.focus_editor = False

    def _diff_edit_modified(self, view: _DiffView, modified: bool) -> None:
        if not modified:
            # Wait until Qt finishes updating the undo stack.
            QTimer.singleShot(0, partial(self._refresh_after_undo, view))

    def _refresh_after_undo(self, view: _DiffView) -> None:
        tab = self._worktree_tabs.get(view)
        if tab is not None and tab.stale and not view.has_unsaved_edit:
            if tab.root == self._root:
                self._reload_worktree_tab(view, tab)
            else:
                self._close_diff_tab(view)

    def _check_editor_draft(self, view: _DiffView, path: Path) -> bool:
        for stack, index in self._open_editor_files(path):
            if stack.data[index].editor.document().isModified():
                view.set_edit_error(
                    _(
                        "This file has unsaved changes in Spyder's Editor. "
                        "Resolve them there before saving from Source Diff."
                    )
                )
                return False
        return True

    def _open_editor_files(self, path: Path) -> Iterator[tuple[EditorStack, int]]:
        for stack in self._observed_editor_stacks:
            index = stack.has_filename(str(path))
            if index is not None:
                yield stack, index

    def _save_diff_edit(
        self, view: _DiffView, text: str, *, close_after_save: bool = False
    ) -> None:
        tab = self._worktree_tabs[view]
        file = tab.file
        if file is None or self._repository_busy:
            return
        if not self._check_editor_draft(view, file.path):
            return

        def saved(_result: None) -> None:
            self._saving_view = None
            if close_after_save or self._root != tab.root:
                self._close_diff_tab(view)
            else:
                view.finish_edit()
                view.set_saving(False)
                tab.stale = True
            if self._root == tab.root:
                self._refresh_repository()
            for stack, index in self._open_editor_files(file.path):
                if not stack.data[index].editor.document().isModified():
                    try:
                        stack.reload(index)
                    except (OSError, UnicodeError) as error:
                        self.get_widget().set_error(str(error))

        def failed(message: str) -> None:
            self._saving_view = None
            view.set_saving(False)
            view.set_edit_error(message)

        view.set_edit_error("")
        view.set_saving(True)
        self._saving_view = view
        self._submit("save_diff", partial(file.save, text), saved, failed)

    def _confirm_discard_edits(self, *views: _DiffView) -> bool:
        paths = "\n".join(
            _single_line(str(tab.root / tab.change.path))
            for view in views
            if view.has_unsaved_edit
            and (tab := self._worktree_tabs.get(view)) is not None
        )
        if not paths:
            return True
        dialog = QMessageBox(self._diff)
        dialog.setIcon(QMessageBox.Warning)
        dialog.setWindowTitle(_("Unsaved Working Files"))
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(_("Discard unsaved changes in Source Diff?"))
        dialog.setInformativeText(paths)
        dialog.setStandardButtons(QMessageBox.Discard | QMessageBox.Cancel)
        dialog.setDefaultButton(QMessageBox.Cancel)
        return dialog.exec() == QMessageBox.Discard

    def _request_close_diff_tab(
        self, view: _DiffView, *, discard: bool = False
    ) -> None:
        if view is self._saving_view:
            return
        if discard or self._confirm_discard_edits(view):
            self._close_diff_tab(view)

    def _close_diff_tab(self, view: _DiffView) -> None:
        self._discard_job(view)
        self._worktree_tabs.pop(view, None)
        self._history_tabs.pop(view, None)
        self._diff.remove_view(view)

    def _cancel_diff_edit(self, view: _DiffView) -> None:
        if view is self._saving_view or not self._confirm_discard_edits(view):
            return
        tab = self._worktree_tabs.get(view)
        if tab is None:
            return
        view.finish_edit()
        if tab.root != self._root:
            self._close_diff_tab(view)
        else:
            tab.stale = True
            self._reload_worktree_tab(view, tab)

    def _apply_hunk(
        self, view: _DiffView, hunk_index: int, *, action: DiffAction
    ) -> None:
        tab = self._worktree_tabs[view]
        if (
            tab.comparison is None
            or tab.root != self._root
            or tab.stale
            or view in self._jobs
            or view.has_unsaved_edit
        ):
            return
        command = partial(
            git.apply_worktree_hunk,
            group=tab.group,
            change=tab.change,
            comparison=tab.comparison,
            hunk_index=hunk_index,
            action=action,
        )
        self._mutate(command)

    def _stage(self, change: Change) -> None:
        self._mutate(partial(git.stage, change=change))

    def _unstage(self, change: Change) -> None:
        self._mutate(partial(git.unstage, change=change))

    def _revert_file(self, selection: ChangeSelection) -> None:
        root = self._root
        if root is None or self._repository_busy:
            return

        group, change = selection
        path = _single_line(change.path)
        if group == "untracked":
            label = _("Delete File")
            message = _("Permanently delete the untracked file “{path}”?")
        elif change.code == "D":
            label = _("Restore File")
            message = _("Restore the deleted file “{path}”?")
        else:
            label = _("Discard Changes")
            message = _("Discard all unstaged changes to “{path}”?")

        dialog = QMessageBox(self.get_widget())
        dialog.setIcon(QMessageBox.Warning)
        dialog.setWindowTitle(label)
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(message.format(path=path))
        dialog.setStandardButtons(QMessageBox.Cancel)
        dialog.setDefaultButton(QMessageBox.Cancel)
        discard = dialog.addButton(label, QMessageBox.DestructiveRole)
        dialog.exec()
        if dialog.clickedButton() is discard and self._root == root:
            self._mutate(partial(git.revert, group=group, change=change))

    def _commit(self, message: str) -> None:
        self._mutate(partial(git.commit, message=message), committed=True)

    def _mutate(
        self,
        command: Callable[[Path], None],
        *,
        committed: bool = False,
    ) -> None:
        root = self._root
        if root is None or self._repository_busy:
            return
        self._discard_job("auto_status")

        def finished(_result: None) -> None:
            if self._root != root:
                return
            if committed:
                self.get_widget().clear_commit_message()
            self._refresh_repository()

        def failed(message: str) -> None:
            if self._root == root:
                self.get_widget().set_error(message)
                self._refresh_repository()

        self.get_widget().set_error("")
        self._submit("mutation", partial(command, root), finished, failed)
