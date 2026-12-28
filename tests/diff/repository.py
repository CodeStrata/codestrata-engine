"""A small Git repository for the checks of changes."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from codestrata.db import open_index
from codestrata.diff.changes import ChangeSet, read_commits, read_staged
from codestrata.diff.check import check_change

NOW = 1_800_000_000


class Repo:
    def __init__(self, root: Path, files: Mapping[str, str | None] | None = None) -> None:
        self.root = root
        root.mkdir(exist_ok=True)
        self.git("init", "-q", "-b", "main")
        if files is not None:
            self.commit(files)

    def git(self, *arguments: str) -> str:
        identity = ["-c", "user.name=Ada", "-c", "user.email=ada@example.com"]
        done = subprocess.run(
            ["git", *identity, *arguments], cwd=self.root, check=True, capture_output=True
        )
        return done.stdout.decode().strip()

    def stage(self, files: Mapping[str, str | None]) -> None:
        """Write files, or delete those without a text, and stage them."""

        for name, text in files.items():
            path = self.root / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        self.git("add", "-A")

    def commit(self, files: Mapping[str, str | None], message: str = "Change") -> str:
        self.stage(files)
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def check(self, change: ChangeSet | str | None = None, **options: Any) -> dict[str, Any]:
        if not isinstance(change, ChangeSet):
            change = read_commits(self.root, change) if change else read_staged(self.root)
        with open_index(self.root, fresh=True) as index:
            return check_change(self.root, index, change, now=NOW, **options)


def rules(document: Mapping[str, Any]) -> list[str]:
    return [finding["rule_id"] for finding in document["findings"]]


def outcomes(document: Mapping[str, Any]) -> dict[str, str]:
    return {check["name"]: check["outcome"] for check in document["checks"]}
