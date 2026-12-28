"""Helpers for the parser tests."""

from __future__ import annotations

from pathlib import Path

from codestrata.config import IngestConfig
from codestrata.contracts import FileFacts, Symbol
from codestrata.ingest.parser import parse_file
from codestrata.ingest.traverse import walk_repository

CONFIG = IngestConfig()


def parse(root: Path, name: str, source: str | bytes, timeout: float = 10) -> FileFacts:
    content = source.encode() if isinstance(source, str) else source
    (root / name).write_bytes(content)
    (record,) = (f for f in walk_repository(root, CONFIG).files if f.path == name)
    return parse_file(str(root), record, max_bytes=CONFIG.max_file_bytes, timeout=timeout)


def symbols(facts: FileFacts) -> dict[str, Symbol]:
    return {symbol.id.partition("::")[2]: symbol for symbol in facts.symbols}


def references(facts: FileFacts, kind: str) -> list[tuple[str, str | None, str]]:
    """(enclosing symbol, qualifier, name); dynamic names end with "!"."""

    return [
        (r.src_id.partition("::")[2], r.qualifier, r.name + "!" * r.is_dynamic)
        for r in facts.references
        if r.kind == kind
    ]


def imports(facts: FileFacts) -> list[tuple[str | None, str, str | None]]:
    return [(r.qualifier, r.name, r.alias) for r in facts.references if r.kind == "import"]
