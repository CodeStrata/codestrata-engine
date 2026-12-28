"""Hotspots: complicated code that changes often.

A file or function with unknown complexity or churn is never ranked, neither high nor low. It is
in a list of its own. The formulas are M22 and M23 of v0.3.1.
"""

from __future__ import annotations

from dataclasses import dataclass

from codestrata.contracts import Role
from codestrata.db import Index

_SECONDS_PER_DAY = 86_400
# From here on, two files are said to change together.
MIN_COUPLING = 0.3


@dataclass(frozen=True)
class Hotspot:
    """A file, or a function in one."""

    id: str
    path: str
    complexity: int
    changed_lines: int
    health: float | None
    owner: str | None
    staleness_days: int | None

    @property
    def value(self) -> int:
        return self.complexity * self.changed_lines


@dataclass(frozen=True)
class Coupling:
    """Two files that change together, and whether the code shows why."""

    path_a: str
    path_b: str
    shared_commits: int
    ratio: float
    is_linked: bool


@dataclass(frozen=True)
class Ranking:
    ranked: tuple[Hotspot, ...]
    # Without a value because the complexity or the churn is not known.
    unknown: tuple[str, ...]


def file_hotspots(index: Index, *, now: int | None, role: Role = Role.PROD) -> Ranking:
    """Files by complexity times changed lines. `now` is the time of the commit HEAD."""

    rows = index.connection.execute(
        "SELECT f.path, f.path, "
        # In a complete file, only a method without a body has no value.
        "CASE WHEN f.parse_status = 'ok' "
        "THEN f.loose_branches + coalesce(sum(s.cyclomatic), 0) END, "
        "f.churn_12m, f.health_score, f.top_owner, f.last_commit_unix "
        "FROM files f LEFT JOIN symbols s ON s.path = f.path AND s.kind IN ('function', 'method') "
        "WHERE f.role = ? AND f.parse_status != 'unsupported' GROUP BY f.path",
        (role,),
    )
    return _rank(index, rows.fetchall(), now)


def function_hotspots(
    index: Index, *, now: int | None, path: str | None = None, role: Role = Role.PROD
) -> Ranking:
    """Functions by complexity times changed lines (X-Ray), in all files or in one."""

    rows = index.connection.execute(
        "SELECT s.id, s.path, s.cyclomatic, s.churn_12m, f.health_score, f.top_owner, "
        "f.last_commit_unix FROM symbols s JOIN files f USING (path) "
        "WHERE s.kind IN ('function', 'method') AND f.role = ? AND ? IN (s.path, '') "
        "AND (s.cyclomatic IS NOT NULL OR f.parse_status != 'ok')",
        (role, path or ""),
    )
    return _rank(index, rows.fetchall(), now)


def _rank(
    index: Index,
    rows: list[tuple[str, str, int | None, int | None, float, str, int]],
    now: int | None,
) -> Ranking:
    # Before the history is read, the churn is zero and says nothing.
    has_history = bool(index.get_meta("history_read"))
    ranked = []
    unknown = []
    for identifier, path, complexity, churn, health, owner, last in rows:
        if complexity is None or churn is None or not has_history:
            unknown.append(identifier)
            continue
        days = _staleness_days(now, last)
        ranked.append(Hotspot(identifier, path, complexity, churn, health, owner, days))
    ranked.sort(key=lambda item: (-item.value, item.id))
    return Ranking(tuple(ranked), tuple(sorted(unknown)))


def _staleness_days(now: int | None, last: int | None) -> int | None:
    if now is None or last is None or last > now:
        return None
    return (now - last) // _SECONDS_PER_DAY


def couplings(index: Index) -> tuple[Coupling, ...]:
    """Files that change together, strongest first. An unlinked pair is a hidden dependency."""

    pairs = index.connection.execute(
        "SELECT path_a, path_b, shared_commits, coupling_ratio FROM git_cochange "
        "WHERE coupling_ratio >= ? "
        "ORDER BY coupling_ratio DESC, shared_commits DESC, path_a, path_b",
        (MIN_COUPLING,),
    ).fetchall()
    if not pairs:
        return ()
    path_of = dict(index.connection.execute("SELECT id, path FROM symbols"))
    wanted = {(a, b) for a, b, *_ in pairs}
    linked = set()
    for source, target in index.connection.execute("SELECT src_id, dst_id FROM edges"):
        ends = sorted((path_of.get(source, source), path_of.get(target, target)))
        if (pair := (ends[0], ends[1])) in wanted:
            linked.add(pair)
    return tuple(Coupling(a, b, commits, ratio, (a, b) in linked) for a, b, commits, ratio in pairs)
