"""Dead code: functions, methods and classes that nothing seems to use.

Two independent searches must agree before something is called safe to delete:

- The graph. No link leads to the symbol. A `heuristic` or `dynamic` link that can reach it
  makes it review-only.
- The text. Its name stands nowhere else in the repository, because the index holds no link for
  a function that is passed as a value or named in a template or a configuration file.

Even then, frameworks, compilers and code outside the repository can use something without ever
writing its name. So only definitions of a few plain forms can be safe, see `_PLAIN`: hidden
functions and classes without a base in Python, unexported ones in modules of JavaScript and
TypeScript, and private methods of classes without a base. Everything else gives a `Doubt`, and a
symbol with one is for a person to review.

Documentation and paths that the configuration excludes are not searched.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import chain
from pathlib import Path

from codestrata.config import IngestConfig
from codestrata.contracts import (
    UNRESOLVED_PREFIX,
    Category,
    Confidence,
    EvidenceClass,
    Finding,
    OriginTool,
    ParseStatus,
    Resolution,
    Role,
    Severity,
    finding_id,
)
from codestrata.db import Index
from codestrata.ingest.metrics import CONSTRUCTORS
from codestrata.ingest.traverse import PARSED_LANGUAGES, is_binary, read_file

RULES = "dead-code/"


class Doubt(StrEnum):
    """Why a symbol without a certain use may still be needed."""

    UNCERTAIN_LINK = "an uncertain link may lead to it"
    PUBLIC = "code outside the repository can use it"
    ANNOTATED = "an annotation or decorator may register it"
    OVERRIDE = "its class has a base class, which may call it"
    CONVENTION = "a framework or a compiler may find it by its name, its type or its place"
    COMPUTED_NAME = "code looks up names at run time and may find it"
    MENTIONED = "its name also stands somewhere else"
    INCOMPLETE = "not every file could be read or parsed"


_PROBABLY_USED = frozenset({Doubt.ANNOTATED, Doubt.MENTIONED, Doubt.UNCERTAIN_LINK})


@dataclass(frozen=True, slots=True)
class Unused:
    """A symbol that no certain link reaches. Safe to delete only without any doubt."""

    id: str
    path: str
    qualname: str
    line_start: int
    line_end: int
    doubts: tuple[Doubt, ...]

    @property
    def is_safe_to_delete(self) -> bool:
        return not self.doubts


@dataclass(slots=True)
class _Symbol:
    id: str
    path: str
    kind: str
    name: str
    qualname: str
    line_start: int
    line_end: int
    is_exported: bool
    language: str
    is_entry: bool
    doubts: set[Doubt] = field(default_factory=set)


@dataclass(slots=True)
class _Text:
    """What the search through all files found."""

    # Where each wanted name stands, by its lower case form, as PHP ignores case.
    places: dict[str, list[tuple[str, int]]] = field(default_factory=lambda: defaultdict(list))
    # Files that look up names at run time, and the languages of these files.
    computing: set[str] = field(default_factory=set)
    computing_languages: set[str] = field(default_factory=set)
    # Pieces such as `_load_` in `getattr(plugin, "_load_" + name)`.
    pieces: set[str] = field(default_factory=set)
    # Python files that put `_` in front of something, and leave the lookup to others.
    underscoring: set[str] = field(default_factory=set)
    # Words of Python files that import modules by name and then list what is in them.
    plugin_words: set[str] = field(default_factory=set)
    is_complete: bool = True


_WORD = re.compile(r"[^\W\d]\w*")
# A name written in another way than these could stand in the text in many forms.
_ASCII_NAME = re.compile(r"#?[A-Za-z_][A-Za-z0-9_]*")
# In a string, `\nopen()` holds the name `open`. In code, `o\u0070en` is `open`.
_AFTER_ESCAPE = re.compile(r"\\[a-z](\w+)")
_ASCII_ESCAPE = re.compile(r"\\u\{?0*([2-7][0-9a-fA-F])(?:\}|(?![0-9a-fA-F]))")
# What may stand in front of the name, in lower case, of code that can be safe to delete.
_JAVASCRIPT_FORM = r"(?:async +)?function *\*? *|class +|(?:const|let|var) +"
_CLASS_FORM = r"private +(?:(?!partial\b)[\w.<>\[\],?]+ +)*"
_PLAIN = {
    "csharp": re.compile(_CLASS_FORM),
    "java": re.compile(_CLASS_FORM),
    "javascript": re.compile(_JAVASCRIPT_FORM),
    "php": re.compile(r"private +(?:static +)?function +&?"),
    "python": re.compile(r"(?:async +)?def +|class +"),
    "typescript": re.compile(_JAVASCRIPT_FORM),
}
_PRIVATE_FIELD = re.compile(r"(?:(?:static|async|get|set) +)*\*? *#")
_MAX_HEAD = 1_000
# Frameworks look for private methods with these names.
_CONVENTIONS = re.compile(
    r"(?i:get|set|is|has|add|remove|on|reset|scope|shouldserialize)(?![a-z])\w*"
    r"|(?i:(?:page_|application_)\w*|(?:before|after)(?:un)?marshal|printmembers)"
)
# Only the syntax proves a module. A comment can start with one of these words, too.
_BLOCK_COMMENT = re.compile(r"/\*[^*]*+(?:\*(?!/)[^*]*+)*+(?:\*/)?")
_MODULE = re.compile(
    r"^[ \t]*+(?:import(?:\s*+[\"'{*]|\s++(?:[\w$]+\s*+(?:,|from\b)|type\s*+[{*\w]))"
    r"|export(?:\s*+[{*=]|\s++(?:abstract|async|class|const|declare|default|enum|function|import"
    r"|interface|let|namespace|type|var)\b))",
    re.M,
)
# In a block, these can depend on where the script runs.
_COMMON_MODULE = re.compile(r"^(?:module\.exports|exports)(?:\.\w+)?[ \t]*+=", re.M)
_GUARDED = re.compile(r"\btypeof\s*+\(?\s*+(?:define|document|exports|module|require|window)\b")
_NOT_ASCII = re.compile(r"[^\x00-\x7f]")
_PIECE = re.compile(r"[\"'](_\w+)|[\"'](_)(?:[\"']\s*[+%]|[{%])")
_DYNAMIC_IMPORT = re.compile(r"\bimport_module\b|\b__import__\b|\bsys\.modules\b|\biter_modules\b")
_LISTING = re.compile(r"\bdir\s*\(|\bvars\b|\bgetmembers\w*\b|\b__dict__\b")
# A name that is written out is found as text, so only a computed one matters.
_LITERAL_LOOKUP = re.compile(r"\bgetattr\s*\(\s*[\w.]+\s*,\s*[rbu]?(?:\"\w*\"|'\w*')\s*[,)]")
_JAVASCRIPT = r"\beval\b|\bFunction\s*\(|\b(?:window|globalThis|global|self|this)\s*\["
_COMPUTED = {
    "csharp": r"\bdynamic\b|\bReflection\b|\bInvokeMember\b|\bGet(?:Runtime)?Methods?\b"
    r"|\bGet(?:Declared)?Members?\b|\bActivator\b|\bGetTypes?\s*\("
    r"|\bCreateDelegate\b",
    "java": r"\bget(?:Declared)?(?:Methods?|Constructors?|Classes)\b|\bforName\b|\bloadClass\b"
    r"|\bMethodHandles?\b|\bnative\b",
    "javascript": _JAVASCRIPT,
    "php": r"(?:->|::|\bnew)\s*+\{|(?:->|\bnew)\s*+\$|\$\w+\s*+\(|\bcall_user_\w+"
    # `[$this, $name]`, but not `[$this, 'save']`, which is found as text
    r"|(?:\[|\barray\s*+\()\s*+(?:\$this|__CLASS__|(?:static|self|parent)::class|[\"'](?:static|self|parent)"
    r"[\"'])\s*+,(?!\s*+(?:\"\w*+\"|'\w*+')\s*+,?\s*+[\])])|[\"'](?:static|self|parent)::"
    r"|\bReflection\w*|\bget_\w*methods\b"
    r"|\beval\b|\bis_callable\b|\bmethod_exists\b",
    "python": r"\bgetattr\b|\beval\b|\bexec\b|\bglobals\b|\blocals\b|\bvars\b|\bdir\s*\("
    r"|\b__dict__\b|\b__import__\b|\bimport_module\b|\bmethodcaller\b|\battrgetter\b"
    r"|\bgetmembers\w*\b|\b__getattr\w*__\b",
    "typescript": _JAVASCRIPT,
}
_COMPUTED_LOOKUP = {name: re.compile(pattern, re.IGNORECASE) for name, pattern in _COMPUTED.items()}
# Files with code that is not parsed.
_PYTHON_SUFFIXES = (".ipynb", ".pyw", ".pyx")
# Java calls these although they are private.
_CALLED_BY_JAVA = frozenset(
    "finalize readObject readObjectNoData readResolve writeObject writeReplace".split()
)


def find_dead_code(root: Path, index: Index, config: IngestConfig) -> tuple[Unused, ...]:
    """Find what no certain link reaches in production code.

    Findings are only stored where nothing hints at a use, or a report would drown in them.
    """

    symbols = _symbols(index)
    links = _Links(index, symbols)
    found = {s.id: s for s in symbols if _can_be_unused(s) and not links.is_used(s.id)}
    for symbol in found.values():
        if links.may_be_used(symbol.id):
            symbol.doubts.add(Doubt.UNCERTAIN_LINK)
        if _is_public(symbol):
            symbol.doubts.add(Doubt.PUBLIC)
    text = _search(root, index, config, found.values())
    for symbol in found.values():
        symbol.doubts.update(_doubts(symbol, text, links))
    _keep_what_is_mentioned(found.values(), text)
    result = tuple(
        Unused(
            s.id,
            s.path,
            s.qualname,
            s.line_start,
            s.line_end,
            tuple(doubt for doubt in Doubt if doubt in s.doubts),
        )
        for s in _without_nested(found.values())
    )
    index.replace_findings(
        (_finding(item) for item in result if _PROBABLY_USED.isdisjoint(item.doubts)),
        evidence_class=EvidenceClass.AST,
        origin_tools=(OriginTool.CODESTRATA,),
        rules=RULES,
    )
    return result


def _without_nested(symbols: Iterable[_Symbol]) -> Iterator[_Symbol]:
    """What is inside something unused goes with it, but it can be safe when the outside is not."""

    is_safe = {(s.path, s.qualname): not s.doubts for s in symbols}
    for symbol in symbols:
        outer = [is_safe[key] for name in _outer(symbol) if (key := (symbol.path, name)) in is_safe]
        if not outer or not (symbol.doubts or any(outer)):
            yield symbol


def _symbols(index: Index) -> list[_Symbol]:
    rows = index.connection.execute(
        "SELECT s.id, s.path, s.kind, s.name, s.qualname, s.line_start, s.line_end, "
        "s.is_exported, f.language, s.is_entrypoint, f.role, f.parse_status, s.cyclomatic "
        "FROM symbols s JOIN files f USING (path) ORDER BY s.path, s.line_start, s.id"
    )
    symbols = []
    for *values, role, status, paths in rows:
        symbol = _Symbol(*values)
        if status != ParseStatus.OK:
            symbol.doubts.add(Doubt.INCOMPLETE)
        # A method without a body is a promise that others keep.
        has_body = symbol.kind == "class" or paths is not None
        if role != Role.PROD or symbol.is_entry or not has_body:
            symbol.kind = ""
        symbols.append(symbol)
    return symbols


def _can_be_unused(symbol: _Symbol) -> bool:
    owner, _, name = symbol.qualname.rpartition(".")
    is_special = (
        name in CONSTRUCTORS
        or name in _CALLED_BY_JAVA
        or name.startswith("~")
        or (name.startswith("__") and (name.endswith("__") or symbol.language == "php"))
        or (symbol.kind == "method" and name == owner.rpartition(".")[2])
    )
    return symbol.kind in {"class", "function", "method"} and not is_special


def _outer(symbol: _Symbol) -> Iterator[str]:
    name = symbol.qualname
    while name := name.rpartition(".")[0]:
        yield name


def _is_public(symbol: _Symbol) -> bool:
    is_hidden = any(part.startswith("_") for part in symbol.qualname.split("."))
    return symbol.is_exported or (symbol.language == "python" and not is_hidden)


class _Links:
    """What the links of the index reach, from code that surely or possibly runs."""

    def __init__(self, index: Index, symbols: list[_Symbol]) -> None:
        rows = index.connection.execute(
            "SELECT DISTINCT kind, src_id FROM refs WHERE kind IN ('call', 'inherit')"
        ).fetchall()
        self._with_base = {source for kind, source in rows if kind == "inherit"}
        self._calling = {source for kind, source in rows if kind == "call"}
        self.importers: dict[str, set[str]] = defaultdict(set)
        self._class_of: dict[str, str] = {}
        self._symbols = {symbol.id: symbol for symbol in symbols}
        certain: dict[str, list[str]] = defaultdict(list)
        possible: dict[str, list[str]] = defaultdict(list)
        for source, target, resolution in index.connection.execute(
            "SELECT src_id, dst_id, resolution FROM edges ORDER BY src_id, dst_id"
        ):
            is_certain = resolution in {Resolution.EXACT, Resolution.CONFIG}
            possible[source].append(target)
            if is_certain:
                certain[source].append(target)
            self.importers[target.partition("::")[0]].add(source.partition("::")[0])

        # Any file can be started, and code outside the repository can call what is public.
        start = [str(row[0]) for row in index.connection.execute("SELECT path FROM files")]
        ids = {(s.path, s.qualname): s.id for s in symbols}
        around: dict[str, list[str]] = defaultdict(list)
        for symbol in symbols:
            possible[f"{UNRESOLVED_PREFIX}{symbol.name}"].append(symbol.id)
            owners = (ids.get((symbol.path, name)) for name in _outer(symbol))
            owner = next((owner for owner in owners if owner), None)
            if owner:
                # Code that uses a method also uses its class.
                self._class_of[symbol.id] = owner
                around[symbol.id].append(owner)
            if not symbol.kind or _is_public(symbol):
                start.append(symbol.id)
            elif not _can_be_unused(symbol):
                # Creating an object runs its constructor, and Python calls `__len__`.
                around[owner or symbol.path].append(symbol.id)
        # The class around `main` is used, although nothing links to it.
        entries = {
            around[s.id][0]
            for s in symbols
            if not (s.kind and _can_be_unused(s)) and s.id in around
            if s.is_entry
        }
        self._used = self._reach(start, certain, around) | entries
        self._maybe_used = self._reach(start, possible, around)

    def is_used(self, symbol: str) -> bool:
        return symbol in self._used

    def may_be_used(self, symbol: str) -> bool:
        return symbol in self._maybe_used

    def _reach(
        self, start: list[str], links: Mapping[str, list[str]], around: Mapping[str, list[str]]
    ) -> set[str]:
        """What a link leads to, from the start on. A link from inside a symbol is no use of it."""

        pending = list(start)
        followed = set(pending)
        used: set[str] = set()
        while pending:
            source = pending.pop()
            for target in links.get(source, ()):
                inside: str | None = target
                while inside and inside not in used and not self._is_inside(source, inside):
                    used.add(inside)
                    inside = self._class_of.get(inside)
            for target in chain(links.get(source, ()), around.get(source, ())):
                if target not in followed:
                    followed.add(target)
                    pending.append(target)
        return used

    def _is_inside(self, inner: str, outer: str) -> bool:
        a, b = self._symbols.get(inner), self._symbols.get(outer)
        if a is None or b is None or a.path != b.path:
            return False
        return a.id == b.id or a.qualname.startswith(f"{b.qualname}.")

    def has_base(self, symbol: _Symbol) -> bool:
        return not self._with_base.isdisjoint({symbol.id, self._class_of.get(symbol.id, "")})

    def runs_code(self, symbol: _Symbol) -> bool:
        """The body of a class runs when it is defined, and can register something."""

        return symbol.kind == "class" and symbol.id in self._calling


def _search(root: Path, index: Index, config: IngestConfig, symbols: Iterable[_Symbol]) -> _Text:
    # Code in an excluded file can use everything.
    text = _Text(is_complete=index.get_meta("unread_paths") == "0" and not config.exclude)
    in_file: dict[str, list[_Symbol]] = defaultdict(list)
    wanted = set()
    for symbol in symbols:
        in_file[symbol.path].append(symbol)
        wanted.add(_key(symbol.name))
    rows = index.connection.execute("SELECT path, sha256, language, role FROM files ORDER BY path")
    for path, sha256, language, role in rows.fetchall():
        if role == Role.DOC and language is None:
            continue
        content = read_file(root / path, config.max_file_bytes)
        if content is None or (is_binary(content) and language is not None):
            # A large data file names no code.
            is_data = language is None and not path.lower().endswith(_PYTHON_SUFFIXES)
            text.is_complete &= is_data and _is_large(root / path, config.max_file_bytes)
            continue
        if hashlib.sha256(content).hexdigest() != sha256:
            text.is_complete = False
        # Without the zeros, plain names in UTF-16 can be read, too.
        source = content.replace(b"\0", b"").decode("utf-8", "replace")
        if not source.isascii():
            # As Python does with names. One by one, because long runs of accents take long.
            source = _NOT_ASCII.sub(lambda match: unicodedata.normalize("NFKC", match[0]), source)
        if "\\u" in source:
            source = _ASCII_ESCAPE.sub(lambda match: chr(int(match[1], 16)), source)
        lines = source.lower().split("\n")
        for number, line in enumerate(lines, 1):
            for name in _WORD.findall(line):
                for key in (name, _unmangled(name)):
                    if key in wanted:
                        text.places[key].append((path, number))
            for name in _AFTER_ESCAPE.findall(line) if "\\" in line else ():
                if name in wanted:
                    text.places[name].append((path, number))
        # A script without a suffix or a notebook has no links, but it can look up names.
        is_loose = language is None and _is_python(path, source)
        if language == "python" or is_loose:
            is_computing = _computes("python", source)
            found = {a or b for a, b in _PIECE.findall(source.lower())}
            if "_" in found and not is_computing:
                # Most programs put `_` in front of something, so it only counts for near names.
                found.remove("_")
                text.underscoring.add(path)
            text.pieces |= found
            if is_loose and is_computing:
                text.computing_languages.add("python")
                text.plugin_words.update(_WORD.findall(source.lower()))
        if language in PARSED_LANGUAGES:
            if _computes(language, source):
                text.computing.add(path)
                text.computing_languages.add(language)
                if language == "python":
                    if _DYNAMIC_IMPORT.search(source) and _LISTING.search(source):
                        text.plugin_words.update(_WORD.findall(source.lower()))
            if path in in_file:
                file = _File(lines, source)
                for symbol in in_file[path]:
                    symbol.doubts.update(_doubts_of_form(symbol, file))
    return text


def _computes(language: str, source: str) -> bool:
    return _COMPUTED_LOOKUP[language].search(_LITERAL_LOOKUP.sub("", source)) is not None


def _is_large(path: Path, limit: int) -> bool:
    try:
        return path.lstat().st_size > limit
    except OSError:
        return False


def _is_python(path: str, source: str) -> bool:
    first_line = source[:_MAX_HEAD].partition("\n")[0]
    is_script = first_line.startswith("#!") and "python" in first_line
    return is_script or path.lower().endswith(_PYTHON_SUFFIXES)


def _key(name: str) -> str:
    return name.lower().lstrip("#")


def _unmangled(name: str) -> str:
    """`__save` for `_cart__save`, which is how Python code outside a class writes it."""

    position = name.find("__", 2) if name.startswith("_") else -1
    return name[position:] if position > 0 else ""


class _File:
    def __init__(self, lines: list[str], source: str) -> None:
        self.lines = lines
        # With `if (typeof module ...)`, the file is also a script.
        code = _BLOCK_COMMENT.sub("", source)
        self.is_module = _MODULE.search(code) is not None or (
            _COMMON_MODULE.search(code) is not None and _GUARDED.search(code) is None
        )
        self.has_partial = re.search(r"\bpartial\b", source) is not None
        marks = ("@", "[", "#[")
        self.marked = [n for n, x in enumerate(lines, 1) if x.lstrip().startswith(marks)]
        self.closing = {n for n, x in enumerate(lines, 1) if x.rstrip().endswith(")")}


def _doubts_of_form(symbol: _Symbol, file: _File) -> Iterator[Doubt]:
    """Whether the definition has a form that nothing but its name can lead to."""

    name = _key(symbol.name)
    start = symbol.line_start
    line = file.lines[start - 1][:_MAX_HEAD] if start <= len(file.lines) else ""
    match = re.search(rf"\b{re.escape(name)}\b", line)
    head = line[: match.start()].strip() + " " if match else ""
    if symbol.name.startswith("#"):
        is_plain = _PRIVATE_FIELD.fullmatch(head.rstrip()) is not None
    else:
        is_plain = _PLAIN[symbol.language].fullmatch(head) is not None
    if symbol.kind == "class":
        # A class has a name of its own, but frameworks look through all classes of a program.
        is_plain &= symbol.language in {"javascript", "python", "typescript"}
        tail = line[match.end() :] if match else ""
        # `class _A(metaclass=Registry):`
        is_plain &= (
            symbol.language != "python" or re.match(r"\s*(?:\(\s*\)\s*)?:", tail) is not None
        )
    elif symbol.language in {"csharp", "java", "php"}:
        is_plain &= _CONVENTIONS.fullmatch(symbol.name) is None
        is_plain &= symbol.language != "csharp" or not file.has_partial
    if symbol.language == "python" and symbol.kind != "method":
        # Tools load these from a package or a script: `_jupyter_paths`, `__lldb_init_module`.
        is_plain &= not (name.startswith("__") or symbol.path.endswith("__init__.py"))
    if symbol.language == "python" and symbol.kind == "method":
        # `filter` of a logging filter or `flush` of a stream: only the caller knows such a name.
        is_plain &= name.startswith("_")
    # `_repr_html_` is for notebooks.
    if not is_plain or (name.startswith("_") and name.endswith("_")):
        yield Doubt.CONVENTION
    if not _ASCII_NAME.fullmatch(symbol.name):
        yield Doubt.MENTIONED
    # Its own first line, the one above and, as the body of a class runs, all of a class.
    last = symbol.line_end if symbol.kind == "class" else start
    if bisect_left(file.marked, start - 1) < bisect_right(file.marked, last):
        yield Doubt.ANNOTATED
    elif start - 1 in file.closing:
        yield Doubt.ANNOTATED  # The end of a decorator of several lines.
    is_script = symbol.language in {"javascript", "typescript"} and not file.is_module
    if is_script and symbol.kind != "method":
        yield Doubt.PUBLIC  # In a script, every name is global.


def _doubts(symbol: _Symbol, text: _Text, links: _Links) -> Iterator[Doubt]:
    if not text.is_complete:
        yield Doubt.INCOMPLETE
    if links.runs_code(symbol):
        yield Doubt.ANNOTATED
    if symbol.name.startswith("#"):
        return  # Neither a base class nor `cart[name]` can reach a private method of JavaScript.
    is_method = symbol.kind == "method"
    if symbol.kind != "function" and links.has_base(symbol):
        yield Doubt.OVERRIDE
    if symbol.language in {"javascript", "typescript"} and is_method:
        # `cart[name]` is too common to look for.
        is_computed = True
    elif is_method or symbol.language not in {"javascript", "python", "typescript"}:
        # An object can be anywhere.
        is_computed = symbol.language in text.computing_languages
    else:
        nearby = {symbol.path, *links.importers.get(symbol.path, ())}
        is_computed = not nearby.isdisjoint(text.computing)
        if symbol.language == "python":
            name = _key(symbol.name)
            is_computed |= "python" in text.computing_languages and not nearby.isdisjoint(
                text.underscoring
            )
            # The module or its package must be named to be imported.
            module = symbol.path.lower().removesuffix(".py").split("/")[-2:]
            is_computed |= not text.plugin_words.isdisjoint(module)
            is_computed |= any(name[:n] in text.pieces for n in range(1, len(name) + 1))
    if is_computed:
        yield Doubt.COMPUTED_NAME


def _keep_what_is_mentioned(symbols: Iterable[_Symbol], text: _Text) -> None:
    """A name may only stand in its own definition or inside other code that is safe to delete."""

    symbols = list(symbols)
    safe: dict[str, list[_Symbol]] = defaultdict(list)
    for symbol in symbols:
        outer = safe[symbol.path]
        if not symbol.doubts and not (outer and symbol.line_start <= outer[-1].line_end):
            outer.append(symbol)
    needs: dict[str, list[_Symbol]] = defaultdict(list)
    kept = []
    same_name = Counter(_key(symbol.name) for symbol in symbols)
    for symbol in symbols:
        first_line = 0
        if same_name[_key(symbol.name)] > 1:
            symbol.doubts.add(Doubt.MENTIONED)
            kept.append(symbol)
            continue
        for path, line in text.places[_key(symbol.name)]:
            if path == symbol.path and symbol.line_start <= line <= symbol.line_end:
                first_line += line == symbol.line_start
                if first_line < 2 and (line <= _last_line(symbol) or line == symbol.line_start):
                    continue
            around = safe[path]
            # Not `<=`, because other code can stand in the first line.
            position = bisect_left(around, line, key=lambda s: s.line_start) - 1
            if position >= 0 and line <= _last_line(around[position]):
                needs[around[position].id].append(symbol)
                continue
            symbol.doubts.add(Doubt.MENTIONED)
        if symbol.doubts:
            kept.append(symbol)
    while kept:
        for symbol in needs.pop(kept.pop().id, ()):
            if not symbol.doubts:
                kept.append(symbol)
            symbol.doubts.add(Doubt.MENTIONED)


def _last_line(symbol: _Symbol) -> int:
    """The last line without other code, which can stand after a closing brace."""

    return symbol.line_end - (symbol.language != "python")


def _finding(item: Unused) -> Finding:
    if item.is_safe_to_delete:
        rule = f"{RULES}unused"
        message = f"Nothing in this repository uses {item.qualname}. It is safe to delete."
    else:
        rule = f"{RULES}review"
        message = f"No use of {item.qualname} was found, but {'; '.join(item.doubts)}."
    return Finding(
        # Without the line, so that a finding stays the same when the code moves.
        id=finding_id(rule, OriginTool.CODESTRATA, item.path, item.id),
        rule_id=rule,
        category=Category.HEALTH,
        severity=Severity.LOW if item.is_safe_to_delete else Severity.INFO,
        confidence=Confidence.HIGH if item.is_safe_to_delete else Confidence.LOW,
        path=item.path,
        line_start=item.line_start,
        line_end=item.line_end,
        symbol_id=item.id,
        message=message,
    )
