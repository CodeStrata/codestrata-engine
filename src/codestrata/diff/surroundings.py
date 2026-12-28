"""The code around a change, where the disk has something else than Git.

The links of a repository come from the files on the disk. But a commit has only what is staged: a
new file can be missing in it, and a use that is already corrected on the disk can still be there.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from codestrata.db import Index
from codestrata.diff.changes import ChangeError, ChangeSet, read_blobs
from codestrata.ingest.git import GitError, git_items
from codestrata.ingest.git_history import differing
from codestrata.ingest.traverse import PARSED_LANGUAGES, decode, detect_language

_IMPORT = re.compile(r"\b(?:import|from|require\w*|include\w*|use|using|export)\b")


@dataclass(frozen=True)
class Surroundings:
    # On the disk, but not in this version of the repository. Ignored files are not in here,
    # because they are meant to be missing.
    absent: frozenset[str] = frozenset()
    # Code that is edited or deleted on the disk only, as it is in this version. None is for a
    # text that cannot be read.
    texts: Mapping[str, str | None] = field(default_factory=dict)

    def naming(self, names: Iterable[str], places: Iterable[str]) -> set[str]:
        """Files with one of the names, and with a module or class that it can come from."""

        return self._with(_any_of(names)) & self._with(_any_of(places))

    def importing(self, modules: Iterable[str]) -> set[str]:
        wanted = _any_of(modules)
        return {
            path
            for path, text in self.texts.items()
            if text is None
            or any(_IMPORT.search(line) and wanted.search(line) for line in text.splitlines())
        }

    def _with(self, wanted: re.Pattern[str]) -> set[str]:
        return {path for path, text in self.texts.items() if text is None or wanted.search(text)}


def _any_of(names: Iterable[str]) -> re.Pattern[str]:
    parts = "|".join(re.escape(name) for name in sorted(names)) or r"(?!)"
    return re.compile(rf"(?<![\w$])(?:{parts})(?![\w$])")


def read_surroundings(root: Path, index: Index, change: ChangeSet, max_bytes: int) -> Surroundings:
    """Compare all code that did not change with the version of the repository in `change`."""

    changed = {name for file in change.diff.files for name in (file.path, file.old_path) if name}
    try:
        blobs = _blobs(root, change.target)
        known = {
            os.fsdecode(name)
            for name in git_items(
                root, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"]
            )
        }
        others = differing(root, index, blobs) - changed
        gone = {path for path in blobs.keys() - changed if not os.path.lexists(root / path)}
        edited = {
            path: blobs[path]
            for path in sorted((others & blobs.keys()) | gone)
            if detect_language(path) in PARSED_LANGUAGES
        }
        contents = dict(read_blobs(root, set(edited.values()), max_bytes))
    except GitError as error:
        raise ChangeError(f"the files around the change cannot be read: {error}") from None
    texts = {}
    for path, blob in edited.items():
        content = contents.get(blob)
        texts[path] = None if content is None else decode(content)
    return Surroundings(frozenset((others - blobs.keys()) & known), texts)


def _blobs(root: Path, commit: str | None) -> dict[str, str]:
    """The blob of each file in a commit, or in what is staged."""

    # With both, the mode comes first and the path after a tab.
    listing = ["ls-tree", "-r", "-z", commit] if commit else ["ls-files", "--stage", "-z"]
    blobs = {}
    for item in git_items(root, listing):
        attributes, _, name = item.partition(b"\t")
        parts = attributes.decode("ascii").split(" ")
        if parts[0].startswith("100"):
            blobs[os.fsdecode(name)] = parts[2] if commit else parts[1]
    return blobs
