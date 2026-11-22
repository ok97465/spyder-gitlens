"""Exercise draft refreshes across the Changes and Graph panes."""

# Standard library imports
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

# Third party imports
from qtpy.QtGui import QTextCursor
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication, QMainWindow

# Local imports
from spyder_gitlens.diff import SourceDiff
from spyder_gitlens.graph import Graph
from spyder_gitlens.plugin import SourceControl


class SourceControlEditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def test_refresh_in_graph_reloads_draft_after_undo(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        path = root / "sample.py"

        def git(*args: str) -> None:
            subprocess.run(
                ["git", "-C", str(root), *args], capture_output=True, check=True
            )

        git("init", "--initial-branch=main")
        git("config", "user.name", "GitLens Tests")
        git("config", "user.email", "gitlens@example.test")
        git("config", "commit.gpgSign", "false")
        git("config", "core.hooksPath", str(root / "no-hooks"))
        path.write_text("value = 1\n", encoding="utf-8")
        git("add", "--", path.name)
        git("commit", "-m", "Initial commit")
        path.write_text("value = 2\n", encoding="utf-8")

        main = QMainWindow()
        self.addCleanup(main.deleteLater)
        source = SourceControl(main, None)
        graph = Graph(main, None)
        diff = SourceDiff(main, None)
        plugins = {graph.NAME: graph, diff.NAME: diff}
        get_plugin = patch.object(
            source, "get_plugin", side_effect=lambda name, error=True: plugins.get(name)
        )
        get_plugin.start()
        self.addCleanup(get_plugin.stop)
        source.on_initialize()
        source.on_source_diff_available()
        source.on_graph_available()
        self.addCleanup(source.on_close)
        source._open_repository(str(root), follows_project=False)
        self._wait_for_jobs(source)

        changes = source.get_widget().changes
        changes.setCurrentItem(changes.topLevelItem(0).child(0))
        self._wait_for_jobs(source)
        view = diff.get_widget()
        editor = view.worktree.current
        editor.moveCursor(QTextCursor.End)
        editor.insertPlainText("# unsaved")
        self.assertTrue(view.worktree.has_unsaved_edit)

        history = graph.get_widget().history
        history.setCurrentItem(history.topLevelItem(0))
        self._wait_for_jobs(source)
        self.assertTrue(view.showing_history)
        path.write_text("value = 3\n", encoding="utf-8")
        graph.get_widget().sig_refresh.emit()
        self._wait_for_jobs(source)
        self.assertEqual(editor.toPlainText(), "value = 2\n# unsaved")

        view.sig_return_to_draft.emit()
        self.assertEqual(editor.toPlainText(), "value = 2\n# unsaved")
        editor.undo()
        QTest.qWait(0)
        self._wait_for_jobs(source)
        self.assertEqual(editor.toPlainText(), "value = 3\n")
        self.assertFalse(view.worktree.has_unsaved_edit)

    def _wait_for_jobs(self, source: SourceControl) -> None:
        deadline = monotonic() + 5
        while source._jobs and monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(source._jobs, source._jobs.keys())
