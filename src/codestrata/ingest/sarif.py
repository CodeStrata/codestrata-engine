"""Read findings of other tools from SARIF 2.1.0 files.

A finding is `open` only when it is proven to describe the code in the index: its commit is the
current one and the file has no later edits, or the file has the hash that the tool recorded.
Everything else is `stale`, also when the tool recorded nothing, so that old evidence can never
support a compliance verdict.
Suppressions in a SARIF file have no effect, because only `.codestrata/exceptions.yaml` can
silence a finding.
"""

from __future__ import annotations

import hashlib
import json
import math
import posixpath
import re
from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import lru_cache
from heapq import heappop, heappush
from itertools import chain
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from pydantic import TypeAdapter, ValidationError

from codestrata.config import IngestConfig
from codestrata.contracts import (
    CONTROL,
    Category,
    Confidence,
    EvidenceClass,
    Finding,
    FindingStatus,
    OriginTool,
    RepoPath,
    Severity,
    finding_id,
    mask_secrets,
)
from codestrata.db import Index
from codestrata.ingest.anchors import Anchors

_MAX_BYTES = 64 * 1024 * 1024
# A longer text is not stored at all: cutting it before masking could hide half a credential.
_MAX_RAW = 10_000
_MAX_URI = 4_000
_MAX_FINDINGS = 50_000
_NO_PROBLEM = "not a problem"
_FIXED = "fixed since the baseline"
_ELSEWHERE = "in a file that is not checked here"
# These reasons to leave a result out say that all is well.
NOT_PROBLEMS = frozenset({_NO_PROBLEM, _FIXED, _ELSEWHERE})
_MAX_MESSAGE = 2_000
_MAX_ARGUMENT = 500
_MAX_ARGUMENTS = 20
_MAX_NAME = 200
_MAX_EVIDENCE = 500
_MAX_TAGS = 50
_MAX_BASES = 5
# How the tools name the folder that they scanned.
_ROOT_BASES = ("%SRCROOT%", "ROOTPATH")

_TOOLS = {
    "codeql": OriginTool.CODEQL,
    "sonar": OriginTool.SONAR,
    "semgrep": OriginTool.SEMGREP,
    "snyk": OriginTool.SNYK,
    "trivy": OriginTool.TRIVY,
}
_LEVELS = {
    "error": Severity.HIGH,
    "warning": Severity.MEDIUM,
    "note": Severity.LOW,
    "none": Severity.INFO,
}
_SEVERITIES = list(Severity)  # highest first
_PRECISIONS = {
    "very-high": Confidence.HIGH,
    "high": Confidence.HIGH,
    "medium": Confidence.MEDIUM,
    "low": Confidence.LOW,
}
_QUALITY_TAGS = frozenset({"code-smell", "maintainability", "reliability", "readability"})
# Results that say that there is no problem.
_NOT_FINDINGS = frozenset({"pass", "notApplicable"})
# The fingerprints that the tools document as stable come before others.
_FINGERPRINTS = ("primaryLocationLineHash", "matchBasedId/v1")
# Semgrep writes the second one for users without an account.
_NO_FINGERPRINTS = frozenset({"", "requires login"})
_CWE = re.compile(r"(?i)\bcwe[-_/ :]{0,2}0{0,4}([1-9][0-9]{0,4})\b")
_VULNERABILITY = re.compile(r"(?i)^(?:CVE-|GHSA-|SNYK-|snyk:lic:)")
_SECRET = re.compile(r"(?i)secret|passw|credential|token|api.?key|private.?key")
# Credentials in the code, in an unprotected store, or shared by all installations.
_SECRET_CWES = frozenset({"CWE-259", "CWE-321", "CWE-522", "CWE-798", "CWE-1392"})
_SHA = re.compile(r"[0-9a-f]{7,64}")
_PLACEHOLDER = re.compile(r"\{([0-9]{1,3})\}")
_PATH = TypeAdapter(RepoPath)


class SarifError(ValueError):
    """The file cannot be used. The message says why."""

    def __init__(self, message: str) -> None:
        super().__init__(CONTROL.sub("?", message))


# Which of the findings with one key it is: its line, how many more it has, its columns, and a
# digest of what the tool says about it.
type _Spot = tuple[int | None, int, int, int | None, str]


@dataclass(frozen=True)
class _Found:
    """A finding before it has its ID, which depends on the others."""

    finding: Finding
    subject: str  # What the ID depends on if no other finding has the same.
    anchor: str
    spot: _Spot


@dataclass(frozen=True)
class SarifResult:
    findings: int = 0
    stale: int = 0
    duplicates: int = 0
    # Results that are not in the index, by reason.
    skipped: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class _Rule:
    """A rule, read once because many results share it."""

    identifier: str = ""
    level: str = ""
    score: float = math.nan
    confidence: Confidence = Confidence.MEDIUM
    tags: frozenset[str] = frozenset()
    cwes: frozenset[int] = frozenset()
    is_secret: bool = False
    title: str = ""
    messages: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _Run:
    """What the results of one tool run share."""

    origin: OriginTool
    components: list[list[_Rule]]  # The driver comes first.
    rules: dict[str, _Rule]
    artifacts: list[Any]
    hashes: dict[str, set[str]]  # by path
    bases: dict[str, Any]
    roots: list[str]  # where the repository was when the tool ran
    commit: str | None
    produced_at: int


def ingest_sarif(
    root: Path,
    index: Index,
    sources: Sequence[Path],
    *,
    head: str | None,
    modified: Collection[str],
    now: int,
    commit: str | None = None,
    max_bytes: int = IngestConfig().max_file_bytes,
    scanned: Sequence[Path] = (),
    others: Collection[str] = (),
) -> SarifResult:
    """Replace the stored findings of each tool that has a run in `sources`.

    `head` is the commit of the code in the index, or None when that is not known. `modified` has
    the paths whose content differs from that commit. `commit` is the commit that the caller
    scanned. It counts for runs that do not record one themselves. `scanned` has other folders
    than `root` in which the tools can have found the same files. `others` has the paths of files
    that are left out on purpose, so that a result about them is no problem.

    A run counts as unusable when nothing shows that it is about this code. Without results, it
    would look as if the tool had found nothing in it.
    """

    # A file that is too large to read has no hash, so later changes to it would go unseen.
    files = dict(index.connection.execute("SELECT path, sha256 FROM files WHERE sha256 != ''"))
    at_head = files.keys() - set(modified) if head else set()
    worst = _Worst()
    skipped: Counter[str] = Counter()
    origins: set[OriginTool] = set()
    anchors = Anchors(root, index, max_bytes)
    code = {
        str(row[0])
        for row in index.connection.execute("SELECT path FROM files WHERE language IS NOT NULL")
    }
    for source in sources:
        for data in _runs(source):
            run = _run(data, [root, *scanned], commit, now)
            if run is None:
                if results := _list(data.get("results")):
                    skipped["unsupported tool"] += len(results)
                continue
            is_current = _is_commit(run.commit, head) or (
                bool(code) and all(run.hashes.get(path) == {files.get(path)} for path in code)
            )
            origins.add(run.origin)
            stored = is_stale = False
            # In the order of the files, because each one is read again after a few others.
            for result in sorted(_list(data.get("results")), key=_uri):
                item = _finding(run, _dict(result), files, head, at_head, anchors, others)
                if isinstance(item, str):
                    skipped[item] += 1
                    continue
                stored = True
                # About a file that is not here, it says nothing about the others.
                is_stale |= (
                    item.finding.status is FindingStatus.STALE and item.finding.path in files
                )
                # A small file can have a million results that share one long text.
                worst.add(item)
            if _failed(data):
                if not stored:
                    raise SarifError(f"{source}: the {run.origin} run failed or has no results")
                skipped["the tool did not finish"] += 1
            elif not is_current and not is_stale:
                skipped["the run is not about this version of the code"] += 1
    if sources and not origins:
        skipped["no run of a supported tool"] += 1
    if worst.left_out:
        skipped["too many results"] = len(worst.left_out)
    found = worst.found.values()
    # An old result is no news when a current one says the same of the same place.
    current = {_place(i) for i in found if i.finding.status is FindingStatus.OPEN}
    items = [
        item
        for item in found
        if item.finding.status is FindingStatus.OPEN or _place(item) not in current
    ]
    duplicates = worst.duplicates + len(found) - len(items)
    findings = _identified(items, worst)
    index.replace_findings(
        findings.values(), evidence_class=EvidenceClass.SARIF, origin_tools=origins
    )
    stale = sum(f.status is FindingStatus.STALE for f in findings.values())
    return SarifResult(len(findings), stale, duplicates, dict(sorted(skipped.items())))


def _key(item: _Found) -> tuple[str, str, str, str]:
    return item.finding.rule_id, item.finding.origin_tool, item.finding.path, item.subject


class _Worst:
    """The most severe findings, at most `_MAX_FINDINGS`, whatever order they come in.

    Of those that are left out, only a number each is kept.
    """

    def __init__(self) -> None:
        self.found: dict[int, _Found] = {}
        self.duplicates = 0
        self.left_out: set[int] = set()
        self._crowded: set[int] = set()
        # The first is the next to go: the least severe, and of these the one with the highest
        # number. An entry is old when its finding is gone or became more severe.
        self._heap: list[tuple[int, int]] = []

    def add(self, item: _Found) -> None:
        number = _number(*_key(item), item.finding.status, *item.spot)
        known = self.found.get(number)
        if known or number in self.left_out:
            self.duplicates += 1
            self.left_out.discard(number)
        if known:
            item = replace(item, finding=_merge(known.finding, item.finding))
        self.found[number] = item
        if not known or known.finding.severity is not item.finding.severity:
            heappush(self._heap, (-_SEVERITIES.index(item.finding.severity), -number))
        while len(self.found) > _MAX_FINDINGS:
            severity, number = heappop(self._heap)
            last = self.found.get(-number)
            if last and _SEVERITIES.index(last.finding.severity) == -severity:
                del self.found[-number]
                self.left_out.add(-number)
                self._crowded.add(_number(*_key(last)))

    def is_crowded(self, key: tuple[str, str, str, str]) -> bool:
        """Whether a finding with this key was left out."""

        return bool(self._crowded) and _number(*key) in self._crowded


def _number(*parts: object) -> int:
    return int.from_bytes(hashlib.sha256(json.dumps(parts).encode()).digest())


def _identified(found: Collection[_Found], worst: _Worst) -> dict[str, Finding]:
    """The findings by ID. Two of them never share one, or an exception would cover both.

    A finding that is alone with its fingerprint keeps its ID after a move. If a fingerprint fits
    more than one, the code and the columns count too.
    """

    is_open = {id(item): item.finding.status is FindingStatus.OPEN for item in found}
    current = Counter(_key(item) for item in found if is_open[id(item)])
    old = Counter(_key(item) for item in found if not is_open[id(item)])
    findings = {}
    for item in found:
        rule_id, _, path, subject = key = _key(item)
        # Old evidence must not change the ID of a current finding.
        others = current[key] - 1 if is_open[id(item)] else current[key] + old[key] - 1
        # One that was left out could be the one that an exception was made for.
        if others or worst.is_crowded(key):
            # An anchor has no line number, so that these survive a move too.
            place = item.spot[1:] if is_open[id(item)] else item.spot
            subject = json.dumps(
                [subject, item.anchor, item.finding.status, *place], ensure_ascii=False
            )
        identifier = finding_id(rule_id, item.finding.origin_tool, path, subject)
        findings[identifier] = item.finding.model_copy(update={"id": identifier})
    return findings


def _runs(source: Path) -> Iterator[dict[str, Any]]:
    try:
        with source.open("rb") as handle:
            content = handle.read(_MAX_BYTES + 1)
    except OSError as error:
        raise SarifError(f"{source}: {error.strerror}") from None
    if len(content) > _MAX_BYTES:
        raise SarifError(f"{source}: larger than {_MAX_BYTES} bytes")
    try:
        data = json.loads(content.decode("utf-8-sig"))
    except (ValueError, RecursionError) as error:
        raise SarifError(f"{source}: not valid JSON: {error}") from None
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        raise SarifError(f"{source}: not a SARIF file: it has no runs")
    if data.get("version") != "2.1.0":
        raise SarifError(f"{source}: only SARIF 2.1.0 is supported")
    for run in data["runs"]:
        yield _dict(run)


def _run(
    data: dict[str, Any], folders: Sequence[Path], commit: str | None, now: int
) -> _Run | None:
    tool = _dict(data.get("tool"))
    driver = _dict(tool.get("driver"))
    name = _text(driver.get("name")).lower()
    origin = next((tool for part, tool in _TOOLS.items() if part in name), None)
    if origin is None:
        return None
    provenance = [_dict(item) for item in _list(data.get("versionControlProvenance"))]
    recorded = {_text(item.get("revisionId")).lower() for item in provenance} - {""}
    if len(recorded) == 1:
        commit = recorded.pop()
    elif recorded:
        commit = None  # Which of them holds this code is not known.
    bases = _dict(data.get("originalUriBaseIds"))
    # Other bases can be a folder in the repository, or one outside such as a package cache.
    places = [_dict(item.get("mappedTo")) for item in provenance[:_MAX_BASES]]
    places += [_dict(bases.get(name)) for name in _ROOT_BASES]
    local = [p.as_posix() for folder in folders for p in (folder.resolve(), folder.absolute())]
    recorded_roots = [place for item in places if (place := _locate(bases, item)).startswith("/")]
    components = [
        [_read_rule(_dict(rule)) for rule in _list(_dict(component).get("rules"))]
        for component in [driver, *_list(tool.get("extensions"))]
    ]
    rules: dict[str, _Rule] = {}
    for rule in chain.from_iterable(components):
        rules.setdefault(rule.identifier, rule)
    run = _Run(
        origin=origin,
        components=components,
        rules=rules,
        artifacts=_list(data.get("artifacts")),
        hashes={},
        bases=bases,
        # When only a part of the scanned folder is indexed, the other parts are outside.
        roots=[
            *local,
            *(r for r in recorded_roots if not any(name.startswith(f"{r}/") for name in local)),
        ],
        commit=commit.lower() if commit else None,
        produced_at=_produced_at(data, now),
    )
    for artifact in map(_dict, run.artifacts):
        recorded_hash = _hash(artifact)
        if recorded_hash and (path := _path(run, _dict(artifact.get("location")))):
            known = run.hashes.setdefault(path, set())
            if len(known) < 2:  # Two different ones already prove nothing.
                known.add(recorded_hash)
    return run


def _failed(run: dict[str, Any]) -> bool:
    """Without findings, this tells that nothing was found from that the tool did not finish."""

    invocations = map(_dict, _list(run.get("invocations")))
    is_error = any(item.get("executionSuccessful") is False for item in invocations)
    return is_error or not isinstance(run.get("results"), list)


def _read_rule(rule: dict[str, Any]) -> _Rule:
    properties = _dict(rule.get("properties"))
    tags = [_text(tag, _MAX_NAME).lower() for tag in _list(properties.get("tags"))[:_MAX_TAGS]]
    try:
        score = float(properties.get("security-severity", "nan"))
    except (TypeError, ValueError, OverflowError):
        score = math.nan
    # Semgrep writes the same precision for every rule, and the real one as a tag. The severity
    # that Trivy writes as a tag looks like a confidence, but lacks the word.
    names = [tag.removesuffix(" confidence") for tag in tags if tag.endswith(" confidence")]
    names.append(_text(properties.get("precision")).lower())
    cwe = properties.get("cwe")
    targets = [_dict(_dict(r).get("target")) for r in _list(rule.get("relationships"))[:_MAX_TAGS]]
    identifier = _text(rule.get("id"))
    about = [_text(rule.get("name")), _text(_dict(rule.get("shortDescription")).get("text"))]
    return _Rule(
        identifier=identifier,
        level=_text(_dict(rule.get("defaultConfiguration")).get("level")),
        score=score,
        confidence=next((_PRECISIONS[n] for n in names if n in _PRECISIONS), Confidence.MEDIUM),
        tags=frozenset(tags),
        cwes=_cwes(
            [*tags, *(_text(c, _MAX_NAME) for c in [cwe, *_list(cwe)[:_MAX_TAGS]])], targets
        ),
        is_secret=bool(_SECRET.search(" ".join([identifier, *about, *tags]))),
        title=_clean(about[1] or about[0], _MAX_MESSAGE),
        messages=_dict(rule.get("messageStrings")),
    )


def _produced_at(run: dict[str, Any], now: int) -> int:
    for invocation in _list(run.get("invocations")):
        try:
            end = datetime.fromisoformat(_text(_dict(invocation).get("endTimeUtc")))
            seconds = int((end if end.tzinfo else end.replace(tzinfo=UTC)).timestamp())
        except (ValueError, OverflowError):
            continue
        if 0 <= seconds <= now:
            return seconds
    return now


def _finding(
    run: _Run,
    result: dict[str, Any],
    files: dict[str, str],
    head: str | None,
    at_head: Collection[str],
    anchors: Anchors,
    others: Collection[str] = (),
) -> _Found | str:
    """The finding, or why there is none."""

    if _text(result.get("kind")) in _NOT_FINDINGS:
        return _NO_PROBLEM
    if result.get("baselineState") == "absent":
        return _FIXED
    rule_id, rule = _rule(run, result)
    if not rule_id:
        return "no rule"
    location = _dict(_first(result.get("locations")))
    physical = _dict(location.get("physicalLocation"))
    place = _dict(physical.get("artifactLocation"))
    artifact = _dict(_item(run.artifacts, place.get("index")))
    path = _path(run, place if _text(place.get("uri")) else _dict(artifact.get("location")))
    if path is None:
        return "no location in the repository"
    if path in others and path not in files:
        return _ELSEWHERE
    if path not in files and mask_secrets(path) != path:
        return "a credential in the path"
    region = _dict(physical.get("region"))
    line = _line(region.get("startLine"))
    end = _line(region.get("endLine"))
    # Of an unknown file, nothing is proven: it is gone, or CodeStrata does not read it.
    if hashes := run.hashes.get(path, set()) | {_hash(artifact)} - {""}:
        is_fresh = hashes == {files.get(path)}
    else:
        is_fresh = path in at_head and _is_commit(run.commit, head)
    numbers = rule.cwes | _cwes([], _list(result.get("taxa"))[:_MAX_TAGS])
    cwes = tuple(f"CWE-{number}" for number in sorted(numbers)[:_MAX_TAGS])
    # The code and the message can hold a secret in a form that masking does not know, such as
    # `The hard-coded value "hunter2" is used as a password`. The title comes from the rule.
    is_secret = rule.is_secret or bool(_SECRET.search(rule_id) or _SECRET_CWES & set(cwes))
    evidence = _text(_dict(region.get("snippet")).get("text"))
    category = _category(rule_id, rule, cwes)
    # Trivy reports each package of a lock file for the same line, and names it here.
    package = _text(_dict(location.get("message")).get("text"))
    detail = package if category is Category.SUPPLY_CHAIN else ""
    fingerprint = _fingerprint(result)
    anchor = None
    if line and is_fresh:
        anchor = anchors.subject(path, line, is_secret=is_secret, detail=detail, end=end)
    if anchor is None:
        # The code that the tool saw is gone or cannot be read.
        anchor = json.dumps([line, detail], ensure_ascii=False)
    message = _message(result, rule)
    # As in an anchor, so few digits cannot confirm a guess of a credential.
    said = hashlib.sha256(json.dumps([message, package]).encode()).hexdigest()
    finding = Finding(
        id="-",
        rule_id=rule_id,
        origin_tool=run.origin,
        evidence_class=EvidenceClass.SARIF,
        partial_fingerprint=fingerprint[:_MAX_NAME] if fingerprint else None,
        source_commit_sha=run.commit if run.commit and _SHA.fullmatch(run.commit) else None,
        ingested_at=run.produced_at,
        category=category,
        severity=_severity(result, rule),
        confidence=rule.confidence,
        path=path,
        line_start=line,
        line_end=end if line and end and end >= line else line,
        symbol_id=anchors.symbol(path, line) if line and is_fresh else None,
        message=(rule.title if is_secret else _clean(message, _MAX_MESSAGE)) or rule_id,
        evidence_masked=None if is_secret else _clean(evidence, _MAX_EVIDENCE) or None,
        control_tags=cwes,
        status=FindingStatus.OPEN if is_fresh else FindingStatus.STALE,
    )
    return _Found(
        finding,
        subject=json.dumps(["fingerprint", fingerprint]) if fingerprint else anchor,
        anchor=anchor,
        spot=(
            line,
            (finding.line_end or 0) - (line or 0),
            _line(region.get("startColumn")) or 1,
            _line(region.get("endColumn")),
            said[: 2 if is_secret or mask_secrets(message) != message else 16],
        ),
    )


def _hash(artifact: dict[str, Any]) -> str:
    return _text(_dict(artifact.get("hashes")).get("sha-256"), _MAX_NAME).lower()


def _is_commit(recorded: str | None, head: str | None) -> bool:
    if not head or not recorded or not _SHA.fullmatch(recorded):
        return False
    return head.lower().startswith(recorded)


def _rule(run: _Run, result: dict[str, Any]) -> tuple[str, _Rule]:
    reference = _dict(result.get("rule"))
    identifier = _text(result.get("ruleId")) or _text(reference.get("id"))
    position = result.get("ruleIndex", reference.get("index"))
    component = _dict(reference.get("toolComponent")).get("index")
    # Position 0 is the driver. Without a component, the index belongs to the driver.
    offset = component + 1 if isinstance(component, int) and component >= 0 else 0
    owner = _item(run.components, offset)
    rule = _item(owner, position) if isinstance(owner, list) else None
    # `CA1000/1` is a part of the rule `CA1000`.
    names = [name for name in (identifier, identifier.rpartition("/")[0]) if name]
    if not isinstance(rule, _Rule) or (names and rule.identifier not in names):
        rule = next((run.rules[name] for name in names if name in run.rules), _Rule())
    return _clean(identifier or rule.identifier, _MAX_NAME), rule


def _path(run: _Run, location: dict[str, Any]) -> str | None:
    path = _locate(run.bases, location)
    if path.startswith("/"):
        root = next((r for r in run.roots if path.startswith(f"{r}/")), None)
        path = path[len(root) + 1 :] if root else ""
    try:
        return _PATH.validate_python(path)
    except ValidationError:
        return None


def _locate(bases: dict[str, Any], location: dict[str, Any]) -> str:
    """An absolute path, or one in the repository. Empty if there is none.

    A base without a place, or `file:///` as Trivy writes it, is the repository.
    """

    path = ""
    for _ in range(_MAX_BASES):
        uri = _text(location.get("uri"), _MAX_URI)
        if not uri and location.get("uri"):
            return ""  # Too long, or no text.
        folder = _absolute(uri)
        if folder is None and ":" in uri.partition("/")[0]:
            return ""  # `https:`, or another scheme without a file of the repository.
        if folder == "/":
            break
        path = posixpath.join(folder or unquote(uri), path)
        if len(path) > _MAX_URI:
            return ""
        if folder or "uriBaseId" not in location:
            break
        location = _dict(bases.get(_text(location.get("uriBaseId"))))
    return posixpath.normpath(path) if path else ""


def _absolute(uri: str) -> str | None:
    """The path of `file:///a/b` or `/a/b`. None for all others."""

    path = uri  # Not every tool escapes `#` and `?` in a path.
    if uri[:5].lower() == "file:":
        try:
            parts = urlsplit(uri)
        except ValueError:
            return None
        path = parts.path if parts.netloc in {"", "localhost"} else ""
    if not path.startswith("/") or path.startswith("//"):
        return None
    # Two slashes at the start would survive.
    return "/" + posixpath.normpath(unquote(path)).lstrip("/")


def _severity(result: dict[str, Any], rule: _Rule) -> Severity:
    if 0 < rule.score <= 10:
        limits = ((9.0, Severity.CRITICAL), (7.0, Severity.HIGH), (4.0, Severity.MEDIUM))
        return next((severity for limit, severity in limits if rule.score >= limit), Severity.LOW)
    if result.get("kind") == "informational":
        return Severity.INFO
    return _LEVELS.get(_text(result.get("level")) or rule.level, Severity.MEDIUM)


def _category(rule_id: str, rule: _Rule, cwes: tuple[str, ...]) -> Category:
    if _VULNERABILITY.match(rule_id):
        return Category.SUPPLY_CHAIN
    is_security = bool(cwes) or "security" in rule.tags or not math.isnan(rule.score)
    return Category.HEALTH if _QUALITY_TAGS & rule.tags and not is_security else Category.SECURITY


def _cwes(texts: list[str], references: list[Any]) -> frozenset[int]:
    for item in map(_dict, references):
        identifier = _text(item.get("id"), _MAX_NAME)
        is_cwe = _text(_dict(item.get("toolComponent")).get("name")).upper() == "CWE"
        texts.append(f"CWE-{identifier}" if is_cwe and identifier.isdecimal() else identifier)
    return frozenset(int(number) for text in texts for number in _CWE.findall(text))


def _fingerprint(result: dict[str, Any]) -> str | None:
    for source in ("partialFingerprints", "fingerprints"):
        values = {
            _text(name): _text(value)
            for name, value in _dict(result.get(source)).items()
            if isinstance(value, str) and value not in _NO_FINGERPRINTS
        }
        names = [name for name in _FINGERPRINTS if name in values] or sorted(values)
        if names:
            # The end of a long one can be all that tells it apart, so the caller cuts it.
            return _clean(f"{names[0]}:{values[names[0]]}", _MAX_RAW)
    return None


def _message(result: dict[str, Any], rule: _Rule) -> str:
    message = _dict(result.get("message"))
    text = _text(message.get("text"))
    if not text and (identifier := _text(message.get("id"))):
        text = _text(_dict(rule.messages.get(identifier)).get("text"))
    arguments = _list(message.get("arguments"))

    def argument(match: re.Match[str]) -> str:
        return _clean(_text(_item(arguments, int(match[1]))), _MAX_ARGUMENT) or match[0]

    return _PLACEHOLDER.sub(argument, text, count=_MAX_ARGUMENTS)


def _place(item: _Found) -> tuple[object, ...]:
    finding = item.finding
    print_ = finding.partial_fingerprint
    return finding.origin_tool, finding.rule_id, finding.path, print_, item.spot


def _uri(result: object) -> str:
    location = _dict(_first(_dict(result).get("locations")))
    place = _dict(_dict(location.get("physicalLocation")).get("artifactLocation"))
    return _text(place.get("uri")) or str(_line(place.get("index")))


def _merge(first: Finding, second: Finding) -> Finding:
    """The same result twice, in any order. Proven evidence wins, and then the worse one."""

    if first.status is not second.status:
        return first if first.status is FindingStatus.OPEN else second

    def rank(finding: Finding) -> tuple[int, str]:
        others = finding.model_dump_json(exclude={"control_tags"})
        return _SEVERITIES.index(finding.severity), others

    tags = sorted({*first.control_tags, *second.control_tags}, key=lambda tag: int(tag[4:]))
    return min(first, second, key=rank).model_copy(update={"control_tags": tuple(tags[:_MAX_TAGS])})


@lru_cache(maxsize=1024)
def _clean(text: str, limit: int) -> str:
    if len(text) > _MAX_RAW + _MAX_ARGUMENT * _MAX_ARGUMENTS:
        return ""
    # Masking comes first, because half a credential no longer looks like one. Some only look
    # like one on a single line.
    return mask_secrets(" ".join(CONTROL.sub(" ", mask_secrets(text)).split()))[:limit]


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: object, limit: int = _MAX_RAW) -> str:
    """Empty if it is no text or too long, because many results can share one long text."""

    if not isinstance(value, str) or len(value) > limit:
        return ""
    # A lone surrogate is valid JSON, but cannot be stored.
    return value.encode("utf-8", "replace").decode()


def _first(value: object) -> object:
    return _item(_list(value), 0)


def _item(values: Sequence[Any], position: object) -> object:
    if isinstance(position, int) and 0 <= position < len(values):
        return values[position]
    return None


def _line(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2**31:
        return value
    return None
