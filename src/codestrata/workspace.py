"""The index of a repository on this computer, from one run to the next."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from codestrata.db import INDEX_DIRECTORY, INDEX_NAME, Index, IndexUnusableError, open_index
from codestrata.ingest.traverse import read_file
from codestrata.reporting import write_file

_KEY = "index_token"


class UsageError(ValueError):
    """This cannot run as it was asked for. The message says what to do."""


@contextmanager
def open_workspace(root: Path) -> Iterator[Index]:
    """The index of an earlier run, or a new one.

    A repository can ship an index with false rows. So each index has a random token, and it is
    used again only when the same token is in the cache folder of this user.
    """

    place = _cache() / hashlib.sha256(str(root).encode("utf-8", "surrogateescape")).hexdigest()
    token = (read_file(place, 100) or b"").decode("ascii", "replace")
    if token and (root / INDEX_DIRECTORY / INDEX_NAME).is_file():
        try:
            index = open_index(root, fresh=False)
        except IndexUnusableError:
            pass
        else:
            with index:
                if _token(index) == token:
                    yield index
                    return
    with open_index(root, fresh=True) as index:
        token = secrets.token_hex(32)
        index.set_meta({_KEY: token})
        try:
            place.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            write_file(place, token.encode(), mode=0o600)
        except OSError:
            # Without a cache, every run reads all files.
            pass
        yield index


def _token(index: Index) -> str | None:
    try:
        return index.get_meta(_KEY)
    except sqlite3.Error:
        return None


def _cache() -> Path:
    if base := os.environ.get("XDG_CACHE_HOME") or os.environ.get("LOCALAPPDATA"):
        return Path(base) / "codestrata"
    home = Path(os.path.expanduser("~"))
    return home / ("Library/Caches" if sys.platform == "darwin" else ".cache") / "codestrata"


def find_finding(index: Index, prefix: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{8,64}", prefix):
        raise UsageError("give at least the first 8 digits of the id of a finding")
    rows = index.connection.execute(
        "SELECT id FROM findings WHERE substr(id, 1, ?) = ? LIMIT 2", (len(prefix), prefix)
    ).fetchall()
    if len(rows) != 1:
        raise UsageError(f"{'no' if not rows else 'more than one'} finding starts with {prefix}")
    return str(rows[0][0])


def below(root: Path, folder: Path) -> Path | None:
    """The part of a path below the repository, whatever links and spellings lead to it."""

    place, real = Path(os.path.abspath(folder)), Path(os.path.realpath(folder))
    if real != Path(os.path.realpath(place)):
        raise UsageError(f"{folder} goes through a link and back with ..")
    for way in (place, real):
        for parent in (way, *way.parents):
            if parent.exists() and is_same(parent, root):
                return way.relative_to(parent)
    return None


def is_same(one: Path, other: Path) -> bool:
    return os.path.samefile(one, other)
