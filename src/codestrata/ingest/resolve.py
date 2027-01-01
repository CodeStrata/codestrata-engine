"""Link raw references to the symbols, files and packages they name.

An edge is `exact` when the rules of the language allow only one target, `config` when a
configuration file chose it, `heuristic` when the name fits but the type is not known or there
are several candidates, and `dynamic` when the target is only known at run time.

Not seen, so an edge can be wrong: a local variable that has the name of a function of its file
or of an import, a new value for `self`, a type that a base class outside the repository defines
inside itself, the end of an unnamed JavaScript function, and code that changes modules or classes
while it runs.
"""

from __future__ import annotations

import builtins
from collections import defaultdict, deque
from collections.abc import Collection, Iterable, Iterator, Mapping
from itertools import chain
from pathlib import Path
from typing import Any, NamedTuple

from codestrata.contracts import (
    EXTERNAL_PREFIX,
    UNNAMED,
    UNNAMED_SCOPE,
    UNRESOLVED_PREFIX,
    EdgeKind,
    Resolution,
    SymbolKind,
)
from codestrata.db import EdgeRow, Index
from codestrata.ingest.modules import PythonModules, ScriptModules

FAMILIES = {
    "csharp": "csharp",
    "java": "java",
    "javascript": "script",
    "php": "php",
    "python": "python",
    "typescript": "script",
}
# A file is a module of its own. In the other languages, a full name is unique in the program.
_MODULAR = frozenset({"python", "script"})
_SELF = {
    "csharp": {"this"},
    "java": {"this"},
    "php": {"$this", "self", "static"},
    "python": {"cls", "self"},
    "script": {"this"},
}
_SUPER = {
    "csharp": {"base"},
    "java": {"super"},
    "php": {"parent"},
    "python": {"super()"},
    "script": {"super"},
}
_KINDS = {str(kind): kind for kind in SymbolKind}
_TYPES = frozenset({SymbolKind.CLASS, SymbolKind.INTERFACE})
_CONSTRUCTORS = frozenset({"__construct", "__init__", "constructor"})
# A method with the name of its class is a constructor. `new Cart()` links to the class.
_NAMED_CONSTRUCTORS = frozenset({"csharp", "java"})
# A method of a base type is not hidden by one that has other parameters.
_OVERLOADED = frozenset({"csharp", "java"})
_BUILTINS = frozenset(dir(builtins))
_STRENGTH = {resolution: rank for rank, resolution in enumerate(Resolution)}

# Limits on the work that hostile code can cause for one reference.
_MAX_TARGETS = 16
_MAX_VISITS = 64
_MAX_ENCLOSING_VISITS = 512
_MAX_PARTS = 12
_MAX_STARS = 512
_MAX_STAR_STEPS = 16_384
_MAX_DEPTH = 64
_MAX_BASES = 32
_MAX_BASE_ROUNDS = 4
_MAX_OVERRIDDEN = 32


class _Symbol(NamedTuple):
    id: str
    path: str
    kind: SymbolKind
    name: str
    qualname: str
    is_exported: bool
    params: int | None


class _Import(NamedTuple):
    src: str
    scope: str  # qualified name of src, "" for a file
    module: str | None
    name: str
    alias: str | None


class _Use(NamedTuple):
    """A call or a base type."""

    path: str
    src: str
    name: str
    qualifier: str | None
    is_dynamic: bool


class _Found(NamedTuple):
    """Symbol ids, file paths or `external:` names. Empty when nothing can have the name."""

    targets: tuple[str, ...]
    resolution: Resolution


_NOTHING = _Found((), Resolution.HEURISTIC)


class FileUse(NamedTuple):
    """One place in a file that needs something else."""

    line: int
    kind: EdgeKind
    module: str  # as it is written, "" for a name without one
    name: str
    files: tuple[str, ...]  # of the repository, where this certainly leads
    is_local: bool  # certainly something of the repository, and no package


# The qualified name of a type, what is inside it, and how certain it is that this is the type.
type _Lineage = list[tuple[str, dict[str, list[_Symbol]], Resolution]]


class _File:
    def __init__(self, path: str, family: str) -> None:
        self.path = path
        self.family = family
        self.imports: list[_Import] = []
        self.aliases: dict[tuple[str, str], list[_Import]] = defaultdict(list)  # name, scope
        self.stars: list[_Import] = []
        self.locals: dict[str, list[_Import]] = defaultdict(list)  # by export symbol
        self._namespaces: dict[str, str] = {}

    def add(self, item: _Import) -> None:
        self.imports.append(item)
        if item.alias == "*":
            if len(self.stars) <= _MAX_STARS:  # One more than are used.
                self.stars.append(item)
        elif item.alias is not None:
            aliases = self.aliases[item.alias, item.scope]
            if len(aliases) <= _MAX_TARGETS:
                aliases.append(item)
        if item.src != self.path:
            self.locals[item.src].append(item)

    def namespace(self, scope: str) -> str:
        """The package or namespace that `scope` is in. The parser records it as an import."""

        if scope not in self._namespaces:
            around = f"{scope}."
            modules = [i.module for i in self.stars if i.module]
            own = [module for module in modules if around.startswith(f"{module}.")]
            if not scope and self.family == "php" and len(set(modules)) == 1:
                own = modules[:1]  # code outside functions; PHP only has stars for namespaces
            self._namespaces[scope] = max(own, key=len, default="")
        return self._namespaces[scope]


def link(
    root: Path, index: Index, max_file_bytes: int, *, calls_of: Collection[str] | None = None
) -> Iterator[EdgeRow]:
    """The edges of everything in the index, or only the calls in the files `calls_of`.

    Equal content gives equal edges.
    """

    linker = _Linker(root, index, max_file_bytes)
    return linker.edges() if calls_of is None else linker.calls(calls_of)


def is_modular(language: str | None) -> bool:
    """Whether a file has to import another one before it can use it."""

    return FAMILIES.get(language or "") in _MODULAR


class FileLinker:
    """The certain links of single files, with their lines."""

    def __init__(
        self, root: Path, index: Index, max_file_bytes: int, places: Mapping[str, Path]
    ) -> None:
        """`places` says where a file is, when it is not in `root`."""

        self._linker = _Linker(root, index, max_file_bytes, places)
        self._has_bases = False

    def settings(self, paths: Iterable[str]) -> object:
        return self._linker.scripts.settings(paths)

    def has_cut_settings(self, paths: Iterable[str]) -> bool:
        return self._linker.scripts.has_cut(paths)

    def uses(self, path: str) -> Iterator[FileUse]:
        linker = self._linker
        file = linker.files.get(path)
        if file is None:
            return
        rows = linker.index.connection.execute(
            "SELECT line, kind, src_id, name, qualifier, is_dynamic FROM refs "
            "WHERE path = ? ORDER BY ord",
            (path,),
        ).fetchall()
        imports = iter(file.imports)
        for line, kind, src, name, qualifier, is_dynamic in rows:
            if kind == EdgeKind.IMPORT:
                found = linker._import(file, next(imports))
            elif file.family in _MODULAR:
                continue  # It needs an import, which is in here already.
            else:
                self._load_bases()
                use = _Use(path, src, name, qualifier, is_dynamic)
                if kind == EdgeKind.INHERIT:
                    found = linker._inherited_base(use, linker._base(use))
                else:
                    found = linker._link(use, linker._shared_scope(path, src))
            is_certain = found.resolution in {Resolution.EXACT, Resolution.CONFIG}
            ends = [t.partition("::")[0] for t in found.targets]
            files = tuple(dict.fromkeys(end for end in ends if is_certain and end in linker.files))
            # A namespace of the repository has no target. In C#, a package can add to it.
            is_namespace = file.family in {"java", "php"} and not found.targets
            yield FileUse(
                line, EdgeKind(kind), qualifier or "", name, files, bool(files) or is_namespace
            )

    def _load_bases(self) -> None:
        if not self._has_bases:
            deque(self._linker._inherits(), maxlen=0)
            self._has_bases = True


class _Linker:
    def __init__(
        self,
        root: Path,
        index: Index,
        max_file_bytes: int,
        places: Mapping[str, Path] | None = None,
    ) -> None:
        self.index = index
        self.files: dict[str, _File] = {}
        self.symbols: dict[str, _Symbol] = {}
        # Ids by space and qualified name. The space is the file or, without modules, the language.
        self.defined: dict[tuple[str, str], list[_Symbol]] = defaultdict(list)
        self.members: dict[tuple[str, str], list[_Symbol]] = defaultdict(list)
        # What each type of Java and C# has inside, without its constructors.
        self.contents: dict[tuple[str, str], dict[str, list[_Symbol]]] = defaultdict(dict)
        self.namespaces: set[tuple[str, str]] = set()
        self.containers: set[tuple[str, str]] = set()  # what has definitions or imports inside
        self.bases: dict[str, list[_Found]] = {}
        self.names: set[tuple[str, str]] = set()  # last parts of qualified names, by language
        self._open: dict[str, bool] = {}
        self._lineages: dict[str, _Lineage] = {}
        self._star_targets: dict[str, tuple[_Found | None, ...]] = {}
        self._stars: dict[str, tuple[dict[str, Resolution], Resolution]] = {}
        self._tops: dict[str, set[str]] | None = None
        self._top_level: dict[tuple[str, str], _Found | None] = {}
        self._known_stars: dict[str, list[str]] = {}
        self._inner_stars: dict[tuple[str, str], bool] = {}
        self._exports: dict[tuple[str, str], _Found | None] = {}

        hashes: dict[str, str] = {}
        for path, sha256, language in index.connection.execute(
            "SELECT path, sha256, language FROM files ORDER BY path"
        ):
            hashes[path] = sha256
            if family := FAMILIES.get(language):
                self.files[path] = _File(path, family)
        self._load_symbols()
        self._load_imports()
        self.python = PythonModules([p for p, f in self.files.items() if f.family == "python"])
        self.scripts = ScriptModules(root, hashes, max_file_bytes, places)

    def _load_symbols(self) -> None:
        for *fields, kind, is_exported, params in self.index.connection.execute(
            "SELECT id, path, name, qualname, kind, is_exported, params FROM symbols "
            "ORDER BY path, line_start, id"
        ):
            identifier, path, name, qualname = fields
            symbol = _Symbol(
                identifier, path, _KINDS[kind], name, qualname, bool(is_exported), params
            )
            family = self.files[path].family
            self.symbols[identifier] = symbol
            space = path if family in _MODULAR else family
            defined = self.defined[space, qualname]
            _add(defined, symbol)
            if symbol.kind is SymbolKind.METHOD or (
                family == "script" and symbol.kind is SymbolKind.FUNCTION
            ):
                _add(self.members[family, name], symbol)
            prefix, _, last = qualname.rpartition(".")
            self.names.add((family, last))
            if family in _OVERLOADED and prefix.rpartition(".")[2] != last:
                self.contents[family, prefix][last] = defined
            names = self.containers if family in _MODULAR else self.namespaces
            while prefix and (space, prefix) not in names:
                names.add((space, prefix))
                prefix = prefix.rpartition(".")[0]
        self.containers |= self.namespaces

    def _load_imports(self) -> None:
        for path, src, module, name, alias in self.index.connection.execute(
            "SELECT path, src_id, qualifier, name, alias FROM refs WHERE kind = 'import' "
            "ORDER BY path, ord"
        ):
            scope = self._scope(src)
            self.files[path].add(_Import(src, scope, module, name, alias))
            if scope:
                self.containers.add((self._space(path), scope))

    def _uses(self, kind: str, path: str | None = None) -> Iterator[tuple[Any, ...]]:
        """Rows with the fields of `_Use`, in source order: the first base class comes first."""

        query = "SELECT path, src_id, name, qualifier, is_dynamic FROM refs WHERE kind = ?"
        if path is None:
            return self.index.connection.execute(f"{query} ORDER BY path, ord", (kind,))
        return self.index.connection.execute(f"{query} AND path = ? ORDER BY ord", (kind, path))

    def _space(self, path: str) -> str:
        family = self.files[path].family
        return path if family in _MODULAR else family

    def _scope(self, src: str) -> str:
        symbol = self.symbols.get(src)
        return symbol.qualname if symbol else ""

    # Edges

    def edges(self) -> Iterator[EdgeRow]:
        calls = self._calls(self._uses("call"))
        return chain(self._imports(), self._inherits(), self._dispatches(), calls)

    def _imports(self) -> Iterator[EdgeRow]:
        for file in self.files.values():
            for item in file.imports:
                yield from _edges(item.src, EdgeKind.IMPORT, self._import(file, item))

    def calls(self, paths: Collection[str]) -> Iterator[EdgeRow]:
        deque(self._inherits(), maxlen=0)  # calls need the base classes
        for path in sorted(paths):
            yield from self._calls(self._uses("call", path))

    def _inherits(self) -> Iterator[EdgeRow]:
        # Bases are found without inherited names, so that their order does not matter.
        uses = [_Use._make(row) for row in self._uses("inherit")]
        first = [self._base(use) for use in uses]
        # A class inside a class can have a base that the outer class inherits, which can depend
        # on the base of another class.
        found = first
        for _ in range(_MAX_BASE_ROUNDS):
            self._set_bases(uses, found)
            better = [self._inherited_base(*item) for item in zip(uses, first, strict=True)]
            if better == found:
                break
            found = better
        else:
            self._set_bases(uses, found)
        for use, base in zip(uses, found, strict=True):
            yield from _edges(use.src, EdgeKind.INHERIT, base)

    def _set_bases(self, uses: list[_Use], found: list[_Found]) -> None:
        self.bases.clear()
        self._open.clear()
        self._lineages.clear()
        for use, base in zip(uses, found, strict=True):
            bases = self.bases.setdefault(use.src, [])
            if len(bases) <= _MAX_BASES:  # One more than are used.
                bases.append(base)

    def _inherited_base(self, use: _Use, base: _Found) -> _Found:
        """`base`, unless a class around `use` inherits a type with that name, which hides it."""

        file = self.files[use.path]
        own = self._scope(use.src).rpartition(".")[0]
        if file.family not in _OVERLOADED or use.qualifier or not own:
            return base
        others = []
        visits = 0
        namespace = file.namespace(own)
        for prefix in _prefixes(own):
            if len(prefix) <= len(namespace) or use.name in self.contents.get(
                (file.family, prefix), ()
            ):
                break
            cls = next(iter(self.defined.get((file.family, prefix), ())), None)
            if cls is None or cls.kind not in _TYPES:
                continue
            visits += len(self._lineage(cls))
            if visits > _MAX_ENCLOSING_VISITS:
                return _weaken(base, Resolution.HEURISTIC)
            other = self._inherited(cls, use.name, set())
            if other and other.targets and not self._is_callable(other.targets[0]):
                others.append(other)
        if not others:
            return base
        is_known = not base.targets[0].startswith(UNRESOLVED_PREFIX)
        combined = _combine([base, *others] if is_known else others)
        if combined and combined.targets:
            return combined
        return _weaken(base, Resolution.HEURISTIC)

    def _calls(self, rows: Iterable[tuple[Any, ...]]) -> Iterator[EdgeRow]:
        # This loop runs for every call of the repository, so it does little for a repeated one.
        path = src = scope = ""
        scopes: dict[str, dict[tuple[Any, ...], _Found]] = {}  # answers of this file, by scope
        known: dict[tuple[Any, ...], _Found] = {}
        call = EdgeKind.CALL
        for row in rows:
            if row[1] != src:
                if row[0] != path:
                    path, scopes = row[0], {}
                src = row[1]
                scope = self._shared_scope(path, src)
                known = scopes.setdefault(scope, {})
            key = row[2:]
            found = known.get(key)
            if found is None:
                found = known[key] = self._link(_Use(*row), scope)
            for target in found.targets:
                yield src, target, call, found.resolution

    def _shared_scope(self, path: str, src: str) -> str:
        """A name means the same in every method of a class that defines nothing itself."""

        symbol = self.symbols.get(src)
        if symbol is None:
            return ""
        scope = symbol.qualname
        owner = scope.rpartition(".")[0]
        if symbol.kind is not SymbolKind.METHOD or not owner:
            return scope  # A class inside a class has its own base classes.
        space = self._space(path)
        is_in_class = any(o.kind in _TYPES for o in self.defined.get((space, owner), ()))
        return owner if is_in_class and (space, scope) not in self.containers else scope

    def _dispatches(self) -> Iterator[EdgeRow]:
        """A call of a base method can run the method that overrides it."""

        for method in self.symbols.values():
            owner = method.qualname.rpartition(".")[0]
            if method.kind is not SymbolKind.METHOD or not owner or method.name in _CONSTRUCTORS:
                continue
            classes = self.defined.get((self._space(method.path), owner), ())
            if self.files[method.path].family != "csharp":
                classes = [c for c in classes if c.path == method.path and c.id in self.bases]
            else:
                classes = classes[:1]  # The parts of a partial class have the same base types.
            for cls in classes:
                if cls.kind in _TYPES:
                    for target in self._overridden(cls, method):
                        yield target, method.id, EdgeKind.DISPATCH, Resolution.HEURISTIC

    def _overridden(self, cls: _Symbol, method: _Symbol) -> Iterable[str]:
        if self.files[cls.path].family not in _OVERLOADED:
            found = self._inherited(cls, method.name, set())
            return [t for t in found.targets if t in self.symbols] if found else []
        # The closest of each base type. They override those further up.
        closest: list[str] = []
        for base in self._bases(cls)[:_MAX_BASES]:
            for target in base.targets:
                if target in self.symbols:
                    for _, contents, _ in self._lineage(self.symbols[target]):
                        methods = contents.get(method.name, ())
                        ids = [s.id for s in methods if s.params == method.params]
                        if ids:
                            closest += [i for i in ids if i != method.id]
                            break
        return closest[:_MAX_OVERRIDDEN]

    def _import(self, file: _File, item: _Import) -> _Found:
        if item.module == UNNAMED:
            return _unresolved(UNNAMED, Resolution.DYNAMIC)
        if item.module is None:
            # `export { run }`, which is not an import of something else.
            found = self._lexical(file, "", item.name) if item.src != file.path else None
            return found or _NOTHING
        if file.family == "php" and item.alias is None:
            return self._included(file, item.module)
        if file.family not in _MODULAR:
            return self._import_name(file, item, item.module)
        module = self._module(file, item.module)
        if module is None:
            submodule = self._submodule(file, item)
            return submodule or _unresolved(item.module)
        target = module.targets[0]
        if item.name == "*" or target not in self.files:
            return module
        found = self._exported(target, item.name) or self._submodule(file, item)
        if found is None:
            return module  # For example a constant.
        targets = found.targets
        if not any(t == target or t.startswith(f"{target}::") for t in targets):
            targets = (target, *targets)  # Exported again by the module.
        return _Found(targets, _weakest(module.resolution, found.resolution))

    def _import_name(self, file: _File, item: _Import, module: str) -> _Found:
        full = module if item.name == "*" else f"{module}.{item.name}"
        found = self._named(file.family, full)
        if found is None and item.name != "*":
            found = self._named(file.family, module)  # a constant of a class
        if found:
            return found
        if (file.family, module) in self.namespaces:
            return _NOTHING if item.alias == "*" else _unresolved(full)
        return _Found((EXTERNAL_PREFIX + module,), Resolution.EXACT)

    def _included(self, file: _File, target: str) -> _Found:
        """A PHP file. The parser writes `/b.php` for `__DIR__ . "/b.php"`."""

        directory = file.path.rpartition("/")[0]
        found = self.scripts.beside(directory, target)
        if found is None:
            return _unresolved(target)
        is_certain = target.startswith("/")
        return _Found((found,), Resolution.EXACT if is_certain else Resolution.HEURISTIC)

    def _base(self, use: _Use) -> _Found:
        # A class is not inside itself, and only a type can be a base.
        found = self._link(use, self._scope(use.src).rpartition(".")[0])
        targets = [t for t in found.targets if t != use.src and not self._is_callable(t)]
        return _Found(tuple(targets), found.resolution) if targets else _unresolved(use.name)

    def _is_callable(self, target: str) -> bool:
        symbol = self.symbols.get(target)
        return symbol is not None and symbol.kind in {SymbolKind.FUNCTION, SymbolKind.METHOD}

    def _link(self, use: _Use, scope: str) -> _Found:
        file = self.files[use.path]
        if use.is_dynamic and use.qualifier is None:
            return _unresolved(use.name, Resolution.DYNAMIC)
        if scope.count(".") > _MAX_DEPTH:
            return _unresolved(use.name)
        if use.qualifier == UNNAMED_SCOPE:
            # The unknown base of the unnamed class can also be the one with that method.
            names = (
                self._bare(file, scope, use.name),
                self._by_name(file.family, use.name, is_method=True),
            )
            found = _combine([name for name in names if name])
            found = _weaken(found, Resolution.HEURISTIC) if found else None
        elif use.qualifier is None:
            found = self._bare(file, scope, use.name)
        else:
            found = self._qualified(file, scope, use.qualifier, use.name)
        if found is None and (use.qualifier is not None or file.family == "script"):
            found = self._by_name(file.family, use.name, is_method=use.qualifier is not None)
        if found is None or not found.targets:
            found = _unresolved(use.name)
        return _weaken(found, Resolution.DYNAMIC) if use.is_dynamic else found

    def _by_name(self, family: str, name: str, *, is_method: bool) -> _Found | None:
        """The only method of the repository with this name."""

        symbols = self.members.get((family, name), ())
        if not is_method:
            symbols = [s for s in symbols if s.kind is SymbolKind.FUNCTION]
        return _Found((symbols[0].id,), Resolution.HEURISTIC) if len(symbols) == 1 else None

    # Names

    def _bare(self, file: _File, scope: str, name: str) -> _Found | None:
        # In Python, a `cls` that gets here is a variable: a call of a parameter is dynamic.
        is_self = name in _SELF[file.family] and file.family != "python"
        if is_self or name in _SUPER[file.family]:
            cls, _ = self._class(file, scope)
            if cls is None:
                return None
            if is_self:
                return _Found((cls.id,), Resolution.EXACT)
            return _combine([base for base in self._bases(cls) if base.targets])
        if file.family not in _MODULAR:
            return self._global(file, scope, name)
        found = self._lexical(file, scope, name)
        if (
            found
            and file.family == "script"
            and found.targets[:1]
            and found.targets[0] in self.files
        ):
            # `const shop = require("./shop"); shop()` calls what the module exports.
            called = self._exported(found.targets[0], "default")
            return _weaken(called, found.resolution) if called else found
        return found

    def _qualified(self, file: _File, scope: str, qualifier: str, name: str) -> _Found | None:
        first, _, rest = qualifier.partition(".")
        own, inherited = _SELF[file.family], _SUPER[file.family]
        if first in own or first in inherited:
            cls, is_direct = self._class(file, scope)
            if rest or cls is None:
                return None  # a field, whose type is not known
            find = self._member if first in own else self._inherited
            found = find(cls, name, set())
            return found if is_direct or found is None else _weaken(found, Resolution.HEURISTIC)
        if qualifier == UNNAMED or qualifier.count(".") > _MAX_PARTS:
            return None
        if file.family not in _MODULAR:
            full = f"{qualifier.removesuffix('.')}.{name}"
            if found := self._global(file, scope, full):
                return found
            owner = self._global(file, scope, qualifier) if qualifier != "." else None
            return self._part(owner, name) if owner else None
        parts = qualifier.split(".")
        for size in range(len(parts), 0, -1):
            head = ".".join(parts[:size])
            found = (
                self._lexical(file, scope, head) if size == 1 else self._bound(file, scope, head)
            )
            if found:
                for part in (*parts[size:], name):
                    found = self._part(found, part) if found and found.targets else found
                return found
        return None

    def _part(self, owner: _Found, name: str) -> _Found | None:
        """`name` in a module or a class. None when the owner says nothing about its type."""

        if not owner.targets:
            return owner
        target, *others = owner.targets
        if target.startswith(EXTERNAL_PREFIX):
            return owner
        if others:
            found = _combine([f for t in owner.targets if (f := self._part_of(t, name))])
        else:
            found = self._part_of(target, name)
        if found is None:
            symbol = self.symbols.get(target)
            return None if symbol and symbol.kind not in _TYPES else _NOTHING
        return _weaken(found, owner.resolution)

    def _part_of(self, target: str, name: str) -> _Found | None:
        if symbol := self.symbols.get(target):
            return self._member(symbol, name, set()) if symbol.kind in _TYPES else None
        return self._exported(target, name) if target in self.files else None

    def _class(self, file: _File, scope: str) -> tuple[_Symbol | None, bool]:
        """The class around `scope`, and whether `scope` is directly in it."""

        space = self._space(file.path)
        for prefix in _prefixes(scope):
            if prefix.endswith(UNNAMED_SCOPE):
                break
            for symbol in self.defined.get((space, prefix), ()):
                if symbol.kind in _TYPES and symbol.path == file.path:
                    return symbol, "." not in scope[len(prefix) + 1 :]
        return None, False

    def _member(self, cls: _Symbol, name: str, seen: set[str]) -> _Found | None:
        family = self.files[cls.path].family
        if family in _OVERLOADED:
            return self._overloads(cls, name, self._lineage(cls))
        own = self.defined.get((self._space(cls.path), f"{cls.qualname}.{name}"))
        return _group(own) if own else self._inherited(cls, name, seen)

    def _overloads(self, cls: _Symbol, name: str, lineage: _Lineage) -> _Found | None:
        """The methods that `name` can mean, in Java and C#.

        A method with as many parameters as a closer one probably overrides it, so it only makes
        the answer less certain.
        """

        family = self.files[cls.path].family
        symbols: list[_Symbol] = []
        limit = closest = Resolution.EXACT
        # A name with dots is a member of a type inside this one.
        is_nested = "." in name
        for qualname, contents, resolution in lineage:
            found = (
                self.defined.get((family, f"{qualname}.{name}"))
                if is_nested
                else contents.get(name)
            )
            if not found:
                continue
            is_type = found[0].kind in _TYPES
            if not symbols:
                symbols, limit, closest = found, resolution, resolution
                if is_type:
                    break
            elif not is_type:
                limit = Resolution.HEURISTIC
                counts = [symbol.params for symbol in symbols]
                # One of several possible bases does not override another.
                is_other = Resolution.HEURISTIC is resolution is closest
                more = [s for s in found if is_other or s.params not in counts]
                if more and len(symbols) + len(more) <= _MAX_TARGETS:
                    symbols = symbols + more
        if self._is_open(cls):
            limit = Resolution.HEURISTIC  # A base outside the repository can have an overload.
        return _weaken(_group(symbols), limit) if symbols else None

    def _lineage(self, cls: _Symbol) -> _Lineage:
        """A class of Java or C# and its ancestors, closest first."""

        family = self.files[cls.path].family
        if cls.id not in self._lineages:
            lineage: dict[str, Resolution] = {}
            pending = [(cls, Resolution.EXACT)]
            while pending and len(lineage) < _MAX_VISITS:
                symbol, limit = pending.pop()
                if symbol.qualname in lineage:
                    continue
                lineage[symbol.qualname] = limit
                above = [
                    (self.symbols[target], _weakest(limit, self._certainty(base)))
                    for base in self._bases(symbol)[:_MAX_BASES]
                    for target in base.targets
                    if target in self.symbols
                ]
                # The last one comes first. An interface comes after a base class.
                above.sort(key=lambda item: item[0].kind is not SymbolKind.CLASS)
                pending += reversed(above)
            self._lineages[cls.id] = [
                (name, self.contents.get((family, name), {}), limit)
                for name, limit in lineage.items()
            ]
        return self._lineages[cls.id]

    def _certainty(self, base: _Found) -> Resolution:
        """The parts of a partial class are one class."""

        symbols = [self.symbols[target] for target in base.targets if target in self.symbols]
        is_partial = (
            len(symbols) == len(base.targets) > 1
            and len({symbol.qualname for symbol in symbols}) == 1
            and self.files[symbols[0].path].family == "csharp"
        )
        return Resolution.EXACT if is_partial else base.resolution

    def _bases(self, cls: _Symbol) -> list[_Found]:
        if self.files[cls.path].family != "csharp":
            return self.bases.get(cls.id, [])
        # Each part of a partial class can name other base types.
        parts = self.defined.get(("csharp", cls.qualname), ())
        return [base for part in parts for base in self.bases.get(part.id, ())]

    def _inherited(self, cls: _Symbol, name: str, seen: set[str]) -> _Found | None:
        """What the base types define, in the order that they are written."""

        family = self.files[cls.path].family
        if family in _OVERLOADED:
            return self._overloads(cls, name, self._lineage(cls)[1:])
        seen.add(cls.id)
        bases = self._bases(cls)
        is_certain = len(bases) <= _MAX_BASES
        bases = bases[:_MAX_BASES]
        # PHP prefers a trait, wherever it is written, and a base that is not known can be one.
        unclear = [b for b in bases if family == "php" and not self._is_closed(b)]
        classes: list[_Found] = []
        others: list[_Found] = []
        for base in bases:
            for target in base.targets:
                symbol = self.symbols.get(target)
                if symbol is None or symbol.kind not in _TYPES:
                    is_certain = False  # A base outside the repository can define it first.
                elif target not in seen and len(seen) < _MAX_VISITS:
                    if found := self._member(symbol, name, seen):
                        found = _weaken(found, base.resolution)
                        if not is_certain or any(other is not base for other in unclear):
                            found = _weaken(found, Resolution.HEURISTIC)
                        is_class = symbol.kind is SymbolKind.CLASS
                        (classes if is_class else others).append(found)
                    is_certain = is_certain and not self._is_open(symbol)
        # Python can prefer a later base class, and PHP a trait.
        combined = _combine(classes or others)
        if combined and len(seen) >= _MAX_VISITS:
            return _weaken(combined, Resolution.HEURISTIC)  # The search is not complete.
        return combined

    def _is_known(self, base: _Found) -> bool:
        return all(t in self.symbols and self.symbols[t].kind in _TYPES for t in base.targets)

    def _is_closed(self, base: _Found) -> bool:
        return self._is_known(base) and not any(
            self._is_open(self.symbols[target]) for target in base.targets
        )

    def _is_open(self, cls: _Symbol) -> bool:
        """Whether an ancestor is outside the repository, so that it can define any name."""

        if cls.id not in self._open:
            seen, pending = {cls.id}, [cls]
            is_open = False
            while pending and not is_open:
                bases = self._bases(pending.pop())
                is_open = len(bases) > _MAX_BASES
                for base in bases[:_MAX_BASES]:
                    is_open = is_open or not self._is_known(base)
                    pending += [
                        self.symbols[t] for t in base.targets if t not in seen and t in self.symbols
                    ]
                    seen.update(base.targets)
                    is_open = is_open or len(seen) >= _MAX_VISITS
            self._open[cls.id] = is_open
        return self._open[cls.id]

    # Languages where each file is a module

    def _lexical(self, file: _File, scope: str, name: str) -> _Found | None:
        """What a name means inside `scope`: an enclosing definition, else an import."""

        for prefix in _prefixes(scope):
            if not prefix:
                break
            symbols = self.defined.get((file.path, f"{prefix}.{name}"), ())
            # Methods are only visible through an object.
            symbols = [s for s in symbols if s.kind is not SymbolKind.METHOD]
            items = [i for i in file.aliases.get((name, prefix), ()) if i.module]
            if not symbols and not items:
                continue
            if any(o.kind in _TYPES for o in self.defined.get((file.path, prefix), ())):
                continue
            return self._either(file, symbols, items, set())
        if (file.path, name) not in self._top_level:
            self._top_level[file.path, name] = self._at_top_level(file, name)
        return self._top_level[file.path, name]

    def _at_top_level(self, file: _File, name: str) -> _Found | None:
        symbols = self.defined.get((file.path, name), ())
        symbols = [s for s in symbols if s.kind is not SymbolKind.METHOD]
        items = [i for i in file.aliases.get((name, ""), ()) if i.module]
        found = self._either(file, symbols, items, set()) if symbols or items else None
        if file.family == "script":
            return found  # `export * from` binds nothing here.
        if found is None:
            return self._from_stars(file, name, {file.path})
        return self._with_stars(file, name, found, {file.path})

    def _either(
        self, file: _File, symbols: list[_Symbol], items: list[_Import], seen: set[str]
    ) -> _Found:
        """One of the definitions and imports of a name. Which one can depend on a condition."""

        # A search that begins here begins again for each item. Otherwise a stored answer for one
        # would change what is found for the next.
        is_first = not seen
        found = [self._follow(_group(symbols), set() if is_first else seen)] if symbols else []
        for item in items[:_MAX_TARGETS]:
            value = self._value(file, item, set() if is_first else seen)
            if value and value.targets:
                found.append(value)
        combined = _combine(found) or _NOTHING
        is_complete = len(found) == len(items) + bool(symbols)
        return combined if is_complete else _weaken(combined, Resolution.HEURISTIC)

    def _with_stars(self, file: _File, name: str, found: _Found, seen: set[str]) -> _Found:
        """In Python, a later star import replaces a definition or an import."""

        if not file.stars:
            return found
        other = self._from_stars(file, name, seen)
        if other and other.targets:
            return _combine([found, other]) or found
        return _weaken(found, self._star_modules(file)[1])

    def _bound(self, file: _File, scope: str, name: str) -> _Found | None:
        items = [i for prefix in _prefixes(scope) for i in file.aliases.get((name, prefix), ())]
        return self._either(file, [], items, set()) if items else None

    def _value(self, file: _File, item: _Import, seen: set[str]) -> _Found | None:
        """What an import of `file` binds to its alias."""

        if item.module is None:
            symbols = [
                s
                for s in self.defined.get((file.path, item.name), ())
                if s.kind is not SymbolKind.METHOD and s.id != item.src
            ]
            aliases = (
                file.aliases.get((item.name, s), ()) for s in dict.fromkeys(("", item.scope))
            )
            items = [i for found in aliases for i in found if i.module is not None]
            return self._either(file, symbols, items, seen) if symbols or items else None
        module = self._module(file, item.module)
        if module is None:
            return self._submodule(file, item)
        if item.name == "*" or module.targets[0] not in self.files:
            return module
        found = self._exported(module.targets[0], item.name, seen) or self._submodule(file, item)
        return _weaken(found, module.resolution) if found else _NOTHING

    def _module(self, file: _File, name: str) -> _Found | None:
        modules = self.python if file.family == "python" else self.scripts
        module = modules.find(file.path, name)
        return _Found((module.target,), module.resolution) if module else None

    def _submodule(self, file: _File, item: _Import) -> _Found | None:
        """`b` in `from a import b` can be the file `a/b.py`."""

        if file.family != "python" or item.module is None or item.name == "*":
            return None
        dot = "" if item.module.endswith(".") else "."
        found = self._module(file, f"{item.module}{dot}{item.name}")
        is_local = found is not None and found.targets[0] in self.files
        return found if is_local else None

    def _exported(self, path: str, name: str, seen: set[str] | None = None) -> _Found | None:
        """What `import { name }` from the file gives."""

        key = (path, name)
        # Inside a cycle the answer depends on where the search began, so only whole searches
        # are stored and used.
        is_first = not seen
        if is_first and key in self._exports:
            return self._exports[key]
        seen = set() if seen is None else seen
        visit = f"{path}\n{name}"
        if visit in seen or len(seen) >= _MAX_VISITS:
            return None
        seen.add(visit)
        file = self.files[path]
        found = self._own_export(file, name, seen)
        if found is None or (file.family == "script" and not self._is_public(path, name)):
            found = self._from_stars(file, name, seen) or found
        elif file.family == "python":
            found = self._with_stars(file, name, found, seen)
        if is_first:
            self._exports[key] = found
        return found

    def _is_public(self, path: str, name: str) -> bool:
        return any(symbol.is_exported for symbol in self.defined.get((path, name), ()))

    def _own_export(self, file: _File, name: str, seen: set[str]) -> _Found | None:
        """A name that the file defines or imports by name."""

        symbols = self.defined.get((file.path, name), [])
        if file.family == "python":
            items = file.aliases.get((name, ""), [])
            return self._either(file, symbols, items, seen) if symbols or items else None
        if symbols:
            found = self._follow(_group(symbols), seen)
            is_public = self._is_public(file.path, name)
            return found if is_public else _weaken(found, Resolution.HEURISTIC)
        if name == "default":
            # A CommonJS module is its own default export.
            exports = self.defined.get((file.path, "exports"))
            return (
                self._follow(_group(exports), seen)
                if exports
                else _Found((file.path,), Resolution.HEURISTIC)
            )
        return None

    def _from_stars(self, file: _File, name: str, seen: set[str]) -> _Found | None:
        """What `from module import *` or `export * from` gives.

        `seen` must not be empty: a stored answer would hide how far the search has come.
        """

        if not file.stars or (file.family == "script" and name == "default"):
            return None  # `export *` leaves out the default export.
        modules, limit = self._star_modules(file)
        if file.family == "python" and (name.startswith("_") or name in _BUILTINS):
            # The module can leave the name out. Then a built-in function keeps its meaning.
            limit = Resolution.HEURISTIC
        definers = self._definers(name)
        paths = [path for path in modules if path in definers]
        found = []
        for path in paths:
            visit = f"*{path}\n{name}"
            if visit in seen:
                continue  # The search that came here before uses it.
            if len(seen) >= _MAX_VISITS:
                limit = Resolution.HEURISTIC
                break
            seen.add(visit)
            value = self._own_export(self.files[path], name, seen)
            if value and value.targets:
                found.append(_weaken(value, modules[path]))
            else:
                limit = Resolution.HEURISTIC
        combined = _combine(found)
        return _weaken(combined, limit) if combined else None

    def _definers(self, name: str) -> Collection[str]:
        """The files that define or import a name at their top level."""

        if self._tops is None:
            tops: dict[str, set[str]] = defaultdict(set)
            for space, qualname in self.defined:
                if "." not in qualname and space in self.files:
                    tops[qualname].add(space)
            for file in self.files.values():
                if file.family == "python":
                    for alias, scope in file.aliases:
                        if not scope:
                            tops[alias].add(file.path)
            self._tops = tops
        return self._tops.get(name, ())

    def _star_modules(self, file: _File) -> tuple[dict[str, Resolution], Resolution]:
        """Every module that the stars of a file reach, and how certain their names can be."""

        if file.path not in self._stars:
            reached: dict[str, Resolution] = {file.path: Resolution.EXACT}
            limit = Resolution.EXACT
            pending = deque([file.path])
            steps = 0
            while pending:
                path = pending.popleft()
                targets = self._star_targets_of(path)
                steps += len(targets)
                if steps > _MAX_STAR_STEPS or len(reached) > _MAX_STARS:
                    limit = Resolution.HEURISTIC
                    break
                for module in targets:
                    if module is None:
                        limit = Resolution.HEURISTIC  # It can define any name too.
                    elif module.targets[0] not in reached:
                        reached[module.targets[0]] = _weakest(reached[path], module.resolution)
                        pending.append(module.targets[0])
            del reached[file.path]
            self._stars[file.path] = reached, limit
        return self._stars[file.path]

    def _star_targets_of(self, path: str) -> tuple[_Found | None, ...]:
        """The files that the stars of a file name, with None for what is not known."""

        if path not in self._star_targets:
            file = self.files[path]
            modules = [
                self._module(file, item.module) if item.module else None
                for item in file.stars[:_MAX_STARS]
            ]
            found = {m if m and m.targets[0] in self.files else None: None for m in modules}
            if len(file.stars) > _MAX_STARS:
                found[None] = None
            self._star_targets[path] = tuple(found)
        return self._star_targets[path]

    def _follow(self, found: _Found, seen: set[str]) -> _Found:
        """The definition behind `export { run as start }` or `module.exports = run`."""

        if len(found.targets) != 1:
            return found
        symbol = self.symbols.get(found.targets[0])
        if symbol is None or symbol.kind is not SymbolKind.EXPORT or symbol.id in seen:
            return found
        file = self.files[symbol.path]
        items = file.locals.get(symbol.id, ())
        # `module.exports = { a, b }` has several and is none of them.
        if len(items) != 1 or len(seen) >= _MAX_VISITS:
            return found
        seen.add(symbol.id)
        value = self._value(file, items[0], seen)
        return _weaken(value, found.resolution) if value and value.targets else found

    # Languages where a full name is unique in the program

    def _named(self, family: str, name: str) -> _Found | None:
        symbols = self.defined.get((family, name))
        if not symbols:
            return None
        owner, _, last = name.rpartition(".")
        if family in _OVERLOADED and self._is_callable(symbols[0].id):
            classes = [s for s in self.defined.get((family, owner), ()) if s.kind in _TYPES]
            if classes and last != classes[0].name:
                return self._member(classes[0], last, set())
        return _group(symbols)

    def _global(self, file: _File, scope: str, name: str) -> _Found | None:
        """The meaning of a name with or without dots. A leading dot means it is complete."""

        if name.startswith("."):
            return self._named(file.family, name[1:])
        if (file.family, name.rpartition(".")[2]) not in self.names:
            head, _, rest = name.partition(".")
            found = self._imported(file, head, rest)  # Only a package outside can have it.
            if not found or rest or file.family == "php":
                return found
            return _weaken(found, self._enclosed(file, scope, file.namespace(scope), name)[1])
        own = file.namespace(scope)
        member, limit = None, Resolution.EXACT
        if file.family != "php":
            member, limit = self._enclosed(file, scope, own, name)
        if member is None:
            found = self._outside(file, own, name)
            # A method that a class inherits hides an imported one.
            is_type = found and all(
                t in self.symbols and not self._is_callable(t) for t in found.targets
            )
            return found if found is None or is_type or "." in name else _weaken(found, limit)
        if member.targets and self._is_callable(member.targets[0]):
            # `Order Order() { return new Order(); }` creates the type.
            other = self._outside(file, own, name)
            if other and not any(self._is_callable(target) for target in other.targets):
                return _combine([member, other])
        return member

    def _enclosed(
        self, file: _File, scope: str, own: str, name: str
    ) -> tuple[_Found | None, Resolution]:
        """A member of the classes around `scope`, from the inside out.

        Also how certain names from outside these classes can be.
        """

        limit = Resolution.EXACT
        visits = 0
        for prefix in _prefixes(scope):
            if len(prefix) <= len(own):
                break
            is_constructor = prefix.rpartition(".")[2] == name
            if not is_constructor and (found := self._named(file.family, f"{prefix}.{name}")):
                return _weaken(found, limit), limit
            # An unknown base of an inner class can define the name before an outer one.
            if prefix.endswith(UNNAMED_SCOPE):
                limit = Resolution.HEURISTIC
            for cls in self.defined.get((file.family, prefix), ()):
                if cls.kind in _TYPES:
                    visits += len(self._lineage(cls))
                    if visits > _MAX_ENCLOSING_VISITS:
                        return _NOTHING, Resolution.HEURISTIC
                    if found := self._inherited(cls, name, set()):
                        return _weaken(found, limit), limit
                    if self._is_open(cls):
                        limit = Resolution.HEURISTIC
        return None, limit

    def _outside(self, file: _File, own: str, name: str) -> _Found | None:
        """A name from an import or a namespace."""

        family = file.family
        head, _, rest = name.partition(".")
        imported = self._imported(file, head, rest)
        found = self._named(family, f"{own}.{name}" if own else name)
        around = None
        if family == "csharp" and own:
            outer = (f"{n}.{name}" if n else name for n in _prefixes(own.rpartition(".")[0]))
            around = next((f for n in outer if (f := self._named(family, n))), None)
            if around and self._has_unknown_inner_star(file, own):
                around = _weaken(around, Resolution.HEURISTIC)
        if imported and family == "csharp":
            # A type of a namespace around this code comes before an alias outside of it.
            return _combine([other for other in (found or around, imported) if other])
        if imported or found:
            return imported or found
        modules = [module for module in self._known_stars_of(file) if module != own]
        candidates = [f for m in modules if (f := self._named(family, f"{m}.{name}"))]
        if len(file.stars) > _MAX_STARS:
            candidates = [_weaken(candidate, Resolution.HEURISTIC) for candidate in candidates]
        # An outer namespace comes before or after an import, depending on where that is written.
        candidates += [around] if around else []
        if candidates:
            return _combine(candidates)
        if family == "php" and "." not in name:
            # PHP looks for functions, but not for classes, outside the namespace.
            found = self._named(family, name)
            is_type = found and found.targets and not self._is_callable(found.targets[0])
            return None if is_type else found
        # A full name. Java cannot use a class without a package from inside one.
        is_full = family == "java" and "." in name and (family, head) not in self.defined
        return self._named(family, name) if is_full else None

    def _known_stars_of(self, file: _File) -> list[str]:
        """The namespaces and classes whose members the file sees, without repeats."""

        if file.path not in self._known_stars:
            modules = dict.fromkeys(str(item.module) for item in file.stars[:_MAX_STARS])
            known = [m for m in modules if (file.family, m) in self.namespaces]
            self._known_stars[file.path] = known
        return self._known_stars[file.path]

    def _has_unknown_inner_star(self, file: _File, own: str) -> bool:
        """Whether a C# `using` inside the namespace names one that is not in the repository.

        Its types come before those of the namespaces around it.
        """

        if (file.path, own) not in self._inner_stars:
            modules = [str(item.module) for item in file.stars]
            around = (n for n, module in enumerate(modules) if f"{own}.".startswith(f"{module}."))
            inner = modules[next(around, 0) :]
            is_unknown = any((file.family, module) not in self.namespaces for module in inner)
            self._inner_stars[file.path, own] = is_unknown
        return self._inner_stars[file.path, own]

    def _imported(self, file: _File, head: str, rest: str) -> _Found | None:
        items = file.aliases.get((head, ""), ())
        found = []
        for item in items:
            full = str(item.module) if item.name == "*" else f"{item.module}.{item.name}"
            module = str(item.module)
            if value := self._named(file.family, f"{full}.{rest}" if rest else full):
                found.append(value)
            elif not {(file.family, module), (file.family, full)} & self.namespaces:
                found.append(_Found((EXTERNAL_PREFIX + module,), Resolution.EXACT))
        return _combine(found)


def _add(symbols: list[_Symbol], symbol: _Symbol) -> None:
    if len(symbols) <= _MAX_TARGETS:  # One more than a group can have.
        symbols.append(symbol)


def _edges(src: str, kind: EdgeKind, found: _Found) -> Iterator[EdgeRow]:
    for target in found.targets:
        yield src, target, kind, found.resolution


def _unresolved(name: str, resolution: Resolution = Resolution.HEURISTIC) -> _Found:
    return _Found((UNRESOLVED_PREFIX + name,), resolution)


def _weakest(first: Resolution, second: Resolution) -> Resolution:
    return max(first, second, key=_STRENGTH.__getitem__)


def _weaken(found: _Found, limit: Resolution) -> _Found:
    if limit is Resolution.EXACT or limit is found.resolution:
        return found
    return _Found(found.targets, _weakest(found.resolution, limit))


def _group(symbols: Collection[_Symbol]) -> _Found:
    """Several definitions, such as overloads: which one is meant depends on types."""

    if len(symbols) > _MAX_TARGETS:
        return _NOTHING
    if len(symbols) == 1:
        return _Found((next(iter(symbols)).id,), Resolution.EXACT)
    return _Found(tuple(s.id for s in symbols), Resolution.HEURISTIC)


def _combine(found: Iterable[_Found]) -> _Found | None:
    """Several meanings of one name. None when there are none."""

    values = list(dict.fromkeys(found))
    if len(values) <= 1:
        return values[0] if values else None
    targets = tuple(dict.fromkeys(target for value in values for target in value.targets))
    return _Found(targets, Resolution.HEURISTIC) if len(targets) <= _MAX_TARGETS else _NOTHING


def _prefixes(name: str) -> Iterator[str]:
    """`a.b`, `a` and "" for `a.b`."""

    while name:
        yield name
        name = name.rpartition(".")[0]
    yield ""
