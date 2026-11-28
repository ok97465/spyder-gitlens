"""Exercise editing the working file from its side-by-side Git comparison."""

# Standard library imports
import os
import subprocess
import sys
import unittest
from codecs import BOM_UTF8
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

# Third party imports
from qtpy.QtCore import QEvent, QRect, Qt
from qtpy.QtGui import QInputMethodEvent, QKeyEvent, QPalette, QTextCursor, QTextFormat
from qtpy.QtTest import QTest
from qtpy.QtWidgets import (
    QApplication,
    QLabel,
    QLineEdit,
    QPushButton,
    QTextEdit,
    QToolButton,
)

# Local imports
from spyder_gitlens.diff import SourceDiff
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
from spyder_gitlens.widgets import SourceDiffWidget, _DiffEditor, latin_command_key
from spyder_gitlens.worktree_edit import read_worktree_text


def marked_rows(editor: _DiffEditor) -> set[int]:
    return {
        row for row in range(editor.document().blockCount()) if editor.is_changed(row)
    }


def yank_text(editor: _DiffEditor) -> list[str]:
    return [
        selection.cursor.selectedText().replace("\u2029", "\n")
        for selection in editor.extraSelections()
        if selection.cursor.hasSelection()
    ]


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

    def enable_vim(self) -> None:
        self.pane.remove_view(self.worktree)
        self.pane.set_vim_enabled(True)
        self.worktree = self.pane.add_view("sample.py", "sample.py")

    def vim_mode_label(self) -> QLabel | None:
        return next(
            (
                label
                for label in self.worktree.comparison.findChildren(QLabel)
                if label.accessibleName() == "Vim mode"
            ),
            None,
        )

    def commit_ime(self, editor: _DiffEditor, text: str) -> None:
        event = QInputMethodEvent()
        event.setCommitString(text)
        self.app.sendEvent(editor, event)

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

    def test_vim_change_jumps_separate_changes_in_one_git_hunk(self) -> None:
        self.enable_vim()
        original = (
            "same\nold a\nold b\ncontext\nremoved\nvisible\nother\nold c\nlast\nend"
        )
        working = "same\nnew a\nnew b\ncontext\nvisible\nother\nnew c\nlast\n"
        path = self.show_worktree_diff(original, working)
        editor = self.worktree.current
        editor.setFocus()

        for keys, row in (
            ("]c", 1),
            ("j[c", 1),
            ("2]c", 6),
            ("]c", 7),
            ("]c", 7),
            ("99[c", 1),
            ("[c", 1),
            ("]c", 4),
        ):
            with self.subTest(keys=keys):
                QTest.keyClicks(editor, keys)
                self.assertEqual(editor.textCursor().blockNumber(), row)
        self.assertEqual(editor.raw_text(), working)
        self.assertEqual(path.read_text(encoding="utf-8"), working)

    def test_vim_obtains_original_lines_in_the_draft_and_undoes_each_change(
        self,
    ) -> None:
        self.enable_vim()
        original = "head\ntop\nold a\nold 🐍\ncontext\nremoved\nlast\nend"
        working = "head\ntop\nnew a\nnew b\ncontext\nlast\n"
        path = self.show_worktree_diff(original, working)
        editor = self.worktree.current
        editor.setFocus()

        # Offset all saved ranges with an unrelated draft edit. Diff commands
        # issued together must use the refreshed ranges after each edit.
        QTest.keyClicks(editor, "odraft")
        QTest.keyClick(editor, Qt.Key_Escape)
        QTest.keyClicks(editor, "]c")
        self.wait_for(lambda: editor.textCursor().blockNumber() == 3)
        QTest.keyClicks(editor, "jdo]cdo]cdo")
        draft = original.replace("head\n", "head\ndraft\n")
        self.wait_for(lambda: editor.raw_text() == draft)
        self.assertEqual(path.read_text(encoding="utf-8"), working)
        self.assertTrue(self.worktree.has_unsaved_edit)

        QTest.keyClicks(editor, "3u")
        self.assertEqual(editor.raw_text(), working.replace("head\n", "head\ndraft\n"))
        QTest.keyClicks(editor, "u")
        self.assertEqual(editor.raw_text(), working)
        self.assertFalse(self.worktree.has_unsaved_edit)

    def test_vim_edits_use_native_input_draft_diff_and_undo(self) -> None:
        self.enable_vim()
        original = (
            "if flag:\n    removed = True\n    value = '🐍'\n    other = 1\nend = 0\n"
        )
        working = original.replace("    removed = True\n", "")
        path = self.show_worktree_diff(original, working)
        view = self.worktree
        editor = view.current
        editor.setFocus()
        mode = self.vim_mode_label()
        self.assertIsNotNone(mode)
        self.assertTrue(mode.isVisible())
        self.assertEqual(mode.text(), "NORMAL")
        self.assertEqual(view.original.height(), editor.height())
        self.assertGreater(editor.cursorWidth(), 1)
        self.assertFalse(editor.inputMethodQuery(Qt.ImEnabled))
        self.commit_ime(editor, "한글")
        self.assertEqual(editor.raw_text(), working)

        QTest.keyClicks(editor, "ggjo")
        self.assertEqual(mode.text(), "INSERT")
        self.assertEqual(editor.cursorWidth(), 1)
        self.assertTrue(editor.inputMethodQuery(Qt.ImEnabled))
        self.assertEqual(editor.textCursor().block().text(), "    ")
        self.commit_ime(editor, "# 한글")
        QTest.keyClick(editor, Qt.Key_Return)
        QTest.keyClicks(editor, "pass")
        draft = working.replace("    other", "    # 한글\n    pass\n    other")
        self.assertEqual(editor.raw_text(), draft)
        self.assertTrue(view.has_unsaved_edit)
        self.wait_for(lambda: {2, 3} <= marked_rows(editor))
        self.assertEqual(path.read_text(encoding="utf-8"), working)

        QTest.keyClick(editor, Qt.Key_Escape)
        self.assertEqual(mode.text(), "NORMAL")
        self.assertGreater(editor.cursorWidth(), 1)
        QTest.keyClicks(editor, "gg2j2dd")
        self.assertEqual(editor.raw_text(), working)
        QTest.keyClicks(editor, "u")
        self.assertEqual(editor.raw_text(), draft)
        saved: list[str] = []
        view.sig_save_edit.connect(saved.append)
        self.pane.save_edit()
        self.assertEqual(saved, [draft])

    def test_vim_counts_insert_and_groups_native_edits_for_undo_and_redo(self) -> None:
        self.enable_vim()
        self.show_worktree_diff("old\ntail\n", "word\ntail\n")
        editor = self.worktree.current
        QTest.keyClicks(editor, "3iab")
        QTest.keyClick(editor, Qt.Key_Escape)
        self.assertEqual(editor.raw_text(), "abababword\ntail\n")
        QTest.keyClicks(editor, "ggjo")
        self.commit_ime(editor, "한글")
        QTest.keyClick(editor, Qt.Key_Return)
        QTest.keyClicks(editor, "end")
        QTest.keyClick(editor, Qt.Key_Escape)
        draft = "abababword\ntail\n한글\nend\n"
        self.assertEqual(editor.raw_text(), draft)

        QTest.keyClicks(editor, "2u")
        self.assertEqual(editor.raw_text(), "word\ntail\n")
        QTest.keyClicks(editor, "2")
        control = Qt.ControlModifier
        if sys.platform == "darwin" and not self.app.testAttribute(
            Qt.AA_MacDontSwapCtrlAndMeta
        ):
            control = Qt.MetaModifier
        QTest.keyClick(editor, Qt.Key_R, control)
        self.assertEqual(editor.raw_text(), draft)

    @unittest.skipUnless(
        sys.platform == "darwin" and latin_command_key is not None,
        "requires Cocoa and the spyder-okvim native key helper",
    )
    def test_vim_uses_command_keys_with_the_korean_input_source(self) -> None:
        self.enable_vim()
        self.show_worktree_diff("first\nprevious\n", "first\nsecond\n")
        editor = self.worktree.current
        event = QKeyEvent(
            QEvent.KeyPress, Qt.Key_unknown, Qt.NoModifier, 1, 0x26, 0, "ㅓ"
        )
        self.app.sendEvent(editor, event)
        self.assertEqual(editor.textCursor().blockNumber(), 1)
        self.assertEqual(editor.raw_text(), "first\nsecond\n")

    def test_vim_keys_only_handle_the_enabled_writable_worktree(self) -> None:
        plugin = Mock(spec=SourceDiff)
        plugin.get_widget.return_value = self.pane
        self.pane.remove_view(self.worktree)
        with patch("spyder_gitlens.diff.version", side_effect=PackageNotFoundError):
            SourceDiff.on_initialize(plugin)
        self.worktree = self.pane.add_view("sample.py", "sample.py")
        self.show_worktree_diff("first\nsecond\n", "first\nlast\n")
        disabled_editor = self.worktree.current
        self.assertIsNone(self.vim_mode_label())
        QTest.keyClicks(disabled_editor, "dd")
        self.assertEqual(disabled_editor.raw_text(), "ddfirst\nlast\n")

        self.pane.remove_view(self.worktree)
        with patch("spyder_gitlens.diff.version", return_value="0.11.1") as version:
            SourceDiff.on_initialize(plugin)
        version.assert_called_once_with("spyder-okvim")
        self.worktree = self.pane.add_view("sample.py", "sample.py")
        path = self.show_worktree_diff("first\nsecond\n", "first\nlast\n")
        view = self.worktree
        editor = view.current
        QTest.keyClicks(editor, "3lq")
        self.app.sendEvent(
            editor, QKeyEvent(QEvent.KeyPress, Qt.Key_A, Qt.AltModifier, "å")
        )
        self.app.sendEvent(
            editor,
            QKeyEvent(
                QEvent.KeyPress, Qt.Key_Space, Qt.AltModifier, "\N{NO-BREAK SPACE}"
            ),
        )
        QTest.keyClick(editor, Qt.Key_Backspace, Qt.ControlModifier)
        self.assertEqual(editor.raw_text(), "first\nlast\n")
        self.assertFalse(view.has_unsaved_edit)
        view.set_saving(True)
        self.assertTrue(editor.isReadOnly())
        self.assertFalse(self.vim_mode_label().isVisible())
        QTest.keyClicks(editor, "ddix")
        self.assertEqual(editor.raw_text(), "first\nlast\n")
        view.set_saving(False)
        QTest.keyClicks(editor, "dd")
        self.assertEqual(editor.raw_text(), "last\n")

        self.git(path.parent, "add", "--", path.name)
        status = read_status(path.parent)
        comparison = worktree_comparison(path.parent, "staged", status.staged[0])
        view.set_diff(path.name, comparison, path=path.name)
        text = editor.raw_text()
        self.assertTrue(editor.isReadOnly())
        QTest.keyClicks(editor, "ddix")
        self.assertEqual(editor.raw_text(), text)

    def test_vim_pending_command_is_cleared_on_tab_focus_change(self) -> None:
        self.enable_vim()
        self.show_worktree_diff("first\nsecond\n", "first\nlast\n")
        history = self.pane.add_view("history.py", "history.py", read_only=True)
        history.set_snapshot("history.py", ("value = 0",), path="history.py")
        self.pane.activateWindow()
        editor = self.worktree.current
        editor.setFocus()
        self.app.processEvents()
        self.assertIs(self.app.focusWidget(), editor)
        QTest.keyClicks(editor, "d")

        bar = self.pane.tabs.tabBar()
        QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(1).center())
        self.assertIs(self.app.focusWidget(), history.snapshot)
        QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(0).center())
        self.assertIs(self.app.focusWidget(), editor)
        QTest.keyClicks(editor, "d")
        self.assertEqual(editor.raw_text(), "first\nlast\n")
        QTest.keyClicks(editor, "d")
        self.assertEqual(editor.raw_text(), "last\n")
        QTest.keyClicks(editor, "v")
        self.assertEqual(self.vim_mode_label().text(), "VISUAL")
        QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(1).center())
        QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(0).center())
        self.assertEqual(self.vim_mode_label().text(), "NORMAL")
        self.assertFalse(editor.textCursor().hasSelection())
        QTest.keyClicks(editor, "ix")
        QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(1).center())
        QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(0).center())
        self.assertEqual(self.vim_mode_label().text(), "NORMAL")
        self.assertEqual(editor.raw_text(), "xlast\n")

    def test_vim_deleting_last_line_preserves_final_newline(self) -> None:
        self.enable_vim()
        for newline in ("", "\n"):
            with self.subTest(final_newline=bool(newline)):
                working = "first\nlast" + newline
                self.show_worktree_diff("first\nsecond" + newline, working)
                editor = self.worktree.current
                for keys in ("Gdd", "G2dd"):
                    QTest.keyClicks(editor, keys)
                    self.assertEqual(editor.raw_text(), "first" + newline)
                    QTest.keyClicks(editor, "u")
                    self.assertEqual(editor.raw_text(), working)

    def test_vim_word_commands_respect_unicode_and_punctuation(self) -> None:
        self.enable_vim()
        working = "한글🙂폭 값\n"
        self.show_worktree_diff("한글🙂폭 예\n", working)
        editor = self.worktree.current
        QTest.keyClicks(editor, "ww")
        self.assertEqual(editor.textCursor().positionInBlock(), 4)
        QTest.keyClicks(editor, "b")
        self.assertEqual(editor.textCursor().positionInBlock(), 2)
        QTest.keyClicks(editor, "dw")
        self.assertEqual(editor.raw_text(), "한글폭 값\n")
        QTest.keyClicks(editor, "u")
        self.assertEqual(editor.raw_text(), working)

    def test_vim_search_prompt_and_repeats_keep_focus_and_file_text(self) -> None:
        self.enable_vim()
        original = (
            "start = 0\nfirst = 'needle_1'\nmiddle = 'needle_2'\nlast = 'needle_3'\n"
        )
        working = original.replace("start = 0", "start = 1")
        first = working.index("needle_1")
        middle = working.index("needle_2")
        last = working.index("needle_3")
        self.show_worktree_diff(original, working)
        self.pane.activateWindow()
        editor = self.worktree.current
        editor.setFocus()
        self.app.processEvents()

        prompt = next(
            line_edit
            for line_edit in self.worktree.comparison.findChildren(QLineEdit)
            if line_edit.accessibleName() == "Vim search"
        )
        self.assertTrue(prompt.isVisible())

        def editor_geometry() -> tuple[QRect, ...]:
            return tuple(
                widget.geometry()
                for side in (self.worktree.original, editor)
                for widget in (side, side.viewport())
            )

        original_geometry = editor_geometry()

        def assert_stable_layout() -> None:
            self.app.processEvents()
            self.assertTrue(prompt.isVisible())
            self.assertEqual(editor_geometry(), original_geometry)

        QTest.keyClicks(editor, "/")
        self.assertIs(self.app.focusWidget(), prompt)
        self.assertEqual(prompt.text(), "/")
        assert_stable_layout()
        QTest.keyClicks(prompt, "needle")
        self.wait_for(lambda: editor.textCursor().position() == first)
        self.assertEqual(yank_text(editor), ["needle", "needle", "needle"])
        QTest.keyClick(prompt, Qt.Key_Escape)
        self.assertIs(self.app.focusWidget(), editor)
        self.assertEqual(prompt.text(), "")
        self.assertEqual(editor.textCursor().position(), 0)
        self.assertFalse(yank_text(editor))
        assert_stable_layout()

        QTest.keyClicks(editor, "/")
        QTest.keyClicks(prompt, "needle")
        for _ in range(len("needle")):
            QTest.keyClick(prompt, Qt.Key_Backspace)
        self.assertEqual(prompt.text(), "/")
        QTest.keyClick(prompt, Qt.Key_Backspace)
        self.assertEqual(prompt.text(), "")
        self.assertIs(self.app.focusWidget(), editor)
        QTest.keyClicks(editor, "/")
        QTest.keyClicks(prompt, "needle_([12]|3)")
        QTest.keyClick(prompt, Qt.Key_Return)
        self.assertIs(self.app.focusWidget(), editor)
        self.assertEqual(prompt.text(), "")
        assert_stable_layout()
        self.assertEqual(editor.textCursor().position(), first)
        self.assertFalse(editor.textCursor().hasSelection())
        for key, position in (("n", middle), ("n", last), ("n", first), ("N", last)):
            QTest.keyClicks(editor, key)
            self.assertEqual(editor.textCursor().position(), position)

        QTest.keyClicks(editor, "?")
        self.assertIs(self.app.focusWidget(), prompt)
        self.assertEqual(prompt.text(), "?")
        QTest.keyClicks(prompt, "[")
        QTest.keyClick(prompt, Qt.Key_Return)
        self.assertIs(self.app.focusWidget(), editor)
        self.assertEqual(editor.textCursor().position(), last)
        assert_stable_layout()
        QTest.keyClicks(editor, "n")
        self.assertEqual(editor.textCursor().position(), first)

        QTest.keyClicks(editor, "/")
        QTest.keyClick(prompt, Qt.Key_Backspace)
        self.assertEqual(prompt.text(), "")
        QTest.keyClicks(editor, "?")
        QTest.keyClicks(prompt, "needle_[123]")
        self.assertEqual(prompt.text(), "?needle_[123]")
        QTest.keyClick(prompt, Qt.Key_Return)
        self.assertIs(self.app.focusWidget(), editor)
        self.assertEqual(editor.textCursor().position(), last)
        for key, position in (("n", middle), ("N", last)):
            QTest.keyClicks(editor, key)
            self.assertEqual(editor.textCursor().position(), position)
        assert_stable_layout()

        QTest.keyClicks(editor, "ggv/")
        QTest.keyClicks(prompt, "needle_1")
        QTest.keyClick(prompt, Qt.Key_Return)
        self.assertEqual(self.vim_mode_label().text(), "VISUAL")
        self.assertEqual(
            editor.textCursor().selectedText().replace("\u2029", "\n"),
            working[: first + 1],
        )
        QTest.keyClick(editor, Qt.Key_Escape)
        self.assertEqual(editor.raw_text(), working)
        self.assertFalse(self.worktree.has_unsaved_edit)

    def test_vim_search_cancellation_restores_visual_scroll_and_last_pattern(
        self,
    ) -> None:
        self.enable_vim()
        working = "start\n" + "padding\n" * 85 + "FarAway\nlast\n"
        self.show_worktree_diff(working.replace("start", "old"), working)
        self.pane.activateWindow()
        editor = self.worktree.current
        editor.setFocus()
        self.app.processEvents()
        prompt = editor.vim_bar.findChild(QLineEdit)

        QTest.keyClicks(editor, "/")
        QTest.keyClicks(prompt, "last")
        QTest.keyClick(prompt, Qt.Key_Return)
        QTest.keyClicks(editor, "ggv2l/")
        self.assertEqual(editor.textCursor().selectedText(), "sta")
        scroll = editor.verticalScrollBar().value()
        QTest.keyClicks(prompt, "faraway")
        self.wait_for(lambda: editor.textCursor().selectedText().endswith("\u2029F"))
        self.assertGreater(editor.verticalScrollBar().value(), scroll)
        QTest.keyClick(prompt, Qt.Key_Escape)

        self.assertIs(self.app.focusWidget(), editor)
        self.assertEqual(editor.verticalScrollBar().value(), scroll)
        self.assertEqual(editor.textCursor().selectedText(), "sta")
        self.assertEqual(self.vim_mode_label().text(), "VISUAL")
        QTest.keyClick(editor, Qt.Key_Escape)
        QTest.keyClicks(editor, "n")
        self.assertEqual(editor.textCursor().block().text(), "last")

        other = self.pane.add_view("other.py", "other.py")
        other.current.set_edit_text("other\nlast\nlast\n", "other.py", None, ())
        other.current.setReadOnly(False)
        self.pane.tabs.setCurrentWidget(other)
        QTest.keyClicks(other.current, "n")
        self.assertEqual(other.current.textCursor().blockNumber(), 1)
        QTest.keyClicks(other.current, "2n")
        self.assertEqual(other.current.textCursor().blockNumber(), 1)
        status = next(
            label
            for label in other.current.vim_bar.findChildren(QLabel)
            if label.accessibleName() == "Vim status"
        )
        self.assertIn("Wrapped to top", status.text())

    def test_vim_search_marks_follow_edits_in_the_working_buffer(self) -> None:
        self.enable_vim()
        self.show_worktree_diff("base\nneedle\n", "start\nneedle\nneedle\n")
        editor = self.worktree.current
        editor.setFocus()
        QTest.keyClicks(editor, "/")
        prompt = editor.vim_bar.findChild(QLineEdit)
        QTest.keyClicks(prompt, "needle")
        QTest.keyClick(prompt, Qt.Key_Return)
        self.assertEqual(yank_text(editor), ["needle", "needle"])

        QTest.keyClicks(editor, "dd")
        self.wait_for(lambda: yank_text(editor) == ["needle"])
        self.assertEqual(editor.raw_text(), "start\nneedle\n")
        self.assertEqual(editor.textCursor().blockNumber(), 1)
        QTest.keyClicks(editor, "u")
        self.wait_for(lambda: yank_text(editor) == ["needle", "needle"])
        self.assertEqual(editor.raw_text(), "start\nneedle\nneedle\n")

    def test_vim_visual_yank_preserves_diff_highlights_and_does_not_edit(self) -> None:
        self.enable_vim()
        working = "first = 1\ncount = '🙂한글'\nlast = 2"
        path = self.show_worktree_diff(
            working.replace("first = 1", "first = 0"), working
        )
        editor = self.worktree.current
        mode = self.vim_mode_label()
        QTest.keyClicks(editor, "ggj10l")
        QTest.keyClicks(editor, "vh")
        self.assertEqual(mode.text(), "VISUAL")
        self.assertEqual(editor.textCursor().selectedText(), "🙂한")
        QTest.keyClicks(editor, "y")
        self.assertEqual(mode.text(), "NORMAL")
        self.assertEqual(yank_text(editor), ["🙂한"])
        yank = next(
            selection
            for selection in editor.extraSelections()
            if selection.cursor.hasSelection()
        )
        palette = editor.palette()
        self.assertEqual(
            yank.format.background().color(), palette.color(QPalette.Highlight)
        )
        self.assertEqual(
            yank.format.foreground().color(), palette.color(QPalette.HighlightedText)
        )
        self.assertTrue(
            any(
                selection.format.boolProperty(QTextFormat.FullWidthSelection)
                and selection.cursor.blockNumber() == 0
                for selection in editor.extraSelections()
            )
        )
        self.wait_for(lambda: not yank_text(editor))

        QTest.keyClicks(editor, "ggVj")
        self.assertEqual(mode.text(), "V-LINE")
        first_two_lines = "\n".join(working.splitlines()[:2])
        selected = editor.textCursor().selectedText().replace("\u2029", "\n")
        self.assertEqual(selected.removesuffix("\n"), first_two_lines)
        QTest.keyClicks(editor, "y")
        self.assertEqual(mode.text(), "NORMAL")
        self.assertEqual(yank_text(editor)[0].removesuffix("\n"), first_two_lines)
        self.assertEqual(editor.raw_text(), working)
        self.assertEqual(path.read_text(encoding="utf-8"), working)
        self.assertFalse(self.worktree.has_unsaved_edit)

        QTest.keyClicks(editor, "ggP")
        self.assertEqual(editor.raw_text(), first_two_lines + "\n" + working)
        QTest.keyClicks(editor, "u")
        self.assertEqual(editor.raw_text(), working)

    def test_vim_visual_put_preserves_the_yanked_line_for_the_next_put(self) -> None:
        self.enable_vim()
        working = "first\nreplace\nlast\n"
        self.show_worktree_diff(working.replace("first", "old"), working)
        editor = self.worktree.current
        QTest.keyClicks(editor, "ggyyjVVpGp")
        self.assertEqual(editor.raw_text(), "first\nfirst\nlast\nfirst\n")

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
