"""Read and save the actual worktree text shown in an editable diff."""

# Standard library imports
import os
import re
import stat
import tokenize
from codecs import BOM_UTF8, BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE, BOM_UTF32_LE
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile

# Third party imports
from binaryornot.helpers import is_binary_string
from spyder.utils import encoding

# Local imports
from spyder_gitlens.git import GitError

_WINDOWS = os.name == "nt"
_LINE_ENDINGS = re.compile(r"\r\n|\r|\n")
_BYTE_ORDER_MARKS = (
    (BOM_UTF8, "utf-8"),
    (BOM_UTF32_LE, "utf-32-le"),
    (BOM_UTF32_BE, "utf-32-be"),
    (BOM_UTF16_LE, "utf-16-le"),
    (BOM_UTF16_BE, "utf-16-be"),
)

type _FileVersion = tuple[int, int, int, int, int, int]


def _version(info: os.stat_result, *, compare_descriptor: bool = False) -> _FileVersion:
    timestamp = info.st_ctime_ns
    mode = info.st_mode
    if compare_descriptor and _WINDOWS:
        # Windows path and descriptor stats can disagree on ctime and on
        # execute bits inferred from the filename. Both report creation time.
        timestamp = info.st_birthtime_ns
        mode &= ~0o111
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        timestamp,
        mode,
    )


def _editable_stat(path: Path) -> os.stat_result | None:
    try:
        if path.parent.resolve(strict=True) != path.parent:
            return None
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(info.st_mode) or not os.access(path, os.W_OK):
        return None
    if not os.access(path.parent, os.W_OK | os.X_OK):
        return None
    return info


def _read_file(path: Path) -> tuple[bytes, os.stat_result] | None:
    info = _editable_stat(path)
    if info is None:
        return None
    tracked_version = _version(info)

    # The file could have been replaced between lstat and open. Avoid
    # opening a symlink or waiting on a pipe on systems with these flags.
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if _version(opened, compare_descriptor=True) != _version(
            info, compare_descriptor=True
        ):
            raise GitError(f"The file changed while it was being read: {path}")
        data = stream.read()
    current = _editable_stat(path)
    if current is None or _version(current) != tracked_version:
        raise GitError(f"The file changed while it was being read: {path}")
    return data, info


def _decode(data: bytes, path: Path) -> tuple[str, str, bytes]:
    for marker, codec in _BYTE_ORDER_MARKS:
        if data.startswith(marker):
            return data[len(marker) :].decode(codec), codec, marker

    if path.suffix.lower() in (".py", ".pyw", ".pyi", ".ipy"):
        try:
            codec, _ = tokenize.detect_encoding(BytesIO(data).readline)
            return data.decode(codec), codec, b""
        except (LookupError, SyntaxError, UnicodeError):
            pass

    try:
        return data.decode("utf-8"), "utf-8", b""
    except UnicodeDecodeError:
        text, codec = encoding.decode(data)
        return text, codec.removesuffix("-guessed").removesuffix("-default"), b""


def _line_occurrences(lines: list[str]) -> list[tuple[str, int]]:
    """Assign each line its occurrence number in the unmatched span.

    Args:
        lines: Line bodies in file order.
    """
    counts = Counter()
    occurrences = []
    for line in lines:
        counts[line] += 1
        occurrences.append((line, counts[line]))
    return occurrences


def _line_ending_spans(
    original: list[str], edited: list[str]
) -> Iterator[tuple[int, int, int]]:
    """Yield each original line span and the number of edited lines it covers.

    Args:
        original: Bodies of the original lines terminated by a newline.
        edited: Bodies of the edited lines terminated by a newline.
    """
    matcher = SequenceMatcher(None, original, edited)
    for action, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if action != "replace" or not matcher.bpopular:
            yield old_start, old_end, new_end - new_start
            continue

        # SequenceMatcher skips common lines to keep matching fast. Match
        # their occurrences in order inside unmatched spans.
        old_span = _line_occurrences(original[old_start:old_end])
        new_span = _line_occurrences(edited[new_start:new_end])
        span_matcher = SequenceMatcher(None, old_span, new_span)
        for _, first, stop, new_first, new_stop in span_matcher.get_opcodes():
            yield old_start + first, old_start + stop, new_stop - new_first


@dataclass(frozen=True)
class WorktreeText:
    """An editable source buffer and the file snapshot it was read from."""

    path: Path
    text: str = field(repr=False)
    _data: bytes = field(repr=False)
    _file_info: os.stat_result = field(repr=False)
    _codec: str
    _marker: bytes
    _newline: str
    _line_endings: tuple[str, ...] = field(default=(), repr=False)

    def _restore_line_endings(self, text: str) -> str:
        if not self._line_endings:
            return text.replace("\n", self._newline)

        old_lines = self.text.split("\n")[:-1]
        lines = text.split("\n")
        last_line = lines.pop()
        endings = []
        for old_start, old_end, new_count in _line_ending_spans(old_lines, lines):
            paired_count = min(old_end - old_start, new_count)
            endings.extend(self._line_endings[old_start : old_start + paired_count])
            endings.extend([self._newline] * (new_count - paired_count))

        parts = []
        for line, ending in zip(lines, endings, strict=True):
            if not line and ending == "\n" and parts and parts[-1] == "\r":
                # Keep adjacent bare CR and LF from collapsing into one break.
                ending = "\r\n"
            parts.extend((line, ending))
        parts.append(last_line)
        return "".join(parts)

    def save(self, text: str) -> None:
        """Atomically save the edits if the worktree file is current.

        Args:
            text: The complete edited buffer with LF line endings.
        """
        stale_message = f"The file changed since editing started: {self.path}"
        version = _version(self._file_info)
        current = _read_file(self.path)
        if current is None:
            raise GitError(stale_message)
        current_data, current_info = current
        if current_data != self._data or _version(current_info) != version:
            raise GitError(stale_message)
        if text == self.text:
            return

        try:
            data = self._marker + self._restore_line_endings(text).encode(self._codec)
        except UnicodeError as error:
            raise GitError(
                f"The edited text cannot be saved using {self._codec}: {self.path}"
            ) from error
        if data == self._data:
            return

        # Use Python's native paths to preserve filename bytes that Qt drops.
        with NamedTemporaryFile(
            "wb", dir=self.path.parent, delete_on_close=False
        ) as output:
            temporary_path = Path(output.name)
            output.write(data)
            output.flush()
            temporary_path.chmod(self._file_info.st_mode & 0o777)
            os.fsync(output.fileno())
            output.close()
            current_info = _editable_stat(self.path)
            if current_info is None or _version(current_info) != version:
                raise GitError(stale_message)
            temporary_path.replace(self.path)


def read_worktree_text(root: Path, path: str) -> WorktreeText | None:
    """Read a writable file whose text can round-trip through a Qt document.

    Args:
        root: The repository's worktree directory.
        path: The file's path relative to the worktree.
    """
    relative_path = Path(path)
    if relative_path.anchor or ".." in relative_path.parts:
        return None
    filename = root.resolve(strict=True) / relative_path
    current = _read_file(filename)
    if current is None:
        return None
    data, info = current

    try:
        text, codec, marker = _decode(data, filename)
        if marker + text.encode(codec) != data:
            return None
        sample = text[:1024].encode("utf-8")
    except (LookupError, UnicodeError):
        return None
    # Qt uses U+2029 internally for paragraphs, making a literal U+2029
    # indistinguishable from the original file's line endings.
    if "\0" in text or "\u2029" in text or is_binary_string(sample):
        return None

    endings = _LINE_ENDINGS.finditer(text)
    first_ending = next(endings, None)
    newline = first_ending.group() if first_ending else os.linesep
    mixed_endings = ()
    if any(ending.group() != newline for ending in endings):
        mixed_endings = tuple(_LINE_ENDINGS.findall(text))
        text = _LINE_ENDINGS.sub("\n", text)
    else:
        text = text.replace(newline, "\n")
    return WorktreeText(
        filename, text, data, info, codec, marker, newline, mixed_endings
    )
