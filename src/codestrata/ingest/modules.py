"""Find the file that a Python, JavaScript or TypeScript import names, without running anything.

`tsconfig.json` and `package.json` belong to the scanned repository. They are read as data, and
can only select files that are already in the index.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import sys
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from codestrata.contracts import EXTERNAL_PREFIX, Resolution
from codestrata.ingest.traverse import read_file

_SCRIPTS = (".ts", ".tsx", ".d.ts", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".json")
# TypeScript code names the compiled file: `./shop.js` can be `shop.ts`.
_COMPILED = {
    ".js": (".ts", ".tsx", ".d.ts"),
    ".jsx": (".tsx",),
    ".mjs": (".mts",),
    ".cjs": (".cts",),
}
_PACKAGE_NAME = re.compile(r"(?:@[\w.~-]+/)?[\w~-][\w.~-]*")
_ENTRY_FIELDS = ("source", "module", "main", "types")
_ENTRIES = ("src/index", "index", "lib/index")
_MAX_EXTENDS = 5
# Limits on what one configuration file can cost. Entries beyond them are ignored.
_MAX_REFERENCES = 50
_MAX_WILDCARDS = 500
_MAX_FALLBACKS = 8
_MAX_TEXT = 1000

_PYTHON = ("/__init__.py", ".py", "/__init__.pyi", ".pyi", ".pyw")
# Directories below a project that usually are on the import path.
_PYTHON_ROOTS = ("lib", "python", "src")
_MAX_MODULE_PARTS = 16
_MAX_PARENTS = 64

# Every pattern consumes to the end when its closing mark is missing, so matching is linear.
_JSON_TEXT = r'"(?:[^"\\]|\\.)*+(?:"|\\?\Z)'
_JSON_COMMENT = re.compile(rf"({_JSON_TEXT})|//[^\n]*|/\*.*?(?:\*/|\Z)", re.DOTALL)
_JSON_COMMA = re.compile(rf"({_JSON_TEXT})|,(?=\s*[}}\]])", re.DOTALL)


class Module(NamedTuple):
    """`target` is a path of the index, or `external:<module>`."""

    target: str
    resolution: Resolution

    @property
    def is_external(self) -> bool:
        return self.target.startswith(EXTERNAL_PREFIX)


class _Paths(NamedTuple):
    """The path settings of one project. All paths are relative to the repository."""

    base: str | None = None
    names: Mapping[str, tuple[str, ...]] | None = None  # without a "*"
    wildcards: tuple[tuple[str, str, tuple[str, ...]], ...] = ()  # before and after the "*"


class _Config(NamedTuple):
    """One `tsconfig.json`, without the files it extends."""

    paths: _Paths
    extends: str | None
    references: tuple[str, ...]
    is_cut: bool = False  # a limit left something out


def external(module: str, resolution: Resolution = Resolution.EXACT) -> Module:
    return Module(EXTERNAL_PREFIX + module, resolution)


class PythonModules:
    def __init__(self, paths: Iterable[str]) -> None:
        self._files: dict[str, str] = {}  # a/b for a/b.py and a/b/__init__.py
        for suffix in _PYTHON:
            for path in paths:
                if path.endswith(suffix):
                    self._files.setdefault(path.removesuffix(suffix), path)
                elif path == suffix[1:]:
                    self._files.setdefault("", path)
        # The first directory that holds a module, and how many do: {"b": ("a", 1)}
        self._roots: dict[str, tuple[str, int]] = {}
        for module in sorted(self._files):
            parts = module.split("/")
            for size in range(1, min(len(parts), _MAX_MODULE_PARTS) + 1):
                name = "/".join(parts[-size:])
                root, count = self._roots.get(name, ("/".join(parts[:-size]), 0))
                self._roots[name] = root, count + 1
        self._found: dict[tuple[str, str], Module | None] = {}

    def find(self, importer: str, module: str) -> Module | None:
        directory = posixpath.dirname(importer)
        key = (directory, module)
        if key not in self._found:
            is_relative = module.startswith(".")
            self._found[key] = (self._relative if is_relative else self._absolute)(
                directory, module
            )
        return self._found[key]

    def _relative(self, directory: str, module: str) -> Module | None:
        name = module.lstrip(".")
        parents = directory.split("/") if directory else []
        up = len(module) - len(name) - 1
        if up > len(parents):
            return None
        parts = parents[: len(parents) - up] + (name.split(".") if name else [])
        path = self._files.get("/".join(parts))
        return None if path is None else Module(path, Resolution.EXACT)

    def _absolute(self, directory: str, module: str) -> Module | None:
        top = module.partition(".")[0]
        name = module.replace(".", "/")
        is_standard = top in sys.stdlib_module_names
        if roots := self._reachable(directory, name):
            path = self._files[posixpath.join(max(roots, key=len), name)]
            # Beside a script, a local `queue.py` comes before the standard one.
            is_certain = len(roots) == 1 and not is_standard
            return Module(path, Resolution.EXACT if is_certain else Resolution.HEURISTIC)
        if is_standard:
            return external(top)
        root, count = self._roots.get(name, ("", 0))
        if count == 1 and "/" in name:
            return Module(self._files[posixpath.join(root, name)], Resolution.HEURISTIC)
        if self._reachable(directory, top):
            return None  # The package is here, but this part of it is not.
        is_known = count or top in self._roots
        return external(top, Resolution.HEURISTIC if is_known else Resolution.EXACT)

    def _reachable(self, directory: str, name: str) -> list[str]:
        """The directories with this module that can be on the import path of `directory`."""

        found: dict[str, None] = {}  # `src` is one directory, also when seen from inside it
        for _ in range(_MAX_PARENTS):
            for root in (directory, *(posixpath.join(directory, d) for d in _PYTHON_ROOTS)):
                # The inside of a package is not on the path.
                if posixpath.join(root, name) in self._files and root not in self._files:
                    found[root] = None
            if not directory:
                break
            directory = posixpath.dirname(directory)
        return list(found)


_CONFIGS = ("tsconfig.json", "jsconfig.json")


class ScriptModules:
    def __init__(
        self,
        root: Path,
        hashes: Mapping[str, str],
        max_bytes: int,
        places: Mapping[str, Path] | None = None,
    ) -> None:
        """`places` says where a file is, when it is not in `root`."""

        self._root = root
        self._places = places or {}
        self._hashes = hashes  # SHA-256 by path
        self._max_bytes = max_bytes
        self._configs: dict[str, _Config] = {}
        self._unread: set[str] = set()
        self._paths: dict[str, tuple[_Paths, ...]] = {}  # by directory
        self._found: dict[tuple[str, str], Module | None] = {}
        self._packages: dict[str, list[tuple[str, tuple[str, ...]]]] = {}  # directory, entries
        for path in sorted(hashes):
            if posixpath.basename(path) == "package.json":
                data = self._read(path)
                name = data.get("name")
                if isinstance(name, str):
                    entries = tuple(t for f in _ENTRY_FIELDS if (t := _text(data.get(f))))
                    package = (posixpath.dirname(path), entries)
                    self._packages.setdefault(name, []).append(package)

    def find(self, importer: str, module: str) -> Module | None:
        directory = posixpath.dirname(importer)
        key = (directory, module)
        if key not in self._found:
            self._found[key] = self._find(directory, module.partition("?")[0])
        return self._found[key]

    def settings(self, paths: Iterable[str]) -> object:
        """What decides where an import leads: the packages, and the settings in `paths`."""

        return self._packages, {path: self._config(path) for path in paths if path in self._hashes}

    def has_cut(self, paths: Iterable[str]) -> bool:
        """Whether something in these settings was left out, or could not be read."""

        paths = list(paths)
        for path in paths:
            if path in self._hashes:
                self._config(path)
        # Any other JSON file can have any content.
        if self._unread.intersection(paths) and self._unread.intersection(paths, self._used()):
            return True
        for path in paths:
            following: str | None = path if path in self._hashes else None
            for _ in range(_MAX_EXTENDS + 1):
                if following is None:
                    break
                config = self._config(following)
                if config.is_cut:
                    return True
                following = config.extends
            else:
                return True
        return False

    def _used(self) -> set[str]:
        """The files that decide where an import leads."""

        names = {*_CONFIGS, "package.json"}
        pending = [path for path in self._hashes if posixpath.basename(path) in names]
        found = set(pending)
        while pending:
            config = self._config(pending.pop())
            following = {*config.references, *filter(None, [config.extends])} - found
            found |= following
            pending += following
        return found

    def beside(self, directory: str, path: str) -> str | None:
        """An exact file name, relative to `directory`."""

        name = posixpath.normpath(posixpath.join(directory, path.lstrip("/")))
        return name if name in self._hashes else None

    def _find(self, directory: str, module: str) -> Module | None:
        if module.startswith(("./", "../")) or module in {".", ".."}:
            path = self._file(posixpath.join(directory, module))
            return None if path is None else Module(path, Resolution.EXACT)
        if module.startswith("node:"):
            return external(module)
        for settings in self._settings(directory):
            for candidate in _candidates(settings, module):
                if path := self._file(candidate):
                    return Module(path, Resolution.CONFIG)
        name = _PACKAGE_NAME.match(module)
        if name is None or module[name.end() :][:1] not in {"", "/"}:
            return None
        return self._package(name[0], module[name.end() + 1 :]) or external(name[0])

    def _package(self, name: str, inside: str) -> Module | None:
        """A package of this repository, as in a workspace."""

        packages = self._packages.get(name)
        if not packages:
            return None
        directory, entries = packages[0]
        options = [inside, f"src/{inside}"] if inside else [*entries, *_ENTRIES]
        found = (self._file(posixpath.join(directory, option)) for option in options)
        path = next(filter(None, found), posixpath.join(directory, "package.json"))
        return Module(path, Resolution.CONFIG if len(packages) == 1 else Resolution.HEURISTIC)

    def _file(self, path: str) -> str | None:
        path = posixpath.normpath(path)
        if path in self._hashes:
            return path
        stem, extension = posixpath.splitext(path)
        names = [stem + other for other in _COMPILED.get(extension, ())]
        names += [path + other for other in _SCRIPTS]
        names += [posixpath.normpath(f"{path}/index{other}") for other in _SCRIPTS]
        return next((name for name in names if name in self._hashes), None)

    def _settings(self, directory: str) -> tuple[_Paths, ...]:
        """The settings of the nearest configuration and of the projects it refers to."""

        passed = []
        while directory not in self._paths:
            names = (posixpath.join(directory, name) for name in _CONFIGS)
            path = next((name for name in names if name in self._hashes), None)
            if path is not None:
                projects = [path, *self._config(path).references]
                self._paths[directory] = tuple(self._merged(project) for project in projects)
            elif not directory:
                self._paths[directory] = ()
            else:
                passed.append(directory)
                directory = posixpath.dirname(directory)
        for other in passed:
            self._paths[other] = self._paths[directory]
        return self._paths[directory]

    def _merged(self, path: str) -> _Paths:
        """A setting that is missing comes from the configuration that this one extends."""

        config = self._config(path)
        paths = config.paths
        for _ in range(_MAX_EXTENDS):
            if config.extends is None:
                break
            config = self._config(config.extends)
            if paths.base is None:
                paths = paths._replace(base=config.paths.base)
            if paths.names is None:
                paths = _Paths(paths.base, config.paths.names, config.paths.wildcards)
        return paths

    def _config(self, path: str) -> _Config:
        if path not in self._configs:
            data = self._read(path)
            options = data.get("compilerOptions")
            options = options if isinstance(options, dict) else {}
            listed = data.get("references")
            targets = [item.get("path") for item in _list(listed) if isinstance(item, dict)]
            references = [found for t in targets if (found := self._config_path(path, t))]
            self._configs[path] = _Config(
                _read_paths(posixpath.dirname(path), options),
                self._config_path(path, data.get("extends")),
                tuple(dict.fromkeys(references)),
                _is_cut(options.get("paths"), listed, data.get("extends")),
            )
        return self._configs[path]

    def _config_path(self, path: str, target: object) -> str | None:
        if not (text := _text(target)):
            return None
        name = posixpath.normpath(posixpath.join(posixpath.dirname(path), text))
        options = (name, f"{name}.json", posixpath.normpath(f"{name}/tsconfig.json"))
        # Only JSON: `Index.interface` relies on it to notice every changed setting.
        return next((o for o in options if o.endswith(".json") and o in self._hashes), None)

    def _read(self, path: str) -> dict[str, Any]:
        data = self._json(path)
        if isinstance(data, dict):
            return data
        self._unread.add(path)
        return {}

    def _json(self, path: str) -> object:
        content = read_file(self._places.get(path, self._root / path), self._max_bytes)
        # The index must not depend on text that it has not seen.
        if content is None or hashlib.sha256(content).hexdigest() != self._hashes[path]:
            return None
        try:
            text = _JSON_COMMENT.sub(r"\1", content.decode("utf-8-sig"))
            return json.loads(_JSON_COMMA.sub(r"\1", text))
        except (ValueError, RecursionError):
            return None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and len(value) <= _MAX_TEXT else None


def _list(value: object) -> list[Any]:
    return value[:_MAX_REFERENCES] if isinstance(value, list) else []


def _is_cut(paths: object, references: object, extends: object) -> bool:
    if extends is not None and _text(extends) is None:
        return True  # A list of files is not read.
    if isinstance(references, list) and len(references) > _MAX_REFERENCES:
        return True
    if not isinstance(paths, dict):
        return False
    return sum("*" in pattern for pattern in paths) > _MAX_WILDCARDS or any(
        isinstance(listed, list) and len(listed) > _MAX_FALLBACKS for listed in paths.values()
    )


def _read_paths(directory: str, options: dict[str, Any]) -> _Paths:
    base = _text(options.get("baseUrl"))
    base = None if base is None else posixpath.join(directory, base)
    paths = options.get("paths")
    if not isinstance(paths, dict):
        return _Paths(base)
    names: dict[str, tuple[str, ...]] = {}
    wildcards: list[tuple[str, str, tuple[str, ...]]] = []
    for pattern, listed in paths.items():
        targets = [text for t in _list(listed)[:_MAX_FALLBACKS] if (text := _text(t))]
        files = tuple(posixpath.join(directory if base is None else base, t) for t in targets)
        before, star, after = pattern.partition("*")
        if not star:
            names[pattern] = files
        elif len(pattern) <= _MAX_TEXT and len(wildcards) < _MAX_WILDCARDS:
            wildcards.append((before, after, files))
    # As TypeScript does, prefer the longest text before the "*".
    return _Paths(base, names, tuple(sorted(wildcards, key=lambda item: -len(item[0]))))


def _candidates(settings: _Paths, module: str) -> Iterator[str]:
    targets = (settings.names or {}).get(module)
    if targets is not None:
        yield from targets
    else:
        for before, after, files in settings.wildcards:
            is_long_enough = len(module) >= len(before) + len(after)
            if is_long_enough and module.startswith(before) and module.endswith(after):
                middle = module[len(before) : len(module) - len(after)]
                yield from (file.replace("*", middle, 1) for file in files)
                break
    if settings.base is not None:
        yield posixpath.join(settings.base, module)
