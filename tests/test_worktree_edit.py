"""Exercise the file round trip behind saving the working-tree diff."""

# Standard library imports
import os
import stat
import tempfile
import unittest
from codecs import BOM_UTF8
from pathlib import Path

# Local imports
from spyder_gitlens.git import GitError
from spyder_gitlens.worktree_edit import read_worktree_text


class WorktreeEditTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_save_preserves_bom_crlf_unicode_and_the_missing_final_newline(
        self,
    ) -> None:
        path = self.root / "변경 파일.py"
        original = "# A\xa0B\u2028C\r\nvalue = 1"
        path.write_bytes(BOM_UTF8 + original.encode("utf-8"))
        if os.name != "nt":
            path.chmod(0o755)

        edit = read_worktree_text(self.root, path.name)
        self.assertIsNotNone(edit)
        self.assertEqual(edit.text, "# A\xa0B\u2028C\nvalue = 1")
        edit.save(edit.text.replace("1", "2"))

        self.assertEqual(
            path.read_bytes(), BOM_UTF8 + original.replace("1", "2").encode("utf-8")
        )
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755)

    def test_save_preserves_the_declared_encoding_and_final_newline(self) -> None:
        path = self.root / "sample.py"
        path.write_bytes(b"# coding: cp1252\nvalue = 'caf\xe9'\n")

        edit = read_worktree_text(self.root, path.name)
        self.assertIsNotNone(edit)
        self.assertEqual(edit.text, "# coding: cp1252\nvalue = 'café'\n")
        with self.assertRaisesRegex(GitError, "cannot be saved using cp1252"):
            edit.save(edit.text.replace("café", "한글"))
        edit.save(edit.text.replace("café", "€uro"))

        self.assertEqual(path.read_bytes(), b"# coding: cp1252\nvalue = '\x80uro'\n")

    def test_save_rejects_external_edits_and_replacements(self) -> None:
        path = self.root / "file.txt"
        for replacement in (False, True):
            with self.subTest(replacement=replacement):
                original = b"shown in the diff\n"
                path.write_bytes(original)
                edit = read_worktree_text(self.root, path.name)
                self.assertIsNotNone(edit)

                if replacement:
                    other = self.root / "replacement.txt"
                    other.write_bytes(original)
                    other.replace(path)
                    external = original
                else:
                    external = b"saved by another editor\n"
                    path.write_bytes(external)

                with self.assertRaisesRegex(GitError, "changed since editing started"):
                    edit.save("my changes\n")
                self.assertEqual(path.read_bytes(), external)

    def test_rejects_symlink_files_and_directories_and_does_not_follow_replacements(
        self,
    ) -> None:
        path = self.root / "file.txt"
        path.write_bytes(b"source\n")
        edit = read_worktree_text(self.root, path.name)
        self.assertIsNotNone(edit)
        other = self.root / "other.txt"
        other.write_bytes(b"target\n")
        link = self.root / "linked.txt"
        directory_link = self.root / "linked-directory"
        try:
            link.symlink_to(other)
            directory_link.symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest("Symbolic links are unavailable")

        self.assertIsNone(read_worktree_text(self.root, link.name))
        self.assertIsNone(
            read_worktree_text(self.root, f"{directory_link.name}/{other.name}")
        )
        link.replace(path)
        with self.assertRaisesRegex(GitError, "changed since editing started"):
            edit.save("my changes\n")
        self.assertTrue(path.is_symlink())
        self.assertEqual(other.read_bytes(), b"target\n")

    def test_keeps_binary_and_lossy_qt_text_read_only(self) -> None:
        path = self.root / "file.txt"
        for content in (b"a\0b", b"a\nb\r\nc", "a\u2029b".encode("utf-8")):
            with self.subTest(content=content):
                path.write_bytes(content)
                self.assertIsNone(read_worktree_text(self.root, path.name))
