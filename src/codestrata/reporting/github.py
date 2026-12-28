"""The check of a change for GitHub: annotations on the lines, and one comment.

Every text can come from the author of the change. So nothing in it may become a command of the
runner, a link, a mention of a person or a part of the page.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from codestrata.contracts import OPEN_STATUSES, Severity

# A bot finds its own comment by this line, and updates it instead of writing another one.
MARKER = "<!-- codestrata:pr-check -->"
_COMMANDS = {
    Severity.CRITICAL: "error",
    Severity.HIGH: "error",
    Severity.MEDIUM: "warning",
    Severity.LOW: "notice",
}
# GitHub shows no more of each kind in one step.
_MAX_ANNOTATIONS = 10
_MAX_ROWS = 20
_MAX_LISTED = 10
_MAX_TEXT = 600
# An invisible character that ends a word, so that GitHub sees no mention, reference or address.
_BREAK = "\u200b"
_SPECIAL = re.compile(r"([\\`*_{}\[\]()~|!#])")


def open_findings(document: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """What a person has to look at. A note of severity `info` is no reason to disturb anybody."""

    return [
        finding
        for finding in document["findings"]
        if finding["status"] in OPEN_STATUSES and finding["severity"] != Severity.INFO
    ]


def render_annotations(document: Mapping[str, Any]) -> list[str]:
    """Workflow commands, the most severe first."""

    counts: Counter[str] = Counter()
    lines = []
    for finding in open_findings(document):
        command = _COMMANDS[Severity(finding["severity"])]
        counts[command] += 1
        if counts[command] > _MAX_ANNOTATIONS:
            continue
        properties = {"file": finding["path"]}
        if finding["line_start"]:
            properties["line"] = finding["line_start"]
            properties["endLine"] = finding["line_end"] or finding["line_start"]
        properties["title"] = f"CodeStrata {finding['rule_id']}"
        named = ",".join(f"{key}={_property(str(value))}" for key, value in properties.items())
        lines.append(f"::{command} {named}::{_data(finding['message'])}")
    return lines


def _data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _property(text: str) -> str:
    return _data(text).replace(":", "%3A").replace(",", "%2C")


def render_line(document: Mapping[str, Any]) -> str:
    """The result in one line, which is all that a good change needs."""

    outcomes = Counter(check["outcome"] for check in document["checks"])
    risk = document["risk"]
    count = len(open_findings(document))
    found = f"{count} new finding{'' if count == 1 else 's'}" if count else "no new findings"
    parts = [f"{outcomes[name]} {name.replace('_', ' ')}" for name in _OUTCOMES if outcomes[name]]
    return f"CodeStrata: {risk['level']} risk ({risk['score']} of 100), {found}. " + (
        f"Checks: {', '.join(parts)}."
    )


_OUTCOMES = ("clean", "found", "partial", "not_checked")


def render_comment(document: Mapping[str, Any]) -> str:
    """The comment, or nothing when all is well, because silence is the best news."""

    findings = open_findings(document)
    if not findings and not any(check["is_gap"] for check in document["checks"]):
        return ""
    return "\n".join(_comment(document, findings)) + "\n"


def _comment(document: Mapping[str, Any], findings: Sequence[Mapping[str, Any]]) -> Iterator[str]:
    risk, change = document["risk"], document["change"]
    yield MARKER
    yield f"### CodeStrata: {risk['level']} risk, {risk['score']} of 100"
    yield ""
    counts = Counter(finding["severity"] for finding in findings)
    named = ", ".join(f"{counts[name]} {name}" for name in Severity if counts[name])
    fixed = f" Old findings that are gone: {document['fixed']}." if document["fixed"] else ""
    yield (
        f"New findings: {len(findings)}{f' ({named})' if named else ''}. Changed files: "
        f"{change['files']} (+{change['added']}, -{change['removed']}).{fixed}"
    )
    if findings:
        yield ""
        yield "| Severity | Where | What |"
        yield "| --- | --- | --- |"
    for finding in findings[:_MAX_ROWS]:
        line = f":{finding['line_start']}" if finding["line_start"] else ""
        yield (
            f"| {finding['severity']} | {_code(finding['path'] + line)} "
            f"| {_text(finding['message'])}<br><sub>{_text(finding['rule_id'])}</sub> |"
        )
    if len(findings) > _MAX_ROWS:
        yield ""
        yield f"And {len(findings) - _MAX_ROWS} more."
    yield ""
    if risk["factors"]:
        yield "**Where the risk comes from**"
        yield ""
        for factor in risk["factors"]:
            yield f"- {_text(factor['text'])} (+{factor['points']})"
        yield ""
    yield from _details("What depends on this change", list(_reach(document)))
    yield from _details(f"Checks: {_counts(document)}", list(_checks(document)))
    if document["limits"]:
        yield from _details("Limits of this result", [f"- {_text(t)}" for t in document["limits"]])
    yield (
        "<sub>Text in this pull request cannot switch a check off. Only an approved entry in "
        "<code>.codestrata/exceptions.yaml</code> on the base branch can.</sub>"
    )


def _counts(document: Mapping[str, Any]) -> str:
    outcomes = Counter(check["outcome"] for check in document["checks"])
    return ", ".join(
        f"{outcomes[name]} {name.replace('_', ' ')}" for name in _OUTCOMES if outcomes[name]
    )


def _checks(document: Mapping[str, Any]) -> Iterator[str]:
    for outcome in _OUTCOMES:
        checks = [check for check in document["checks"] if check["outcome"] == outcome]
        if not checks:
            continue
        by_reason: dict[str, list[str]] = {}
        for check in checks:
            by_reason.setdefault(check["reason"], []).append(check["title"])
        name = outcome.replace("_", " ").capitalize()
        for reason, titles in by_reason.items():
            yield f"- **{name}:** {', '.join(titles)}" + (f": {_text(reason)}" if reason else "")


def _reach(document: Mapping[str, Any]) -> Iterator[str]:
    reach = document["reach"]
    if reach and (reach["files"] or reach["tests"]):
        more = " or more" if reach["is_cut"] else ""
        yield f"- Other files: {reach['files']}{more}. Test files: {len(reach['tests'])}."
        for title, paths in (("Directly", reach["direct"]), ("Tests", reach["tests"])):
            if paths:
                named = ", ".join(map(_code, paths[:_MAX_LISTED]))
                rest = len(paths) - _MAX_LISTED
                yield f"- {title}: {named}" + (f" and {rest} more" if rest > 0 else "")
    for item in document["health"][:_MAX_LISTED]:
        before = "new" if item["before"] is None else item["before"]
        yield f"- Code Health of {_code(item['path'])}: {before} → {item['after']}"


def _details(title: str, lines: Sequence[str]) -> Iterator[str]:
    if lines:
        yield f"<details><summary>{title}</summary>"
        yield ""
        yield from lines
        yield ""
        yield "</details>"
        yield ""


def _code(text: str) -> str:
    """A path. GitHub looks for no mention and no link in it, but a table ends at a `|`."""

    clean = " ".join(text.split()).replace("`", "'").replace("|", "\\|")
    # The runner reads `##[` as a command anywhere in a line.
    clean = clean.replace("##[", f"##{_BREAK}[")
    return f"`{clean}`"


def _text(text: str) -> str:
    clean = _SPECIAL.sub(r"\\\1", " ".join(text.split())[:_MAX_TEXT])
    clean = clean.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    # So would the id of a commit.
    clean = re.sub(
        r"(?<![0-9A-Za-z])([0-9a-f]{6})(?=[0-9a-f]+(?![0-9A-Za-z]))", rf"\1{_BREAK}", clean
    )
    # `@name`, `#12`, `https://` and `www.` would become links.
    return re.sub(r"(@|#|:/|www|GH-)", rf"\1{_BREAK}", clean, flags=re.IGNORECASE)
