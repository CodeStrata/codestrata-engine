"""Whether everything is ready for an assessment, and what to do if it is not.

Nothing in the repository is changed or executed.
"""

from __future__ import annotations

import os
import platform
import sys
from dataclasses import dataclass
from enum import StrEnum
from importlib.metadata import version
from pathlib import Path

from codestrata.config import CONFIG_NAME, ConfigError, load_config
from codestrata.contracts import ExceptionStatus
from codestrata.db import (
    INDEX_DIRECTORY,
    INDEX_NAME,
    SCHEMA_VERSION,
    IndexUnusableError,
    index_problem,
)
from codestrata.ingest.git import GitError, git_text
from codestrata.ingest.parser import grammar_problems
from codestrata.rules.exceptions import FILE_NAME, read_exceptions, status_at

_OLDEST_PYTHON = (3, 12)


class Status(StrEnum):
    OK = "ok"
    WARNING = "warning"  # an assessment runs, but something is missing in it
    FAILED = "failed"  # an assessment cannot run, or leaves out what people decided
    NOT_INSTALLED = "not_installed"  # optional


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str


def examine(root: Path, config: Path | None, *, now: int) -> list[Check]:
    """All checks, always the same ones in the same order."""

    checks = (
        ("python", _python()),
        ("git", _git(root)),
        ("grammars", _grammars()),
        ("config", _config(root, config)),
        ("exceptions", _exceptions(root, now)),
        ("index", _index(root)),
        ("mcp", _mcp()),
    )
    return [Check(name, status, detail) for name, (status, detail) in checks]


type _Result = tuple[Status, str]


def _python() -> _Result:
    found = platform.python_version()
    if sys.version_info[:2] < _OLDEST_PYTHON:
        return Status.FAILED, f"{found}, but {'.'.join(map(str, _OLDEST_PYTHON))} is needed"
    return Status.OK, found


def _git(root: Path) -> _Result:
    try:
        found = git_text(root, "--version").removeprefix("git version ")
    except GitError as error:
        return Status.WARNING, f"{error}: there is no history, and pr-check does not work"
    try:
        git_text(root, "rev-parse", "--show-toplevel")
    except GitError:
        return Status.WARNING, f"{found}, but it does not read this folder as a repository"
    return Status.OK, found


def _grammars() -> _Result:
    if problems := grammar_problems():
        return Status.FAILED, f"{'; '.join(problems)}. Install codestrata again"
    return Status.OK, "all grammars load in the versions that this package needs"


def _config(root: Path, config: Path | None) -> _Result:
    try:
        load_config(root, path=config)
    except ConfigError as error:
        return Status.FAILED, str(error)
    if config or os.path.lexists(root / CONFIG_NAME):
        return Status.OK, f"{config or CONFIG_NAME} is valid"
    return Status.OK, f"there is no {CONFIG_NAME}, so the defaults count"


def _exceptions(root: Path, now: int) -> _Result:
    found = read_exceptions(root, now)
    if found.problems:
        return Status.FAILED, f"{FILE_NAME}: {'; '.join(found.problems)}"
    if not os.path.lexists(root / FILE_NAME):
        return Status.OK, f"there is no {FILE_NAME}, so nothing is excepted"
    states = [status_at(entry.record, now) for entry in found.entries]
    text = f"{FILE_NAME} is valid, entries: {len(states)}"
    if expired := states.count(ExceptionStatus.EXPIRED):
        return Status.WARNING, f"{text}, of which {expired} expired"
    return Status.OK, text


def _index(root: Path) -> _Result:
    place = root / INDEX_DIRECTORY
    if not os.access(place if place.exists() else root, os.W_OK):
        return Status.FAILED, f"{INDEX_DIRECTORY} cannot be written here"
    try:
        problem = index_problem(root)
    except IndexUnusableError as error:
        return Status.FAILED, str(error)
    if problem:
        return Status.WARNING, f"{problem.rstrip('.')}. The next assessment makes a new one"
    if not (place / INDEX_NAME).exists():
        return Status.OK, "there is none yet, the first assessment makes it"
    return Status.OK, f"{INDEX_DIRECTORY}/{INDEX_NAME} is sound, schema {SCHEMA_VERSION}"


def _mcp() -> _Result:
    hint = "pip install 'codestrata[mcp]'"
    try:
        import codestrata.mcp.server  # noqa: F401
    except ModuleNotFoundError as error:
        if (error.name or "").partition(".")[0] == "mcp":
            return Status.NOT_INSTALLED, f"optional, for coding agents: {hint}"
        return Status.WARNING, f"{error}: {hint}"
    except ImportError as error:
        return Status.WARNING, f"{error}: {hint}"
    return Status.OK, version("mcp")
