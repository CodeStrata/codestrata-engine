"""Places in code that a rule can ask about: calls, assignments, named values and annotations.

A rule names them in YAML, for example `call: [os.system]` with a test of the first argument, and
this module finds them in the syntax tree. The queries in `queries/` say where they are in each
language.
"""

from __future__ import annotations

import re
import time
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cache, cached_property
from pathlib import Path

from tree_sitter import Node, Query

from codestrata.ingest.parser import language_of, matches, parse_source
from codestrata.ingest.traverse import detect_language
from codestrata.rules.fixed import FixedValues

_QUERIES = Path(__file__).parent / "queries"
_FILES = {
    "csharp": "csharp",
    "java": "java",
    "javascript": "ecmascript",
    "php": "php",
    "python": "python",
    "typescript": "typescript",
}
KINDS = ("call", "new", "assign", "pair", "mark", "include", "echo")
# Only the end of a long chain of calls is looked at.
_MAX_NAME = 300
_MAX_TEXT = 4_000
_MAX_PARTS = 2_000

_STRINGS = frozenset(
    {
        "encapsed_string",
        "heredoc",
        "interpolated_string_expression",
        "nowdoc",
        "raw_string_literal",
        "string",
        "string_literal",
        "template_string",
        "verbatim_string_literal",
    }
)
_CONTENT = frozenset({"string_content", "string_fragment", "string_literal_content"})
_QUOTING = frozenset({"escape_sequence", "string_start", "string_end", "interpolation_start"})
_LITERALS = frozenset(
    "boolean boolean_literal character_literal decimal_floating_point_literal "
    "decimal_integer_literal false float hex_integer_literal integer integer_literal "
    "none null null_literal number real_literal regex true undefined".split()
)
# Their value is constant when all parts are.
_GROUPS = frozenset(
    "argument array array_creation_expression array_element_initializer array_initializer "
    "binary_expression binary_operator concatenated_string dictionary heredoc_body "
    "initializer_expression list object pair parenthesized_expression tuple unary_expression "
    "unary_operator".split()
)
_NAMES = frozenset(
    {
        "identifier",
        "shorthand_property_identifier_pattern",
        "name",
        "variable_name",
        "simple_identifier",
    }
)
_MEMBERS = frozenset(
    "attribute array_access element_access_expression field_access member_access_expression "
    "member_expression scoped_property_access_expression subscript subscript_expression".split()
)
_CONSTANT_NAME = re.compile(r"[A-Z][A-Z0-9_]+")
_REQUIRED = re.compile(r"^\(?(?:await)?(?:require|import)\([\"'](?:node:)?([\w./@-]+)[\"']\)\)?")
_SEPARATOR = re.compile(r"\?->|->|::|\?\.|\\")


def _outline(text: str) -> str:
    """A chain of calls without the arguments: `a(b(1)).c` becomes `a().c`."""

    if "(" not in text and ")" not in text:
        return text
    kept: list[str] = []
    depth = 0
    quote = ""
    for character in text:
        if quote:
            quote = "" if character == quote else quote
        elif depth and character in "\"'`":
            quote = character
        elif character == "(":
            if not depth:
                kept.append("()")
            depth += 1
        elif character == ")":
            # Without its start, everything before it was an argument.
            if not depth:
                kept = ["()"]
            depth = max(0, depth - 1)
        elif not depth:
            kept.append(character)
    return "".join(kept)


class Form(StrEnum):
    """What a rule can demand of a value."""

    DYNAMIC = "dynamic"  # not a constant
    BUILT = "built"  # a text with something inserted
    CONSTANT = "constant"  # a text or number that stands in the code


# A comparison gives yes or no, whatever texts are in it. In PHP, `&&` does too.
_COMPARISONS = frozenset("== === != !== <> < > <= >= instanceof in is".split())
_NO_TEXT = {False: _COMPARISONS, True: _COMPARISONS | frozenset("&& || and or xor".split())}


@dataclass(frozen=True, slots=True)
class Site:
    kind: str
    name: str  # `child_process.exec`, with `.` for every separator
    line: int
    line_end: int
    positional: tuple[Node, ...] = ()
    named: Mapping[str, Node] = field(default_factory=dict)
    value: Node | None = None


@cache
def _query(name: str) -> Query:
    grammar = "typescript" if name == "tsx" else name
    source = (_QUERIES / f"{_FILES[grammar]}.scm").read_text(encoding="utf-8")
    if name == "tsx":
        source += "\n" + (_QUERIES / "ecmascript.scm").read_text(encoding="utf-8").splitlines()[-1]
    return Query(language_of(name), source)


@cache
def _comment_query(name: str) -> Query:
    kinds = ("line_comment", "block_comment") if name == "java" else ("comment",)
    return Query(language_of(name), "[" + " ".join(f"({kind})" for kind in kinds) + "] @comment")


def code_of(path: str, text: str, seconds: float = 5.0) -> str:
    """Code without comments and without the texts of Python that only describe it.

    Every line keeps its number. Code that cannot be parsed comes back as it is.
    """

    language = detect_language(path)
    if language not in _FILES:
        return text
    name = "tsx" if path.lower().endswith(".tsx") else language
    source = text.encode("utf-8", "replace")
    deadline = time.monotonic() + seconds
    queries = [_comment_query(name), *([_description_query()] if name == "python" else [])]
    try:
        tree = parse_source(name, source, deadline)
        found = [m for query in queries for _, m in matches(query, tree, deadline)]
    except (TimeoutError, RecursionError, ValueError):
        return text
    nodes = [captures["comment"][0] for captures in found]
    spans = sorted((node.start_byte, node.end_byte) for node in nodes)
    return _without(source, spans, keep_lines=True)


def _without(
    source: bytes, left_out: Iterable[tuple[int, int]], *, keep_lines: bool = False
) -> str:
    parts, start = [], 0
    for first, last in left_out:
        parts.append(source[start:first])
        if keep_lines:
            parts.append(b"\n" * source.count(b"\n", first, last))
        start = last
    return b" ".join([*parts, source[start:]]).decode("utf-8", "replace")


@cache
def _description_query() -> Query:
    return Query(language_of("python"), "(expression_statement . (string) @comment .)")


@cache
def _class_query() -> Query:
    return Query(
        language_of("python"),
        "(class_definition name: (_) @name superclasses: (argument_list)? @bases)",
    )


class CodeSites:
    """The sites of one file. The nodes stay valid as long as this object."""

    def __init__(self, path: str, language: str, source: bytes, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        name = "tsx" if path.lower().endswith(".tsx") else language
        self._source = source
        self._language = name
        self._seconds = seconds
        self._tree = parse_source(name, source, deadline)
        self.sites: list[Site] = []
        self._assigned: dict[str, list[Site]] = {}
        # Names that get a value in another way, for example as a parameter or by `+=`.
        bound: set[str] = set()
        for _, captures in matches(_query(name), self._tree, deadline):
            if "bind" in captures:
                bound.update(self._bound(captures["bind"][0]))
                continue
            site = self._site(captures)
            self.sites.append(site)
            left = captures["name"][0] if "name" in captures else None
            if site.kind == "assign" and left is not None and left.type not in _NAMES:
                bound.update(self._bound(left))
        self.sites.sort(key=lambda site: (site.line, site.line_end, site.kind, site.name))
        for site in self.sites:
            if site.kind == "assign" and site.name not in bound:
                self._assigned.setdefault(site.name, []).append(site)

    def _site(self, captures: Mapping[str, list[Node]]) -> Site:
        kind = next(kind for kind in KINDS if kind in captures)
        node = captures[kind][0]
        parts = [self._name(captures[part][0]) for part in ("receiver", "name") if part in captures]
        positional: list[Node] = []
        named: dict[str, Node] = {}
        for argument in captures["arguments"][0].named_children if "arguments" in captures else ():
            if argument.type == "comment" or argument.type.endswith("_comment"):
                continue
            label = argument.child_by_field_name("name")
            if label is not None and argument.type in {"argument", "keyword_argument"}:
                named[self._name(label)] = argument.named_children[-1]
            else:
                positional.append(argument)
        return Site(
            kind,
            ".".join(parts),
            node.start_point[0] + 1,
            node.end_point[0] + 1,
            tuple(positional),
            named,
            captures["value"][0] if "value" in captures else None,
        )

    def _bound(self, node: Node) -> Iterator[str]:
        pending = [node]
        while pending:
            part = pending.pop()
            # `self.query = x` gives no value to a variable `query`.
            if part.type in _MEMBERS:
                continue
            if part.type in _NAMES or part.type.endswith("identifier_pattern"):
                yield self._name(part)
            else:
                pending += part.named_children

    def _name(self, node: Node) -> str:
        start = max(node.start_byte, node.end_byte - _MAX_NAME)
        text = "".join(self._source[start : node.end_byte].decode("utf-8", "replace").split())
        text = _SEPARATOR.sub(".", _outline(_REQUIRED.sub(r"\1", text)))
        return text.replace("$", "").strip("\"'.")

    def text(self, node: Node) -> str:
        """The code of a node, or its first part when it is very long."""

        end = min(node.end_byte, node.start_byte + _MAX_TEXT)
        return self._source[node.start_byte : end].decode("utf-8", "replace")

    def code(self, node: Node | None = None) -> str:
        """The same without comments, or the code of the whole file."""

        start, end = (0, len(self._source))
        if node is not None:
            start, end = node.start_byte, min(node.end_byte, node.start_byte + _MAX_TEXT)
        parts = []
        for first, last in self._comments[bisect_right(self._comments, (start, 0)) :]:
            if first >= end:
                break
            parts.append(self._source[start:first])
            start = last
        parts.append(self._source[start:end])
        return b" ".join(parts).decode("utf-8", "replace")

    @cached_property
    def _comments(self) -> list[tuple[int, int]]:
        deadline = time.monotonic() + self._seconds
        found = matches(_comment_query(self._language), self._tree, deadline)
        nodes = [captures["comment"][0] for _, captures in found]
        return sorted((node.start_byte, node.end_byte) for node in nodes)

    def literal(self, node: Node) -> str | None:
        """The text of all string literals in a value, or None without any."""

        found = []
        is_text = False
        for part in self._parts(node):
            if part.type in _STRINGS:
                is_text = True
                content = [c for c in part.named_children if c.type in _CONTENT]
                if part.type in {"raw_string_literal", "verbatim_string_literal"}:
                    content = [part]
                found += [self.text(child) for child in content]
        return "".join(found) if is_text else None

    def argument(self, site: Site, key: int | str) -> Node | None:
        """An argument by position or name. An object such as `{ verify: false }` has names too."""

        if isinstance(key, str):
            return site.named.get(key)
        return site.positional[key] if key < len(site.positional) else None

    def has_form(self, node: Node, form: Form, line: int) -> bool:
        node = self._origin(node, line)
        if form is Form.CONSTANT:
            return self._is_constant(node)
        if form is Form.DYNAMIC:
            return not self._is_constant(node)
        return self._is_built(node) and not (
            self._language == "python" and self._fixed_values.is_fixed(node)
        )

    @cached_property
    def _fixed_values(self) -> FixedValues:
        return FixedValues(self._tree.root_node, self._seconds)

    def is_class_like(self, node: Node, pattern: str, seen: frozenset[str] = frozenset()) -> bool:
        """Whether a value is a class with such a name.

        For a class of this file, all its bases must be, because its own name proves nothing.
        """

        name = self.code(node).strip()
        defined = self._classes.get(name)
        if defined is None:
            return re.search(pattern, name) is not None
        bases = [base for one in defined for base in one]
        return (
            name not in seen
            and all(defined)
            and all(self.is_class_like(base, pattern, seen | {name}) for base in bases)
        )

    @cached_property
    def _classes(self) -> dict[str, list[list[Node]]]:
        """The classes of a Python file, each with the bases of every definition."""

        found: dict[str, list[list[Node]]] = {}
        if self._language != "python":
            return found
        deadline = time.monotonic() + self._seconds
        for _, captures in matches(_class_query(), self._tree, deadline):
            bases = captures["bases"][0].named_children if "bases" in captures else []
            found.setdefault(self._name(captures["name"][0]), []).append(
                [base for base in bases if base.type not in {"comment", "keyword_argument"}]
            )
        return found

    def origin(self, node: Node, line: int) -> Node:
        return self._origin(node, line)

    def _origin(self, node: Node, line: int) -> Node:
        """The value of a variable that has just one assignment in the file before this line."""

        inner = self._inner(node)
        if inner.type not in _NAMES:
            return node
        assigned = self._assigned.get(self._name(inner), [])
        if len(assigned) == 1 and assigned[0].line < line and assigned[0].value is not None:
            return assigned[0].value
        return node

    @staticmethod
    def _inner(node: Node) -> Node:
        while node.type in {"argument", "parenthesized_expression"} and node.named_child_count == 1:
            node = node.named_children[0]
        return node

    def _parts(self, node: Node) -> Iterator[Node]:
        """A value and what it is made of, but not what is inside a call or another expression."""

        pending = [node]
        count = 0
        while pending and count < _MAX_PARTS:
            part = pending.pop()
            count += 1
            yield part
            if part.type in _GROUPS:
                pending += reversed(part.named_children)

    def _is_constant(self, node: Node) -> bool:
        parts = list(self._parts(node))
        for part in parts:
            if part.type in _STRINGS:
                if self._insertions(part):
                    return False
            elif part.type in _NAMES:
                if not _CONSTANT_NAME.fullmatch(self._name(part)):
                    return False
            elif part.type not in _LITERALS | _GROUPS | _CONTENT and "comment" not in part.type:
                return part.type in {"property_identifier"}
        # A part that was not looked at can be anything.
        return len(parts) < _MAX_PARTS

    def _is_built(self, node: Node) -> bool:
        """A text that something is put into: `"a" + b`, `f"a{b}"`, `"a%s" % b`, `"a".format(b)`."""

        node = self._inner(node)
        if node.type in {"call", "method_invocation", "invocation_expression"}:
            name = self._source[node.start_byte : min(node.end_byte, node.start_byte + _MAX_TEXT)]
            return (
                re.match(rb"(?s)(?:[bruBRU]*[\"'].*?[\"']\s*\.format|[Ss]tring\.[Ff]ormat)\(", name)
                is not None
            )
        operator = node.child_by_field_name("operator")
        if operator is not None and operator.type in _NO_TEXT[self._language == "php"]:
            return False
        has_text = has_value = False
        for part in self._parts(node):
            if part.type in _STRINGS:
                has_text = True
                has_value |= self._insertions(part)
            elif part.type not in _LITERALS | _GROUPS | _CONTENT and "comment" not in part.type:
                is_constant = part.type in _NAMES and _CONSTANT_NAME.fullmatch(self._name(part))
                has_value |= not is_constant
        return has_text and has_value and node.type in _STRINGS | _GROUPS - {"list", "tuple"}

    def _insertions(self, node: Node) -> bool:
        """Whether something other than a constant is inserted into a text."""

        for child in node.named_children:
            if child.type in _CONTENT | _QUOTING or child.type in {"heredoc_start", "heredoc_end"}:
                continue
            if child.type == "heredoc_body":
                return self._insertions(child)
            names = [c for c in child.named_children if c.type not in {"interpolation_brace"}]
            inner = names[0] if names and child.type not in _NAMES else child
            if not (inner.type in _NAMES and _CONSTANT_NAME.fullmatch(self._name(inner))):
                return True
        return False
