"""Licenses from installed packages, for ecosystems whose lock files do not name them.

Only metadata is read, and nothing is looked up on a network. The names of the packages come from
the assessed repository, so they are checked before they become a part of a path.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from email.parser import HeaderParser
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree
from xml.parsers import expat

from codestrata.analysis.licenses import from_name, parse_license
from codestrata.ingest.traverse import decode, read_file

_MAX_BYTES = 1024 * 1024
_MAX_PARENTS = 8
_PART = re.compile(r"[A-Za-z0-9_][\w.+-]{0,200}", re.ASCII)
# The comment in the example of Maven's own documentation, which many projects have copied.
_NO_ADDENDUM = "A business-friendly OSS license"
_OF_NUGET = "https://licenses.nuget.org/"


def installed_license(
    folders: Sequence[Path], ecosystem: str, name: str, version: str
) -> str | None:
    """What exactly this version says about its license, or None if that is not clear.

    A folder is `site-packages`, `~/.m2/repository` or `~/.nuget/packages`.
    """

    if ecosystem != "maven" and not (_PART.fullmatch(name) and _PART.fullmatch(version)):
        return None
    for folder in folders:
        match ecosystem:
            case "pypi":
                found = _of_python(folder, name, version)
            case "maven":
                found = _of_maven(folder, name, version)
            case "nuget":
                found = _of_nuget(folder, name.lower(), version.lower())
            case _:
                return None
        if found:
            return found
    return None


def _text(path: Path) -> str | None:
    content = read_file(path, _MAX_BYTES)
    return None if content is None else decode(content)


def _xml(path: Path) -> ElementTree.Element | None:
    text = _text(path)
    try:
        return None if text is None else read_xml(text)
    except (ValueError, RecursionError, expat.ExpatError):
        return None


# --- Python


@lru_cache(maxsize=8)
def _distributions(folder: Path) -> dict[tuple[str, str], str]:
    try:
        names = sorted(item.name for item in folder.iterdir())
    except OSError:
        return {}
    found = {}
    for name in names:
        if match := re.fullmatch(r"([^-]+)-([^-]+)\.dist-info", name):
            found[re.sub(r"[-_.]+", "-", match[1]).lower(), match[2]] = name
    return found


def _of_python(folder: Path, name: str, version: str) -> str | None:
    directory = _distributions(folder).get((name, version))
    text = _text(folder / directory / "METADATA") if directory else None
    if text is None:
        return None
    headers = HeaderParser().parsestr(text, headersonly=True)
    expressions, texts = (
        [str(value).strip() for value in headers.get_all(name) or []]
        for name in ("License-Expression", "License")
    )
    if len(expressions) > 1 or len(texts) > 1:
        return None
    if expressions:
        return parse_license(expressions[0]).text
    names = [
        str(value).rpartition("::")[2].strip()
        for value in headers.get_all("Classifier") or []
        if str(value).startswith("License ::")
    ]
    names = [name for name in names if name != "OSI Approved"]
    if texts and texts[0] not in {"", "UNKNOWN"}:
        stated = from_name(texts[0])
        is_clear = stated and all(_agrees(name, stated.text.lower()) for name in names)
        return stated.text if stated and is_clear else None
    # Nothing says whether two of them are a choice, or both apply.
    classified = from_name(names[0]) if len(names) == 1 else None
    return classified.text if classified else None


def _agrees(classifier: str, expression: str) -> bool:
    """Whether a classifier says nothing that the stated expression does not say too."""

    licenses = re.findall(r"[^\s()]+", expression)
    if family := {"Apache Software License": "apache-", "BSD License": "bsd-"}.get(classifier):
        return any(name.startswith(family) for name in licenses)
    found = from_name(classifier)
    return found is not None and found.text.lower() in licenses


# --- Java


def _of_maven(folder: Path, name: str, version: str) -> str | None:
    group, _, artifact = name.partition(":")
    for _ in range(_MAX_PARENTS):
        parts = [*group.split("."), artifact, version]
        if not all(_PART.fullmatch(part) for part in parts):
            return None
        project = _xml(folder.joinpath(*parts, f"{artifact}-{version}.pom"))
        if project is None:
            return None
        if items := project.findall("licenses/license"):
            found = [_of_pom(item) for item in items]
            # The user can choose one of them, as the documentation of the POM says. But some
            # projects mean all of them, so one that nobody can read leaves the package unknown.
            return None if None in found else " OR ".join(filter(None, found))
        group, artifact, version = (
            (project.findtext(f"parent/{field}") or "").strip()
            for field in ("groupId", "artifactId", "version")
        )
    return None


def _of_pom(item: ElementTree.Element) -> str | None:
    # `comments` is for an addendum to the license, which only a person can read.
    comments = item.findall("comments")
    if any(_plain(comment) not in {"", _NO_ADDENDUM} for comment in comments):
        return None
    license_ = from_name(_plain(item.find("name")))
    return license_.text if license_ else None


# --- .NET


def _of_nuget(folder: Path, name: str, version: str) -> str | None:
    package = _xml(folder / name / version / f"{name}.nuspec")
    if package is None:
        return None
    licenses = package.findall("metadata/license")
    if licenses:
        # A file in the package counts more than an address, but only a person can read it.
        is_clear = len(licenses) == 1 and licenses[0].get("type") == "expression"
        return parse_license(_plain(licenses[0])).text or None if is_clear else None
    address = _plain(package.find("metadata/licenseUrl"))
    if address.startswith(_OF_NUGET):
        return parse_license(unquote(address.removeprefix(_OF_NUGET))).text or None
    return None


# --- XML


def _plain(element: ElementTree.Element | None) -> str:
    """The text of an element. With other elements in it, the text is only a part, so none."""

    return "" if element is None or len(element) else (element.text or "").strip()


def read_xml(text: str) -> ElementTree.Element:
    """The elements without their namespaces.

    `ElementTree.fromstring` puts the whole namespace in front of every name, so a long one fills
    the memory.
    """

    def refuse(*_: object) -> None:
        # Entities can grow without limit, and a manifest needs none.
        raise ValueError("a document type is not allowed")

    builder = ElementTree.TreeBuilder()
    parser = expat.ParserCreate("utf-8")
    parser.StartElementHandler = lambda tag, attributes: builder.start(
        tag.rpartition(":")[2], attributes
    )
    parser.EndElementHandler = lambda tag: builder.end(tag.rpartition(":")[2])
    parser.CharacterDataHandler = builder.data
    parser.StartDoctypeDeclHandler = refuse
    parser.Parse(text.encode("utf-8", "replace"), True)
    return builder.close()
