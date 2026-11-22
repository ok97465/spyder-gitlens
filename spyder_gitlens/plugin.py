"""Spyder panes and coordination for Git operations."""

from __future__ import annotations

# Standard library imports
import logging
import os
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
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

logger = logging.getLogger(__name__)

type ChangeSelection = tuple[ChangeGroup, Change]
type RepositorySnapshot = tuple[Path, Status, tuple[Commit, ...]]
type GitJob = tuple[Future[Any], Callable[[Any], None], Callable[[str], None]]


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
        self._auto_refresh_paths: set[Path] = set()
        self._observed_editor_stacks: WeakSet[EditorStack] = WeakSet()
        self._follows_project = True
        self._worktree_file: ChangeSelection | None = None
        self._keep_worktree_view = False
        self._graph_commit: Commit | None = None
        self._graph_file: Change | None = None
        self._comparison: DiffComparison | None = None
        self._editable: tuple[Path, WorktreeText] | None = None
        self._editing: tuple[Path, WorktreeText] | None = None

        # Serialize Git operations. Apply completed results only on the Qt thread.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gitlens")
        # A slow automatic read must not hold up a user-initiated Git action.
        self._auto_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="gitlens-auto-refresh"
        )
        self._jobs: dict[str, GitJob] = {}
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
        widget.sig_change_reopened.connect(self._select_worktree_file)
        widget.sig_stage.connect(self._stage)
        widget.sig_stage_all.connect(
            partial(self._mutate, git.stage_all, keep_view=True)
        )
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
        self._diff.sig_revert_hunk.connect(partial(self._apply_hunk, action="revert"))
        self._diff.sig_stage_hunk.connect(partial(self._apply_hunk, action="stage"))
        self._diff.sig_edit_requested.connect(self._start_diff_edit)
        self._diff.sig_save_edit.connect(self._save_diff_edit)
        self._diff.sig_cancel_edit.connect(self._cancel_diff_edit)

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
        return "save_diff" not in self._jobs and self._confirm_discard_edit()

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
        name: str,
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

    def _discard_job(self, name: str) -> None:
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
        self._diff.set_busy(busy or "diff" in self._jobs)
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
        """Update Changes and reload the preview affected by this refresh."""
        widget = self.get_widget()
        previous_status = self._status
        previous_selection = self._worktree_file
        self._status = status
        keep_preview = self._sync_worktree_selection(status)
        if previous_status is None or previous_status.branch != status.branch:
            widget.set_repository(self._root, status.branch)
        if status != previous_status:
            widget.set_changes(
                status, self._worktree_file, preserve_view=previous_status is not None
            )
        if keep_preview:
            self._keep_read_only_preview()
            return

        selection = self._worktree_file
        if selection is None:
            if previous_selection is not None:
                self._clear_diff()
            return
        if changed_paths is None or selection != previous_selection:
            self._load_worktree_diff(keep_scroll=selection == previous_selection)
            return

        group, change = selection
        if group != "unstaged" or change.code == "D":
            return
        for name in (change.path, change.old_path):
            if name is not None:
                path = Path(name)
                if path in changed_paths or any(
                    p in changed_paths for p in path.parents
                ):
                    self._load_worktree_diff(keep_scroll=True)
                    return

    def _clear_selections(self) -> None:
        self._discard_job("files")
        self._set_worktree_file(None)
        self._graph_commit = None
        self._graph_file = None
        self._graph.set_files(())
        self._clear_diff()

    def _set_worktree_file(self, selection: ChangeSelection | None) -> None:
        self._worktree_file = selection
        self._keep_worktree_view = False

    def _clear_diff(self, message: str = "") -> None:
        self._comparison = None
        self._discard_job("diff")
        self._set_editable(None)
        self._diff.clear_diff(message)

    def _keep_read_only_preview(self) -> None:
        self._comparison = None
        self._discard_job("diff")
        self._set_editable(None)
        self._diff.clear_hunk_actions()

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

    def _sync_worktree_selection(self, status: Status) -> bool:
        """Reconcile the open worktree selection and report if its view stays open."""
        if self._worktree_file is None:
            return False

        group, previous = self._worktree_file
        change = next(
            (item for item in getattr(status, group) if item.path == previous.path),
            None,
        )
        if previous.code in CONFLICT_CODES or (
            change is not None and change.code in CONFLICT_CODES
        ):
            # A retained comparison can refer to index stages that no longer exist.
            self._keep_worktree_view = False
        if change is not None and (change == previous or not self._keep_worktree_view):
            self._worktree_file = (group, change)
            return False
        if not self._keep_worktree_view:
            self._set_worktree_file(None)
            return False

        # A snapshot or rename may no longer be available from the same Git side.
        return (
            change is not None
            or group == "untracked"
            or previous.code == "D"
            or (group == "staged" and previous.code == "A")
            or previous.old_path is not None
        )

    def _apply_snapshot(self, snapshot: RepositorySnapshot) -> None:
        root, status, commits = snapshot
        if root != self._root:
            self._clear_auto_refresh()
            self._clear_selections()
            self.get_widget().clear_commit_message()
            self._status = None
        self._root = root
        self._apply_worktree_status(status)

        if self._graph_commit is not None:
            oid = self._graph_commit.oid
            self._graph_commit = next(
                (commit for commit in commits if commit.oid == oid), None
            )
            if self._graph_commit is None:
                self._discard_job("files")
                self._graph.set_files(())
                if self._graph_file is not None:
                    self._graph_file = None
                    self._clear_diff()

        self._graph.set_history(status, commits, self._graph_commit)
        self._load_commit_files()

    def _select_worktree_file(self, selection: ChangeSelection | None) -> None:
        if selection is None:
            if self._worktree_file is not None:
                self._set_worktree_file(None)
                self._clear_diff()
            return

        self._set_worktree_file(selection)
        self._graph_file = None
        self._graph.clear_file_selection()
        self._load_worktree_diff(show=True)

    def _load_worktree_diff(
        self, show: bool = False, *, keep_scroll: bool = False
    ) -> None:
        if self._root is None or self._worktree_file is None:
            return
        group, change = self._worktree_file
        if group == "untracked":
            self._load_untracked_file(self._root, change, show)
            return
        if change.code == "D" or (group == "staged" and change.code == "A"):
            if change.code == "D":
                title = _("{path} (Deleted)").format(path=change.path)
                revision = "HEAD" if group == "staged" else None
            else:
                title = _("{path} (Index)").format(path=change.path)
                revision = None
            self._load_file_snapshot(title, self._root, change.path, revision, show)
            return
        command = partial(
            git.worktree_comparison,
            self._root,
            group,
            change,
            include_unchanged=self._keep_worktree_view,
        )
        title = _("{path} (Index)") if group == "staged" else _("{path} (Working Tree)")
        self._load_diff(
            title.format(path=change.path),
            command,
            show,
            keep_view=self._keep_worktree_view or keep_scroll,
            change=change,
            worktree=self._root if group == "unstaged" else None,
        )

    def _load_file_snapshot(
        self,
        title: str,
        root: Path,
        path: str,
        revision: str | None,
        show: bool,
    ) -> None:
        self._clear_diff(_("Loading file version…"))
        if show:
            self.get_plugin(SOURCE_DIFF).switch_to_plugin()

        def loaded(lines: tuple[str, ...] | None) -> None:
            if lines is None:
                self._diff.set_file_status(
                    title, _("This binary file cannot be displayed as text.")
                )
            else:
                self._diff.set_snapshot(title, lines, path=path)

        self._submit(
            "diff",
            partial(git.read_blob_lines, root, path, revision),
            loaded,
            partial(self._diff.set_file_status, title),
        )

    def _load_untracked_file(self, root: Path, change: Change, show: bool) -> None:
        path = root / change.path
        self._clear_diff(_("Opening file…"))

        def show_status(message: str) -> None:
            self._diff.set_file_status(change.path, message)
            if show:
                self.get_plugin(SOURCE_DIFF).switch_to_plugin()

        def loaded(preview: Literal["text", "binary", "symlink"] | QImage) -> None:
            if isinstance(preview, QImage):
                self._diff.set_image(change.path, preview)
                if show:
                    self.get_plugin(SOURCE_DIFF).switch_to_plugin()
            elif preview == "binary":
                show_status(_("This binary file cannot be displayed as text."))
            else:
                if (
                    preview == "text"
                    and (editor := self.get_plugin(Plugins.Editor, error=False))
                    is not None
                ):
                    self._diff.clear_diff()
                    if show:
                        changes = self.get_widget().changes
                        restore_focus = changes.hasFocus()
                        editor.load(str(path), processevents=False)
                        if restore_focus:
                            changes.setFocus()
                    return
                command = partial(git.worktree_comparison, root, "untracked", change)
                self._load_diff(
                    change.path,
                    command,
                    show,
                    change=change,
                    worktree=root if preview == "text" else None,
                )

        self._submit("diff", partial(inspect_untracked_file, path), loaded, show_status)

    def _select_commit(self, commit: Commit | None) -> None:
        self._graph_commit = commit
        self._graph_file = None
        self._set_worktree_file(None)
        self.get_widget().clear_selection()
        self._clear_diff()
        self._discard_job("files")
        self._graph.set_files(())
        self._load_commit_files()

    def _load_commit_files(self) -> None:
        if self._root is None or self._graph_commit is None:
            return

        def loaded(files: tuple[Change, ...]) -> None:
            if self._graph_file is not None:
                path = self._graph_file.path
                self._graph_file = next(
                    (file for file in files if file.path == path), None
                )
                if self._graph_file is None:
                    self._clear_diff()
            self._graph.set_files(files, self._graph_file)
            if self._graph_file is not None:
                self._load_commit_diff()

        self._submit(
            "files",
            partial(git.commit_files, self._root, self._graph_commit),
            loaded,
            self.get_widget().set_error,
        )

    def _select_commit_file(self, change: Change | None) -> None:
        if change is None:
            if self._graph_file is not None:
                self._graph_file = None
                self._clear_diff()
            return

        self._graph_file = change
        self._set_worktree_file(None)
        self.get_widget().clear_selection()
        self._load_commit_diff(show=True)

    def _load_commit_diff(self, show: bool = False) -> None:
        if self._root is None or self._graph_commit is None or self._graph_file is None:
            return
        title = f"{self._graph_commit.short_oid}  {self._graph_file.path}"
        if self._graph_file.code in ("A", "D"):
            revision = self._graph_commit.oid
            if self._graph_file.code == "D":
                title = _("{title} (Deleted)").format(title=title)
                revision = self._graph_commit.parents[0]
            self._load_file_snapshot(
                title, self._root, self._graph_file.path, revision, show
            )
            return
        command = partial(
            git.commit_comparison, self._root, self._graph_commit, self._graph_file
        )
        self._load_diff(title, command, show, change=self._graph_file)

    def _load_diff(
        self,
        title: str,
        command: Callable[[], DiffComparison],
        show: bool,
        *,
        change: Change,
        keep_view: bool = False,
        worktree: Path | None = None,
    ) -> None:
        if keep_view:
            self._comparison = None
            self._set_editable(None)
        else:
            self._clear_diff(_("Loading diff…"))
        if show:
            self.get_plugin(SOURCE_DIFF).switch_to_plugin()

        def read() -> tuple[DiffComparison, WorktreeText | None, str]:
            comparison = command()
            if worktree is not None:
                try:
                    return comparison, read_worktree_text(worktree, change.path), ""
                except (OSError, git.GitError) as error:
                    return comparison, None, str(error)
            return comparison, None, ""

        def loaded(result: tuple[DiffComparison, WorktreeText | None, str]) -> None:
            comparison, text, error = result
            self._comparison = comparison
            self._diff.set_diff(
                title,
                comparison,
                path=change.path,
                old_path=change.old_path,
                keep_scroll=keep_view,
            )
            if worktree is not None and text is not None:
                self._set_editable((worktree, text))
            if error:
                self.get_widget().set_error(error)

        self._submit("diff", read, loaded, self._clear_diff)

    def _set_editable(self, file: tuple[Path, WorktreeText] | None) -> None:
        self._editable = file
        self._diff.set_edit_available(file is not None)

    def _start_diff_edit(self) -> None:
        if self._editable is None or self._editing is not None:
            return
        self._editing = self._editable
        _, file = self._editing
        self._diff.start_edit(str(file.path), file.text)
        self._check_editor_draft(file.path)

    def _check_editor_draft(self, path: Path) -> bool:
        for stack, index in self._open_editor_files(path):
            if stack.data[index].editor.document().isModified():
                self._diff.set_edit_error(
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

    def _save_diff_edit(self, text: str) -> None:
        if self._editing is None or self._repository_busy:
            return
        root, file = self._editing
        if not self._check_editor_draft(file.path):
            return

        def saved(_result: None) -> None:
            self._diff.set_saving(False)
            self._editing = None
            if root == self._root:
                self._set_editable(None)
                if self._worktree_file is not None:
                    group, change = self._worktree_file
                    if (
                        group in ("unstaged", "untracked")
                        and root / change.path == file.path
                    ):
                        self._keep_worktree_view = True
                self._refresh_repository()
            self._diff.finish_edit()
            for stack, index in self._open_editor_files(file.path):
                if not stack.data[index].editor.document().isModified():
                    try:
                        stack.reload(index)
                    except (OSError, UnicodeError) as error:
                        self.get_widget().set_error(str(error))

        def failed(message: str) -> None:
            self._diff.set_saving(False)
            self._diff.set_edit_error(message)

        self._diff.set_edit_error("")
        self._diff.set_saving(True)
        self._submit("save_diff", partial(file.save, text), saved, failed)

    def _confirm_discard_edit(self) -> bool:
        if self._editing is None or not self._diff.has_unsaved_edit:
            return True
        dialog = QMessageBox(self._diff)
        dialog.setIcon(QMessageBox.Warning)
        dialog.setWindowTitle(_("Unsaved Working File"))
        dialog.setText(_("Discard your unsaved changes in Source Diff?"))
        dialog.setStandardButtons(QMessageBox.Discard | QMessageBox.Cancel)
        dialog.setDefaultButton(QMessageBox.Cancel)
        return dialog.exec() == QMessageBox.Discard

    def _cancel_diff_edit(self) -> None:
        if "save_diff" not in self._jobs and self._confirm_discard_edit():
            self._editing = None
            self._diff.finish_edit()

    def _apply_hunk(self, hunk_index: int, *, action: DiffAction) -> None:
        if self._comparison is None or self._worktree_file is None:
            return
        group, change = self._worktree_file
        command = partial(
            git.apply_worktree_hunk,
            group=group,
            change=change,
            comparison=self._comparison,
            hunk_index=hunk_index,
            action=action,
        )
        self._mutate(command, keep_view=True)

    def _stage(self, change: Change) -> None:
        self._mutate(partial(git.stage, change=change), keep_view=True)

    def _unstage(self, change: Change) -> None:
        self._mutate(partial(git.unstage, change=change), keep_view=True)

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
            self._mutate(
                partial(git.revert, group=group, change=change),
                keep_view=group != "untracked",
            )

    def _commit(self, message: str) -> None:
        self._mutate(partial(git.commit, message=message), committed=True)

    def _mutate(
        self,
        command: Callable[[Path], None],
        *,
        committed: bool = False,
        keep_view: bool = False,
    ) -> None:
        root = self._root
        if root is None or self._repository_busy:
            return
        self._discard_job("auto_status")
        opened_file = self._worktree_file

        def finished(_result: None) -> None:
            if self._root != root:
                return
            if committed:
                self.get_widget().clear_commit_message()
            if opened_file is not None and opened_file == self._worktree_file:
                self._keep_worktree_view = keep_view
            self._refresh_repository()

        def failed(message: str) -> None:
            if self._root == root:
                self.get_widget().set_error(message)
                self._refresh_repository()

        self.get_widget().set_error("")
        self._submit("mutation", partial(command, root), finished, failed)
