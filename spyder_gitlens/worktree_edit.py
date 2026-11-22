"""Read and save the actual worktree text shown in an editable diff."""

# Standard library imports
import os
import re
import stat
import tokenize
from codecs import BOM_UTF8, BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE, BOM_UTF32_LE
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

# Third party imports
from binaryornot.helpers import is_binary_string
from qtpy.QtCore import QIODevice, QSaveFile
from spyder.utils import encoding

# Local imports
from spyder_gitlens.git import GitError

_LINE_ENDINGS = re.compile(r"\r\n|\r|\n")
_BYTE_ORDER_MARKS = (
    (BOM_UTF8, "utf-8"),
    (BOM_UTF32_LE, "utf-32-le"),
    (BOM_UTF32_BE, "utf-32-be"),
    (BOM_UTF16_LE, "utf-16-le"),
    (BOM_UTF16_BE, "utf-16-be"),
)

type _FileVersion = tuple[int, int, int, int, int, int]


def _version(info: os.stat_result) -> _FileVersion:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_mode,
    )


def _editable_version(path: Path) -> _FileVersion | None:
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
    return _version(info)


def _read_file(path: Path) -> tuple[bytes, _FileVersion] | None:
    tracked_version = _editable_version(path)
    if tracked_version is None:
        return None

    # The file could have been replaced between lstat and open. Avoid
    # opening a symlink or waiting on a pipe on systems with these flags.
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if _version(os.fstat(stream.fileno())) != tracked_version:
            raise GitError(f"The file changed while it was being read: {path}")
        data = stream.read()
    if _editable_version(path) != tracked_version:
        raise GitError(f"The file changed while it was being read: {path}")
    return data, tracked_version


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


@dataclass(frozen=True)
class WorktreeText:
    """An editable source buffer and the file snapshot it was read from."""

    path: Path
    text: str = field(repr=False)
    _data: bytes = field(repr=False)
    _version: _FileVersion = field(repr=False)
    _codec: str
    _marker: bytes
    _newline: str

    def save(self, text: str) -> None:
        """Atomically save the edits if the worktree file is current.

        Args:
            text: The complete edited buffer with LF line endings.
        """
        try:
            data = self._marker + text.replace("\n", self._newline).encode(self._codec)
        except UnicodeError as error:
            raise GitError(
                f"The edited text cannot be saved using {self._codec}: {self.path}"
            ) from error

        stale_message = f"The file changed since editing started: {self.path}"
        if _read_file(self.path) != (self._data, self._version):
            raise GitError(stale_message)
        if data == self._data:
            return

        file = QSaveFile(str(self.path))
        file.setDirectWriteFallback(False)
        if not file.open(QIODevice.WriteOnly):
            raise OSError(f"Could not save {self.path}: {file.errorString()}")
        try:
            if file.write(data) != len(data):
                raise OSError(f"Could not save {self.path}: {file.errorString()}")
            if _editable_version(self.path) != self._version:
                raise GitError(stale_message)
            if not file.commit():
                raise OSError(f"Could not save {self.path}: {file.errorString()}")
        finally:
            if file.isOpen():
                file.cancelWriting()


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
    data, version = current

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
    if any(ending.group() != newline for ending in endings):
        return None
    return WorktreeText(
        filename, text.replace(newline, "\n"), data, version, codec, marker, newline
    )
