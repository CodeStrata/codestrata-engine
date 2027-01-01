"""One assessment of a repository: all analyses in their order, and the document they give.

The document is plain data. The JSON, HTML and SARIF reports are made from it, so they can never
say different things. It has no time and no path of this computer in it, and is the same for the
same code. Only an exception that ends on a date changes it.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from codestrata import __version__
from codestrata.analysis.dead_code import Unused, find_dead_code
from codestrata.analysis.first_page import first_page, headline
from codestrata.analysis.health import (
    Band,
    CodeRead,
    FileHealth,
    assess_health,
    average_health,
    code_read,
)
from codestrata.analysis.hotspots import Hotspot, file_hotspots, function_hotspots
from codestrata.analysis.licenses import unlisted
from codestrata.analysis.prioritize import prioritize
from codestrata.analysis.supply_chain import Licenses
from codestrata.config import Config
from codestrata.contracts import (
    CONTROL,
    OPEN_STATUSES,
    Category,
    EvidenceClass,
    ExceptionStatus,
    Finding,
    FindingStatus,
    OriginTool,
    ParseStatus,
    Role,
    Severity,
    mask_secrets,
)
from codestrata.db import Index
from codestrata.ingest import IngestResult, ingest_repository
from codestrata.ingest.git_history import Coverage, ingest_history, modified_paths
from codestrata.ingest.sarif import NOT_PROBLEMS, SarifResult, ingest_sarif
from codestrata.ingest.traverse import PARSED_LANGUAGES, detect_language, set_aside
from codestrata.rules.engine import Outcome, RuleReport, evaluate_rules
from codestrata.rules.exceptions import Entry, ExceptionReport, apply_exceptions
from codestrata.rules.model import load_catalog

SCHEMA = "codestrata.assessment/v1"
_MAX_LISTED = 25
_MAX_TASKS = 50
_MAX_NAMED = 5
# With more files than this set aside and no production code, their folders are named.
_MANY = 10


@dataclass(frozen=True)
class Assessment:
    document: dict[str, Any]
    # Files and lines with a credential, for `SECRETS.local.md`.
    secrets: tuple[tuple[str, int], ...]


def assess(
    root: Path,
    index: Index,
    config: Config,
    *,
    now: int,
    name: str,
    sarif: Sequence[Path] = (),
    sarif_commit: str | None = None,
    client: str = "cli",
    own: Collection[str] = (),
    keep_imported: bool = False,
    packages: Sequence[Path] = (),
) -> Assessment:
    """Run everything on the repository at `root`. Nothing of it is executed.

    `own` has the paths of earlier reports in the repository, which are not read. Results that
    other tools gave to an earlier run, and licenses that it read from the installed `packages`,
    count only with `keep_imported`.
    """

    ingested = ingest_repository(root, index, config.ingest, own)
    history = ingest_history(root, index)
    imported = None
    if not keep_imported:
        others = [tool for tool in OriginTool if tool is not OriginTool.CODESTRATA]
        index.replace_findings([], evidence_class=EvidenceClass.SARIF, origin_tools=others)
    if sarif:
        modified: Collection[str] = (
            modified_paths(root, index, history.head) if history.head else ()
        )
        imported = ingest_sarif(
            root,
            index,
            sarif,
            head=history.head,
            modified=modified,
            now=now,
            commit=sarif_commit,
            max_bytes=config.ingest.max_file_bytes,
        )
    health = assess_health(index)
    unused = find_dead_code(root, index, config.ingest)
    rules = evaluate_rules(root, index, config, installed=packages, keep_licenses=keep_imported)
    exceptions = apply_exceptions(root, index, now)
    findings = sorted(index.findings(), key=_order)
    tasks = prioritize(index, findings)
    entries, facts = first_page(index, load_catalog(), findings, rules.asides)
    read = code_read(index)
    coverage = _coverage(index, ingested, config, read)
    facts["all_clear"] = _all_clear(
        facts,
        findings,
        rules,
        read,
        is_all_aside=not read.files and bool(coverage["set_aside"]),
    )
    document = {
        "schema": SCHEMA,
        # The same fields as the `engine` block of `codestrata.report-index/v1`.
        "engine": {
            "engine_version": __version__,
            "client": client,
            "summary": _summary(findings, health, index, read),
        },
        "repository": {
            "name": _clean(name),
            "commit": history.head,
            "history": history.coverage,
            "commits_12m": history.commits,
        },
        "coverage": coverage,
        "limits": [
            *_limits(coverage, history.coverage, exceptions, findings, imported, read.uncounted),
            *_name_limits(rules, coverage),
            *_license_limits(rules.licenses, config.policy.disallowed_licenses),
            "AI services that the code calls are not listed here. "
            "The CodeStrata NIST scan does that",
        ],
        "health": _health(health, index, read),
        "hotspots": {
            "files": _hotspots(file_hotspots(index, now=None).ranked),
            "functions": _hotspots(function_hotspots(index, now=None).ranked),
        },
        "dead_code": _dead_code(unused),
        "sarif": _sarif(imported),
        "rules": _rules(rules),
        "licenses": _licenses(rules.licenses),
        "ruleset_digest": rules.ruleset_digest,
        "exceptions": describe_exceptions(exceptions, now),
        "first_page": entries,
        "first_page_facts": facts,
        "headline": headline(entries, facts, read.percent, is_enough=read.is_enough),
        "next": [asdict(task) for task in tasks[:_MAX_TASKS]],
        "tasks": len(tasks),
        # Entries that stand for a folder with test, sample, copied or generated code (EN-38).
        "set_aside_findings": list(rules.asides),
        # Not when a tool ran, which differs between two equal results.
        "findings": [
            finding.model_dump(mode="json", exclude={"ingested_at"}) for finding in findings
        ],
    }
    # Only plain texts, numbers, lists and maps, as if it came from the file.
    plain = json.loads(json.dumps(document, allow_nan=False), object_hook=_masked_names)
    return Assessment(plain, rules.secrets)


def _all_clear(
    facts: Mapping[str, Any],
    findings: Iterable[Finding],
    rules: RuleReport,
    read: CodeRead,
    *,
    is_all_aside: bool,
) -> bool:
    """Whether a page may say that no urgent safety problem was found. Not when something is held
    back, when a tool found something severe, or when a check of the first page was incomplete."""

    severe = any(
        finding.severity in {Severity.CRITICAL, Severity.HIGH}
        and finding.status in {*OPEN_STATUSES, FindingStatus.STALE}
        and finding.origin_tool is not OriginTool.CODESTRATA
        for finding in findings
    )
    is_complete = all(
        result.outcome is Outcome.CHECKED
        for result in rules.results
        if result.rule.category in {Category.SECURITY, Category.AI_READINESS}
    )
    is_open = any(facts[name] for name in _OPEN)
    is_complete = is_complete and not rules.unread_asides
    return not (is_open or severe) and is_complete and read.is_enough and not is_all_aside


_OPEN = (
    "safety",
    "not_confirmed",
    "secrets_outside_production",
    "severe_outside_production",
)


def _masked_names(item: dict[str, Any]) -> dict[str, Any]:
    """A file or folder can have a credential as its name. All other texts are masked before."""

    for key in ("path", "id", "symbol", "symbol_id"):
        if isinstance(value := item.get(key), str):
            item[key] = mask_secrets(value)
    return item


def unusable(skipped: Mapping[str, int]) -> dict[str, int]:
    """The imported results that say something about this code, but could not be used."""

    return {reason: count for reason, count in skipped.items() if reason not in NOT_PROBLEMS}


def _order(finding: Finding) -> tuple[int, str, str, int, str]:
    severity = list(Severity).index(finding.severity)
    return severity, finding.rule_id, finding.path, finding.line_start or 0, finding.id


def _clean(text: str) -> str:
    return CONTROL.sub("?", mask_secrets(text))[:200]


def _summary(
    findings: Iterable[Finding], health: Mapping[str, FileHealth], index: Index, read: CodeRead
) -> dict[str, Any]:
    findings = list(findings)
    severities = Counter(
        finding.severity for finding in findings if finding.status in OPEN_STATUSES
    )
    statuses = Counter(finding.status for finding in findings)
    score = _average(health, _lines(index, Role.PROD)) if read.is_enough else None
    # Files with nothing but comments were read, and still give no score.
    is_empty = read.is_enough and score is None
    return {
        "report_type": "assessment",
        "findings": severities.total(),
        # How many of them another tool found. CodeStrata did not check those (EN-29).
        "findings_of_other_tools": sum(
            finding.status in OPEN_STATUSES and finding.evidence_class is EvidenceClass.SARIF
            for finding in findings
        ),
        "by_severity": {severity.value: severities[severity] for severity in Severity},
        "by_status": {status.value: statuses[status] for status in FindingStatus},
        # Without a score from half of the code, no number at all: people remember the number and
        # not the note (EN-35).
        "code_health": score,
        "prod_coverage_pct": read.percent,
        "health_status": "no_production_code" if is_empty else read.status,
    }


def _lines(index: Index, role: Role) -> dict[str, int]:
    rows = index.connection.execute("SELECT path, nloc FROM files WHERE role = ?", (role,))
    return {str(path): int(nloc or 0) for path, nloc in rows}


def _average(health: Mapping[str, FileHealth], lines: Mapping[str, int]) -> float | None:
    return average_health({path: item.score for path, item in health.items()}, lines)


def _coverage(
    index: Index, ingested: IngestResult, config: Config, read: CodeRead
) -> dict[str, Any]:
    counts: dict[str, dict[str, int]] = {
        column: dict(
            index.connection.execute(
                f"SELECT coalesce({column}, 'other'), count(*) FROM files GROUP BY 1 ORDER BY 1"
            ).fetchall()
        )
        for column in ("role", "language", "parse_status")
    }
    skipped = Counter(item.reason for item in ingested.skipped)
    return {
        "files": ingested.files,
        "by_role": counts["role"],
        "by_language": counts["language"],
        "by_parse_status": counts["parse_status"],
        "without_grammar": dict(
            index.connection.execute(
                "SELECT language, count(*) FROM files WHERE parse_status = 'unsupported' "
                "AND language IS NOT NULL AND role IN ('prod', 'test') GROUP BY 1 ORDER BY 1"
            ).fetchall()
        ),
        "production": {
            "files": read.files,
            "files_read": read.read_files,
            "lines": read.lines,
            "lines_read": read.read_lines,
            "lines_not_read": dict(read.unread),
            "files_not_counted": len(read.uncounted),
            "text": read.text,
        },
        "skipped": dict(sorted(skipped.items())),
        "set_aside": _set_aside(index),
        # What the configuration leaves out must never look like a clean result.
        "excluded_by_configuration": [_clean(pattern) for pattern in config.ingest.exclude],
    }


def _limits(
    coverage: Mapping[str, Any],
    history: Coverage,
    exceptions: ExceptionReport,
    findings: Iterable[Finding],
    imported: SarifResult | None,
    uncounted: Sequence[str],
) -> Iterator[str]:
    """What this result does not cover, in words. Every report shows it."""

    if patterns := coverage["excluded_by_configuration"]:
        named = ", ".join(patterns)
        yield f"The configuration excludes files, and nothing in them was checked: {named}"
    if skipped := sum(coverage["skipped"].values()):
        yield f"Paths that could not be read: {skipped}"
    if text := coverage["production"]["text"]:
        yield text
    if names := uncounted[:_MAX_NAMED]:
        more = len(uncounted) - len(names)
        yield (
            "Production files that are too large or not text, so that nobody counted their lines: "
            f"{', '.join(map(_clean, names))}" + (f" and {more} more" if more else "")
        )
    status = coverage["by_parse_status"]
    if unparsed := status.get(ParseStatus.PARTIAL, 0) + status.get(ParseStatus.UNKNOWN, 0):
        yield f"Code files that could not be parsed completely: {unparsed}"
    roles = coverage["by_role"]
    if foreign := roles.get(Role.VENDOR, 0) + roles.get(Role.GENERATED, 0):
        yield f"Files of others and generated files, which only security rules check: {foreign}"
    if languages := coverage["without_grammar"]:
        named = ", ".join(f"{name} ({count})" for name, count in languages.items())
        yield f"Languages without rules for code and without a health score: {named}"
    if history is Coverage.MISSING:
        yield "There is no Git history, so hotspots are unknown"
    elif history is not Coverage.COMPLETE:
        yield "The Git history is incomplete, so hotspots are too low"
    if supplied := sum(finding.evidence_class is EvidenceClass.SARIF for finding in findings):
        yield (
            f"Results from SARIF files that were given to this run: {supplied}. CodeStrata did not "
            "check them"
        )
    if stale := sum(finding.status is FindingStatus.STALE for finding in findings):
        yield (
            f"Stale results of other tools: {stale}. They are about other code than this, so they "
            "prove nothing. Run the tools again"
        )
    if left_out := unusable(imported.skipped) if imported else {}:
        named = ", ".join(f"{reason} ({count})" for reason, count in left_out.items())
        yield f"Results of other tools that could not be used: {named}"
    if exceptions.expired:
        count = len(exceptions.expired)
        yield f"Exceptions that expired, so that their findings count again: {count}"
    yield from (f"Exception without effect: {problem}" for problem in exceptions.problems)


def _name_limits(rules: RuleReport, coverage: Mapping[str, Any]) -> Iterator[str]:
    """What the names of files and folders decide."""

    if rules.skipped_settings:
        yield (
            "Files whose settings no rule read, because of their name (lock files, schemas and "
            f"translation tables): {rules.skipped_settings}"
        )
    if rules.unread_asides:
        yield (
            "Files with tests, samples, copied or generated code that could not be read "
            f"completely: {rules.unread_asides}"
        )
    aside = coverage["set_aside"]
    if not coverage["production"]["files"] and sum(item["files"] for item in aside) > _MANY:
        yield _aside_text(aside)


def _aside_text(aside: Sequence[Mapping[str, Any]]) -> str:
    total = sum(item["files"] for item in aside)
    named = ", ".join(f"{item['folder']} ({item['reason']}, {item['files']})" for item in aside[:3])
    return (
        f"{total} code files count as something other than production code because of their name: "
        f"{named}. If that is wrong, rename the folder"
    )


def _set_aside(index: Index) -> list[dict[str, Any]]:
    """The folders whose code in a supported language is no production code, the largest first."""

    rows = index.connection.execute(
        "SELECT path, role FROM files WHERE role != 'prod' AND language IS NOT NULL ORDER BY path"
    )
    counts: Counter[tuple[str, str]] = Counter()
    for path, role in rows:
        if detect_language(path) in PARSED_LANGUAGES and (aside := set_aside(path, Role(role))):
            counts[aside.folder or "./", aside.reason] += 1
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [
        {"folder": _clean(folder), "reason": reason, "files": count}
        for (folder, reason), count in ordered[:_MAX_LISTED]
    ]


def _health(health: Mapping[str, FileHealth], index: Index, read: CodeRead) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for role in (Role.PROD, Role.TEST):
        lines = _lines(index, role)
        bands = Counter(health[path].band for path in lines if path in health)
        result[role] = {
            "average": _average(health, lines) if role is Role.TEST or read.is_enough else None,
            "files": {band.value: bands[band] for band in Band},
        }
    production = [health[path] for path in _lines(index, Role.PROD) if path in health]
    worst = sorted(production, key=lambda item: (item.score, item.path))[:_MAX_LISTED]
    result["worst"] = [
        {"path": item.path, "score": item.score, "reasons": dict(item.reasons)}
        for item in worst
        if item.reasons
    ]
    return result


def _hotspots(ranked: Sequence[Hotspot]) -> list[dict[str, Any]]:
    # Without the owner: a report travels, and a name in it reads like blame.
    return [
        {
            "id": item.id,
            "path": item.path,
            "complexity": item.complexity,
            "changed_lines": item.changed_lines,
            "health": item.health,
        }
        for item in ranked[:_MAX_LISTED]
        if item.value
    ]


def _dead_code(unused: Sequence[Unused]) -> dict[str, Any]:
    return {
        "candidates": len(unused),
        "safe_to_delete": sum(item.is_safe_to_delete for item in unused),
        "doubts": {
            doubt.name.lower(): count
            for doubt, count in sorted(Counter(d for item in unused for d in item.doubts).items())
        },
    }


def _sarif(imported: SarifResult | None) -> dict[str, Any] | None:
    if imported is None:
        return None
    return asdict(imported) | {"skipped": dict(sorted(imported.skipped.items()))}


def _license_limits(licenses: Licenses, disallowed: Sequence[str]) -> Iterator[str]:
    if unknown := licenses.packages - licenses.known:
        yield f"Packages without a known license: {unknown} of {licenses.packages}"
    if names := unlisted(disallowed):
        named = ", ".join(map(_clean, names))
        yield (
            "Disallowed licenses that fit no name on the SPDX list, so they may do nothing: "
            f"{named}"
        )


def _licenses(licenses: Licenses) -> dict[str, Any]:
    def first(names: Mapping[str, int]) -> list[dict[str, Any]]:
        ordered = sorted(names.items(), key=lambda item: (-item[1], item[0]))
        return [{"name": _clean(name), "packages": count} for name, count in ordered[:_MAX_LISTED]]

    return {
        "spdx_list": licenses.spdx_list,
        "packages": licenses.packages,
        "known": licenses.known,
        "not_on_list": first(licenses.not_on_list),
        "deprecated": first(licenses.deprecated),
    }


def _rules(report: RuleReport) -> list[dict[str, Any]]:
    return [
        {
            "id": result.rule.id,
            "title": result.rule.title,
            "category": result.rule.category,
            "severity": result.rule.severity,
            "help": result.rule.help,
            "surface": result.rule.surface,
            "label": result.rule.label,
            "controls": list(result.rule.controls),
            "outcome": result.outcome,
            "reason": result.reason,
            "looked_at": result.looked_at,
            "languages": list(result.rule.languages),
            "findings": result.findings,
        }
        for result in report.results
    ]


def describe_exceptions(report: ExceptionReport, now: int) -> dict[str, Any]:
    def entry(item: Entry) -> dict[str, Any]:
        record = item.record.model_dump(mode="json") | {"rule_id": item.rule_id, "path": item.path}
        is_over = (
            item.record.status is ExceptionStatus.APPROVED and (item.record.expires_at or 0) <= now
        )
        return record | {"status": ExceptionStatus.EXPIRED.value} if is_over else record

    return {
        "entries": [entry(item) for item in report.entries],
        "problems": list(report.problems),
        "expired": list(report.expired),
        "unused": list(report.unused),
        "applied": dict(report.applied),
    }
