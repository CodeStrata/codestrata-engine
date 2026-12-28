from __future__ import annotations

from pathlib import Path

from codestrata.config import IngestConfig
from codestrata.db import open_index
from codestrata.ingest import ingest_repository
from codestrata.ingest.anchors import Anchors


def test_a_file_that_changed_during_the_run_has_no_lines(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\ny = 2\n")
    with open_index(tmp_path, fresh=True) as index:
        ingest_repository(tmp_path, index, IngestConfig())
        anchors = Anchors(tmp_path, index, 1000)
        assert anchors.line("a.py", 2) == "y = 2"
        assert anchors.line("a.py", 9) is None
        assert anchors.subject("a.py", 3, is_secret=False) is None
        assert anchors.subject("a.py", 1, is_secret=False, detail="b") != anchors.subject(
            "a.py", 1, is_secret=False
        )
        (tmp_path / "a.py").write_text("x = 1\nz = 2\n")
        changed = Anchors(tmp_path, index, 1000)
        assert changed.line("a.py", 1) is None
        assert changed.subject("a.py", 1, is_secret=False) is None
        assert changed.line("gone.py", 1) is None
