"""The whole check of a change, and the document it gives.

As with an assessment, all formats are made from this one document. It has every check in it with
what came out, so a check that could not run is never mistaken for one that found nothing.
"""

from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import Any

from codestrata import __version__
from codestrata.assessment import describe_exceptions, unusable
from codestrata.config import Config
from codestrata.contracts import (
    CONTROL,
    OPEN_STATUSES,
    EvidenceClass,
    Finding,
    FindingStatus,
    OriginTool,
    ParseStatus,
    Severity,
    finding_id,
    mask_secrets,
)
from codestrata.db import INDEX_DIRECTORY, Index
from codestrata.diff.change_risk import (
    RULES,
    ChangeRisk,
    Comparison,
    Missing,
    Reach,
    assess_risk,
    broken_uses,
    changed_symbols,
    class_names,
    compare,
    find_reach,
    fixed_findings,
    health_changes,
    health_findings,
    is_reviewed,
    missing_partners,
    module_names,
    new_findings,
    partner_findings,
    removed_names,
    touched_hotspots,
)
from codestrata.diff.changes import ChangeSet
from codestrata.diff.graph import (
    CROSSING,
    CYCLE,
    GRAPH_RULES,
    GRAPH_TITLES,
    compare_graphs,
    describe_graph,
    graph_findings,
)
from codestrata.diff.parser import Change
from codestrata.diff.slop_checks import KINDS, find_slop
from codestrata.diff.surroundings import Surroundings, read_surroundings
from codestrata.ingest import ingest_repository
from codestrata.ingest.anchors import Anchors
from codestrata.ingest.git_history import Coverage, ingest_history
from codestrata.ingest.sarif import SarifResult, ingest_sarif
from codestrata.ingest.traverse import PARSED_LANGUAGES, detect_language, read_file
from codestrata.rules.exceptions import apply_exceptions
from codestrata.rules.model import load_catalog

SCHEMA = "codestrata.change/v1"
_ONLY_A_DIFF = "a diff file does not have the whole files"
_NOT_READ = "not every changed file could be read"
_ONLY_HERE = "these files are edited on the disk, but not in this change"
# A key can be in every file. Only these usually have other bytes than text.
_MEDIA = re.compile(
    r"(?i)\.(?:avif|bmp|docx?|eot|gif|gz|ico|jpe?g|mov|mp[34]|ogg|otf|pdf|png|pptx?|tiff?|ttf|wav"
    r"|web[mp]|woff2?|xlsx?|zip)$"
)


CHANGE_TITLES = {
    "health-drop": "Code Health",
    "broken-use": "Uses of removed code",
    "missing-partner": "Files that usually change together",
    **GRAPH_TITLES,
}


class Outcome(StrEnum):
    CLEAN = "clean"
    FOUND = "found"
    PARTIAL = "partial"  # nothing found, but not everything could be read
    NOT_CHECKED = "not_checked"


@dataclass(frozen=True)
class Check:
    """Something that was looked for. `name` is a rule of this package, or a group of others."""

    name: str
    title: str
    outcome: Outcome
    reason: str = ""
    # Whether something that this check should find can be there all the same.
    is_gap: bool = False


_IMPORT_NOT_CHECKED = Check(
    "imported", "Results of other tools", Outcome.NOT_CHECKED, _ONLY_A_DIFF, True
)


def check_change(
    root: Path,
    index: Index,
    change: ChangeSet,
    *,
    now: int,
    own: Collection[str] = (),
    context: str | None = None,
    sarif: Sequence[Path] = (),
    sarif_commit: str | None = None,
    config_path: Path | None = None,
    ignore_config: bool = False,
) -> dict[str, Any]:
    """Check a change against the repository at `root`, whose index is brought up to date.

    `context` is the description of the change. Without it, that of the commits counts. `sarif` has
    results of other tools, of which those about changed lines count. `config_path` replaces the
    configuration of the repository. If it is a file of the repository, that of before counts.
    """

    def refresh(config: Config) -> None:
        # Also here the configuration of before the change counts. With that of now, a change
        # could leave out the file that still uses what it removes.
        ingest_repository(root, index, config.ingest, own)
        if not index.get_meta("history_read"):
            ingest_history(root, index)

    with compare(
        root, change, config_path=config_path, ignore_config=ignore_config, meanwhile=refresh
    ) as comparison:
        if context is None and change.messages:
            context = "\n\n".join(change.messages)
        imported = None
        if sarif and change.has_versions:
            imported = ingest_sarif(
                comparison.after.root,
                comparison.after.index,
                sarif,
                head=change.target,
                modified=(),
                now=now,
                commit=sarif_commit,
                max_bytes=comparison.config.ingest.max_file_bytes,
                scanned=[root],
                others=_other_files(index, change),
            )
        return _document(root, index, comparison, context, bool(sarif), imported, now)


def _other_files(index: Index, change: ChangeSet) -> set[str]:
    """Files that did not change, so that results about them do not count here."""

    rows = index.connection.execute("SELECT path FROM files")
    return {str(row[0]) for row in rows} - {file.path for file in change.diff.files}


# What these are about is a package, a module, a name or two files, and stays the same.
_WITH_SUBJECT = frozenset(
    {"broken-use", "missing-partner", "needless-dependency", "phantom-import", *GRAPH_TITLES}
)


def _identified(findings: Iterable[Finding], comparison: Comparison) -> list[Finding]:
    """The findings with their final identity, so that an exception covers one and not the next.

    A finding on a line gets the identity of the line. One about a whole file depends on how the
    file changed. The others already say what they are about.
    """

    after = comparison.after
    anchors = Anchors(after.root, after.index, comparison.config.ingest.max_file_bytes)
    hunks = {file.path: file.hunks for file in comparison.change.diff.files}

    @cache
    def changes_of(path: str) -> str:
        # One file can have very many findings.
        lines = json.dumps([hunk.lines for hunk in hunks.get(path, ())])
        return hashlib.sha256(lines.encode()).hexdigest()

    seen: Counter[str] = Counter()
    result = []
    for item in findings:
        identifier = item.id
        if item.rule_id.removeprefix(RULES) not in _WITH_SUBJECT:
            line, end = item.line_start, item.line_end
            subject = None
            if line:
                subject = anchors.subject(
                    item.path, line, is_secret=False, detail=item.message, end=end
                )
            if subject is None:
                subject = json.dumps([changes_of(item.path), item.message])
            identifier = finding_id(item.rule_id, item.origin_tool, item.path, subject)
        count = seen[identifier]
        seen[identifier] += 1
        if count:
            identifier = f"{identifier[:56]}{count:08x}"
        result.append(item.model_copy(update={"id": identifier}))
    return result


def _document(
    root: Path,
    index: Index,
    comparison: Comparison,
    context: str | None,
    has_sarif: bool,
    imported: SarifResult | None,
    now: int,
) -> dict[str, Any]:
    change = comparison.change
    files = change.diff.files
    is_current = change.has_versions and _is_current(root, index, comparison)
    changed, gone = changed_symbols(comparison)
    health = health_changes(comparison)
    missing = missing_partners(index, files)
    hotspots = touched_hotspots(index, files)
    reach = None
    if change.has_versions:
        reach = find_reach(index, changed | gone, [file.path for file in files])
    around = Surroundings()
    if is_current:
        limit = comparison.config.ingest.max_file_bytes
        around = read_surroundings(root, index, change, limit)
    removed = removed_names(comparison, gone) if is_current else {}
    slop, unfinished = find_slop(root, index if is_current else None, comparison, context, around)
    graph = compare_graphs(root, index, comparison, around, is_current=is_current)
    of_change = [
        *health_findings(health),
        *partner_findings(missing),
        *broken_uses(index, removed, around),
        *graph_findings(graph),
        *slop,
    ]
    after = comparison.after.index
    after.replace_findings(
        _identified(of_change, comparison),
        evidence_class=EvidenceClass.HEURISTIC,
        origin_tools={OriginTool.CODESTRATA},
        rules=RULES,
    )
    exceptions = apply_exceptions(comparison.policy, after, now)
    new = {finding.id for finding in new_findings(comparison)}
    findings = [
        finding
        for finding in after.findings()
        # A disabled test is a finding of `test-weakened`.
        if _is_of_change(finding)
        or (
            finding.id in new
            and finding.rule_id != "testing.disabled"
            and finding.evidence_class is not EvidenceClass.SARIF
        )
    ]
    tools = [_IMPORT_NOT_CHECKED] if has_sarif else []
    if imported:
        of_tools, tools = _imported(comparison, imported)
        findings += of_tools
    findings.sort(key=_order)
    risk = assess_risk(files, findings, reach, hotspots, GRAPH_RULES)
    missed = _missed(comparison)
    partial = _partial(index, comparison, removed, around, unfinished)
    graph_problems = _graph_problems(change, graph.problems, missed)
    if graph.problems:
        partial |= dict.fromkeys((CYCLE, CROSSING), "; ".join(graph.problems))
    checks = [*_checks(comparison, findings, index, is_current, context, missed, partial), *tools]
    document = {
        "schema": SCHEMA,
        "engine_version": __version__,
        "change": {
            "name": _clean(change.name),
            "base": change.base,
            "target": change.target,
            "files": len(files),
            "added": sum(1 for file in files for _ in file.added()),
            "removed": sum(1 for file in files for _ in file.removed()),
        },
        "risk": _risk(risk),
        "checks": [asdict(check) for check in checks],
        "rules": _rules(findings),
        "findings": [
            finding.model_dump(mode="json", exclude={"ingested_at"}) for finding in findings
        ],
        "exceptions": describe_exceptions(exceptions, now),
        "sarif": asdict(imported) if imported else None,
        "fixed": fixed_findings(comparison, {name for names in missed for name in names}),
        "health": [asdict(item) for item in health],
        "reach": _reach(reach),
        "partners": [_partner(item) for item in missing],
        "graph_diff": describe_graph(graph, graph_problems, files),
        "hotspots": [{"path": path, "place": place} for place, path in hotspots],
        "history": (index.get_meta("history_read") or "").partition(" ")[0] or None,
        "history_is_complete": _has_history(index),
        "limits": [
            *_limits(comparison, is_current, missed),
            *_limits_of_history(index),
            *(
                [f"New imports with a target that no check knows: {_named(graph.unknown)}"]
                if graph.unknown
                else []
            ),
            *(f"Exception without effect: {problem}" for problem in exceptions.problems),
        ],
    }
    return dict(json.loads(json.dumps(document, allow_nan=False), object_hook=_masked))


def _graph_problems(
    change: ChangeSet, problems: Sequence[str], missed: tuple[list[str], list[str]]
) -> list[str]:
    """Why a new link between files can be missing in the result."""

    if not change.has_versions:
        return [_ONLY_A_DIFF]
    is_read = not (_refused(change) or any(missed) or any(_without_lines(change)))
    return [*([] if is_read else [_NOT_READ]), *problems]


def _is_of_change(finding: Finding) -> bool:
    # Another tool can use the same names for its rules.
    return finding.rule_id.startswith(RULES) and finding.origin_tool is OriginTool.CODESTRATA


def _partial(
    index: Index,
    comparison: Comparison,
    removed: Mapping[str, set[str]],
    around: Surroundings,
    unfinished: Sequence[str],
) -> dict[str, str]:
    """Why a single check did not see everything, by its name."""

    result: dict[str, str] = {}
    if unfinished:
        reason = f"these files took too long: {_named(unfinished)}"
        result |= dict.fromkeys(("test-weakened", "swallowed-error", "debug-leftover"), reason)
    if manifests := comparison.unread_manifests:
        result["needless-dependency"] = f"not read completely: {_named(manifests)}"
    users = {
        user
        for path, names in removed.items()
        for user in around.naming(names, module_names(path) | class_names(index, path))
    }
    if users:
        result["broken-use"] = f"{_ONLY_HERE}: {_named(sorted(users))}"
    lost = {
        name
        for file in comparison.change.diff.files
        if (name := file.path if file.change is Change.DELETED else file.old_path)
        and detect_language(name) in PARSED_LANGUAGES
    }
    modules = {name for path in lost for name in module_names(path)}
    if importers := around.importing(modules):
        result["phantom-import"] = f"{_ONLY_HERE}: {_named(sorted(importers))}"
    return result


def _imported(comparison: Comparison, imported: SarifResult) -> tuple[list[Finding], list[Check]]:
    """Results of other tools about changed lines, and whether they prove anything."""

    added = {
        file.path: sorted(number for number, _ in file.added())
        for file in comparison.change.diff.files
    }
    binary = {file.path for file in comparison.change.diff.files if file.is_binary}
    found = []
    stale = 0
    for item in comparison.after.index.findings():
        if item.evidence_class is not EvidenceClass.SARIF or item.path not in added:
            continue
        if item.status is FindingStatus.STALE:
            stale += 1
            continue
        first, lines = item.line_start, added[item.path]
        # A result without a line is about the whole file, and a binary file has no lines.
        if not first or item.path in binary:
            found.append(item)
        elif bisect_right(lines, item.line_end or first) > bisect_left(lines, first):
            found.append(item)
    lost = unusable(imported.skipped)
    reason = ""
    if stale:
        reason = f"{stale} results about changed files are from another version of them"
    elif lost:
        reason = "some results could not be used: " + ", ".join(sorted(lost))
    if any(item.status in OPEN_STATUSES for item in found):
        outcome = Outcome.FOUND
    else:
        outcome = Outcome.PARTIAL if reason else Outcome.CLEAN
    return found, [Check("imported", "Results of other tools", outcome, reason, bool(reason))]


def _rules(findings: Iterable[Finding]) -> list[dict[str, Any]]:
    """What is known about the rules that found something."""

    catalog = load_catalog()
    titles = CHANGE_TITLES | {name: kind.title for name, kind in KINDS.items()}
    result = []
    for name, item in sorted({finding.rule_id: finding for finding in findings}.items()):
        rule = catalog.rule(name)
        title = rule.title if rule else titles.get(name.removeprefix(RULES))
        if title is None:
            continue  # of another tool
        result.append(
            {
                "id": name,
                "title": title,
                "category": item.category,
                "severity": rule.severity if rule else item.severity,
                "help": rule.help if rule else "",
                "controls": list(item.control_tags),
                "outcome": "checked",
                "reason": "",
            }
        )
    return result


def _is_current(root: Path, index: Index, comparison: Comparison) -> bool:
    """Whether the changed files on the disk are those of after the change."""

    after = comparison.after
    limit = comparison.config.ingest.max_file_bytes

    def digest(source: Index, path: str) -> object:
        row = source.connection.execute("SELECT sha256 FROM files WHERE path = ?", (path,))
        return row.fetchone()

    def is_same(path: str) -> bool:
        if digest(index, path) == digest(after.index, path):
            return True
        # Git can write a file with other line ends than it stores.
        here, there = (read_file(folder / path, limit) for folder in (root, after.root))
        if here is None or there is None:
            return False
        return here.replace(b"\r\n", b"\n") == there.replace(b"\r\n", b"\n")

    return all(
        is_same(path)
        for file in comparison.change.diff.files
        for path in {file.path, file.old_path or file.path}
    )


def _checks(
    comparison: Comparison,
    findings: Sequence[Finding],
    index: Index,
    is_current: bool,
    context: str | None,
    missed: tuple[list[str], list[str]],
    partial: Mapping[str, str],
) -> Iterator[Check]:
    counts = Counter(
        finding.rule_id if _is_of_change(finding) else "rules"
        for finding in findings
        if finding.status in OPEN_STATUSES and finding.evidence_class is not EvidenceClass.SARIF
    )
    whole = "" if comparison.change.has_versions else _ONLY_A_DIFF
    # Without its lines, no check can say anything about a file.
    no_lines = _refused(comparison.change) > 0 or any(_without_lines(comparison.change))
    gaps = no_lines or any(missed)
    partial_rules = comparison.partial_rules
    links = whole or ("" if is_current else "the files on the disk are not those of this change")
    history = "" if index.get_meta("history_read") else "there is no Git history"
    needs = {
        "": "",
        "files": whole,
        "links": links,
        "context": "" if context is not None else "there is no description yet",
    }
    for name, title, reason in (
        ("rules", "Security and AI setup", whole),
        ("health-drop", CHANGE_TITLES["health-drop"], whole),
        ("broken-use", CHANGE_TITLES["broken-use"], links),
        ("missing-partner", CHANGE_TITLES["missing-partner"], history),
        *((name, title, whole) for name, title in GRAPH_TITLES.items()),
        *((name, kind.title, needs[kind.needs]) for name, kind in KINDS.items()),
    ):
        # Without a history or a description, there is nothing that could be there.
        needs_files = name not in {"missing-partner", "no-context"}
        outcome = Outcome.NOT_CHECKED if reason else Outcome.CLEAN
        needs_whole = name not in KINDS or bool(KINDS[name].needs)
        if not reason and needs_files and (gaps if needs_whole else no_lines):
            outcome, reason = Outcome.PARTIAL, _NOT_READ
        elif not reason and name == "rules" and partial_rules:
            outcome = Outcome.PARTIAL
            reason = f"{partial_rules} rules could not read all that they are about"
        elif not reason and name == "missing-partner" and not _has_history(index):
            outcome, reason = Outcome.PARTIAL, "the Git history is incomplete"
        elif not reason and name in partial:
            outcome, reason = Outcome.PARTIAL, partial[name]
        if (
            outcome is not Outcome.NOT_CHECKED
            and counts[name if name == "rules" else f"{RULES}{name}"]
        ):
            outcome = Outcome.FOUND
        yield Check(name, title, outcome, reason, bool(reason) and needs_files)


def _refused(change: ChangeSet) -> int:
    return max(change.refused, change.diff.refused)


def _without_lines(change: ChangeSet) -> Iterator[str]:
    """Changed code with other bytes than text, of which Git shows no lines."""

    for file in change.diff.files:
        if file.is_binary and detect_language(file.path) and file.change is not Change.DELETED:
            yield file.path


def _missed(comparison: Comparison) -> tuple[list[str], list[str]]:
    """Changed files that are not in the index, and those that were not parsed completely."""

    rows = comparison.after.index.connection.execute(
        "SELECT path, language, parse_status FROM files"
    )
    known = {str(path): (language, status) for path, language, status in rows}
    absent = {
        version.path
        for version in comparison.change.versions
        if version.new_blob
        and version.path not in known
        and is_reviewed(version.path)
        # The policy has its own folder, and links have no content.
        and not version.path.startswith(f"{INDEX_DIRECTORY}/")
    }
    absent |= set(_without_lines(comparison.change))
    absent |= {path for path in _not_text(comparison) if not _MEDIA.search(path)}
    unparsed = [
        path
        for path, (language, status) in sorted(known.items())
        if language and status in {ParseStatus.PARTIAL, ParseStatus.UNKNOWN}
    ]
    return sorted(absent | set(comparison.unread)), unparsed


def _not_text(comparison: Comparison) -> Iterator[str]:
    """Changed files with other bytes than text, which no rule reads."""

    limit = comparison.config.ingest.max_file_bytes
    for file in comparison.change.diff.files:
        if file.change is not Change.DELETED and is_reviewed(file.path):
            text = comparison.after.text(file.path, limit)
            if text and "\0" in text:
                yield file.path


def _limits(
    comparison: Comparison,
    is_current: bool,
    missed: tuple[list[str], list[str]],
) -> Iterator[str]:
    """What this result does not cover, in words."""

    change = comparison.change
    if not change.has_versions:
        yield f"No health, no rules and no links were checked, because {_ONLY_A_DIFF}"
    elif not is_current:
        yield (
            "The files on the disk are not those of this change, so what depends on it is an "
            "estimate"
        )
    absent, unparsed = missed
    if absent:
        yield f"Changed files that were not read: {_named(absent)}"
    if refused := _refused(change):
        yield f"Changed files with a name that CodeStrata does not accept: {refused}"
    names = [file.path for file in change.diff.files if file.change is not Change.DELETED]
    if media := [path for path in _not_text(comparison) if _MEDIA.search(path)]:
        yield f"Pictures and other files without text, which no rule checks: {_named(media)}"
    if change.links:
        yield f"Links and submodules, which are not followed: {_named(change.links)}"
    if foreign := [name for name in names if not is_reviewed(name)]:
        yield f"Files of others and generated files, which no rule checks: {_named(foreign)}"
    languages = {language for name in names if (language := detect_language(name))}
    if others := sorted(languages - PARSED_LANGUAGES):
        yield f"Languages without rules for code: {', '.join(others)}"
    if patterns := comparison.config.ingest.exclude:
        yield f"The configuration excludes files: {', '.join(map(_clean, patterns))}"
    if unparsed:
        yield f"Changed code that could not be parsed completely: {_named(unparsed)}"
    if edited := sorted(set(names).intersection(comparison.policy_names)):
        yield (
            f"This change edits {' and '.join(map(_clean, edited))}. The check used the "
            "version of before, so the edit counts only after a person has merged it"
        )


def _has_history(index: Index) -> bool:
    # `history` ends with an edit on the disk, but this stays until it is read again.
    return (index.get_meta("history_read") or "").split(" ")[1:2] == [Coverage.COMPLETE]


def _limits_of_history(index: Index) -> Iterator[str]:
    if index.get_meta("history_read") and not _has_history(index):
        yield (
            "The Git history is incomplete, as in a shallow clone. Hotspots and files that usually "
            "change together can be missing"
        )


def _named(paths: Sequence[str]) -> str:
    more = f" and {len(paths) - 10} more" if len(paths) > 10 else ""
    return ", ".join(map(_clean, paths[:10])) + more


def _order(finding: Finding) -> tuple[int, str, int, str, str]:
    severity = list(Severity).index(finding.severity)
    return severity, finding.path, finding.line_start or 0, finding.rule_id, finding.id


def _risk(risk: ChangeRisk) -> dict[str, Any]:
    return asdict(risk) | {"level": risk.level}


def _reach(reach: Reach | None) -> dict[str, Any] | None:
    if reach is None:
        return None
    return {
        "symbols": reach.symbols,
        "direct": list(reach.direct),
        "files": reach.files,
        "tests": list(reach.tests),
        "is_cut": reach.is_cut,
    }


def _partner(item: Missing) -> dict[str, Any]:
    return asdict(item)


def _clean(text: str) -> str:
    return CONTROL.sub("?", mask_secrets(text))[:200]


def _masked(item: dict[str, Any]) -> dict[str, Any]:
    """A file can have a credential as its name. All other texts are masked before."""

    def masked(value: Any) -> Any:
        if isinstance(value, list):
            return [masked(part) for part in value]
        return mask_secrets(value) if isinstance(value, str) else value

    return {key: masked(value) for key, value in item.items()}
