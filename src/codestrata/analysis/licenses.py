"""SPDX license expressions, checked against the official list in `spdx.json`.

A license that the list does not have stays unknown. It is never taken for an allowed one.
"""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from enum import IntEnum
from functools import cache, lru_cache
from importlib.resources import files
from typing import Any

_MAX_DEPTH = 30
_MAX_TEXT = 1_000
_TOKEN = re.compile(r"[()]|[^\s()]+")
# Old names of the list that do not show which license they stand for.
_SUCCESSORS = {
    "bsd-2-clause-freebsd": "bsd-2-clause",
    "bsd-2-clause-netbsd": "bsd-2-clause",
    "bzip2-1.0.5": "bzip2-1.0.6",
    "ecos-2.0": "gpl-2.0+",
    "nunit": "zlib-acknowledgement",
    "standardml-nj": "smlnj",
    "wxwindows": "lgpl-2.0+",
}
# Old names of the list for a license together with an exception.
_COMBINED = {
    ("gpl-2.0", "autoconf-exception-2.0"): "gpl-2.0-with-autoconf-exception",
    ("gpl-2.0", "bison-exception-2.2"): "gpl-2.0-with-bison-exception",
    ("gpl-2.0", "classpath-exception-2.0"): "gpl-2.0-with-classpath-exception",
    ("gpl-2.0", "font-exception-2.0"): "gpl-2.0-with-font-exception",
    ("gpl-2.0", "gcc-exception-2.0"): "gpl-2.0-with-gcc-exception",
    ("gpl-2.0+", "ecos-exception-2.0"): "ecos-2.0",
    ("gpl-3.0", "autoconf-exception-3.0"): "gpl-3.0-with-autoconf-exception",
    ("gpl-3.0", "gcc-exception-3.1"): "gpl-3.0-with-gcc-exception",
    ("lgpl-2.0+", "wxwindows-exception-3.1"): "wxwindows",
}


class Verdict(IntEnum):
    """From worst to best, so that `AND` is the smallest and `OR` the largest."""

    DENIED = 0
    UNKNOWN = 1
    ALLOWED = 2


type _Judge = Callable[[Sequence[str]], Verdict]


@dataclass(frozen=True)
class License:
    """What a package says about its license."""

    # In the spelling of the list if the expression is valid, else as it was.
    text: str
    is_valid: bool
    # Names that are not on the list, and names that have a successor there.
    unknown: tuple[str, ...]
    deprecated: tuple[str, ...]
    _judge: _Judge

    def verdict(self, disallowed: Sequence[str]) -> Verdict:
        """Whether the patterns of a policy allow it. Of `A OR B`, one allowed is enough."""

        patterns = [pattern.lower() for pattern in disallowed]
        # An old name in the policy means the present one too. `eCos-2.0` is more than its GPL.
        present = [_SUCCESSORS.get(pattern, "+") for pattern in patterns]
        return self._judge([*patterns, *(name for name in present if not name.endswith("+"))])


@dataclass(frozen=True)
class _List:
    version: str
    licenses: dict[str, str]
    exceptions: dict[str, str]
    deprecated: frozenset[str]
    by_name: dict[str, str]


@cache
def _spdx() -> _List:
    text = (files("codestrata.analysis") / "spdx.json").read_text(encoding="utf-8")
    data: dict[str, Any] = json.loads(text)
    deprecated = frozenset(data["deprecated"])
    names: dict[str, set[str]] = {}
    for identifier, name in data["licenses"].items():
        if identifier not in deprecated:
            names.setdefault(_words(name), set()).add(identifier)
    return _List(
        version=data["version"],
        licenses={identifier.lower(): identifier for identifier in data["licenses"]},
        exceptions={identifier.lower(): identifier for identifier in data["exceptions"]},
        deprecated=deprecated,
        # A name that fits two licenses says nothing.
        by_name={name: found.pop() for name, found in names.items() if len(found) == 1},
    )


def list_version() -> str:
    return _spdx().version


def _words(name: str) -> str:
    """`The Apache Software License, Version 2.0` and `Apache License 2.0` are one name."""

    name = name.lower()
    found = (word.rstrip(".-") for word in re.findall(r"[a-z0-9.+-]+", name))
    words = [re.sub(r"^v(?=\d)", "", word) for word in found]
    fillers = {"", "the", "license", "licence", "software", "version", "v"}
    return " ".join(re.sub(r"^(\d+)\.0$", r"\1", word) for word in words if word not in fillers)


def from_name(text: str) -> License | None:
    """The license of a free text such as `Apache License, Version 2.0`, if it names just one."""

    # Letters of other scripts are not in the names, but can say something about the license.
    if len(text) > _MAX_TEXT or not text.isascii():
        return None
    if (found := parse_license(text)).is_valid and not found.unknown:
        return found
    names = _spdx().by_name
    identifier = names.get(_words(text))
    if identifier is None and (match := re.fullmatch(r"([^()]+)\(([^()]+)\)\s*", text)):
        # A short form can follow: `Mozilla Public License 2.0 (MPL 2.0)`. Anything else counts.
        short = re.sub(r"[\W_]", "", match[2].lower())
        named = names.get(_words(match[1]))
        if named and short.removesuffix("l") in _short(named):
            identifier = named
    return parse_license(identifier) if identifier else None


def _short(identifier: str) -> set[str]:
    text = re.sub(r"[\W_]", "", identifier.lower())
    return {text, text.removesuffix("l")}


def unlisted(patterns: Sequence[str]) -> list[str]:
    """The patterns of a policy that fit no name on the list, such as `GPLv3`."""

    listed = _spdx()
    names = {*listed.licenses, *listed.exceptions}
    names |= {alias for name in listed.licenses for alias in _aliases(name)}
    return [
        pattern
        for pattern in patterns
        # `UNLICENSED` is how npm says that nobody may use a package.
        if not pattern.lower().startswith(("licenseref-", "unlicensed"))
        and not fnmatch.filter(names, pattern.lower())
    ]


def _aliases(name: str) -> set[str]:
    """All names of the list for one license, in small letters.

    It has `GPL-2.0` and `GPL-2.0-only` for the same one, so a policy with either means both.
    """

    found = {name}
    # Such as `GPL-2.0-with-classpath-exception`.
    base = _SUCCESSORS.get(name) or name.partition("-with-")[0]
    plain = re.sub(r"-or-later$", "+", base.removesuffix("-only"))
    if base != name:
        found |= {base}
    found |= {exception for (_, exception), old in _COMBINED.items() if old == name}
    return found | {
        plain,
        plain[:-1] + "-or-later" if plain.endswith("+") else plain + "-only",
    }


class _Invalid(ValueError):
    pass


class _Parser:
    """`OR` binds the least, then `AND`, then `WITH`. Upper and lower case are the same."""

    def __init__(self, text: str) -> None:
        self._tokens = _TOKEN.findall(text)
        self._at = 0
        self.unknown: dict[str, None] = {}
        self.deprecated: dict[str, None] = {}

    def parse(self) -> tuple[str, _Judge]:
        result = self._any(0)
        if self._at < len(self._tokens):
            raise _Invalid
        return result

    def _next(self) -> str:
        return self._tokens[self._at].lower() if self._at < len(self._tokens) else ""

    def _series(
        self,
        word: str,
        item: Callable[[int], tuple[str, _Judge]],
        choose: Callable[[Iterator[Verdict]], Verdict],
        depth: int,
    ) -> tuple[str, _Judge]:
        parts = [item(depth)]
        while self._next() == word:
            self._at += 1
            parts.append(item(depth))
        text = f" {word.upper()} ".join(text for text, _ in parts)
        return text, lambda patterns: choose(judge(patterns) for _, judge in parts)

    def _any(self, depth: int) -> tuple[str, _Judge]:
        return self._series("or", self._all, max, depth)

    def _all(self, depth: int) -> tuple[str, _Judge]:
        return self._series("and", self._one, min, depth)

    def _one(self, depth: int) -> tuple[str, _Judge]:
        token = self._next()
        if token in {"", ")", "or", "and", "with"} or depth > _MAX_DEPTH:
            raise _Invalid
        original = self._tokens[self._at]
        self._at += 1
        if token == "(":
            text, judge = self._any(depth + 1)
            if self._next() != ")":
                raise _Invalid
            self._at += 1
            return f"({text})", judge
        text, names, is_known = self._license(original)
        if self._next() == "with":
            self._at += 1
            if self._next() in {"", "(", ")", "or", "and", "with"}:
                raise _Invalid
            exception = self._tokens[self._at]
            self._at += 1
            spelled = _spdx().exceptions.get(exception.lower())
            self._note(spelled, exception)
            is_known = is_known and spelled is not None
            text = f"{text} WITH {spelled or exception}"
            old = (_COMBINED.get((name, exception.lower())) for name in names)
            names = {*names, exception.lower(), *filter(None, old)}
        return text, lambda patterns: _judge_names(names, patterns, is_known)

    def _license(self, token: str) -> tuple[str, set[str], bool]:
        known = _spdx().licenses
        name = token.lower()
        listed = spelled = known.get(name)
        base = name.removesuffix("+")
        # `GPL-2.0-only+` would contradict itself.
        if spelled is None and base != name and not base.endswith(("+", "-only", "-or-later")):
            listed = known.get(base)
            spelled = listed and f"{listed}+"
        self._note(listed, token)
        names = _aliases(name)
        if listed and name not in known and f"{base}-only" not in known:
            # `SSPL-1.0+` is also `SSPL-1.0`. Only the GNU licenses have two names for the two.
            names |= _aliases(base)
        return spelled or token, names, spelled is not None

    def _note(self, spelled: str | None, token: str) -> None:
        if spelled is None:
            self.unknown[token] = None
        elif spelled in _spdx().deprecated:
            self.deprecated[spelled] = None


def _judge_names(names: set[str], patterns: Sequence[str], is_known: bool) -> Verdict:
    if any(fnmatch.fnmatchcase(name, pattern) for name in names for pattern in patterns):
        return Verdict.DENIED
    return Verdict.ALLOWED if is_known else Verdict.UNKNOWN


def parse_license(text: str) -> License:
    """Read an SPDX expression. A text that is none is one unknown license."""

    if len(text) > _MAX_TEXT:
        # Two words without an operator are no expression, whatever follows. So the start is
        # never judged in place of the whole, also when this text is read again.
        text = f"too long: {text[:100]}"
    return _parse(text)


@lru_cache(maxsize=4096)
def _parse(text: str) -> License:
    parser = _Parser(text)
    try:
        canonical, judge = parser.parse()
    except _Invalid:
        name = text.lower()
        return License(
            text, False, (text,), (), lambda patterns: _judge_names({name}, patterns, False)
        )
    return License(canonical, True, tuple(parser.unknown), tuple(parser.deprecated), judge)
