"""Exercise the file type decisions behind untracked previews."""

# Standard library imports
import tempfile
import unittest
from pathlib import Path

# Local imports
from spyder_gitlens.file_preview import inspect_untracked_file


class FilePreviewTests(unittest.TestCase):
    def test_utf8_sample_can_end_inside_a_character(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "한글.txt"
            path.write_text("한글" * 200, encoding="utf-8")

            self.assertEqual(inspect_untracked_file(path), "text")

    def test_untracked_symlink_does_not_require_its_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "untracked-link"
            try:
                path.symlink_to("missing.txt")
            except OSError:
                self.skipTest("Symbolic links are unavailable")

            self.assertEqual(inspect_untracked_file(path), "symlink")
