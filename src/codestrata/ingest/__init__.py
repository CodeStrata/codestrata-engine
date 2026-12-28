"""Repository walk, parsing and linking."""

from __future__ import annotations

import gc
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from codestrata.config import IngestConfig
from codestrata.contracts import FileFacts, FileRecord
from codestrata.db import Index
from codestrata.ingest.parser import extractor_digest, parse_files
from codestrata.ingest.resolve import link
from codestrata.ingest.traverse import PARSED_LANGUAGES, Skipped, walk_repository


@dataclass(frozen=True, slots=True)
class IngestResult:
    files: int
    updated: int  # files that are new, changed or parsed with another result
    removed: int
    linked: bool  # False when the edges were still current
    skipped: tuple[Skipped, ...]


def ingest_repository(
    root: Path, index: Index, config: IngestConfig, own: Collection[str] = ()
) -> IngestResult:
    """Bring `index` up to date with the files in `root`.

    `own` has the paths of reports that CodeStrata wrote into the repository.
    Only new and changed files are parsed, and the result equals that of an empty index.
    Workers are new processes, so a script that calls this needs `if __name__ == "__main__"`.
    """

    if index.get_meta("assessment_sha256"):
        # From here on, the index can know more than the last `assessment.json`.
        index.set_meta({"assessment_sha256": ""})
    walk = walk_repository(root, config, own)
    digest = extractor_digest(config)
    stored = {file.path: file for file in index.files()}
    cached = index.cached_hashes(digest)
    is_current = index.get_meta("extractor_digest") == digest

    changed: list[FileRecord] = []
    failed: list[FileRecord] = []
    for file in walk.files:
        if cached.get(file.path) != file.sha256:
            known = stored.get(file.path)
            is_repeat = is_current and known is not None and known.sha256 == file.sha256
            (failed if is_repeat else changed).append(file)
    # A file that failed before is tried again, but nothing changed if it fails again.
    retried = [f for f in _facts(root, failed, config) if f.file != stored[f.file.path]]

    present = {file.path for file in walk.files}
    removed = stored.keys() - present
    updated = {file.path for file in changed} | {facts.file.path for facts in retried}
    # A change inside functions cannot move the edges of other files.
    is_inside = index.edges_current and is_current and not removed and updated <= stored.keys()
    before = index.interface(updated) if is_inside else []
    if updated or removed or not is_current:
        index.update_files(
            chain(retried, _facts(root, changed, config)),
            removed=removed | (updated & stored.keys()),
            extractor_digest=digest,
        )
    unread = str(sum(_is_unread(root, item.path) for item in walk.skipped))
    if index.get_meta("unread_paths") != unread:
        index.set_meta({"unread_paths": unread})
    linked = not index.edges_current
    if linked:
        calls_of = updated if is_inside and index.interface(updated) == before else None
        with _paused_garbage_collection():
            edges = link(root, index, config.max_file_bytes, calls_of=calls_of)
            index.replace_edges(edges, calls_of=calls_of)
    return IngestResult(len(walk.files), len(updated), len(removed), linked, walk.skipped)


def _is_unread(root: Path, skipped: str) -> bool:
    """Whether a skipped path can hold code that is not in the index at another path."""

    path = root / skipped
    try:
        return not (path.is_symlink() and path.resolve().is_relative_to(root.resolve()))
    except (OSError, RuntimeError):
        return True


@contextmanager
def _paused_garbage_collection() -> Iterator[None]:
    """Linking makes many small objects and few cycles; searching for them doubles its time."""

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def _facts(root: Path, files: Iterable[FileRecord], config: IngestConfig) -> Iterator[FileFacts]:
    to_parse = []
    for file in files:
        if file.language in PARSED_LANGUAGES and file.sha256:
            to_parse.append(file)
        else:
            yield FileFacts(file=file)
    yield from parse_files(root, to_parse, config)
