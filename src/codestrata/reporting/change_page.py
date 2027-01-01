"""The page about one change: `pr-check --format html`.

It is one file for a person, to open from the disk or as an artifact of a CI run. As in
`report.html`, every value is from an untrusted repository, the template escapes all of them, and
the page has no script. The picture of the links is a plain drawing.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from codestrata.contracts import OPEN_STATUSES, Severity
from codestrata.diff.graph import MAX_CYCLES, graph_lines
from codestrata.reporting.github import count_findings
from codestrata.reporting.html import render_page

_MAX_FINDINGS = 200
_MAX_ROWS = 50
_MAX_SERVICES = 3  # in the first card
_MAX_BOXES = 12  # in one column of the picture

_WIDTH, _HEIGHT, _STEP, _TOP = 250, 40, 54, 34
_COLUMN = _WIDTH + 105
_MAX_LETTERS = 32
# What the lines and boxes are, in the order of the legend. Only what is there gets into it.
_LINES = {
    "cycle": "New cycle",
    "package": "New cycle, usually harmless",
    "crossing": "New link between layers",
    "hint": "New link between layers, a hint from folder names",
    "service": "New data store or AI service",
    "new": "New link",
    "gone": "Link that is gone",
    "same": "Link as before",
    "partner": "Usually changes together, but not in this change",
}
_CHANGES = {
    "added": "new file",
    "deleted": "deleted",
    "modified": "changed",
    "renamed": "renamed",
    "copied": "copied",
}
# No path starts like this, so a file cannot be taken for a service.
_SERVICE = "//"
type _Pair = tuple[str, str]
# A link can be in a cycle and against the layers. Then it has two lines.
type _Looks = dict[_Pair, list[str]]


def render_change(
    document: Mapping[str, Any], fail_on: Severity | None, failures: Sequence[str]
) -> str:
    """The page. `failures` are the reasons why the gate `fail_on` does not let the change pass."""

    findings = [item for item in document["findings"] if item["status"] in OPEN_STATUSES]
    counts = Counter(item["severity"] for item in findings)
    titles = {rule["id"]: rule["title"] for rule in document["rules"]}
    broken = len(document["graph_diff"]["broken_cycles"])
    page = render_page(
        "change.html.j2",
        **document,
        shown=findings[:_MAX_FINDINGS],
        more_findings=len(findings[_MAX_FINDINGS:]),
        counted=count_findings(document),
        settled=Counter(
            item["status"] for item in document["findings"] if item["status"] not in OPEN_STATUSES
        ),
        by_severity={name: counts[name] for name in Severity if counts[name]},
        titles=titles,
        gaps=[check for check in document["checks"] if check["is_gap"]],
        links=graph_lines(document["graph_diff"]),
        picture=draw(document),
        reasons=_reasons(document, findings),
        broken=f"{broken}{' or more' if broken == MAX_CYCLES else ''}" if broken else "",
        fail_on=fail_on,
        failures=failures,
        max_rows=_MAX_ROWS,
    )
    # The runner of GitHub reads `##[` as a command anywhere in a line of the output.
    return page.replace("##[", "#&#35;[") + "\n"


@dataclass(frozen=True)
class Reason:
    """One number of the first card. Without a count, nobody knows it."""

    label: str
    count: int | None
    note: str
    is_partial: bool = False


def _reasons(document: Mapping[str, Any], findings: Sequence[Mapping[str, Any]]) -> list[Reason]:
    graph = document["graph_diff"]
    is_partial = graph["status"] != "complete"
    levels = Counter(item["severity"] for item in findings)
    notes = levels.pop(Severity.INFO, 0)
    count = len(findings) - notes
    package_only = sum(item["package_only"] for item in graph["new_cycles"])
    services = sorted({item["name"] for item in graph["new_external_edges"]})
    hints = sum(not item["configured"] for item in graph["new_crossings"])

    def of_graph(label: str, name: str, note: str) -> Reason:
        count = len(graph[name])
        if is_partial:
            # Zero of what was not seen is no good news.
            return Reason(label, count or None, "not checked completely", is_partial=True)
        return Reason(label, count, note if count else "none")

    named = ", ".join(f"{levels[name]} {name}" for name in Severity if levels[name])
    few = ", ".join(services[:_MAX_SERVICES]) + (" and more" * (len(services) > _MAX_SERVICES))
    has_gaps = any(check["is_gap"] for check in document["checks"])
    partners = len(document["partners"])
    if document["history_is_complete"]:
        missing = Reason(
            "Missing partners", partners, "files that usually change too" if partners else "none"
        )
    else:
        note = "the Git history is incomplete" if document["history"] else "no Git history"
        missing = Reason("Missing partners", partners or None, note, is_partial=True)
    return [
        Reason(f"New findings{f' (+{notes} info)' if notes else ''}", count, named or "none")
        if count or not has_gaps
        else Reason("New findings", None, "not checked completely", is_partial=True),
        of_graph(
            "New cycles",
            "new_cycles",
            f"{package_only} usually harmless"
            if package_only
            else "of files that import each other",
        ),
        of_graph(
            "Layer crossings",
            "new_crossings",
            f"{hints} only a hint from folder names" if hints else "against the layers",
        ),
        of_graph("New AI or data services", "new_external_edges", few),
        missing,
    ]


# --- The picture


@dataclass(frozen=True)
class Box:
    key: str
    x: int
    y: int
    label: str
    note: str
    look: str  # `changed`, `other`, `service` or `partner`


@dataclass(frozen=True)
class Line:
    look: str
    path: str
    title: str


@dataclass(frozen=True)
class Picture:
    boxes: tuple[Box, ...]
    lines: tuple[Line, ...]
    legend: tuple[tuple[str, str], ...]
    heads: tuple[tuple[int, str], ...]
    left_out: int
    width: int
    height: int


def draw(document: Mapping[str, Any]) -> Picture | None:
    """The changed files in the middle, what uses them at the left, what they use at the right."""

    graph = document["graph_diff"]
    near = graph["nearby"]
    changed = {item["path"]: _CHANGES[item["change"]] for item in near["files"]}
    looks = _looks(graph, document["partners"], changed)
    if not looks:
        return None
    services = {_SERVICE + item["target"]: item for item in graph["new_external_edges"]}
    partners = {item["partner"] for item in document["partners"]} - changed.keys()

    linked: dict[str, set[str]] = defaultdict(set)
    sources: set[str] = set()
    targets: set[str] = set()
    weight: Counter[str] = Counter()
    order = list(_LINES)
    for (source, target), (look, *_) in looks.items():
        linked[source].add(target)
        linked[target].add(source)
        for path in (source, target):
            weight[path] = max(weight[path], len(order) - order.index(look))
        if source in changed:
            targets.add(target)
        elif target in changed:
            sources.add(source)
    # A file on both sides stands with those that are used, as does the rest of a cycle.
    right = linked.keys() - changed.keys() - (sources - targets)
    left = sources - targets

    def best(paths: Iterable[str]) -> list[str]:
        return sorted(paths, key=lambda path: (-weight[path], path))[:_MAX_BOXES]

    def beside(paths: Iterable[str], rows: Mapping[str, int]) -> list[str]:
        """In the order of what they are linked to, so that few lines cross."""

        def place(path: str) -> tuple[float, str]:
            near_rows = [rows[other] for other in linked[path] if other in rows]
            return (sum(near_rows) / len(near_rows) if near_rows else len(rows), path)

        return sorted(best(paths), key=place)

    center = sorted(best(changed))
    rows = {path: number for number, path in enumerate(center)}
    heads = ("Use the changed files", "In this change", "Used by them, or missing")
    found = (beside(left, rows), center, beside(right, rows))
    columns = [(head, paths) for head, paths in zip(heads, found, strict=True) if paths]
    height = max(len(paths) for _, paths in columns)

    boxes: dict[str, Box] = {}
    for column, (_, paths) in enumerate(columns):
        x = column * _COLUMN
        start = _TOP + (height - len(paths)) * _STEP // 2
        for number, path in enumerate(paths):
            if service := services.get(path):
                is_store = service["kind"] == "datastore"
                name, note, look = service["name"], "data store", "service"
                note = note if is_store else "AI service"
            elif path in changed:
                name, note, look = path, changed[path], "changed"
            elif path in partners:
                name, note, look = path, "not in this change", "partner"
            else:
                name, note, look = path, "not changed", "other"
            boxes[path] = Box(path, x, start + number * _STEP, _short(name), note, look)
    drawn = [
        (look, pair, lane)
        for pair, of_pair in looks.items()
        if boxes.keys() >= set(pair)
        for lane, look in enumerate(of_pair)
    ]
    # The most important ones are drawn last, over the others.
    lines = [
        Line(look, _curve(boxes[pair[0]], boxes[pair[1]], lane), _title(pair, look, services))
        for look, pair, lane in sorted(drawn, key=lambda item: (-order.index(item[0]), item[1:]))
    ]
    used = {look for look, _, _ in drawn}
    return Picture(
        tuple(boxes.values()),
        tuple(lines),
        tuple((look, text) for look, text in _LINES.items() if look in used),
        tuple((number * _COLUMN, head) for number, (head, _) in enumerate(columns)),
        len(left)
        + len(changed)
        + len(right)
        - len(boxes)
        + near["more_files"]
        + near["more_links"],
        (len(columns) - 1) * _COLUMN + _WIDTH + 85,
        _TOP + height * _STEP,
    )


def _looks(
    graph: Mapping[str, Any], partners: Sequence[Mapping[str, Any]], changed: Collection[str]
) -> _Looks:
    """What each line is. Of a link that is new and says more, only that counts."""

    looks: _Looks = {}
    for cycle in graph["new_cycles"]:
        for pair in pairwise(cycle["files"]):
            looks.setdefault(pair, ["package" if cycle["package_only"] else "cycle"])
    for item in graph["new_crossings"]:
        look = "crossing" if item["configured"] else "hint"
        looks.setdefault((item["source"], item["target"]), []).append(look)
    for item in graph["new_external_edges"]:
        looks.setdefault((item["path"], _SERVICE + item["target"]), ["service"])
    for link in graph["nearby"]["links"]:
        looks.setdefault((link["source"], link["target"]), [link["state"]])
    for item in partners:
        pair = item["path"], item["partner"]
        if pair[0] in changed and pair not in looks and pair[::-1] not in looks:
            looks[pair] = ["partner"]
    return looks


def _title(pair: _Pair, look: str, services: Mapping[str, Mapping[str, Any]]) -> str:
    target = services[pair[1]]["name"] if pair[1] in services else pair[1]
    return f"{_LINES[look]}: {pair[0]} {'and' if look == 'partner' else 'to'} {target}"


def _short(name: str) -> str:
    """The end of a path says more than its start."""

    return name if len(name) <= _MAX_LETTERS else f"\u2026{name[1 - _MAX_LETTERS :]}"


def _curve(start: Box, end: Box, lane: int) -> str:
    # Two files that need each other have two lines, one above the other.
    apart = 6 + 8 * lane
    y1, y2 = start.y + _HEIGHT // 2, end.y + _HEIGHT // 2
    if start.x == end.x:
        shift = apart if start.y < end.y else -apart
        x = start.x + _WIDTH
        bend = x + 30 + min(40, abs(y1 - y2) // 8) + shift
        return f"M{x} {y1 + shift}C{bend} {y1 + shift} {bend} {y2 - shift} {x + 3} {y2 - shift}"
    if start.x < end.x:
        x1, x2, shift = start.x + _WIDTH, end.x - 3, -apart
    else:
        x1, x2, shift = start.x, end.x + _WIDTH + 3, apart
    half = (x1 + x2) // 2
    return f"M{x1} {y1 + shift}C{half} {y1 + shift} {half} {y2 + shift} {x2} {y2 + shift}"
