"""Reports, and the only place that writes them."""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def write_file(path: Path, content: bytes, *, mode: int = 0o644) -> None:
    """Write a complete file or none. A link at `path` is replaced and never followed."""

    draft = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        with open(os.open(draft, flags, mode), "wb") as handle:
            handle.write(content)
        draft.replace(path)
    finally:
        draft.unlink(missing_ok=True)
