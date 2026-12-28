"""Measurements of one file for Code Health: cohesion, primitive parameters and code lines."""

from __future__ import annotations

import re
from array import array
from collections.abc import Iterable, Sequence
from hashlib import blake2b

from tree_sitter import Node

# Types that say nothing about what a value means.
_PRIMITIVE = re.compile(
    r"[:?\s]*(?:final\s+|Optional\[\s*)?"
    r"(?:bool|boolean|Boolean|byte|bytes|char|decimal|double|Double|float|Float|int|Int32|Int64"
    r"|integer|Integer|long|Long|number|object|short|str|string|String|uint|ulong)"
    r"\s*(?:\]|\?|\|\s*(?:None|null|undefined))?"
)
CONSTRUCTORS = frozenset({"__construct", "__init__", "__new__", "__post_init__", "constructor"})
# In UTF-8, letters outside ASCII are bytes from 0x80 on, which `\w` does not match.
# `self.total`, `this.total`, `this.#total`, `$this->total`, `static::$total`
_MEMBER = re.compile(
    rb"\b(?:self|cls|this|static)\s*(?:\?\.|\.|->|\?->|::)\s*[#$]*([\w$\x80-\xff]+)"
)
_WORD = re.compile(rb"[A-Za-z_$\x80-\xff][\w$\x80-\xff]*")
# In these languages a field has no prefix, so its declaration tells what is one.
_DECLARED_FIELDS = frozenset({"csharp", "java"})
_FIELDS = frozenset(
    {"event_declaration", "event_field_declaration", "field_declaration", "property_declaration"}
)

_LITERAL = re.compile(
    # An escaped quote outside a text, as in a JavaScript pattern, starts no text.
    rb"\\[\"'`\\]"
    rb'|"(?:\\.|[^"\\])*"'
    rb"|'(?:\\.|[^'\\])*'"
    rb"|`(?:\\.|[^`\\])*`"
    rb"|\b[0-9][\w.]*"
)
# Enough for any real file. The rest of a longer one is not compared.
_MAX_LINES = 50_000
_TOKEN = re.compile(rb"[\w\x80-\xff]+|[^\w\s]")
# Every file has these, and they are equal without being copied.
_NOT_COPIED = re.compile(
    rb"(?:(?:import|from|using|use|package|namespace|require|include)\b|\W*$|\}\s*from\b"
    rb"|(?:else|try|finally|do|return|break|continue|pass|end)\W*$)"
)


def is_primitive(text: str) -> bool:
    return _PRIMITIVE.fullmatch(text.strip()) is not None


def unpacked_names(pattern: Node) -> frozenset[bytes]:
    """The members in `const { total, count: n = 0 } = this`."""

    names = set()
    for part in pattern.named_children:
        name = part.child_by_field_name("key") or part.child_by_field_name("left") or part
        if name.type in {"property_identifier", "shorthand_property_identifier_pattern"}:
            names.add((name.text or b"").lstrip(b"$") or b"$")
    return frozenset(names)


def field_names(language: str, owner: Node) -> frozenset[bytes]:
    """The fields that a Java or C# class declares."""

    names: set[bytes] = set()
    if language not in _DECLARED_FIELDS:
        return frozenset()
    # `class Shop(Cart cart)`, whose methods can use `cart`
    for part in owner.named_children:
        if part.type in {"parameter_list", "formal_parameters"}:
            for parameter in part.named_children:
                if name := parameter.child_by_field_name("name"):
                    names.add(name.text or b"")
    body = owner.child_by_field_name("body")
    if body is None:
        return frozenset(names)
    pending = [
        child
        for part in (body, *body.named_children)
        # In a Java enum, the members have a node of their own.
        if part is body or part.type == "enum_body_declarations"
        for child in part.named_children
        if child.type in _FIELDS
    ]
    while pending:
        node = pending.pop()
        name = node.child_by_field_name("name")
        if name is not None and node.type != "field_declaration":
            names.add(name.text or b"")
        elif node.type in _FIELDS or node.type == "variable_declaration":
            pending += [n for n in node.named_children if n.type.startswith("variable_decl")]
    return frozenset(names)


def lcom4(
    language: str,
    owner: str,
    methods: Iterable[tuple[str, bytes, frozenset[bytes]]],
    fields: frozenset[bytes],
) -> int | None:
    """How many unrelated groups the methods of a class form. 1 is cohesive.

    Each method has a name, its text and the members that it unpacks from `this`.
    Two methods belong together when they use the same field or one calls the other. This
    compares names in the text, so a name in a string can join two groups, but never split one.
    Constructors touch every field, and a method that uses no member could be a function, so
    neither says anything. None when no method is left.
    """

    methods = [item for item in methods if item[0] not in CONSTRUCTORS and item[0] != owner]
    has_prefix = language not in _DECLARED_FIELDS
    # `#save` and `$save` are `save` here, as in `_MEMBER`.
    methods = [(name.lstrip("#$") or "$", text, unpacked) for name, text, unpacked in methods]
    members = fields | {name.encode() for name, _, _ in methods}
    parent: dict[bytes, bytes] = {}

    def root(name: bytes) -> bytes:
        while (above := parent.setdefault(name, name)) != name:
            parent[name] = parent[above]
            name = above
        return name

    users = []
    for name, text, unpacked in methods:
        if has_prefix:
            used = {*_MEMBER.findall(text), *unpacked}
        else:
            used = set(_WORD.findall(text)) & members
        used.discard(name.encode())
        if not used:
            continue
        users.append(name.encode())
        for other in used:
            parent[root(other)] = root(name.encode())
    return len({root(name) for name in users}) or None


def code_lines(source: bytes, hidden: Sequence[tuple[int, int]]) -> bytes:
    """The lines that can be copied code: for each a hash, the number of tokens and the line.

    `hidden` are the comments and texts, in order. Names count and literals do not, so a copy
    with another number or message is still a copy.
    """

    parts, position = [], 0
    for start, end in hidden:
        if start >= position:
            parts += [source[position:start], b"\n" * source.count(b"\n", start, end)]
            position = end
    parts.append(source[position:])
    packed = array("Q")
    for number, line in enumerate(b"".join(parts).split(b"\n"), start=1):
        line = line.strip()
        if _NOT_COPIED.match(line):
            continue
        tokens = _TOKEN.findall(_LITERAL.sub(b"0", line))
        digest = int.from_bytes(blake2b(b" ".join(tokens), digest_size=8).digest(), "big")
        if len(packed) >= 2 * _MAX_LINES:
            break
        packed.append(digest)
        packed.append(number << 32 | min(len(tokens), 0xFFFF))
    return packed.tobytes()
