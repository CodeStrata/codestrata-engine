"""Read a unified diff, as `git diff` or `diff -u` writes it.

The header of a hunk says how many lines follow. Only that count decides where a hunk ends, so a
line of code that looks like a header, such as `-- a/file` in SQL, stays a line of code. A diff
that does not add up is refused, because a check of half a diff would look like a clean result.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from functools import cached_property

from pydantic import TypeAdapter

from codestrata.contracts import RepoPath

MAX_BYTES = 64 * 1024 * 1024

_HUNK = re.compile(r"@@ -([0-9]{1,9})(?:,([0-9]{1,9}))? \+([0-9]{1,9})(?:,([0-9]{1,9}))? @@")
_ESCAPE = re.compile(rb"\\([0-3][0-7]{2}|.)", re.DOTALL)
_ESCAPED = {b"a": 7, b"b": 8, b"t": 9, b"n": 10, b"v": 11, b"f": 12, b"r": 13}
# With `diff.mnemonicPrefix`, Git names the sides after the commit, index, work tree or object.
_PREFIX = re.compile(r"[abciow]/")
_QUOTED = r'"(?:[^"\\]|\\.)*"'
_REPO_PATH = TypeAdapter[str](RepoPath)


class DiffError(ValueError):
    """The diff cannot be read. The message says where."""


class Change(StrEnum):
    ADDED = "added"
    DELETED = "deleted"
    MODIFIED = "modified"
    RENAMED = "renamed"
    COPIED = "copied"


@dataclass(frozen=True, slots=True)
class Hunk:
    old_start: int
    new_start: int
    # Each with its mark: a space, `+` or `-`.
    lines: tuple[str, ...]

    def numbered(self) -> Iterator[tuple[int, int, str]]:
        """The number in the old and in the new file, and the line.

        An added line has the number of the old line before which it stands, and a removed line
        that of the new one.
        """

        old, new = self.old_start, self.new_start
        for line in self.lines:
            yield old, new, line
            old += line[0] != "+"
            new += line[0] != "-"


@dataclass(frozen=True)
class FileDiff:
    # The path after the change, or before it when the file was deleted.
    path: str
    change: Change
    hunks: tuple[Hunk, ...] = ()
    old_path: str | None = None  # of a renamed or copied file
    is_binary: bool = False

    def added(self) -> Iterator[tuple[int, str]]:
        """Number and text of each added line."""

        for hunk in self.hunks:
            yield from ((new, line[1:]) for _, new, line in hunk.numbered() if line[0] == "+")

    def removed(self) -> Iterator[tuple[int, str]]:
        for hunk in self.hunks:
            yield from ((old, line[1:]) for old, _, line in hunk.numbered() if line[0] == "-")

    def old_line(self, new: int) -> int | None:
        """The number that a line had before the change, or None if it is new."""

        starts, ends, known = self._old_lines
        if new in known:
            return known[new]
        position = bisect_right(starts, new)
        return new + (ends[position - 1] if position else 0)

    @cached_property
    def _old_lines(self) -> tuple[list[int], list[int], dict[int, int | None]]:
        """Where each hunk starts, how far the lines after it moved, and the lines in the hunks."""

        starts, shifts = [], []
        known: dict[int, int | None] = {}
        for hunk in self.hunks:
            for old, number, line in hunk.numbered():
                if line[0] != "-":
                    known[number] = None if line[0] == "+" else old
            size = sum((line[0] != "+") - (line[0] != "-") for line in hunk.lines)
            starts.append(hunk.new_start)
            shifts.append(hunk.old_start - hunk.new_start + size)
        return starts, shifts, known


@dataclass(frozen=True)
class Diff:
    files: tuple[FileDiff, ...]
    # How many files have a name that CodeStrata does not accept.
    refused: int = 0


@dataclass
class _Header:
    names: str = ""  # after `diff --git`
    has_sides: bool = False  # whether it has the lines `---` and `+++`, with these names
    old: str | None = None
    new: str | None = None
    source: str | None = None  # of a renamed or copied file
    target: str | None = None
    change: Change = Change.MODIFIED
    is_binary: bool = False


def parse_diff(content: bytes) -> Diff:
    """All files of a diff. An empty diff has none."""

    if len(content) > MAX_BYTES:
        raise DiffError(f"the diff is larger than {MAX_BYTES // 1024 // 1024} MiB")
    # Not `splitlines`, which also splits at characters that Git leaves in a line.
    lines = content.decode("utf-8", "replace").split("\n")
    if lines and not lines[-1]:
        lines.pop()
    return _Parser(lines).parse()


class _Parser:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self._position = 0
        self._files: list[FileDiff] = []
        self._refused = 0
        self._header: _Header | None = None
        self._hunks: list[Hunk] = []

    def parse(self) -> Diff:
        while self._position < len(self._lines):
            line = self._lines[self._position]
            if line.startswith("diff --git "):
                self._finish()
                self._header = _Header(names=line[len("diff --git ") :].rstrip("\r"))
            elif line.startswith(("diff --cc ", "diff --combined ")):
                raise self._error("the diff of a merge has more than two sides")
            elif self._is_file_header():
                self._sides()
                continue
            elif line.startswith("@@"):
                self._hunk(line)
                continue
            elif self._header and not self._hunks:
                self._extended(line.rstrip("\r"), self._header)
            self._position += 1
        self._finish()
        if not self._files and not self._refused and any(line.strip() for line in self._lines):
            raise DiffError("this is not a unified diff")
        return Diff(tuple(self._files), self._refused)

    def _error(self, message: str) -> DiffError:
        return DiffError(f"line {self._position + 1} of the diff: {message}")

    def _is_file_header(self) -> bool:
        following = self._lines[self._position + 1 : self._position + 2]
        return (
            self._lines[self._position].startswith("--- ")
            and bool(following)
            and following[0].startswith("+++ ")
        )

    def _sides(self) -> None:
        # Without a `diff --git` line, these two lines start a file.
        if self._header is None or self._header.has_sides:
            self._finish()
            self._header = _Header()
        old, new = self._lines[self._position : self._position + 2]
        self._header.has_sides = True
        self._header.old = _name(old[4:])
        self._header.new = _name(new[4:])
        self._position += 2

    def _hunk(self, line: str) -> None:
        match = _HUNK.match(line)
        if match is None:
            raise self._error("not the header of a hunk")
        if self._header is None or not self._header.has_sides:
            raise self._error("a hunk without a file")
        old, removed, new, added = (1 if n is None else int(n) for n in match.groups())
        self._position += 1
        lines = []
        old_left, new_left = removed, added
        while old_left or new_left:
            if self._position == len(self._lines):
                raise self._error("the hunk is not complete")
            # Some editors remove the space of an empty line.
            text = self._lines[self._position] or " "
            mark = text[0]
            if text == "\r":
                mark, text = " ", " \r"
            if mark == "\\":
                self._position += 1
                continue
            old_left -= mark in " -"
            new_left -= mark in " +"
            if mark not in " +-" or old_left < 0 or new_left < 0:
                raise self._error("the hunk has other lines than its header says")
            lines.append(text)
            self._position += 1
        while self._following().startswith("\\"):
            self._position += 1
        # A diff in a mail ends with `-- `, and a new file can start with `--- `.
        following = self._following()
        is_end = following.rstrip("\r") == "-- " or self._is_new_file()
        if following[:1] in {"+", "-", " "} and not is_end:
            raise self._error("the hunk has more lines than its header says")
        # Without lines on a side, its number is that of the line before.
        self._hunks.append(Hunk(old + (not removed), new + (not added), tuple(lines)))

    def _following(self) -> str:
        return self._lines[self._position] if self._position < len(self._lines) else ""

    def _is_new_file(self) -> bool:
        return self._position < len(self._lines) and self._is_file_header()

    def _extended(self, line: str, header: _Header) -> None:
        """A line between `diff --git` and the first hunk."""

        if line.startswith("new file mode"):
            header.change = Change.ADDED
        elif line.startswith("deleted file mode"):
            header.change = Change.DELETED
        elif line.startswith(("rename from ", "copy from ")):
            header.change = Change.RENAMED if line[0] == "r" else Change.COPIED
            header.source = _unquoted(line.partition(" from ")[2])
        elif line.startswith(("rename to ", "copy to ")):
            header.target = _unquoted(line.partition(" to ")[2])
        elif line.startswith(("Binary files ", "GIT binary patch")):
            header.is_binary = True

    def _finish(self) -> None:
        header, hunks = self._header, tuple(self._hunks)
        self._header, self._hunks = None, []
        if header is None:
            return
        old, new = self._names(header)
        change = header.change
        if old is None:
            change = Change.ADDED
        elif new is None:
            change = Change.DELETED
        elif change is Change.MODIFIED and old != new:
            change = Change.RENAMED
        is_moved = change in {Change.RENAMED, Change.COPIED}
        path = old if change is Change.DELETED else new
        try:
            for name in (path, old if is_moved else path):
                _REPO_PATH.validate_python(name)
                # Bytes that are no text. The real name is another one.
                if name and "\ufffd" in name:
                    raise ValueError
        except ValueError:
            self._refused += 1
            return
        assert path is not None
        self._files.append(
            FileDiff(path, change, hunks, old if is_moved else None, header.is_binary)
        )

    def _names(self, header: _Header) -> tuple[str | None, str | None]:
        """The path before and after. None when there is no file on that side."""

        if header.source is not None and header.target is not None:
            return header.source, header.target
        if not header.has_sides:
            return _halves(header.names)
        old, new = header.old, header.new
        # A name without a prefix can look like one with it, so both sides must have it.
        if all(name is None or _PREFIX.match(name) for name in (old, new)):
            old, new = (name and name[2:] for name in (old, new))
        return old, new


def _name(text: str) -> str | None:
    """The name in a `---` or `+++` line, or None for `/dev/null`."""

    text = text.rstrip("\r")
    # `diff -u` writes the time after a tab. Git quotes a name that has one.
    name = _unquoted(text) if text.startswith('"') else text.partition("\t")[0]
    return None if name == "/dev/null" else name


def _unquoted(text: str) -> str:
    if not (len(text) > 1 and text.startswith('"') and text.rstrip("\t").endswith('"')):
        return text

    def character(match: re.Match[bytes]) -> bytes:
        code = match[1]
        return bytes([int(code, 8)]) if len(code) == 3 else bytes([_ESCAPED.get(code, code[0])])

    inner = text.rstrip("\t")[1:-1].encode("utf-8", "replace")
    return _ESCAPE.sub(character, inner).decode("utf-8", "replace")


def _halves(names: str) -> tuple[str, str]:
    """Both names of a `diff --git` line, which has the same path twice."""

    if match := re.fullmatch(rf"({_QUOTED}) ({_QUOTED})", names):
        old, new = _unquoted(match[1]), _unquoted(match[2])
    else:
        middle = len(names) // 2
        old, new = names[:middle], names[middle + 1 :]
    if _PREFIX.match(old) and _PREFIX.match(new) and old[2:] == new[2:]:
        return old[2:], new[2:]
    # Two names that differ cannot be told apart, and an empty name is refused.
    return (old, new) if old == new else ("", "")
