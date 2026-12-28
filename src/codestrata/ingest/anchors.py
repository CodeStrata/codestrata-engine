"""What a finding is tied to: the symbol and the text of its line, but not the line number.

A finding keeps its identity when code above it is added or removed, and gets a new one when its
own line changes. So an approved exception covers the code that a person has seen, and nothing
else.
"""

from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from codestrata.contracts import CONTROL
from codestrata.db import Index
from codestrata.ingest.traverse import decode, read_file
from codestrata.rules.settings import is_credential, mask_line

# So few bits cannot confirm a guess of a credential, because every 256th guess fits.
_SECRET_DIGITS = 2
_DIGITS = 16
_MAX_SHOWN = 200
_MAX_LINES = 300
_NAME = re.compile(r"(?:- )?(?:[A-Za-z]{1,20} ){0,5}[\"']?[\w.$-]{1,80}[\"']? ?[=:](?!=*$)")

# The symbol, the name of a setting, the digest of the line, and how many equal lines come before.
type _Identity = tuple[str | None, str, str, int]


@dataclass(frozen=True)
class _File:
    starts: list[int]  # the first lines of sections, and the symbol of each
    symbols: list[str | None]
    lines: list[str]
    identities: dict[bool, list[_Identity]] = field(default_factory=dict)


class Anchors:
    """Places in the files of an index. Read each file only when it has a finding."""

    def __init__(self, root: Path, index: Index, max_bytes: int) -> None:
        self._root = root
        self._index = index
        self._max_bytes = max_bytes
        self._masked = lru_cache(maxsize=64)(self._mask)
        self._shown = lru_cache(maxsize=64)(self._show)
        self._file = lru_cache(maxsize=8)(self._read)

    def _read(self, path: str) -> _File:
        content = read_file(self._root / path, self._max_bytes) or b""
        row = self._index.connection.execute(
            "SELECT sha256 FROM files WHERE path = ?", (path,)
        ).fetchone()
        # After a change during the run, the lines are no longer those of the index.
        if row is None or hashlib.sha256(content).hexdigest() != row[0]:
            content = b""
        starts, symbols = self._index.sections(path)
        # Not `splitlines`, which also splits at other characters than editors and tools do.
        return _File(starts, symbols, decode(content).split("\n"))

    def symbol(self, path: str, line: int) -> str | None:
        """The innermost symbol with this line."""

        file = self._file(path)
        position = bisect_right(file.starts, line)
        return file.symbols[position - 1] if position else None

    def line(self, path: str, line: int) -> str | None:
        """The text of a line, or None if it is empty or not known."""

        lines = self._file(path).lines
        return (lines[line - 1].strip() if line <= len(lines) else "") or None

    def masked(self, path: str, line: int) -> str | None:
        """The same without credentials. Many findings can share a long line."""

        return self._masked(path, line)

    def _mask(self, path: str, line: int) -> str | None:
        text = self.line(path, line)
        return mask_line(text) if text else None

    def shown(self, path: str, line: int) -> str | None:
        """The first part of the masked line, for people."""

        return self._shown(path, line)

    def _show(self, path: str, line: int) -> str | None:
        text = self.masked(path, line)
        return CONTROL.sub("?", text[:_MAX_SHOWN]) if text else None

    def subject(
        self, path: str, line: int, *, is_secret: bool, detail: str = "", end: int | None = None
    ) -> str | None:
        """The identity of a line in its file, or None if the line cannot be read.

        Equal lines in one symbol count up, in the order of the file. `detail` tells apart
        findings that share a line, such as the packages of a lock file. With `end`, the lines up
        to it count too, because the first line of a long call does not say what it does.
        """

        file = self._file(path)
        text = self.line(path, line)
        if not text:
            return None
        is_secret = is_secret or self.masked(path, line) != text
        if is_secret not in file.identities:
            file.identities[is_secret] = self._identities(path, is_secret)
        identity: list[object] = [*file.identities[is_secret][line - 1], detail]
        if end and end > line:
            lines = [
                " ".join(text.split()) for text in file.lines[line : min(end, line + _MAX_LINES)]
            ]
            digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()
            identity.append(digest[: _SECRET_DIGITS if is_secret else _DIGITS])
        return json.dumps(identity, ensure_ascii=False)

    def _identities(self, path: str, is_secret: bool) -> list[_Identity]:
        seen: Counter[tuple[str | None, str, str]] = Counter()
        found = []
        for number, text in enumerate(self._file(path).lines, start=1):
            text = " ".join(text.split())
            digest = hashlib.sha256(text.encode()).hexdigest()
            # The name of a setting is no secret, and tells it apart from the others.
            name = _NAME.match(text) if is_secret else None
            # The end of a credential in Base64 looks like the end of a name.
            if name and is_credential(re.split("[ \"']", name[0].rstrip(" =:\"'"))[-1]):
                name = None
            key = (
                self.symbol(path, number),
                name[0] if name else "",
                digest[: _SECRET_DIGITS if is_secret else _DIGITS],
            )
            found.append((*key, seen[key]))
            seen[key] += 1
        return found
