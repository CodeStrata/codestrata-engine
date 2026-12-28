"""Read churn, ownership and co-change of 12 months from the local Git history.

The window ends at the commit of HEAD and not today, so the same commit gives the same numbers,
unless `.mailmap` has edits. An unknown number is None, never zero.

A commit with a much too early date hides the commits before it, because Git stops there.

Ported from v0.3.1 (`application/incremental/history_index.py`) and reduced.
"""

from __future__ import annotations

import hashlib
import os
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from codestrata.contracts import CONTROL, mask_secrets
from codestrata.db import FileHistory, Index
from codestrata.ingest.git import CHUNK, DIFF_OPTIONS, GitError, git_items, git_text, run_git
from codestrata.ingest.traverse import PARSED_SUFFIXES, read_file

WINDOW_DAYS = 365
MAX_COMMITS = 20_000
# Changed files in all commits, and the work to follow their names over branches.
_MAX_EDITS = 2_000_000
_MAX_WORK = 50_000_000
# Names of all branches that are open at one time.
_MAX_NAMES = 5_000_000
# Files that change together less often than this are a coincidence.
MIN_SHARED_COMMITS = 3
# A commit with more files is a mass edit, which says nothing about how files depend on each other.
MAX_COUPLED_FILES = 50
_MAX_NAME = 200
_MAX_FILE_BYTES = 64 * 1024 * 1024

# Words that mark a commit as the correction of a defect. They are a hint and not a proof.
_FIX_SUBJECT = re.compile(
    r"\b(?:bug|bug-?fix(?:es)?|hot-?fix(?:es)?|fix(?:e[sd]|ing)?|resolve[sd]?|revert(?:s|ed)?)\b"
    r"|\bcve-[0-9]{4}-[0-9]+",
    re.IGNORECASE,
)
_FIX_BODY = re.compile(
    r"^(?:fix(?:e[sd])?|resolve[sd]?):?\s+(?:[\w./-]*#[0-9]+|https?://)|^this reverts commit "
    r"|\bcve-[0-9]{4}-[0-9]+",
    re.IGNORECASE | re.MULTILINE,
)
_COMMIT = re.compile(rb"\n?([0-9a-f]{40}|[0-9a-f]{64})")
_NUMSTAT = re.compile(rb"\n?([0-9]+|-)\t([0-9]+|-)\t(.*)", re.DOTALL)
_HUNK = re.compile(rb"@@ -([0-9]+)(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@")


class Coverage(StrEnum):
    COMPLETE = "complete"
    # A shallow clone or a very long history: the real numbers are higher.
    PARTIAL = "partial"
    MISSING = "missing"


@dataclass(frozen=True)
class HistoryResult:
    head: str | None
    coverage: Coverage
    commits: int = 0
    # False when the changes inside files could not be read.
    has_symbols: bool = False


@dataclass(frozen=True)
class _Commit:
    sha: str
    parents: tuple[str, ...]
    time: int
    name: str
    email: str
    is_fix: bool
    # Path, old path of a rename, changed lines (None for a binary file).
    edits: list[tuple[str, str | None, int | None]] = field(default_factory=list)


class _File:
    """What is known about one file, whatever its names were."""

    def __init__(self, path: str | None = None) -> None:
        self.path = path  # None when the last commit does not have the file.
        self.same: _File | None = None
        # Current paths that this file had before another file got them.
        self.replaced: set[str] = set()
        self.churn: int | None = 0
        self.commits = 0
        self.fixes = 0
        self.last = 0
        self.authors: Counter[str] = Counter()

    def add(self, churn: int | None, commits: int, fixes: int, last: int) -> None:
        self.churn = None if churn is None or self.churn is None else self.churn + churn
        self.commits += commits
        self.fixes += fixes
        self.last = max(self.last, last)

    def found(self) -> _File:
        file = self
        while file.same:
            file = file.same
        if file is not self:
            self.same = file
        return file

    def join(self, other: _File) -> None:
        """This unnamed file turned out to be `other`."""

        other.add(self.churn, self.commits, self.fixes, self.last)
        other.authors.update(self.authors)
        other.replaced |= self.replaced
        self.same = other

    def can_be(self, other: _File, path: str) -> bool:
        """Whether both are the one older file at `path`, and not two that had this name."""

        return self.path is None and not (other.path == path and path in self.replaced)


@dataclass
class _History:
    files: dict[str, _File]
    touched: list[list[_File]] = field(default_factory=list)  # one list for each commit
    names: dict[str, str] = field(default_factory=dict)  # the newest name for each address
    is_partial: bool = False


def history_coverage(index: Index) -> Coverage:
    """How much of the Git history was read, as `ingest_history` stored it."""

    stored = (index.get_meta("history") or "").split(" ")
    return Coverage(stored[1]) if len(stored) > 1 else Coverage.MISSING


def ingest_history(root: Path, index: Index) -> HistoryResult:
    """Store the history of each indexed file and symbol.

    A complete history is read again only after a change. A failure can have been temporary, and
    a shallow clone can get more commits.
    """

    try:
        head, time = _head(root)
        is_shallow = git_text(root, "rev-parse", "--is-shallow-repository") != "false"
    except GitError:
        index.replace_history(None, None, [], head="")
        return HistoryResult(None, Coverage.MISSING)
    known = (index.get_meta("history") or "").split(" ")
    if known[0] == head and known[1] == Coverage.COMPLETE and known[3] == "True":
        return HistoryResult(head, Coverage.COMPLETE, int(known[2]), True)
    oldest = max(0, time - WINDOW_DAYS * 86_400)
    window = [f"--max-age={oldest}", f"--max-count={MAX_COMMITS + 1}", head, "--"]
    try:
        blobs = _tree(root, index, head)
        history = _follow(_commits(root, window), blobs.keys(), is_shallow)
    except GitError:
        blobs = {}
        history = _History({})
    # Without files of the index in the commit, it is the history of something else.
    if not history.touched or not blobs:
        result = HistoryResult(head, Coverage.MISSING)
        index.replace_history(None, None, [], head=_describe(result))
        return result
    symbols: dict[str, int] | None
    try:
        # The lines of a modified file are not those of the commit.
        known_lines = blobs.keys() - differing(root, index, blobs)
        symbols = _symbol_churn(root, window, index, known_lines, is_shallow)
    except GitError:
        symbols = None
    result = HistoryResult(
        head,
        Coverage.PARTIAL if history.is_partial else Coverage.COMPLETE,
        len(history.touched),
        symbols is not None,
    )
    index.replace_history(
        {path: _summary(file, history.names) for path, file in history.files.items()},
        symbols,
        _cochange(history.touched),
        head=_describe(result),
    )
    return result


def modified_paths(root: Path, index: Index, head: str) -> frozenset[str]:
    """Indexed paths whose content is not proven to be the one in the commit `head`.

    Git's own check could start a filter program that the repository configures.
    """

    try:
        blobs = _tree(root, index, head)
    except GitError:
        blobs = {}
    return frozenset(differing(root, index, blobs))


def _tree(root: Path, index: Index, head: str) -> dict[str, str]:
    """The blob of each indexed path in a commit."""

    paths = {str(row[0]) for row in index.connection.execute("SELECT path FROM files")}
    blobs = {}
    for item in git_items(root, ["ls-tree", "-r", "-z", head]):
        attributes, _, name = item.partition(b"\t")
        if (path := os.fsdecode(name)) in paths:
            blobs[path] = attributes.split(b" ")[-1].decode()
    return blobs


def differing(root: Path, index: Index, blobs: Mapping[str, str]) -> set[str]:
    """Indexed paths whose content is not that of their blob, or that have none."""

    modified = set()
    for path, sha256 in index.connection.execute("SELECT path, sha256 FROM files").fetchall():
        content = read_file(root / path, _MAX_FILE_BYTES) if path in blobs else None
        if (
            content is None
            or hashlib.sha256(content).hexdigest() != sha256
            # Git can write other line endings to the disk than it stores.
            or blobs[path] not in {_blob(content, blobs[path]), _blob(_unix(content), blobs[path])}
        ):
            modified.add(path)
    return modified


def _unix(content: bytes) -> bytes:
    return content.replace(b"\r\n", b"\n")


def _blob(content: bytes, like: str) -> str:
    """The id that Git gives this content, with the hash function that `like` has."""

    data = b"blob %d\0" % len(content) + content
    if len(like) == 64:
        return hashlib.sha256(data).hexdigest()
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def _describe(result: HistoryResult) -> str:
    return f"{result.head} {result.coverage} {result.commits} {result.has_symbols}"


def _head(root: Path) -> tuple[str, int]:
    sha, _, time = git_text(root, "log", "-1", "--format=%H %ct", "HEAD", "--").partition(" ")
    if not _COMMIT.fullmatch(sha.encode()):
        raise GitError("no commit")
    return sha, _seconds(time)


def _seconds(text: str) -> int:
    """A time, or 0 if it is none. A commit can hold any number."""

    return int(text) if text.isdecimal() and len(text) < 12 else 0


def _follow(commits: Iterable[_Commit], paths: Iterable[str], is_shallow: bool) -> _History:
    """What happened to each file under all its names. Children must come before parents.

    Each branch has its own names. They come together again where the branches started.
    """

    history = _History({path: _File(path) for path in paths})
    # The files that the paths of a commit stand for. None: the next use is another file.
    names_at: dict[str, dict[str, _File | None]] = {}
    count = edits = work = held = 0
    for commit in commits:
        count += 1
        edits += len(commit.edits)
        if (
            count > MAX_COMMITS
            or edits > _MAX_EDITS
            or max(work - _MAX_WORK, held - _MAX_NAMES) > 0
        ):
            history.is_partial = True
            break
        names = names_at.pop(commit.sha, {})
        held -= len(names)
        if is_shallow and not commit.parents:
            # The oldest commits of a shallow clone seem to add every file.
            history.is_partial = True
            continue
        if len(commit.parents) < 2:
            history.touched.append(_count(commit, names, history))
        # The first parent comes last, because its join can change `names` itself.
        for position, parent in reversed(list(enumerate(commit.parents))):
            if held > _MAX_NAMES:
                break
            mine = dict(names) if position else names
            other = names_at.get(parent)
            held -= len(other or ())
            work += len(mine) if position or other else 0
            names_at[parent] = known = mine if other is None else _join(mine, other)
            held += len(known)
    return history


def _count(commit: _Commit, names: dict[str, _File | None], history: _History) -> list[_File]:
    touched = []
    renames = {}
    for path, old, lines in commit.edits:
        file = names.get(path)
        if file is None:
            # A path with None belonged to another file before.
            is_other = path in names
            file = names[path] = (not is_other and history.files.get(path)) or _File()
            if is_other:
                file.replaced.add(path)
        file = file.found()
        touched.append(file)
        file.add(lines, 1, commit.is_fix, commit.time)
        file.authors[commit.email] += lines or 0
        if old is not None:
            renames[old] = file
    # Older commits use the old name. Two files can swap names in one commit.
    for path, old, _ in commit.edits:
        if old is not None:
            names[path] = None
    names.update(renames)
    # The addresses themselves are not stored.
    if commit.email not in history.names:
        name = mask_secrets(commit.name or commit.email).partition("@")[0][:_MAX_NAME]
        history.names[commit.email] = name or "unknown"
    return touched


def _join(
    first: dict[str, _File | None], second: dict[str, _File | None]
) -> dict[str, _File | None]:
    """The names before two branches started. An edit in one can precede a rename in the other.

    When a path stands for two known files, the one with another name today is the older one. What
    the branch of the newer one did before stays with the newer one.
    """

    few, many = sorted((first, second), key=len)
    for path, file in few.items():
        a = file.found() if file else None
        b = known.found() if (known := many.get(path)) else None
        if a and b and a is not b:
            if a.can_be(b, path):
                a.join(b)
            elif b.can_be(a, path):
                b.join(a)
            else:
                a = b = min(a, b, key=lambda file: (file.path == path, file.path or ""))
        many[path] = b.found() if b else a
    return many


def _summary(file: _File, names: Mapping[str, str]) -> FileHistory:
    file = file.found()
    total = file.authors.total()
    ranked = sorted(file.authors.items(), key=lambda item: (-item[1], item[0]))
    owner = share = needed = None
    # Without the lines of a binary change, nobody's share is known.
    if total and file.churn is not None:
        owner = names[ranked[0][0]]
        share = round(ranked[0][1] / total, 6)
        covered = needed = 0
        for _, lines in ranked:
            covered += lines
            needed += 1
            if covered * 2 >= total:
                break
    return FileHistory(
        file.churn, file.commits, file.fixes, file.last or None, owner, share, needed
    )


def _cochange(touched: Iterable[list[_File]]) -> Iterator[tuple[str, str, int, float]]:
    commits: dict[str, list[set[str]]] = {}
    for files in touched:
        names = {path for file in files if (path := file.found().path)}
        if len(names) <= MAX_COUPLED_FILES:
            for name in names:
                commits.setdefault(name, []).append(names)
    often = {name for name, found in commits.items() if len(found) >= MIN_SHARED_COMMITS}
    # One file at a time, because all pairs together can be very many.
    for a in sorted(often):
        shared = Counter(b for names in commits[a] for b in names if b > a and b in often)
        for b, count in sorted(shared.items()):
            if count >= MIN_SHARED_COMMITS:
                either = len(commits[a]) + len(commits[b]) - count
                yield a, b, count, round(count / either, 6)


def _commits(root: Path, window: Sequence[str]) -> Iterator[_Commit]:
    layout = "--format=%H%x00%P%x00%ct%x00%aN%x00%aE%x00%s%x00%b%x00"
    flags = ["--diff-merges=off", "--date-order", "--use-mailmap", "--no-notes", "--relative"]
    tokens = git_items(root, ["log", "-z", "--numstat", layout, *flags, *DIFF_OPTIONS, *window])
    commit: _Commit | None = None
    for token in tokens:
        if match := _COMMIT.fullmatch(token):
            if commit:
                yield commit
            parents, time, name, email, subject, body = (_decode(tokens) for _ in range(6))
            is_fix = _FIX_SUBJECT.search(subject) or _FIX_BODY.search(body)
            commit = _Commit(
                sha=match[1].decode(),
                parents=tuple(parents.split()),
                time=_seconds(time),
                name=" ".join(CONTROL.sub(" ", name).split()),
                email=email.strip().lower() or name.strip(),
                is_fix=is_fix is not None,
            )
        elif commit and (match := _NUMSTAT.fullmatch(token)):
            old = None
            path = match[3]
            if not path:
                old = os.fsdecode(next(tokens, b""))
                path = next(tokens, b"")
            is_binary = match[1] == b"-"
            lines = None if is_binary else int(match[1]) + int(match[2])
            commit.edits.append((os.fsdecode(path), old, lines))
    if commit:
        yield commit


def _decode(tokens: Iterator[bytes]) -> str:
    return next(tokens, b"").decode("utf-8", "replace")


class _Lines:
    """Which symbol each line of a file belongs to, in one version of the file."""

    def __init__(self, starts: list[int], symbols: list[str | None]) -> None:
        self._starts = starts
        self._symbols = symbols

    def names(self) -> set[str]:
        return {symbol for symbol in self._symbols if symbol}

    def at(self, line: int) -> str | None:
        position = bisect_right(self._starts, line)
        return self._symbols[position - 1] if position else None

    def undo(self, hunks: Sequence[tuple[int, int, int, int]], churn: Counter[str]) -> None:
        """Count the changed lines of each symbol, and go back to the version before.

        A hunk replaces `removed` lines from `old` by `added` lines from `new`.
        """

        for _, removed, new, added in hunks:
            self._count(removed, new, added, churn)
        starts = []
        position = shift = 0
        for start in self._starts:
            while position < len(hunks) and hunks[position][2] + hunks[position][3] <= start:
                old, removed, new, added = hunks[position]
                shift = (old + removed) - (new + added)
                position += 1
            if position < len(hunks) and hunks[position][2] <= start:
                old, removed, new, _ = hunks[position]
                starts.append(old + min(start - new, removed))
            else:
                starts.append(start + shift)
        self._starts = starts

    def _count(self, removed: int, new: int, added: int, churn: Counter[str]) -> None:
        if not added:
            # At an edge, the removed lines can be the end of one function or all of another. They
            # count for neither, because a whole function would distort the number more.
            symbol = self.at(new)
            if symbol and symbol == self.at(new - 1):
                churn[symbol] += removed
            return
        end = new + added
        # The nth removed line stands for the nth added one, and the last one for the rest.
        paired = new + min(removed, added)
        position = max(bisect_right(self._starts, new) - 1, 0)
        while position < len(self._starts) and self._starts[position] < end:
            start = max(self._starts[position], new)
            symbol = self._symbols[position]
            position += 1
            stop = min(self._starts[position], end) if position < len(self._starts) else end
            if symbol and stop > start:
                rest = max(0, removed - added) if stop == end else 0
                churn[symbol] += stop - start + max(0, min(stop, paired) - start) + rest


def _symbol_churn(
    root: Path, window: Sequence[str], index: Index, paths: Collection[str], is_shallow: bool
) -> dict[str, int]:
    """Changed lines of each symbol, followed back line by line from HEAD.

    Only the first parent of each commit is followed, because line numbers need one line of
    versions. A merge counts as one change with everything that it brought. A symbol is missing
    from the result when its history is not known.
    """

    files = {
        path: _Lines(*index.sections(path))
        for path in index.symbol_paths()
        # Git writes a name with a quote in another form in a patch.
        if path in paths and '"' not in path
    }
    churn = Counter({name: 0 for lines in files.values() for name in lines.names()})
    unknown: set[str] = set()
    layout = "--format=%x00%P"
    flags = ["--first-parent", "--diff-merges=first-parent", "--no-notes", "--relative"]
    patch = ["--patch", "--unified=0", "--inter-hunk-context=0", "--no-prefix", "--submodule=short"]
    suffixes = [f":(icase)*.{suffix}" for suffix in sorted(PARSED_SUFFIXES)]
    arguments = ["log", layout, *flags, *patch, *DIFF_OPTIONS, *window, *suffixes]
    with run_git(root, arguments) as output:
        # The files of a commit are read first: one can take the old name of another.
        before: dict[str, _Lines | None] = {}
        lines = iter(lambda: output.readline(CHUNK), b"")
        skips = False
        header: dict[bytes, str] = {}
        hunks: list[tuple[int, int, int, int]] = []

        def finish() -> None:
            path = header.get(b"rename to") or header.get(b"diff --git")
            # A link that became a file is a deletion and then a new file.
            if path and path in files and not skips and b"deleted" not in header:
                if b"binary" in header:
                    unknown.update(files[path].names())
                files[path].undo(hunks, churn)
                if b"new" in header:
                    before.setdefault(path, None)
                elif b"rename from" in header:
                    before.setdefault(path, None)
                    before[header[b"rename from"]] = files[path]
            header.clear()
            hunks.clear()

        for line in lines:
            if line.startswith(b"\0"):
                finish()
                _apply(files, before)
                skips = is_shallow and not line.strip(b"\0\n")
            elif line.startswith(b"diff --git "):
                finish()
                # Both halves have the same name, unless it is a rename.
                names = line[len(b"diff --git ") : -1]
                header[b"diff --git"] = os.fsdecode(names[len(names) // 2 + 1 :])
            elif match := _HUNK.match(line):
                old, removed, new, added = (1 if n is None else int(n) for n in match.groups())
                # Without lines, the number is that of the line before.
                hunks.append((old + (not removed), removed, new + (not added), added))
                _skip(lines, removed + added)
            elif not hunks:
                for name in (b"rename from", b"rename to"):
                    if line.startswith(name + b" "):
                        header[name] = os.fsdecode(line[len(name) + 1 :].rstrip(b"\n"))
                if line.startswith(b"new file mode"):
                    header[b"new"] = ""
                if line.startswith(b"deleted file mode"):
                    header[b"deleted"] = ""
                if line.startswith(b"Binary files "):
                    header[b"binary"] = ""
        finish()
    return {name: count for name, count in churn.items() if name not in unknown}


def _apply(files: dict[str, _Lines], before: dict[str, _Lines | None]) -> None:
    for path, lines in before.items():
        if lines is None:
            files.pop(path, None)
        else:
            files[path] = lines
    before.clear()


def _skip(lines: Iterator[bytes], count: int) -> None:
    is_start = True
    is_marker = False
    # A long line comes in several parts.
    while count > 0 and (part := next(lines, b"")):
        if is_start:
            # `\ No newline at end of file` is not a line of the file.
            is_marker = part.startswith(b"\\")
        is_start = part.endswith(b"\n")
        count -= is_start and not is_marker
