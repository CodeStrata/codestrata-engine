"""Declared dependencies, from the manifests and lock files of the repository.

Nothing is looked up on a network. So the age of a package and its known vulnerabilities stay
unknown here; `--ingest-sarif` brings in what Trivy or Snyk found.
"""

from __future__ import annotations

import fnmatch
import json
import re
import tomllib
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cache, partial
from itertools import islice
from pathlib import Path
from typing import Any
from urllib.parse import quote
from xml.parsers import expat

from codestrata.analysis.installed import installed_license, read_xml
from codestrata.analysis.licenses import list_version, parse_license
from codestrata.contracts import Role, mask_secrets
from codestrata.db import DependencyRow, Index
from codestrata.ingest.traverse import decode, read_file
from codestrata.rules.model import Signal

_MAX_BYTES = 1024 * 1024
_MAX_LOCK_BYTES = 16 * 1024 * 1024
_MAX_PACKAGES = 50_000
_MAX_TEXT = 1_000


@dataclass(frozen=True)
class Declaration:
    """A package that a manifest asks for, or that a lock file has chosen."""

    ecosystem: str
    name: str
    requirement: str
    path: str
    line: int | None = None
    # Two declarations are compared only within one group, such as `devDependencies`.
    group: str = ""
    version: str | None = None  # when only one can be installed
    license: str | None = None
    is_direct: bool = True


@dataclass(frozen=True)
class Licenses:
    """How much is known about the licenses of the packages."""

    packages: int
    # Packages with a valid SPDX expression, of which each license is on the list.
    known: int
    # Each name with the number of its packages.
    not_on_list: Mapping[str, int]
    deprecated: Mapping[str, int]
    spdx_list: str


@dataclass(frozen=True)
class SupplyChain:
    declarations: tuple[Declaration, ...]
    signals: tuple[Signal, ...]
    # Manifests that could not be read.
    unread: tuple[str, ...]
    licenses: Licenses


def read_supply_chain(
    root: Path,
    index: Index,
    *,
    disallowed_licenses: Sequence[str] = (),
    installed: Sequence[Path] = (),
    keep_licenses: bool = False,
) -> SupplyChain:
    """Read all manifests, store the packages, and say what is wrong with them.

    `installed` has folders with installed packages, which know more licenses than lock files.
    With `keep_licenses`, what an earlier run found there still counts.
    """

    declared: list[Declaration] = []
    locked: list[Declaration] = []
    unread = []
    for path, reader, is_lock in _manifests(index):
        content = read_file(root / path, _MAX_LOCK_BYTES if is_lock else _MAX_BYTES)
        try:
            if content is None:
                raise ValueError("unreadable")
            items = list(islice(reader(path, decode(content)), _MAX_PACKAGES))
            found = [_cleaned(item) for item in items if item]
            if len(found) < len(items) or len(items) == _MAX_PACKAGES:
                unread.append(path)
        # A deeply nested file raises RecursionError.
        except (ValueError, RecursionError, expat.ExpatError, KeyError, TypeError):
            unread.append(path)
            continue
        (locked if is_lock else declared).extend(found)
    versions = _locked_versions(locked)
    resolved = [
        replace(item, version=versions.get((_folder(item.path), item.ecosystem, item.name)))
        if item.version is None
        else item
        for item in declared
    ]
    earlier: dict[str, str] = {}
    if keep_licenses:
        # The lock files of the others name the licenses, and are read again.
        query = (
            "SELECT purl, license_spdx FROM dependencies WHERE license_spdx IS NOT NULL "
            "AND ecosystem IN ('pypi', 'maven', 'nuget')"
        )
        earlier.update(index.connection.execute(query).fetchall())
    lookup = cache(partial(installed_license, installed))
    resolved = [_with_license(item, lookup, earlier) for item in resolved]
    locked = [_with_license(item, lookup, earlier) for item in locked]
    licenses = _worst_licenses([*resolved, *locked], disallowed_licenses)
    in_locks = {_purl(item) for item in locked}
    licensed = [*locked, *(item for item in resolved if _purl(item) not in in_locks)]
    lock_places = {(_folder(item.path), item.ecosystem) for item in locked}
    lock_places |= _other_locks(index)
    signals = [
        *_version_signals(declared, lock_places),
        *_repeated_signals(declared),
        *_license_signals(licensed, disallowed_licenses),
    ]
    _store(index, resolved, locked, licenses, disallowed_licenses)
    order = sorted(signals, key=lambda s: (s.name, s.path, s.line or 0, s.subject))
    return SupplyChain(tuple(resolved), tuple(order), tuple(unread), _licenses(licenses))


def _with_license(
    item: Declaration, lookup: Callable[[str, str, str], str | None], earlier: Mapping[str, str]
) -> Declaration:
    if item.license or not item.version:
        return item
    found = lookup(item.ecosystem, item.name, item.version) or earlier.get(_purl(item))
    return _cleaned(replace(item, license=found)) if found else item


def _worst_licenses(
    items: Iterable[Declaration], disallowed: Sequence[str]
) -> dict[str, str | None]:
    """One license for each package. Where two lock files differ, the worse one counts."""

    found: dict[str, set[str]] = defaultdict(set)
    for item in items:
        found[_purl(item)].update({item.license} if item.license else ())
    return {
        purl: min(texts, key=lambda text: (parse_license(text).verdict(disallowed), text))
        if texts
        else None
        for purl, texts in found.items()
    }


def _licenses(packages: Mapping[str, str | None]) -> Licenses:
    unknown: Counter[str] = Counter()
    deprecated: Counter[str] = Counter()
    known = 0
    for text in packages.values():
        if text:
            license_ = parse_license(text)
            unknown.update(license_.unknown)
            deprecated.update(license_.deprecated)
            known += not license_.unknown
    return Licenses(len(packages), known, unknown, deprecated, list_version())


# None stands for a part of the file that was left out.
type _Found = Iterator[Declaration | None]
type _Reader = Callable[[str, str], _Found]


def _manifests(index: Index) -> Iterator[tuple[str, _Reader, bool]]:
    rows = index.connection.execute(
        "SELECT path FROM files WHERE role NOT IN (?, ?, ?) ORDER BY path",
        (Role.TEST, Role.VENDOR, Role.GENERATED),
    )
    for (path,) in rows.fetchall():
        name = path.rpartition("/")[2]
        for pattern, reader, is_lock in _READERS:
            if fnmatch.fnmatchcase(name, pattern):
                yield path, reader, is_lock


def _folder(path: str) -> str:
    return path.rpartition("/")[0]


class _Places:
    """The lines of the names in a manifest, from one pass over its text."""

    def __init__(self, text: str) -> None:
        self._places: dict[str, list[int]] = defaultdict(list)
        for match in re.finditer(r"@?\w[\w./@-]*", text):
            self._places[match[0]].append(match.start())
        self._lines = [match.start() for match in re.finditer("\n", text)]

    def line(self, *names: str) -> int | None:
        """The first line with all names, each after the one before."""

        position = -1
        for name in names:
            places = self._places.get(name, [])
            following = bisect_right(places, position)
            if following == len(places):
                return None
            position = places[following]
        return bisect_right(self._lines, position) + 1


# --- Python

_REQUIREMENT = re.compile(
    r"^([A-Za-z0-9][\w.-]{0,200})\s*(?:\[([^\]]*)\])?\s*(@\s*\S+|[^;#]*?)\s*(;[^#]*)?(?:\s#.*)?$"
)
_COMMIT = re.compile(r"@[0-9a-f]{40}\b|/[0-9a-f]{40}\b|#(?:[0-9a-f]{40})$")


def _python_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _python(path: str, text: str, line: int | None, group: str) -> Declaration | None:
    match = _REQUIREMENT.match(text)
    if match is None:
        return None
    requirement = (match[3] or "").strip("() ")
    exact = re.fullmatch(r"={2,3}\s*([\w.+!-]+)", requirement)
    return Declaration(
        "pypi",
        _python_name(match[1]),
        requirement,
        path,
        line,
        # Requirements for different platforms or extras do not contradict each other.
        f"{group} {match[2] or ''} {match[4] or ''}".strip(),
        exact[1] if exact and "*" not in exact[1] else None,
    )


def _requirements(path: str, text: str) -> _Found:
    for number, line in enumerate(text.split("\n"), start=1):
        line = " ".join(re.split(r"\s#", line.split(" --hash")[0], maxsplit=1)[0].split())
        line = line.rstrip("\\ ")
        if len(line) > _MAX_TEXT:
            yield None
        elif line and line[0] not in "#-" and (item := _python(path, line, number, "")):
            yield item


_LONG_KEY = re.compile(r"""(?:\.[ \t]*+(?:[\w-]++|"(?:[^"\\\n]|\\.)*+"|'[^'\n]*+')[ \t]*+){16}""")


def _toml(text: str) -> dict[str, Any]:
    # The parser keeps every start of a key such as `a.a.a.a`, so a long one fills the memory.
    if _LONG_KEY.search(text):
        raise ValueError("a key has too many parts")
    return tomllib.loads(text)


def _pyproject(path: str, text: str) -> _Found:
    places = _Places(text)
    data = _toml(text)
    project = _dict(data.get("project"))
    # Two tables can have a group with the same name.
    groups = [("dependencies", project.get("dependencies"))]
    for origin in ("optional-dependencies", "dependency-groups"):
        owner = project if origin == "optional-dependencies" else data
        groups += [(f"{origin}.{name}", items) for name, items in _dict(owner.get(origin)).items()]
    for group, items in groups:
        for item in items if isinstance(items, list) else []:
            item = " ".join(item.split()) if isinstance(item, str) else ""
            if len(item) > _MAX_TEXT:
                yield None
                continue
            match = re.match(r"\w[\w.-]*", item)
            if match and (found := _python(path, item, places.line(match[0]), group)):
                yield found
    poetry = _dict(_dict(data.get("tool")).get("poetry"))
    tables = {"dependencies": _dict(poetry.get("dependencies"))}
    for group, table in _dict(poetry.get("group")).items():
        tables[group] = _dict(_dict(table).get("dependencies"))
    for group, table in tables.items():
        for name, value in table.items():
            version = _dict(value).get("version", "") if isinstance(value, dict) else value
            if name != "python" and isinstance(version, str):
                exact = re.fullmatch(r"={0,2}([0-9][\w.+-]*)", version)
                # Poetry reads `*` as any version, and a plain `1.2.3` as just this one.
                has_source = isinstance(value, dict) and {"git", "path", "url"} & value.keys()
                yield Declaration(
                    "pypi",
                    _python_name(name),
                    "path" if has_source else ("" if version == "*" else version),
                    path,
                    places.line(name),
                    group,
                    exact[1] if exact else None,
                )


def _python_lock(path: str, text: str) -> _Found:
    for item in map(_dict, _list(_toml(text).get("package"))):
        if version := _text(item.get("version")):
            yield Declaration(
                "pypi", _python_name(_text(item["name"])), version, path, version=version
            )


# --- JavaScript

_NPM_GROUPS = ("dependencies", "devDependencies", "optionalDependencies")


def _npm(path: str, text: str) -> _Found:
    places = _Places(text)
    data = _dict(json.loads(text))
    for group in _NPM_GROUPS:
        for name, value in _dict(data.get(group)).items():
            if isinstance(value, str):
                exact = re.fullmatch(r"[=v]{0,2}([0-9]+\.[0-9]+\.[0-9]+[\w.+-]*)", value)
                line = places.line(group, name)
                yield Declaration(
                    "npm", name, value.strip(), path, line, group, exact[1] if exact else None
                )


def _npm_lock(path: str, text: str) -> _Found:
    data = _dict(json.loads(text))
    packages = _dict(data.get("packages"))
    direct = {n for group in _NPM_GROUPS for n in _dict(_dict(packages.get("")).get(group))}
    for place, value in packages.items():
        item = _dict(value)
        name = _text(item.get("name")) or place.rpartition("node_modules/")[2]
        version = _text(item.get("version"))
        if "node_modules/" in place and version and not item.get("link"):
            is_direct = name in direct and place == f"node_modules/{name}"
            license_ = _text(item.get("license")) or None
            yield Declaration("npm", name, version, path, None, "", version, license_, is_direct)
    if not packages:
        for name, value in _dict(data.get("dependencies")).items():
            if version := _text(_dict(value).get("version")):
                yield Declaration("npm", name, version, path, version=version)


# --- PHP


def _composer(path: str, text: str) -> _Found:
    places = _Places(text)
    data = _dict(json.loads(text))
    for group in ("require", "require-dev"):
        for name, value in _dict(data.get(group)).items():
            if isinstance(value, str) and "/" in name:
                exact = re.fullmatch(r"v?([0-9]+(?:\.[0-9]+){1,3})", value)
                line = places.line(group, name)
                yield Declaration(
                    "composer", name.lower(), value, path, line, group, exact[1] if exact else None
                )


def _composer_lock(path: str, text: str) -> _Found:
    data = _dict(json.loads(text))
    for item in map(_dict, [*_list(data.get("packages")), *_list(data.get("packages-dev"))]):
        name, version = _text(item.get("name")).lower(), _text(item.get("version")).lstrip("v")
        if name and version:
            licenses = [_text(value) for value in _list(item.get("license"))]
            license_ = " OR ".join(filter(None, licenses)) or None
            yield Declaration("composer", name, version, path, None, "", version, license_)


# --- Java and .NET


_PROPERTY = re.compile(r"\$\{([^${}]{1,200})\}")
_MAX_PROPERTY = 200


def _maven(path: str, text: str) -> _Found:
    places = _Places(text)
    project = read_xml(text)
    properties = {
        item.tag: (item.text or "").strip()[:_MAX_PROPERTY]
        for item in project.iterfind("properties/*")
    }
    for name in ("version", "groupId", "artifactId"):
        of_parent = (project.findtext(f"parent/{name}") or "").strip()[:_MAX_PROPERTY]
        value = (project.findtext(name) or "").strip()[:_MAX_PROPERTY] or of_parent
        properties |= {f"project.{name}": value, f"pom.{name}": value}
        properties[f"project.parent.{name}"] = of_parent
    # A parent or a profile elsewhere can define a property too.
    is_open = project.find("parent") is not None or project.find("profiles") is not None
    for group in ("dependencies", "dependencyManagement/dependencies"):
        for item in project.iterfind(f"{group}/dependency"):
            fields = {child.tag: (child.text or "").strip() for child in item}
            version = fields.get("version", "")[:_MAX_TEXT]
            for _ in range(5):
                if "${" not in version:
                    break
                # Properties that name each other could grow without limit.
                version = _PROPERTY.sub(lambda m: properties.get(m[1]) or m[0], version)[:_MAX_TEXT]
            if is_open and "${" in version:
                version = ""
            artifact = fields.get("artifactId", "")
            kind = " ".join(fields.get(key, "") for key in ("type", "classifier", "scope"))
            is_exact = re.fullmatch(r"[0-9][\w.-]*", version) and "SNAPSHOT" not in version
            yield Declaration(
                "maven",
                f"{fields.get('groupId', '')}:{artifact}",
                # Without a version, a parent or a platform chooses it.
                version or "managed",
                path,
                places.line(artifact),
                f"{group} {kind}".strip(),
                version if is_exact else None,
            )


_GRADLE = re.compile(
    r"""^\s*(\w*(?:[iI]mplementation|[aA]pi|[cC]ompile|[cC]ompileOnly|[rR]untimeOnly))\s*\(?\s*"""
    r"""["']([\w.-]+:[\w.-]+)(?::([^"'@:]+))?[^"']*["']"""
)


def _gradle(path: str, text: str) -> _Found:
    for number, line in enumerate(text.split("\n"), start=1):
        if len(line) > _MAX_TEXT:
            yield None
        if match := _GRADLE.match(line[:_MAX_TEXT]):
            version = match[3] or "managed"
            is_exact = re.fullmatch(r"[0-9][\w.-]*", version) and "SNAPSHOT" not in version
            # A variable of the build script is not known here.
            version = "managed" if "$" in version else version
            yield Declaration(
                "maven", match[2], version, path, number, match[1], version if is_exact else None
            )


def _nuget(path: str, text: str) -> _Found:
    places = _Places(text)
    project = read_xml(text)
    # A condition of the group around it counts too.
    conditions = {project: ""}
    for parent in project.iter():
        for child in parent:
            own = (child.get("Condition") or "")[:_MAX_TEXT]
            conditions[child] = (
                f"{conditions[parent]} {own}"[-_MAX_TEXT:] if own else conditions[parent]
            )
    for item in project.iter("PackageReference"):
        name = item.get("Include") or ""
        version = (item.get("Version") or item.findtext("Version") or "").strip()
        if name:
            exact = re.fullmatch(r"\[?([0-9][\w.+-]*)\]?", version)
            yield Declaration(
                "nuget",
                name,
                "managed" if not version or "$(" in version else version,
                path,
                places.line(name),
                conditions[item],
                exact[1] if exact else None,
            )


_READERS: tuple[tuple[str, _Reader, bool], ...] = (
    ("requirements*.txt", _requirements, False),
    ("pyproject.toml", _pyproject, False),
    ("package.json", _npm, False),
    ("composer.json", _composer, False),
    ("pom.xml", _maven, False),
    ("build.gradle", _gradle, False),
    ("build.gradle.kts", _gradle, False),
    ("*.csproj", _nuget, False),
    ("package-lock.json", _npm_lock, True),
    ("composer.lock", _composer_lock, True),
    ("poetry.lock", _python_lock, True),
    ("uv.lock", _python_lock, True),
)
# Lock files that prove that versions are fixed, but whose content is not read.
_OTHER_LOCKS = {
    "yarn.lock": "npm",
    "pnpm-lock.yaml": "npm",
    "bun.lock": "npm",
    "Pipfile.lock": "pypi",
    "packages.lock.json": "nuget",
    "gradle.lockfile": "maven",
}


def _other_locks(index: Index) -> set[tuple[str, str]]:
    paths = [str(path) for (path,) in index.connection.execute("SELECT path FROM files")]
    names = ((path, path.rpartition("/")[2]) for path in paths)
    return {(_folder(path), _OTHER_LOCKS[name]) for path, name in names if name in _OTHER_LOCKS}


# --- Signals


def _is_mutable(item: Declaration) -> bool:
    text = item.requirement
    if text.startswith(("git+", "git:", "github:", "@ git+", "@git+")) or ".git" in text:
        return not _COMMIT.search(text)
    match item.ecosystem:
        case "npm":
            return text.lower() in {"latest", "next", "beta", "canary"}
        case "maven":
            return text.endswith("-SNAPSHOT") or text in {"LATEST", "RELEASE"} or "+" in text
        case "composer":
            return text.startswith("dev-") or text.endswith(("-dev", "@dev"))
        case "nuget":
            return "*" in text
        case _:
            return False


def _is_unbounded(item: Declaration) -> bool:
    return item.requirement in {"", "*", "x", ">=0", ">=0.0.0"}


def _version_signals(declared: list[Declaration], locks: set[tuple[str, str]]) -> Iterator[Signal]:
    for item in declared:
        folders = [_folder(item.path)]
        while folders[-1]:
            folders.append(_folder(folders[-1]))
        # A workspace has one lock file, in a folder above.
        is_locked = any((folder, item.ecosystem) in locks for folder in folders)
        if "${" in item.requirement:
            yield _signal("dependency-unresolved", item)
        elif _is_mutable(item) and not is_locked:
            yield _signal("dependency-mutable", item)
        elif _is_unbounded(item) and not is_locked:
            yield _signal("dependency-unbounded", item)


def _repeated_signals(declared: list[Declaration]) -> Iterator[Signal]:
    groups: dict[tuple[str, str, str, str], list[Declaration]] = defaultdict(list)
    for item in declared:
        groups[item.path, item.ecosystem, item.name, item.group].append(item)
    for items in groups.values():
        versions = sorted({item.version for item in items if item.version})
        if len(versions) > 1:
            yield _signal("dependency-conflict", items[-1], versions=", ".join(versions))
        elif len(items) > 1 and len({item.requirement for item in items}) == 1:
            yield _signal("dependency-duplicate", items[-1], count=str(len(items)))


def _license_signals(
    licensed: Iterable[Declaration], disallowed: Sequence[str]
) -> Iterator[Signal]:
    for item in licensed:
        if item.license and _license_status(item.license, disallowed) == "denied":
            yield _signal("license-disallowed", item, license=item.license)


def _license_status(license_: str | None, disallowed: Sequence[str]) -> str:
    if not license_ or not disallowed:
        return "unknown"
    return parse_license(license_).verdict(disallowed).name.lower()


def _signal(name: str, item: Declaration, **values: str) -> Signal:
    shown = {"package": item.name, "requirement": item.requirement, "version": item.version or ""}
    # Another version or source is something that nobody has judged yet.
    subject = " ".join([item.ecosystem, item.name, item.group, item.requirement, *values.values()])
    return Signal(name, item.path, item.line, subject, shown | values)


# --- Storage


def _locked_versions(locked: list[Declaration]) -> dict[tuple[str, str, str], str]:
    versions: dict[tuple[str, str, str], str] = {}
    for item in sorted(locked, key=lambda item: not item.is_direct):
        if item.version:
            versions.setdefault((_folder(item.path), item.ecosystem, item.name), item.version)
    return versions


def _purl(item: Declaration) -> str:
    name = "/".join(quote(part, safe="._-") for part in item.name.replace(":", "/").split("/"))
    return f"pkg:{item.ecosystem}/{name}" + (f"@{quote(item.version)}" if item.version else "")


def _store(
    index: Index,
    resolved: list[Declaration],
    locked: list[Declaration],
    licenses: Mapping[str, str | None],
    disallowed: Sequence[str],
) -> None:
    rows: dict[str, DependencyRow] = {}
    for item, is_direct in [*((i, True) for i in resolved), *((i, i.is_direct) for i in locked)]:
        purl = _purl(item)
        license_ = licenses[purl]
        rows.setdefault(
            purl,
            (
                purl,
                item.name,
                item.version,
                item.ecosystem,
                item.path,
                is_direct,
                item.version is not None,
                license_,
                _license_status(license_, disallowed),
            ),
        )
    index.replace_dependencies(rows.values())


def _cleaned(item: Declaration) -> Declaration:
    """Without credentials, which an address of a package can hold."""

    def masked(value: str) -> str:
        # A lone surrogate is valid JSON, but cannot be stored.
        return mask_secrets(value.encode("utf-8", "replace").decode())

    def text(value: str) -> str:
        return masked(value)[:_MAX_TEXT]

    version = item.version
    return replace(
        item,
        name=text(item.name),
        requirement=text(item.requirement),
        # Old lock files have an address as the version of a package from Git.
        version=text(version) if version and re.fullmatch(r"[\w.+!-]{1,100}", version) else None,
        license=parse_license(masked(item.license)).text if item.license else None,
    )


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""
