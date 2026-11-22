"""Exercise the file round trip behind saving the working-tree diff."""

# Standard library imports
import errno
import os
import stat
import tempfile
import unittest
from codecs import BOM_UTF8
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# Local imports
from spyder_gitlens import worktree_edit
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

    def test_save_accepts_windows_path_and_descriptor_metadata(self) -> None:
        path = self.root / "sample.cmd"
        path.write_bytes(b"echo original\r\n")
        original_info = path.stat()
        birthtime = original_info.st_ctime_ns
        editable_stat = worktree_edit._editable_stat
        fstat = os.fstat

        def windows_stat(info: os.stat_result, *, descriptor: bool) -> SimpleNamespace:
            return SimpleNamespace(
                st_dev=info.st_dev,
                st_ino=info.st_ino,
                st_size=info.st_size,
                st_mtime_ns=info.st_mtime_ns,
                st_ctime_ns=birthtime + 100 if descriptor else birthtime,
                st_birthtime_ns=birthtime,
                st_mode=info.st_mode & ~0o111 if descriptor else info.st_mode | 0o111,
            )

        def stat_path(filename: Path) -> SimpleNamespace | None:
            info = editable_stat(filename)
            return windows_stat(info, descriptor=False) if info is not None else None

        def stat_descriptor(fd: int) -> os.stat_result | SimpleNamespace:
            info = fstat(fd)
            return (
                windows_stat(info, descriptor=True)
                if os.path.samestat(info, original_info)
                else info
            )

        with (
            patch.multiple(worktree_edit, _WINDOWS=True, _editable_stat=stat_path),
            patch.object(os, "fstat", side_effect=stat_descriptor),
        ):
            edit = read_worktree_text(self.root, path.name)
            self.assertIsNotNone(edit)
            self.assertEqual(edit.text, "echo original\n")
            edit.save("echo edited\n")

        self.assertEqual(path.read_bytes(), b"echo edited\r\n")

    def test_save_retains_mixed_line_endings_while_editing_lines(self) -> None:
        path = self.root / "sample.py"
        original = b"first\r\nvalue = 1\nremove = 0\rkeep = 3\nlast = 4"
        working = "first\nvalue = 1\nremove = 0\nkeep = 3\nlast = 4"
        cases = (
            (working, original),
            (working.replace("1", "2"), original.replace(b"1", b"2")),
            (
                "first\ninserted\nvalue = 1\nkeep = 3\nlast = 4",
                b"first\r\ninserted\r\nvalue = 1\nkeep = 3\nlast = 4",
            ),
        )
        for edited, expected in cases:
            with self.subTest(edited=edited):
                path.write_bytes(original)
                edit = read_worktree_text(self.root, path.name)
                self.assertIsNotNone(edit)
                self.assertEqual(edit.text, working)
                edit.save(edited)
                self.assertEqual(path.read_bytes(), expected)

    def test_save_keeps_a_blank_line_between_cr_and_lf(self) -> None:
        path = self.root / "file.txt"
        path.write_bytes(b"first\rsecond\nthird")
        edit = read_worktree_text(self.root, path.name)
        self.assertIsNotNone(edit)

        edit.save(edit.text.replace("second", ""))

        self.assertEqual(path.read_bytes(), b"first\r\r\nthird")
        self.assertEqual(
            read_worktree_text(self.root, path.name).text, "first\n\nthird"
        )

    def test_save_retains_endings_in_a_long_unchanged_run_of_repeated_lines(
        self,
    ) -> None:
        path = self.root / "file.txt"
        repeated_lines = b"repeat\nrepeat\r\n" * 110
        path.write_bytes(b"first\r\n" + repeated_lines + b"last\n")
        edit = read_worktree_text(self.root, path.name)
        self.assertIsNotNone(edit)

        edit.save(
            edit.text.replace("first", "heading\ninserted").replace("last", "end")
        )

        self.assertEqual(
            path.read_bytes(), b"heading\r\ninserted\r\n" + repeated_lines + b"end\n"
        )

    @unittest.skipUnless(os.name == "posix", "Requires POSIX filename bytes")
    def test_save_preserves_filename_bytes(self) -> None:
        path = self.root / os.fsdecode(b"file\xff.txt")
        try:
            path.write_bytes(b"original\n")
        except OSError as error:
            if error.errno == errno.EILSEQ:
                self.skipTest("The filesystem requires UTF-8 filenames")
            raise
        sibling = self.root / "file.txt"
        sibling.write_bytes(b"other file\n")
        edit = read_worktree_text(self.root, path.name)
        self.assertIsNotNone(edit)

        edit.save("edited\n")

        self.assertEqual(path.read_bytes(), b"edited\n")
        self.assertEqual(sibling.read_bytes(), b"other file\n")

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
        for content in (b"a\0b", "a\u2029b".encode("utf-8")):
            with self.subTest(content=content):
                path.write_bytes(content)
                self.assertIsNone(read_worktree_text(self.root, path.name))
