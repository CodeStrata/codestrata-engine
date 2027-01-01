"""Run Git on an untrusted repository, only to read.

The settings and environment here keep the configuration of the repository from starting a program
or a download, and that of the user from changing the result.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from threading import Timer
from typing import IO

_TIMEOUT_SECONDS = 120.0
CHUNK = 1 << 16
_MAX_TOKEN = 1 << 20

_SETTINGS = {
    "core.attributesFile": "",
    "core.fsmonitor": "false",
    "core.quotePath": "false",
    "core.bigFileThreshold": "4m",  # Larger files count as binary.
    "diff.indentHeuristic": "true",
    "diff.renameLimit": "1000",
    "diff.suppressBlankEmpty": "false",
    "i18n.logOutputEncoding": "UTF-8",
    "log.showRoot": "true",
    "log.showSignature": "false",
    "mailmap.blob": "",
    "mailmap.file": "",
}
DIFF_OPTIONS = [
    "--no-ext-diff",
    "--no-textconv",
    "--no-color",
    "--diff-algorithm=myers",
    "--find-renames",
    f"-O{os.devnull}",
]


class GitError(RuntimeError):
    """Git is missing, refused the repository, failed or took too long."""


def tracked(root: Path, path: str) -> bool:
    """Whether Git has this file in its index, also in another spelling, which can be the same."""

    return bool(git_text(root, "ls-files", "--", f":(icase){path}"))


def ignored(root: Path) -> frozenset[str]:
    """Files and folders that Git ignores and does not have. None when `root` itself is ignored,
    or is not in a repository."""

    arguments = ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"]
    try:
        names = [os.fsdecode(name).removesuffix("/") for name in git_items(root, arguments)]
    except GitError:
        return frozenset()
    return frozenset() if "." in names else frozenset(names)


def has_files(root: Path, folder: str) -> bool:
    """Whether Git has a file below this folder in its index."""

    try:
        return bool(git_text(root, "ls-files", "--", f":(literal){folder}"))
    except GitError:
        return False


def git_text(root: Path, *arguments: str) -> str:
    with run_git(root, arguments) as output:
        return output.read(CHUNK).decode("utf-8", "replace").strip()


def git_items(root: Path, arguments: Sequence[str]) -> Iterator[bytes]:
    """The parts of the output that end with a NUL byte."""

    with run_git(root, arguments) as output:
        rest = b""
        while chunk := output.read(CHUNK):
            *parts, rest = (rest + chunk).split(b"\0")
            yield from parts
            if len(rest) > _MAX_TOKEN:
                raise GitError(f"git {arguments[0]} wrote a very long text")
        if rest:
            yield rest


def _program(root: Path) -> str:
    """The installed Git, and never a program with this name in the repository."""

    folders = [p for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(p)]
    program = shutil.which("git", path=os.pathsep.join(folders))
    if not program or not os.path.isabs(program):
        raise GitError("git is not installed")
    if Path(program).resolve().is_relative_to(root.resolve()):
        raise GitError("git is a file of the repository")
    return program


@contextmanager
def run_git(
    root: Path, arguments: Sequence[str], stdin: IO[bytes] | None = None
) -> Iterator[IO[bytes]]:
    """The output of Git. `stdin` must be a real file."""

    program = _program(root)
    settings = [part for item in _SETTINGS.items() for part in ("-c", "=".join(item))]
    # Variables such as GIT_DIR would point Git at another repository.
    environment = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    environment |= {
        "GIT_ALLOW_PROTOCOL": "none",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_GRAFT_FILE": os.devnull,
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    try:
        process = subprocess.Popen(
            [program, "--no-pager", *settings, *arguments],
            cwd=root,
            env=environment,
            stdin=stdin or subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError as error:
        raise GitError(f"cannot start git: {error.strerror}") from None
    timer = Timer(_TIMEOUT_SECONDS, process.kill)
    timer.start()
    try:
        assert process.stdout is not None
        with process.stdout as output:
            yield output
        code = process.wait()
    finally:
        timer.cancel()
        process.kill()
        process.wait()
    if code:
        raise GitError(f"git {arguments[0]} failed")
