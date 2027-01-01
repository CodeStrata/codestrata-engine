"""What to fix first: gain times hotspot, divided by effort.

The gain comes from severity and confidence. A place that changes often counts up to twice as
much, because people work there again and again. The effort is a rough estimate from the kind of
the finding. All weights are a judgement and stand in this file.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from math import log2

from codestrata.analysis.dead_code import RULES as DEAD_CODE
from codestrata.analysis.hotspots import file_hotspots
from codestrata.contracts import Category, Confidence, Finding, FindingStatus, Role, Severity
from codestrata.db import Index
from codestrata.ingest.traverse import set_aside


class Effort(StrEnum):
    SMALL = "small"  # a line or a setting
    MEDIUM = "medium"  # a function
    LARGE = "large"  # a class, a file or several of them


_GAIN = {
    Severity.CRITICAL: 10.0,
    Severity.HIGH: 7.0,
    Severity.MEDIUM: 4.0,
    Severity.LOW: 2.0,
    Severity.INFO: 0.5,
}
_CERTAINTY = {Confidence.HIGH: 1.0, Confidence.MEDIUM: 0.8, Confidence.LOW: 0.5}
_COST = {Effort.SMALL: 1.0, Effort.MEDIUM: 2.0, Effort.LARGE: 4.0}
_BY_CATEGORY = {
    Category.SECURITY: Effort.SMALL,
    Category.SUPPLY_CHAIN: Effort.SMALL,
    Category.AI_READINESS: Effort.SMALL,
    Category.SLOP: Effort.SMALL,
    Category.HEALTH: Effort.MEDIUM,
    Category.ARCH: Effort.LARGE,
}
_BY_RULE = {
    "dead-code/unused": Effort.SMALL,
    "health/brain-class": Effort.LARGE,
    "health/low-cohesion": Effort.LARGE,
    "health/copied-code": Effort.LARGE,
    "technical_debt.oversized-type": Effort.LARGE,
}
# A person has decided about the first, and nobody knows if the second is still there.
_NOT_TO_DO = frozenset({FindingStatus.EXCEPTED, FindingStatus.STALE})


@dataclass(frozen=True)
class Task:
    """Findings in one file that are fixed in one go: all about its structure, or all of a rule."""

    rule_id: str
    path: str
    # The rule and the first line of the worst finding, and what it says.
    line: int | None
    message: str
    severity: Severity
    findings: tuple[str, ...]
    effort: Effort
    # From 1 to 2, or None when the file has no place in the ranking.
    hotspot: float | None
    score: float
    # `sample code` for a file in a folder with such a name. It ranks below production code.
    place: str = ""


def prioritize(index: Index, findings: Iterable[Finding]) -> tuple[Task, ...]:
    """Every task, the most useful one first."""

    ranked = file_hotspots(index, now=None).ranked
    highest = max((item.value for item in ranked), default=0)
    # The values of a few files are far above all others, and a logarithm keeps the rest apart.
    heat = {
        item.path: 1 + log2(1 + item.value) / log2(1 + highest) if highest else 1.0
        for item in ranked
    }
    paths = dict(
        index.connection.execute("SELECT id, cyclomatic FROM symbols WHERE cyclomatic IS NOT NULL")
    )
    groups: dict[tuple[str, str], list[Finding]] = defaultdict(list)
    for finding in findings:
        if finding.status not in _NOT_TO_DO:
            groups[_kind(finding), finding.path].append(finding)
    tasks = [_task(items, heat.get(path), paths) for (_, path), items in groups.items()]
    return tuple(sorted(tasks, key=lambda t: (bool(t.place), -t.score, t.path, t.rule_id)))


def _kind(finding: Finding) -> str:
    # Long, nested and complicated code is one problem with many names.
    is_structure = finding.category is Category.HEALTH and not finding.rule_id.startswith(DEAD_CODE)
    return Category.HEALTH if is_structure else finding.rule_id


def _gain(finding: Finding) -> float:
    return _GAIN[finding.severity] * _CERTAINTY[finding.confidence]


def _task(findings: list[Finding], hotspot: float | None, paths: Mapping[str, int]) -> Task:
    # Of several long functions, the worst one is what the task says, and not the first one.
    findings.sort(
        key=lambda f: (-_gain(f), -paths.get(f.symbol_id or "", 0), f.line_start or 0, f.id)
    )
    first = findings[0]
    effort = _BY_RULE.get(first.rule_id) or _BY_CATEGORY[first.category]
    # Ten findings in a file are worse than one, but not ten times as bad, and cost more too.
    gain = _gain(first) * (1 + log2(len(findings)) / 4)
    return Task(
        first.rule_id,
        first.path,
        first.line_start,
        first.message,
        first.severity,
        tuple(finding.id for finding in findings),
        effort,
        None if hotspot is None else round(hotspot, 2),
        round(gain * (hotspot or 1.0) / _COST[effort], 2),
        aside.reason if (aside := set_aside(first.path, Role.PROD)) else "",
    )
