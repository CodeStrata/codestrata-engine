"""Small repositories for the rules."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from codestrata.config import Config
from codestrata.contracts import Finding
from codestrata.db import open_index
from codestrata.ingest import ingest_repository
from codestrata.rules.engine import RuleReport, evaluate_rules


def write(root: Path, files: Mapping[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def check(
    root: Path, files: Mapping[str, str] | None = None, config: Config | None = None
) -> tuple[list[Finding], RuleReport]:
    """All findings of the rule catalog, sorted by rule and place."""

    config = config or Config()
    write(root, files or {})
    with open_index(root, fresh=True) as index:
        ingest_repository(root, index, config.ingest)
        report = evaluate_rules(root, index, config)
        found = [finding for finding in index.findings() if "/" not in finding.rule_id]
    return sorted(found, key=lambda f: (f.rule_id, f.path, f.line_start or 0)), report


def of(findings: list[Finding], rule: str) -> list[Finding]:
    return [finding for finding in findings if finding.rule_id == rule]
