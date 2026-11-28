"""Match Vim searches in the current Source Diff document."""

from __future__ import annotations

# Standard library imports
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from operator import itemgetter
from time import monotonic
from typing import TYPE_CHECKING

# Third party imports
from qtpy.QtCore import QRegularExpression
from spyder.api.translations import _
from spyder.config.manager import CONF

if TYPE_CHECKING:
    # Third party imports
    from qtpy.QtGui import QTextDocument
    from qtpy.QtWidgets import QTextEdit


type Match = tuple[int, int]
type DocumentVersion = tuple[QTextDocument, int]
_REGEX_MATCH_LIMIT = "(*LIMIT_MATCH=250000)"
_SEARCH_TIME_LIMIT = 0.5


def _compile_pattern(pattern: str) -> QRegularExpression:
    if len(pattern) > 256:
        raise ValueError(_("Use a search pattern of at most 256 characters."))
    ignore_case = CONF.get("spyder_okvim", "ignorecase", default=True)
    smart_case = CONF.get("spyder_okvim", "smartcase", default=True)
    options = QRegularExpression.NoPatternOption
    if ignore_case and (not smart_case or pattern == pattern.lower()):
        options |= QRegularExpression.CaseInsensitiveOption
    # Bound the work inside Qt before scanning successive lines on the UI thread.
    expression = QRegularExpression(_REGEX_MATCH_LIMIT + pattern, options)
    if not expression.isValid():
        offset = max(0, expression.patternErrorOffset() - len(_REGEX_MATCH_LIMIT))
        # Qt counts UTF-16 code units, while users count characters.
        prefix = pattern.encode("utf-16-le")[: offset * 2]
        column = len(prefix.decode("utf-16-le", errors="ignore")) + 1
        raise ValueError(
            _("Regex error at {column}: {error}").format(
                column=column, error=expression.errorString()
            )
        )
    return expression


@dataclass
class VimSearchPattern:
    """Keep the confirmed pattern and direction across working-tree tabs."""

    text: str = ""
    expression: QRegularExpression | None = None
    backward: bool = False


@dataclass(frozen=True)
class _SearchResult:
    """Keep highlights and status together when previewing and restoring."""

    message: str = ""
    version: DocumentVersion | None = None
    matches: tuple[Match, ...] = ()
    match: Match | None = None


class VimSearch:
    """Find and cache matches for one Source Diff document."""

    def __init__(
        self, editor: QTextEdit, *, shared: VimSearchPattern | None = None
    ) -> None:
        self._editor = editor
        self._pattern = shared if shared is not None else VimSearchPattern()
        self._cache_key: tuple[DocumentVersion, QRegularExpression] | None = None
        self._cached_matches: tuple[Match, ...] = ()
        self._result = _SearchResult()
        self._before_preview: _SearchResult | None = None

    @property
    def matches(self) -> tuple[Match, ...]:
        """Return highlights only while they describe the current document text."""
        if self._result.matches and self._result.version == self._document_version():
            return self._result.matches
        return ()

    @property
    def match(self) -> Match | None:
        """Return the current match for the latest result, if it is still valid."""
        return self._result.match if self.matches else None

    @property
    def message(self) -> str:
        """Return the status to show next to the search prompt."""
        return self._result.message

    def preview(
        self, pattern: str, *, backward: bool, position: int, count: int
    ) -> bool:
        """Try the input without replacing the confirmed pattern or direction."""
        if not pattern:
            self.restore()
            return False
        if self._before_preview is None:
            self._before_preview = self._result
        self._search(pattern, backward=backward, position=position, count=count)
        return self._result.match is not None

    def restore(self) -> None:
        """Restore the results shown before the prompt's first preview."""
        if self._before_preview is not None:
            self._result = self._before_preview
            self._before_preview = None

    def submit(
        self,
        pattern: str,
        *,
        backward: bool = False,
        position: int | None = None,
        count: int = 1,
    ) -> bool:
        """Search in the requested direction, reusing the last pattern if empty."""
        self.restore()
        pattern = pattern or self._pattern.text
        if not pattern:
            return False
        expression = self._search(
            pattern, backward=backward, position=position, count=count
        )
        if expression is not None:
            self._pattern.text = pattern
            self._pattern.expression = expression
            self._pattern.backward = backward
        return self._result.match is not None

    def repeat(
        self, *, reverse: bool, count: int = 1, position: int | None = None
    ) -> bool:
        """Repeat in the remembered direction or its reverse."""
        self.restore()
        if self._pattern.expression is None:
            self._result = _SearchResult(_("No previous search"))
            return False
        self._search(
            self._pattern.text,
            expression=self._pattern.expression,
            backward=self._pattern.backward != reverse,
            position=position,
            count=count,
        )
        return self._result.match is not None

    def refresh(self, *, position: int | None = None) -> None:
        """Update confirmed matches for this document without moving the caret."""
        if self._before_preview is not None:
            return
        if self._pattern.expression is None:
            self._result = _SearchResult()
            return
        self._search(
            self._pattern.text,
            expression=self._pattern.expression,
            backward=self._pattern.backward,
            position=position,
            count=None,
        )

    def _search(
        self,
        pattern: str,
        *,
        backward: bool,
        position: int | None,
        count: int | None,
        expression: QRegularExpression | None = None,
    ) -> QRegularExpression | None:
        """Update the result and return the expression if matching completed."""
        command = ("?" if backward else "/") + pattern
        version = self._document_version()
        try:
            if expression is None:
                expression = _compile_pattern(pattern)
            cache_key = version, expression
            if self._cache_key != cache_key:
                self._cached_matches = _find_matches(version[0], expression)
                self._cache_key = cache_key
        except ValueError as error:
            self._result = _SearchResult(_("{} · {}").format(error, command))
            return None
        matches = self._cached_matches
        total = len(matches)
        if not total:
            self._result = _SearchResult(_("No results · {}").format(command))
            return expression

        if position is None:
            position = self._editor.textCursor().position()
        match = None
        wrapped = False
        if count is None:
            index = bisect_right(matches, position, key=itemgetter(0)) - 1
            if index >= 0:
                start, end = matches[index]
                if position == start or position < end:
                    match = matches[index]
        else:
            if backward:
                index = bisect_left(matches, position, key=itemgetter(0)) - count
            else:
                index = bisect_right(matches, position, key=itemgetter(0)) + count - 1
            wrapped = index < 0 or index >= total
            index %= total
            match = matches[index]

        number = "–" if match is None else str(index + 1)
        progress = _("{number}/{total}").format(number=number, total=total)
        if wrapped:
            wrap = _("Wrapped to bottom") if backward else _("Wrapped to top")
            progress = _("{} · {}").format(progress, wrap)
        self._result = _SearchResult(
            _("{} · {}").format(progress, command), version, matches, match
        )
        return expression

    def _document_version(self) -> DocumentVersion:
        document = self._editor.document()
        return document, document.revision()


def _find_matches(
    document: QTextDocument, expression: QRegularExpression
) -> tuple[Match, ...]:
    limit_message = _("Search exceeded the matching limit. Simplify the pattern.")
    matches: list[Match] = []
    deadline = monotonic() + _SEARCH_TIME_LIMIT
    block = document.firstBlock()
    while block.isValid():
        origin = block.position()
        text_length = block.length() - 1
        # QTextDocument.find and spyder-okvim both treat NBSP as space.
        text = block.text().replace("\u00a0", " ")
        has_surrogates = len(text) != text_length
        iterator = expression.globalMatch(text)
        while iterator.hasNext():
            if monotonic() >= deadline:
                raise ValueError(limit_message)
            match = iterator.next()
            start = origin + match.capturedStart()
            end = origin + match.capturedEnd()
            if end < start:
                raise ValueError(_("The regex returned an invalid match range."))
            if has_surrogates and (
                "\udc00" <= document.characterAt(start) <= "\udfff"
                or "\udc00" <= document.characterAt(end) <= "\udfff"
            ):
                # A cursor inside a UTF-16 surrogate pair can split a character.
                continue
            if matches and matches[-1][0] == start:
                # A consuming match at the same position can be highlighted.
                matches[-1] = start, end
            else:
                matches.append((start, end))
            if start == end == origin + text_length:
                # Qt can invalidate the iterator after advancing past an
                # empty match at the end of the subject.
                break
        else:
            if not iterator.isValid():
                raise ValueError(limit_message)
        if monotonic() >= deadline:
            raise ValueError(limit_message)
        block = block.next()
    return tuple(matches)
