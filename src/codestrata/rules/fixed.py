"""Whether a value in Python comes only from the code itself, and never from outside.

`f"DELETE FROM {table}"` is no injection when `table` runs over names that stand in the code. This
follows a name to everything that gives it a value in its scope. Whatever it cannot follow, such as
a parameter, an attribute, a list that can grow or a call, is not fixed, so the finding stays.
"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass

from tree_sitter import Node

_MAX_STEPS = 2_000
_PLAIN = frozenset({"integer", "float", "true", "false", "none", "string_content"})
# Fixed when all parts are.
_PARTS = frozenset(
    "binary_operator boolean_operator concatenated_string parenthesized_expression tuple "
    "unary_operator".split()
)
_GROWING = frozenset({"list", "set", "list_comprehension", "set_comprehension"})
_COMPREHENSIONS = frozenset(
    "dictionary_comprehension generator_expression list_comprehension set_comprehension".split()
)
_FUNCTIONS = frozenset({"function_definition", "lambda"})
# A number cannot change a statement, wherever it comes from.
_NUMBERS = frozenset({"float", "int", "len", "range"})
_COPIES = frozenset({"str", "tuple"})
_TEXT_METHODS = frozenset({"format", "join"})
# The names of the fields of a class. They stand in its code.
_FIELD_NAMES = frozenset({"__dataclass_fields__", "_fields", "model_fields"})


@dataclass(frozen=True, slots=True)
class _Binding:
    """One way in which a name gets its value. Without a node, nothing is known about it."""

    node: Node | None = None
    is_element: bool = False  # it runs over the node
    place: int | None = None  # its place in each element
    is_class: bool = False
    is_constant: bool = False  # imported, with the name of a constant


_UNKNOWN = _Binding()


def _text(node: Node | None) -> str:
    return "" if node is None or node.text is None else node.text.decode("utf-8", "replace")


class FixedValues:
    """Answers for one syntax tree of Python."""

    def __init__(self, root: Node, seconds: float) -> None:
        self._root = root
        self._deadline = time.monotonic() + seconds
        self._scopes: dict[int, dict[str, list[_Binding]]] = {}
        # Names that another scope can change.
        self._shared: set[str] | None = None
        self._steps = 0

    def is_fixed(self, node: Node) -> bool:
        self._steps = 0
        return self._fixed(node, frozenset(), is_named=False)

    def _fixed(self, node: Node, seen: frozenset[tuple[int, str]], *, is_named: bool) -> bool:
        """`is_named` is for a value that has a name, so that other code could add to a list."""

        self._steps += 1
        if self._steps > _MAX_STEPS:
            return False
        if node.type == "identifier":
            return self._name(node, seen)
        if node.type == "attribute":
            return self._field_names(node)
        if node.type == "call":
            return self._call(node, seen, is_named=is_named)
        if node.type in _GROWING and is_named:
            return False
        is_named |= node.type in _COMPREHENSIONS
        parts = _parts(node)
        return parts is not None and all(
            self._fixed(part, seen, is_named=is_named) for part in parts
        )

    def _field_names(self, node: Node) -> bool:
        owner = node.child_by_field_name("object")
        return (
            owner is not None
            and owner.type == "identifier"
            and _text(node.child_by_field_name("attribute")) in _FIELD_NAMES
            and self._is_class(owner)
        )

    def _call(self, node: Node, seen: frozenset[tuple[int, str]], *, is_named: bool) -> bool:
        function = node.child_by_field_name("function")
        given = node.child_by_field_name("arguments")
        if function is None or given is None:
            return False
        name = _text(function)
        if function.type == "identifier":
            if name not in _NUMBERS | _COPIES or self._bindings(function) is not None:
                return False
            if name in _NUMBERS:
                return True
        elif not self._is_text_method(function, seen):
            return False
        # `join(x for x in y)` has no list of arguments.
        is_named = is_named and name == "tuple"
        values = [given] if given.type == "generator_expression" else given.named_children
        return all(
            self._fixed(value.child_by_field_name("value") or value, seen, is_named=is_named)
            for value in values
            if value.type != "comment"
        )

    def _is_text_method(self, node: Node, seen: frozenset[tuple[int, str]]) -> bool:
        """A method such as `", ".join`, of a text that is fixed too."""

        owner = node.child_by_field_name("object")
        return (
            owner is not None
            and owner.type in {"string", "concatenated_string", "parenthesized_expression"}
            and _text(node.child_by_field_name("attribute")) in _TEXT_METHODS
            and self._fixed(owner, seen, is_named=False)
        )

    # --- Names

    def _name(self, node: Node, seen: frozenset[tuple[int, str]]) -> bool:
        found = self._bindings(node)
        if found is None:
            return False
        scope, bindings = found
        key = (scope, _text(node))
        # `a = a + "x"` is fixed when everything else that gives `a` a value is.
        return key in seen or all(self._binding(item, seen | {key}) for item in bindings)

    def _binding(self, binding: _Binding, seen: frozenset[tuple[int, str]]) -> bool:
        node = binding.node
        if node is None:
            return binding.is_constant
        if not binding.is_element:
            return self._fixed(node, seen, is_named=True)
        if node.type not in {"list", "set", "tuple"}:
            return binding.place is None and self._fixed(node, seen, is_named=True)
        items = [item for item in node.named_children if item.type != "comment"]
        values = [item if binding.place is None else _at(item, binding.place) for item in items]
        return all(
            value is not None and self._fixed(value, seen, is_named=True) for value in values
        )

    def _is_class(self, node: Node) -> bool:
        found = self._bindings(node)
        return found is not None and all(binding.is_class for binding in found[1])

    def _bindings(self, node: Node) -> tuple[int, list[_Binding]] | None:
        """The scope that a name belongs to, and all that gives it a value there."""

        name = _text(node)
        inner, scope = node, node.parent
        is_in_function = False
        while scope is not None:
            found: list[_Binding] = []
            if scope.type in _COMPREHENSIONS:
                found = list(_loops(scope, name, inner))
            elif scope.type in _FUNCTIONS or scope == self._root:
                found = self._scope(scope).get(name, [])
                is_in_function = True
            elif scope.type == "class_definition" and not is_in_function:
                found = [_UNKNOWN] if name in self._scope(scope) else []
            if found:
                if scope.type not in _COMPREHENSIONS and self._can_change(scope, name):
                    found = [_UNKNOWN]
                return scope.id, found
            inner, scope = scope, scope.parent
        return None

    def _can_change(self, scope: Node, name: str) -> bool:
        if self._shared is None:
            self._shared = {
                _text(child)
                for part in self._walk(self._root)
                if part.type in {"global_statement", "nonlocal_statement"}
                for child in part.named_children
            }
        return name in self._shared or (scope == self._root and "*" in self._scope(scope))

    def _walk(self, node: Node) -> Iterator[Node]:
        pending = [node]
        while pending:
            if time.monotonic() > self._deadline:
                raise TimeoutError
            part = pending.pop()
            yield part
            pending += part.named_children

    def _scope(self, scope: Node) -> dict[str, list[_Binding]]:
        if scope.id not in self._scopes:
            names: dict[str, list[_Binding]] = defaultdict(list)
            for name, binding in self._bound_in(scope):
                names[name].append(binding)
            self._scopes[scope.id] = dict(names)
        return self._scopes[scope.id]

    def _bound_in(self, scope: Node) -> Iterator[tuple[str, _Binding]]:
        if scope.type in _FUNCTIONS and (given := scope.child_by_field_name("parameters")):
            for parameter in given.named_children:
                yield _parameter(parameter), _UNKNOWN
        body = scope if scope == self._root else scope.child_by_field_name("body")
        pending = [] if body is None else [body]
        while pending:
            if time.monotonic() > self._deadline:
                raise TimeoutError
            node = pending.pop()
            if node.type in {"function_definition", "class_definition"}:
                is_class = node.type == "class_definition"
                yield _text(node.child_by_field_name("name")), _Binding(is_class=is_class)
                continue
            if node.type == "lambda":
                continue
            yield from _bound_by(node)
            pending += node.named_children


def _parts(node: Node) -> list[Node] | None:
    """What a value is made of, or None when that does not say what it is."""

    children = [child for child in node.named_children if child.type != "comment"]
    if node.type in _PLAIN:
        return []
    if node.type == "string":
        inserted = [child for child in children if child.type == "interpolation"]
        # A format such as `{a:{b}}` has a value in it too.
        formats = [part for child in inserted for part in child.named_children[1:]]
        if any(part.named_children for part in formats):
            return None
        return [child.named_children[0] for child in inserted if child.named_children]
    if node.type in _PARTS or node.type in {"list", "set"}:
        return children
    if node.type == "conditional_expression" and len(children) == 3:
        return [children[0], children[2]]
    if node.type in _COMPREHENSIONS - {"dictionary_comprehension"}:
        return node.children_by_field_name("body") or None
    return None


def _at(item: Node, place: int) -> Node | None:
    parts = [child for child in item.named_children if child.type != "comment"]
    is_plain = item.type == "tuple" and all(part.type != "list_splat" for part in parts)
    return parts[place] if is_plain and place < len(parts) else None


def _bound_by(node: Node) -> Iterator[tuple[str, _Binding]]:
    """The names that a node gives a value, without what is inside it."""

    kind = node.type
    left = node.child_by_field_name("left")
    right = node.child_by_field_name("right")
    if kind == "assignment" and left is not None and right is not None:
        while right.type == "assignment" and (value := right.child_by_field_name("right")):
            right = value
        if left.type == "identifier":
            yield _text(left), _Binding(right)
            return
    if kind == "for_statement" and left is not None and right is not None:
        yield from _targets(left, right)
    elif kind in {"import_statement", "import_from_statement"}:
        yield from _imported(node)
    elif kind == "wildcard_import":
        yield "*", _UNKNOWN
    elif kind in {"as_pattern_target", "case_pattern"}:
        yield from ((name, _UNKNOWN) for name in _names(node))
    elif kind == "named_expression":
        yield _text(node.child_by_field_name("name")), _UNKNOWN
    elif kind == "augmented_assignment" or (kind == "assignment" and right is not None):
        yield from ((name, _UNKNOWN) for name in _names(left))


def _imported(node: Node) -> Iterator[tuple[str, _Binding]]:
    is_from = node.type == "import_from_statement"
    for item in node.children_by_field_name("name"):
        name = _text(item.child_by_field_name("alias") or item).partition(".")[0]
        is_constant = is_from and name.isupper()
        # By custom, only a class starts with a capital and has small letters too.
        is_class = is_from and name.lstrip("_")[:1].isupper() and not is_constant
        yield name, _Binding(is_class=is_class, is_constant=is_constant)


def _parameter(node: Node) -> str:
    while node.type != "identifier":
        inner = node.child_by_field_name("name") or next(iter(node.named_children), None)
        if inner is None:
            return ""
        node = inner
    return _text(node)


def _names(node: Node | None) -> Iterator[str]:
    if node is None:
        return
    if node.type == "identifier":
        yield _text(node)
    elif node.type not in {"attribute", "subscript"}:
        for child in node.named_children:
            yield from _names(child)


def _targets(left: Node, right: Node) -> Iterator[tuple[str, _Binding]]:
    if left.type == "identifier":
        yield _text(left), _Binding(right, is_element=True)
        return
    if left.type in {"attribute", "subscript"}:
        return
    items = [child for child in left.named_children if child.type != "comment"]
    has_splat = any(item.type == "list_splat_pattern" for item in items)
    for place, item in enumerate(items):
        if item.type == "identifier" and not has_splat:
            yield _text(item), _Binding(right, is_element=True, place=place)
        else:
            yield from ((name, _UNKNOWN) for name in _names(item))


def _loops(comprehension: Node, name: str, inner: Node) -> Iterator[_Binding]:
    """What a comprehension gives a name, seen from one of its parts."""

    for clause in comprehension.named_children:
        # `x for x in x` runs over an `x` from outside.
        if inner.type == "for_in_clause" and clause.start_byte >= inner.start_byte:
            return
        left = clause.child_by_field_name("left")
        right = clause.child_by_field_name("right")
        if clause.type == "for_in_clause" and left is not None and right is not None:
            yield from (binding for found, binding in _targets(left, right) if found == name)
