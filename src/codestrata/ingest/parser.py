"""Parse files with Tree-sitter, in worker processes, into symbols and references.

Each language is described by the queries in `queries/`. They use these captures:

- `@def.<kind>` a definition, with its `@name` and, when it can run, its `@function`.
  Without a name it is a default export.
- `@ref.call`, `@ref.inherit` a use of `@name`, on `@receiver` when one is written.
- `@ref.import` binds `@name` of `@module` to `@alias`. Without a name it is the whole module.
  `@ref.default` imports the default export. `@ref.local` exports a name of this file.
  The module can also be the first of the `@arguments` of a call, or the one of the `@from`
  statement around it. `@ref.specifier` is an import inside such a statement, else local.
  `@ref.namespace` binds every name of `@module`. `@ref.file` includes the file `@module`.
  `@ref.new` is a constructor call that leaves out the type, as C# allows.
- `@ref.base` a base class. It only counts when no `@ref.inherit` can describe it.
- `@ref.other` calls any `@callee`. It only counts when no `@ref.call` can describe it.
- `@entrypoint`, `@export.here` mark the definition with this name node.
  `@export.hidden` undoes `@export.here`. `@export.name` marks the top-level definition with
  this text.
- `@scope` a package, a namespace or another named body. Its `@name` starts the qualified
  names inside it. `@scope.anonymous` is a class without a name, unless it is also `@named`.
- `@decision` adds a path, `@nest` a level of nesting unless it is also `@flat`.
- `@parameters` hide other names inside their function. Calling one is dynamic.
- `@text` is a string that documents the code. It is left out of the search for copies.
- `@comment` is not code. `@error` is a region that did not parse.
"""

from __future__ import annotations

import faulthandler
import hashlib
import logging
import multiprocessing
import os
import re
import sys
import time
import traceback
from bisect import bisect_left
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from functools import cache, partial
from importlib.metadata import PackageNotFoundError, requires, version
from pathlib import Path
from threading import Lock
from typing import Any

from tree_sitter import Language, Node, Parser, Query, QueryCursor, Tree

from codestrata import contracts
from codestrata.config import MAX_WORKERS, IngestConfig
from codestrata.contracts import (
    CONTROL,
    UNNAMED,
    UNNAMED_SCOPE,
    FileFacts,
    FileRecord,
    ParseStatus,
    Reference,
    ReferenceKind,
    Symbol,
    SymbolKind,
    mask_secrets,
    symbol_id,
)
from codestrata.ingest import metrics, traverse
from codestrata.ingest.traverse import count_lines, is_binary, read_file

_log = logging.getLogger(__name__)
_QUERIES = Path(__file__).parent / "queries"
_GRAMMARS: dict[str, tuple[str, ...]] = {
    "csharp": ("csharp",),
    "java": ("java",),
    "javascript": ("ecmascript", "javascript", "jsx"),
    "php": ("php",),
    "python": ("python",),
    "tsx": ("ecmascript", "typescript", "jsx"),
    "typescript": ("ecmascript", "typescript"),
}
_PACKAGES = (
    "tree-sitter",
    "tree-sitter-c-sharp",
    "tree-sitter-java",
    "tree-sitter-javascript",
    "tree-sitter-php",
    "tree-sitter-python",
    "tree-sitter-typescript",
)

# A chunk ends at either limit. Together with _MAX_FACTS this bounds the memory in use.
_CHUNK_FILES = 16
_CHUNK_BYTES = 512 * 1024
# A process that is stuck in native code ends itself this long after the parse timeout.
_GRACE_SECONDS = 30.0
_READ_BYTES = 64 * 1024
_SAFE_PATH = "PYTHONSAFEPATH"
_ENVIRONMENT = Lock()
# Hostile code can nest or chain names so that the stored text grows with the square of the
# file size. Facts beyond these limits are left out and the file is marked partial.
_MAX_SCOPES = 40
_MAX_NAME = 400
_MAX_FACTS = 50_000
_MAX_TEXT = 4_000_000
# Partial matches held at once. Large real files stay below 64.
_MAX_MATCHES = 1000
# Text that is not a string is only stored when it looks like this, which keeps comments and
# expressions out. Leading dots are relative in Python and mean a full name in PHP.
_DOTTED_NAME = re.compile(r"\.*[\w$@]+(?:\.[\w$@]+)*|\.+|\*")
# `#` only starts a private name here. In the other languages it can start a comment.
_PRIVATE_NAME = re.compile(r"\.*#?[\w$@]+(?:\.#?[\w$@]+)*|\.+|\*")
_ECMASCRIPT = frozenset({"javascript", "typescript"})
# How the languages write a member or a nested name.
_SEPARATOR = re.compile(r"\?->|->|::|\?\.|\\")
_COMMENTS = frozenset({"block_comment", "comment", "line_comment"})
_NOT_PARAMETERS = _COMMENTS | {
    "keyword_separator",
    "positional_separator",
    "receiver_parameter",
}
_STRINGS = frozenset({"encapsed_string", "string", "string_fragment", "string_content"})
# Callees that `@ref.call` and `@ref.import` patterns describe, and functions called in place.
_PLAIN_CALLEES = frozenset(
    "attribute generic_name identifier import member_access_expression member_expression name "
    "qualified_name super".split()
)
# In PHP, `($this->run)()` calls what a property holds, unlike `$this->run()`.
_PLAIN_PHP_CALLEES = frozenset({"name", "qualified_name"})
# Bases that `@ref.inherit` patterns describe, and arguments that are not a base.
_NOT_COMPUTED_BASES = frozenset(
    {"attribute", "identifier", "keyword_argument", "member_expression", "subscript"}
)
_WRAPPERS = frozenset(
    {"as_expression", "non_null_expression", "parenthesized_expression", "satisfies_expression"}
)
# Calls that choose their target at run time.
_DYNAMIC_FUNCTIONS = frozenset(
    "Function __import__ call_user_func call_user_func_array eval exec getattr setattr".split()
)
_REFLECTION = frozenset(
    "CreateInstance GetMethod Invoke forName getDeclaredMethod getMethod invoke newInstance".split()
)
_DYNAMIC_METHODS = {
    "csharp": _REFLECTION,
    "java": _REFLECTION,
    "php": _REFLECTION,
    "python": frozenset({"import_module"}),
}
# What can stand between a module and a definition that belongs to the module itself.
_MODULE_LEVEL = frozenset(
    {"ambient_declaration", "export_statement", "lexical_declaration", "variable_declaration"}
    | {"variable_declarator"}
)
_INLINE_FUNCTIONS = frozenset(
    "anonymous_class anonymous_function arrow_function class function_expression "
    "generator_function lambda lambda_expression".split()
)
# Only JavaScript and TypeScript have these. An arrow function keeps `this`.
_OWN_THIS = frozenset({"function_expression", "generator_function"})
_PARAMETER_NAMES = frozenset(
    {"identifier", "implicit_parameter", "shorthand_property_identifier_pattern"}
)
_REFERENCE_KINDS = {
    "ref.call": ReferenceKind.CALL,
    "ref.new": ReferenceKind.CALL,
    "ref.other": ReferenceKind.CALL,
    "ref.inherit": ReferenceKind.INHERIT,
    "ref.base": ReferenceKind.INHERIT,
}
_SINGLE_CAPTURES = frozenset(
    {"decision", "error", "from", "nest", "parameters", "scope", "scope.anonymous"}
)
# What only a completely parsed body tells.
_BODY_METRICS = ("cyclomatic", "nesting_depth", "bumps", "condition_operators")
_NEGATIONS = frozenset(
    {"not_operator", "parenthesized_expression", "prefix_unary_expression"}
    | {"unary_expression", "unary_op_expression"}
)
_BOOLEAN_OPERATIONS = frozenset({"binary_expression", "boolean_operator"})
_CALLABLE = frozenset({SymbolKind.FUNCTION, SymbolKind.METHOD})


def extractor_digest(config: IngestConfig) -> str:
    """Changes whenever the same file could give different facts or edges."""

    digest = hashlib.sha256()
    # Each version of Python has its own list of standard modules.
    digest.update(f"python {sys.version_info[0]}.{sys.version_info[1]}\n".encode())
    for package in _PACKAGES:
        digest.update(f"{package} {version(package)}\n".encode())
    # Not the timeout: it only decides which files are `unknown`, and those are always retried.
    digest.update(f"{config.max_file_bytes}\n".encode())
    modules = [Path(str(module.__file__)) for module in (contracts, metrics, traverse)]
    linker = [Path(__file__).with_name(name) for name in ("modules.py", "resolve.py")]
    for path in (Path(__file__), *modules, *linker, *sorted(_QUERIES.glob("*.scm"))):
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def worker_count(limit: int = MAX_WORKERS) -> int:
    return max(1, min(os.cpu_count() or 1, MAX_WORKERS, limit))


def parse_files(
    root: Path, files: Iterable[FileRecord], config: IngestConfig
) -> Iterator[FileFacts]:
    """Yield the facts of each file, in the given order.

    A file that crashes its worker gets status `unknown`; the others are not affected.
    Workers are new processes, so a script that calls this needs `if __name__ == "__main__"`.
    """

    function = partial(
        parse_file,
        str(root),
        max_bytes=config.max_file_bytes,
        timeout=config.parse_timeout_seconds,
    )
    yield from _run_isolated(
        function,
        _chunks(root, files),
        _unknown,
        workers=worker_count(config.max_workers),
        seconds=config.parse_timeout_seconds + _GRACE_SECONDS,
    )


def _chunks(root: Path, files: Iterable[FileRecord]) -> Iterator[tuple[FileRecord, ...]]:
    chunk: list[FileRecord] = []
    size = 0
    for file in files:
        chunk.append(file)
        with suppress(OSError):
            size += (root / file.path).lstat().st_size
        if len(chunk) == _CHUNK_FILES or size >= _CHUNK_BYTES:
            yield tuple(chunk)
            chunk, size = [], 0
    if chunk:
        yield tuple(chunk)


def _run_isolated[T, R](
    function: Callable[[T], R],
    chunks: Iterator[tuple[T, ...]],
    failed: Callable[[T], R],
    *,
    workers: int,
    seconds: float,
) -> Iterator[R]:
    """Map `function` over the items of `chunks` in processes, in order.

    An item gives `failed` when it stops its process, or takes longer than `seconds`.
    """

    chunk = next(chunks, None)
    while chunk is not None:
        # Only a few chunks are in flight, to bound memory and the work a crash repeats.
        window: deque[tuple[tuple[T, ...], Future[list[R]]]] = deque()
        pool = _new_pool(workers)
        try:
            while chunk is not None or window:
                while chunk is not None and len(window) < 2 * workers:
                    try:
                        future = _submit(pool, _run_chunk, function, chunk, seconds)
                    except BrokenProcessPool:
                        break
                    window.append((chunk, future))
                    chunk = next(chunks, None)
                if not window:
                    break
                try:
                    results = window[0][1].result()
                except ImportError:
                    raise
                except Exception:
                    # A stopped process, or for example no memory to send the results.
                    _log.warning("a group of files failed; retrying them one at a time")
                    break
                window.popleft()
                yield from results
        finally:
            pool.shutdown(cancel_futures=True)
        for suspects, _ in window:
            yield from _run_one_by_one(function, suspects, failed, seconds)


def _run_one_by_one[T, R](
    function: Callable[[T], R], items: Iterable[T], failed: Callable[[T], R], seconds: float
) -> Iterator[R]:
    pool = _new_pool(1)
    try:
        for item in items:
            try:
                (result,) = _submit(pool, _run_chunk, function, (item,), seconds).result()
            except BrokenProcessPool:
                pool.shutdown()
                pool = _working_pool()
                result = failed(item)
            except ImportError:
                raise
            except Exception:
                result = failed(item)
            yield result
    finally:
        pool.shutdown(cancel_futures=True)


def _new_pool(workers: int) -> ProcessPoolExecutor:
    # "spawn" behaves the same on every platform and is safe when the caller has threads.
    with _safe_imports():
        return ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"))


def _submit[**P, R](
    pool: ProcessPoolExecutor, function: Callable[P, R], *args: P.args, **kwargs: P.kwargs
) -> Future[R]:
    with _safe_imports():  # this can start a process
        return pool.submit(function, *args, **kwargs)


@contextmanager
def _safe_imports() -> Iterator[None]:
    """Keep new processes from importing modules from the current directory.

    It is often the scanned repository, whose `multiprocessing.py` would run otherwise.
    """

    if sys.flags.ignore_environment and not sys.flags.safe_path:
        raise RuntimeError("Python ignores PYTHONSAFEPATH here; start it with -P or without -E")
    # All threads share the environment. Without the lock, one could take the setting away while
    # another one starts a process.
    with _ENVIRONMENT:
        before = os.environ.get(_SAFE_PATH)
        os.environ[_SAFE_PATH] = "1"
        try:
            yield
        finally:
            if before is None:
                del os.environ[_SAFE_PATH]
            else:
                os.environ[_SAFE_PATH] = before


def _working_pool() -> ProcessPoolExecutor:
    for _ in range(3):
        pool = _new_pool(1)
        try:
            _submit(pool, int).result()
            return pool
        except BrokenProcessPool:
            pool.shutdown()
    raise RuntimeError(
        "cannot start parser processes; if a script called CodeStrata, "
        'put the call under `if __name__ == "__main__":`'
    )


def _run_chunk[T, R](function: Callable[[T], R], chunk: tuple[T, ...], seconds: float) -> list[R]:
    results = []
    with open(os.devnull, "w") as nowhere:
        for item in chunk:
            # This timer runs in its own thread, so it also ends a process stuck in native code.
            faulthandler.dump_traceback_later(seconds, exit=True, file=nowhere)
            try:
                results.append(function(item))
            finally:
                faulthandler.cancel_dump_traceback_later()
    return results


def _unknown(file: FileRecord) -> FileFacts:
    fields = file.model_dump() | {"parse_status": ParseStatus.UNKNOWN, "nloc": None}
    return FileFacts(file=FileRecord(**fields))


def parse_file(root: str, file: FileRecord, *, max_bytes: int, timeout: float) -> FileFacts:
    """Parse one file in this process. It is read again, so the hash fits the facts."""

    content = read_file(Path(root, file.path), max_bytes)
    if content is None:
        fields = file.model_dump() | {"sha256": "", "loc": 0}
        return _unknown(FileRecord(**fields))
    fields = file.model_dump() | {
        "sha256": hashlib.sha256(content).hexdigest(),
        "loc": count_lines(content),
    }
    read = FileRecord(**fields)
    if is_binary(content):
        return _unknown(read)
    try:
        return _extract(read, content, time.monotonic() + timeout)
    except TimeoutError:
        _warn(f"{file.path}: parsing took longer than {timeout} seconds")
    except ValueError as error:
        _warn(f"{file.path}: {error}")
    except ImportError:
        # Without a grammar, every file would be unknown, and no rule would find anything.
        raise
    except Exception:
        # One strange file must not end the run. It stays visible as unknown.
        _warn(f"{file.path}: cannot be parsed\n{traceback.format_exc()}")
    return _unknown(read)


def _warn(text: str) -> None:
    """Names and texts of a repository can hold credentials and commands for a terminal or CI."""

    lines = (CONTROL.sub("?", mask_secrets(line)) for line in text.split("\n"))
    _log.warning("%s", "\n".join(lines).replace("##[", "## ["))


def _load(name: str) -> object:
    """Imported here and not above, so that `codestrata doctor` can say which one is missing."""

    match name:
        case "csharp":
            import tree_sitter_c_sharp

            return tree_sitter_c_sharp.language()
        case "java":
            import tree_sitter_java

            return tree_sitter_java.language()
        case "javascript":
            import tree_sitter_javascript

            return tree_sitter_javascript.language()
        case "php":
            import tree_sitter_php

            return tree_sitter_php.language_php()
        case "python":
            import tree_sitter_python

            return tree_sitter_python.language()
        case "tsx":
            import tree_sitter_typescript

            return tree_sitter_typescript.language_tsx()
        case _:
            import tree_sitter_typescript

            return tree_sitter_typescript.language_typescript()


@cache
def _grammar(name: str) -> tuple[Language, Query]:
    source = "\n".join(
        (_QUERIES / f"{file}.scm").read_text(encoding="utf-8") for file in _GRAMMARS[name]
    )
    try:
        language = Language(_load(name))
        return language, Query(language, source)
    except Exception as error:  # the parser library raises errors of several kinds
        raise ImportError(f"the grammar for {name} does not load: {error}") from error


def grammar_problems() -> list[str]:
    """Which grammars are missing, have another version than this package needs, or do not load."""

    pinned = dict(
        name.split("==") for name in requires("codestrata") or () if name.startswith("tree-sitter")
    )
    problems = []
    for package in _PACKAGES:
        try:
            found = version(package)
        except PackageNotFoundError:
            problems.append(f"{package} is not installed")
            continue
        if found != pinned.get(package, found):
            problems.append(f"{package} is {found}, not {pinned[package]}")
    for name in _GRAMMARS:
        try:
            _grammar(name)
        except ImportError as error:
            problems.append(str(error))
    return problems


@dataclass(slots=True)
class _Event:
    """A capture with a position. Sorting gives outer nodes before the nodes inside them."""

    start: int
    end: int
    type: str
    node: Node
    captures: dict[str, list[Node]]


@dataclass(slots=True)
class _Scope:
    """A definition that contains the current position."""

    end: int
    symbol: int | None  # position in `_Extraction.symbols`; a namespace has none
    qualname: str
    kind: SymbolKind | None
    fields: dict[str, Any] = field(default_factory=dict)
    is_anonymous: bool = False
    receiver: frozenset[str] = frozenset()  # the first parameter of a Python method
    has_metrics: bool = False
    nests: list[int] = field(default_factory=list)
    # How many operators a condition has so far, by the position of its parts.
    conditions: dict[tuple[int, int], list[int]] = field(default_factory=dict)
    is_bump: bool = False  # whether the present outermost nest is counted as a bump


def _extract(file: FileRecord, source: bytes, deadline: float) -> FileFacts:
    assert file.language is not None
    is_tsx = file.path.lower().endswith(".tsx")
    language, query = _grammar("tsx" if is_tsx else file.language)
    tree = _parse(language, source, deadline)
    extraction = _Extraction(file, source, deadline)
    symbols, references = extraction.run(matches(query, tree, deadline))
    partial_facts = tree.root_node.has_error or extraction.incomplete
    status = ParseStatus.PARTIAL if partial_facts else ParseStatus.OK
    fields = file.model_dump() | {"nloc": extraction.nloc, "parse_status": status}
    fields["loose_branches"] = extraction.loose_branches
    return FileFacts(
        file=FileRecord(**fields),
        symbols=symbols,
        references=references,
        code_lines=extraction.code_lines,
    )


def language_of(name: str) -> Language:
    return _grammar(name)[0]


def parse_source(name: str, source: bytes, deadline: float) -> Tree:
    """Parse in this process. Only for content that a parser process has survived before."""

    return _parse(language_of(name), source, deadline)


def _parse(language: Language, source: bytes, deadline: float) -> Tree:
    parser = Parser(language)
    try:
        # Only this form of `parse` can be stopped.
        tree = parser.parse(
            lambda offset, _: source[offset : offset + _READ_BYTES],
            progress_callback=lambda _offset, _error: time.monotonic() > deadline,
        )
    except ValueError:
        # Tree-sitter reports a halted parse as "Parsing failed".
        raise TimeoutError from None
    # Queries are more than ten times faster on a tree that holds the bytes. This call takes
    # over the nodes of the first tree. Only after syntax errors does it parse again, which takes
    # as long as the first time, so the deadline bounds that too.
    return parser.parse(source, tree)


def matches(query: Query, tree: Tree, deadline: float) -> list[tuple[int, dict[str, list[Node]]]]:
    expired = False

    def check(_: int) -> bool:
        nonlocal expired
        expired = time.monotonic() > deadline
        return expired

    cursor = QueryCursor(query, match_limit=_MAX_MATCHES)
    matches = cursor.matches(tree.root_node, progress_callback=check)
    if expired:
        raise TimeoutError
    if cursor.did_exceed_match_limit:
        # Tree-sitter dropped matches, so every count could be too low.
        raise ValueError("too deeply nested")
    return matches


class _Extraction:
    """Turns the matches of one file into symbols and references, in one pass over them."""

    def __init__(self, file: FileRecord, source: bytes, deadline: float) -> None:
        self.file = file
        self.source = source
        self.deadline = deadline
        self.symbols: list[dict[str, Any]] = []
        self.references: list[dict[str, Any]] = []
        self.incomplete = False
        self.nloc = 0
        self.loose_branches = 0
        self.code_lines = b""
        self._scopes: list[_Scope] = []
        self._from: _Event | None = None
        # End, parameter names, and whether `this` changes inside.
        self._closures: list[tuple[int, frozenset[str], bool]] = []
        self._namespace = ""
        self._nodes: list[Node] = []  # of each symbol
        self._owners: list[int | None] = []  # the class of each method
        self._unpacked: list[tuple[int, frozenset[bytes]]] = []  # by position
        self._text_size = 0
        # Start offsets of marked name nodes, by capture name.
        self._marks: dict[str, set[int]] = {}
        self._exported_names: set[str] = set()

    def run(
        self, matches: list[tuple[int, dict[str, list[Node]]]]
    ) -> tuple[tuple[Symbol, ...], tuple[Reference, ...]]:
        skip_until = 0
        for event in self._events(matches):
            self._check_time()
            if event.start < skip_until:
                continue
            is_full = len(self.symbols) + len(self.references) >= _MAX_FACTS
            if is_full or self._text_size > _MAX_TEXT:
                self._stop()
                break
            while self._scopes and self._scopes[-1].end <= event.start:
                self._scopes.pop()
            while self._closures and self._closures[-1][0] <= event.start:
                self._closures.pop()
            if event.type == "error":
                # Names inside a region that did not parse would be guesses.
                skip_until = event.end
            elif event.type.startswith("def."):
                if not self._define(event):
                    # Its calls and branches must not be counted for the enclosing function.
                    self.incomplete = True
                    skip_until = event.end
            elif event.type.startswith("ref."):
                self._refer(event)
            elif event.type == "parameters":
                function = event.node.parent
                end = function.end_byte if function else event.end
                rebinds = function is not None and function.type in _OWN_THIS
                self._closures.append((end, self._parameter_names(event.node), rebinds))
            elif event.type == "from":
                self._from = event
            elif event.type.startswith("scope"):
                skip_until = self._enter_namespace(event)
            else:
                self._measure(event)
        return self._finish()

    def _check_time(self) -> None:
        if time.monotonic() > self.deadline:
            raise TimeoutError

    def _stop(self) -> None:
        self.incomplete = True
        for scope in self._scopes:
            if scope.has_metrics and scope.symbol is not None:
                self.symbols[scope.symbol] |= dict.fromkeys(_BODY_METRICS)

    def _events(self, matches: list[tuple[int, dict[str, list[Node]]]]) -> list[_Event]:
        definitions: dict[int, _Event] = {}
        others: dict[tuple[int, int, str, int], _Event] = {}
        comments: dict[int, int] = {}
        texts: dict[int, int] = {}
        # Nodes that another capture describes better.
        described: dict[str, set[tuple[int, int]]] = {"nest": set(), "scope.anonymous": set()}
        for _, captures in matches:
            self._check_time()
            for capture, nodes in captures.items():
                for node in nodes:
                    start, end = node.start_byte, node.end_byte
                    if capture.startswith("def."):
                        event = _Event(start, end, capture, node, captures)
                        name = captures.get("name")
                        key = name[0].start_byte if name else start
                        if key not in definitions or _rank(event) > _rank(definitions[key]):
                            definitions[key] = event
                    elif capture.startswith("ref.") or capture in _SINGLE_CAPTURES:
                        # Two patterns can match one node, such as an import and its alias.
                        extra = len(captures) if capture.startswith("ref.") else 0
                        others[start, end, capture, extra] = _Event(
                            start, end, capture, node, captures
                        )
                    elif capture == "comment":
                        comments[start] = end
                    elif capture == "text":
                        texts[start] = end
                    elif capture == "unpacked":
                        self._unpacked.append((start, metrics.unpacked_names(node)))
                    elif capture == "flat":
                        described["nest"].add((start, end))
                    elif capture == "named":
                        described["scope.anonymous"].add((start, end))
                    elif capture == "export.name":
                        self._exported_names.add(self._text(node))
                    elif capture in {"entrypoint", "export.here", "export.hidden"}:
                        self._marks.setdefault(capture, set()).add(start)
        self.nloc = _count_code_lines(self.source, sorted(comments.items()))
        self.code_lines = metrics.code_lines(self.source, sorted((comments | texts).items()))
        events = list(definitions.values()) + [
            event
            for event in others.values()
            if (event.start, event.end) not in described.get(event.type, ())
        ]
        # An outer node comes first; at the same node, an error, then the definition.
        order = {"error": 0, "from": 1, "scope": 1, "def": 1, "ref": 2}
        events.sort(key=lambda e: (e.start, -e.end, order.get(e.type.split(".")[0], 3), e.type))
        return events

    def _enter_namespace(self, event: _Event) -> int:
        """Returns where to continue: after the namespace, when it is beyond a limit."""

        is_anonymous = event.type == "scope.anonymous"
        name = UNNAMED_SCOPE if is_anonymous else self._name(event.captures["name"][0]) or ""
        parent = self._parent()
        qualname = f"{parent.qualname}.{name}" if parent else name
        has_end = (
            is_anonymous
            or event.node.type == "file_scoped_namespace_declaration"
            or event.node.child_by_field_name("body") is not None
        )
        if not name or len(qualname) > 4 * _MAX_NAME or len(self._scopes) >= _MAX_SCOPES:
            self.incomplete = True
            return event.end if has_end else len(self.source)
        if has_end:
            self._scopes.append(_Scope(event.end, None, qualname, None, is_anonymous=is_anonymous))
        else:
            self._namespace = qualname  # until the next one
        has_types = self.file.language not in _ECMASCRIPT and event.node.type != "enum_constant"
        if has_types and not is_anonymous:
            self._add_reference(event, ReferenceKind.IMPORT, "*", qualname, "*")
        return event.start

    def _define(self, event: _Event) -> bool:
        """Add a definition. False when it is beyond a limit."""

        nodes = event.captures.get("name")
        name = self._name(nodes[0]) if nodes else "default"
        if name and event.node.type == "destructor_declaration":
            name = f"~{name}"
        parent = self._parent()
        kind = SymbolKind(event.type.removeprefix("def."))
        is_full = len(self._scopes) >= _MAX_SCOPES
        if name is None or (is_full and kind is not SymbolKind.EXPORT):
            return False
        in_class = parent and parent.kind in {SymbolKind.CLASS, SymbolKind.INTERFACE}
        if kind is SymbolKind.FUNCTION and in_class:
            kind = SymbolKind.METHOD
        prefix = parent.qualname if parent else self._namespace
        qualname = f"{prefix}.{name}" if prefix else name
        if len(qualname) > 4 * _MAX_NAME:
            return False
        start = nodes[0].start_byte if nodes else -1
        fields: dict[str, Any] = {
            "path": self.file.path,
            "kind": kind,
            "name": name,
            "qualname": qualname,
            "line_start": event.node.start_point.row + 1,
            "line_end": event.node.end_point.row + 1,
            "is_entrypoint": start in self._marks.get("entrypoint", ()),
            "is_exported": kind is SymbolKind.EXPORT
            or not nodes
            or (
                start in self._marks.get("export.here", ())
                and start not in self._marks.get("export.hidden", ())
            ),
        }
        scope = _Scope(event.end, len(self.symbols), qualname, kind, fields)
        if function := event.captures.get("function"):
            fields["params"] = self._count_parameters(function[0], kind)
            fields["primitive_params"] = self._count_primitives(function[0])
            if self.file.language == "python" and kind is SymbolKind.METHOD:
                scope.receiver = self._first_parameter(function[0])
            # A body with a syntax error has no trustworthy complexity.
            bodies = map(function[0].child_by_field_name, ("body", "accessors", "value"))
            if any(bodies) and not function[0].has_error:
                scope.has_metrics = True
                fields |= {"cyclomatic": 1, "nesting_depth": 0}
                fields |= {"bumps": 0, "condition_operators": 0}
        self.symbols.append(fields)
        self._nodes.append(event.node)
        self._owners.append(parent.symbol if parent and kind is SymbolKind.METHOD else None)
        # The text of a symbol is stored in its id, its name and the search table.
        self._text_size += 3 * len(qualname) + len(self.file.path)
        # Generated code has long chains such as `exports.a = exports.b = undefined`.
        if not is_full:
            self._scopes.append(scope)
        return True

    def _parent(self) -> _Scope | None:
        return next((s for s in reversed(self._scopes) if s.kind is not SymbolKind.EXPORT), None)

    def _count_parameters(self, function: Node, kind: SymbolKind) -> int:
        if function.child_by_field_name("parameter"):
            return 1  # x => x
        parameters = function.child_by_field_name("parameters")
        if parameters is None:
            return 0
        nodes = [n for n in parameters.named_children if n.type not in _NOT_PARAMETERS]
        if self.file.language == "csharp":
            # `params int[] rest` is not a node of its own in this grammar.
            has_rest = any(n.type == "params" for n in parameters.children)
            return sum(n.type == "parameter" for n in nodes) + has_rest
        if self.file.language == "python" and kind is SymbolKind.METHOD and nodes:
            first = self._text(nodes[0]) if nodes[0].type == "identifier" else ""
            return len(nodes) - (first in {"self", "cls"})
        return len(nodes)

    def _count_primitives(self, function: Node) -> int:
        parameters = function.child_by_field_name("parameters")
        types = (
            [n.child_by_field_name("type") for n in parameters.named_children] if parameters else []
        )
        return sum(
            node is not None
            and node.end_byte - node.start_byte < _MAX_NAME
            and metrics.is_primitive(self._text(node))
            for node in types
        )

    def _first_parameter(self, function: Node) -> frozenset[str]:
        parameters = function.child_by_field_name("parameters")
        nodes = parameters.named_children if parameters else []
        first = next((n for n in nodes if n.type not in _COMMENTS), None)
        return self._parameter_names(first) if first else frozenset()

    def _is_own_class_unknown(self, event: _Event, qualifier: str | None) -> bool:
        """Whether a name that means the class around a call means something else here."""

        first = qualifier.partition(".")[0] if qualifier else None
        is_unnamed = bool(self._scopes) and self._scopes[-1].symbol is None
        if self.file.language == "python":
            # `self` and `cls` are only names. The first parameter of the method is the object.
            if first not in {"self", "cls"}:
                return False
            method = next((s for s in reversed(self._scopes) if s.kind is SymbolKind.METHOD), None)
            return (
                method is None
                or first not in method.receiver
                or any(end < method.end and first in names for end, names, _ in self._closures)
            )
        if self.file.language == "java":
            # The body of an unnamed class: `new ArrayList<>() {{ add(1); }}`.
            is_member = event.node.type == "method_invocation" and qualifier is None
            return is_unnamed and (is_member or first in {"this", "super"})
        if self.file.language not in _ECMASCRIPT or first not in {"this", "super"}:
            return False
        # In `on("end", function () { this.close(); })`, the caller chooses `this`.
        end = self._scopes[-1].end if self._scopes else 0
        rebinds = any(rebinds and closure < end for closure, _, rebinds in self._closures)
        return is_unnamed or (first == "this" and rebinds)

    def _parameter_names(self, parameters: Node) -> frozenset[str]:
        names: set[str] = set()
        pending = [parameters]
        while pending:
            node = pending.pop()
            if node.type in _PARAMETER_NAMES:
                names.add(self._text(node))
                continue
            for position, child in enumerate(node.named_children):
                part = node.field_name_for_named_child(position)
                is_default = part == "right" or (part == "value" and node.type != "pair_pattern")
                if part != "type" and not is_default:
                    pending.append(child)
        return frozenset(names)

    def _refer(self, event: _Event) -> None:
        captures = event.captures
        nodes = {name: found[0] for name, found in captures.items()}
        name_node, receiver = nodes.get("name"), nodes.get("receiver")
        is_dynamic = False
        plain = _PLAIN_PHP_CALLEES if self.file.language == "php" else _PLAIN_CALLEES
        if event.type == "ref.base":
            base = _unwrap(event.node)
            if event.node.type in _NOT_COMPUTED_BASES | _COMMENTS:
                return
            name_node = base if base.type == "identifier" else None
            is_dynamic = name_node is None
        elif event.type == "ref.other":
            callee = _unwrap(nodes["callee"])
            if callee == nodes["callee"] and callee.type in plain:
                return
            if callee.type in _INLINE_FUNCTIONS:
                return
            if callee.type in {"identifier", "name"}:
                name_node = callee
            elif callee.type in plain:
                # As in `(0, module.run)()`, which transpilers write.
                for part in ("property", "attribute", "name"):
                    name_node = name_node or callee.child_by_field_name(part)
                for part in ("object", "expression"):
                    receiver = receiver or callee.child_by_field_name(part)
            elif callee.type == "member_binding_expression":
                name_node = _plain_name(callee.child_by_field_name("name"))  # `shop?.Open()`
            is_dynamic = name_node is None
        elif event.type == "ref.new":
            name_node, receiver = _declared_type(event.node)
            is_dynamic = name_node is None

        name: str | None = "default" if event.type == "ref.default" else "*"
        if is_dynamic:
            name, receiver = UNNAMED, None
        elif name_node:
            name = self._name(name_node)
        qualifier = self._receiver(receiver) if receiver else None
        if self._is_own_class_unknown(event, qualifier):
            is_java = self.file.language == "java"
            qualifier = UNNAMED_SCOPE if is_java and qualifier is None else UNNAMED
        if name_node and self.file.language == "php":
            qualifier = qualifier or self._php_qualifier(name_node)
        if event.type == "ref.other" and nodes["callee"].type == "member_binding_expression":
            qualifier = UNNAMED
        if _REFERENCE_KINDS.get(event.type) is ReferenceKind.CALL:
            # `pattern.exec(text)` is an ordinary method, unlike `exec(text)`.
            is_function = name in _DYNAMIC_FUNCTIONS and qualifier in {None, "."}
            is_method = name in _DYNAMIC_METHODS.get(self.file.language or "", ())
            is_parameter = qualifier is None and any(
                name in names for _, names, _ in self._closures
            )
            is_dynamic = is_dynamic or is_function or is_method or is_parameter
        module = nodes.get("module")
        is_local = event.type == "ref.local"
        if self._from and event.end <= self._from.end and "module" not in nodes:
            module = self._from.captures["module"][0]
        elif event.type == "ref.specifier":
            is_local = True
        if arguments := nodes.get("arguments"):
            module = next((n for n in arguments.named_children if n.type not in _COMMENTS), None)
            if module is None:
                return
        if module and not is_local:
            is_file = event.type == "ref.file"
            qualifier = self._included_file(module) if is_file else self._module(module)
            is_dynamic = qualifier == UNNAMED
        alias = self._name(nodes["alias"]) if "alias" in nodes else None
        if event.type == "ref.namespace":
            alias = "*"
        if name is None or (module and qualifier is None) or ("alias" in nodes and alias is None):
            self.incomplete = True
            return
        kind = _REFERENCE_KINDS.get(event.type, ReferenceKind.IMPORT)
        self._add_reference(event, kind, name, qualifier, alias, is_dynamic)

    def _add_reference(
        self,
        event: _Event,
        kind: ReferenceKind,
        name: str,
        qualifier: str | None,
        alias: str | None,
        is_dynamic: bool = False,
    ) -> None:
        symbol = next((s.symbol for s in reversed(self._scopes) if s.symbol is not None), None)
        if kind is ReferenceKind.INHERIT and self._scopes[-1:] and self._scopes[-1].is_anonymous:
            symbol = None  # A function does not inherit what a class inside it does.
        self._text_size += len(name) + len(qualifier or "") + len(alias or "")
        self.references.append(
            {
                "symbol": symbol,
                "kind": kind,
                "name": name,
                "qualifier": qualifier,
                "alias": alias,
                "line": event.node.start_point.row + 1,
                "is_dynamic": is_dynamic,
            }
        )

    def _measure(self, event: _Event) -> None:
        scope = next((s for s in reversed(self._scopes) if s.kind in _CALLABLE), None)
        if scope is None:
            self.loose_branches += event.type == "decision"
        if scope is None or not scope.has_metrics:
            return
        if event.type == "decision":
            scope.fields["cyclomatic"] += 1
            if event.node.type in _BOOLEAN_OPERATIONS and not _is_fallback(event.node):
                # Only an operand of the outer operator belongs to the same condition, and not
                # what stands in a call or a function inside it.
                count = scope.conditions.get((event.start, event.end)) or [0]
                count[0] += 1
                for side in ("left", "right"):
                    if operand := event.node.child_by_field_name(side):
                        operand = _operand(operand)
                        scope.conditions[operand.start_byte, operand.end_byte] = count
                known = scope.fields["condition_operators"]
                scope.fields["condition_operators"] = max(known, count[0])
            return
        while scope.nests and scope.nests[-1] <= event.start:
            scope.nests.pop()
        scope.is_bump = scope.is_bump and bool(scope.nests)
        scope.nests.append(event.end)
        if len(scope.nests) == 2 and not scope.is_bump:
            scope.fields["bumps"] += 1
            scope.is_bump = True
        scope.fields["nesting_depth"] = max(scope.fields["nesting_depth"], len(scope.nests))

    def _finish(self) -> tuple[tuple[Symbol, ...], tuple[Reference, ...]]:
        path = self.file.path
        local = [
            item
            for item in self.references
            if item["kind"] is ReferenceKind.IMPORT and item["qualifier"] is None
        ]
        self._exported_names |= {item["name"] for item in local}
        defined: set[str] = set()
        for symbol, node in zip(self.symbols, self._nodes, strict=True):
            self._check_time()
            if symbol["qualname"] in self._exported_names and _is_module_level(symbol, node):
                symbol["is_exported"] = True
                defined.add(symbol["qualname"])
        repeats: set[int] = set()
        for item in local:
            position = item["symbol"]
            # `export { run }` only marks the `run` of this file.
            if position is not None and item["name"] in defined:
                symbol = self.symbols[position]
                if (symbol["kind"], symbol["qualname"]) == (SymbolKind.EXPORT, item["name"]):
                    repeats.add(position)
        self._measure_cohesion()
        occurrences: Counter[str] = Counter()
        ids: list[str | None] = []
        symbols = []
        for position, fields in enumerate(self.symbols):
            if position in repeats:
                ids.append(None)
                continue
            qualname = fields["qualname"]
            occurrences[qualname] += 1
            identifier = symbol_id(path, qualname, occurrences[qualname])
            ids.append(identifier)
            symbols.append(Symbol(id=identifier, **fields))
        references: list[Reference] = []
        for item in self.references:
            position = item.pop("symbol")
            source = path if position is None else ids[position]
            if source is not None:
                references.append(Reference(path=path, ord=len(references), src_id=source, **item))
        return tuple(symbols), tuple(references)

    def _measure_cohesion(self) -> None:
        methods: dict[int, list[tuple[str, bytes, frozenset[bytes]]]] = {}
        self._unpacked.sort(key=lambda item: item[0])
        for symbol, node, owner in zip(self.symbols, self._nodes, self._owners, strict=True):
            if owner is not None and self.symbols[owner]["kind"] is SymbolKind.CLASS:
                text = self.source[node.start_byte : node.end_byte]
                first, last = (
                    bisect_left(self._unpacked, offset, key=lambda item: item[0])
                    for offset in (node.start_byte, node.end_byte)
                )
                unpacked = frozenset[bytes]().union(*(n for _, n in self._unpacked[first:last]))
                methods.setdefault(owner, []).append((symbol["name"], text, unpacked))
        language = self.file.language or ""
        for owner, found in methods.items():
            self._check_time()
            node = self._nodes[owner]
            if not node.has_error and not self.incomplete:
                fields = metrics.field_names(language, node)
                name = self.symbols[owner]["name"]
                self.symbols[owner]["lcom4"] = metrics.lcom4(language, name, found, fields)

    def _text(self, node: Node) -> str:
        return self.source[node.start_byte : node.end_byte].decode("utf-8", "replace")

    def _name(self, node: Node) -> str | None:
        if not 0 < node.end_byte - node.start_byte <= _MAX_NAME:
            return None
        text = self._text(node)
        # Unlike an identifier, a string can hold a credential.
        if node.type in _STRINGS:
            text = mask_secrets(text)
        else:
            text = _SEPARATOR.sub(".", "".join(text.split()))
            if not self._is_dotted(text):
                return None
        return None if CONTROL.search(text) else text or None

    def _module(self, node: Node) -> str | None:
        """A module name, or the text of a string. UNNAMED when it is not a plain string."""

        language = self.file.language
        if language not in _ECMASCRIPT:
            name = self._name(node)
            if name and language == "csharp":
                name = name.removeprefix("global.")
            group = self._from if self._from and node.end_byte <= self._from.end else None
            if group and name and node != group.captures["module"][0]:
                prefix = self._name(group.captures["module"][0])
                return f"{prefix}.{name}" if prefix else None  # use A\{B\C};
            return name
        parts = node.named_children
        if node.type not in {"string", "template_string"} or len(parts) != 1:
            return UNNAMED
        return self._name(parts[0]) if parts[0].type == "string_fragment" else UNNAMED

    def _included_file(self, node: Node) -> str | None:
        """`/b.php` for `__DIR__ . "/b.php"`, relative to the directory of this file."""

        node = _unwrap(node)
        left, right = (node.child_by_field_name(side) for side in ("left", "right"))
        if left and right and self._text(left) == "__DIR__":
            node = right
        parts = node.named_children
        if node.type not in {"string", "encapsed_string"} or len(parts) != 1:
            return UNNAMED
        return self._name(parts[0]) if parts[0].type == "string_content" else UNNAMED

    def _php_qualifier(self, name: Node) -> str | None:
        """`.A.B` for `\\A\\B\\run`, `A` for `A\\run` and `.` for `\\run`.

        A leading dot means that the name is complete.
        """

        if name.parent is None or name.parent.type != "qualified_name":
            return None
        text = self._dotted(name.parent.start_byte, name.start_byte)
        return text if text == "." else text.removesuffix(".") or None

    def _receiver(self, node: Node) -> str:
        text = self._dotted(node.start_byte, node.end_byte)
        if self.file.language == "csharp":
            if text.startswith("."):
                return UNNAMED  # `.Customer` in `order?.Customer.Save()` has lost its beginning.
            if text == "global" or text.startswith("global."):
                return text.removeprefix("global") or "."  # complete, as in PHP
        return text

    def _dotted(self, start: int, end: int) -> str:
        if end - start > _MAX_NAME:
            return UNNAMED
        text = self.source[start:end].decode("utf-8", "replace").replace("!", "")
        text = _SEPARATOR.sub(".", "".join(text.split()))
        is_name = text == "super()" or self._is_dotted(text.removesuffix(".") or ".")
        return text if is_name else UNNAMED

    def _is_dotted(self, text: str) -> bool:
        pattern = _PRIVATE_NAME if self.file.language in _ECMASCRIPT else _DOTTED_NAME
        return pattern.fullmatch(text) is not None


def _operand(node: Node) -> Node:
    """`a and b` for `not (a and b)`."""

    while node.type in _NEGATIONS:
        inner = [child for child in node.named_children if child.type not in _COMMENTS]
        if not inner:
            break
        node = inner[-1]
    return node


def _is_fallback(node: Node) -> bool:
    """`a ?? b` chooses a value and is not part of a condition."""

    operator = node.child_by_field_name("operator")
    return operator is not None and operator.type == "??"


def _plain_name(node: Node | None) -> Node | None:
    """`Get` for `Get<Item>`."""

    return node.named_children[0] if node and node.type == "generic_name" else node


def _declared_type(node: Node) -> tuple[Node | None, Node | None]:
    """The name and qualifier of the type in `Lib.Cart cart = new();`."""

    owner = node.parent
    if owner and owner.type == "variable_declarator":
        owner = owner.parent
    if owner is None or owner.type not in {"property_declaration", "variable_declaration"}:
        return None, None
    declared = owner.child_by_field_name("type")
    while declared and declared.type == "nullable_type":
        declared = declared.child_by_field_name("type")
    if declared and declared.type in {"alias_qualified_name", "qualified_name"}:
        name = _plain_name(declared.child_by_field_name("name"))
        return name, declared.named_children[0]
    declared = _plain_name(declared)
    return (declared if declared and declared.type == "identifier" else None), None


def _is_module_level(symbol: dict[str, Any], node: Node) -> bool:
    """False for `run` in `const api = { run() {} }` or inside an anonymous function."""

    if symbol["kind"] is SymbolKind.EXPORT or "." in symbol["qualname"]:
        return False
    if symbol["path"].lower().endswith((".py", ".pyi", ".pyw")):
        return True  # Python has no unnamed blocks that hide a definition.
    parent = node.parent
    while parent and parent.type in _MODULE_LEVEL:
        parent = parent.parent
    return parent is not None and parent.type == "program"


def _unwrap(node: Node) -> Node:
    """`run` for `(run)`, `run!` and `(0, run)`."""

    while node.type in _WRAPPERS or node.type == "sequence_expression":
        parts = [part for part in node.named_children if part.type != "comment"]
        if not parts:
            break
        node = parts[-1] if node.type == "sequence_expression" else parts[0]
    return node


def _rank(event: _Event) -> tuple[bool, int]:
    """Of two definitions with one name node, prefer a real one, then the outer one."""

    return event.type != "def.export", event.end - event.start


def _count_code_lines(source: bytes, comments: list[tuple[int, int]]) -> int:
    """Lines with something other than white space and comments."""

    parts, position = [], 0
    for start, end in comments:
        if start >= position:
            parts += [source[position:start], b"\n" * source.count(b"\n", start, end)]
            position = end
    parts.append(source[position:])
    return sum(1 for line in b"".join(parts).split(b"\n") if line.strip())
