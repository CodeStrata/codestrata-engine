"""What a change does to the links between the files of a repository.

The index has the links of everything. Only the changed files, and the files whose imports lead to
another file now, are linked again, once with the versions of before and once with those of
after. The index itself stays as it is. As in `analysis.structure`, only certain links between
production files count, so a guess never becomes a finding.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections import defaultdict, deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from functools import cache
from itertools import count
from pathlib import Path, PurePosixPath
from posixpath import commonpath
from typing import Any, NamedTuple

from tree_sitter import Node, Query, Tree

from codestrata.analysis.structure import find_boundaries, find_circles, find_layer_breaks
from codestrata.contracts import (
    EXTERNAL_PREFIX,
    UNNAMED,
    UNRESOLVED_PREFIX,
    Category,
    Confidence,
    EdgeKind,
    Finding,
    ParseStatus,
    Resolution,
    Role,
    Severity,
)
from codestrata.db import Index
from codestrata.diff.change_risk import (
    RULES,
    Comparison,
    Side,
    change_finding,
    class_names,
    module_names,
)
from codestrata.diff.parser import Change, FileDiff
from codestrata.diff.services import (
    Contact,
    Service,
    ServiceKind,
    called_service,
    first_contacts,
    service_of,
    texts_with_service,
)
from codestrata.diff.surroundings import IMPORT, Surroundings
from codestrata.ingest.parser import language_of, matches, parse_source
from codestrata.ingest.resolve import FAMILIES, FileLinker, FileUse, is_modular
from codestrata.ingest.traverse import decode, detect_language, detect_role, read_file
from codestrata.rules.sites import code_of

CYCLE, CROSSING, SERVICE = "new-cycle", "new-crossing", "new-service"
GRAPH_TITLES = {
    CYCLE: "Import cycles",
    CROSSING: "Links between layers",
    SERVICE: "Databases and AI services",
}
GRAPH_RULES = frozenset(f"{RULES}{name}" for name in GRAPH_TITLES)

# More would help nobody, and hostile code could ask for any number.
MAX_CYCLES = 10
_MAX_CIRCLE = 40  # files in one cycle
_MAX_TRIED = 200  # new links that could close a cycle
_MAX_RELINKED = 3_000
_MAX_UNUSED = 20  # links for types only that are taken out of one search
_MAX_ROUNDS_UNUSED = 500  # and of all searches in one version
_MAX_CROSSINGS = 20
_MAX_NAMED = 6
_MAX_NEARBY = 60  # links and changed files for a picture of the change

# Folder names that clearly belong to one side. `views` and `models` mean too many things.
_SCREENS = frozenset("components pages screens ui widgets".split())
_STORAGE = frozenset("dal dao database db persistence repositories repository".split())
_SERVERS = frozenset("api backend server".split())

# `tsconfig.json` can extend a file with any name.
_SETTINGS = re.compile(r"\.json$")
_TYPES_ONLY = re.compile(r"TYPE_CHECKING|\b(?:im|ex)port\s+type\b")
_IN_QUOTES = re.compile(r"[\"']TYPE_CHECKING[\"']")
# Not a comment with one of the other line ends of JavaScript in it.
_LINE_END = re.compile(rb"[; \t]*(?:(?://|#)[\x20-\x7e\t]*)?\r?")
_PARSE_SECONDS = 5.0
_PACKAGE = "/__init__.py"
_MAX_ROUNDS = 10  # files that pass a name on to the next one

type _Pair = tuple[str, str]
type _Links = dict[str, set[str]]
type _Known = dict[Service, Contact]


class _Place(NamedTuple):
    line: int
    kind: EdgeKind


@dataclass(frozen=True)
class Cycle:
    files: tuple[str, ...]  # the first one also stands at the end
    source: str  # the link that closes it, or that is gone
    target: str
    line: int | None
    is_import: bool = True
    # A file of a package takes only a submodule from it, which works in any order.
    is_package_only: bool = False


@dataclass(frozen=True)
class Crossing:
    source: str
    target: str
    line: int | None
    rule: str | None  # of the catalog. None for the guess from folder names
    configured: bool
    reason: str


@dataclass(frozen=True)
class NewService:
    path: str
    line: int
    kind: ServiceKind
    name: str
    target: str  # `datastore:postgresql` or `ai:openai`
    via: str


@dataclass(frozen=True)
class Link:
    """A link of a changed file, for a picture. `state` is `new`, `gone` or `same`."""

    source: str
    target: str
    state: str


@dataclass(frozen=True)
class GraphDiff:
    """The difference. With a problem, it can be that something is missing in it."""

    new_cycles: tuple[Cycle, ...] = ()
    broken_cycles: tuple[Cycle, ...] = ()
    new_crossings: tuple[Crossing, ...] = ()
    new_services: tuple[NewService, ...] = ()
    added: int = 0
    removed: int = 0
    problems: tuple[str, ...] = ()  # about links between files
    # Changed files with a new import whose target is only known while the program runs.
    unknown: tuple[str, ...] = ()
    links: tuple[Link, ...] = ()  # of the changed files. All that are new or gone come first


@dataclass
class _State:
    """The links of one version."""

    files: set[str]
    # Links of the files that were linked again, with their first place.
    places: dict[_Pair, _Place] = field(default_factory=dict)
    # Those that also count when the program runs, and not only for its types.
    used: set[_Pair] = field(default_factory=set)
    outside: dict[str, list[Contact]] = field(default_factory=lambda: defaultdict(list))


def compare_graphs(
    root: Path, index: Index, comparison: Comparison, around: Surroundings, *, is_current: bool
) -> GraphDiff:
    """`index` must be that of the files on the disk. `is_current` says that they are those of
    after the change."""

    if not comparison.change.has_versions:
        return GraphDiff()
    limit = comparison.config.ingest.max_file_bytes
    files = comparison.change.diff.files
    was = _Version(comparison.before, _before_names(files), limit)
    now = _Version(comparison.after, {}, limit)
    renamed = {old: new for new, old in was.names.items()}
    changed = {name for file in files for name in _own_names(file)}
    if not _can_differ(files, was, now) and not _new_services(was, now, {}, {}):
        # On the disk can be other links than in this change.
        near = _links_nearby(index, changed, None, [], []) if is_current else ()
        return GraphDiff(links=near)
    unknown = tuple(p for p in sorted(now.languages) if now.unknown(p) > was.unknown(p))
    hidden = changed | around.absent
    families = {FAMILIES[name] for name in (*was.languages.values(), *now.languages.values())}
    is_short = all(is_modular(name) for name in (*was.languages.values(), *now.languages.values()))
    with (
        _overlay(index, was, hidden, is_short=is_short) as old_index,
        _overlay(index, now, hidden, is_short=is_short) as new_index,
    ):
        old_linker = FileLinker(root, old_index, limit, was.places)
        new_linker = FileLinker(root, new_index, limit, now.places)
        settings = sorted({name for name in changed if _SETTINGS.search(name)})
        has_new_settings = old_linker.settings(settings) != new_linker.settings(settings)
        relinked, is_cut = _others(new_index, files, was, now, hidden, families, has_new_settings)
        reader = _Reader(root, limit)
        before = _state(old_index, old_linker, was, relinked, reader)
        after = _state(new_index, new_linker, now, relinked, reader)
        _rename(before, renamed)
        problems = [f"more than {_MAX_RELINKED} files import what moved"] if is_cut else []
        has_cut_settings = new_linker.has_cut_settings(settings)
        if has_cut_settings:
            problems.append("the settings of the import paths could not be read completely")
        added = sorted(after.places.keys() - before.places.keys())
        is_unread = has_cut_settings or bool(_not_read(comparison))
        # A link can also lead through an unread file to another one. So then none is gone.
        removed = [] if is_unread else sorted(before.places.keys() - after.places.keys())
        # A link that was only for types and now counts when the program runs can close a cycle.
        closing_links = sorted(after.used - before.used)
        opening_links = [] if is_unread else sorted(before.used - after.used)
        new_cycles: list[Cycle] = []
        broken: list[Cycle] = []
        old_packages = _Packages(old_linker, was, reader)
        new_packages = _Packages(new_linker, now, reader)
        # The same import can take a name instead of a submodule now.
        turned = [
            pair
            for pair in sorted(before.used & after.used)
            if old_packages.is_loose(pair) and new_packages.takes_a_name(pair)
        ]
        if closing_links or opening_links or turned:
            linked_again = hidden | relinked
            rest = _links_of_others(index, linked_again)

            def is_for_types(pair: _Pair) -> bool:
                return pair[0] not in linked_again and reader.is_for_types(new_linker, pair)

            old_graph = _Graph(before, rest, is_for_types)
            new_graph = _Graph(after, rest, is_for_types)
            new_cycles, cut = _circles(closing_links, new_graph, old_graph, after.places)
            broken, _ = _circles(opening_links, old_graph, new_graph, before.places)
            is_cut = old_graph.is_cut or new_graph.is_cut
            if new_graph.has_package():
                # Without the links that need no order, what is left is a problem.
                old_strict = _Graph(before, rest, is_for_types, old_packages.is_loose)
                new_strict = _Graph(after, rest, is_for_types, new_packages.is_loose)
                links = sorted({*closing_links, *turned})
                real, more = _circles(links, new_strict, old_strict, after.places)
                is_cut |= old_strict.is_cut or new_strict.is_cut
                cut = cut or more
                known = {(cycle.source, cycle.target) for cycle in real}
                rest_of_them = [
                    replace(
                        cycle,
                        is_package_only=not new_strict.need_each_other(cycle.source, cycle.target),
                    )
                    for cycle in new_cycles
                    if (cycle.source, cycle.target) not in known
                ]
                new_cycles = [*real, *rest_of_them]
                if len(new_cycles) > MAX_CYCLES:
                    cut = cut or f"there are more than {MAX_CYCLES} new cycles"
                    del new_cycles[MAX_CYCLES:]
            if cut:
                problems.append(cut)
            if is_cut:
                problems.append("too many imports in one cycle that are only for types")
            if behind := _unread(index, new_graph, closing_links):
                names = ", ".join(behind[:_MAX_NAMED])
                problems.append(f"files behind the new links could not be read: {names}")
            if edited := _edited_nearby(root, around, new_graph, closing_links, limit):
                names = ", ".join(edited[:_MAX_NAMED])
                problems.append(
                    f"these files are edited on the disk, but not in this change: {names}"
                )
    if not is_current:
        problems.append("the files on the disk are not those of this change")
    crossings = _crossings(added, after.places, comparison.config.policy.layers)
    if len(crossings) > _MAX_CROSSINGS:
        problems.append(f"more than {_MAX_CROSSINGS} new links between layers")
    services = _new_services(was, now, before.outside, after.outside)
    lost = _new_services(now, was, after.outside, before.outside)
    return GraphDiff(
        tuple(new_cycles),
        tuple(broken),
        tuple(crossings[:_MAX_CROSSINGS]),
        services,
        len(added) + len(services),
        len(removed) + (0 if is_unread else len(lost)),
        tuple(problems),
        unknown,
        _links_nearby(index, changed, after, added, removed, relinked),
    )


# --- The two versions


# A star, or `export { default as k } from "./k"`, of which only the first name is known.
_ANY = "*"


class _Version:
    """The changed files of one side."""

    def __init__(self, side: Side, names: Mapping[str, str], limit: int) -> None:
        self.side = side
        self.limit = limit
        # The side has a renamed file under its new name. For its links, the old one counts.
        self.names = {new: old for new, old in names.items() if old != new}
        self.gone = {new for new, old in names.items() if not old}
        self.languages = {
            path: language
            for path, language, role in side.index.connection.execute(
                "SELECT path, language, role FROM files"
            )
            if language in FAMILIES and path not in self.gone and role_of(path, role) == Role.PROD
        }
        self.places = {
            self.names.get(path, path): side.root / path
            for (path,) in side.index.connection.execute("SELECT path FROM files")
            if path not in self.gone
        }

    def text(self, path: str) -> str:
        return self.side.text(path, self.limit) or ""

    def unknown(self, path: str) -> int:
        """How many imports of a file have no fixed target."""

        (count,) = self.side.index.connection.execute(
            "SELECT count(*) FROM refs WHERE path = ? AND (kind = 'import' AND qualifier = ? "
            "OR kind = 'call' AND name IN ('import_module', '__import__'))",
            (path, UNNAMED),
        ).fetchone()
        return int(count)

    def passed_on(self, path: str) -> set[tuple[str, str, str]]:
        """What others can get from a file, although it is from another one."""

        rows = self.side.index.connection.execute(
            "SELECT name, qualifier, alias FROM refs WHERE path = ? AND kind = 'import'", (path,)
        )
        return {(name, qualifier or "", alias or _ANY) for name, qualifier, alias in rows}

    def classes(self, path: str) -> set[str]:
        return class_names(self.side.index, path)

    def facts(self, path: str) -> object:
        """All that the links of a file and of those that import it depend on."""

        connection = self.side.index.connection
        types = _type_lines(path, self.text(path))
        references = connection.execute(
            "SELECT kind, name, qualifier, alias, is_dynamic, line FROM refs WHERE path = ? "
            "ORDER BY ord",
            (path,),
        )
        symbols = connection.execute(
            "SELECT id, kind, is_exported, params FROM symbols WHERE path = ? ORDER BY id", (path,)
        )
        own = _bound_names(path, self.text(path)) if path.endswith(_PACKAGE) else set()
        return [(*row[:-1], row[-1] in types) for row in references], symbols.fetchall(), own


def _not_read(comparison: Comparison) -> set[str]:
    """Changed files that are there after the change, but whose links are not all known. A file
    with settings can change the links of all others."""

    read = {
        path
        for path, status in comparison.after.index.connection.execute(
            "SELECT path, parse_status FROM files"
        )
        if status not in {ParseStatus.PARTIAL, ParseStatus.UNKNOWN}
    }
    files = comparison.change.diff.files
    return {
        file.path
        for file in files
        if file.change is not Change.DELETED
        and (detect_language(file.path) in FAMILIES or _SETTINGS.search(file.path))
    } - read


def role_of(path: str, role: str) -> str:
    """The role of a changed file. Long lines make a file generated, but a change must not leave
    the comparison by that. The path says it for all others."""

    return detect_role(path) if role == Role.GENERATED else role


def _before_names(files: Iterable[FileDiff]) -> dict[str, str]:
    """The old name by the new one, or no name for a file that was not there."""

    names = {}
    for file in files:
        if file.change is Change.RENAMED and file.old_path:
            names[file.path] = file.old_path
        elif file.change in {Change.ADDED, Change.COPIED}:
            names[file.path] = ""
    return names


def _own_names(file: FileDiff) -> set[str]:
    # The source of a copy did not change.
    is_moved = file.change is Change.RENAMED and file.old_path
    return {file.path, file.old_path} if is_moved and file.old_path else {file.path}


def _can_differ(files: Sequence[FileDiff], was: _Version, now: _Version) -> bool:
    if was.names or any(_SETTINGS.search(name) for file in files for name in _own_names(file)):
        return True
    return was.languages != now.languages or any(
        was.facts(path) != now.facts(path) for path in now.languages
    )


_SIDE_TABLES = {
    "files": ("path", "sha256", "language", "role"),
    "symbols": ("path", "id", "kind", "name", "qualname", "line_start", "is_exported", "params"),
    "refs": ("path", "ord", "src_id", "kind", "name", "qualifier", "alias", "line", "is_dynamic"),
}


@contextmanager
def _overlay(
    index: Index, version: _Version, hidden: Collection[str], *, is_short: bool
) -> Iterator[Index]:
    """An index in memory: the files of the repository, but the changed ones of this version.

    When every changed file has to import what it uses, methods and tests can decide nothing about
    the links between production files. `is_short` leaves them out, which halves the time.
    """

    shorter = {"symbols": " AND kind != 'method'", "refs": " AND kind = 'import'"}
    no_tests = " AND path NOT IN (SELECT path FROM whole.files WHERE role = 'test')"

    with closing(sqlite3.connect(":memory:", uri=True, isolation_level=None)) as connection:
        connection.execute("PRAGMA trusted_schema = OFF")
        connection.execute("ATTACH ? AS whole", (f"{index.path.resolve().as_uri()}?mode=ro",))
        connection.execute("CREATE TEMP TABLE hidden (path TEXT PRIMARY KEY)")
        connection.executemany("INSERT INTO hidden VALUES (?)", ((name,) for name in hidden))
        for table, columns in _SIDE_TABLES.items():
            names = ", ".join(columns)
            rows = version.side.index.connection.execute(f"SELECT {names} FROM {table}")
            marks = ", ".join("?" * len(columns))
            connection.execute(f"CREATE TEMP TABLE own_{table} ({names})")
            connection.executemany(
                f"INSERT INTO own_{table} VALUES ({marks})", _renamed_rows(rows, columns, version)
            )
            connection.execute(
                f"CREATE TEMP VIEW {table} AS SELECT {names} FROM whole.{table} "
                "WHERE path NOT IN (SELECT path FROM hidden)"
                f"{shorter[table] + no_tests if is_short and table in shorter else ''} "
                f"UNION ALL SELECT {names} FROM own_{table}"
            )
        yield Index(connection, index.path)


def _renamed_rows(
    rows: Iterable[Sequence[Any]], columns: Sequence[str], version: _Version
) -> Iterator[Sequence[Any]]:
    ids = [n for n, column in enumerate(columns) if column in {"id", "src_id"}]
    for row in rows:
        path = row[0]
        if path in version.gone:
            continue
        if "role" in columns:
            number = columns.index("role")
            row = [*row[:number], role_of(path, row[number]), *row[number + 1 :]]
        if old := version.names.get(path):
            values = [old, *row[1:]]
            for number in ids:
                values[number] = old + str(row[number])[len(path) :]
            yield values
        else:
            yield row


# --- Links


class _Reader:
    """The texts of files that did not change, only when a cycle leads through them."""

    def __init__(self, root: Path, limit: int) -> None:
        self._root = root
        self._limit = limit
        self._used: dict[str, set[str] | None] = {}  # by file, None when all links count

    def text(self, path: str) -> str:
        return decode(read_file(self._root / path, self._limit) or b"")

    def is_for_types(self, linker: FileLinker, pair: _Pair) -> bool:
        """Whether the first file needs the second one only while its types are checked."""

        source, target = pair
        if source not in self._used:
            text = self.text(source)
            lines = _type_lines(source, text)
            self._used[source] = (
                {file for use in linker.uses(source) if use.line not in lines for file in use.files}
                if lines
                else None
            )
        used = self._used[source]
        return used is not None and target not in used


class _Packages:
    """Links from a file of a Python package to the package itself, in one version.

    Such a file runs only after its package has started, and `from package import submodule` loads
    the submodule by itself. So this needs no order. A name that `__init__.py` defines or passes on
    is something else: it can be missing when a cycle leads back too early.
    """

    def __init__(self, linker: FileLinker, version: _Version, reader: _Reader) -> None:
        self._linker = linker
        self._version = version
        self._reader = reader
        self._own = {version.names.get(path, path): path for path in version.languages}
        self._known: dict[_Pair, bool] = {}
        self._names: dict[str, set[str] | None] = {}

    def is_loose(self, pair: _Pair) -> bool:
        if not pair[1].endswith(_PACKAGE):
            return False
        if pair not in self._known:
            source, target = (self._version.names.get(path, path) for path in pair)
            self._known[pair] = self._takes_submodules(source, target)
        return self._known[pair]

    def takes_a_name(self, pair: _Pair) -> bool:
        """Whether the file takes something else than a submodule. Other code in `__init__.py` makes
        no new problem out of an old cycle."""

        if self.is_loose(pair):
            return False
        source, target = (self._version.names.get(path, path) for path in pair)
        names = self._names.get(target)
        if names is None:
            names = _bound_names(target, self._text(target))
        folder = target.removesuffix(_PACKAGE)
        return _ANY in names or any(
            use.name in names or not self._is_submodule(folder, use.name, use.files)
            for use in self._linker.uses(source)
            if target in use.files
        )

    def _text(self, path: str) -> str:
        own = self._own.get(path)
        return self._version.text(own) if own else self._reader.text(path)

    def _takes_submodules(self, source: str, target: str) -> bool:
        folder = target.removesuffix(_PACKAGE)
        if not source.startswith(f"{folder}/"):
            return False
        if target not in self._names:
            passed = _passed_on_names(folder, self._text(target))
            if passed is not None:
                # `from . import submodule` gives the submodule itself, and no other thing.
                own = {
                    use.name
                    for use in self._linker.uses(target)
                    if self._is_submodule(folder, use.name, use.files)
                }
                taken, renamed = passed
                passed = (taken - own, renamed)
            self._names[target] = None if passed is None else passed[0] | passed[1]
        names = self._names[target]
        if names is None:
            return False
        types = _type_lines(source, self._text(source))
        uses = [
            use
            for use in self._linker.uses(source)
            if target in use.files and use.line not in types
        ]
        return bool(uses) and all(
            use.kind is EdgeKind.IMPORT
            and use.name not in names
            and self._is_submodule(folder, use.name, use.files)
            for use in uses
        )

    @staticmethod
    def _is_submodule(folder: str, name: str, files: Collection[str]) -> bool:
        return not {f"{folder}/{name}.py", f"{folder}/{name}{_PACKAGE}"}.isdisjoint(files)


def _passed_on_names(folder: str, text: str) -> tuple[set[str], set[str]] | None:
    """The names of an `__init__.py` that only passes them on: first those that can be its own
    submodules, then all others. Nothing when it has code of its own, or when that is not sure."""

    source = text.encode("utf-8", "replace")
    try:
        root = parse_source("python", source, time.monotonic() + _PARSE_SECONDS).root_node
    except (TimeoutError, RecursionError, ValueError):
        return None
    direct: set[str] = set()
    names: set[str] = set()
    for node in root.children:
        if node.type == "import_statement":
            names |= {re.split(r"\s+as\s+|\.", part)[0] for part in _imported(node)}
            names |= {part.split()[-1] for part in _imported(node) if " as " in part}
        elif node.type == "import_from_statement":
            if any(child.type == "wildcard_import" for child in node.children):
                return None
            module = node.child_by_field_name("module_name")
            name = _code(module) if module else ""
            is_itself = _is_itself(folder, name)
            for part in _imported(node):
                words = part.split()
                (direct if is_itself and len(words) == 1 else names).add(words[-1])
        elif not (
            node.type in {"comment", "future_import_statement"}
            or (node.type == "expression_statement" and _is_label(node))
        ):
            return None
    return None if root.has_error else (direct, names)


def _bound_names(path: str, text: str) -> set[str]:
    """The names that an `__init__.py` gives a value itself, also in a block such as `try`. Any
    name when it can do that without writing it. `from . import submodule` gives no other value."""

    source = text.encode("utf-8", "replace")
    try:
        root = parse_source("python", source, time.monotonic() + _PARSE_SECONDS).root_node
    except (TimeoutError, RecursionError, ValueError):
        return {_ANY}
    names = {_ANY} if root.has_error or _SETS_ANY_NAME.search(text) else set()
    pending = list(root.children)
    while pending:
        node = pending.pop()
        if node.type in {"function_definition", "class_definition"}:
            names |= {_code(name) for name in node.children_by_field_name("name")}
        elif node.type in {"import_statement", "import_from_statement"}:
            module = node.child_by_field_name("module_name")
            if any(child.type == "wildcard_import" for child in node.children):
                names.add(_ANY)
            elif not module or not _is_itself(path.removesuffix(_PACKAGE), _code(module)):
                names |= {re.split(r"\s+as\s+", part)[-1].strip() for part in _imported(node)}
        else:
            target = node.child_by_field_name(_SETS_A_NAME.get(node.type, ""))
            if node.type == "as_pattern_target":
                target = node
            names |= set(re.findall(r"\w+", _code(target))) if target else set()
            pending += node.children
    return names


_SETS_A_NAME = {
    "assignment": "left",
    "augmented_assignment": "left",
    "for_statement": "left",
    "named_expression": "name",
}
_SETS_ANY_NAME = re.compile(
    r"\b(?:globals|locals|vars|setattr|exec|eval|modules|__dict__|__getattr__)\b"
)
_LABELS = frozenset(
    "__all__ __author__ __copyright__ __description__ __email__ __license__ __title__ __url__ "
    "__version__".split()
)


def _is_itself(folder: str, module: str) -> bool:
    return module == "." or f"/{folder}".endswith(f"/{module.replace('.', '/')}")


def _is_label(node: Node) -> bool:
    """A text, or a fixed value of a name such as `__all__`. An f-string can run code."""

    if len(node.named_children) != 1:
        return False
    child = node.named_children[0]
    if child.type in {"assignment", "augmented_assignment"}:
        left, right = child.child_by_field_name("left"), child.child_by_field_name("right")
        if left is None or right is None or _code(left) not in _LABELS:
            return False
        child = right
    values = child.named_children if child.type in {"list", "tuple"} else [child]
    return all(
        value.type in {"string", "integer", "comment"}
        and not any(part.type == "interpolation" for part in value.children)
        for value in values
    )


def _type_lines(path: str, text: str) -> set[int]:
    """Lines with nothing but imports that are not there when the program runs.

    The syntax decides, and in doubt an import counts. A cycle must not be hidden by a comment, a
    text or a name that only looks like this.
    """

    # A name in quotes can set it, as in `globals()["TYPE_CHECKING"] = True`.
    if not _TYPES_ONLY.search(text) or _IN_QUOTES.search(text):
        return set()
    language = detect_language(path) or ""
    name = "tsx" if path.lower().endswith(".tsx") else language
    source = text.encode("utf-8", "replace")
    deadline = time.monotonic() + _PARSE_SECONDS
    try:
        tree = parse_source(name, source, deadline)
        nodes = _checking_blocks(tree, deadline) if language == "python" else _type_statements(tree)
    except (TimeoutError, RecursionError, ValueError):
        return set()
    lines = source.split(b"\n")
    found: set[int] = set()
    for node in nodes:
        (first, start), (last, end) = node.start_point, node.end_point
        # Another statement can stand on the same line.
        is_alone = language == "python" or not lines[first][:start].strip()
        if is_alone and _LINE_END.fullmatch(lines[last], end):
            found.update(range(first + 1, last + 2))
    return found


def _type_statements(tree: Tree) -> list[Node]:
    return [
        node
        for node in tree.root_node.children
        if node.type in {"import_statement", "export_statement"}
        and node.child_by_field_name("source")
        and node.children[1].type == "type"
    ]


def _checking_blocks(tree: Tree, deadline: float) -> list[Node]:
    """What is below `if TYPE_CHECKING:`, when that surely is the one of `typing`."""

    modules: set[str] = set()  # names of `typing` itself
    has_name = False
    top = tree.root_node.children
    for node in top:
        if node.type == "import_from_statement":
            has_name |= _is_from_typing(node) and "TYPE_CHECKING" in _imported(node)
        elif node.type == "import_statement":
            for part in _imported(node):
                if module := re.fullmatch(r"typing(?:\s+as\s+(\w+))?", part):
                    modules.add(module[1] or "typing")
    # When a program does anything else with one of these names, it can mean something else.
    for _, captures in matches(_identifiers(), tree, deadline):
        if time.monotonic() > deadline:
            raise TimeoutError
        if "star" in captures:
            return []
        node = captures["name"][0]
        name = _code(node)
        if name in modules and not _is_module_use(node):
            return []
        if name == "TYPE_CHECKING" and not _is_plain_use(node):
            return []
    names = {f"{module}.TYPE_CHECKING" for module in modules}
    names |= {"TYPE_CHECKING"} if has_name else set()
    found = []
    for node in top:
        condition = node.child_by_field_name("condition")
        block = node.child_by_field_name("consequence")
        if node.type == "if_statement" and condition and block and _code(condition) in names:
            found.append(block)
    return found


@cache
def _identifiers() -> Query:
    return Query(language_of("python"), "[(identifier) @name (wildcard_import) @star]")


def _is_from_typing(node: Node) -> bool:
    module = node.child_by_field_name("module_name")
    return module is not None and _code(module) in {"typing", "typing_extensions"}


def _imported(node: Node) -> list[str]:
    return [_code(child) for child in node.children_by_field_name("name")]


def _is_module_use(node: Node) -> bool:
    """`t` in `t.Any` or in `import typing as t`."""

    parent = node.parent
    if parent is None:
        return False
    if parent.type == "attribute":
        return True  # As a part of something else, it is another name.
    if parent.type == "aliased_import":
        return re.fullmatch(r"typing\s+as\s+\w+", _code(parent)) is not None
    if parent.type == "dotted_name":
        above = parent.parent
        is_import = above is not None and above.type in {"import_statement", "aliased_import"}
        is_source = above is not None and above.child_by_field_name("module_name") == parent
        return _code(parent) == "typing" and (is_import or is_source)
    return False


_CONDITIONS = frozenset({"boolean_operator", "elif_clause", "if_statement", "not_operator"})


def _is_plain_use(node: Node) -> bool:
    """`TYPE_CHECKING` where it is imported from `typing` or asked for."""

    parent = node.parent
    if parent is not None and parent.type == "attribute":
        node, parent = parent, parent.parent
    if parent is None:
        return False
    if parent.type == "dotted_name":
        above = parent.parent
        return (
            above is not None and above.type == "import_from_statement" and _is_from_typing(above)
        )
    return parent.type in _CONDITIONS


def _code(node: Node) -> str:
    return (node.text or b"").decode("utf-8", "replace")


def _others(
    index: Index,
    files: Sequence[FileDiff],
    was: _Version,
    now: _Version,
    hidden: Collection[str],
    families: Collection[str],
    has_new_settings: bool,
) -> tuple[set[str], bool]:
    """Files that did not change, but whose links can lead to another place now."""

    languages = {
        str(path): str(language)
        for path, language in index.connection.execute(
            "SELECT path, language FROM files WHERE role = ? ORDER BY path", (Role.PROD,)
        )
        if language in FAMILIES
    }
    found: set[str] = set()
    if has_new_settings:
        found |= {path for path, name in languages.items() if FAMILIES[name] == "script"}
    moved: set[str] = set()
    for file in files:
        if file.change is Change.MODIFIED:
            continue
        for path in _own_names(file):
            if detect_language(path) in FAMILIES:
                moved |= _ends_of(path) | was.classes(path) | now.classes(path)
    if moved:
        for path, name, qualifier in index.connection.execute(
            "SELECT DISTINCT path, name, qualifier FROM refs"
        ):
            if FAMILIES.get(languages.get(path, "")) in families:
                text = str(qualifier or "")
                ends = {str(name), _last(text), *re.split(r"[./\\]", text)[-2:]}
                if not moved.isdisjoint(ends - {""}) or ("" in moved and _last(text) in _DOTS):
                    found.add(str(path))
    passed, is_cut = _passed_on(index, was, now)
    found = {path for path in found | passed if path in languages and path not in hidden}
    kept = sorted(found)[:_MAX_RELINKED]
    return set(kept), is_cut or len(kept) < len(found)


# TypeScript can write `./page.js` for `page.ts`.
_SCRIPT_END = re.compile(r"\.[cm]?[jt]sx?$")
# `from . import a` and `import a from ".."` name no file, but mean the one of the folder.
_DOTS = frozenset({"", ".", ".."})


def _ends_of(path: str) -> set[str]:
    """What an import of this file can end with."""

    is_folder = PurePosixPath(path).stem in {"index", "__init__"}
    return module_names(path) | (_DOTS if is_folder else set())


def _last(module: str) -> str:
    """The last part of a module as it is written: `page.view` of `./page.view`."""

    if "/" not in module:
        return module.rpartition(".")[2]
    return _SCRIPT_END.sub("", module.rpartition("/")[2])


def _passed_on(index: Index, was: _Version, now: _Version) -> tuple[set[str], bool]:
    """Files that import a name which a changed file now takes from somewhere else.

    `index.ts` can export a name from another file than before, also through a second file that
    exports it again.
    """

    pending: dict[str, set[str]] = {}
    for path in now.languages.keys() & was.languages.keys():
        rows = was.passed_on(path) ^ now.passed_on(path)
        if rows and is_modular(now.languages[path]):
            pending[path] = {_ANY}  # It can export the name under another one.
    # A name that a package defines itself now can stand in the way of its submodule.
    grown = {
        path.removesuffix(_PACKAGE): names
        for path in now.languages.keys() & was.languages.keys()
        if path.endswith(_PACKAGE)
        and (names := _bound_names(path, now.text(path)) - _bound_names(path, was.text(path)))
    }
    if not pending and not grown:
        return set(), False
    by_end: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for path, name, qualifier, alias in index.connection.execute(
        "SELECT DISTINCT path, name, qualifier, alias FROM refs WHERE kind = 'import'"
    ):
        by_end[_last(str(qualifier or ""))].append((path, name, alias or _ANY))
    found = {
        user
        for folder, names in grown.items()
        for end in _ends_of(f"{folder}{_PACKAGE}")
        for user, name, _ in by_end.get(end, ())
        if user.startswith(f"{folder}/") and (name in names or _ANY in names)
    }
    known: dict[str, set[str]] = defaultdict(set)
    for _ in range(_MAX_ROUNDS):
        following: dict[str, set[str]] = defaultdict(set)
        for path, names in pending.items():
            known[path] |= names
            for end in _ends_of(path):
                for user, name, alias in by_end.get(end, ()):
                    is_star = name == alias == _ANY
                    if user != path and (is_star or _ANY in names or name in names):
                        found.add(user)
                        following[user] |= names if is_star else {alias}
        pending = {path: new for path, names in following.items() if (new := names - known[path])}
        if not pending:
            return found, False
    return found, True


def _state(
    index: Index, linker: FileLinker, version: _Version, relinked: Collection[str], reader: _Reader
) -> _State:
    languages = {
        str(path): str(language)
        for path, language in index.connection.execute(
            "SELECT path, language FROM files WHERE role = ?", (Role.PROD,)
        )
        if language in FAMILIES
    }
    state = _State(set(languages))
    own = {version.names.get(path, path): path for path in version.languages}
    for path in sorted({*own, *relinked}):
        if path not in languages:
            continue
        text = version.text(own[path]) if path in own else reader.text(path)
        types = _type_lines(path, text)
        family = FAMILIES[languages[path]]
        for use in linker.uses(path):
            is_used = use.line not in types
            if path in own and is_used and (known := _service(family, use)):
                service, via = known
                state.outside[own[path]].append(Contact(service, use.line, f"the use of {via}"))
            for target in use.files:
                if target not in languages or target == path:
                    continue
                pair = path, target
                state.places.setdefault(pair, _Place(use.line, use.kind))
                if is_used:
                    if pair not in state.used:  # The place that counts, not one for types.
                        state.places[pair] = _Place(use.line, use.kind)
                    state.used.add(pair)
    return state


_PYTHON_ROOTS = ("lib", "python", "src")


def _service(family: str, use: FileUse) -> tuple[Service, str] | None:
    # In JavaScript a package has the name of the service, also when a folder of the repository
    # claims it. In the others, only what certainly is in the repository can take its place.
    is_local = use.is_local
    if family == "python" and use.files:
        # `providers/openai.py` does not take the place of the package, not even next to it.
        parts = PurePosixPath(use.files[0]).parts
        first = parts[1] if parts[0] in _PYTHON_ROOTS and len(parts) > 1 else parts[0]
        is_local = first.removesuffix(".py") == use.module.partition(".")[0]
    if is_local and family != "script":
        return None
    if use.kind is EdgeKind.IMPORT:
        return service_of(family, use.module, use.name)
    return called_service(use.module, use.name) if family == "php" else None


def _rename(state: _State, renamed: Mapping[str, str]) -> None:
    """Give renamed files their new name, so that both versions can be compared."""

    if not renamed:
        return

    def name(path: str) -> str:
        return renamed.get(path, path)

    state.files = {name(path) for path in state.files}
    state.places = {(name(a), name(b)): place for (a, b), place in state.places.items()}
    state.used = {(name(a), name(b)) for a, b in state.used}


def _links_of_others(index: Index, linked: Collection[str]) -> set[_Pair]:
    """The links that the index has, without those of the files that were linked again."""

    languages = dict(index.connection.execute("SELECT path, language FROM files"))
    kinds = [EdgeKind.IMPORT]
    if any(name in FAMILIES and not is_modular(name) for name in languages.values()):
        # Files of one package or namespace need no import to use each other.
        kinds += [EdgeKind.CALL, EdgeKind.INHERIT]
    found = set()
    for kind in kinds:
        for source, target in index.connection.execute(
            "SELECT src_id, dst_id FROM edges WHERE kind = ? AND resolution IN (?, ?)",
            (kind, Resolution.EXACT, Resolution.CONFIG),
        ):
            if target.startswith((EXTERNAL_PREFIX, UNRESOLVED_PREFIX)):
                continue
            pair = source.partition("::")[0], target.partition("::")[0]
            if (
                pair[0] != pair[1]
                and pair[0] not in linked
                and (kind is EdgeKind.IMPORT or not is_modular(languages.get(pair[0])))
            ):
                found.add(pair)
    return found


def _links_nearby(
    index: Index,
    changed: Collection[str],
    after: _State | None,
    added: Sequence[_Pair],
    removed: Sequence[_Pair],
    relinked: Collection[str] = (),
) -> tuple[Link, ...]:
    """The links from and to the changed files, those that differ first. Without `after`, no link
    differs, and the index has them all."""

    connection = index.connection
    known = set(after.places) if after else set()
    linked = {*changed, *relinked} if after else set()
    prod = {
        str(path)
        for (path,) in connection.execute("SELECT path FROM files WHERE role = ?", (Role.PROD,))
    }
    for path in sorted(changed):
        for column in ("src_id", "dst_id"):
            # `;` is the character after `:`, so these are the ids of the symbols in the file.
            for source, target in connection.execute(
                f"SELECT src_id, dst_id FROM edges WHERE ({column} = ? OR {column} > ? "
                f"AND {column} < ?) AND kind IN (?, ?, ?) AND resolution IN (?, ?)",
                (
                    *(path, f"{path}::", f"{path}:;"),
                    *(EdgeKind.IMPORT, EdgeKind.CALL, EdgeKind.INHERIT),
                    *(Resolution.EXACT, Resolution.CONFIG),
                ),
            ):
                pair = source.partition("::")[0], target.partition("::")[0]
                if pair[0] not in linked and prod.issuperset(pair):
                    known.add(pair)
    same = {
        (source, target)
        for source, target in known - set(added)
        if source != target and not {source, target}.isdisjoint(changed)
    }
    return (
        *(Link(*pair, "new") for pair in added),
        *(Link(*pair, "gone") for pair in removed),
        *(Link(*pair, "same") for pair in sorted(same)),
    )


# --- Cycles


class _Graph:
    def __init__(
        self,
        state: _State,
        rest: Iterable[_Pair],
        is_for_types: Callable[[_Pair], bool],
        is_loose: Callable[[_Pair], bool] | None = None,
    ) -> None:
        self.links: _Links = {path: set() for path in sorted(state.files)}
        self._is_for_types = is_for_types
        self._is_loose = is_loose
        self._folders: dict[int, str] = {}
        self.is_cut = False
        self._rounds = 0
        for source, target in (*rest, *state.used):
            if source in self.links and target in self.links:
                self.links[source].add(target)
        self._numbers = count()
        self._circle_of: dict[str, int] = {}
        self._number(self.links)

    def _number(self, links: Mapping[str, set[str]]) -> None:
        for number, members in zip(self._numbers, find_circles(links), strict=False):
            self._circle_of.update(dict.fromkeys(members, number))

    def has_package(self) -> bool:
        return any(path.endswith(_PACKAGE) for path in self._circle_of)

    def is_loose(self, pair: _Pair) -> bool:
        """Whether Python needs no order for a link to a package. That is sure only when the whole
        circle is inside: a file outside can be the first one, and then it is not finished yet."""

        circle = self._circle_of.get(pair[0])
        if self._is_loose is None or circle is None or not pair[1].endswith(_PACKAGE):
            return False
        folder = pair[1].removesuffix(_PACKAGE)
        is_inside = f"{self._folders[circle]}/".startswith(f"{folder}/")
        return is_inside and self._is_loose(pair)

    def _split(self, circle: int) -> None:
        """Without a link, a circle can fall apart into smaller ones, or be none any more."""

        members = {path for path, number in self._circle_of.items() if number == circle}
        for path in members:
            del self._circle_of[path]
        self._number({path: self.links[path] & members for path in sorted(members)})

    def _loosen(self, circle: int) -> bool:
        """Takes the links that need no order out of a circle, all in one step."""

        if self._is_loose is None or circle in self._folders:
            return False
        members = {path for path, number in self._circle_of.items() if number == circle}
        self._folders[circle] = commonpath([path.rpartition("/")[0] for path in members])
        packages = {path for path in members if path.endswith(_PACKAGE)}
        loose = [
            (path, package)
            for path in sorted(members)
            for package in sorted(self.links[path] & packages)
            if self.is_loose((path, package))
        ]
        for source, target in loose:
            self.links[source].discard(target)
        if loose:
            self._split(circle)
        return bool(loose)

    def in_one_circle(self, pair: _Pair) -> bool:
        first, second = (self._circle_of.get(path) for path in pair)
        return first is not None and first == second

    def need_each_other(self, one: str, other: str) -> bool:
        """The same without the links for types. When there are too many of them, the result is
        not complete anyway, and the circle with them has to do."""

        if one == other:
            return True
        needs = not self.is_cut and self.path(one, other) and self.path(other, one)
        return bool(needs) or (self.is_cut and self.in_one_circle((one, other)))

    def path(self, start: str, end: str) -> tuple[str, ...]:
        """The shortest way that the program really takes, or nothing."""

        for _ in range(_MAX_UNUSED):
            while self.in_one_circle((start, end)) and self._loosen(self._circle_of[start]):
                pass
            if not self.in_one_circle((start, end)):
                return ()
            way = self._shortest(start, end)
            steps = zip(way, way[1:], strict=False)
            unused = [s for s in steps if self._is_for_types(s)]
            if not unused:
                return way
            for source, target in unused:
                self.links[source].discard(target)
            self._split(self._circle_of[start])
            self._rounds += 1
            if self._rounds > _MAX_ROUNDS_UNUSED:
                break
        self.is_cut = True
        return ()

    def _shortest(self, start: str, end: str) -> tuple[str, ...]:
        circle = self._circle_of[start]
        came_from = {start: start}
        pending = deque([start])
        while pending:
            path = pending.popleft()
            if path == end:
                way = [end]
                while way[-1] != start:
                    way.append(came_from[way[-1]])
                return tuple(reversed(way))
            for target in sorted(self.links[path]):
                if target not in came_from and self._circle_of.get(target) == circle:
                    came_from[target] = path
                    pending.append(target)
        return ()

    def reached(self, starts: Iterable[str]) -> set[str]:
        pending = [path for path in starts if path in self.links]
        found = set(pending)
        while pending:
            following = self.links[pending.pop()] - found
            found |= following
            pending += following
        return found


def _circles(
    pairs: Sequence[_Pair], here: _Graph, there: _Graph, places: Mapping[_Pair, _Place]
) -> tuple[list[Cycle], str]:
    """Cycles that a link closes in one version, when its files are in no cycle in the other one.

    A new file that uses ten files of an old cycle is one more file in it, and not ten new cycles.
    So the shortest cycle counts, and the next one must bring in more files. Two files that now
    need each other directly always count.
    """

    ways = []
    inside = [pair for pair in pairs if here.in_one_circle(pair)]
    for source, target in inside[:_MAX_TRIED]:
        # On the way, a link that needs no order goes.
        if (way := here.path(target, source)) and target in here.links[source]:
            ways.append((len(way), source, target, way))
    problem = f"more than {_MAX_TRIED} new links lead into cycles" * (len(inside) > _MAX_TRIED)
    found: dict[tuple[str, ...], Cycle] = {}
    groups = _Groups(there)
    for length, source, target, way in sorted(ways):
        circle = _turned(way)
        if circle in found:
            continue
        if length > 2 and (there.need_each_other(source, target) or groups.has(source, target)):
            continue
        if length > _MAX_CIRCLE:
            return list(found.values()), f"a new cycle has more than {_MAX_CIRCLE} files"
        if len(found) == MAX_CYCLES:
            return list(found.values()), f"there are more than {MAX_CYCLES} new cycles"
        place = places[source, target]
        is_import = place.kind is EdgeKind.IMPORT
        found[circle] = Cycle(circle, source, target, place.line, is_import)
        groups.join(way)
    return list(found.values()), problem


class _Groups:
    """Files that are known to be in one cycle, in this version or in the other one (`there`)."""

    def __init__(self, there: _Graph) -> None:
        self._there = there
        self._groups: list[set[str]] = []

    def join(self, way: Iterable[str]) -> None:
        joined = set(way)
        others = []
        for group in self._groups:
            if any(self._is_in(path, group) for path in sorted(joined)):
                joined |= group
            else:
                others.append(group)
        self._groups = [*others, joined]

    def has(self, *paths: str) -> bool:
        return any(all(self._is_in(path, group) for path in paths) for group in self._groups)

    def _is_in(self, path: str, group: set[str]) -> bool:
        return path in group or any(
            self._there.need_each_other(path, other) for other in sorted(group)
        )


def _turned(way: Sequence[str]) -> tuple[str, ...]:
    """The same cycle always starts with the same file, and ends with it too."""

    first = way.index(min(way))
    return (*way[first:], *way[:first], way[first])


def _unread(index: Index, graph: _Graph, pairs: Iterable[_Pair]) -> list[str]:
    """Files behind the new links that nobody could parse, so that their imports are not known."""

    rows = index.connection.execute(
        "SELECT path FROM files WHERE parse_status = ?", (ParseStatus.UNKNOWN,)
    )
    unread = {str(path) for (path,) in rows}
    return sorted(unread & graph.reached(target for _, target in pairs)) if unread else []


def _edited_nearby(
    root: Path, around: Surroundings, graph: _Graph, pairs: Iterable[_Pair], limit: int
) -> list[str]:
    """Files behind the new links whose imports are others on the disk than in this version."""

    if not around.texts:
        return []
    reached = graph.reached(target for _, target in pairs)

    def imports(text: str) -> list[str]:
        return [line.strip() for line in text.splitlines() if IMPORT.search(line)]

    def is_other(path: str) -> bool:
        text = around.texts[path]
        content = read_file(root / path, limit)
        if text is None or content is None or not is_modular(detect_language(path)):
            return True
        return imports(text) != imports(decode(content))

    return [path for path in sorted(reached & around.texts.keys()) if is_other(path)]


# --- Layers and services


def _crossings(
    added: Iterable[_Pair], places: Mapping[_Pair, _Place], layers: Sequence[str]
) -> list[Crossing]:
    links: _Links = defaultdict(set)
    for source, target in added:
        links[source].add(target)
    found: dict[_Pair, Crossing] = {}

    def add(pair: _Pair, rule: str | None, reason: str, *, configured: bool) -> None:
        crossing = Crossing(*pair, places[pair].line, rule, configured, reason)
        found.setdefault(pair, crossing)

    for item in find_layer_breaks(links, layers):
        reason = f"{item.values['layer']} imports from {item.values['outer']}, an outer layer"
        rule = "architecture.invalid-dependency-direction"
        add((item.path, item.values["target"]), rule, reason, configured=True)
    for item in find_boundaries(links):
        reason = "the api folder imports internal code"
        pair = item.path, item.values["target"]
        # Without declared layers, a folder name is only a hint.
        add(pair, "architecture.boundary", reason, configured=bool(layers))
    if not layers:
        for source, targets in links.items():
            for target in targets:
                if _is_screen(source) and _is_storage(target):
                    reason = "code of the user interface imports code that stores data"
                    add((source, target), None, reason, configured=False)
    return [found[pair] for pair in sorted(found, key=lambda p: (not found[p].configured, p))]


def _folders(path: str) -> set[str]:
    return set(PurePosixPath(path.lower()).parts[:-1])


def _is_screen(path: str) -> bool:
    folders = _folders(path)
    return not folders.isdisjoint(_SCREENS) and folders.isdisjoint(_STORAGE | _SERVERS)


def _is_storage(path: str) -> bool:
    folders = _folders(path)
    return not folders.isdisjoint(_STORAGE) and folders.isdisjoint(_SCREENS)


def _new_services(
    was: _Version,
    now: _Version,
    before: Mapping[str, Sequence[Contact]],
    after: Mapping[str, Sequence[Contact]],
) -> tuple[NewService, ...]:
    """Services that a file did not connect to before. Tests and documentation do not count."""

    def contacts(version: _Version, links: Mapping[str, Sequence[Contact]], path: str) -> _Known:
        if path not in version.languages:
            return {}
        text = version.text(path)
        # Only a text with an address has to be parsed, to leave its comments out.
        has_address = next(texts_with_service(text), None) is not None
        addresses = texts_with_service(code_of(path, text)) if has_address else ()
        return first_contacts([*links.get(path, ()), *addresses])

    found = []
    for path in sorted(now.languages):
        new, old = contacts(now, after, path), contacts(was, before, path)
        for service in sorted(new.keys() - old.keys()):
            contact = new[service]
            found.append(
                NewService(
                    path, contact.line, service.kind, service.name, service.target, contact.via
                )
            )
    return tuple(found)


# --- Findings


_ONLY_PACKAGE = (
    "it only leads through an __init__.py that passes names on, and takes a submodule from it, "
    "so Python can load it in any order"
)


def graph_findings(diff: GraphDiff) -> Iterator[Finding]:
    for cycle in diff.new_cycles:
        folders = {path.rpartition("/")[0] for path in cycle.files}
        # In Java, C# and PHP, the files of one package use each other without an import.
        is_usual = len(folders) == 1 and not cycle.is_import
        note = f" {_ONLY_PACKAGE[0].upper()}{_ONLY_PACKAGE[1:]}." if cycle.is_package_only else ""
        yield change_finding(
            CYCLE,
            Severity.LOW if is_usual or cycle.is_package_only else Severity.MEDIUM,
            cycle.source,
            f"This {'import' if cycle.is_import else 'use'} closes a cycle that was not there "
            f"before: {circle_text(cycle.files)}.{note}",
            subject="\n".join(cycle.files),
            line=cycle.line,
            confidence=Confidence.HIGH,
            category=Category.ARCH,
        )
    for item in diff.new_crossings:
        hint = "" if item.configured else " This is a hint from the folder names, not a rule."
        yield change_finding(
            CROSSING,
            Severity.MEDIUM if item.configured else Severity.INFO,
            item.source,
            f"New link to {item.target}: {item.reason}.{hint}",
            subject=item.target,
            line=item.line,
            confidence=Confidence.HIGH if item.configured else Confidence.LOW,
            category=Category.ARCH,
        )
    for new in diff.new_services:
        what = "the data store" if new.kind is ServiceKind.DATASTORE else "the AI service"
        yield change_finding(
            SERVICE,
            Severity.INFO,
            new.path,
            f"This file did not connect to {what} {new.name} before. It does now, by {new.via}.",
            subject=new.target,
            line=new.line,
            category=Category.ARCH,
        )


def circle_text(files: Sequence[str]) -> str:
    """`a.py -> b.py -> a.py`. Of a long one, the middle is left out."""

    if len(files) <= 2 * _MAX_NAMED:
        return " -> ".join(files)
    left = len(files) - 2 * _MAX_NAMED
    parts = [*files[:_MAX_NAMED], f"({left} more)", *files[-_MAX_NAMED:]]
    return " -> ".join(parts)


def describe_graph(
    diff: GraphDiff, problems: Sequence[str], files: Sequence[FileDiff]
) -> dict[str, Any]:
    """The part `graph_diff` of the document."""

    def cycle(item: Cycle) -> dict[str, Any]:
        return {
            "files": list(item.files),
            "source": item.source,
            "target": item.target,
            "line": item.line,
        }

    shown = diff.links[:_MAX_NEARBY]
    named = {path for item in diff.new_cycles for path in item.files}
    named |= {p for i in diff.new_crossings for p in (i.source, i.target)} | {
        i.path for i in diff.new_services
    }
    named |= {path for link in shown for path in (link.source, link.target)}
    # Of a large change, the files with something to show. They are all in it.
    ranked = sorted(files, key=lambda file: (file.path not in named, file.path))
    near = ranked[: max(_MAX_NEARBY, sum(file.path in named for file in files))]
    return {
        "status": "partial" if problems else "complete",
        "reasons": list(problems),
        "new_cycles": [
            cycle(item) | {"package_only": item.is_package_only} for item in diff.new_cycles
        ],
        "new_crossings": [
            {
                "source": item.source,
                "target": item.target,
                "line": item.line,
                "rule": item.rule,
                "configured": item.configured,
                "reason": item.reason,
            }
            for item in diff.new_crossings
        ],
        "new_external_edges": [
            {
                "path": item.path,
                "line": item.line,
                "kind": item.kind,
                "name": item.name,
                "target": item.target,
                "via": item.via,
            }
            for item in diff.new_services
        ],
        "broken_cycles": [cycle(item) | {"line": None} for item in diff.broken_cycles],
        "edge_counts": {"added": diff.added, "removed": diff.removed},
        "nearby": {
            "files": [{"path": f.path, "change": f.change} for f in near],
            "links": [
                {"source": link.source, "target": link.target, "state": link.state}
                for link in shown
            ],
            "more_files": len(files) - len(near),
            "more_links": max(0, len(diff.links) - _MAX_NEARBY),
        },
    }


def graph_lines(graph: Mapping[str, Any]) -> dict[str, list[str]]:
    """The part `graph_diff` of the document as plain text, by its title."""

    def place(item: Mapping[str, Any], name: str) -> str:
        return f"{item[name]}:{item['line']}" if item["line"] else str(item[name])

    lines = {
        "New cycle": [
            circle_text(item["files"]) + (f" ({_ONLY_PACKAGE})" if item["package_only"] else "")
            for item in graph["new_cycles"]
        ],
        "New link between layers": [
            f"{place(item, 'source')} -> {item['target']}: {item['reason']}"
            + ("" if item["configured"] else " (a hint from folder names)")
            for item in graph["new_crossings"]
        ],
        "New data store": [],
        "New AI service": [],
        "Cycle that is gone": [circle_text(item["files"]) for item in graph["broken_cycles"]],
    }
    for item in graph["new_external_edges"]:
        is_store = item["kind"] == ServiceKind.DATASTORE
        lines["New data store" if is_store else "New AI service"].append(
            f"{item['name']} in {place(item, 'path')}, by {item['via']}"
        )
    return {title: texts for title, texts in lines.items() if texts}
