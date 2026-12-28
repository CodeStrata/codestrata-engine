"""Find copied code: the same lines in two places, apart from numbers, texts and comments.

Ported from the clone measurement of v0.3.1, with a rolling hash (Rabin-Karp) instead of a table
of all token windows. The time grows with the number of lines and not with that of the pairs.
"""

from __future__ import annotations

from array import array
from collections.abc import Iterator
from dataclasses import dataclass

from codestrata.contracts import Role
from codestrata.db import Index

MIN_LINES = 5
MIN_TOKENS = 50
_BASE = 1_000_003
_PRIME = 2**61 - 1


@dataclass(frozen=True)
class Clone:
    """Lines of a file that also stand somewhere else."""

    path: str
    line_start: int
    line_end: int
    other_path: str
    other_start: int
    other_end: int
    lines: int  # with code
    tokens: int


@dataclass(frozen=True)
class CloneResult:
    # The part of the code lines of each file that also stands somewhere else.
    ratios: dict[str, float]
    clones: tuple[Clone, ...]


def find_clones(index: Index) -> CloneResult:
    """Compare production code with production code, and tests with tests."""

    ratios: dict[str, float] = {}
    clones: list[Clone] = []
    for role in (Role.PROD, Role.TEST):
        code = _Code(index, role)
        found = list(code.clones())
        copied: dict[str, int] = {}
        for clone in found:
            copied[clone.path] = copied.get(clone.path, 0) + clone.lines
        for path, start, end in code.files:
            ratios[path] = round(copied.get(path, 0) / (end - start), 6)
        clones += found
    return CloneResult(ratios, tuple(clones))


class _Code:
    """The code lines of all files, one after the other."""

    def __init__(self, index: Index, role: Role) -> None:
        self.files: list[tuple[str, int, int]] = []
        self._hashes = array("Q")
        self._places = array("Q")  # The line number, and in the low half the number of tokens.
        rows = index.connection.execute(
            "SELECT path, lines FROM code_lines JOIN files USING (path) WHERE role = ? "
            "ORDER BY path",
            (role,),
        )
        for path, blob in rows:
            values = array("Q")
            values.frombytes(blob)
            start = len(self._hashes)
            self._hashes.extend(values[::2])
            self._places.extend(values[1::2])
            self.files.append((path, start, len(self._hashes)))

    def clones(self) -> Iterator[Clone]:
        windows = self._windows()
        first: dict[int, int] = {}
        last: dict[int, int] = {}
        for position, window in enumerate(windows):
            if window:
                first.setdefault(window, position)
                last[window] = position
        owners = array("I", (n for n, (_, a, b) in enumerate(self.files) for _ in range(a, b)))
        for path, start, end in self.files:
            position = start
            while position <= end - MIN_LINES:
                window = windows[position]
                size = 0
                if first[window] != last[window]:
                    for other in (first[window], last[window]):
                        size = self._length(position, end, other, self.files[owners[other]][2])
                        if size:
                            break
                if not size:
                    position += 1
                    continue
                other_path = self.files[owners[other]][0]
                yield Clone(
                    path,
                    *self._lines(position, size),
                    other_path,
                    *self._lines(other, size),
                    size,
                    self._tokens(position, size),
                )
                position += size

    def _windows(self) -> array[int]:
        """The hash of the MIN_LINES lines from each position, or 0 near the end of a file."""

        windows = array("Q", bytes(8 * len(self._hashes)))
        leading = pow(_BASE, MIN_LINES, _PRIME)
        for _, start, end in self.files:
            value = 0
            for position in range(start, end):
                value = value * _BASE + self._hashes[position]
                if position - start >= MIN_LINES:
                    value -= self._hashes[position - MIN_LINES] * leading
                value %= _PRIME
                if position - start >= MIN_LINES - 1:
                    windows[position - MIN_LINES + 1] = value or 1
        return windows

    def _length(self, position: int, end: int, other: int, other_end: int) -> int:
        """How many lines are equal from both positions, or 0 when it is not enough."""

        limit = min(end - position, other_end - other)
        if other_end == end:
            # In one file, a piece must not overlap its own copy.
            limit = min(limit, abs(other - position))
        size = 0
        while size < limit and self._hashes[position + size] == self._hashes[other + size]:
            size += 1
        return size if size >= MIN_LINES and self._tokens(position, size) >= MIN_TOKENS else 0

    def _tokens(self, position: int, size: int) -> int:
        return sum(place & 0xFFFFFFFF for place in self._places[position : position + size])

    def _lines(self, position: int, size: int) -> tuple[int, int]:
        return self._places[position] >> 32, self._places[position + size - 1] >> 32
