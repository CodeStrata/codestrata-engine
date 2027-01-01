"""What the first page of a report says: a few things that matter, and never more than five (EN-36).

Only rules that are mostly right on real code get here, with the text that their catalog has for
people. Everything else stays in the findings, in `next` and in SARIF. What the engine found but
cannot confirm is one question. No AI writes or orders an entry, so equal code gives an equal page.
"""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from codestrata.contracts import (
    OPEN_STATUSES,
    Category,
    Confidence,
    Finding,
    FindingStatus,
    OriginTool,
    Role,
    Severity,
)
from codestrata.db import Index
from codestrata.ingest.traverse import set_aside
from codestrata.rules.engine import PAGE_KEY
from codestrata.rules.model import Catalog, Rule

MAX_ENTRIES = 5
# The findings of the analyses, which are no rules of the catalog. They are signals.
APPENDIX = ("health/", "dead-code/")
_MAX_TARGETS = 10
# A function with fewer ways through it, or in a file that rests, is no place to start.
_MANY_PATHS = 30
_MANY_COMMITS = 5
_SEVERE = frozenset({Severity.CRITICAL, Severity.HIGH})
_ABOUT_SAFETY = frozenset({Category.SECURITY, Category.AI_READINESS})
# Rules about text that ends up in a command, a query, a page or a program.
_INPUT = frozenset(
    "security.code-injection security.command-injection security.file-inclusion "
    "security.html-injection security.path-traversal security.server-side-request "
    "security.sql-injection security.unsafe-deserialization".split()
)
# What a rule finds, for one place and for more. A private key is no password.
_SECRETS = {
    "security.private-key-material": ("private key", "private keys"),
    "security.provider-token": ("access key", "access keys"),
}
_A_PASSWORD = ("value that looks like a password", "values that look like passwords")
_BASIS = {
    Confidence.HIGH: "exact match in the code",
    Confidence.MEDIUM: "pattern in the code",
    Confidence.LOW: "guess from names",
}


def surface(rule_id: str, catalog: Catalog) -> str:
    """`page1` or `appendix`. Whatever is not in the catalog never reaches the first page."""

    rule = catalog.rule(rule_id)
    return rule.surface if rule else "appendix"


def first_page(
    index: Index, catalog: Catalog, findings: Iterable[Finding], asides: Mapping[str, int]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The entries, and what a reader must know about what is not among them."""

    roles = {
        str(path): Role(role)
        for path, role in index.connection.execute("SELECT path, role FROM files")
    }
    causes: dict[tuple[Rule, str], list[Finding]] = defaultdict(list)
    apart: dict[Rule, list[Finding]] = defaultdict(list)
    held: list[Finding] = []
    others = severe_others = elsewhere = doubtful = accepted = 0
    for finding in findings:
        if finding.status not in OPEN_STATUSES:
            accepted += (
                finding.status is FindingStatus.EXCEPTED
                and finding.severity in _SEVERE
                and finding.category in _ABOUT_SAFETY
            )
            continue
        if finding.origin_tool is not OriginTool.CODESTRATA:
            others += 1
            severe_others += finding.severity in _SEVERE
            continue
        rule = catalog.rule(finding.rule_id)
        if rule is None:
            continue
        reason = _not_production(finding, roles, rule)
        if rule.surface == "page1":
            if not reason and finding.id not in asides:
                is_question = PAGE_KEY in finding.message
                causes[rule, "verify" if is_question else "fix"].append(finding)
                continue
            if rule.is_secret:
                apart[rule].append(finding)
                continue
        if reason or finding.id in asides:
            elsewhere += rule.category in _ABOUT_SAFETY
            # The severity of the rule, since an entry for a folder has the lowest one.
            doubtful += rule.category in _ABOUT_SAFETY and rule.severity in _SEVERE
        elif finding.severity in _SEVERE and rule.category in _ABOUT_SAFETY:
            held.append(finding)
    safety = [_entry(rule, kind, found, roles) for (rule, kind), found in causes.items()]
    safety.sort(key=lambda e: (e["kind"] != "fix", _rank(e["severity"]), -e["places"], e["id"]))
    question = [_held_back(held, catalog)] if held else []
    room = MAX_ENTRIES - len(question)
    # A credential in a test is a question too, but never before a problem in code that runs.
    aside = [
        # One finding can stand for all places of a folder.
        _entry(rule, "verify", found, roles, apart=sum(asides.get(f.id, 1) for f in found))
        for rule, found in apart.items()
    ]
    aside.sort(key=lambda e: (_rank(e["severity"]), -e["places"], e["id"]))
    entries = safety[:room] + question
    left = MAX_ENTRIES - len(entries)
    entries += aside[:left]
    if not entries:
        entries = _where_to_start(index)
    return entries, {
        "safety": len(safety),
        "not_shown": len(safety[room:]) + len(aside[left:]),
        "not_confirmed": len(held),
        "secrets_outside_production": len(aside),
        "outside_production": elsewhere,
        "severe_outside_production": doubtful,
        "other_tools": others,
        "severe_other_tools": severe_others,
        "accepted": accepted,
    }


def headline(
    entries: Sequence[Mapping[str, Any]],
    facts: Mapping[str, Any],
    percent: float | None,
    *,
    is_enough: bool,
) -> dict[str, str]:
    """One sentence for somebody who reads nothing else. These are all sentences there are.

    A problem comes before a gap in what was read, and a gap before anything that sounds good.
    `facts` has `all_clear`, and `percent` is the share of the production code that was read."""

    share = "" if percent is None else f"{'less than 1' if 0 < percent < 1 else int(percent)}% of "

    def places(count: int) -> str:
        return "1 place needs" if count == 1 else f"{count:,} places need"

    if facts["safety"]:
        first = entries[0]
        text = (
            first["owner"]
            if first["kind"] == "fix"
            else f"{_found(first['rule_id'])}, and a person has to check whether it is real."
        )
        return {"state": "act", "text": text}
    if count := facts["not_confirmed"]:
        text = f"No problem is confirmed, but {places(count)} an answer from your developer."
        return {"state": "ask", "text": text}
    if count := facts["severe_other_tools"]:
        results = "1 severe result" if count == 1 else f"{count:,} severe results"
        text = (
            f"Our own checks found nothing urgent, but {results} of other tools must be looked at."
        )
        return {"state": "ask", "text": text}
    if percent is not None and not is_enough:
        # Files without a count of lines are not in the share, so a large one says too much.
        named = f": {share}your code" if percent < 50 else ""
        text = f"Too little could be read for a verdict{named}. No Code Health score is shown."
        return {"state": "cannot_say", "text": text}
    if facts["secrets_outside_production"]:
        return {"state": "ask", "text": next(e["owner"] for e in entries if e["place"])}
    if count := facts["severe_outside_production"]:
        text = (
            f"Nothing urgent in the code that runs, but {places(count)} a look in tests or copies."
        )
        return {"state": "ask", "text": text}
    if facts["all_clear"]:
        read = "the code we read" if percent == 100 else f"the {share}code we read"
        if count := facts["accepted"]:
            risks = "1 severe risk" if count == 1 else f"{count:,} severe risks"
            text = f"No high-priority safety issue is open in {read}. A person accepted {risks}."
            return {"state": "clear", "text": text}
        return {"state": "clear", "text": f"No high-priority safety issues found in {read}."}
    return {
        "state": "cannot_say",
        "text": "Nothing urgent was found, but not everything could be checked.",
    }


def _found(rule_id: str) -> str:
    if rule_id not in _SECRETS:
        return "A value in the code looks like a password"
    name = _SECRETS[rule_id][0]
    return f"{'An' if name[0] in 'aeiou' else 'A'} {name} is in the code"


def _rank(severity: str) -> int:
    return [s.value for s in Severity].index(severity)


def _not_production(finding: Finding, roles: Mapping[str, Role], rule: Rule) -> str:
    """What the file is instead of code or settings that run, in words."""

    role = roles.get(finding.path)
    # The rules for an agent are documents, and they are what counts.
    if role is None or (role is Role.DOC and rule.category is Category.AI_READINESS):
        return ""
    aside = set_aside(finding.path, role)
    return aside.reason if aside else ""


def _identifier(rule_id: str, kind: str, findings: Sequence[Finding]) -> str:
    """The same after a move of the code, and another one as soon as a place is new. So nobody
    confirms a place that they have not seen."""

    parts = [rule_id, kind, *sorted(finding.id for finding in findings)]
    return "A-" + hashlib.sha256("\0".join(parts).encode()).hexdigest()[:12]


def _action(
    rule_id: str, kind: str, findings: Sequence[Finding], places: int, **texts: Any
) -> dict[str, Any]:
    """The fields that every entry has, in the names of the action format."""

    return {
        "id": _identifier(rule_id, kind, findings),
        "rule_id": rule_id,
        "kind": kind,
        "places": places,
        "targets": [
            {
                "path": finding.path,
                "line_start": finding.line_start,
                "line_end": finding.line_end,
                "symbol": finding.symbol_id,
                "finding_ids": [finding.id],
            }
            for finding in findings[:_MAX_TARGETS]
        ],
        "conflicts_with": [],
        "review": {"state": "unreviewed"},
        # Such as `test code`, when no place is in code that runs.
        "place": None,
        "evidence_for": sorted({tag for finding in findings for tag in finding.control_tags}),
        **texts,
    }


def _entry(
    rule: Rule,
    kind: str,
    findings: list[Finding],
    roles: Mapping[str, Role],
    *,
    apart: int = 0,
) -> dict[str, Any]:
    page = rule.page
    if page is None:
        raise ValueError(f"{rule.id}: has no text for the first page")
    findings.sort(key=lambda f: (_rank(f.severity), f.path, f.line_start or 0, f.id))
    worst = min((finding.severity for finding in findings), key=_rank)
    title, why, change, done = page.title, page.why, list(page.change), page.done_when
    reasons = [findings[0].message.rstrip(".")]
    place, owner = None, page.owner
    if kind == "verify":
        owner = f"{_found(rule.id)}. Ask whether it is real."
        where = Counter(filter(None, (_not_production(f, roles, rule) for f in findings)))
        if where:
            reasons.append(f"It is in {', '.join(where)}")
        if any(PAGE_KEY in finding.message for finding in findings):
            reasons.append("At least one is a Google key of the kind that web pages show to all")
        title = "Find out whether this credential is real"
        change = [
            "If it was made up for a test, or may be public: propose an exception, with the reason",
            f"If it is real: {page.title[0].lower()}{page.title[1:]}",
            *change,
        ]
        done = "A person says whether it is real, and a real one is no longer accepted."
        if apart:
            one, more = _SECRETS.get(rule.id, _A_PASSWORD)
            is_one = apart == 1
            place = " and ".join(sorted(where)) or "tests, samples or copied code"
            title = f"Check the {one if is_one else more} in {place}"
            why = (
                "One that was made up for a test does no harm. If a real system accepts it, "
                "everyone who can read this repository can use it."
            )
            owner = (
                f"{apart:,} {f'{one} is' if is_one else f'{more} are'} in {place}. "
                f"Check that nothing real uses {'it' if is_one else 'them'}."
            )
    return _action(
        rule.id,
        kind,
        findings,
        len(findings),
        title=title,
        why={"consequence": why, "reasons": reasons},
        change=change,
        done_when={"text": done, "not_checked": ["Whether the app still works: run its tests"]},
        severity=worst.value,
        confidence={"level": rule.confidence.value, "basis": _BASIS[rule.confidence]},
        who="person" if kind == "verify" else page.who,
        owner=owner,
        place=place,
    )


def _held_back(findings: list[Finding], catalog: Catalog) -> dict[str, Any]:
    """Severe findings that a pattern gave and nobody confirmed, as one question. Holding them back
    does not make them safe, so the page never says that all is clear while there is one."""

    findings.sort(key=lambda f: (_rank(f.severity), f.path, f.line_start or 0, f.id))
    counts = Counter(finding.rule_id for finding in findings)
    inputs = sum(count for name, count in counts.items() if name in _INPUT)
    others = len(findings) - inputs
    sentences = []
    if inputs:
        one = inputs == 1
        sentences.append(
            f"{inputs} {'place puts' if one else 'places put'} text into a command, a query, a "
            f"page or a file name. Ask your developer whether visitors can control it."
        )
    if others:
        sentences.append(
            f"{others} {'more ' if inputs else ''}{'place needs' if others == 1 else 'places need'}"
            " a look, for example because of a value that looks like a password."
        )
    titled = [(catalog.rule(name), count) for name, count in counts.most_common()]
    return _action(
        "held-back",
        "decide",
        findings,
        len(findings),
        title="Ask whether visitors can control this text"
        if inputs
        else "Ask whether these places are safe",
        why={
            "consequence": " ".join(sentences),
            "reasons": [f"{rule.title}: {count}" for rule, count in titled if rule],
        },
        change=[
            "Look at each place in the list of findings",
            "If a visitor can control the text: follow the advice of its rule",
            "If not: propose an exception, with the reason",
        ],
        done_when={
            "text": "Each place is repaired, or has an exception that a person approved.",
            "not_checked": ["Where the text comes from"],
        },
        severity=findings[0].severity.value,
        confidence={"level": "low", "basis": "pattern in the code, and nobody followed the value"},
        who="person",
        owner=" ".join(sentences),
    )


def _where_to_start(index: Index) -> list[dict[str, Any]]:
    """The function with the most paths, if it has very many and its file changes often."""

    row = index.connection.execute(
        "SELECT s.id, s.path, s.line_start, s.line_end, s.cyclomatic, f.commits_12m, s.name "
        "FROM symbols s JOIN files f USING (path) WHERE s.kind IN ('function', 'method') "
        "AND f.role = 'prod' AND s.cyclomatic >= ? AND f.commits_12m >= ? "
        "ORDER BY s.cyclomatic DESC, f.commits_12m DESC, s.id",
        (_MANY_PATHS, _MANY_COMMITS),
    )
    for symbol, path, start, end, paths, commits, _ in row:
        if set_aside(path, Role.PROD):
            continue
        entry = _action(
            "where-to-start",
            "decide",
            [],
            1,
            title="Where to start in the code",
            why={
                "consequence": f"This function has {paths} paths through it, and its file was "
                f"changed in {commits} commits in 12 months. Each change there is slow and risky.",
                "reasons": ["The most paths of all functions in files that change often"],
            },
            change=[
                "Write tests for what the function does now",
                "Move one part after the other into a function of its own",
            ],
            done_when={
                "text": f"No part has {_MANY_PATHS} paths or more, and the tests pass.",
                "not_checked": ["Whether the tests cover the function"],
            },
            severity=Severity.INFO.value,
            confidence={"level": "high", "basis": "counted in the code and in the Git history"},
            who="agent_with_review",
            owner="One part of the code is much more complicated than the rest, and it changes "
            "often. Work there gets slower and riskier.",
        )
        digest = hashlib.sha256(f"where-to-start\0{symbol}".encode()).hexdigest()[:12]
        target = {
            "path": path,
            "line_start": start,
            "line_end": end,
            "symbol": symbol,
            "finding_ids": [],
        }
        return [entry | {"id": f"A-{digest}", "targets": [target]}]
    return []
