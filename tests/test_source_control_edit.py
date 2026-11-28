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
from qtpy.QtCore import QCoreApplication, QEvent, Qt
from qtpy.QtGui import QImage, QKeySequence, QTextCursor
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication, QLabel, QLineEdit, QMainWindow, QMessageBox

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

        main = self.main = QMainWindow()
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

    def test_select_all_leaves_vim_visual_mode_and_keeps_the_native_selection(
        self,
    ) -> None:
        path = self.root / "sample.py"
        path.write_text("old first\nlast\n", encoding="utf-8")
        self._git("add", "--", path.name)
        self._git("commit", "-m", "Initial commit")
        working = "new first\nlast\n"
        path.write_text(working, encoding="utf-8")
        self.view.set_vim_enabled(True)
        self._open_repository()

        self.changes.setCurrentItem(self.changes.topLevelItem(0).child(0))
        self._wait_for_jobs()
        tab = self.view.current_view
        editor = tab.current
        mode = next(
            label
            for label in tab.findChildren(QLabel)
            if label.accessibleName() == "Vim mode"
        )
        self.view.show()
        self.view.activateWindow()
        editor.setFocus()
        self.app.processEvents()

        for action in ("menu", "shortcut"):
            with self.subTest(action=action):
                QTest.keyClick(editor, Qt.Key_Escape)
                editor.moveCursor(QTextCursor.Start)
                QTest.keyClicks(editor, "v2l")
                self.assertEqual(mode.text(), "VISUAL")
                self.assertEqual(editor.textCursor().selectedText(), "new")

                if action == "menu":
                    self.diff.select_all()
                else:
                    QTest.keySequence(editor, QKeySequence(QKeySequence.SelectAll))

                self.assertEqual(mode.text(), "NORMAL")
                self.assertEqual(
                    editor.textCursor().selectedText().replace("\u2029", "\n"), working
                )
                self.assertFalse(tab.has_unsaved_edit)

    def test_vim_write_and_write_quit_save_the_originating_tab(self) -> None:
        self._open_vim_repository("first.py", "second.py")
        changes = self.changes.topLevelItem(0)
        self.changes.setCurrentItem(changes.child(1))
        self._wait_for_jobs()
        second = self.view.current_view
        second.current.moveCursor(QTextCursor.End)
        second.current.insertPlainText("# second draft\n")

        self.changes.setCurrentItem(changes.child(0))
        self._wait_for_jobs()
        first = self.view.current_view
        first.current.moveCursor(QTextCursor.End)
        first.current.insertPlainText("# saved\n")
        self._enter_vim_command("w")
        self._wait_for_jobs()
        self.assertIs(self.view.current_view, first)
        self.assertFalse(first.has_unsaved_edit)
        path = self.root / "first.py"
        self.assertEqual(path.read_text(encoding="utf-8"), "value = 2\n# saved\n")

        first.current.moveCursor(QTextCursor.End)
        first.current.insertPlainText("# saved before closing\n")
        self._enter_vim_command("wq")
        self.view.tabs.setCurrentWidget(second)
        self._wait_for_jobs()
        self.assertEqual(self.view.tabs.count(), 1)
        self.assertIs(self.view.current_view, second)
        self.assertTrue(second.has_unsaved_edit)
        self.assertEqual(second.current.raw_text(), "value = 2\n# second draft\n")
        self.assertEqual(
            (self.root / "second.py").read_text(encoding="utf-8"), "value = 2\n"
        )
        self.assertEqual(
            path.read_text(encoding="utf-8"),
            "value = 2\n# saved\n# saved before closing\n",
        )

    def test_vim_quit_protects_dirty_drafts_unless_forced(self) -> None:
        self._open_vim_repository("sample.py")
        change = self.changes.topLevelItem(0).child(0)
        self.changes.setCurrentItem(change)
        self._wait_for_jobs()
        tab = self.view.current_view
        editor = tab.current
        editor.moveCursor(QTextCursor.End)
        editor.insertPlainText("# draft\n")

        with patch.object(QMessageBox, "exec", return_value=QMessageBox.Cancel) as warn:
            self._enter_vim_command("q!", Qt.Key_Escape)
            self.assertIs(self.app.focusWidget(), editor)
            self.assertIs(self.view.current_view, tab)

            self._enter_vim_command("q")
            self.assertIs(self.view.current_view, tab)
            self.assertTrue(tab.has_unsaved_edit)
            self.assertEqual(editor.raw_text(), "value = 2\n# draft\n")
            status = next(
                label
                for label in editor.vim_bar.findChildren(QLabel)
                if label.accessibleName() == "Vim status"
            )
            self.assertTrue(status.isVisible())
            self.assertIn(":q!", status.text())

            self._enter_vim_command("q!")
            self.assertEqual(self.view.tabs.count(), 0)
            warn.assert_not_called()

        self.assertEqual(
            (self.root / "sample.py").read_text(encoding="utf-8"), "value = 2\n"
        )
        self.changes.setCurrentItem(change)
        self._wait_for_jobs()
        self.assertFalse(self.view.current_view.has_unsaved_edit)
        self._enter_vim_command("q")
        self.assertEqual(self.view.tabs.count(), 0)

    def test_vim_write_quit_keeps_the_draft_open_after_a_save_conflict(self) -> None:
        self._open_vim_repository("sample.py")
        self.changes.setCurrentItem(self.changes.topLevelItem(0).child(0))
        self._wait_for_jobs()
        tab = self.view.current_view
        editor = tab.current
        editor.moveCursor(QTextCursor.End)
        editor.insertPlainText("# draft\n")
        path = self.root / "sample.py"
        path.write_text("external update\n", encoding="utf-8")

        self._enter_vim_command("wq")
        self._wait_for_jobs()

        self.assertIs(self.view.current_view, tab)
        self.assertTrue(tab.has_unsaved_edit)
        self.assertEqual(editor.raw_text(), "value = 2\n# draft\n")
        self.assertEqual(path.read_text(encoding="utf-8"), "external update\n")
        self.assertIn("The file changed since editing started", tab._edit_error.text())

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

    def _open_vim_repository(self, *filenames: str) -> None:
        for name in filenames:
            (self.root / name).write_text("value = 1\n", encoding="utf-8")
        self._git("add", "--", *filenames)
        self._git("commit", "-m", "Initial commit")
        for name in filenames:
            (self.root / name).write_text("value = 2\n", encoding="utf-8")
        self.view.set_vim_enabled(True)
        self._open_repository()
        self.main.setCentralWidget(self.view)
        self.main.show()
        self.main.activateWindow()
        self.addCleanup(self.main.close)
        self.app.processEvents()

    def _enter_vim_command(self, command: str, key: Qt.Key = Qt.Key_Return) -> None:
        editor = self.view.current_view.current
        editor.setFocus()
        QTest.keyClicks(editor, ":")
        prompt = self.app.focusWidget()
        self.assertIsInstance(prompt, QLineEdit)
        self.assertEqual(prompt.accessibleName(), "Vim command")
        self.assertEqual(prompt.text(), ":")
        QTest.keyClicks(prompt, command)
        self.assertEqual(prompt.text(), f":{command}")
        QTest.keyClick(prompt, key)

    def _wait_for_jobs(self) -> None:
        deadline = monotonic() + 5
        while self.source._jobs and monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(self.source._jobs, self.source._jobs.keys())
