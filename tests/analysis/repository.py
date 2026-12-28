"""Small repositories for the tests of the analyses."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from codestrata.config import IngestConfig
from codestrata.db import FileHistory, Index, open_index
from codestrata.ingest import ingest_repository


@contextmanager
def indexed(root: Path, files: Mapping[str, str]) -> Iterator[Index]:
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    with open_index(root, fresh=True) as index:
        ingest_repository(root, index, IngestConfig(max_workers=1))
        yield index


def history(churn: int | None, commits: int = 1, fixes: int = 0) -> FileHistory:
    return FileHistory(churn, commits, fixes, 86_400, "Ada", 1.0, 1)
