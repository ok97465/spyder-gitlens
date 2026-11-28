"""Exercise editing the working file from its side-by-side Git comparison."""

# Standard library imports
import os
import subprocess
import unittest
from codecs import BOM_UTF8
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

# Third party imports
from qtpy.QtCore import Qt
from qtpy.QtGui import QTextCursor
from qtpy.QtTest import QTest
from qtpy.QtWidgets import QApplication, QPushButton, QTextEdit, QToolButton

# Local imports
from spyder_gitlens.git import (
    DiffComparison,
    DiffRow,
    commit,
    commit_comparison,
    commit_files,
    read_blob_lines,
    read_history,
    read_status,
    worktree_comparison,
)
from spyder_gitlens.widgets import SourceDiffWidget, _DiffEditor
from spyder_gitlens.worktree_edit import read_worktree_text


def marked_rows(editor: _DiffEditor) -> set[int]:
    return {
        row for row in range(editor.document().blockCount()) if editor.is_changed(row)
    }


class DiffEditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.pane = SourceDiffWidget(self.id().rsplit(".", 1)[-1], None)
        self.worktree = self.pane.add_view("sample.py", "sample.py")
        self.addCleanup(self.pane.deleteLater)
        self.addCleanup(self.pane.close)
        self.pane.resize(800, 400)

    @staticmethod
    def git(root: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)

    def new_repository(self) -> Path:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.git(root, "init", "--initial-branch=main")
        self.git(root, "config", "user.name", "GitLens Tests")
        self.git(root, "config", "user.email", "gitlens@example.test")
        self.git(root, "config", "commit.gpgSign", "false")
        self.git(root, "config", "core.hooksPath", str(root / "no-hooks"))
        return root

    def wait_for(self, condition: Callable[[], bool]) -> None:
        for _ in range(100):
            if condition():
                return
            QTest.qWait(20)
        self.assertTrue(condition())

    def show_worktree_diff(self, original: str, working: str) -> Path:
        root = self.new_repository()
        path = root / "sample.py"
        path.write_text(original, encoding="utf-8")
        self.git(root, "add", "--", path.name)
        commit(root, "Initial commit")
        path.write_text(working, encoding="utf-8")
        comparison = worktree_comparison(
            root, "unstaged", read_status(root).unstaged[0]
        )
        self.worktree.set_diff(
            path.name, comparison, path=path.name, worktree_text=working
        )
        self.pane.show()
        self.app.processEvents()
        return path

    def test_pane_options_are_accessible_while_editing_worktree(self) -> None:
        self.pane._setup()
        self.pane.render_toolbars()
        self.show_worktree_diff("value = 1\n", "value = 2\n")
        worktree = self.worktree
        worktree.current.moveCursor(QTextCursor.End)
        QTest.keyClicks(worktree.current, "# draft")

        options = self.pane.get_options_menu_button()
        cancel = worktree._cancel_button
        for button in (options, cancel):
            self.assertTrue(button.isVisible())
            self.assertTrue(button.isEnabled())
            center = button.mapTo(self.pane, button.rect().center())
            self.assertIs(self.pane.childAt(center), button)

    def test_tab_click_keeps_focus_in_the_selected_view(self) -> None:
        self.show_worktree_diff("value = 1\n", "value = 2\n")
        history = self.pane.add_view("history.py", "history.py", read_only=True)
        history.set_snapshot("history.py", ("value = 0",), path="history.py")
        self.pane.activateWindow()
        self.app.processEvents()
        bar = self.pane.tabs.tabBar()

        QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(1).center())
        self.assertIs(self.pane.current_view, history)
        self.assertIs(self.app.focusWidget(), history.snapshot)

        QTest.mouseClick(bar, Qt.RightButton, pos=bar.tabRect(0).center())
        self.assertIs(self.pane.current_view, history)
        self.assertIs(self.app.focusWidget(), history.snapshot)

        QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(0).center())
        self.assertIs(self.pane.current_view, self.worktree)
        self.assertIs(self.app.focusWidget(), self.worktree.current)

    def test_current_worktree_pane_edits_and_saves_only_real_file_text(self) -> None:
        root = self.new_repository()
        filename = "sample.py"
        path = root / filename
        staged = "name = 'a\N{NO-BREAK SPACE}b'\nremoved = True\nvalue = 1"
        working = staged.replace("removed = True\n", "")

        path.write_text(staged.replace("value = 1", "value = -1"), encoding="utf-8")
        deleted = root / "deleted.py"
        deleted.write_text("deleted = 1", encoding="utf-8")
        self.git(root, "add", "-A")
        commit(root, "Initial commit")
        path.write_text(staged.replace("value = 1", "value = 0"), encoding="utf-8")
        added = root / "added.py"
        added.write_text("added = 2", encoding="utf-8")
        deleted.unlink()
        self.git(root, "add", "-A")
        commit(root, "Historical commit")
        path.write_text(staged.replace("value = 1", "value = 10"), encoding="utf-8")
        self.git(root, "add", "--", filename)
        commit(root, "Later commit")
        _head, historical, parent = read_history(root)
        path.write_bytes(staged.encode("utf-8"))
        self.git(root, "add", "--", filename)
        path.write_bytes(working.encode("utf-8"))
        status = read_status(root)
        comparison = worktree_comparison(root, "unstaged", status.unstaged[0])
        self.assertTrue(any(row.current is None for row in comparison.rows))
        worktree_file = read_worktree_text(root, filename)
        self.assertIsNotNone(worktree_file)

        pane = self.pane
        widget = self.worktree
        widget.set_diff(
            filename, comparison, path=filename, worktree_text=worktree_file.text
        )
        pane.show()
        pane.activateWindow()
        widget.current.setFocus()
        self.app.processEvents()

        self.assertTrue(widget.original.isVisible())
        self.assertTrue(widget.original.isReadOnly())
        self.assertIn("removed = True", widget.original.toPlainText())
        self.assertTrue(widget.current.isVisible())
        self.assertTrue(widget.current.hasFocus())
        self.assertFalse(widget.current.isReadOnly())
        original_line = widget.original.document().findBlockByNumber(2)
        current_line = widget.current.document().findBlockByNumber(1)
        self.assertEqual(
            widget.original.cursorRect(QTextCursor(original_line)).top(),
            widget.current.cursorRect(QTextCursor(current_line)).top(),
        )

        def hunk_actions_available() -> bool:
            return any(
                button.isVisible() and button.isEnabled()
                for button in widget.comparison.findChildren(QToolButton)
            )

        self.assertTrue(hunk_actions_available())
        saved: list[str] = []
        widget.sig_save_edit.connect(saved.append)
        widget.current.moveCursor(QTextCursor.End)
        QTest.keyClicks(widget.current, " + 2")
        self.assertTrue(widget.has_unsaved_edit)
        self.assertFalse(hunk_actions_available())
        self.assertEqual(path.read_bytes(), working.encode("utf-8"))

        history = pane.add_view(historical.short_oid, filename, read_only=True)
        pane.tabs.setCurrentWidget(history)
        self.assertIs(pane.current_view, history)
        files = {item.code: item for item in commit_files(root, historical)}
        comparison = commit_comparison(root, historical, files["M"])
        history.set_diff(
            historical.short_oid,
            comparison,
            path=filename,
            revisions=(parent.short_oid, historical.short_oid),
        )
        self.assertTrue(history.current.isVisible())
        self.assertTrue(history.original.isReadOnly())
        self.assertTrue(history.current.isReadOnly())
        self.assertIn("value = -1", history.original.toPlainText())
        self.assertIn("value = 0", history.current.toPlainText())
        self.assertIn(parent.short_oid, history.original_heading.text())
        self.assertIn(historical.short_oid, history.current_heading.text())
        historical_text = history.current.toPlainText()
        QTest.keyClicks(history.current, "can't edit")
        self.assertEqual(history.current.toPlainText(), historical_text)
        self.assertFalse(pane.can_save_edit)
        pane.save_edit()
        self.assertEqual(saved, [])

        for code, revision, text in (
            ("A", historical.oid, "added = 2"),
            ("D", parent.oid, "deleted = 1"),
        ):
            path_in_commit = files[code].path
            lines = read_blob_lines(root, path_in_commit, revision)
            self.assertIsNotNone(lines)
            history.set_snapshot(historical.short_oid, lines, path=path_in_commit)
            self.assertTrue(history.snapshot.isVisible())
            self.assertTrue(history.snapshot.isReadOnly())
            QTest.keyClicks(history.snapshot, "can't edit")
            self.assertEqual(history.snapshot.toPlainText(), text)

        pane.tabs.setCurrentWidget(widget)
        self.assertIs(pane.current_view, widget)
        self.assertTrue(widget.current.isVisible())
        visible_working = working.replace("\N{NO-BREAK SPACE}", " ")
        self.assertEqual(widget.current.toPlainText(), visible_working + " + 2")
        widget.current.undo()
        self.assertEqual(widget.current.toPlainText(), visible_working)
        widget.current.redo()
        self.assertTrue(widget.has_unsaved_edit)

        save = next(
            button
            for button in widget.findChildren(QPushButton)
            if button.text() == "Save"
        )
        QTest.mouseClick(save, Qt.LeftButton)
        self.assertEqual(saved, [working + " + 2"])
        saved.clear()
        self.assertTrue(pane.can_save_edit)
        pane.save_edit()
        self.assertEqual(saved, [working + " + 2"])

        index = worktree_comparison(root, "staged", status.staged[0])
        widget.set_diff(filename, index, path=filename)
        self.assertTrue(widget.current.isReadOnly())
        self.assertFalse(widget.has_unsaved_edit)

    def test_worktree_editor_indents_without_copying_the_alignment_gap(self) -> None:
        filename = "sample.py"
        header = "if flag:"
        content = "    value = 1"
        text = f"{header}\n{content}"
        rows = (
            DiffRow(header, header, 1, 1, None),
            DiffRow("    removed = True", None, 2, None, None),
            DiffRow(content, content, 3, 2, None),
        )
        widget = self.worktree
        widget.set_diff(
            filename, DiffComparison(rows, ()), path=filename, worktree_text=text
        )
        editor = widget.current
        editor.moveCursor(QTextCursor.End)
        gap = editor.textCursor().blockFormat().topMargin()
        self.assertGreater(gap, 0)

        QTest.keyClick(editor, Qt.Key_Return)
        self.assertEqual(editor.toPlainText(), text + "\n    ")
        self.assertEqual(editor.textCursor().blockFormat().topMargin(), 0)
        previous = editor.textCursor().block().previous()
        self.assertEqual(QTextCursor(previous).blockFormat().topMargin(), gap)

        with patch("spyder_gitlens.widgets.CONF.get", return_value="*  *"):
            QTest.keyClick(editor, Qt.Key_Tab)
        self.assertEqual(editor.toPlainText(), text + "\n      ")
        editor.undo()
        editor.undo()
        self.assertEqual(editor.toPlainText(), text)
        self.assertFalse(widget.has_unsaved_edit)

    def test_draft_recompares_both_sides_without_saving_or_changing_undo(self) -> None:
        staged = "first = 1\nsecond = 2\nthird = 3\nfourth = 4\nfifth = 5\n"
        working = staged.replace("third = 3", "third = 30")
        path = self.show_worktree_diff(staged, working)
        view = self.worktree
        editor = view.current
        self.assertEqual(marked_rows(editor), {2})
        self.assertEqual(marked_rows(view.original), {2})

        def wait_for_marks(left: set[int], right: set[int]) -> None:
            self.wait_for(
                lambda: marked_rows(view.original) == left
                and marked_rows(editor) == right
            )

        editor.moveCursor(QTextCursor.Start)
        editor.insertPlainText("# draft\n")
        self.assertEqual(marked_rows(editor), {3})
        self.assertEqual(marked_rows(view.original), {2})
        cursor = editor.textCursor()
        draft_position = cursor.position()
        wait_for_marks({2}, {0, 3})
        self.assertEqual(editor.textCursor().position(), draft_position)
        original_third = view.original.document().findBlockByNumber(2)
        current_third = editor.document().findBlockByNumber(3)
        self.assertEqual(
            view.original.cursorRect(QTextCursor(original_third)).top(),
            editor.cursorRect(QTextCursor(current_third)).top(),
        )

        cursor = QTextCursor(editor.document().findBlockByNumber(4))
        cursor.select(QTextCursor.BlockUnderCursor)
        cursor.removeSelectedText()
        wait_for_marks({2, 3}, {0, 3})
        self.assertEqual(path.read_text(encoding="utf-8"), working)

        editor.undo()
        wait_for_marks({2}, {0, 3})
        editor.undo()
        self.assertFalse(view.has_unsaved_edit)
        self.assertEqual(editor.toPlainText(), working)
        self.assertEqual(marked_rows(editor), {2})
        self.assertEqual(marked_rows(view.original), {2})
        editor.redo()
        wait_for_marks({2}, {0, 3})
        editor.redo()
        wait_for_marks({2, 3}, {0, 3})

    def test_live_diff_aligns_a_line_restored_in_a_draft(self) -> None:
        original = "first\nsecond\nremoved\nfourth\nfifth\n"
        working = original.replace("removed\n", "")
        path = self.show_worktree_diff(original, working)
        view = self.worktree

        editor = view.current
        cursor = QTextCursor(editor.document().findBlockByNumber(2))
        cursor.insertText("removed\n")

        def row_top(edit: QTextEdit, row: int) -> int:
            return edit.cursorRect(
                QTextCursor(edit.document().findBlockByNumber(row))
            ).top()

        def restored_lines_align() -> bool:
            return all(
                row_top(view.original, row) == row_top(editor, row) for row in range(5)
            )

        self.wait_for(restored_lines_align)
        self.assertEqual(marked_rows(view.original), set())
        self.assertEqual(marked_rows(editor), set())
        self.assertEqual(path.read_text(encoding="utf-8"), working)

        editor.undo()
        self.assertEqual(editor.toPlainText(), working)
        self.assertEqual(marked_rows(view.original), {2})
        self.assertEqual(row_top(view.original, 3), row_top(editor, 2))
        editor.redo()
        self.wait_for(restored_lines_align)

    def test_live_diff_keeps_original_scrollable_after_a_long_deletion(self) -> None:
        original = "".join(f"line {line}\n" for line in range(80))
        working = original.replace("line 0", "working", 1)
        self.show_worktree_diff(original, working)
        view = self.worktree
        original_scroll = view.original.verticalScrollBar()
        self.assertFalse(original_scroll.isVisible())

        editor = view.current
        cursor = QTextCursor(editor.document().findBlockByNumber(2))
        cursor.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
        cursor.removeSelectedText()
        self.wait_for(original_scroll.isVisible)
        original_scroll.setValue(original_scroll.maximum())
        self.assertGreater(original_scroll.value(), 0)
        self.assertEqual(editor.verticalScrollBar().value(), 0)
        self.assertIn(79, marked_rows(view.original))

        editor.undo()
        self.assertFalse(original_scroll.isVisible())
        self.assertEqual(marked_rows(view.original), {0})

    def test_comparison_scrolls_when_the_working_file_has_no_matching_lines(
        self,
    ) -> None:
        root = self.new_repository()
        path = root / "sample.py"
        path.write_text("original\n" * 80, encoding="utf-8")
        self.git(root, "add", "--", path.name)
        commit(root, "Initial commit")
        changed = BOM_UTF8 + b"edited\r\n"
        path.write_bytes(changed)
        change = read_status(root).unstaged[0]
        previous_comparison = worktree_comparison(root, "unstaged", change)

        widget = self.worktree
        self.pane.show()
        for data, working, linked, has_hunk_actions in (
            (changed, "edited\n", True, True),
            (b"external\n", "external\n", False, False),
            (b"", "", False, True),
        ):
            with self.subTest(working=working):
                path.write_bytes(data)
                comparison = (
                    previous_comparison
                    if data
                    else worktree_comparison(root, "unstaged", change)
                )
                worktree_file = read_worktree_text(root, path.name)
                self.assertIsNotNone(worktree_file)
                widget.set_diff(
                    path.name,
                    comparison,
                    path=path.name,
                    worktree_text=worktree_file.text,
                )
                self.app.processEvents()

                self.assertEqual(widget.current.toPlainText(), working)
                self.assertFalse(widget.current.isReadOnly())
                self.assertEqual(
                    any(
                        button.isVisible() and button.isEnabled()
                        for button in widget.comparison.findChildren(QToolButton)
                    ),
                    has_hunk_actions,
                )
                original_scroll = widget.original.verticalScrollBar()
                current_scroll = widget.current.verticalScrollBar()
                self.assertEqual(original_scroll.isVisible(), not linked)
                self.assertGreater(original_scroll.maximum(), 0)
                original_scroll.setValue(original_scroll.maximum())
                self.assertEqual(original_scroll.value(), original_scroll.maximum())
                self.assertEqual(
                    current_scroll.value(), current_scroll.maximum() if linked else 0
                )
