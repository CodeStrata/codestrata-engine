"""Check a repository against the rule catalog and store the findings.

Every rule says how it ended: checked, checked in part, or not checked and why. So a rule without
findings is never mistaken for a rule that did not run.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import cache
from pathlib import Path

from tree_sitter import Node

from codestrata.analysis.ai_readiness import read_harness
from codestrata.analysis.licenses import unlisted
from codestrata.analysis.structure import read_structure
from codestrata.analysis.supply_chain import Licenses, read_supply_chain
from codestrata.config import Config
from codestrata.contracts import (
    CONTROL,
    Finding,
    OriginTool,
    ParseStatus,
    Role,
    Severity,
    finding_id,
)
from codestrata.db import Index
from codestrata.ingest.anchors import Anchors
from codestrata.ingest.git_history import Coverage, history_coverage
from codestrata.ingest.traverse import PARSED_LANGUAGES, decode, read_file
from codestrata.rules.model import (
    Catalog,
    Condition,
    Rule,
    SettingCheck,
    Signal,
    SiteCheck,
    TextCheck,
    load_catalog,
)
from codestrata.rules.settings import (
    SKIPPED_FILES,
    Family,
    Setting,
    ValueKind,
    family,
    holds_password,
    is_credential,
    mask_line,
    read_settings,
    secret_kind,
    value_kind,
)
from codestrata.rules.sites import KINDS, CodeSites, Site

_MAX_SHOWN = 200
# A longer value is no setting that a rule is about.
_MAX_VALUE = 4_000
_SEVERITIES = list(Severity)
# With a zero byte in it, such a file was not checked for credentials.
_SHOULD_BE_TEXT = re.compile(r"(?i)\.(?:adoc|csv|key|log|markdown|md|mdx|pem|rst|txt)$")
_SKIPPED_ROLES = (Role.VENDOR, Role.GENERATED)
# The whole statement for each measure, so that no text from a rule gets into one.
_MEASURES = {
    measure: f"SELECT s.id, s.qualname, s.path, f.role, s.line_start, s.line_end, {column} "
    f"FROM symbols s JOIN files f USING (path) WHERE s.kind IN (?, ?) AND {column} > ? "
    "ORDER BY s.id"
    for measure, column in (
        ("cyclomatic", "cyclomatic"),
        ("nesting_depth", "nesting_depth"),
        ("params", "params"),
        ("lines", "line_end - line_start + 1"),
    )
}
_LANGUAGES_WITH_SHORT_NAMES = frozenset({"csharp", "java", "php"})


class Outcome(StrEnum):
    CHECKED = "checked"
    PARTIAL = "partial"
    NOT_CHECKED = "not_checked"


@dataclass(frozen=True)
class RuleResult:
    rule: Rule
    outcome: Outcome
    findings: int
    reason: str = ""
    missed: int = 0  # files that could not be read or parsed completely
    # How many files, packages or settings it could look at. With 0, "no findings" says nothing.
    looked_at: int = 0


@dataclass(frozen=True)
class RuleReport:
    results: tuple[RuleResult, ...]
    ruleset_digest: str
    licenses: Licenses
    # Where a credential was found. The value itself is not in here.
    secrets: tuple[tuple[str, int], ...]
    # Lists of packages that could not be read completely.
    unread_manifests: tuple[str, ...] = ()


@dataclass(frozen=True)
class _File:
    path: str
    role: Role
    language: str | None
    text: str
    content: bytes


@dataclass(frozen=True)
class _Match:
    """A place where a rule applies, before it becomes a finding."""

    rule: Rule
    path: str
    role: Role
    line: int | None
    line_end: int | None = None
    # What names the finding when it is not the text of a line.
    subject: str | None = None
    symbol: str | None = None
    values: Mapping[str, str] = field(default_factory=dict)


def evaluate_rules(
    root: Path,
    index: Index,
    config: Config,
    *,
    catalog: Catalog | None = None,
    is_part: bool = False,
    installed: Sequence[Path] = (),
    keep_licenses: bool = False,
) -> RuleReport:
    """Run all rules and replace their findings in the index.

    With `is_part`, the index has only some files of a repository. Then the rules that need the
    others are not checked. `installed` and `keep_licenses` are for `read_supply_chain`.
    """

    catalog = catalog or load_catalog()
    policy = config.policy
    supply_chain = read_supply_chain(
        root,
        index,
        disallowed_licenses=policy.disallowed_licenses,
        installed=installed,
        keep_licenses=keep_licenses,
    )
    licenses = supply_chain.licenses
    harness = read_harness(root, index)
    looked: dict[str, int] = {}
    signal_names = [rule.signal for rule in catalog.rules if rule.signal]
    signals = [
        *supply_chain.signals,
        *harness.signals,
        *([] if is_part else read_structure(root, index, layers=policy.layers, looked=looked)),
    ]
    if is_part:
        signals = [signal for signal in signals if _is_about_one_file(signal.name)]
    run = _Run(root, index, config, catalog)
    matches = [*run.signals(signals), *run.measures(), *run.files()]
    findings: dict[str, Finding] = {}
    for finding in run.findings(matches):
        known = findings.get(finding.id)
        # Two matches in one line are one finding.
        if known is None or _rank(finding) < _rank(known):
            findings[finding.id] = finding
    index.replace_rule_findings(findings.values())
    index.set_meta({"ruleset_digest": catalog.digest})

    unread = int(index.get_meta("unread_paths") or 0)
    looked |= {
        name: harness.looked_at(name) for name in signal_names if name.startswith("harness-")
    }
    looked |= dict.fromkeys(
        (name for name in signal_names if name.startswith(("dependency-", "license-"))),
        index.dependency_count(),
    )
    reasons = _reasons(config, index, bool(licenses.known or licenses.not_on_list))
    counts = Counter(finding.rule_id for finding in findings.values())
    results = []
    for rule in catalog.rules:
        outcome, reason, missed = Outcome.CHECKED, "", 0
        if rule.same_as:
            outcome, reason = Outcome.NOT_CHECKED, f"{rule.same_as} finds the same"
        elif is_part and rule.signal and not _is_about_one_file(rule.signal):
            outcome, reason = Outcome.NOT_CHECKED, "only the changed files were read"
        elif why := rule.unavailable or reasons.get(rule.signal or ""):
            outcome, reason = Outcome.NOT_CHECKED, why
        elif missed := run.missed(rule, len(supply_chain.unread), len(harness.unread)):
            outcome = Outcome.PARTIAL
            reason = f"files that could not be read or parsed completely: {missed}"
        elif rule.signal == "license-disallowed" and (
            names := unlisted(policy.disallowed_licenses)
        ):
            outcome = Outcome.PARTIAL
            reason = f"on the SPDX list, there is no license for {', '.join(names)}"
        elif rule.signal == "license-disallowed" and licenses.known < licenses.packages:
            outcome = Outcome.PARTIAL
            reason = f"packages without a known license: {licenses.packages - licenses.known}"
        elif unread:
            outcome, reason = Outcome.PARTIAL, f"paths that could not be read: {unread}"
        elif config.ingest.exclude:
            outcome, reason = Outcome.PARTIAL, "the configuration excludes files"
        results.append(
            RuleResult(rule, outcome, counts[rule.id], reason, missed, run.looked_at(rule, looked))
        )
    of_secrets = {rule.id for rule in catalog.rules if rule.is_secret}
    secrets = {
        (f.path, f.line_start)
        for f in findings.values()
        if f.line_start and f.rule_id in of_secrets
    }
    return RuleReport(
        tuple(results), catalog.digest, licenses, tuple(sorted(secrets)), supply_chain.unread
    )


def _rank(finding: Finding) -> tuple[int, int, str]:
    return _SEVERITIES.index(finding.severity), finding.line_start or 0, finding.message


def _is_about_one_file(signal: str) -> bool:
    return signal == "license-disallowed" or (
        signal.startswith("harness-") and signal != "harness-missing-instructions"
    )


def _reasons(config: Config, index: Index, has_licenses: bool) -> dict[str, str]:
    """Why a signal cannot come up in this repository."""

    reasons = {}
    if not config.policy.layers:
        reasons["layer-direction"] = "no layers are declared in codestrata.toml"
    if not config.policy.disallowed_licenses:
        reasons["license-disallowed"] = "no disallowed licenses are declared in codestrata.toml"
    elif not has_licenses:
        reasons["license-disallowed"] = "no lock file or installed package names a license"
    if history_coverage(index) is Coverage.MISSING:
        reasons["hotspot"] = "there is no Git history"
    return reasons


class _Run:
    def __init__(self, root: Path, index: Index, config: Config, catalog: Catalog) -> None:
        self._root = root
        self._index = index
        self._config = config.ingest
        self._rules = catalog.rules
        self._anchors = Anchors(root, index, config.ingest.max_file_bytes)
        # The files by what was missed in them: a language, or the text and settings.
        self._missed: dict[tuple[str, Role], set[str]] = defaultdict(set)
        # The files that each rule could look at, and all production files with a syntax tree.
        self._looked: Counter[str] = Counter()
        self._parsed = 0

    def missed(self, rule: Rule, manifests: int, harness: int) -> int:
        """How many files a rule should have checked but could not, at least in part."""

        if rule.signal and rule.signal.startswith(("dependency-", "license-")):
            return manifests
        if rule.signal and rule.signal.startswith("harness-"):
            return harness
        languages: set[str] = set(rule.languages)
        if rule.measure or rule.signal:
            languages = set(PARSED_LANGUAGES)
        if rule.text or rule.settings:
            languages.add("")
        paths: set[str] = set()
        for (language, role), missed in self._missed.items():
            if _severity(rule, role) and (language in languages or (language and rule.text)):
                paths |= missed
        return len(paths)

    def looked_at(self, rule: Rule, signals: Mapping[str, int]) -> int:
        """How much there was for the rule. `signals` has it for those that count for themselves."""

        if rule.signal and rule.signal in signals:
            return signals[rule.signal]
        if rule.measure or rule.signal:
            return self._parsed
        return self._looked[rule.id]

    # --- Matches

    def signals(self, signals: Iterable[Signal]) -> Iterator[_Match]:
        rules = {rule.signal: rule for rule in self._rules if rule.signal}
        for signal in signals:
            # A signal without a rule is a mistake in the catalog.
            rule = rules[signal.name]
            yield _Match(
                rule,
                signal.path,
                rule.roles[0],
                signal.line,
                subject=None
                if signal.is_about_line and signal.line
                else json.dumps(["signal", signal.subject], ensure_ascii=False),
                values=signal.values,
            )

    def measures(self) -> Iterator[_Match]:
        for rule in self._rules:
            if rule.measure is None:
                continue
            kinds = ("class", "class") if rule.measure.of == "class" else ("function", "method")
            rows = self._index.connection.execute(
                _MEASURES[rule.measure.measure], (*kinds, rule.measure.above)
            )
            for identifier, name, path, role, start, end, value in rows:
                values = {"name": name, "value": str(value), "limit": str(rule.measure.above)}
                yield _Match(rule, path, Role(role), start, end, identifier, identifier, values)

    def files(self) -> Iterator[_Match]:
        rows = self._index.connection.execute(
            "SELECT path, role, language, parse_status, sha256 FROM files "
            "WHERE role NOT IN (?, ?) ORDER BY path",
            _SKIPPED_ROLES,
        ).fetchall()
        for path, role_name, language, status, digest in rows:
            role = Role(role_name)
            content = read_file(self._root / path, self._config.max_file_bytes) if digest else None
            text = "" if content is None else decode(content)
            is_readable = content is not None and "\0" not in text
            is_config = role is Role.CONFIG and not SKIPPED_FILES.search(path)
            if (
                content is None
                or (language and status in {ParseStatus.UNKNOWN, ParseStatus.PARTIAL})
                or (not is_readable and language)
            ):
                self._missed[language or "", role].add(path)
            if not is_readable and (is_config or _SHOULD_BE_TEXT.search(path)):
                self._missed["", role].add(path)
            if content is None or not is_readable:
                continue
            file = _File(path, role, language, text, content)
            is_parsed = status in {ParseStatus.OK, ParseStatus.PARTIAL}
            self._parsed += is_parsed and role is Role.PROD
            self._looked.update(
                rule.id
                for rule in self._rules
                if (rule.text or (is_parsed and language in rule.languages))
                and _severity(rule, role)
                and (language in rule.languages or any(_fits(c.files, path) for c in rule.text))
            )
            yield from self._text(file)
            if is_config:
                yield from self._settings(file)
            if is_parsed:
                try:
                    yield from list(self._sites(file))
                except (TimeoutError, RecursionError, ValueError):
                    self._missed[language or "", role].add(path)

    def _text(self, file: _File) -> Iterator[_Match]:
        lines: list[str] | None = None
        for rule in self._rules:
            if not rule.text or not _severity(rule, file.role):
                continue
            for check in rule.text:
                pattern = _multiline(check.line)
                if not _fits(check.files, file.path) or not pattern.search(file.text):
                    continue
                lines = lines or [line.rstrip("\r") for line in file.text.split("\n")]
                for number in _lines_of(check, lines):
                    yield _Match(rule, file.path, file.role, number)

    def _settings(self, file: _File) -> Iterator[_Match]:
        rules = [rule for rule in self._rules if rule.settings and _severity(rule, file.role)]
        settings, is_cut = read_settings(file.path, file.text)
        if is_cut:
            self._missed["", file.role].add(file.path)
        # A rule for some files looks at all of them, and any other one only at its own settings.
        about = {
            rule.id
            for rule in rules
            for check in rule.settings
            if settings and check.files and _fits(check.files, file.path)
        }
        for setting in settings:
            if len(setting.value) > _MAX_VALUE:
                self._missed["", file.role].add(file.path)
                setting = replace(setting, value=setting.value[:_MAX_VALUE])
            found = Family.SECRET if holds_password(setting.value) else family(setting.key)
            for rule in rules:
                if not any(_is_about(check, setting, found, file) for check in rule.settings):
                    continue
                about.add(rule.id)
                if any(_fits_setting(check, setting, found, file) for check in rule.settings):
                    values = {"key": setting.key, "value": setting.value[:_MAX_SHOWN]}
                    if rule.is_secret:
                        del values["value"]
                    yield _Match(rule, file.path, file.role, setting.line, values=values)
        self._looked.update(about)

    def _sites(self, file: _File) -> Iterator[_Match]:
        lower = file.text.lower()
        checks = [
            (rule, check)
            for rule in self._rules
            if _severity(rule, file.role)
            for check in rule.sites
            if file.language in check.languages
            and any(word in lower for word in _words(check))
            and _fits(check.file_has, file.text)
        ]
        if not checks or file.language is None:
            return
        deadline = time.monotonic() + self._config.parse_timeout_seconds
        code = CodeSites(file.path, file.language, file.content, self._config.parse_timeout_seconds)
        names = _Names(self._index, file.path, file.language)
        by_kind: dict[str, list[tuple[Rule, SiteCheck, re.Pattern[str]]]] = defaultdict(list)
        for rule, check in checks:
            # A comment with the word must not switch a rule off.
            if (
                check.file_lacks
                and re.search(check.file_lacks, file.text)
                and re.search(check.file_lacks, code.code())
            ):
                continue
            for kind in KINDS:
                if patterns := getattr(check, kind):
                    pattern = _names_pattern(patterns, file.language == "php")
                    by_kind[kind].append((rule, check, pattern))
        for site in code.sites:
            if time.monotonic() > deadline:
                raise TimeoutError
            candidates = by_kind.get(site.kind)
            if not candidates:
                continue
            full = names.full(site)
            for rule, check, pattern in candidates:
                if (
                    full is not None
                    and pattern.fullmatch(full)
                    and all(_holds(condition, site, code) for condition in check.where)
                ):
                    # The end of the name, because an argument before it can be a credential.
                    end = re.search(r"\w[\w.]*$", full)
                    values = {"name": end[0] if end else _clean(full)[:_MAX_SHOWN]}
                    # With all lines of a long call, its first one is enough to find it.
                    yield _Match(
                        rule, file.path, file.role, site.line, site.line_end, values=values
                    )

    # --- Findings

    def findings(self, matches: list[_Match]) -> Iterator[Finding]:
        places = {(match.rule.id, match.path, match.line) for match in matches}
        secrets = {(match.path, match.line) for match in matches if match.rule.is_secret}
        done = set()
        for match in matches:
            rule = match.rule
            # A line of a bundle can have thousands of matches.
            place = (rule.id, match.path, match.line, match.subject)
            if place in done:
                continue
            done.add(place)
            severity = _severity(rule, match.role)
            if severity is None:
                continue
            if any((other, match.path, match.line) in places for other in rule.yields_to):
                continue
            line = match.line
            subject = match.subject
            if subject is None and line:
                subject = self._anchors.subject(
                    match.path, line, is_secret=(match.path, line) in secrets, end=match.line_end
                )
            is_shown = line and (match.path, line) not in secrets and match.symbol is None
            text = self._anchors.shown(match.path, line) if line and is_shown else None
            yield Finding(
                id=finding_id(rule.id, OriginTool.CODESTRATA, match.path, subject),
                rule_id=rule.id,
                evidence_class=rule.evidence,
                category=rule.category,
                severity=severity,
                confidence=rule.confidence,
                path=match.path,
                line_start=line,
                line_end=match.line_end or line,
                symbol_id=match.symbol
                or (self._anchors.symbol(match.path, line) if line else None),
                message=_fill(rule.message, match.values),
                evidence_masked=text,
                control_tags=rule.controls,
            )


def _severity(rule: Rule, role: Role) -> Severity | None:
    """The severity in a file with this role, or None if the rule is not for it."""

    if role in rule.roles:
        return rule.severity
    return rule.test_severity if role is Role.TEST else None


def _clean(text: str) -> str:
    # Masking comes first, because a part of a credential no longer looks like one.
    return CONTROL.sub("?", mask_line(text))


def _fill(message: str, values: Mapping[str, str]) -> str:
    # Not `str.format`, which could read attributes, and values come from the repository.
    return re.sub(r"\{(\w+)\}", lambda match: _clean(values[match[1]]), message)


def _fits(pattern: str | None, text: str) -> bool:
    return pattern is None or re.search(pattern, text) is not None


@cache
def _multiline(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.MULTILINE)


def _lines_of(check: TextCheck, lines: list[str]) -> Iterator[int]:
    for number, line in enumerate(lines, start=1):
        found = (match[0] for match in re.finditer(check.line, line))
        if not any(not (check.lacks and re.search(check.lacks, text)) for text in found):
            continue
        following = lines[number][:_MAX_SHOWN] if number < len(lines) else ""
        if _fits(check.next_line, following):
            yield number


# --- Settings


def _is_about(check: SettingCheck, setting: Setting, found: Family | None, file: _File) -> bool:
    """Whether a rule asks for this setting, whatever its value is."""

    if check.family is not None and found is not check.family:
        return False
    return _fits(check.files, file.path) and _fits(check.key, setting.key)


def _fits_setting(check: SettingCheck, setting: Setting, found: Family | None, file: _File) -> bool:
    if not _is_about(check, setting, found, file):
        return False
    if check.value:
        kind: ValueKind | None = value_kind(setting.value)
        if check.family is Family.SECRET:
            kind = secret_kind(setting.value, setting.key)
        if kind not in check.value:
            return False
    return (
        _fits(check.matches, setting.value)
        and not (check.lacks and re.search(check.lacks, setting.value))
        and _fits(check.file_has, file.text)
    )


# --- Sites in code


@cache
def _words(check: SiteCheck) -> tuple[str, ...]:
    """A word of each name, so that most files need no second parse."""

    words = {
        max(re.findall(r"\w+", name) or [""], key=len) if name.endswith("*") else _last_word(name)
        for kind in KINDS
        for name in getattr(check, kind)
    }
    if check.include:
        words = {"include", "require"}
    return tuple(sorted(word.lower() for word in check.words or words))


def _last_word(name: str) -> str:
    words = re.findall(r"\w+", name)
    return words[-1] if words else ""


@cache
def _names_pattern(names: tuple[str, ...], ignore_case: bool) -> re.Pattern[str]:
    parts = "|".join(re.escape(name).replace(r"\*", ".*") for name in names)
    return re.compile(parts, re.IGNORECASE if ignore_case else 0)


class _Names:
    """What names mean in a file, from its imports and definitions."""

    def __init__(self, index: Index, path: str, language: str) -> None:
        self._aliases: dict[str, str] = {}
        self._defined: set[str] = set()
        rows = index.connection.execute(
            "SELECT name FROM symbols WHERE path = ? AND kind IN ('function', 'class')", (path,)
        )
        self._defined = {str(name) for (name,) in rows}
        # Java, C# and PHP rules use the name of the class alone.
        if language in _LANGUAGES_WITH_SHORT_NAMES:
            return
        for name, module, alias in index.connection.execute(
            "SELECT name, qualifier, alias FROM refs WHERE path = ? AND kind = 'import' "
            "AND alias IS NOT NULL AND alias != '*' AND qualifier IS NOT NULL ORDER BY ord",
            (path,),
        ):
            module = module.removeprefix("node:")
            full = module if name in {"*", "default"} else f"{module}.{name}"
            self._aliases[alias] = full

    def full(self, site: Site) -> str | None:
        """The name with its module. None for a function of this file."""

        parts = site.name.split(".")
        for length in range(len(parts), 0, -1):
            if known := self._aliases.get(".".join(parts[:length])):
                return ".".join([known, *parts[length:]])
        if len(parts) == 1 and site.kind in {"call", "new"} and parts[0] in self._defined:
            return None
        return site.name


def _holds(condition: Condition, site: Site, code: CodeSites) -> bool:
    if condition.argument == "any":
        return _fits(condition.matches, _arguments(site, code.text)) and not (
            condition.lacks
            and re.search(condition.lacks, _arguments(site, code.text))
            and re.search(condition.lacks, _arguments(site, code.code))
        )
    node: Node | None = (
        site.value if condition.argument == "value" else code.argument(site, condition.argument)
    )
    if node is None:
        return condition.not_class is not None
    if condition.form is not None and not code.has_form(node, condition.form, site.line):
        return False
    origin = code.origin(node, site.line)
    if condition.not_class and code.is_class_like(origin, condition.not_class):
        return False
    if condition.is_secret:
        value = code.literal(node)
        if value is None or not is_credential(value):
            return False
    return _fits(condition.matches, code.text(origin)) and not (
        condition.lacks
        and re.search(condition.lacks, code.text(origin))
        and re.search(condition.lacks, code.code(origin))
    )


def _arguments(site: Site, text: Callable[[Node], str]) -> str:
    texts = [text(node) for node in (*site.positional, *site.named.values())]
    return "\n".join(texts + [f"{name}={text(node)}" for name, node in site.named.items()])
