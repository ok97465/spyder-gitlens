"""Identify the native preview for an untracked file."""

# Standard library imports
import stat
from pathlib import Path
from typing import Literal

# Third party imports
from binaryornot.helpers import is_binary_string
from qtpy.QtCore import QFile, QIODevice
from qtpy.QtGui import QImage, QImageReader

# Local imports
from spyder_gitlens.git import GitError

_MAX_IMAGE_PIXELS = 16_000_000
_TEXT_SAMPLE_SIZE = 1024


def inspect_untracked_file(path: Path) -> Literal["text", "binary", "symlink"] | QImage:
    """Identify a preview without reading the target of a symbolic link."""
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        return "symlink"
    if not stat.S_ISREG(mode):
        raise GitError(f"{path} is not a regular file.")

    device = QFile(str(path))
    if not device.open(QIODevice.ReadOnly):
        raise OSError(f"Could not read {path}: {device.errorString()}")
    try:
        sample = bytes(device.read(_TEXT_SAMPLE_SIZE))
        sample_may_continue = not device.atEnd()
        if device.error() != QFile.NoError or not device.seek(0):
            raise OSError(f"Could not read {path}: {device.errorString()}")
        if not sample:
            return "text"

        reader = QImageReader(device)
        reader.setDecideFormatFromContent(True)
        reader.setAutoTransform(True)
        if reader.canRead():
            size = reader.size()
            if not size.isEmpty() and size.width() * size.height() <= _MAX_IMAGE_PIXELS:
                image = reader.read()
                if not image.isNull():
                    return image
            return "binary"

        if sample_may_continue:
            # A byte limit can cut a UTF-8 character in half.
            try:
                sample.decode("utf-8")
            except UnicodeDecodeError as exc:
                if exc.reason == "unexpected end of data":
                    sample = sample[: exc.start]
        return "binary" if path.suffix == ".pyc" or is_binary_string(sample) else "text"
    finally:
        device.close()
