"""Handle basic Vim editing commands in the working-tree diff editor."""

# Standard library imports
import re
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

# Third party imports
from qtpy.QtCore import QPoint, QRegularExpression, Qt
from qtpy.QtGui import QKeyEvent, QKeySequence, QTextBlock, QTextCursor
from qtpy.QtWidgets import QApplication, QTextEdit

# Command prefixes and counts are adapted from ok97465/vim-key-trainer at
# da2f3e73492c14751e5607d39003f3bfee6aa1df, Copyright (c) 2026 ok97465 (MIT).
_COUNT_PREFIX = re.compile(r"[1-9][0-9]*")
_COUNT_LIMIT = 999
_MOTIONS = {"h", "j", "k", "l", "w", "b", "0", "^", "$", "gg", "G"}
_WORDS = QRegularExpression(
    r"[\p{L}\p{N}\p{M}_]+|[^\p{L}\p{N}\p{M}_\s]+",
    QRegularExpression.UseUnicodePropertiesOption,
)
_MOTION_KEYS = {
    Qt.Key_Left: "h",
    Qt.Key_Down: "j",
    Qt.Key_Up: "k",
    Qt.Key_Right: "l",
    Qt.Key_Home: "0",
    Qt.Key_End: "$",
}
_PAGE_KEYS = {Qt.Key_B, Qt.Key_D, Qt.Key_F, Qt.Key_U}
_INSERT_MOVEMENT_KEYS = {*_MOTION_KEYS, Qt.Key_PageUp, Qt.Key_PageDown}
_MODIFIER_KEYS = {Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_Meta, Qt.Key_AltGr}
_EDIT_KEYS = {
    Qt.Key_Backspace,
    Qt.Key_Delete,
    Qt.Key_Return,
    Qt.Key_Enter,
    Qt.Key_Insert,
    Qt.Key_Tab,
}
_NATIVE_SHORTCUTS = (
    QKeySequence.Copy,
    QKeySequence.Cut,
    QKeySequence.Paste,
    QKeySequence.Redo,
    QKeySequence.Save,
    QKeySequence.SelectAll,
    QKeySequence.Undo,
)


def _last_line(cursor: QTextCursor) -> int:
    """Return the last file line, excluding Qt's block after a final newline."""
    block = cursor.document().lastBlock()
    number = block.blockNumber()
    return number - (number > 0 and block.length() == 1)


def _normal_position(cursor: QTextCursor) -> None:
    if cursor.blockNumber() > _last_line(cursor):
        cursor.movePosition(QTextCursor.PreviousBlock)
        cursor.movePosition(QTextCursor.EndOfBlock)
    if cursor.atBlockEnd() and not cursor.atBlockStart():
        cursor.movePosition(QTextCursor.PreviousCharacter)


def _first_nonblank(cursor: QTextCursor) -> None:
    text = cursor.block().text()
    indent = len(text) - len(text.lstrip())
    # The prefix consists only of single UTF-16 code units.
    cursor.setPosition(cursor.block().position() + indent)
    _normal_position(cursor)


def _split_count(keys: str) -> tuple[int | None, str]:
    match = _COUNT_PREFIX.match(keys)
    if match is None:
        return None, keys
    return int(match[0]), keys[match.end() :]


def _move_horizontally(
    cursor: QTextCursor,
    count: int,
    *,
    backward: bool = False,
    mode: QTextCursor.MoveMode = QTextCursor.MoveAnchor,
) -> None:
    move = QTextCursor.PreviousCharacter if backward else QTextCursor.NextCharacter
    at_boundary = cursor.atBlockStart if backward else cursor.atBlockEnd
    for _ in range(count):
        if at_boundary():
            break
        cursor.movePosition(move, mode)


def _word_starts(block: QTextBlock, offset: int = 0) -> Iterator[int]:
    if block.length() == 1:
        yield 0  # An empty line is a word boundary.
    matches = _WORDS.globalMatch(block.text(), offset)
    while matches.hasNext():
        yield matches.next().capturedStart()


def _move_word(
    cursor: QTextCursor,
    count: int,
    *,
    forward: bool,
    stop_at_line_end: bool = False,
) -> None:
    block = cursor.block()
    column = cursor.positionInBlock()
    last_line = _last_line(cursor)
    while block.isValid() and block.blockNumber() <= last_line:
        if forward:
            for start in _word_starts(block, max(0, column)):
                if start <= column:
                    continue
                count -= 1
                if count == 0:
                    cursor.setPosition(block.position() + start)
                    return
        else:
            starts = []
            for start in _word_starts(block):
                if start >= column:
                    break
                starts.append(start)
            if count <= len(starts):
                cursor.setPosition(block.position() + starts[-count])
                return
            count -= len(starts)
        if stop_at_line_end and count == 1:
            # The final w of dw stops at the end of its line. On a blank line
            # it deletes the line separator, if there is one.
            cursor.setPosition(block.position() + block.length() - 1)
            if block.length() == 1:
                cursor.movePosition(QTextCursor.NextCharacter)
            return
        block = block.next() if forward else block.previous()
        column = -1 if forward else block.length()

    if forward:
        block = cursor.document().findBlockByNumber(last_line)
        cursor.setPosition(block.position() + block.length() - 1)
    else:
        cursor.movePosition(QTextCursor.Start)


def _line_selection(first: QTextBlock, last: QTextBlock) -> QTextCursor:
    following = last.next()
    end = (
        following.position()
        if following.isValid()
        else last.position() + last.length() - 1
    )
    selection = QTextCursor(first)
    selection.setPosition(end, QTextCursor.KeepAnchor)
    return selection


def _ends_with_newline(selection: QTextCursor) -> bool:
    return selection.hasSelection() and (
        selection.document().characterAt(selection.selectionEnd() - 1) == "\u2029"
    )


def _insert_text(cursor: QTextCursor, text: str) -> None:
    """Insert multiline text without duplicating the diff's alignment gaps."""
    if not text:
        return
    if "\n" not in text:
        cursor.insertText(text)
        return
    original_format = cursor.blockFormat()
    if not original_format.topMargin():
        cursor.insertText(text)
        return
    lines = text.split("\n")
    new_format = cursor.blockFormat()
    new_format.setTopMargin(0)
    at_line_start = cursor.atBlockStart()
    if at_line_start:
        cursor.setBlockFormat(new_format)
    for index, line in enumerate(lines):
        if index:
            # An existing block's gap stays above its original text.
            restore_gap = at_line_start and index == len(lines) - 1
            cursor.insertBlock(original_format if restore_gap else new_format)
        if line:
            cursor.insertText(line)


def _replace_text(cursor: QTextCursor, text: str) -> None:
    cursor.beginEditBlock()
    cursor.removeSelectedText()
    _insert_text(cursor, text)
    cursor.endEditBlock()


@dataclass
class VimRegister:
    """Share the unnamed register between working-tree editors."""

    text: str = ""
    linewise: bool = False


class VimKeys:
    """Interpret modal keystrokes over a single Qt document."""

    def __init__(
        self,
        editor: QTextEdit,
        insert_line: Callable[[], None],
        mode_changed: Callable[[str], None],
        yank_highlight: Callable[[QTextCursor], None],
        *,
        register: VimRegister,
        repeat_search: Callable[[bool, int], None],
        open_search: Callable[[str, int], None],
        open_command: Callable[[], None],
        diff_command: Callable[[str, int], None] | None = None,
    ) -> None:
        self._editor = editor
        self._insert_line = insert_line
        self._mode_changed = mode_changed
        self._yank_highlight = yank_highlight
        self._register = register
        self._repeat_search = repeat_search
        self._open_search = open_search
        self._open_command = open_command
        self._diff_command = diff_command
        self._pending = ""
        self._mode = "NORMAL"
        self._visual_anchor: QTextCursor | None = None
        self._visual_cursor: QTextCursor | None = None
        self._insert_start: QTextCursor | None = None
        self._insert_end = 0
        self._insert_count = 1
        self._insert_command = ""
        self._insert_revision: int | None = None
        editor.selectionChanged.connect(self._sync_visual_selection)
        self._mode_changed(self._mode)

    @property
    def mode(self) -> str:
        """Return the current mode for the editor's input and display state."""
        return self._mode

    @property
    def in_insert_mode(self) -> bool:
        """Return whether Qt should receive native text input."""
        return self._mode == "INSERT"

    def cursor(self) -> QTextCursor:
        """Return the caret position separately from the Visual selection."""
        if self._visual_cursor is not None:
            return QTextCursor(self._visual_cursor)
        return self._editor.textCursor()

    def set_cursor(self, cursor: QTextCursor) -> None:
        """Move the caret and extend any active Visual selection."""
        if self._visual_anchor is not None:
            self._visual_cursor = QTextCursor(cursor)
            cursor = self._visual_selection()
        self._editor.setTextCursor(cursor)

    def clear_pending(self) -> None:
        """Discard any partial Normal mode command."""
        self._pending = ""

    def reset(self) -> None:
        """Return to Normal mode when the editor reloads its document."""
        self.clear_pending()
        self._insert_start = None
        self._insert_revision = None
        self.leave_visual_mode()
        self._set_mode("NORMAL")

    def leave_visual_mode(self, *, preserve_selection: bool = False) -> None:
        """Clear Visual state before another way of selecting text takes over."""
        cursor = self._visual_cursor
        if cursor is None:
            return
        self._visual_anchor = self._visual_cursor = None
        self.clear_pending()
        if not preserve_selection:
            self.set_cursor(cursor)
        self._set_mode("NORMAL")

    def _sync_visual_selection(self) -> None:
        if self._visual_anchor is None:
            return
        actual = self._editor.textCursor()
        expected = self._visual_selection()
        if (
            actual.position() != expected.position()
            or actual.anchor() != expected.anchor()
        ):
            self.leave_visual_mode(preserve_selection=True)

    def _set_mode(self, mode: str) -> None:
        if self._mode != mode:
            self._mode = mode
            self._mode_changed(mode)

    def _is_control_command(self, key: int, modifiers: Qt.KeyboardModifier) -> bool:
        if self.in_insert_mode or (
            key != Qt.Key_R and (self._mode != "NORMAL" or key not in _PAGE_KEYS)
        ):
            return False
        control = Qt.ControlModifier
        if sys.platform == "darwin" and not QApplication.testAttribute(
            Qt.AA_MacDontSwapCtrlAndMeta
        ):
            control = Qt.MetaModifier
        return modifiers == control

    def wants_shortcut(self, event: QKeyEvent) -> bool:
        """Return whether the diff editor should claim a modal shortcut."""
        if self._editor.isReadOnly():
            return False
        modifiers = event.modifiers() & ~Qt.KeypadModifier
        key = event.key()
        return (key == Qt.Key_Escape and modifiers == Qt.NoModifier) or (
            self._is_control_command(key, modifiers)
        )

    def handle_key(self, event: QKeyEvent) -> bool:
        """Return whether Vim handled the key before Qt's default editing."""
        if self._editor.isReadOnly():
            return False
        modifiers = event.modifiers() & ~Qt.KeypadModifier
        key = event.key()
        if key == Qt.Key_Escape and modifiers == Qt.NoModifier:
            self.clear_pending()
            self.leave_visual_mode()
            cursor = self._finish_insert() if self.in_insert_mode else self.cursor()
            cursor.clearSelection()
            self._set_mode("NORMAL")
            _normal_position(cursor)
            self.set_cursor(cursor)
            return True
        if self.in_insert_mode:
            return False
        if key in _MODIFIER_KEYS:
            # Qt delivers the modifier's own press before the chord key.
            return True
        if self._is_control_command(key, modifiers):
            count, command = _split_count(self._pending)
            self.clear_pending()
            if self._mode == "NORMAL" and not command:
                if key == Qt.Key_R:
                    self._undo(count or 1, redo=True)
                elif count is None or count <= _COUNT_LIMIT:
                    self._page(key, count or 1)
            return True
        text = event.text()
        # Qt also inserts spacing characters such as Option+Space on macOS.
        text_input = text[:1] >= " "
        if modifiers == Qt.NoModifier and key in _MOTION_KEYS:
            self._submit(_MOTION_KEYS[key])
            return True
        if (
            key not in _EDIT_KEYS
            and modifiers in (Qt.NoModifier, Qt.ShiftModifier)
            and text_input
        ):
            self._submit(text)
            return True
        if key in _EDIT_KEYS or text_input:
            self.clear_pending()
            # Qt can insert printable text from Alt, Meta or AltGr events.
            return not any(event.matches(shortcut) for shortcut in _NATIVE_SHORTCUTS)
        if modifiers & (Qt.ControlModifier | Qt.MetaModifier | Qt.AltModifier):
            self.clear_pending()
        return False

    def _submit(self, key: str) -> None:
        value = self._pending + key
        self.clear_pending()
        if len(key) != 1:
            return
        leading, command = _split_count(value)
        count = leading or 1
        if self._visual_anchor is None and command.startswith(("d", "y")):
            trailing, motion = _split_count(command[1:])
            count *= trailing or 1
            command = command[0] + motion
        if count > _COUNT_LIMIT:
            return
        if command in {"", "g"}:
            self._pending = value
        elif command in {"v", "V"}:
            self._select_visual("VISUAL" if command == "v" else "VISUAL LINE")
        elif command in _MOTIONS:
            self._move(command, count, has_count=bool(leading))
        elif command in {"/", "?"}:
            self._open_search(command, count)
        elif command in {"n", "N"}:
            self._repeat_search(command == "N", count)
        elif command == ":" and leading is None and self._mode == "NORMAL":
            self._open_command()
        elif self._visual_anchor is not None:
            if command == "o":
                anchor = self._visual_anchor
                self._visual_anchor = self.cursor()
                self.set_cursor(anchor)
            elif command in {"y", "d", "x", "c", "p", "P"}:
                self._visual_action(command, count)
        elif command in {"d", "y"} or (
            self._diff_command is not None and command in {"[", "]"}
        ):
            self._pending = value
        elif self._diff_command is not None and command in {"[c", "]c", "do"}:
            self._diff_command(command, count)
        elif command in {"i", "a", "o"}:
            self._begin_insert(command, count)
        elif command in {"x", "dd", "dw", "yy", "yw"}:
            self._operate(command, count)
        elif command in {"p", "P"}:
            self._put(command == "p", count)
        elif command == "u":
            self._undo(count)

    def _command_cursor(self) -> QTextCursor:
        cursor = self.cursor()
        cursor.clearSelection()
        if self._visual_anchor is None:
            _normal_position(cursor)
        return cursor

    def obtain_diff(self, start: int, stop: int, text: str) -> None:
        """Replace a range of file lines as a single undoable Normal mode edit."""
        document = self._editor.document()
        first = document.findBlockByNumber(start)
        following = document.findBlockByNumber(stop)
        end = document.characterCount() - 1
        cursor = QTextCursor(document)
        position = first.position() if first.isValid() else end
        cursor.setPosition(position)
        cursor.setPosition(
            following.position() if following.isValid() else end, QTextCursor.KeepAnchor
        )
        _replace_text(cursor, text)
        cursor.setPosition(position)
        _normal_position(cursor)
        self.set_cursor(cursor)

    def _select_visual(self, mode: str) -> None:
        if self._mode == mode:
            return
        cursor = self._command_cursor()
        if self._visual_anchor is None:
            self._visual_anchor = QTextCursor(cursor)
        self._visual_cursor = cursor
        self._set_mode(mode)
        self._editor.setTextCursor(self._visual_selection())

    def _undo(self, count: int, *, redo: bool = False) -> None:
        document = self._editor.document()
        available = document.isRedoAvailable if redo else document.isUndoAvailable
        change = self._editor.redo if redo else self._editor.undo
        for _ in range(count):
            if not available():
                break
            change()
        self.set_cursor(self._command_cursor())

    def _visual_selection(self) -> QTextCursor:
        anchor = self._visual_anchor
        active = self._visual_cursor
        assert anchor is not None and active is not None
        backward = active.position() < anchor.position()
        first, last = (active, anchor) if backward else (anchor, active)
        if self._mode == "VISUAL LINE":
            selection = _line_selection(first.block(), last.block())
        else:
            selection = QTextCursor(last)
            # Qt selections are exclusive at the end, while Visual includes
            # the grapheme under the caret.
            if not last.atBlockEnd() or last.blockNumber() < _last_line(last):
                selection.movePosition(QTextCursor.NextCharacter)
            selection.setPosition(first.position(), QTextCursor.KeepAnchor)
        start, end = selection.selectionStart(), selection.selectionEnd()
        if backward:
            start, end = end, start
        selection.setPosition(start)
        selection.setPosition(end, QTextCursor.KeepAnchor)
        return selection

    def _visual_action(self, command: str, count: int) -> None:
        selection = self._visual_selection()
        linewise = self._mode == "VISUAL LINE"
        self.leave_visual_mode()
        if command == "y":
            self._yank(selection, linewise)
            selection.setPosition(selection.selectionStart())
            _normal_position(selection)
            self.set_cursor(selection)
        elif command == "c":
            self._visual_change(selection, linewise)
        elif command in {"p", "P"}:
            self._visual_put(selection, linewise, count)
        else:
            self._remove(selection, linewise)

    def _visual_change(self, selection: QTextCursor, linewise: bool) -> None:
        start = selection.selectionStart()
        ending = "\n" if linewise and _ends_with_newline(selection) else ""
        self._store(selection, linewise)
        self._start_insert("c", 1)
        with self.insert_edit():
            _replace_text(selection, ending)
            selection.setPosition(start)
            self.set_cursor(selection)

    def _visual_put(self, selection: QTextCursor, linewise: bool, count: int) -> None:
        start = selection.selectionStart()
        text = self._register.text
        register_linewise = self._register.linewise
        if linewise and not register_linewise and text:
            text += "\n"
        text *= count
        if linewise:
            text = text.removesuffix("\n")
            if _ends_with_newline(selection):
                text += "\n"
        elif register_linewise and text:
            text = "\n" + text
            start += 1
        _replace_text(selection, text)
        if linewise or "\n" in text or not text:
            selection.setPosition(start)
        else:
            selection.movePosition(QTextCursor.PreviousCharacter)
        _normal_position(selection)
        self.set_cursor(selection)

    def _begin_insert(self, command: str, count: int) -> None:
        cursor = self._command_cursor()
        if command == "a" and not cursor.atBlockEnd():
            cursor.movePosition(QTextCursor.NextCharacter)
        elif command == "o":
            cursor.movePosition(QTextCursor.EndOfBlock)
        self.set_cursor(cursor)
        self._start_insert(command, count)
        if command == "o":
            with self.insert_edit():
                self._insert_line()
            self._insert_start = self._editor.textCursor()
            self._insert_start.movePosition(QTextCursor.StartOfBlock)
            self._insert_start.setKeepPositionOnInsert(True)

    def _start_insert(self, command: str, count: int) -> None:
        cursor = self._editor.textCursor()
        cursor.setKeepPositionOnInsert(True)
        self._insert_start = cursor
        self._insert_end = cursor.position()
        self._insert_command = command
        self._insert_count = count
        self._insert_revision = None
        self._set_mode("INSERT")

    @contextmanager
    def insert_edit(self, event: QKeyEvent | None = None) -> Iterator[None]:
        """Join native input events while emitting changes after each event."""
        if not self.in_insert_mode or self._editor.isReadOnly():
            yield
            return
        if event is not None:
            if event.matches(QKeySequence.Undo) or event.matches(QKeySequence.Redo):
                self._insert_count = 1
                self._insert_revision = None
                yield
                return
            if event.key() in _INSERT_MOVEMENT_KEYS:
                self._insert_count = 1
        cursor = self._editor.textCursor()
        document = cursor.document()
        steps = document.availableUndoSteps()
        join = document.revision() == self._insert_revision
        if cursor.position() != self._insert_end or (
            self._insert_revision is not None and not join
        ):
            self._insert_count = 1
        if join:
            cursor.joinPreviousEditBlock()
        else:
            cursor.beginEditBlock()
        try:
            yield
        finally:
            cursor.endEditBlock()
            if join or steps != document.availableUndoSteps():
                self._insert_revision = document.revision()
            self._insert_end = self._editor.textCursor().position()

    def _finish_insert(self) -> QTextCursor:
        cursor = self._editor.textCursor()
        start = self._insert_start
        count = self._insert_count
        if (
            count > 1
            and start is not None
            and start.position() <= cursor.position() == self._insert_end
            and self._insert_revision in (None, cursor.document().revision())
        ):
            inserted = QTextCursor(cursor)
            inserted.setPosition(start.position())
            inserted.setPosition(cursor.position(), QTextCursor.KeepAnchor)
            text = inserted.selectedText().replace("\u2029", "\n")
            if self._insert_command == "o":
                text = "\n" + text
            if text:
                with self.insert_edit():
                    _insert_text(cursor, text * (count - 1))
        if not cursor.atBlockStart():
            cursor.movePosition(QTextCursor.PreviousCharacter)
        self._insert_start = None
        self._insert_revision = None
        return cursor

    def _operate(self, command: str, count: int) -> None:
        cursor = self._command_cursor()
        linewise = command in {"dd", "yy"}
        if command == "x":
            _move_horizontally(cursor, count, mode=QTextCursor.KeepAnchor)
        elif linewise:
            first = cursor.blockNumber()
            last = min(first + count - 1, _last_line(cursor))
            cursor = _line_selection(
                cursor.block(), cursor.document().findBlockByNumber(last)
            )
        else:
            end = QTextCursor(cursor)
            _move_word(end, count, forward=True, stop_at_line_end=True)
            cursor.setPosition(end.position(), QTextCursor.KeepAnchor)
        if command.startswith("y"):
            self._yank(cursor, linewise)
        else:
            self._remove(cursor, linewise)

    def _store(self, selection: QTextCursor, linewise: bool) -> None:
        # selectedText() preserves NBSP and uses U+2029 only between blocks.
        text = selection.selectedText().replace("\u2029", "\n")
        if linewise and not text.endswith("\n"):
            text += "\n"
        self._register.text = text
        self._register.linewise = linewise

    def _yank(self, selection: QTextCursor, linewise: bool) -> None:
        if selection.hasSelection() or linewise:
            self._store(selection, linewise)
            self._yank_highlight(selection)

    def _remove(self, selection: QTextCursor, linewise: bool) -> None:
        if selection.hasSelection():
            self._store(selection, linewise)
            end = selection.selectionEnd()
            if linewise and end == selection.document().characterCount() - 1:
                # At an unterminated EOF, remove the preceding separator too.
                last = selection.document().lastBlock()
                if last.length() > 1 and selection.selectionStart() > 0:
                    selection.setPosition(selection.selectionStart())
                    selection.movePosition(QTextCursor.PreviousCharacter)
                    selection.setPosition(end, QTextCursor.KeepAnchor)
            _replace_text(selection, "")
        _normal_position(selection)
        if linewise:
            _first_nonblank(selection)
        self.set_cursor(selection)

    def _put(self, after: bool, count: int) -> None:
        if not self._register.text:
            return
        cursor = self._command_cursor()
        text = self._register.text * count
        linewise = self._register.linewise
        added_break = False
        if linewise:
            if cursor.document().isEmpty():
                text = text[:-1]
            elif not after:
                cursor.movePosition(QTextCursor.StartOfBlock)
            elif cursor.block().next().isValid():
                cursor.movePosition(QTextCursor.NextBlock)
            else:
                cursor.movePosition(QTextCursor.EndOfBlock)
                added_break = True
                text = "\n" + text[:-1]
        elif after and not cursor.atBlockEnd():
            cursor.movePosition(QTextCursor.NextCharacter)
        start = cursor.position() + added_break
        _replace_text(cursor, text)
        if linewise:
            cursor.setPosition(start)
            _first_nonblank(cursor)
        elif text:
            cursor.movePosition(QTextCursor.PreviousCharacter)
            _normal_position(cursor)
        self.set_cursor(cursor)

    def _page(self, key: int, count: int) -> None:
        editor = self._editor
        height = editor.viewport().height()
        page = height // 2 if key in (Qt.Key_D, Qt.Key_U) else height
        distance = max(1, page) * count
        if key in (Qt.Key_B, Qt.Key_U):
            distance = -distance
        scroll = editor.verticalScrollBar()
        previous_scroll = scroll.value()
        caret = editor.cursorRect(self._command_cursor())
        row_y = max(0, min(caret.center().y(), height - 1))
        scroll.setValue(previous_scroll + distance)
        # Keep moving the caret when the scrollbar reaches either end.
        point = QPoint(
            caret.left(), row_y + distance - (scroll.value() - previous_scroll)
        )
        cursor = editor.cursorForPosition(point)
        _normal_position(cursor)
        rect = editor.cursorRect(cursor)
        # Qt can place a point in a deletion gap on the line below it.
        if rect.top() >= height and cursor.movePosition(QTextCursor.PreviousBlock):
            rect = editor.cursorRect(cursor)
        if rect.top() < height and rect.bottom() >= 0:
            point.setY(rect.center().y())
            cursor = editor.cursorForPosition(point)
            _normal_position(cursor)
            self.set_cursor(cursor)

    def _move(self, command: str, count: int, *, has_count: bool) -> None:
        cursor = self._command_cursor()
        if command in {"h", "l"}:
            _move_horizontally(cursor, count, backward=command == "h")
        elif command in {"j", "k"}:
            operation = QTextCursor.Down if command == "j" else QTextCursor.Up
            remaining = (
                _last_line(cursor) - cursor.blockNumber()
                if command == "j"
                else cursor.blockNumber()
            )
            if remaining > 0:
                cursor.movePosition(
                    operation, QTextCursor.MoveAnchor, min(count, remaining)
                )
            horizontal = cursor.verticalMovementX()
            _normal_position(cursor)
            cursor.setVerticalMovementX(horizontal)
            self.set_cursor(cursor)
            return
        elif command in {"w", "b"}:
            _move_word(cursor, count, forward=command == "w")
        elif command == "0":
            cursor.movePosition(QTextCursor.StartOfBlock)
        elif command == "^":
            _first_nonblank(cursor)
        elif command == "$":
            if count > 1:
                line = min(cursor.blockNumber() + count - 1, _last_line(cursor))
                cursor.setPosition(cursor.document().findBlockByNumber(line).position())
            cursor.movePosition(QTextCursor.EndOfBlock)
        else:
            line = _last_line(cursor)
            if has_count or command == "gg":
                line = min(line, count - 1)
            cursor.setPosition(cursor.document().findBlockByNumber(line).position())
            _first_nonblank(cursor)
        if self._visual_anchor is None:
            _normal_position(cursor)
        self.set_cursor(cursor)
