"""Exercise source control against real Git repositories."""

# Standard library imports
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# Local imports
from spyder_gitlens.git import (
    Change,
    DiffRow,
    GitError,
    apply_worktree_hunk,
    commit,
    commit_comparison,
    commit_files,
    draft_hunks,
    find_repository,
    read_blob_lines,
    read_history,
    read_status,
    revert,
    stage,
    stage_all,
    unstage,
    worktree_comparison,
)


class GitTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.sandbox = Path(directory.name).resolve()
        self.root = self.sandbox / "저장소 with spaces"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "GitLens Tests")
        self.git("config", "user.email", "gitlens@example.test")
        self.git("config", "commit.gpgSign", "false")
        self.git("config", "core.hooksPath", str(self.sandbox / "no-hooks"))

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True,
            check=True,
            encoding="utf-8",
        )
        return result.stdout.strip()

    def write(self, filename: str, content: str) -> None:
        (self.root / filename).write_text(content, encoding="utf-8")

    def test_draft_hunks_use_line_offsets_for_separate_edits(self) -> None:
        original = "start\nremove\nrepeat\nrepeat\nanchor\nin between\nlast"
        draft = "start\nrepeat\nrepeat\nanchor\ninsert\nin between\nlast edit"

        self.assertEqual(
            draft_hunks(original, draft), ((1, 1, 1, 0), (5, 0, 4, 1), (6, 1, 6, 1))
        )
        self.assertEqual(draft_hunks(original, original + "\n"), ((6, 1, 6, 1),))
        self.assertEqual(draft_hunks(original, original), ())

    def test_draft_hunks_ignore_inherited_context_and_diff_order(
        self,
    ) -> None:
        self.write("order", "*.py\n")
        with patch.dict(
            os.environ,
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "diff.orderFile",
                "GIT_CONFIG_VALUE_0": "order",
                "GIT_DIFF_OPTS": "--unified=3",
            },
        ):
            self.assertEqual(
                draft_hunks("first\noriginal\nlast\n", "first\ndraft\nlast\n"),
                ((1, 1, 1, 1),),
            )

    @unittest.skipUnless(os.name == "posix", "Requires executable file modes")
    def test_worktree_mode_change_keeps_the_text_comparison(self) -> None:
        filename = "script.sh"
        self.git("config", "core.filemode", "true")
        self.write(filename, "echo unchanged\n")
        path = self.root / filename
        path.chmod(0o644)
        self.git("add", "--", filename)
        commit(self.root, "Initial commit")
        path.chmod(0o755)

        change = read_status(self.root).unstaged[0]
        comparison = worktree_comparison(self.root, "unstaged", change)

        self.assertEqual(
            comparison.rows, (DiffRow("echo unchanged", "echo unchanged", 1, 1, None),)
        )
        self.assertEqual(comparison.hunks, ())
        self.assertIn("new mode 100755", comparison.message)

    def test_unborn_repository_and_untracked_files(self) -> None:
        nested = self.root / "nested"
        nested.mkdir()
        self.assertEqual(find_repository(nested), self.root)
        with self.assertRaises(GitError):
            find_repository(self.sandbox)

        filename = "nested/새 파일.txt"
        self.write(filename, "first line\n")
        (self.root / "data.bin").write_bytes(b"\x00binary")
        status = read_status(self.root)
        self.assertEqual(status.branch, "main")
        self.assertEqual(read_history(self.root), ())
        text = Change(filename, "?")
        binary = Change("data.bin", "?")
        self.assertCountEqual(status.untracked, (text, binary))
        text_comparison = worktree_comparison(self.root, "untracked", text)
        self.assertEqual(
            text_comparison.rows, (DiffRow(None, "first line", None, 1, 0),)
        )
        self.assertIs(text_comparison.original_ends_with_newline, False)
        binary_comparison = worktree_comparison(self.root, "untracked", binary)
        self.assertEqual(binary_comparison.rows, ())
        self.assertEqual(binary_comparison.hunks, ())
        self.assertIn("Binary files", binary_comparison.message)

        stage(self.root, text)
        status = read_status(self.root)
        self.assertEqual(status.staged, (Change(filename, "A"),))
        staged_comparison = worktree_comparison(self.root, "staged", status.staged[0])
        self.assertEqual(staged_comparison.rows, text_comparison.rows)
        self.assertFalse(staged_comparison.hunks[0].can_stage)
        self.assertFalse(staged_comparison.hunks[0].can_revert)
        unstage(self.root, status.staged[0])
        status = read_status(self.root)
        self.assertEqual(status.staged, ())
        self.assertCountEqual(status.untracked, (text, binary))

        (self.root / "data.bin").unlink()
        with self.assertRaises(GitError):
            worktree_comparison(self.root, "untracked", binary)

    def test_repository_paths_override_an_inherited_git_environment(self) -> None:
        other = self.sandbox / "other"
        subprocess.run(
            ["git", "init", "--initial-branch=other", str(other)],
            capture_output=True,
            check=True,
        )
        self.write("selected.txt", "selected repository\n")
        environment = {
            "GIT_DIR": str(other / ".git"),
            "GIT_WORK_TREE": str(other),
            "GIT_INDEX_FILE": str(other / ".git" / "other-index"),
        }
        with patch.dict(os.environ, environment):
            self.assertEqual(find_repository(self.root), self.root)
            status = read_status(self.root)
            self.assertEqual(status.branch, "main")
            self.assertEqual(status.untracked, (Change("selected.txt", "?"),))
            stage(self.root, status.untracked[0])

        self.assertEqual(read_status(self.root).staged, (Change("selected.txt", "A"),))
        self.assertFalse((other / ".git" / "other-index").exists())

    def test_untracked_dash_filename_is_read_from_the_worktree(self) -> None:
        self.write("-", "literal dash\n")
        (change,) = read_status(self.root).untracked
        self.assertEqual(change, Change("-", "?"))
        comparison = worktree_comparison(self.root, "untracked", change)
        self.assertEqual(comparison.rows, (DiffRow(None, "literal dash", None, 1, 0),))
        self.assertTrue(comparison.hunks[0].can_stage)
        self.assertFalse(comparison.hunks[0].can_revert)
        apply_worktree_hunk(self.root, "untracked", change, comparison, 0, "stage")
        self.assertEqual(read_status(self.root).staged, (Change("-", "A"),))

    def test_staged_and_unstaged_changes_use_different_diff_bases(self) -> None:
        filename = "한글 [a].txt"
        self.write(filename, "committed\n")
        self.git("add", "--", filename)
        commit(self.root, "Initial commit")

        self.write(filename, "staged\n")
        matching_glob = "한글 a.txt"
        self.write(matching_glob, "do not stage\n")
        stage(self.root, Change(filename, "M"))
        self.write(filename, "worktree\n")
        status = read_status(self.root)
        change = Change(filename, "M")
        self.assertEqual(status.staged, (change,))
        self.assertEqual(status.unstaged, (change,))
        self.assertEqual(status.untracked, (Change(matching_glob, "?"),))

        staged_diff = worktree_comparison(self.root, "staged", change)
        self.assertEqual(staged_diff.rows, (DiffRow("committed", "staged", 1, 1, 0),))
        unstaged_diff = worktree_comparison(self.root, "unstaged", change)
        self.assertEqual(unstaged_diff.rows, (DiffRow("staged", "worktree", 1, 1, 0),))

        commit(self.root, "Stage only")
        self.assertEqual(read_status(self.root).unstaged, (change,))
        latest = read_history(self.root)[0]
        self.assertEqual(latest.subject, "Stage only")
        self.assertEqual(commit_files(self.root, latest), (change,))
        comparison = commit_comparison(self.root, latest, change)
        self.assertEqual(comparison.rows, staged_diff.rows)
        self.assertFalse(comparison.hunks[0].can_stage)
        self.assertFalse(comparison.hunks[0].can_revert)

    def test_worktree_comparison_reports_the_original_final_newline(self) -> None:
        filename = "eof.txt"
        change = Change(filename, "M")
        self.write(filename, "first\nlast")
        self.git("add", "--", filename)

        unchanged = worktree_comparison(
            self.root, "unstaged", change, include_unchanged=True
        )
        self.assertIs(unchanged.original_ends_with_newline, False)

        self.write(filename, "changed first\nlast")
        comparison = worktree_comparison(self.root, "unstaged", change)
        self.assertIs(comparison.original_ends_with_newline, False)

        self.write(filename, "first\nlast\n")
        comparison = worktree_comparison(self.root, "unstaged", change)
        self.assertIs(comparison.original_ends_with_newline, False)

        self.git("add", "--", filename)
        self.write(filename, "first\nlast")
        comparison = worktree_comparison(self.root, "unstaged", change)
        self.assertIs(comparison.original_ends_with_newline, True)

    def test_stash_pop_conflicts_compare_against_an_available_index_stage(self) -> None:
        deleted_here = "우리 쪽에서 삭제 [1].txt"
        deleted_there = "deleted in stash.txt"
        both_modified = "modified on both sides.txt"
        both_added = "added on both sides.txt"
        for path in (deleted_here, deleted_there, both_modified):
            self.write(path, "base\n")
        self.git("add", "-A")
        commit(self.root, "Initial commit")

        for path in (deleted_here, both_modified, both_added):
            self.write(path, "stashed\n")
        (self.root / deleted_there).unlink()
        self.git("add", "-A")
        self.git("stash", "push")

        for path in (deleted_there, both_modified, both_added):
            self.write(path, "current branch\n")
        (self.root / deleted_here).unlink()
        self.git("add", "-A")
        commit(self.root, "Current branch changes")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("stash", "pop")

        changes = {change.path: change for change in read_status(self.root).unstaged}
        self.assertEqual(
            {path: change.code for path, change in changes.items()},
            {
                deleted_here: "DU",
                deleted_there: "UD",
                both_modified: "UU",
                both_added: "AA",
            },
        )
        for path, change in changes.items():
            with self.subTest(conflict=change.code):
                comparison = worktree_comparison(self.root, "unstaged", change)
                self.assertIn("Merge conflict", comparison.message)
                self.assertTrue(comparison.hunks)
                for hunk in comparison.hunks:
                    self.assertFalse(hunk.can_stage)
                    self.assertFalse(hunk.can_revert)
                originals = [
                    row.original for row in comparison.rows if row.original is not None
                ]
                currents = [
                    row.current for row in comparison.rows if row.current is not None
                ]
                self.assertEqual(
                    originals, ["current branch" if path == both_added else "base"]
                )
                self.assertEqual(
                    "\n".join(currents) + "\n", (self.root / path).read_text()
                )

        self.write(both_added, "current branch\n")
        unchanged = worktree_comparison(self.root, "unstaged", changes[both_added])
        self.assertEqual(
            unchanged.rows, (DiffRow("current branch", "current branch", 1, 1, None),)
        )
        self.assertEqual(unchanged.hunks, ())
        self.assertIn("Merge conflict", unchanged.message)

        (self.root / deleted_there).unlink()
        removed = worktree_comparison(self.root, "unstaged", changes[deleted_there])
        self.assertEqual(removed.rows, (DiffRow("base", None, 1, None, 0),))

    def test_blob_snapshots_use_the_git_side_even_when_the_file_is_missing_or_recreated(
        self,
    ) -> None:
        filename = "한글 [a].txt"
        self.write(filename, "committed")
        self.git("add", "--", filename)
        commit(self.root, "Initial commit")
        self.write(filename, "index\n\n")
        stage(self.root, Change(filename, "M"))
        (self.root / filename).unlink()

        status = read_status(self.root)
        self.assertEqual(status.staged, (Change(filename, "M"),))
        self.assertEqual(status.unstaged, (Change(filename, "D"),))
        self.assertEqual(read_blob_lines(self.root, filename, "HEAD"), ("committed",))
        self.assertEqual(read_blob_lines(self.root, filename), ("index", ""))

        stage(self.root, status.unstaged[0])
        self.write(filename, "recreated worktree file\n")
        status = read_status(self.root)
        self.assertEqual(status.staged, (Change(filename, "D"),))
        self.assertEqual(status.untracked, (Change(filename, "?"),))
        self.assertEqual(read_blob_lines(self.root, filename, "HEAD"), ("committed",))
        with self.assertRaises(GitError):
            read_blob_lines(self.root, filename)

    def test_unstaging_an_edit_keeps_the_retained_staged_comparison_equal(self) -> None:
        filename = "file.txt"
        self.write(filename, "committed\n")
        self.git("add", "--", filename)
        commit(self.root, "Initial commit")
        self.write(filename, "working edit\n")
        change = Change(filename, "M")
        stage(self.root, change)
        comparison = worktree_comparison(self.root, "staged", change)
        self.assertEqual(
            comparison.rows, (DiffRow("committed", "working edit", 1, 1, 0),)
        )

        unstage(self.root, change)
        self.assertEqual(read_status(self.root).unstaged, (change,))
        comparison = worktree_comparison(
            self.root, "staged", change, include_unchanged=True
        )
        self.assertEqual(
            comparison.rows, (DiffRow("committed", "committed", 1, 1, None),)
        )
        self.assertEqual(comparison.hunks, ())

    def test_stage_all_records_tracked_and_untracked_changes(self) -> None:
        self.write("modified.txt", "original\n")
        self.write("deleted.txt", "original\n")
        self.git("add", "-A")
        commit(self.root, "Initial commit")

        self.write("modified.txt", "modified\n")
        (self.root / "deleted.txt").unlink()
        self.write("미추적 파일.txt", "new\n")
        stage_all(self.root)

        status = read_status(self.root)
        self.assertCountEqual(
            status.staged,
            (
                Change("modified.txt", "M"),
                Change("deleted.txt", "D"),
                Change("미추적 파일.txt", "A"),
            ),
        )
        self.assertEqual(status.unstaged, ())
        self.assertEqual(status.untracked, ())

    def test_staging_a_deleted_file_leaves_its_replacement_directory_untracked(
        self,
    ) -> None:
        self.write("tracked", "original\n")
        self.git("add", "--", "tracked")
        commit(self.root, "Initial commit")
        tracked = self.root / "tracked"
        tracked.unlink()
        tracked.mkdir()
        self.write("tracked/draft.txt", "draft\n")

        (deletion,) = read_status(self.root).unstaged
        stage(self.root, deletion)

        status = read_status(self.root)
        self.assertEqual(status.staged, (Change("tracked", "D"),))
        self.assertEqual(status.untracked, (Change("tracked/draft.txt", "?"),))

    def test_revert_tracked_edit_preserves_staged_version_and_other_files(self) -> None:
        selected = "한글 [a].txt"
        other = "한글 a.txt"
        self.write(selected, "committed\n")
        self.write(other, "original\n")
        self.git("add", "-A")
        commit(self.root, "Initial commit")
        self.write(selected, "staged\n")
        stage(self.root, Change(selected, "M"))
        self.write(selected, "unstaged\n")
        self.write(other, "do not revert\n")

        change = Change(selected, "M")
        with self.assertRaises(GitError):
            revert(self.root, "staged", change)
        self.assertEqual(
            (self.root / selected).read_text(encoding="utf-8"), "unstaged\n"
        )

        revert(self.root, "unstaged", change)
        status = read_status(self.root)
        self.assertEqual(status.staged, (change,))
        self.assertEqual(status.unstaged, (Change(other, "M"),))
        self.assertEqual(self.git("show", f":{selected}"), "staged")
        self.assertEqual((self.root / selected).read_text(encoding="utf-8"), "staged\n")
        self.assertEqual(
            (self.root / other).read_text(encoding="utf-8"), "do not revert\n"
        )

    def test_revert_removes_only_the_selected_currently_untracked_path(self) -> None:
        selected = "한글 [a].txt"
        other = "한글 a.txt"
        self.write(selected, "selected\n")
        self.write(other, "leave untracked\n")
        change = Change(selected, "?")
        stage(self.root, change)
        with self.assertRaisesRegex(GitError, "no longer available"):
            revert(self.root, "untracked", change)
        self.assertTrue((self.root / selected).exists())

        unstage(self.root, Change(selected, "A"))
        revert(self.root, "untracked", change)
        self.assertFalse((self.root / selected).exists())
        self.assertEqual(
            (self.root / other).read_text(encoding="utf-8"), "leave untracked\n"
        )

    def test_revert_cannot_overwrite_an_untracked_directory_blocking_a_file(
        self,
    ) -> None:
        tracked = self.root / "tracked"
        self.write("tracked", "committed\n")
        self.git("add", "-A")
        commit(self.root, "Initial commit")
        tracked.unlink()
        tracked.mkdir()
        self.write("tracked/draft.txt", "keep this draft\n")

        (change,) = read_status(self.root).unstaged
        self.assertEqual(change, Change("tracked", "D"))
        with self.assertRaisesRegex(GitError, "A directory"):
            revert(self.root, "unstaged", change)
        self.assertEqual(
            (tracked / "draft.txt").read_text(encoding="utf-8"), "keep this draft\n"
        )

    def test_revert_intent_to_add_rename_preserves_the_staged_source(self) -> None:
        self.write("old.txt", "committed\n")
        self.git("add", "--", "old.txt")
        commit(self.root, "Initial commit")
        self.write("old.txt", "staged edit\n")
        self.git("add", "--", "old.txt")
        source = self.root / "old.txt"
        destination = source.rename(self.root / "new.txt")
        self.git("add", "-N", "--", "new.txt")

        (rename,) = read_status(self.root).unstaged
        self.assertEqual(rename, Change("new.txt", "R", "old.txt"))
        revert(self.root, "unstaged", rename)

        status = read_status(self.root)
        self.assertEqual(status.staged, (Change("old.txt", "M"),))
        self.assertEqual(status.unstaged, ())
        self.assertEqual(source.read_text(encoding="utf-8"), "staged edit\n")
        self.assertFalse(destination.exists())

    def test_revert_intent_to_add_file_preserves_its_staged_deletion(self) -> None:
        self.write("file.txt", "committed\n")
        self.git("add", "--", "file.txt")
        commit(self.root, "Initial commit")
        self.git("rm", "--cached", "--", "file.txt")
        self.write("file.txt", "draft\n")
        self.git("add", "-N", "--", "file.txt")

        (addition,) = read_status(self.root).unstaged
        self.assertEqual(addition, Change("file.txt", "A"))
        revert(self.root, "unstaged", addition)

        status = read_status(self.root)
        self.assertEqual(status.staged, (Change("file.txt", "D"),))
        self.assertEqual(status.unstaged, ())
        self.assertFalse((self.root / "file.txt").exists())

    def test_status_reports_upstream_and_divergence(self) -> None:
        self.write("base.txt", "base\n")
        self.git("add", "-A")
        commit(self.root, "Initial commit")
        self.git("switch", "-c", "peer")
        self.write("peer.txt", "peer\n")
        self.git("add", "-A")
        commit(self.root, "Peer commit")

        self.git("switch", "main")
        self.git("branch", "--set-upstream-to=peer")
        self.git("config", "status.aheadBehind", "false")
        self.write("local.txt", "local\n")
        self.git("add", "-A")
        commit(self.root, "Local commit")

        status = read_status(self.root)
        self.assertEqual(status.upstream, "peer")
        self.assertEqual((status.ahead, status.behind), (1, 1))

    def test_history_distinguishes_branches_with_identical_short_names(self) -> None:
        self.write("file.txt", "original\n")
        self.git("add", "--", "file.txt")
        commit(self.root, "Initial commit")
        self.git("remote", "add", "origin", ".")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("branch", "--set-upstream-to=origin/main")
        self.git("branch", "origin/main")

        self.assertEqual(read_status(self.root).upstream, "remotes/origin/main")
        (latest,) = read_history(self.root)
        self.assertCountEqual(
            latest.refs,
            (
                "HEAD -> refs/heads/main",
                "refs/heads/origin/main",
                "refs/remotes/origin/main",
            ),
        )

    def test_stage_and_revert_separate_hunks_preserve_the_index(self) -> None:
        filename = "한글 [a].txt"
        baseline = [f"line {number}" for number in range(30)]
        self.write(filename, "\n".join(baseline) + "\n")
        self.git("add", "--", filename)
        commit(self.root, "Initial commit")

        edited = baseline.copy()
        edited[2] = "staged edit"
        edited[27] = "unstaged edit"
        self.write(filename, "\n".join(edited) + "\n")
        (change,) = read_status(self.root).unstaged
        comparison = worktree_comparison(self.root, "unstaged", change)
        self.assertEqual(len(comparison.hunks), 2)
        self.assertEqual(comparison.rows[2], DiffRow("line 2", "staged edit", 3, 3, 0))
        self.assertEqual(
            comparison.rows[15], DiffRow("line 15", "line 15", 16, 16, None)
        )
        self.assertEqual(
            comparison.rows[27], DiffRow("line 27", "unstaged edit", 28, 28, 1)
        )

        apply_worktree_hunk(self.root, "unstaged", change, comparison, 0, "stage")
        staged = baseline.copy()
        staged[2] = edited[2]
        self.assertEqual(self.git("show", f":{filename}").splitlines(), staged)
        self.assertEqual((self.root / filename).read_text().splitlines(), edited)

        comparison = worktree_comparison(self.root, "unstaged", change)
        self.assertEqual(len(comparison.hunks), 1)
        apply_worktree_hunk(self.root, "unstaged", change, comparison, 0, "revert")
        self.assertEqual((self.root / filename).read_text().splitlines(), staged)
        self.assertEqual(self.git("show", f":{filename}").splitlines(), staged)
        self.assertEqual(read_status(self.root).unstaged, ())
        self.assertEqual(worktree_comparison(self.root, "unstaged", change).rows, ())
        comparison = worktree_comparison(
            self.root, "unstaged", change, include_unchanged=True
        )
        self.assertEqual(comparison.hunks, ())
        self.assertEqual(
            comparison.rows,
            tuple(
                DiffRow(line, line, number, number, None)
                for number, line in enumerate(staged, start=1)
            ),
        )

    def test_reverting_crlf_hunk_removes_only_the_unstaged_change(self) -> None:
        self.git("config", "core.autocrlf", "input")
        self.git("config", "diff.autoRefreshIndex", "false")
        filename = "한글 [a].txt"
        other = "other.txt"
        path = self.root / filename
        self.write(filename, "committed\n")
        self.write(other, "original\n")
        self.git("add", "-A")
        commit(self.root, "Initial commit")

        path.write_bytes(b"staged\r\n")
        self.git("add", "--", filename)
        path.write_bytes(b"unstaged\r\n")
        self.write(other, "still changed\n")
        change = Change(filename, "M")
        other_change = Change(other, "M")
        self.assertCountEqual(read_status(self.root).unstaged, (change, other_change))

        comparison = worktree_comparison(self.root, "unstaged", change)
        apply_worktree_hunk(self.root, "unstaged", change, comparison, 0, "revert")

        self.assertEqual(path.read_bytes(), b"staged\n")
        self.assertEqual(self.git("show", f":{filename}"), "staged")
        self.assertFalse(worktree_comparison(self.root, "unstaged", change).raw_patch)
        # Reversal writes LF, so the index's cached CRLF size can still report M.
        for optional_locks in (True, False):
            with self.subTest(optional_locks=optional_locks):
                status = read_status(self.root, optional_locks=optional_locks)
                self.assertEqual(status.staged, (change,))
                self.assertEqual(status.unstaged, (other_change,))

    def test_reverting_to_an_empty_tracked_file_keeps_a_blank_numbered_line(
        self,
    ) -> None:
        filename = "empty.txt"
        self.write(filename, "")
        self.git("add", "--", filename)
        commit(self.root, "Initial commit")
        self.write(filename, "one added line\n")
        (change,) = read_status(self.root).unstaged
        comparison = worktree_comparison(self.root, "unstaged", change)
        apply_worktree_hunk(self.root, "unstaged", change, comparison, 0, "revert")

        comparison = worktree_comparison(
            self.root, "unstaged", change, include_unchanged=True
        )
        self.assertEqual(comparison.rows, (DiffRow("", "", 1, 1, None),))
        self.assertEqual(comparison.hunks, ())
        self.assertEqual((self.root / filename).read_bytes(), b"")

    def test_isolated_hunk_uses_right_repeated_block_after_an_insertion(self) -> None:
        filename = "repeated.txt"
        repeated = ["one", "two", "three", "TARGET", "five", "six", "seven"]
        baseline = [f"prefix {number}" for number in range(12)]
        baseline += ["a0", *repeated, "a1", "a2", *repeated, "a3"]
        self.write(filename, "\n".join(baseline) + "\n")
        self.git("add", "--", filename)
        commit(self.root, "Initial commit")
        insertion = [f"inserted {number}" for number in range(9)]
        first = baseline.index("TARGET")
        second = baseline.index("TARGET", first + 1)

        changed = [*insertion, *baseline]
        changed[len(insertion) + first] = "CHANGE"
        self.write(filename, "\n".join(changed) + "\n")
        change = Change(filename, "M")
        comparison = worktree_comparison(self.root, "unstaged", change)
        apply_worktree_hunk(self.root, "unstaged", change, comparison, 1, "stage")
        expected_index = baseline.copy()
        expected_index[first] = "CHANGE"
        self.assertEqual(self.git("show", f":{filename}").splitlines(), expected_index)

        unstage(self.root, change)
        changed[len(insertion) + second] = "CHANGE"
        self.write(filename, "\n".join(changed) + "\n")
        comparison = worktree_comparison(self.root, "unstaged", change)
        apply_worktree_hunk(self.root, "unstaged", change, comparison, 2, "revert")
        self.assertEqual(
            (self.root / filename).read_text().splitlines(), insertion + expected_index
        )
        self.assertEqual(self.git("show", f":{filename}").splitlines(), baseline)

    def test_revert_rejects_a_stale_comparison(self) -> None:
        filename = "file.txt"
        self.write(filename, "original\n")
        self.git("add", "--", filename)
        commit(self.root, "Initial commit")
        self.write(filename, "before clicking\n")
        change = Change(filename, "M")
        comparison = worktree_comparison(self.root, "unstaged", change)

        self.write(filename, "updated elsewhere\n")
        with self.assertRaisesRegex(GitError, "changed since its diff"):
            apply_worktree_hunk(self.root, "unstaged", change, comparison, 0, "revert")
        self.assertEqual((self.root / filename).read_text(), "updated elsewhere\n")
        self.assertEqual(self.git("show", f":{filename}"), "original")

    def test_renamed_file_keeps_old_path_for_index_diff_and_reset(self) -> None:
        original = "original.txt"
        renamed = "새 이름.txt"
        self.write(original, "original content\n")
        self.git("add", "--", original)
        commit(self.root, "Initial commit")
        self.git("mv", "--", original, renamed)
        self.write(renamed, "worktree content\n")

        status = read_status(self.root)
        rename = Change(renamed, "R", original)
        self.assertEqual(status.staged, (rename,))
        self.assertEqual(status.unstaged, (Change(renamed, "M"),))
        comparison = worktree_comparison(self.root, "staged", rename)
        self.assertEqual(
            comparison.rows,
            (DiffRow("original content", "original content", 1, 1, None),),
        )
        self.assertEqual(comparison.hunks, ())
        self.assertIn(b"rename from original.txt", comparison.raw_patch)
        unstage(self.root, rename)
        status = read_status(self.root)
        self.assertEqual(status.staged, ())
        self.assertEqual(status.unstaged, (Change(original, "D"),))
        self.assertEqual(status.untracked, (Change(renamed, "?"),))
        self.assertEqual(
            (self.root / renamed).read_text(encoding="utf-8"), "worktree content\n"
        )

    def test_pure_rename_keeps_equal_lines_in_worktree_and_history(self) -> None:
        self.write("old.txt", "same content\n")
        self.git("add", "--", "old.txt")
        commit(self.root, "Initial commit")
        (self.root / "old.txt").rename(self.root / "new.txt")
        self.git("add", "-N", "--", "new.txt")
        rename = Change("new.txt", "R", "old.txt")
        self.assertEqual(read_status(self.root).unstaged, (rename,))

        expected = (DiffRow("same content", "same content", 1, 1, None),)
        comparison = worktree_comparison(self.root, "unstaged", rename)
        self.assertEqual(comparison.rows, expected)
        self.assertEqual(comparison.hunks, ())
        stage(self.root, rename)
        commit(self.root, "Rename")
        latest = read_history(self.root)[0]
        self.write("new.txt", "later worktree edit\n")
        self.assertEqual(commit_files(self.root, latest), (rename,))
        comparison = commit_comparison(self.root, latest, rename)
        self.assertEqual(comparison.rows, expected)
        self.assertEqual(comparison.hunks, ())
        self.assertIn(b"similarity index 100%", comparison.raw_patch)

    def test_root_and_merge_commits_use_their_expected_diff_bases(self) -> None:
        self.write("initial.txt", "initial\n")
        self.git("add", "-A")
        commit(self.root, "Initial commit")
        initial = read_history(self.root)[0]
        initial_change = Change("initial.txt", "A")
        self.assertEqual(initial.parents, ())
        self.assertEqual(commit_files(self.root, initial), (initial_change,))
        comparison = commit_comparison(self.root, initial, initial_change)
        self.assertEqual(comparison.rows, (DiffRow(None, "initial", None, 1, 0),))

        self.git("switch", "-c", "feature")
        self.write("feature.txt", "feature\n")
        self.git("add", "-A")
        commit(self.root, "Feature commit")
        feature_oid = self.git("rev-parse", "HEAD")
        self.git("branch", "topics/local")
        self.git("tag", "feature-tag")
        self.git("update-ref", "refs/remotes/origin/feature", feature_oid)

        self.git("switch", "main")
        self.write("main.txt", "main\n")
        self.git("add", "-A")
        commit(self.root, "Main commit")
        main_oid = self.git("rev-parse", "HEAD")
        self.git("merge", "--no-ff", "-m", "Merge feature", "feature")

        history = read_history(self.root)
        merge = history[0]
        self.assertEqual(merge.parents, (main_oid, feature_oid))
        self.assertTrue(merge.oid.startswith(merge.short_oid))
        self.assertIn("HEAD -> refs/heads/main", merge.refs)
        self.assertEqual(merge.author, "GitLens Tests")
        feature = next(item for item in history if item.oid == feature_oid)
        self.assertCountEqual(
            feature.refs,
            (
                "refs/heads/feature",
                "refs/heads/topics/local",
                "refs/remotes/origin/feature",
                "tag: refs/tags/feature-tag",
            ),
        )
        self.assertEqual(history[-1].oid, initial.oid)
        feature_change = Change("feature.txt", "A")
        self.assertEqual(commit_files(self.root, merge), (feature_change,))
        comparison = commit_comparison(self.root, merge, feature_change)
        self.assertEqual(comparison.rows, (DiffRow(None, "feature", None, 1, 0),))

        self.git("switch", "--detach")
        self.write("detached.txt", "detached\n")
        self.git("add", "-A")
        commit(self.root, "Detached commit")
        self.assertEqual(read_status(self.root).branch, "Detached HEAD")
        self.assertEqual(read_history(self.root)[0].subject, "Detached commit")
