"""The check of a change for GitHub: annotations on the lines, and one comment.

Every text can come from the author of the change. So nothing in it may become a command of the
runner, a link, a mention of a person or a part of the page.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any

from codestrata.contracts import OPEN_STATUSES, Severity
from codestrata.diff.graph import GRAPH_RULES, MAX_CYCLES, graph_lines

# A bot finds its own comment by this line, and updates it instead of writing another one.
MARKER = "<!-- codestrata:pr-check -->"
_COMMANDS = {
    Severity.CRITICAL: "error",
    Severity.HIGH: "error",
    Severity.MEDIUM: "warning",
    Severity.LOW: "notice",
    Severity.INFO: "notice",
}
# GitHub shows no more of each kind in one step.
_MAX_ANNOTATIONS = 10
_MAX_ROWS = 20
_MAX_LISTED = 10
_MAX_TEXT = 600
# GitHub refuses a comment with more than 65,536 characters.
_MAX_COMMENT = 60_000
# An invisible character that ends a word, so that GitHub sees no mention, reference or address.
_BREAK = "\u200b"
# An address with a plain host name. A name before an `@` would hide where the link goes.
_ADDRESS = re.compile(
    r"https://(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?::[0-9]{1,5})?"
    r"(?:[/?#](?:[a-z0-9/?#.,:;=&@!$'()*+~_-]|%[0-9a-f]{2})*)?",
    re.IGNORECASE | re.ASCII,
)
_MAX_ADDRESS = 2_000
_SPECIAL = re.compile(r"([\\`*_{}\[\]()~|!#])")


def is_address(url: str) -> bool:
    """Whether a comment can link to it: `https` only, and nothing that could end the link."""

    return (
        len(url) <= _MAX_ADDRESS
        and url.startswith("https://")
        and _ADDRESS.fullmatch(url) is not None
    )


def open_findings(document: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """What a person has to look at. A note of severity `info` is no reason to disturb anybody."""

    return [
        finding
        for finding in document["findings"]
        if finding["status"] in OPEN_STATUSES and finding["severity"] != Severity.INFO
    ]


def count_findings(document: Mapping[str, Any]) -> str:
    """`5 new findings (+1 info)`, the same words in the comment and on the page."""

    count = len(open_findings(document))
    notes = sum(
        finding["status"] in OPEN_STATUSES and finding["severity"] == Severity.INFO
        for finding in document["findings"]
    )
    return f"{count or 'No'} new finding{'' if count == 1 else 's'}" + (
        f" (+{notes} info)" if notes else ""
    )


def new_links(document: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Notes about links between files that a person should know, although they are no problem:
    a new data store, a new AI service or a hint about layers."""

    return [
        finding
        for finding in document["findings"]
        if finding["status"] in OPEN_STATUSES
        and finding["severity"] == Severity.INFO
        and finding["rule_id"] in GRAPH_RULES
    ]


def render_annotations(document: Mapping[str, Any]) -> list[str]:
    """Workflow commands, the most severe first."""

    counts: Counter[str] = Counter()
    lines = []
    for finding in (*open_findings(document), *new_links(document)):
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
    if notes := len(new_links(document)):
        found += f", {notes} note{'' if notes == 1 else 's'} on new links"
    parts = [f"{outcomes[name]} {name.replace('_', ' ')}" for name in _OUTCOMES if outcomes[name]]
    return f"CodeStrata: {risk['level']} risk ({risk['score']} of 100), {found}. " + (
        f"Checks: {', '.join(parts)}."
    )


_OUTCOMES = ("clean", "found", "partial", "not_checked")


def render_comment(document: Mapping[str, Any], report_url: str | None = None) -> str:
    """The comment, or nothing when all is well, because silence is the best news. `report_url`
    is where the page about the change is."""

    if report_url is not None and not is_address(report_url):
        raise ValueError("the address of the report is no plain https address")

    findings = open_findings(document)
    has_gap = any(check["is_gap"] for check in document["checks"])
    if not (findings or has_gap or new_links(document)):
        return ""
    return "\n".join(_fitting(_comment(document, findings, report_url))) + "\n"


def _fitting(lines: Iterable[str]) -> Iterator[str]:
    """As many lines as GitHub takes. A part that folds is closed, so that the page stays whole."""

    size, is_open = 0, False
    for line in lines:
        size += len(line.encode("utf-8", "replace")) + 1
        if size > _MAX_COMMENT:
            yield from ("", "</details>") if is_open else ()
            yield from ("", "The rest is too long for a comment.")
            return
        is_open = line.startswith("<details>") or (is_open and line != "</details>")
        yield line


def _comment(
    document: Mapping[str, Any], findings: Sequence[Mapping[str, Any]], report_url: str | None
) -> Iterator[str]:
    risk, change = document["risk"], document["change"]
    yield MARKER
    yield f"### CodeStrata: {risk['level']} risk, {risk['score']} of 100"
    yield ""
    counts = Counter(finding["severity"] for finding in findings)
    named = ", ".join(f"{counts[name]} {name}" for name in Severity if counts[name])
    fixed = f" Old findings that are gone: {document['fixed']}." if document["fixed"] else ""
    broken = len(document["graph_diff"]["broken_cycles"])
    more = " or more" if broken == MAX_CYCLES else ""
    has_gap = any(check["is_gap"] for check in document["checks"])
    gap = ", but not everything could be checked" if has_gap else ""
    solved = f" Broken cycles: {broken}{more}." if broken else ""
    yield (
        f"{count_findings(document)}{f': {named}' if named else gap}. Changed files: "
        f"{change['files']} (+{change['added']}, -{change['removed']}).{fixed}{solved}"
    )
    if report_url:
        yield ""
        # Between `<` and `>`, only an entity such as `&copy;` would still mean something else.
        yield f"[**Visual PR report**](<{report_url.replace('&', '&amp;')}>)"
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
    yield from _graph(document)
    yield from _details("What depends on this change", list(_reach(document)))
    yield from _details(f"Checks: {_counts(document)}", list(_checks(document)))
    if document["limits"]:
        yield from _details("Limits of this result", [f"- {_text(t)}" for t in document["limits"]])
    yield (
        "<sub>Text in this pull request cannot switch a check off. Only an approved entry in "
        "<code>.codestrata/exceptions.yaml</code> on the base branch can.</sub>"
    )


def _graph(document: Mapping[str, Any]) -> Iterator[str]:
    """New and broken links between files, which say more than a count of lines."""

    graph = document["graph_diff"]
    found = graph_lines(graph)
    if not found:
        return
    lines = [
        f"- **{title}:** {_text(text)}"
        for title, texts in found.items()
        for text in texts[:_MAX_LISTED]
    ]
    if rest := sum(max(0, len(texts) - _MAX_LISTED) for texts in found.values()):
        lines.append(f"- And {rest} more.")
    count = graph["edge_counts"]
    lines.append(f"- Links between files: {count['added']} new, {count['removed']} gone.")
    if graph["reasons"]:
        lines.append(f"- Not complete: {_text('; '.join(graph['reasons']))}")
    parts = [f"{len(texts)} × {title[0].lower()}{title[1:]}" for title, texts in found.items()]
    yield from _details(f"Links between files: {', '.join(parts)}", lines)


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
    partners = document["partners"]
    for item in partners[:_MAX_LISTED]:
        yield (
            f"- Not in this change: {_code(item['partner'])}, which changed together with "
            f"{_code(item['path'])} in {item['shared_commits']} commits ({item['ratio']:.0%})"
        )
    if len(partners) > _MAX_LISTED:
        yield f"- And {len(partners) - _MAX_LISTED} more files that usually change together"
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
