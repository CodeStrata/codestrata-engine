"""Code Health: a score from 1 to 10 for each file, and the reasons for it.

Every file starts at 10. Each kind of problem takes points away, up to a limit, so that one kind
alone cannot decide the score. The weights are a judgement and not a measurement; they are all in
this file. The inspiration are the published ideas of CodeScene and of Lanza and Marinescu
("Object-Oriented Metrics in Practice").

Only completely parsed production and test code has a score. Branches outside named functions, as in
a script, count for hotspots but not here.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Container, Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from itertools import chain

from codestrata.analysis.clones import Clone, CloneResult, find_clones
from codestrata.contracts import (
    UNRESOLVED_PREFIX,
    Category,
    Confidence,
    EvidenceClass,
    Finding,
    OriginTool,
    ParseStatus,
    Role,
    Severity,
    SymbolKind,
    finding_id,
)
from codestrata.db import Index
from codestrata.ingest.metrics import CONSTRUCTORS

RULES = "health/"
RED_BELOW = 6.0
GREEN_FROM = 9.5

NOT_PROGRAMS = frozenset({"css", "html", "shell", "sql"})
_EMPTY = sha256(b"").hexdigest()

# A long function with many paths and deep nesting.
BRAIN_METHOD_LINES = 65
BRAIN_METHOD_PATHS = 15
BRAIN_METHOD_NESTING = 3
# A class, or a file without one, that does too much and has a brain method.
BRAIN_CLASS_LINES = 200
BRAIN_CLASS_PATHS = 47
BRAIN_MODULE_LINES = 500
BRAIN_MODULE_PATHS = 100
BUMPS = 2
CONDITION_OPERATORS = 3
PRIMITIVE_PARAMETERS = 4
UNRELATED_GROUPS = 3
COPIED_PART = 0.1
# The CRAP score that a function with 10 paths has without a test.
CRAP = 110.0


class Band(StrEnum):
    RED = "red"
    YELLOW = "yellow"
    GREEN = "green"


class Smell(StrEnum):
    BRAIN_METHOD = "brain-method"
    BRAIN_CLASS = "brain-class"
    BUMPY_ROAD = "bumpy-road"
    COMPLEX_CONDITIONAL = "complex-conditional"
    PRIMITIVE_OBSESSION = "primitive-obsession"
    LOW_COHESION = "low-cohesion"
    COPIED_CODE = "copied-code"
    UNTESTED_COMPLEXITY = "untested-complexity"
    DEFECT_RISK = "defect-risk"


# Points for each case, the most points in one file, and the severity of a finding.
_WEIGHTS = {
    Smell.BRAIN_METHOD: (1.2, 3.0, Severity.MEDIUM),
    Smell.BRAIN_CLASS: (1.5, 2.0, Severity.MEDIUM),
    Smell.BUMPY_ROAD: (0.3, 1.5, Severity.LOW),
    Smell.COMPLEX_CONDITIONAL: (0.2, 1.0, Severity.LOW),
    Smell.PRIMITIVE_OBSESSION: (0.2, 0.6, Severity.LOW),
    Smell.LOW_COHESION: (0.5, 1.0, Severity.LOW),
    Smell.COPIED_CODE: (3.0, 1.5, Severity.LOW),  # times the copied part of the file
    Smell.UNTESTED_COMPLEXITY: (0.3, 1.5, Severity.LOW),
    Smell.DEFECT_RISK: (0.1, 1.0, Severity.LOW),  # for each bug-fix commit after the first
}


@dataclass(frozen=True)
class _Function:
    id: str
    path: str
    qualname: str
    line_start: int
    line_end: int
    paths: int  # cyclomatic complexity
    nesting: int
    bumps: int
    operators: int
    primitives: int

    @property
    def is_brain(self) -> bool:
        return (
            self.line_end - self.line_start + 1 >= BRAIN_METHOD_LINES
            and self.paths >= BRAIN_METHOD_PATHS
            and self.nesting >= BRAIN_METHOD_NESTING
        )


@dataclass(frozen=True)
class _Class:
    id: str
    path: str
    qualname: str
    line_start: int
    line_end: int
    groups: int | None


@dataclass(frozen=True)
class _Case:
    """One problem. Its points are the weight of the smell times `amount`."""

    smell: Smell
    path: str
    message: str
    symbol: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    amount: float = 1.0


@dataclass(frozen=True)
class FileHealth:
    path: str
    score: float
    # Points taken away, most first.
    reasons: tuple[tuple[Smell, float], ...]

    @property
    def band(self) -> Band:
        return band(self.score)


def band(score: float) -> Band:
    if score < RED_BELOW:
        return Band.RED
    return Band.GREEN if score >= GREEN_FROM else Band.YELLOW


@dataclass(frozen=True)
class CodeRead:
    """How much of the production code has a score. The rest is in a language without a grammar,
    was not parsed completely, or is too large. The limits name what the walk refused."""

    files: int
    read_files: int
    lines: int
    read_lines: int
    # Lines of each language that were not read.
    unread: tuple[tuple[str, int], ...]
    # Files whose lines nobody counted, for example because they are too large.
    uncounted: tuple[str, ...]

    @property
    def percent(self) -> float | None:
        """By lines, rounded down, so that 49.99 never looks like half. None without any code."""

        if not self.files:
            return None
        return self.read_lines * 1000 // self.lines / 10 if self.lines else 0.0

    @property
    def is_enough(self) -> bool:
        """At least half. A file without a count hides in the lines, so then the files count too."""

        return (
            self.read_lines > 0
            and 2 * self.read_lines >= self.lines
            and (not self.uncounted or 2 * self.read_files >= self.files)
        )

    @property
    def status(self) -> str:
        if not self.files:
            return "no_production_code"
        return "scored" if self.is_enough else "insufficient_coverage"

    @property
    def text(self) -> str | None:
        """One sentence for people, or None when there is nothing to say."""

        if not self.files or (self.read_lines == self.lines and not self.uncounted):
            return None
        percent = self.percent or 0
        shown = "less than 1" if 0 < percent < 1 else str(int(percent))
        shares = [(name, 100 * count / self.lines) for name, count in self.unread]
        named = [f"{name}: {share:.0f}%" for name, share in shares if share > 5]
        if not named and shares:
            named = [f"{shares[0][0]}: {'under 1' if shares[0][1] < 1 else round(shares[0][1])}%"]
        if self.uncounted:
            count = len(self.uncounted)
            named.append(f"{count} {'file' if count == 1 else 'files'} not counted")
        if self.uncounted and 2 * self.read_lines >= self.lines and not self.is_enough:
            # The share of the lines would say that all is well.
            return (
                f"We could read {self.read_files} of {self.files} code files ({', '.join(named)})"
            )
        return f"We could read {shown}% of your code ({', '.join(named)})"


def code_read(index: Index) -> CodeRead:
    """Markup, styles, queries and shell scripts are no programs here. Empty files do not count."""

    rows = index.connection.execute(
        "SELECT path, language, loc, parse_status, sha256 FROM files "
        "WHERE role = 'prod' AND language IS NOT NULL ORDER BY path"
    )
    files = read_files = lines = read_lines = 0
    unread: Counter[str] = Counter()
    uncounted = []
    for path, language, loc, status, digest in rows:
        if language in NOT_PROGRAMS or (not loc and digest == _EMPTY):
            continue
        files += 1
        lines += loc
        if status == ParseStatus.OK and loc:
            read_files += 1
            read_lines += loc
        elif loc:
            unread[language] += loc
        else:
            uncounted.append(path)
    ordered = tuple(sorted(unread.items(), key=lambda item: (-item[1], item[0])))
    return CodeRead(files, read_files, lines, read_lines, ordered, tuple(uncounted))


def average_health(scores: Mapping[str, float], lines: Mapping[str, int]) -> float | None:
    """By lines, because a large file weighs more. None when no file has a score."""

    total = sum(count for path, count in lines.items() if path in scores)
    if not total:
        return None
    points = sum(scores[path] * count for path, count in lines.items() if path in scores)
    return round(float(points / total), 1)


def assess_health(index: Index, *, is_part: bool = False) -> dict[str, FileHealth]:
    """Score every file and store the scores, the CRAP scores and the findings.

    With `is_part`, the index has only some files of a repository. Then nothing counts that depends
    on the others: copied code, and code that no test reaches.
    """

    clones = CloneResult({}, ()) if is_part else find_clones(index)
    roles = {
        str(path): Role(role)
        for path, role in index.connection.execute(
            "SELECT path, role FROM files WHERE parse_status = 'ok' AND role IN ('prod', 'test') "
            "ORDER BY path"
        )
    }
    functions = [f for f in _functions(index) if f.path in roles]
    tested = {f.id for f in functions} if is_part else _reached_by_tests(index)
    crap = {f.id: _crap(f.paths, f.id in tested) for f in functions}
    points: dict[str, dict[Smell, float]] = {path: defaultdict(float) for path in roles}
    findings = []
    for case in _cases(index, functions, crap, clones, roles):
        weight, limit, _ = _WEIGHTS[case.smell]
        total = points[case.path][case.smell] + weight * case.amount
        points[case.path][case.smell] = min(limit, total)
        # In tests, long and repetitive code costs points but needs no list of its own.
        if roles[case.path] is Role.PROD:
            findings.append(_finding(case))
    result = {
        path: FileHealth(
            path,
            round(max(1.0, 10.0 - sum(found.values())), 1),
            tuple(
                sorted(((s, round(p, 2)) for s, p in found.items()), key=lambda i: (-i[1], i[0]))
            ),
        )
        for path, found in points.items()
    }
    index.replace_health({path: item.score for path, item in result.items()}, crap)
    index.replace_findings(
        findings,
        evidence_class=EvidenceClass.AST,
        origin_tools={OriginTool.CODESTRATA},
        rules=RULES,
    )
    return result


def _crap(paths: int, is_tested: bool) -> float:
    """Change Risk Anti-Patterns: paths² × (1 - coverage)³ + paths.

    There is no coverage report, so this takes the extremes: 1 for a function that a test can
    reach over the call graph, and 0 for all others.
    """

    return float(paths if is_tested else paths**2 + paths)


def _functions(index: Index) -> Iterator[_Function]:
    rows = index.connection.execute(
        "SELECT id, path, qualname, line_start, line_end, cyclomatic, nesting_depth, bumps, "
        "condition_operators, primitive_params FROM symbols "
        "WHERE kind IN ('function', 'method') AND cyclomatic IS NOT NULL ORDER BY path, id"
    )
    return (_Function(*row) for row in rows)


def _reached_by_tests(index: Index) -> set[str]:
    """Symbols that code in a test file calls, directly or through other symbols.

    An uncertain link counts, because calling tested code untested would be the worse mistake.
    """

    calls: dict[str, list[str]] = defaultdict(list)
    rows = index.connection.execute(
        # A class without a constructor uses the one of its base.
        "SELECT src_id, dst_id FROM edges WHERE kind IN ('call', 'dispatch', 'inherit')"
    )
    for source, target in rows:
        calls[source].append(target)
    # What one reached name stands for besides itself.
    more: dict[str, list[str]] = defaultdict(list)
    owners = {}
    symbols = index.connection.execute(
        "SELECT id, path, kind, name, qualname FROM symbols ORDER BY kind, id"  # classes first
    )
    for identifier, path, kind, name, qualname in symbols:
        if kind == SymbolKind.CLASS:
            owners[path, qualname] = identifier
            more[f"{UNRESOLVED_PREFIX}{name}"].append(identifier)
        elif kind in {SymbolKind.FUNCTION, SymbolKind.METHOD}:
            more[f"{UNRESOLVED_PREFIX}{name}"].append(identifier)
            owner = qualname.rpartition(".")[0]
            is_constructor = name in CONSTRUCTORS or name == owner.rpartition(".")[2]
            if is_constructor and (path, owner) in owners:
                more[owners[path, owner]].append(identifier)
    tests = index.connection.execute(
        "SELECT path FROM files WHERE role = 'test' UNION ALL "
        "SELECT id FROM symbols JOIN files USING (path) WHERE role = 'test'"
    )
    pending = [str(row[0]) for row in tests]
    reached = set(pending)
    while pending:
        item = pending.pop()
        for target in chain(calls.get(item, ()), more.get(item, ())):
            if target not in reached:
                reached.add(target)
                pending.append(target)
    return reached


def _cases(
    index: Index,
    functions: list[_Function],
    crap: dict[str, float],
    clones: CloneResult,
    paths: Iterable[str],
) -> Iterator[_Case]:
    known = set(paths)
    for function in functions:
        yield from _function_cases(function, crap[function.id])
    yield from _class_cases(index, functions, known)
    longest: dict[str, Clone] = {}
    for clone in clones.clones:
        if clone.path not in longest or clone.lines > longest[clone.path].lines:
            longest[clone.path] = clone
    for path, part in clones.ratios.items():
        if part > COPIED_PART and path in known:
            clone = longest[path]
            yield _Case(
                Smell.COPIED_CODE,
                path,
                f"{part:.0%} of the code lines also stand somewhere else. The longest piece has "
                f"{clone.lines} lines, also at {clone.other_path}:{clone.other_start}.",
                line_start=clone.line_start,
                line_end=clone.line_end,
                amount=part,
            )
    rows = index.connection.execute(
        "SELECT path, bugfix_commits_12m, commits_12m FROM files WHERE bugfix_commits_12m > 1 "
        "ORDER BY path"
    )
    for path, fixes, commits in rows:
        if path in known:
            yield _Case(
                Smell.DEFECT_RISK,
                path,
                f"{fixes} of the {commits} commits in 12 months look like bug fixes.",
                amount=fixes - 1,
            )


def _function_cases(function: _Function, crap: float) -> Iterator[_Case]:
    def case(smell: Smell, message: str) -> _Case:
        return _Case(
            smell,
            function.path,
            f"{function.qualname} {message}",
            function.id,
            function.line_start,
            function.line_end,
        )

    if function.is_brain:
        lines = function.line_end - function.line_start + 1
        yield case(
            Smell.BRAIN_METHOD,
            f"has {lines} lines, {function.paths} paths and {function.nesting} levels of nesting.",
        )
    if function.bumps >= BUMPS:
        yield case(Smell.BUMPY_ROAD, f"has {function.bumps} separate blocks of nested logic.")
    if function.operators >= CONDITION_OPERATORS:
        yield case(
            Smell.COMPLEX_CONDITIONAL,
            f"has a condition with {function.operators} logical operators.",
        )
    if function.primitives >= PRIMITIVE_PARAMETERS:
        yield case(
            Smell.PRIMITIVE_OBSESSION,
            f"takes {function.primitives} parameters of primitive types.",
        )
    if crap >= CRAP and crap > function.paths:
        yield case(
            Smell.UNTESTED_COMPLEXITY,
            f"has {function.paths} paths, and no test seems to reach it (CRAP {crap:.0f}).",
        )


def _class_cases(index: Index, functions: list[_Function], known: set[str]) -> Iterator[_Case]:
    in_file: dict[str, list[_Function]] = defaultdict(list)
    for function in functions:
        in_file[function.path].append(function)
    rows = index.connection.execute(
        "SELECT id, path, qualname, line_start, line_end, lcom4 FROM symbols "
        "WHERE kind = 'class' ORDER BY path, id"
    )
    classes: dict[str, list[_Class]] = defaultdict(list)
    for row in rows:
        classes[row[1]].append(_Class(*row))
    for path in sorted(known):
        methods, rest = _by_class(in_file[path], classes[path])
        for item in classes[path]:
            lines = item.line_end - item.line_start + 1
            place = (item.id, item.line_start, item.line_end)
            if lines >= BRAIN_CLASS_LINES and _is_brain(methods[item.id], BRAIN_CLASS_PATHS):
                paths = sum(f.paths for f in methods[item.id])
                message = f"{item.qualname} has {lines} lines and {paths} paths."
                yield _Case(Smell.BRAIN_CLASS, path, message, *place)
            if (item.groups or 0) >= UNRELATED_GROUPS:
                message = f"The methods of {item.qualname} form {item.groups} unrelated groups."
                yield _Case(Smell.LOW_COHESION, path, message, *place)
        # The lines of a function inside another one count once.
        names = {f.qualname for f in rest}
        around = _Around(names)
        outer = [f for f in rest if not around.names(f.qualname)]
        lines = sum(f.line_end - f.line_start + 1 for f in outer)
        if lines >= BRAIN_MODULE_LINES and _is_brain(rest, BRAIN_MODULE_PATHS):
            paths = sum(f.paths for f in rest)
            message = f"The functions of this file have {lines} lines and {paths} paths."
            yield _Case(Smell.BRAIN_CLASS, path, message)


def _by_class(
    functions: list[_Function], classes: list[_Class]
) -> tuple[dict[str, list[_Function]], list[_Function]]:
    """The functions in each class, with those of classes inside it, and the functions in none."""

    named: dict[str, list[_Class]] = defaultdict(list)
    for item in sorted(classes, key=lambda c: c.line_start):
        named[item.qualname].append(item)
    methods: dict[str, list[_Function]] = defaultdict(list)
    rest = []
    around = _Around(named)
    for function in functions:
        names = around.names(function.qualname)
        for name in names:
            # Of several classes with one name, the last one that starts before.
            same = named[name]
            position = bisect_right(same, function.line_start, key=lambda c: c.line_start)
            methods[same[max(0, position - 1)].id].append(function)
        if not names:
            rest.append(function)
    return methods, rest


class _Around:
    """Which of the known names enclose a qualified name.

    What was found is kept, because functions in deep code share their prefixes. It is not kept
    forever, because many long names without a common prefix would need a lot of memory.
    """

    _MAX_KEPT = 10_000

    def __init__(self, known: Container[str]) -> None:
        self._known = known
        self._found: dict[str, tuple[str, ...]] = {"": ()}

    def names(self, qualname: str) -> tuple[str, ...]:
        if len(self._found) > self._MAX_KEPT:
            self._found = {"": ()}
        name = owner = qualname.rpartition(".")[0]
        new = []
        while name not in self._found:
            new.append(name)
            name = name.rpartition(".")[0]
        found = self._found[name]
        for name in reversed(new):
            if name in self._known:
                found = (*found, name)
            self._found[name] = found
        return self._found[owner]


def _is_brain(functions: list[_Function], paths: int) -> bool:
    return any(f.is_brain for f in functions) and sum(f.paths for f in functions) >= paths


def _finding(case: _Case) -> Finding:
    rule = f"{RULES}{case.smell}"
    return Finding(
        # Without the line, so that a finding stays the same when the code moves.
        id=finding_id(rule, OriginTool.CODESTRATA, case.path, case.symbol),
        rule_id=rule,
        category=Category.HEALTH,
        severity=_WEIGHTS[case.smell][2],
        confidence=Confidence.MEDIUM,
        path=case.path,
        line_start=case.line_start,
        line_end=case.line_end,
        symbol_id=case.symbol,
        message=case.message,
    )
