"""Run Git commands for the source control and history panels."""

# Standard library imports
import os
import re
import subprocess
from dataclasses import dataclass, field, replace
from itertools import batched, groupby, zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

ChangeGroup = Literal["staged", "unstaged", "untracked"]
DiffAction = Literal["stage", "revert"]
type DraftHunks = tuple[tuple[int, int, int, int], ...]

# Porcelain conflict codes identify which stages exist for the path.
_CONFLICT_STAGES = {"DD": 1, "AU": 2, "UD": 1, "UA": 3, "DU": 1, "AA": 2, "UU": 1}
CONFLICT_CODES = frozenset(_CONFLICT_STAGES)
_TREE_DIFF = ("diff-tree", "--root", "-r", "--no-commit-id")
_PATCH_OPTIONS = (
    "--patch",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "-O/dev/null",
    "--output-indicator-new=+",
    "--output-indicator-old=-",
    "--output-indicator-context= ",
)
_COMPARISON_OPTIONS = (
    *_PATCH_OPTIONS,
    "--find-renames",
    "--unified=1000000",
    "--full-index",
    "--src-prefix=a/",
    "--dst-prefix=b/",
)
_HUNK_HEADER = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
_EDITABLE_INDEX_MODE = re.compile(rb"^index [\da-f]+\.\.[\da-f]+ 100(?:644|755)$")
_MODE_ONLY_PATCH = re.compile(
    rb"diff --git [^\n]+\nold mode 100(?:644|755)\nnew mode 100(?:644|755)\n"
)
_CONTEXT_LINES = 3


class GitError(RuntimeError):
    """A Git command could not complete."""


@dataclass(frozen=True)
class Change:
    """A file changed in the worktree, index, or a commit."""

    path: str
    code: str
    old_path: str | None = None


@dataclass(frozen=True)
class Status:
    """The current branch and changes reported by Git."""

    branch: str
    staged: tuple[Change, ...]
    unstaged: tuple[Change, ...]
    untracked: tuple[Change, ...]
    upstream: str | None = None
    ahead: int = 0
    behind: int = 0


@dataclass(frozen=True)
class Commit:
    """A commit with its parents and fully qualified Git decorations."""

    oid: str
    short_oid: str
    subject: str
    parents: tuple[str, ...]
    refs: tuple[str, ...]
    author: str = ""


@dataclass(frozen=True)
class DiffRow:
    """Aligned lines and their original Git file positions."""

    original: str | None
    current: str | None
    original_number: int | None
    current_number: int | None
    hunk_index: int | None


@dataclass(frozen=True)
class DiffHunk:
    """An independently selectable group of nearby edits."""

    can_stage: bool
    can_revert: bool
    patch: bytes = field(repr=False)


@dataclass(frozen=True)
class DiffComparison:
    """Side-by-side file lines and a snapshot used to validate hunk actions."""

    rows: tuple[DiffRow, ...]
    hunks: tuple[DiffHunk, ...]
    message: str = ""
    raw_patch: bytes = field(default=b"", repr=False)
    original_ends_with_newline: bool | None = None


def _git(
    root: str | Path,
    *args: str,
    allow_difference: bool = False,
    input_data: bytes | None = None,
    optional_locks: bool = True,
) -> bytes:
    lock_options = () if optional_locks else ("--no-optional-locks",)
    command = [
        "git",
        *lock_options,
        "--no-pager",
        "--literal-pathspecs",
        "-c",
        "core.quotePath=false",
        "-C",
        os.fspath(root),
        *args,
    ]
    # Inherited paths and GIT_DIFF_OPTS can override the requested repository
    # and patch context, even if both were specified on the command line.
    environment = os.environ.copy()
    for name in (
        "GIT_DIR",
        "GIT_COMMON_DIR",
        "GIT_WORK_TREE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_DIFF_OPTS",
    ):
        environment.pop(name, None)
    try:
        result = subprocess.run(
            command,
            env=environment,
            stdin=subprocess.DEVNULL if input_data is None else None,
            input=input_data,
            capture_output=True,
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as error:
        raise GitError(f"Could not run Git: {error}") from error
    except subprocess.TimeoutExpired as error:
        raise GitError(f"Git {args[0]} timed out after 60 seconds.") from error

    if result.returncode == 0:
        return result.stdout
    # diff --no-index returns 1 both for differences and for some errors.
    if allow_difference and result.returncode == 1 and not result.stderr:
        return result.stdout
    message = (result.stderr or result.stdout).decode("utf-8", errors="replace")
    raise GitError(message.strip() or f"Git {args[0]} exited with {result.returncode}.")


def find_repository(directory: str | Path) -> Path:
    """Find the root of the working tree containing a directory."""
    output = _git(directory, "rev-parse", "--show-toplevel")
    return Path(os.fsdecode(output.removesuffix(b"\n")))


def read_status(root: Path, *, optional_locks: bool = True) -> Status:
    """Read staged, unstaged, and untracked files from Git."""
    output = _git(
        root,
        "status",
        "--porcelain=v2",
        "--branch",
        "--ahead-behind",
        "--untracked-files=all",
        "--find-renames",
        "-z",
        optional_locks=optional_locks,
    )
    branch = ""
    upstream = None
    ahead = behind = 0
    staged = []
    unstaged = []
    untracked = []
    modified_paths = set()
    records = iter(output.split(b"\0"))
    for record in records:
        if record.startswith(b"# branch.head "):
            branch = os.fsdecode(record.removeprefix(b"# branch.head "))
        elif record.startswith(b"# branch.upstream "):
            upstream = os.fsdecode(record.removeprefix(b"# branch.upstream "))
        elif record.startswith(b"# branch.ab "):
            ahead_delta, behind_delta = record.removeprefix(b"# branch.ab ").split()
            ahead = int(ahead_delta[1:])
            behind = int(behind_delta[1:])
        elif record.startswith(b"? "):
            untracked.append(Change(os.fsdecode(record[2:]), "?"))
        elif record.startswith(b"u "):
            _, codes, *_, path = record.split(b" ", 10)
            unstaged.append(Change(os.fsdecode(path), codes.decode("ascii")))
        elif record.startswith((b"1 ", b"2 ")):
            has_old_path = record.startswith(b"2 ")
            _, codes, submodule, *_, path = record.split(b" ", 9 if has_old_path else 8)
            original = os.fsdecode(next(records)) if has_old_path else None
            filename = os.fsdecode(path)
            if submodule == b"N..." and codes[1:] == b"M":
                modified_paths.add(filename)
            for code, changes in zip(codes.decode("ascii"), (staged, unstaged)):
                if code != ".":
                    old_path = original if code in ("R", "C") else None
                    changes.append(Change(filename, code, old_path))

    if modified_paths:
        # A line-ending conversion can leave a stale size in the index stat
        # cache. Check the contents without writing the refreshed index.
        differences = _git(
            root,
            "-c",
            "diff.autoRefreshIndex=true",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--ignore-submodules=all",
            "--name-only",
            "-z",
            "--",
            optional_locks=False,
        )
        changed_paths = set(os.fsdecode(differences).split("\0"))
        unstaged = [
            change
            for change in unstaged
            if change.path not in modified_paths or change.path in changed_paths
        ]

    if branch == "(detached)":
        branch = "Detached HEAD"
    return Status(
        branch,
        tuple(staged),
        tuple(unstaged),
        tuple(untracked),
        upstream,
        ahead,
        behind,
    )


def _change_paths(
    change: Change, *, include_copy_source: bool = False
) -> tuple[str, ...]:
    if change.old_path is not None and (change.code == "R" or include_copy_source):
        return change.old_path, change.path
    return (change.path,)


def _worktree_patch(root: Path, group: ChangeGroup, change: Change) -> bytes:
    if group == "untracked":
        # Git treats an operand consisting of a single dash as stdin.
        path = "./-" if change.path == "-" else change.path
        paths = ("/dev/null", path)
        options = ("--no-index",)
    else:
        # With no HEAD, --cached compares the index to the empty tree.
        paths = _change_paths(change, include_copy_source=True)
        options = ("--cached",) if group == "staged" else ()
    return _git(
        root,
        "diff",
        *_COMPARISON_OPTIONS,
        *options,
        "--",
        *paths,
        allow_difference=group == "untracked",
    )


def stage(root: Path, change: Change) -> None:
    """Stage a selected file, including both paths of a rename."""
    # A deleted tracked file may now be a directory with untracked files.
    option = "-u" if change.code == "D" else "-A"
    _git(root, "add", option, "--", *_change_paths(change))


def stage_all(root: Path) -> None:
    """Stage every changed and untracked file in the working tree."""
    _git(root, "add", "-A", "--")


def unstage(root: Path, change: Change) -> None:
    """Reset the selected index entry without changing the working tree."""
    _git(root, "reset", "-q", "--", *_change_paths(change))


def _check_revert_path(root: Path, path: str) -> None:
    # Restoring a file can replace a directory or a symlink above it.
    relative_path = Path(path)
    parent = root
    for part in relative_path.parts[:-1]:
        parent = parent / part
        if parent.exists(follow_symlinks=False) and not parent.is_dir(
            follow_symlinks=False
        ):
            raise GitError(f"Another path blocks access to {path}.")
    if (root / relative_path).is_dir(follow_symlinks=False):
        raise GitError(f"A directory takes the place of {path}.")


def revert(root: Path, group: ChangeGroup, change: Change) -> None:
    """Discard one working-tree change while preserving staged changes."""
    if group == "staged" or (group == "unstaged" and len(change.code) != 1):
        raise GitError("Revert is unavailable for the selected change.")

    status = read_status(root)
    current = status.untracked if group == "untracked" else status.unstaged
    if change not in current:
        raise GitError(
            "The selected change is no longer available. Review the refreshed changes."
        )

    paths = _change_paths(change)
    for path in paths:
        _check_revert_path(root, path)

    if group == "untracked":
        _git(root, "clean", "-f", "--", change.path)
    else:
        source = ()
        if change.code in ("A", "R"):
            # Worktree additions and rename destinations have intent-to-add
            # entries. The staged tree omits those empty placeholders.
            tree = _git(root, "write-tree").decode("ascii").strip()
            source = ("--source", tree, "--staged")
        _git(
            root,
            "restore",
            *source,
            "--worktree",
            "--no-recurse-submodules",
            "--",
            *paths,
        )


def commit(root: Path, message: str) -> None:
    """Commit the current index with the supplied message."""
    _git(root, "commit", "-m", message)


def read_history(root: Path, limit: int = 150) -> tuple[Commit, ...]:
    """Read recent commits in topological order with reference names."""
    output = _git(
        root,
        "log",
        "--all",
        "--topo-order",
        f"--max-count={limit}",
        "--decorate=full",
        "--no-color",
        "--no-notes",
        "--no-show-signature",
        "-z",
        "--format=%H%x00%h%x00%P%x00%D%x00%s%x00%an",
    )
    if not output:
        return ()

    commits = []
    fields = output.removesuffix(b"\0").decode("utf-8", errors="replace").split("\0")
    for oid, short_oid, parents, refs, subject, author in batched(
        fields, 6, strict=True
    ):
        commits.append(
            Commit(
                oid,
                short_oid,
                subject,
                tuple(parents.split()),
                tuple(refs.split(", ")) if refs else (),
                author,
            )
        )
    return tuple(commits)


def _commit_trees(commit: Commit) -> tuple[str, ...]:
    # A single commit uses diff-tree --root and compares against the empty tree.
    return (*commit.parents[:1], commit.oid)


def commit_files(root: Path, commit: Commit) -> tuple[Change, ...]:
    """List files changed by a commit relative to its first parent."""
    output = _git(
        root,
        *_TREE_DIFF,
        "--find-renames",
        "--name-status",
        "-z",
        *_commit_trees(commit),
        "--",
    )
    if not output:
        return ()

    changes = []
    fields = iter(output.removesuffix(b"\0").split(b"\0"))
    for status in fields:
        code = status[:1].decode("ascii")
        path = os.fsdecode(next(fields))
        if code in ("R", "C"):
            changes.append(Change(os.fsdecode(next(fields)), code, path))
        else:
            changes.append(Change(path, code))
    return tuple(changes)


def _hunk_offsets(header: re.Match[bytes]) -> tuple[int, int, int, int]:
    old, old_count, new, new_count = header.groups()
    left_count = int(old_count or b"1")
    right_count = int(new_count or b"1")
    # In a zero-length range Git gives the offset before the insertion.
    return (
        int(old) - bool(left_count),
        left_count,
        int(new) - bool(right_count),
        right_count,
    )


def draft_hunks(original: str, current: str) -> DraftHunks:
    """Compare a draft with its original and return the changed line ranges.

    Args:
        original: Original text with LF line endings.
        current: Unsaved text with LF line endings.

    Returns:
        The original offset and count followed by the current offset and count
        for each changed range. Offsets start at zero.
    """
    if original == current:
        return ()
    try:
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "original").write_bytes(original.encode("utf-8"))
            patch = _git(
                directory,
                "diff",
                "--no-index",
                *_PATCH_OPTIONS,
                "--text",
                "--unified=0",
                "--inter-hunk-context=0",
                "--",
                "original",
                "-",
                allow_difference=True,
                input_data=current.encode("utf-8"),
            )
    except OSError as error:
        raise GitError(f"Could not prepare the draft comparison: {error}") from error
    return tuple(_hunk_offsets(header) for header in _HUNK_HEADER.finditer(patch))


def _hunk_header(
    left_offset: int, left_count: int, right_offset: int, right_count: int
) -> bytes:
    left_start = left_offset + bool(left_count)
    right_start = right_offset + bool(right_count)
    return f"@@ -{left_start},{left_count} +{right_start},{right_count} @@\n".encode(
        "ascii"
    )


def _change_ranges(lines: list[bytes]) -> list[tuple[int, int]]:
    """Return the edit spans that a three-context-line Git diff would group."""
    ranges = []
    for position, line in enumerate(lines):
        if line[:1] in (b"+", b"-"):
            if ranges and position - ranges[-1][1] <= 2 * _CONTEXT_LINES:
                ranges[-1] = (ranges[-1][0], position + 1)
            else:
                ranges.append((position, position + 1))
    return ranges


def _comparison_rows(
    patch: bytes, group: ChangeGroup | None = None, change: Change | None = None
) -> DiffComparison:
    lines = patch.removesuffix(b"\n").split(b"\n")
    headers = [
        (index, header)
        for index, line in enumerate(lines)
        if (header := _HUNK_HEADER.match(line))
    ]
    file_sections = sum(line.startswith(b"diff --git ") for line in lines)
    if not headers or file_sections != 1:
        message = (
            patch.decode("utf-8", errors="replace").strip() or "No changes to display."
        )
        return DiffComparison((), (), message, patch)

    metadata = lines[: headers[0][0]]
    can_stage = False
    can_revert = False
    if group == "unstaged" and change is not None and change.old_path is None:
        ordinary = change.code == "M" and any(
            _EDITABLE_INDEX_MODE.fullmatch(line) for line in metadata
        )
        deleted = change.code == "D" and any(
            line in (b"deleted file mode 100644", b"deleted file mode 100755")
            for line in metadata
        )
        can_stage = can_revert = ordinary or deleted
    elif group == "untracked":
        can_stage = any(
            line in (b"new file mode 100644", b"new file mode 100755")
            for line in metadata
        )

    patch_header = b"\n".join(metadata) + b"\n"
    rows = []
    hunks = []
    original_has_lines = False
    original_has_final_newline = True
    for section, (first, header) in enumerate(headers):
        last = headers[section + 1][0] if section + 1 < len(headers) else len(lines)
        left, _, right, _ = _hunk_offsets(header)
        records = []
        offsets = [(left, right)]
        for line in lines[first + 1 : last]:
            if line.startswith(b"\\"):
                # The marker's text is localized. Retain it for git apply.
                if not records[-1].startswith(b"+"):
                    original_has_final_newline = False
                records[-1] += line + b"\n"
                continue
            record = (line or b" ") + b"\n"
            records.append(record)
            left += not record.startswith(b"+")
            right += not record.startswith(b"-")
            offsets.append((left, right))
        original_has_lines = original_has_lines or left > 0

        hunk_starts = {}
        for start, end in _change_ranges(records):
            hunk_starts[start] = len(hunks)
            hunk_patch = b""
            if can_stage or can_revert:
                context_start = max(0, start - _CONTEXT_LINES)
                context_end = min(len(records), end + _CONTEXT_LINES)
                left, right = offsets[context_start]
                left_end, right_end = offsets[context_end]
                hunk_header = _hunk_header(
                    left, left_end - left, right, right_end - right
                )
                hunk_patch = (
                    patch_header
                    + hunk_header
                    + b"".join(records[context_start:context_end])
                )
            hunks.append(DiffHunk(can_stage, can_revert, hunk_patch))

        hunk_index = None
        for context, positions in groupby(
            range(len(records)), key=lambda index: records[index].startswith(b" ")
        ):
            originals = []
            currents = []
            for position in positions:
                record = records[position]
                text = record[1:].partition(b"\n")[0].decode("utf-8", errors="replace")
                left, right = offsets[position]
                if context:
                    rows.append(DiffRow(text, text, left + 1, right + 1, None))
                    continue
                hunk_index = hunk_starts.get(position, hunk_index)
                if record.startswith(b"-"):
                    originals.append((text, left + 1))
                else:
                    currents.append((text, right + 1))
            for original, current in zip_longest(
                originals, currents, fillvalue=(None, None)
            ):
                rows.append(
                    DiffRow(
                        original[0], current[0], original[1], current[1], hunk_index
                    )
                )

    return DiffComparison(
        tuple(rows),
        tuple(hunks),
        raw_patch=patch,
        original_ends_with_newline=original_has_lines and original_has_final_newline,
    )


def _read_blob_text(
    root: Path, path: str, revision: str | None = None, *, index_stage: int = 0
) -> str | None:
    object_name = f":{index_stage}:{path}" if revision is None else f"{revision}:{path}"
    contents = _git(root, "cat-file", "blob", "--", object_name)
    # Git's default binary check looks for a NUL in the first 8000 bytes.
    if b"\0" in contents[:8000]:
        return None
    return contents.decode("utf-8", errors="replace")


def read_blob_lines(
    root: Path, path: str, revision: str | None = None, *, index_stage: int = 0
) -> tuple[str, ...] | None:
    """Read a Git blob as numbered-view lines, using the index by default."""
    text = _read_blob_text(root, path, revision, index_stage=index_stage)
    return tuple(text.removesuffix("\n").split("\n")) if text is not None else None


def _unchanged_comparison(
    root: Path,
    path: str,
    *,
    revision: str | None = None,
    index_stage: int = 0,
    patch: bytes = b"",
) -> DiffComparison:
    text = _read_blob_text(root, path, revision, index_stage=index_stage)
    if text is None:
        return DiffComparison(
            (), (), "This binary file cannot be displayed as text.", patch
        )
    rows = tuple(
        DiffRow(line, line, number, number, None)
        for number, line in enumerate(text.removesuffix("\n").split("\n"), start=1)
    )
    return DiffComparison(
        rows, (), raw_patch=patch, original_ends_with_newline=text.endswith("\n")
    )


def _conflict_comparison(root: Path, change: Change) -> DiffComparison:
    stage = _CONFLICT_STAGES[change.code]
    option, basis = {
        1: ("--base", "the common ancestor"),
        2: ("--ours", "our version"),
        3: ("--theirs", "their version"),
    }[stage]
    # Select one index stage for a two-sided patch and omit the unmerged record.
    patch = _git(
        root, "diff", *_COMPARISON_OPTIONS, option, "--diff-filter=u", "--", change.path
    )
    comparison = (
        _comparison_rows(patch)
        if patch
        else _unchanged_comparison(root, change.path, index_stage=stage)
    )
    message = (
        f"Merge conflict ({change.code}). Comparing {basis} with the working tree."
    )
    if not comparison.rows:
        message += " No text diff is available for this file."
    return replace(comparison, message=message)


def worktree_comparison(
    root: Path, group: ChangeGroup, change: Change, *, include_unchanged: bool = False
) -> DiffComparison:
    """Read aligned file lines and available hunk actions."""
    if group == "unstaged" and change.code in CONFLICT_CODES:
        return _conflict_comparison(root, change)
    patch = _worktree_patch(root, group, change)
    if change.old_path is not None and b"\nsimilarity index 100%\n" in patch:
        path = change.old_path if group == "unstaged" else change.path
        return _unchanged_comparison(root, path, patch=patch)
    if group == "unstaged" and change.code == "M" and _MODE_ONLY_PATCH.fullmatch(patch):
        comparison = _unchanged_comparison(root, change.path, patch=patch)
        return replace(
            comparison, message=patch.decode("utf-8", errors="replace").strip()
        )
    if (
        include_unchanged
        and not patch
        and (group == "unstaged" or (group == "staged" and change.code == "M"))
    ):
        return _unchanged_comparison(root, change.path)
    return _comparison_rows(patch, group, change)


def commit_comparison(root: Path, commit: Commit, change: Change) -> DiffComparison:
    """Read aligned file lines for a commit relative to its first parent."""
    patch = _git(
        root,
        *_TREE_DIFF,
        *_COMPARISON_OPTIONS,
        *_commit_trees(commit),
        "--",
        *_change_paths(change, include_copy_source=True),
    )
    if change.old_path is not None and b"\nsimilarity index 100%\n" in patch:
        return _unchanged_comparison(
            root, change.path, revision=commit.oid, patch=patch
        )
    return _comparison_rows(patch)


def apply_worktree_hunk(
    root: Path,
    group: ChangeGroup,
    change: Change,
    comparison: DiffComparison,
    hunk_index: int,
    action: DiffAction,
) -> None:
    """Stage or reverse a hunk if the file still matches the displayed diff."""
    if not 0 <= hunk_index < len(comparison.hunks):
        raise GitError("The selected change is no longer available.")
    hunk = comparison.hunks[hunk_index]
    if (action == "stage" and not hunk.can_stage) or (
        action == "revert" and not hunk.can_revert
    ):
        raise GitError("This action is unavailable for the selected change.")
    if _worktree_patch(root, group, change) != comparison.raw_patch:
        raise GitError(
            "The file changed since its diff was loaded. Review the updated diff."
        )
    if group == "untracked":
        # The single hunk is the entire new file. This also handles ./- paths.
        stage(root, change)
        return

    # A stand-alone change omits earlier edits. Align both sides with the
    # source line offset to prevent applying at a later identical block.
    header = _HUNK_HEADER.search(hunk.patch)
    if header is None:
        raise GitError("The selected change is no longer available.")
    left, left_count, right, right_count = _hunk_offsets(header)
    source = left if action == "stage" else right
    patch = (
        hunk.patch[: header.start()]
        + _hunk_header(source, left_count, source, right_count).removesuffix(b"\n")
        + hunk.patch[header.end() :]
    )
    option = "--cached" if action == "stage" else "--reverse"
    _git(
        root,
        "-c",
        "apply.ignoreWhitespace=no",
        "apply",
        option,
        "--whitespace=nowarn",
        "-",
        input_data=patch,
    )
