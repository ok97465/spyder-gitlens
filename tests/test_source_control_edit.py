"""Exercise Source Diff tabs across the Changes and Graph panes."""

# Standard library imports
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

# Third party imports
from qtpy.QtCore import QCoreApplication, QEvent
from qtpy.QtGui import QImage, QTextCursor
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication, QMainWindow, QMessageBox

# Local imports
from spyder_gitlens import git
from spyder_gitlens.diff import SourceDiff
from spyder_gitlens.graph import Graph
from spyder_gitlens.plugin import SourceControl


class SourceControlEditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self._git("init", "--initial-branch=main")
        self._git("config", "user.name", "GitLens Tests")
        self._git("config", "user.email", "gitlens@example.test")
        self._git("config", "commit.gpgSign", "false")
        self._git("config", "core.hooksPath", str(self.root / "no-hooks"))

        main = QMainWindow()
        self.addCleanup(QCoreApplication.sendPostedEvents, main, QEvent.DeferredDelete)
        self.addCleanup(main.deleteLater)
        self.source = SourceControl(main, None)
        graph = Graph(main, None)
        self.graph = graph.get_widget()
        self.diff = SourceDiff(main, None)
        plugins = {graph.NAME: graph, self.diff.NAME: self.diff}
        get_plugin = patch.object(
            self.source,
            "get_plugin",
            side_effect=lambda name, error=True: plugins.get(name),
        )
        get_plugin.start()
        self.addCleanup(get_plugin.stop)
        self.source.on_initialize()
        self.source.on_source_diff_available()
        self.source.on_graph_available()
        self.addCleanup(self.source.on_close)
        self.changes = self.source.get_widget().changes
        self.view = self.diff.get_widget()

    def test_working_tabs_keep_independent_drafts(self) -> None:
        first = self.root / "first.py"
        second = self.root / "second.py"
        first.write_text("value = 1\n", encoding="utf-8")
        second.write_text("value = 10\n", encoding="utf-8")
        self._git("add", "--", first.name, second.name)
        self._git("commit", "-m", "Initial commit")
        first.write_text("value = 2\n", encoding="utf-8")
        self._git("add", "--", first.name)
        first.write_text("value = 3\n", encoding="utf-8")
        second.write_text("value = 20\n", encoding="utf-8")
        self._open_repository()

        staged = self.changes.topLevelItem(0).child(0)
        pending = self.changes.topLevelItem(1)
        self.changes.setCurrentItem(pending.child(0))
        self._wait_for_jobs()
        first_tab = self.view.current_view
        first_editor = first_tab.current
        first_editor.moveCursor(QTextCursor.End)
        first_editor.insertPlainText("# first draft")
        first_position = first_editor.textCursor().position()

        self.changes.setCurrentItem(pending.child(1))
        self._wait_for_jobs()
        second_tab = self.view.current_view
        self.assertIsNot(second_tab, first_tab)
        self.assertEqual(second_tab.current.toPlainText(), "value = 20\n")
        second_tab.current.moveCursor(QTextCursor.End)
        second_tab.current.insertPlainText("# second draft")

        self.changes.setCurrentItem(staged)
        self._wait_for_jobs()
        index_tab = self.view.current_view
        self.assertEqual(self.view.tabs.count(), 3)
        self.assertEqual(index_tab.current.toPlainText().strip(), "value = 2")
        self.assertTrue(index_tab.current.isReadOnly())
        self.assertFalse(self.view.can_save_edit)

        self.changes.setCurrentItem(pending.child(0))
        self._wait_for_jobs()
        self.assertIs(self.view.current_view, first_tab)
        self.assertEqual(self.view.tabs.count(), 3)
        self.assertEqual(first_editor.toPlainText(), "value = 3\n# first draft")
        self.assertEqual(first_editor.textCursor().position(), first_position)
        self.assertTrue(first_editor.document().isUndoAvailable())
        first_index = self.view.tabs.indexOf(first_tab)
        self.assertTrue(self.view.tabs.tabText(first_index).endswith("*"))

        self.view.tabs.setCurrentWidget(second_tab)
        self.diff.save_file()
        self.view.tabs.setCurrentWidget(index_tab)
        self._wait_for_jobs()
        self.assertIs(self.view.current_view, index_tab)
        self.assertEqual(first.read_text(encoding="utf-8"), "value = 3\n")
        self.assertEqual(
            second.read_text(encoding="utf-8"), "value = 20\n# second draft"
        )
        self.assertTrue(first_tab.has_unsaved_edit)
        self.assertFalse(second_tab.has_unsaved_edit)

        with patch.object(QMessageBox, "exec", return_value=QMessageBox.Cancel):
            self.view.tabs.tabCloseRequested.emit(first_index)
        self.assertEqual(self.view.tabs.indexOf(first_tab), first_index)
        self.assertEqual(first_editor.toPlainText(), "value = 3\n# first draft")

        with patch.object(QMessageBox, "exec", return_value=QMessageBox.Discard):
            self.view.tabs.tabCloseRequested.emit(first_index)
        self.assertEqual(self.view.tabs.indexOf(first_tab), -1)
        self.assertEqual(first.read_text(encoding="utf-8"), "value = 3\n")

    def test_refresh_in_graph_reloads_draft_after_undo(self) -> None:
        path = self.root / "sample.py"
        path.write_text("value = 1\n", encoding="utf-8")
        self._git("add", "--", path.name)
        self._git("commit", "-m", "Initial commit")
        path.write_text("value = 2\n", encoding="utf-8")
        self._open_repository()

        changes = self.changes
        changes.setCurrentItem(changes.topLevelItem(0).child(0))
        self._wait_for_jobs()
        working_tab = self.view.current_view
        editor = working_tab.current
        editor.moveCursor(QTextCursor.End)
        editor.insertPlainText("# unsaved")
        self.assertTrue(working_tab.has_unsaved_edit)

        history, files = self.graph.history, self.graph.files
        history.setCurrentItem(history.topLevelItem(0))
        self._wait_for_jobs()
        files.setCurrentItem(files.topLevelItem(0))
        self._wait_for_jobs()
        self.assertIsNot(self.view.current_view, working_tab)
        self.assertEqual(self.view.tabs.count(), 2)
        path.write_text("value = 3\n", encoding="utf-8")
        self.graph.sig_refresh.emit()
        self._wait_for_jobs()
        self.assertEqual(editor.toPlainText(), "value = 2\n# unsaved")

        self.view.tabs.setCurrentWidget(working_tab)
        self.assertEqual(editor.toPlainText(), "value = 2\n# unsaved")
        editor.undo()
        QTest.qWait(0)
        self._wait_for_jobs()
        self.assertEqual(editor.toPlainText(), "value = 3\n")
        self.assertFalse(working_tab.has_unsaved_edit)

    def test_switching_tabs_updates_the_selected_file(self) -> None:
        first = self.root / "first.py"
        second = self.root / "second.py"
        first.write_text("value = 1\n", encoding="utf-8")
        second.write_text("value = 2\n", encoding="utf-8")
        self._git("add", "--", first.name, second.name)
        self._git("commit", "-m", "Initial commit")
        first.write_text("value = 3\n", encoding="utf-8")
        self._open_repository()

        working_file = self.changes.topLevelItem(0).child(0)
        self.changes.setCurrentItem(working_file)
        self._wait_for_jobs()
        working_tab = self.view.current_view

        history, files = self.graph.history, self.graph.files
        history.setCurrentItem(history.topLevelItem(0))
        self._wait_for_jobs()
        first_file, second_file = files.topLevelItem(0), files.topLevelItem(1)
        files.setCurrentItem(first_file)
        self._wait_for_jobs()
        first_tab = self.view.current_view
        files.setCurrentItem(second_file)
        self._wait_for_jobs()

        self.view.tabs.setCurrentWidget(first_tab)
        self.assertEqual(files.selectedItems(), [first_file])
        self.assertEqual(self.changes.selectedItems(), [])

        self.view.tabs.setCurrentWidget(working_tab)
        self.assertEqual(files.selectedItems(), [])
        self.assertEqual(self.changes.selectedItems(), [working_file])

        self.view.tabs.setCurrentWidget(first_tab)
        self.assertEqual(files.selectedItems(), [first_file])

    def test_reselecting_commit_file_retries_failed_snapshot(self) -> None:
        path = self.root / "sample.py"
        path.write_text("value = 1\n", encoding="utf-8")
        self._git("add", "--", path.name)
        self._git("commit", "-m", "Initial commit")
        self._open_repository()

        history, files = self.graph.history, self.graph.files
        history.setCurrentItem(history.topLevelItem(0))
        self._wait_for_jobs()
        file = files.topLevelItem(0)
        with patch.object(
            git, "read_blob_lines", side_effect=git.GitError("File temporarily missing")
        ):
            files.setCurrentItem(file)
            self._wait_for_jobs()
        tab = self.view.current_view
        self.assertIn("File temporarily missing", tab.status.text())

        files.setCurrentItem(None)
        files.setCurrentItem(file)
        self._wait_for_jobs()
        self.assertIs(self.view.current_view, tab)
        self.assertEqual(self.view.tabs.count(), 1)
        self.assertEqual(tab.snapshot.toPlainText(), "value = 1")

    def test_refresh_handles_a_staged_file_that_disappears_while_loading(self) -> None:
        self._git("commit", "--allow-empty", "-m", "Initial commit")
        path = self.root / "added.py"
        path.write_text("value = 1\n", encoding="utf-8")
        self._git("add", "--", path.name)
        self._open_repository()

        staged_file = self.changes.topLevelItem(0).child(0)
        self._git("reset", "--", path.name)
        # Select the old row while Refresh is still reading the new status.
        self.graph.sig_refresh.emit()
        self.changes.setCurrentItem(staged_file)
        self._wait_for_jobs()

        tab = self.view.current_view
        self.assertEqual(tab.status.text(), "This change is no longer available.")
        self.assertEqual(self.changes.selectedItems(), [])

    def test_staging_keeps_the_open_untracked_image_preview(self) -> None:
        path = self.root / "image.png"
        image = QImage(2, 2, QImage.Format_RGB32)
        image.fill(0xFFFF0000)
        self.assertTrue(image.save(str(path)))
        self._open_repository()

        self.changes.setCurrentItem(self.changes.topLevelItem(0).child(0))
        self._wait_for_jobs()
        tab = self.view.current_view
        preview = tab.get_focus_widget()
        self.assertEqual(preview.accessibleName(), "Image preview")

        self.source.get_widget().sig_stage_all.emit()
        self._wait_for_jobs()
        self.assertEqual(git.read_status(self.root).staged[0].path, path.name)
        self.assertIs(self.view.current_view, tab)
        self.assertIs(tab.get_focus_widget(), preview)

    def _git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(self.root), *args], capture_output=True, check=True
        )

    def _open_repository(self) -> None:
        self.source._open_repository(str(self.root), follows_project=False)
        self._wait_for_jobs()

    def _wait_for_jobs(self) -> None:
        deadline = monotonic() + 5
        while self.source._jobs and monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(self.source._jobs, self.source._jobs.keys())
