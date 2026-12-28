"""The findings as SARIF 2.1.0, for GitHub Code Scanning and other tools.

An excepted finding carries its approval as a suppression. A proposal is only a property, because
some tools hide everything with a suppression. A stale finding is a question for a person
(`review`) and never a result.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from codestrata.contracts import Category, FindingStatus, Severity
from codestrata.rules.engine import Outcome

_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
_LEVELS = {
    Severity.CRITICAL: "error",
    Severity.HIGH: "error",
    Severity.MEDIUM: "warning",
    Severity.LOW: "note",
    Severity.INFO: "note",
}
# The scale of GitHub: critical from 9.0, high from 7.0, medium from 4.0.
_SCORES = {
    Severity.CRITICAL: "9.5",
    Severity.HIGH: "8.0",
    Severity.MEDIUM: "5.5",
    Severity.LOW: "3.0",
    Severity.INFO: "0.0",
}
_PRECISION = {"high": "high", "medium": "medium", "low": "low"}


def build_sarif(document: Mapping[str, Any]) -> dict[str, Any]:
    """One run of CodeStrata with all findings, those of other tools included."""

    catalog = {rule["id"]: rule for rule in document["rules"]}
    examples: dict[str, Mapping[str, Any]] = {}
    for finding in document["findings"]:
        examples.setdefault(finding["rule_id"], finding)
    names = sorted(catalog.keys() | examples.keys())
    positions = {name: number for number, name in enumerate(names)}
    entries = {entry["id"]: entry for entry in document["exceptions"]["entries"]}
    applied = document["exceptions"]["applied"]
    run: dict[str, Any] = {
        "tool": {
            "driver": {
                "name": "CodeStrata",
                "version": document["engine"]["engine_version"],
                "informationUri": "https://github.com/CodeStrata/codestrata-engine",
                "rules": [_rule(name, catalog.get(name), examples.get(name)) for name in names],
            }
        },
        "columnKind": "utf16CodeUnits",
        "invocations": [
            {
                "executionSuccessful": True,
                # A rule that was not checked must not look like a rule without findings.
                "toolConfigurationNotifications": [
                    {
                        "level": "note",
                        "message": {"text": f"{rule['outcome']}: {rule['reason']}"},
                        "associatedRule": {"id": name, "index": positions[name]},
                    }
                    for name, rule in sorted(catalog.items())
                    if rule["outcome"] != Outcome.CHECKED
                ],
                "toolExecutionNotifications": [
                    {"level": "warning", "message": {"text": limit}} for limit in document["limits"]
                ],
            }
        ],
        "results": [
            _result(finding, positions, entries.get(applied.get(finding["id"])))
            for finding in document["findings"]
        ],
    }
    if commit := document["repository"]["commit"]:
        run["properties"] = {"commit": commit}
    return {"$schema": _SCHEMA, "version": "2.1.0", "runs": [run]}


def build_change_sarif(document: Mapping[str, Any]) -> dict[str, Any]:
    """The same for the check of a change. Only what the change brings in is a result."""

    unchecked = [
        f"{check['title']}: {check['outcome']}, {check['reason']}"
        for check in document["checks"]
        if check["reason"]
    ]
    return build_sarif(
        {
            "engine": {"engine_version": document["engine_version"]},
            "repository": {"commit": document["change"]["target"]},
            "rules": document["rules"],
            "findings": document["findings"],
            "exceptions": document["exceptions"],
            "limits": [*document["limits"], *unchecked],
        }
    )


def _rule(
    name: str, rule: Mapping[str, Any] | None, example: Mapping[str, Any] | None
) -> dict[str, Any]:
    about = rule or example or {}
    severity = Severity(about["severity"])
    title = rule["title"] if rule else name
    tags = [about["category"], *about.get("controls", about.get("control_tags", []))]
    properties: dict[str, Any] = {"tags": sorted(set(map(str, tags)))}
    if about["category"] == Category.SECURITY:
        # GitHub shows these as security alerts.
        properties |= {"security-severity": _SCORES[severity]}
        properties["tags"] = sorted({*properties["tags"], "security"})
    if example:
        properties["precision"] = _PRECISION[example["confidence"]]
    found = {
        "id": name,
        "shortDescription": {"text": title},
        "defaultConfiguration": {"level": _LEVELS[severity]},
        "properties": properties,
    }
    return found | {"help": {"text": rule["help"]}} if rule and rule["help"] else found


def _result(
    finding: Mapping[str, Any], positions: Mapping[str, int], exception: Mapping[str, Any] | None
) -> dict[str, Any]:
    is_stale = finding["status"] == FindingStatus.STALE
    location: dict[str, Any] = {"artifactLocation": {"uri": quote(finding["path"], safe="/")}}
    if finding["line_start"]:
        location["region"] = {
            "startLine": finding["line_start"],
            "endLine": finding["line_end"] or finding["line_start"],
        }
    result: dict[str, Any] = {
        "ruleId": finding["rule_id"],
        "ruleIndex": positions[finding["rule_id"]],
        "kind": "review" if is_stale else "fail",
        "level": "none" if is_stale else _LEVELS[Severity(finding["severity"])],
        "message": {"text": finding["message"]},
        "locations": [{"physicalLocation": location}],
        "partialFingerprints": {"codestrata/v1": finding["id"]},
        "properties": {
            "status": finding["status"],
            "originTool": finding["origin_tool"],
            "evidenceClass": finding["evidence_class"],
            "confidence": finding["confidence"],
        },
    }
    if finding["status"] == FindingStatus.EXCEPTED and exception:
        result["suppressions"] = [
            {
                "kind": "external",
                "status": "accepted",
                "justification": f"{exception['reason']}: {exception['rationale']}",
                "properties": {
                    key: exception[key] for key in ("id", "approver", "approved_at", "expires_at")
                },
            }
        ]
    return result
