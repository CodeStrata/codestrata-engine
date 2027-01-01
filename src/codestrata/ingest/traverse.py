"""Walk a repository: which files it has, their language, role, size and SHA-256.

The repository is untrusted. Links are never followed, only regular files are opened,
and no more than the size limit is read from any file. The files must not change into
links while they are being read, so scan a checkout that nothing else writes to.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import stat
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from codestrata.config import IngestConfig
from codestrata.contracts import FileRecord, ParseStatus, RepoPath, Role
from codestrata.ingest.git import has_files, ignored

# Languages with a grammar and queries. Other names only label a file.
PARSED_LANGUAGES = frozenset({"csharp", "java", "javascript", "php", "python", "typescript"})
_LANGUAGES = {
    "c": "c h",
    "clojure": "clj cljc cljs",
    "cobol": "cbl cob",
    "cpp": "cc cpp cxx hh hpp hxx",
    "csharp": "cs",
    "css": "css less sass scss",
    "dart": "dart",
    "elixir": "ex exs",
    "erlang": "erl hrl",
    "fortran": "f90 f95",
    "fsharp": "fs fsx",
    "go": "go",
    "groovy": "gradle groovy",
    "haskell": "hs",
    "html": "htm html",
    "java": "java",
    "javascript": "cjs js jsx mjs",
    "julia": "jl",
    "kotlin": "kt kts",
    "lua": "lua",
    "objective-c": "m mm",
    "ocaml": "ml mli",
    "pascal": "pas",
    "perl": "pl pm",
    "php": "php phtml",
    "python": "py pyi pyw",
    "r": "r",
    "ruby": "rb",
    "rust": "rs",
    "scala": "scala",
    "shell": "bash ksh sh zsh",
    "solidity": "sol",
    "sql": "sql",
    "svelte": "svelte",
    "swift": "swift",
    "tcl": "tcl",
    "typescript": "cts mts ts tsx",
    "vbscript": "vbs",
    "visual-basic": "vb",
    "vue": "vue",
    "zig": "zig",
}
_LANGUAGE_BY_SUFFIX = {
    suffix: language for language, suffixes in _LANGUAGES.items() for suffix in suffixes.split()
}

PARSED_SUFFIXES = frozenset(
    s for s, name in _LANGUAGE_BY_SUFFIX.items() if name in PARSED_LANGUAGES
)

# Never entered: version control data, installed dependencies and tool caches.
SKIPPED_DIRECTORIES = frozenset(
    ".codestrata .eggs .git .gradle .hg .mypy_cache .next .nox .nuxt .pytest_cache .ruff_cache "
    ".svn .terraform .tox .venv __pycache__ bower_components node_modules site-packages "
    "venv".split()
)

_VENDOR = frozenset("extern external third-party third_party thirdparty vendor vendors".split())
# Build output, unless it is below a source directory: src/build/ is often real code.
_OUTPUT = frozenset("build dist obj out target".split())
_SOURCE = frozenset("app lib source src".split())
# `.output` is what Nuxt builds. It is code of others and of tools, also when it is in Git.
_GENERATED = frozenset("__generated__ .output autogen generated".split())
_GENERATED_NAME = re.compile(
    r"\.min\.(?:js|css|mjs)$|_pb2(?:_grpc)?\.pyi?$|_pb\.(?:js|d\.ts)$|\.pb\.go$"
    r"|\.(?:g|g\.i|designer|generated)\.cs$|\.(?:gen|generated)\.[a-z]+$",
    re.IGNORECASE,
)
_TEST = frozenset(
    "__fixtures__ __mocks__ __tests__ e2e examples fixture fixtures mock mocks samples spec "
    "specs test test-fixtures test_fixtures testdata testing tests".split()
)
# Case matters for the Java, C# and PHP names: `Latest.java` is not a test.
_TEST_NAME = re.compile(
    r"^test_[^/]*\.py$|_test\.(?:py|go)$|^conftest\.py$|\.(?:test|spec|cy)\.[cm]?[jt]sx?$"
    r"|(?:Test|Tests|TestCase|IT)\.(?:java|cs|php|kt)$"
)
# Test folders that are there to be read.
_SAMPLES = frozenset("examples samples".split())
_SAMPLE_FOLDER = re.compile(r"^(?:samples?[_-].+|.+[_-]samples?|demos?|docs_src|codefixes)$")
# Below it, Maven and Gradle have the code of the product, whatever a package is called.
_MAIN = "src/main/"
# A bundle is JavaScript or CSS with hundreds of letters in each line.
_BUNDLED = frozenset("cjs css js mjs".split())
_BUNDLE_BYTES = 5_000
_BUNDLE_LINE = 500
_BUNDLE_SHORT = 3
_DOC = frozenset("doc docs documentation".split())
_DOC_SUFFIXES = frozenset("adoc markdown md mdx rst txt".split())
_DOC_NAME = re.compile(r"^(?:authors|changelog|contributing|copying|licen[cs]e|notice|readme)\b")
_CONFIG_SUFFIXES = frozenset(
    "cfg conf config csproj editorconfig env hcl ini json json5 jsonc lock properties props sln "
    "targets tf tfvars toml xml yaml yml".split()
)
_CONFIG_NAME = re.compile(
    r"^(?:dockerfile|makefile|jenkinsfile|procfile|\.[a-z0-9_-]+(?:ignore|rc|attributes))\b"
    r"|^\.env\b|^cmakelists\.txt$|^(?:requirements|constraints)[^/]*\.txt$"
)
_CONFIG_SCRIPT = re.compile(r"\.config\.[cm]?[jt]s$")

# `.env.example` and the like, whose values are for people. `template.yaml` is what AWS SAM runs.
SAMPLE_FILE = re.compile(
    r"(?i)(?:^|[._-])(?:example|sample)s?(?:[._-]|$)|\.(?:template|dist|tmpl)$"
)
_WHY = {
    Role.VENDOR: (_VENDOR, "copied code"),
    Role.GENERATED: (_GENERATED | _OUTPUT, "generated code"),
    Role.TEST: (_TEST, "test code"),
    Role.DOC: (_DOC, "documentation"),
}

_REPO_PATH = TypeAdapter[str](RepoPath)
# O_NONBLOCK keeps a named pipe from blocking. Windows has neither flag.
_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)


@dataclass(frozen=True, slots=True)
class Skipped:
    """A path that is not in the index, and why. `path` is safe to print."""

    path: str
    reason: str


@dataclass(frozen=True, slots=True)
class Aside:
    """Why a file is not production code, and the folder that says so."""

    folder: str
    reason: str


@dataclass(frozen=True, slots=True)
class Walk:
    """The files of a repository, sorted by path.

    Files that still need parsing have status `unknown`. Dependency and cache
    directories, and paths the user excluded, are not reported as skipped.
    """

    files: tuple[FileRecord, ...]
    skipped: tuple[Skipped, ...]


def walk_repository(root: Path, config: IngestConfig, own: Collection[str] = ()) -> Walk:
    """`own` has paths that CodeStrata writes itself, which are no part of the repository.

    Neither are files that Git ignores. One that is in Git is read, whatever `.gitignore` says.
    """

    if not root.is_dir():
        raise NotADirectoryError(f"{root}: not a directory")
    excluded = _compile(config.exclude)
    skipped: list[Skipped] = []
    paths = sorted(
        path for path in _walk(root, excluded, skipped, ignored(root)) if path not in own
    )
    files = tuple(_record(root, path, config.max_file_bytes) for path in paths)
    return Walk(files, tuple(sorted(skipped, key=lambda item: item.path)))


def _walk(
    root: Path, excluded: re.Pattern[str] | None, skipped: list[Skipped], unwanted: Collection[str]
) -> Iterator[str]:
    pending = [""]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(root / directory) as entries:
                found = list(entries)
        except OSError as error:
            _skip(skipped, directory or ".", error.strerror or "cannot be read")
            continue
        # A Python environment can have any name. One that is in Git is code like all other.
        if directory and any(e.name == "pyvenv.cfg" for e in found):
            if not has_files(root, directory):
                continue
        for entry in found:
            path = f"{directory}/{entry.name}" if directory else entry.name
            try:
                mode = entry.stat(follow_symlinks=False).st_mode
            except OSError as error:
                _skip(skipped, path, error.strerror or "cannot be read")
                continue
            is_directory = stat.S_ISDIR(mode)
            # In a submodule or worktree, .git is a file.
            if entry.name == ".git" or (is_directory and entry.name in SKIPPED_DIRECTORIES):
                continue
            if path in unwanted or (excluded and excluded.match(path)):
                continue
            try:
                _REPO_PATH.validate_python(path)
            except ValidationError as error:
                _skip(skipped, path, "path " + error.errors()[0]["msg"].split(", ", 1)[-1])
                continue
            # A Windows junction looks like a directory but can lead out of the repository.
            if is_directory and not entry.is_junction():
                pending.append(path)
            elif stat.S_ISREG(mode):
                yield path
            else:
                _skip(skipped, path, "link or special file")


def _skip(skipped: list[Skipped], path: str, reason: str) -> None:
    # Undecodable bytes and control characters must not reach a terminal or a report.
    safe = path.encode("utf-8", "backslashreplace").decode("utf-8")
    safe = "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in safe)
    skipped.append(Skipped(safe, reason))


def _compile(patterns: Iterable[str]) -> re.Pattern[str] | None:
    """Match a path or any directory above it. `*` also matches `/`."""

    parts = []
    for pattern in patterns:
        # A leading **/ also matches at the root.
        name = pattern.strip("/").removeprefix("**/")
        prefix = "(?:.*/)?" if name != pattern.strip("/") else ""
        if name:
            parts.append(prefix + fnmatch.translate(name).removesuffix(r"\Z") + r"(?:/|\Z)")
    return re.compile("|".join(parts)) if parts else None


def _record(root: Path, path: str, max_bytes: int) -> FileRecord:
    content = read_file(root / path, max_bytes)
    language = detect_language(path)
    parsed = language in PARSED_LANGUAGES
    role = detect_role(path)
    if role is Role.PROD and content is not None and _is_bundle(path, content):
        role = Role.GENERATED
    return FileRecord(
        path=path,
        sha256="" if content is None else hashlib.sha256(content).hexdigest(),
        language=language,
        role=role,
        loc=0 if content is None else count_lines(content),
        parse_status=(
            ParseStatus.UNKNOWN if parsed or content is None else ParseStatus.UNSUPPORTED
        ),
    )


def read_file(path: Path, max_bytes: int) -> bytes | None:
    """The content, or None if it is unreadable, too large or not a regular file."""

    try:
        with open(os.open(path, _OPEN_FLAGS), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            content = handle.read(max_bytes + 1)
    except OSError:
        return None
    return None if len(content) > max_bytes else content


def count_lines(content: bytes) -> int:
    """Physical lines, or 0 for a binary file."""

    if is_binary(content):
        return 0
    return content.count(b"\n") + (not content.endswith(b"\n") and content != b"")


def decode(content: bytes) -> str:
    """The text of a file. PowerShell and other Windows tools write UTF-16 with a mark."""

    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return content.decode("utf-16", "replace")
    return content.decode("utf-8-sig", "replace")


def is_binary(content: bytes) -> bool:
    return b"\0" in content


def detect_language(path: str) -> str | None:
    name = path.rpartition("/")[2]
    return _LANGUAGE_BY_SUFFIX.get(_suffix(name))


def detect_role(path: str) -> Role:
    """The role of a file, from its path alone. The first match wins."""

    *directories, name = path.split("/")
    folders = [directory.lower() for directory in directories]
    if not _VENDOR.isdisjoint(folders):
        return Role.VENDOR
    if _is_generated(folders, name):
        return Role.GENERATED
    above = _above_main(folders)
    if not _TEST.isdisjoint(above) or (above == folders and _TEST_NAME.search(name)):
        return Role.TEST
    suffix, lower = _suffix(name), name.lower()
    is_code = suffix in _LANGUAGE_BY_SUFFIX
    if _CONFIG_SCRIPT.search(lower) or (not is_code and _CONFIG_NAME.search(lower)):
        return Role.CONFIG
    if not _DOC.isdisjoint(folders) or suffix in _DOC_SUFFIXES:
        return Role.DOC
    if not is_code and _DOC_NAME.match(lower):
        return Role.DOC
    if suffix in _CONFIG_SUFFIXES or ".github" in folders:
        return Role.CONFIG
    return Role.PROD


def _above_main(folders: list[str]) -> list[str]:
    """The folders whose names can make a test. Below `src/main/` they are names of packages."""

    place = f"/{'/'.join(folders)}/".find(f"/{_MAIN}")
    return folders if place < 0 else f"/{'/'.join(folders)}/"[:place].strip("/").split("/")


def set_aside(path: str, role: Role) -> Aside | None:
    """Which folder makes a file no production code, and what it is instead. None for production
    code, unless its folder is named like a sample."""

    *directories, name = path.split("/")
    folders = [directory.lower() for directory in directories]
    names, reason = _WHY.get(role, (frozenset(), ""))
    if role is Role.PROD or (role is Role.CONFIG and not reason):
        # `com.example` below `src/main/` is only the name of a package.
        found = [n for n, f in enumerate(_above_main(folders)) if _SAMPLE_FOLDER.match(f)]
        if not found and not (role is Role.CONFIG and SAMPLE_FILE.search(name)):
            return None
        reason = "sample code"
    else:
        found = [n for n, folder in enumerate(folders) if folder in names]
        if found and folders[found[0]] in _SAMPLES:
            reason = "sample code"
    last = found[0] + 1 if found else len(directories)
    return Aside("/".join(directories[:last]) + "/" if last else "", reason)


# Not the slashes of an address in a text.
_LINE_COMMENT = re.compile(rb"(?:^|(?<=[;\s]))//.*")


def _is_bundle(path: str, content: bytes) -> bool:
    if _suffix(path.rpartition("/")[2]) not in _BUNDLED or len(content) < _BUNDLE_BYTES:
        return False
    # The first comment names the license. Code of a person next to one long line is no bundle.
    text = re.sub(rb"\A\s*/\*.*?\*/", b"", content, count=1, flags=re.DOTALL)
    lines = [_LINE_COMMENT.sub(b"", _joined(line)).strip() for line in text.split(b"\n")]
    short = sum(0 < len(line) < _BUNDLE_LINE for line in lines)
    long = sum(len(line) for line in lines if len(line) >= _BUNDLE_LINE)
    return short <= _BUNDLE_SHORT and long >= _BUNDLE_BYTES * 9 // 10


def _joined(line: bytes) -> bytes:
    """One line without its comments, so that a comment makes no line long."""

    first, *others = line.split(b"/*")
    parts = [first]
    for other in others:
        _, end, rest = other.partition(b"*/")
        parts.append(rest if end else b"/*" + other)
    return b"".join(parts)


def _is_generated(folders: list[str], name: str) -> bool:
    if _GENERATED_NAME.search(name) or not _GENERATED.isdisjoint(folders):
        return True
    for folder in folders:
        if folder in _SOURCE:
            return False
        if folder in _OUTPUT:
            return True
    return False


def _suffix(name: str) -> str:
    return name.rpartition(".")[2].lower() if "." in name else ""
