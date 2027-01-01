"""What a change does to a repository, and how risky it is from 0 to 100.

The changed files are analyzed as they were before and as they are after. Only what differs counts,
so nobody has to pay for old problems. The links to the rest of the repository, and the files that
usually change together, come from its index.

Health and rules look at each changed file alone, on both sides in the same way. So the scores can
be higher than those of `codestrata health`, which also knows tests, copies and the history.
"""

from __future__ import annotations

import os
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from codestrata.analysis.health import RED_BELOW, FileHealth, assess_health
from codestrata.analysis.hotspots import file_hotspots
from codestrata.config import CONFIG_NAME, Config, ConfigError, load_config
from codestrata.contracts import (
    CONTROL,
    OPEN_STATUSES,
    Category,
    Confidence,
    EdgeKind,
    EvidenceClass,
    Finding,
    OriginTool,
    Role,
    Severity,
    finding_id,
)
from codestrata.db import Index, open_index
from codestrata.diff.changes import ChangeSet, config_before, write_policy, write_sides
from codestrata.diff.parser import Change, FileDiff
from codestrata.diff.surroundings import Surroundings
from codestrata.ingest import ingest_repository
from codestrata.ingest.metrics import CONSTRUCTORS
from codestrata.ingest.traverse import (
    PARSED_LANGUAGES,
    SKIPPED_DIRECTORIES,
    decode,
    detect_language,
    detect_role,
    read_file,
)
from codestrata.rules.engine import RuleReport, evaluate_rules
from codestrata.rules.exceptions import FILE_NAME
from codestrata.rules.sites import code_of
from codestrata.workspace import below

# The findings of these checks. They are about a change and never about a repository.
RULES = "change/"
HOTSPOTS = 10
# With fewer paths, a file is easy to change, however often that happens.
_HOTSPOT_PATHS = 15
# Files that share this part of their commits usually change together.
USUALLY = 0.6
MAX_LISTED = 5
# A smaller difference is one more parameter or condition.
HEALTH_DROP = 0.5
NEW_FILE_DROP = 2.0
HEALTHY = 8.0  # A file that stays here can lose a little without much harm.
_MAX_REACHED = 20_000
# The most lines of a finding that are looked at.
_MAX_LINES = 300
_LOCK = re.compile(
    r"(?:^|/)(?:package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|[^/]*\.lock)$"
)
_SCRIPT_SUFFIXES = frozenset({".cjs", ".js", ".jsx", ".mjs", ".mts", ".ts", ".tsx"})
_NOT_REVIEWED = frozenset({Role.GENERATED, Role.VENDOR})
# Lines that say nothing about what a file does when it is loaded.
_QUIET_LINE = re.compile(
    r"\s*(?:$|[#*]|//|/\*|<!--|[\])}]+[;,]?\s*$|(?:import|from|use|using|package|namespace)\b)"
)


class Level(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass(frozen=True)
class Side:
    """The changed files before or after the change."""

    root: Path
    index: Index
    health: Mapping[str, FileHealth]

    def text(self, path: str, max_bytes: int) -> str | None:
        content = read_file(self.root / path, max_bytes)
        return None if content is None else decode(content)


@dataclass(frozen=True)
class Comparison:
    change: ChangeSet
    config: Config  # of before the change
    policy: Path  # the folder with the exceptions of before the change
    policy_names: frozenset[str]  # the files of the repository that the rules come from
    before: Side
    after: Side
    unread: tuple[str, ...]
    # How many rules could not read all that they are about.
    partial_rules: int = 0
    # Lists of packages that could not be read completely.
    unread_manifests: tuple[str, ...] = ()

    def base_path(self, file: FileDiff) -> str:
        """The path that the file has on the side `before`."""

        old = file.old_path or file.path
        return file.path if _is_same_kind(file.path, old) else old


@dataclass(frozen=True)
class HealthChange:
    path: str
    before: float | None  # None for a file that is new or could not be parsed
    after: float | None
    # What takes more points away than before, most first.
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Reach:
    """The code that depends on what changed. More can, through links that nobody can see."""

    symbols: int
    direct: tuple[str, ...]  # files
    files: int  # with those that depend on it through others
    tests: tuple[str, ...]
    is_cut: bool = False


@dataclass(frozen=True)
class Missing:
    """A file that usually changes together with a changed one, but did not."""

    path: str
    partner: str
    shared_commits: int
    ratio: float


@dataclass(frozen=True)
class Factor:
    name: str
    points: int
    text: str


@dataclass(frozen=True)
class ChangeRisk:
    score: int
    factors: tuple[Factor, ...]

    @property
    def level(self) -> Level:
        if self.score >= 60:
            return Level.HIGH
        return Level.MEDIUM if self.score >= 25 else Level.LOW


# --- Before and after


@contextmanager
def compare(
    root: Path,
    change: ChangeSet,
    *,
    config_path: Path | None = None,
    ignore_config: bool = False,
    meanwhile: Callable[[Config], object] = lambda config: None,
) -> Iterator[Comparison]:
    """Analyze both versions of the changed files, in a temporary folder outside the repository.

    Most of the time goes into starting the parser, so both sides and `meanwhile` run together.
    """

    place = below(root, config_path) if config_path else Path(CONFIG_NAME)
    if ignore_config:
        place = None
    with TemporaryDirectory(prefix="codestrata-") as name:
        folder = Path(name).resolve()
        policy = write_policy(root, change, folder)
        named = config_before(root, change, config_path, folder) if config_path else None
        try:
            config = load_config(policy, path=named, ignore_file=ignore_config)
        except ConfigError as error:
            # The temporary folder says nothing to a person.
            text = str(error).replace(f"{policy}{os.sep}", "from before the change, ")
            copy = str(folder / "config.toml")
            raise ConfigError(
                text.replace(copy, f"from before the change, {config_path}")
            ) from None
        sides = write_sides(root, change, folder, config.ingest.max_file_bytes)
        with ThreadPoolExecutor(max_workers=2) as pool:
            running = [pool.submit(_analyze, side, config) for side in (sides.before, sides.after)]
            meanwhile(config)
            (old_health, _), (new_health, rules) = (task.result() for task in running)
        with (
            open_index(sides.before, fresh=False) as before,
            open_index(sides.after, fresh=False) as after,
        ):
            yield Comparison(
                change,
                config,
                policy,
                frozenset({FILE_NAME, *([place.as_posix()] if place else [])}),
                Side(sides.before, before, old_health),
                Side(sides.after, after, new_health),
                tuple(sorted(sides.unread)),
                sum(result.missed > 0 for result in rules.results),
                rules.unread_manifests,
            )


def _analyze(root: Path, config: Config) -> tuple[dict[str, FileHealth], RuleReport]:
    # A connection to the index belongs to one thread.
    with open_index(root, fresh=True) as index:
        ingest_repository(root, index, config.ingest)
        health = assess_health(index, is_part=True)
        return health, evaluate_rules(root, index, config, is_part=True)


def _is_same_kind(path: str, other: str) -> bool:
    return detect_role(path) is detect_role(other) and detect_language(path) == detect_language(
        other
    )


def new_findings(comparison: Comparison) -> list[Finding]:
    """Findings of the rules that the change brings in.

    A finding is not new when the line is as old as the finding. Its identity can have changed,
    for example when the function around it got another name.
    """

    before = [item for item in comparison.before.index.findings() if "/" not in item.rule_id]
    known = {item.id for item in before}
    places = {(item.rule_id, item.path, item.line_start) for item in before}
    files = {file.path: file for file in comparison.change.diff.files}
    found = []
    for item in comparison.after.index.findings():
        if "/" in item.rule_id or item.id in known:
            continue
        file = files.get(item.path)
        if file and item.line_start:
            lines = range(item.line_start, (item.line_end or item.line_start) + 1)
            old = [file.old_line(line) for line in lines[:_MAX_LINES]]
            if None not in old and (item.rule_id, item.path, old[0]) in places:
                continue
        found.append(item)
    return found


def fixed_findings(comparison: Comparison, unread: Collection[str]) -> int:
    """How many findings of before are gone. In a file that nobody could read now, none is."""

    after = {item.id for item in comparison.after.index.findings()}
    return sum(
        item.id not in after
        for item in comparison.before.index.findings()
        if "/" not in item.rule_id and item.path not in unread
    )


def health_changes(comparison: Comparison) -> list[HealthChange]:
    """Files with another score than before, and new files with a problem. The worst come first."""

    result = []
    for file in comparison.change.diff.files:
        old = comparison.before.health.get(comparison.base_path(file))
        new = comparison.after.health.get(file.path)
        if new is None or new.score == (old.score if old else 10.0):
            continue
        lost = dict(old.reasons) if old else {}
        reasons = [(points - lost.get(smell, 0), smell) for smell, points in new.reasons]
        result.append(
            HealthChange(
                file.path,
                old.score if old else None,
                new.score,
                tuple(smell for gain, smell in sorted(reasons, key=_first_down) if gain > 0),
            )
        )
    return sorted(result, key=lambda item: ((item.after or 0) - (item.before or 10), item.path))


def _first_down(item: tuple[float, str]) -> tuple[float, str]:
    return -item[0], item[1]


# --- What depends on the change


def changed_symbols(comparison: Comparison) -> tuple[set[str], set[str]]:
    """The ids of what changed and of what is gone.

    An id is that of the innermost function or class around a changed line, or the path of the file
    for code outside them.
    """

    changed: set[str] = set()
    gone: set[str] = set()
    for file in comparison.change.diff.files:
        if detect_language(file.path) not in PARSED_LANGUAGES:
            continue
        old_path = comparison.base_path(file)
        now = _symbol_ids(comparison.after.index, file.path)
        if file.change is not Change.DELETED:
            changed |= _touched(comparison.after.index, file.path, file.added())
        before = _touched(comparison.before.index, old_path, file.removed())
        changed |= {name for name in before if name in now or name == file.path}
        gone |= _symbol_ids(comparison.before.index, old_path) - now
    return changed, gone


def _symbol_ids(index: Index, path: str) -> set[str]:
    rows = index.connection.execute(
        "SELECT id FROM symbols WHERE path = ? AND kind != 'export'", (path,)
    )
    return {str(row[0]) for row in rows}


def _touched(index: Index, path: str, lines: Iterable[tuple[int, str]]) -> set[str]:
    starts, symbols = index.sections(path)
    found = set()
    for number, text in lines:
        position = bisect_right(starts, number)
        symbol = symbols[position - 1] if position else None
        if text.strip() and (symbol or not _QUIET_LINE.match(text)):
            found.add(symbol or path)
    return found


_DEPENDENTS = "SELECT src_id, kind FROM edges WHERE dst_id = :id"
# Who imports a name from a file also runs the code of the file.
_IMPORTERS = (
    " UNION SELECT src_id, kind FROM edges WHERE kind = 'import' "
    "AND dst_id IN (SELECT id FROM symbols WHERE path = :id)"
)


def find_reach(index: Index, changed: Collection[str], paths: Collection[str]) -> Reach:
    """Files that depend on the changed symbols. `paths` are the changed files, which do not count.

    From one file to the next only calls and base classes count: to import a file does not mean to
    depend on all that it depends on.
    """

    start = set(changed)
    for identifier in changed:
        # Code that makes an object has a link to the class, but not to its constructor.
        path, _, name = identifier.partition("::")
        owner, _, last = name.partition("#")[0].rpartition(".")
        if owner and (last in CONSTRUCTORS or last == owner.rpartition(".")[2]):
            start.add(f"{path}::{owner}")
    direct: set[str] = set()
    reached = set(start)
    level = sorted(start)
    is_first = True
    while level and len(reached) < _MAX_REACHED:
        following = []
        for identifier in level:
            query = _DEPENDENTS
            if is_first and "::" not in identifier:
                query += _IMPORTERS
            for source, kind in index.connection.execute(query, {"id": identifier}):
                if source in reached or (kind == EdgeKind.IMPORT and not is_first):
                    continue
                reached.add(source)
                if is_first:
                    direct.add(source.partition("::")[0])
                following.append(source)
        level, is_first = following, False
    files = {name.partition("::")[0] for name in reached} - set(paths)
    tests = {path for path in files if detect_role(path) is Role.TEST}
    return Reach(
        len(changed),
        tuple(sorted(direct - set(paths) - tests)),
        len(files - tests),
        tuple(sorted(tests)),
        len(reached) >= _MAX_REACHED,
    )


def removed_names(comparison: Comparison, gone: Collection[str]) -> dict[str, set[str]]:
    """The names that each changed file no longer has in any way."""

    changed = {file.path: file for file in comparison.change.diff.files}
    names: dict[str, set[str]] = defaultdict(set)
    for identifier in gone:
        path, _, qualname = identifier.partition("::")
        names[path].add(qualname.partition("#")[0].rpartition(".")[2])
    result = {}
    for path, removed in sorted(names.items()):
        file = changed.get(path)
        if file is None or file.change is Change.DELETED:
            continue
        # As a variable or an import, the file can still have the name.
        text = comparison.after.text(path, comparison.config.ingest.max_file_bytes) or ""
        code = code_of(path, text)
        if left := {name for name in removed if not has_name(code, name)}:
            result[path] = left
    return result


def broken_uses(
    index: Index, removed_by_path: Mapping[str, set[str]], around: Surroundings
) -> Iterator[Finding]:
    """Code that still names what the change removed. The index must be that of after the change.

    Only a use that surely means the changed file counts: it imports the name from there, or it
    writes the module or class in front of it.
    """

    for path, removed in removed_by_path.items():
        classes = class_names(index, path)
        for user, name, qualifier, line, module in index.connection.execute(_USES, {"path": path}):
            owner = module or qualifier or ""
            if user in around.absent or not has_name(around.texts.get(user) or name, name):
                continue  # Only the file on the disk has this use.
            if name in removed and is_name_of(owner, path, classes):
                yield change_finding(
                    "broken-use",
                    Severity.HIGH,
                    user,
                    f"{_shown(name)} is used here, but this change removes it from {path}.",
                    subject=f"{path} {name} {line}",
                    line=line,
                )


def has_name(code: str, name: str) -> bool:
    return re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", code) is not None


def class_names(index: Index, path: str) -> set[str]:
    rows = index.connection.execute(
        "SELECT name FROM symbols WHERE path = ? AND kind IN ('class', 'interface')", (path,)
    )
    return {str(row[0]) for row in rows}


# Names used in files with a link to the changed file. For `m.name`, also what `m` is.
_USES = """
SELECT DISTINCT r.path, r.name, r.qualifier, r.line,
  (SELECT CASE WHEN i.name IN ('*', 'default') THEN i.qualifier ELSE i.name END FROM refs i
   WHERE i.path = r.path AND i.kind = 'import' AND i.alias = r.qualifier LIMIT 1)
FROM refs r WHERE r.qualifier IS NOT NULL AND r.path != :path AND r.path IN (
  SELECT DISTINCT CASE instr(e.src_id, '::') WHEN 0 THEN e.src_id
  ELSE substr(e.src_id, 1, instr(e.src_id, '::') - 1) END FROM edges e
  WHERE e.dst_id IN (SELECT id FROM symbols WHERE path = :path UNION ALL SELECT :path))
ORDER BY r.path, r.line, r.name
"""


def is_name_of(module: str, path: str, classes: Collection[str] = ()) -> bool:
    """Whether an import of `module`, or the name of a class, can mean this file.

    Many modules have a name such as `errors`, so the folder counts too when it is there.
    """

    parts = [part for part in re.split(r"[./\\]", module) if part]
    if len(parts) > 1 and f".{parts[-1]}" in _SCRIPT_SUFFIXES:
        parts.pop()
    if not parts or parts[-1] not in {*module_names(path), *classes}:
        return False
    place = PurePosixPath(path)
    # An alias such as `@/price` is no folder.
    is_alias = len(parts) > 1 and not parts[-2][0].isalnum() and parts[-2][0] != "_"
    return len(parts) == 1 or is_alias or parts[-2] in {*place.parts, place.stem}


def module_names(path: str) -> set[str]:
    """What stands at the end of an import of this file."""

    place = PurePosixPath(path)
    names = {place.stem, place.name}
    if place.stem in {"index", "__init__"}:
        names.add(place.parent.name)
    return names


# --- What the history says


def missing_partners(index: Index, files: Sequence[FileDiff]) -> list[Missing]:
    """Files that usually change with a changed one and are not in this change."""

    names = {name for file in files for name in (file.path, file.old_path) if name}
    best: dict[str, Missing] = {}
    for file in files:
        # A new test or a better text needs no change of the code.
        if file.change is Change.ADDED or detect_role(file.path) not in {Role.PROD, Role.CONFIG}:
            continue
        rows = index.connection.execute(
            "SELECT CASE WHEN path_a = :path THEN path_b ELSE path_a END, shared_commits, "
            "coupling_ratio FROM git_cochange "
            "WHERE :path IN (path_a, path_b) AND coupling_ratio >= :ratio",
            {"path": file.path, "ratio": USUALLY},
        )
        for partner, shared, ratio in rows.fetchall():
            is_there = index.connection.execute(
                "SELECT 1 FROM files WHERE path = ?", (partner,)
            ).fetchone()
            if partner in names or not is_there or detect_role(partner) in _NOT_REVIEWED:
                continue
            item = Missing(file.path, partner, shared, ratio)
            if partner not in best or best[partner].ratio < ratio:
                best[partner] = item
    return sorted(best.values(), key=lambda m: (-m.ratio, -m.shared_commits, m.partner))


def touched_hotspots(index: Index, files: Sequence[FileDiff]) -> list[tuple[int, str]]:
    """Changed files among the worst hotspots, with their place."""

    names = {name for file in files for name in (file.path, file.old_path) if name}
    ranked = file_hotspots(index, now=None).ranked[:HOTSPOTS]
    return [
        (place, item.path)
        for place, item in enumerate(ranked, start=1)
        if item.path in names and item.complexity >= _HOTSPOT_PATHS and item.changed_lines
    ]


# --- Findings and the score


def change_finding(
    rule: str,
    severity: Severity,
    path: str,
    message: str,
    *,
    subject: str | None = None,
    line: int | None = None,
    line_end: int | None = None,
    symbol: str | None = None,
    confidence: Confidence = Confidence.MEDIUM,
    category: Category = Category.SLOP,
    controls: tuple[str, ...] = (),
) -> Finding:
    return Finding(
        id=finding_id(f"{RULES}{rule}", OriginTool.CODESTRATA, path, subject),
        rule_id=f"{RULES}{rule}",
        evidence_class=EvidenceClass.HEURISTIC,
        category=category,
        severity=severity,
        confidence=confidence,
        path=path,
        line_start=line,
        line_end=line_end or line,
        symbol_id=symbol,
        message=message,
        control_tags=controls,
    )


def _shown(text: str) -> str:
    return CONTROL.sub("?", text)[:200]


def health_findings(changes: Iterable[HealthChange]) -> Iterator[Finding]:
    for item in changes:
        before, after = item.before, item.after
        # A new file is no step back unless it starts far from the top.
        if after is None or (before or 10.0) - after < (HEALTH_DROP if before else NEW_FILE_DROP):
            continue
        is_red = after < RED_BELOW and (before is None or before >= RED_BELOW)
        drop = round((before or 10.0) - after, 2)
        is_small = drop < 1 or (after >= HEALTHY and drop < 2)
        was = f"from {before} to {after}" if before else f"at {after} in a new file"
        reasons = ", ".join(item.reasons[:3])
        yield change_finding(
            "health-drop",
            Severity.MEDIUM if is_red or not is_small else Severity.LOW,
            item.path,
            f"Code Health goes {was}: {reasons}."
            if before
            else f"Code Health starts {was}: {reasons}.",
            category=Category.HEALTH,
            confidence=Confidence.HIGH,
        )


def partner_findings(missing: Iterable[Missing]) -> Iterator[Finding]:
    by_path: dict[str, list[Missing]] = defaultdict(list)
    for item in missing:
        by_path[item.path].append(item)
    for path, items in list(by_path.items())[:MAX_LISTED]:
        named = ", ".join(f"{i.partner} ({i.ratio:.0%} of the commits)" for i in items[:3])
        more = f" and {len(items) - 3} more files" if len(items) > 3 else ""
        yield change_finding(
            "missing-partner",
            Severity.LOW,
            path,
            f"This file usually changes together with {named}{more}, but not this time.",
            subject=" ".join(item.partner for item in items),
            category=Category.ARCH,
        )


# Points for each open finding by severity, and the most points that all together can give.
_FINDING_POINTS = {
    Severity.CRITICAL: 60,
    Severity.HIGH: 30,
    Severity.MEDIUM: 10,
    Severity.LOW: 3,
    Severity.INFO: 0,
}
_MAX_FINDINGS = 70
_MAX_STRUCTURE = 25  # Long and nested code has many names, but is one problem.
_MAX_SIZE = 15
_MAX_REACH = 15
_MAX_HOTSPOTS = 15
_MAX_GRAPH = 25  # So that a security finding still stands out.


def assess_risk(
    files: Sequence[FileDiff],
    findings: Iterable[Finding],
    reach: Reach | None,
    hotspots: Sequence[tuple[int, str]],
    graph_rules: Collection[str] = (),
) -> ChangeRisk:
    """The score, and where its points come from.

    The points are a judgement and stand in this file. Findings of the change count most, because
    size and place alone say only how much care a review needs. The findings of `graph_rules` are
    about links between files and have a limit of their own.
    """

    factors = []
    still_open = [finding for finding in findings if finding.status in OPEN_STATUSES]
    counted = [finding for finding in still_open if finding.rule_id not in graph_rules]
    linked = [finding for finding in still_open if finding.rule_id in graph_rules]
    counts = Counter(finding.severity for finding in counted)
    structure = Counter(f.severity for f in counted if f.category is Category.HEALTH)
    points = min(_MAX_STRUCTURE, _points(structure)) + _points(counts - structure)
    if points:
        text = ", ".join(
            f"{counts[severity]} {severity}" for severity in Severity if counts[severity]
        )
        factors.append(Factor("findings", min(points, _MAX_FINDINGS), f"New findings: {text}"))
    if points := min(_MAX_GRAPH, _points(Counter(finding.severity for finding in linked))):
        count = sum(finding.severity is not Severity.INFO for finding in linked)
        text = f"New cycles or links against the layers: {count}"
        factors.append(Factor("graph", points, text))
    lines = changed_lines(files)
    if size := min(_MAX_SIZE, lines // 50):
        factors.append(Factor("size", size, f"{lines} changed lines to review"))
    if reach and (points := min(_MAX_REACH, reach.files // 2)):
        text = f"{reach.files} other files depend on the changed code"
        factors.append(Factor("reach", points, text))
    if hotspots:
        points = min(_MAX_HOTSPOTS, sum(8 if place <= 3 else 5 for place, _ in hotspots))
        named = ", ".join(path for _, path in hotspots[:3])
        factors.append(Factor("hotspots", points, f"Changes where most changes happen: {named}"))
    factors.sort(key=lambda factor: (-factor.points, factor.name))
    return ChangeRisk(min(100, sum(factor.points for factor in factors)), tuple(factors))


def _points(counts: Mapping[Severity, int]) -> int:
    # Ten notes are worse than one, but no failure.
    return sum(_FINDING_POINTS[severity] * min(count, 5) for severity, count in counts.items())


def is_reviewed(path: str) -> bool:
    """Whether people read this file in a review. They do not read what a tool wrote."""

    return (
        detect_role(path) not in _NOT_REVIEWED
        and not _LOCK.search(path)
        and SKIPPED_DIRECTORIES.isdisjoint(path.split("/"))
    )


def changed_lines(files: Iterable[FileDiff]) -> int:
    """Lines that somebody has to review: not those of documentation or of generated files."""

    return sum(
        line[0] != " "
        for file in files
        if is_reviewed(file.path) and detect_role(file.path) is not Role.DOC
        for hunk in file.hunks
        for line in hunk.lines
    )
