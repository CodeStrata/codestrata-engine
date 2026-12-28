"""Find out what a change is: what is staged, a range of commits, a pull request or a diff file.

Git only reads, and nothing is downloaded. The two versions of the changed files come from the
objects of Git and not from the disk, so what is checked is what will be committed.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import batched
from pathlib import Path
from typing import NamedTuple

from pydantic import TypeAdapter, ValidationError

from codestrata.config import CONFIG_NAME
from codestrata.contracts import RepoPath
from codestrata.db import INDEX_DIRECTORY
from codestrata.diff.parser import MAX_BYTES, Diff, DiffError, parse_diff
from codestrata.ingest.git import (
    CHUNK,
    DIFF_OPTIONS,
    GitError,
    git_items,
    git_text,
    run_git,
)
from codestrata.ingest.traverse import detect_language, detect_role
from codestrata.rules.exceptions import FILE_NAME
from codestrata.workspace import below

# Where a pull request can be after a fetch. `N` is its number.
_PULL_REFS = (
    "refs/pull/N/head",
    "refs/remotes/origin/pull/N/head",
    "refs/remotes/origin/pr/N",
    "refs/remotes/pull/N/head",
    "refs/heads/pr/N",
)
_DEFAULT_BRANCHES = ("origin/HEAD", "origin/main", "origin/master", "main", "master")
_PULL_REQUEST = re.compile(r"#?([0-9]{1,6})|https?://[^\s?#]+/pull/([0-9]{1,9})(?:[/?#].*)?")
_FILE_MODES = frozenset({"100644", "100755"})
_NO_FILE = "000000"
_REPO_PATH = TypeAdapter[str](RepoPath)
_MAX_POLICY = 4 * 1024 * 1024
# Of both sides together.
_MAX_TOTAL = 2 * 1024 * 1024 * 1024


class ChangeError(ValueError):
    """The change cannot be found. The message says what to do."""


class Version(NamedTuple):
    """The content of one changed file before and after the change."""

    path: str
    old_path: str
    old_blob: str | None
    new_blob: str | None


@dataclass(frozen=True)
class ChangeSet:
    name: str
    diff: Diff
    # Commits. The target is None for what is staged. Both are None for a diff file.
    base: str | None = None
    target: str | None = None
    versions: tuple[Version, ...] = ()
    # False for a diff file, which does not have the whole files.
    has_versions: bool = True
    messages: tuple[str, ...] = ()  # of the commits, newest first
    # How many changed files have a name that CodeStrata does not accept.
    refused: int = 0
    # Links and submodules of after the change. Nothing reads what is behind them.
    links: tuple[str, ...] = ()


@dataclass
class Sides:
    """The changed files on the disk, before and after the change."""

    before: Path
    after: Path
    # Files that could not be written, for example because they are too large.
    unread: set[str] = field(default_factory=set)


def read_staged(root: Path) -> ChangeSet:
    """What `git commit` would commit now."""

    try:
        base = _commit(root, "HEAD")
        # In a repository without a commit, Git compares with nothing.
        against = ["--cached", *([base] if base else [])]
        versions, links, refused = _raw(root, against)
        patch = _patch(root, against, versions)
        return ChangeSet(
            "staged changes", patch, base, None, versions, refused=refused, links=links
        )
    except GitError as error:
        raise ChangeError(f"the staged changes cannot be read: {error}") from None


def read_commits(root: Path, text: str, base: str | None = None) -> ChangeSet:
    """A range such as `main..HEAD` or `main...HEAD`, a branch, or a pull request.

    A branch, a pull request and a range with three dots are compared with the commit where they
    left the base.
    """

    left, dots, right = text.partition("..")
    is_exact = bool(dots) and not right.startswith(".")
    if match := _PULL_REQUEST.fullmatch(text):
        number = match[1] or match[2]
        target = _pull_request(root, number)
        left, name = base or _default_branch(root), f"pull request {number}"
    elif dots:
        target = _known_commit(root, right.removeprefix(".") or "HEAD")
        left, name = left or "HEAD", text
    else:
        target, left, name = _known_commit(root, text), base or _default_branch(root), text
    start = _known_commit(root, left)
    try:
        if not is_exact:
            start = git_text(root, "merge-base", start, target)
        between = [start, target]
        versions, links, refused = _raw(root, between)
        patch = _patch(root, between, versions)
        messages = git_items(
            root, ["log", "-z", "--format=%B", "--max-count=100", f"{start}..{target}"]
        )
        texts = tuple(message.decode("utf-8", "replace").strip() for message in messages)
    except GitError as error:
        raise ChangeError(
            f"{name} cannot be compared with {left}: {error}. A shallow clone may not have the "
            "commit where they parted: git fetch --unshallow"
        ) from None
    return ChangeSet(
        name, patch, start, target, versions, messages=texts, refused=refused, links=links
    )


def read_diff(content: bytes, name: str) -> ChangeSet:
    diff = parse_diff(content)
    return ChangeSet(name, diff, has_versions=False, refused=diff.refused)


def write_policy(root: Path, change: ChangeSet, folder: Path) -> Path:
    """Write the configuration and exceptions of before, so that no change can excuse itself."""

    policy = folder / "policy"
    policy.mkdir()
    try:
        names = _files_before(root, change, CONFIG_NAME, FILE_NAME)
        for name, content in names.items():
            (policy / name).parent.mkdir(exist_ok=True)
            (policy / name).write_bytes(content)
    except GitError as error:
        raise ChangeError(f"the configuration of the base cannot be read: {error}") from None
    return policy


def config_before(root: Path, change: ChangeSet, config: Path, folder: Path) -> Path:
    """The configuration that the user named, as a file to read.

    A change can also edit a file with another name, or one above `root`. So of every file in the
    working tree, the version of before counts, and a file without such a version is refused.
    """

    try:
        top = Path(git_text(root, "rev-parse", "--show-toplevel"))
    except GitError:
        # A diff file can be checked without Git, but a file of the repository is still refused.
        above = (parent for parent in root.parents if os.path.lexists(parent / ".git"))
        top = next(above, root)
    place = below(top, config)
    if place is None:
        return config
    name = place.as_posix()
    try:
        content = _files_before(top, change, name).get(name)
    except GitError as error:
        raise ChangeError(f"{config} of the base cannot be read: {error}") from None
    if content is None:
        raise ChangeError(
            f"{config} is in the repository, but not in the code from before this change. Name a "
            "file outside the repository"
        )
    copy = folder / "config.toml"
    copy.write_bytes(content)
    return copy


def write_sides(root: Path, change: ChangeSet, folder: Path, max_bytes: int) -> Sides:
    """Write both versions of the changed files, and nothing else of the repository.

    A renamed file has its new path on both sides, so that its findings can be compared. But a file
    that became something else, such as a test that became product code, is a new file.
    """

    sides = Sides(folder / "before", folder / "after")
    for side in (sides.before, sides.after):
        side.mkdir()
    wanted: dict[str, list[tuple[Path, str]]] = {}
    for path, old_path, old_blob, new_blob in change.versions:
        if f"{INDEX_DIRECTORY}/" in (
            path[: len(INDEX_DIRECTORY) + 1],
            old_path[: len(INDEX_DIRECTORY) + 1],
        ):
            continue  # Each side gets an index of its own.
        is_same = detect_role(path) is detect_role(old_path)
        is_same &= detect_language(path) == detect_language(old_path)
        for side, name, blob in (
            (sides.before, path if is_same else old_path, old_blob),
            (sides.after, path, new_blob),
        ):
            if blob:
                wanted.setdefault(blob, []).append((side, name))
    try:
        _write(sides, wanted, read_blobs(root, wanted, max_bytes))
    except GitError as error:
        raise ChangeError(f"the changed files cannot be read: {error}") from None
    return sides


def _write(
    sides: Sides,
    wanted: Mapping[str, Sequence[tuple[Path, str]]],
    contents: Iterable[tuple[str, bytes | None]],
) -> None:
    left = _MAX_TOTAL
    for blob, content in contents:
        for side, name in wanted[blob]:
            try:
                # A small pull request can have one large file under a thousand names.
                left -= len(content or b"")
                if content is None or left < 0:
                    raise ValueError("too large")
                (side / name).parent.mkdir(parents=True, exist_ok=True)
                # On a Mac, two names can be the same file.
                with open(side / name, "xb") as file:
                    file.write(content)
            except (OSError, ValueError):
                sides.unread.add(name)


def _files_before(root: Path, change: ChangeSet, *names: str) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    if not change.base:
        return found
    for item in git_items(root, ["ls-tree", "-z", change.base, "--", *names]):
        attributes, _, raw = item.partition(b"\t")
        mode, _, blob = attributes.decode().split(" ")
        name = os.fsdecode(raw)
        if mode not in _FILE_MODES:
            raise ChangeError(f"{name} of the base is a link or no file")
        for _, content in read_blobs(root, [blob], _MAX_POLICY):
            if content is None:
                raise ChangeError(f"{name} of the base cannot be read")
            found[name] = content
    return found


def read_blobs(
    root: Path, blobs: Iterable[str], max_bytes: int
) -> Iterator[tuple[str, bytes | None]]:
    """The content of each blob, or None if it is too large or not in this clone."""

    names = list(blobs)
    if not names:
        return
    with tempfile.TemporaryFile() as wanted:
        wanted.write("".join(f"{name}\n" for name in names).encode())
        wanted.seek(0)
        with run_git(root, ["cat-file", "--batch"], wanted) as output:
            for name in names:
                header = output.readline(CHUNK).decode("ascii", "replace").split()
                if len(header) != 3:
                    yield name, None
                    continue
                size = int(header[2])
                if size <= max_bytes:
                    yield name, output.read(size)
                else:
                    left = size
                    while left and (part := output.read(min(left, CHUNK))):
                        left -= len(part)
                    yield name, None
                output.read(1)


def _patch(root: Path, between: Sequence[str], versions: Sequence[Version]) -> Diff:
    diff = _diff(root, between)
    hidden = {file.path for file in diff.files if file.is_binary}
    texts = _texts(root, [version for version in versions if version.path in hidden])
    if not texts:
        return diff
    shown = {}
    # Both names of a file stay together, or Git would not see that it was renamed.
    for part in batched(texts, 250):
        names = sorted({f":(literal){name}" for v in part for name in (v.path, v.old_path)})
        for file in _diff(root, [*between, "--text"], names).files:
            # A file that becomes a link is there twice: once deleted and once added.
            shown[file.path, file.change] = file
    files = (shown.get((file.path, file.change), file) for file in diff.files)
    return replace(diff, files=tuple(files))


def _texts(root: Path, versions: Sequence[Version]) -> list[Version]:
    """Files that Git was told not to show: `.gitattributes` can call every file binary."""

    binary = {
        blob
        for blob, content in read_blobs(
            root,
            {blob for v in versions for blob in (v.old_blob, v.new_blob) if blob},
            MAX_BYTES,
        )
        # As Git decides it for a file without attributes.
        if content is None or b"\0" in content[:8_000]
    }
    return [
        version for version in versions if binary.isdisjoint((version.old_blob, version.new_blob))
    ]


def _diff(root: Path, between: Sequence[str], paths: Sequence[str] = ()) -> Diff:
    options = ["--relative", "--patch", "--unified=3", "--src-prefix=a/", "--dst-prefix=b/"]
    more = ["--submodule=short", "--inter-hunk-context=0"]
    with run_git(root, ["diff", *options, *more, *DIFF_OPTIONS, *between, "--", *paths]) as output:
        content = output.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise ChangeError(f"the change has more than {MAX_BYTES // 1024 // 1024} MiB")
    try:
        return parse_diff(content)
    except DiffError as error:
        raise ChangeError(f"Git wrote a diff that cannot be read: {error}") from None


def _raw(root: Path, between: Sequence[str]) -> tuple[tuple[Version, ...], tuple[str, ...], int]:
    """The changed files, the links, and how many have a name that is refused."""

    options = ["--relative", "--raw", "--no-abbrev", "-z", *DIFF_OPTIONS]
    items = git_items(root, ["diff", *options, *between, "--"])
    found = []
    links = []
    refused = 0
    for item in items:
        old_mode, new_mode, old_blob, new_blob, status = item.decode("ascii")[1:].split(" ")
        old_path = path = os.fsdecode(next(items, b""))
        if status[0] in "RC":
            path = os.fsdecode(next(items, b""))
        if status == "U":
            raise ChangeError(f"{path} has a conflict: resolve it first")
        try:
            _REPO_PATH.validate_python(path)
            _REPO_PATH.validate_python(old_path)
        except ValidationError:
            refused += 1
            continue
        old = old_blob if old_mode in _FILE_MODES else None
        new = new_blob if new_mode in _FILE_MODES else None
        if old or new:
            found.append(Version(path, old_path, old, new))
        if not new and new_mode != _NO_FILE:
            links.append(path)
    return tuple(found), tuple(links), refused


def _commit(root: Path, name: str) -> str | None:
    """The full id of a commit, or None if there is none with this name."""

    if name.startswith("-") or not name.isprintable():
        return None
    try:
        return git_text(root, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}") or None
    except GitError:
        return None


def _known_commit(root: Path, name: str) -> str:
    if commit := _commit(root, name):
        return commit
    raise ChangeError(f"there is no commit {name} in this clone")


def _pull_request(root: Path, number: str) -> str:
    for ref in _PULL_REFS:
        if commit := _commit(root, ref.replace("N", number)):
            return commit
    raise ChangeError(
        f"pull request {number} is not in this clone, and CodeStrata downloads nothing. "
        f"Fetch it first: git fetch origin pull/{number}/head:refs/pull/{number}/head"
    )


def _default_branch(root: Path) -> str:
    for name in _DEFAULT_BRANCHES:
        if _commit(root, name):
            return name
    raise ChangeError("this clone has no main branch to compare with: name it with --base")
