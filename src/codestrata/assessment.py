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
from codestrata.analysis.health import Band, FileHealth, assess_health, average_health
from codestrata.analysis.hotspots import Hotspot, file_hotspots, function_hotspots
from codestrata.analysis.licenses import unlisted
from codestrata.analysis.prioritize import prioritize
from codestrata.analysis.supply_chain import Licenses
from codestrata.config import Config
from codestrata.contracts import (
    CONTROL,
    OPEN_STATUSES,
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
from codestrata.rules.engine import RuleReport, evaluate_rules
from codestrata.rules.exceptions import Entry, ExceptionReport, apply_exceptions

SCHEMA = "codestrata.assessment/v1"
_MAX_LISTED = 25
_MAX_TASKS = 50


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
    coverage = _coverage(index, ingested, config)
    document = {
        "schema": SCHEMA,
        # The same fields as the `engine` block of `codestrata.report-index/v1`.
        "engine": {
            "engine_version": __version__,
            "client": client,
            "summary": _summary(findings, health, index),
        },
        "repository": {
            "name": _clean(name),
            "commit": history.head,
            "history": history.coverage,
            "commits_12m": history.commits,
        },
        "coverage": coverage,
        "limits": [
            *_limits(coverage, history.coverage, exceptions, findings, imported),
            *_license_limits(rules.licenses, config.policy.disallowed_licenses),
        ],
        "health": _health(health, index),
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
        "next": [asdict(task) for task in tasks[:_MAX_TASKS]],
        "tasks": len(tasks),
        # Not when a tool ran, which differs between two equal results.
        "findings": [
            finding.model_dump(mode="json", exclude={"ingested_at"}) for finding in findings
        ],
    }
    # Only plain texts, numbers, lists and maps, as if it came from the file.
    plain = json.loads(json.dumps(document, allow_nan=False), object_hook=_masked_names)
    return Assessment(plain, rules.secrets)


def _masked_names(item: dict[str, Any]) -> dict[str, Any]:
    """A file or folder can have a credential as its name. All other texts are masked before."""

    for key in ("path", "id", "symbol_id"):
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
    findings: Iterable[Finding], health: Mapping[str, FileHealth], index: Index
) -> dict[str, Any]:
    findings = list(findings)
    severities = Counter(
        finding.severity for finding in findings if finding.status in OPEN_STATUSES
    )
    statuses = Counter(finding.status for finding in findings)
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
        "code_health": _average(health, _lines(index, Role.PROD)),
    }


def _lines(index: Index, role: Role) -> dict[str, int]:
    rows = index.connection.execute("SELECT path, nloc FROM files WHERE role = ?", (role,))
    return {str(path): int(nloc or 0) for path, nloc in rows}


def _average(health: Mapping[str, FileHealth], lines: Mapping[str, int]) -> float | None:
    return average_health({path: item.score for path, item in health.items()}, lines)


def _coverage(index: Index, ingested: IngestResult, config: Config) -> dict[str, Any]:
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
        "skipped": dict(sorted(skipped.items())),
        # What the configuration leaves out must never look like a clean result.
        "excluded_by_configuration": [_clean(pattern) for pattern in config.ingest.exclude],
    }


def _limits(
    coverage: Mapping[str, Any],
    history: Coverage,
    exceptions: ExceptionReport,
    findings: Iterable[Finding],
    imported: SarifResult | None,
) -> Iterator[str]:
    """What this result does not cover, in words. Every report shows it."""

    if patterns := coverage["excluded_by_configuration"]:
        named = ", ".join(patterns)
        yield f"The configuration excludes files, and nothing in them was checked: {named}"
    if skipped := sum(coverage["skipped"].values()):
        yield f"Paths that could not be read: {skipped}"
    status = coverage["by_parse_status"]
    if unparsed := status.get(ParseStatus.PARTIAL, 0) + status.get(ParseStatus.UNKNOWN, 0):
        yield f"Code files that could not be parsed completely: {unparsed}"
    roles = coverage["by_role"]
    if foreign := roles.get(Role.VENDOR, 0) + roles.get(Role.GENERATED, 0):
        yield f"Files of others and generated files, which no rule checks: {foreign}"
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


def _health(health: Mapping[str, FileHealth], index: Index) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for role in (Role.PROD, Role.TEST):
        lines = _lines(index, role)
        bands = Counter(health[path].band for path in lines if path in health)
        result[role] = {
            "average": _average(health, lines),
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
