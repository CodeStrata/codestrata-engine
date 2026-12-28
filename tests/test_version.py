"""The package and its metadata declare the same version."""

from __future__ import annotations

import tomllib
from pathlib import Path

import codestrata

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def test_package_version_matches_metadata() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    assert codestrata.__version__ == project["version"]
