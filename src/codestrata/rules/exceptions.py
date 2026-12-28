"""Exceptions for findings, from `.codestrata/exceptions.yaml` and nowhere else.

A person approves each one, for one finding and at most 365 days. An agent can only propose, and a
proposal changes nothing. Comments in code and texts of pull requests are never read for this.
Everything that is not clearly valid leaves its finding open.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from codestrata.contracts import (
    CONTROL,
    ExceptionReason,
    ExceptionRecord,
    ExceptionStatus,
    FindingStatus,
    mask_secrets,
)
from codestrata.db import INDEX_DIRECTORY, Index
from codestrata.ingest.traverse import decode, read_file
from codestrata.reporting import write_file

FILE_NAME = f"{INDEX_DIRECTORY}/exceptions.yaml"
HEADER = """\
# Exceptions for findings of CodeStrata. Each one covers one finding and ends on its date.
# Agents may add a proposal: `codestrata exception propose`.
# Only a person may approve one: `codestrata exception approve`.
"""
MAX_DAYS = 365
_DAY = 24 * 60 * 60
_MAX_BYTES = 1024 * 1024
_MAX_TEXT = 2_000
_TIMES = ("approved_at", "expires_at")
# An approval needs the name of a person. This stops an honest mistake and not a forged name, which
# only a review of the file can find.
_AGENT = re.compile(
    r"(?i)\[bot\]|\b(?:bot|agent|assistant|claude|codex|copilot|cursor|devin|gemini|chatgpt|gpt|"
    r"github-actions|dependabot|renovate)\b"
)


class ExceptionFileError(ValueError):
    """The file is broken, or a change to it is not allowed."""


@dataclass(frozen=True)
class Entry:
    """A record, and what it says about its finding for the people who read the file."""

    record: ExceptionRecord
    rule_id: str = ""
    path: str | None = None


@dataclass(frozen=True)
class ExceptionFile:
    entries: tuple[Entry, ...] = ()
    # What is wrong, in words. An entry that is named here has no effect.
    problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExceptionReport:
    entries: tuple[Entry, ...]
    problems: tuple[str, ...]
    expired: tuple[str, ...]
    # Entries whose finding this run did not have. It was fixed, its code changed, or the tool that
    # found it was not imported again.
    unused: tuple[str, ...]
    # The entry that excepts each finding.
    applied: Mapping[str, str] = field(default_factory=dict)


# --- Reading


class _Loader(yaml.BaseLoader):
    """Every value stays a text. No anchors, which can grow in memory, and no repeated keys."""

    # `Any`, because the types of PyYAML changed their mind about None on 2026-12-23.
    def compose_node(self, parent: yaml.Node | None, index: Any) -> Any:
        event = self.peek_event()  # type: ignore[no-untyped-call]
        if getattr(event, "anchor", None) is not None:
            raise yaml.YAMLError("anchors and aliases are not allowed")
        return super().compose_node(parent, index)

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        if not all(isinstance(key, yaml.ScalarNode) for key, _ in node.value):
            raise yaml.YAMLError("a key must be a text")
        keys = Counter(key.value for key, _ in node.value)
        if repeated := [str(key) for key, number in keys.items() if number > 1]:
            raise yaml.YAMLError(f"the key {_shown(repeated[0])} is there twice")
        return super().construct_mapping(node, deep=deep)

    def construct_scalar(self, node: Any) -> Any:
        is_empty = node.style is None and node.value in {"null", "~"}
        return "" if is_empty else super().construct_scalar(node)


def _shown(text: str) -> str:
    text = text.encode("utf-8", "replace").decode()
    return CONTROL.sub("?", mask_secrets(text[:_MAX_TEXT]))[:200]


def read_exceptions(root: Path, now: int) -> ExceptionFile:
    """The valid entries of the file, and what is wrong with the others."""

    path = root / FILE_NAME
    if not os.path.lexists(path):
        return ExceptionFile()
    # Not through a link, which could point to a file outside the repository.
    content = None if path.parent.is_symlink() else read_file(path, _MAX_BYTES)
    if content is None:
        return _broken("it is not a regular file of at most 1 MB")
    return _parse(decode(content), now)


def _parse(text: str, now: int) -> ExceptionFile:
    try:
        data = yaml.load(text, Loader=_Loader)  # noqa: S506  only texts, lists and maps
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError) as error:
        mark = getattr(error, "problem_mark", None)
        reason = getattr(error, "problem", None) or str(error)
        return _broken(_shown(reason) + (f" in line {mark.line + 1}" if mark else ""))
    if data in (None, ""):
        return ExceptionFile()
    items = data.get("exceptions") if isinstance(data, dict) else None
    if not isinstance(data, dict) or data.keys() != {"exceptions"}:
        return _broken("it must have one key, `exceptions`")
    if items in (None, "", []):
        return ExceptionFile()
    if not isinstance(items, list):
        return _broken("`exceptions` must be a list")
    entries = []
    problems = []
    for number, item in enumerate(items, start=1):
        try:
            entries.append(_entry(item, now))
        except (ValueError, OverflowError) as error:
            name = _shown(str(item.get("id"))) if isinstance(item, dict) else ""
            problems.append(f"entry {number} {name}".strip() + f": {_reason(error)}")
    # With one id twice, nobody can say which entry was approved.
    uses = Counter(entry.record.id for entry in entries)
    for identifier in sorted(key for key, number in uses.items() if number > 1):
        problems.append(f"{identifier}: the id is there twice")
    kept = tuple(entry for entry in entries if uses[entry.record.id] == 1)
    return ExceptionFile(kept, tuple(problems))


def _broken(reason: str) -> ExceptionFile:
    return ExceptionFile(problems=(f"{FILE_NAME} has no effect: {reason}",))


def _reason(error: Exception) -> str:
    # The text of Pydantic has the input in it.
    if isinstance(error, ValidationError):
        first = error.errors(include_url=False, include_input=False)[0]
        place = ".".join(str(part) for part in first["loc"])
        return _shown(f"{place} {first['msg']}".strip())
    return _shown(str(error))


def _entry(item: object, now: int) -> Entry:
    if not isinstance(item, dict):
        raise ValueError("it is no list of keys and values")
    values: dict[str, Any] = {}
    for key, value in item.items():
        if not isinstance(key, str) or not isinstance(value, str) or len(value) > _MAX_TEXT:
            raise ValueError(f"{_shown(str(key))} must be a text of at most {_MAX_TEXT} characters")
        if value:
            values[key] = _seconds(value) if key in _TIMES else value
    values["rationale"] = CONTROL.sub(" ", values.get("rationale", ""))
    rule_id, path = values.pop("rule_id", ""), values.pop("path", None)
    record = ExceptionRecord.model_validate(values)
    if any(CONTROL.search(text) for text in (record.id, record.finding_id, record.approver or "")):
        raise ValueError("an id or a name has control characters")
    if record.commit_sha and not re.fullmatch(r"[0-9a-f]{7,64}", record.commit_sha):
        raise ValueError("commit_sha is no commit")
    names = (record.id, record.finding_id, record.approver, rule_id, path)
    if any(mask_secrets(name) != name for name in names if name):
        raise ValueError("an id, a name or the path looks like a credential")
    if record.status is ExceptionStatus.APPROVED:
        if _AGENT.search(record.approver or ""):
            raise ValueError("the approver is not a person")
        # A later date would stretch the 365 days. One day is for the time zones.
        if (record.approved_at or 0) > now + _DAY:
            raise ValueError("approved_at is in the future")
    return Entry(record, rule_id, path)


def _seconds(text: str) -> int:
    try:
        time = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{_shown(text)} is no date such as 2026-12-31") from None
    if not 2000 <= time.year < 2200:
        raise ValueError(f"{_shown(text)} is no date of this time")
    return int((time if time.tzinfo else time.replace(tzinfo=UTC)).timestamp())


# --- Applying


def apply_exceptions(root: Path, index: Index, now: int) -> ExceptionReport:
    """Give each finding the status that its exceptions allow. A stale finding stays stale."""

    file = read_exceptions(root, now)
    problems = list(file.problems)
    findings = {
        str(identifier): (str(rule), path, status)
        for identifier, rule, path, status in index.connection.execute(
            "SELECT id, rule_id, path, status FROM findings"
        )
    }
    valid: dict[str, list[ExceptionRecord]] = defaultdict(list)
    unused = []
    for entry in file.entries:
        record = entry.record
        found = findings.get(record.finding_id)
        if found is None:
            unused.append(record.id)
        # People judge an entry by these, so they must be true.
        elif (entry.rule_id and entry.rule_id != found[0]) or (
            entry.path and entry.path != found[1]
        ):
            problems.append(f"{record.id}: rule_id or path is not that of its finding")
        elif found[2] != FindingStatus.STALE:
            valid[record.finding_id].append(record)
    statuses = {}
    applied = {}
    expired = []
    for identifier, records in valid.items():
        kinds = {status_at(record, now) for record in records}
        if ExceptionStatus.REJECTED in kinds:
            if ExceptionStatus.APPROVED in kinds:
                problems.append(
                    f"{records[0].finding_id}: both approved and rejected, so it is open"
                )
        elif ExceptionStatus.APPROVED in kinds:
            statuses[identifier] = FindingStatus.EXCEPTED
            applied[identifier] = next(
                r.id for r in records if status_at(r, now) is ExceptionStatus.APPROVED
            )
        elif ExceptionStatus.EXPIRED in kinds:
            statuses[identifier] = FindingStatus.EXPIRED_EXCEPTION
            expired += [r.id for r in records if status_at(r, now) is ExceptionStatus.EXPIRED]
        else:
            statuses[identifier] = FindingStatus.PROPOSAL
    index.replace_exceptions([entry.record for entry in file.entries], statuses)
    return ExceptionReport(
        file.entries, tuple(problems), tuple(sorted(expired)), tuple(unused), applied
    )


def status_at(record: ExceptionRecord, now: int) -> ExceptionStatus:
    """An approval ends by itself."""

    if record.status is ExceptionStatus.APPROVED and (record.expires_at or 0) <= now:
        return ExceptionStatus.EXPIRED
    return record.status


# --- Changing the file


def propose(
    root: Path, index: Index, finding_id: str, reason: ExceptionReason, rationale: str, now: int
) -> Entry:
    """Add a proposal for a person to decide. The finding stays open."""

    entries = _editable(root, now)
    row = index.connection.execute(
        "SELECT rule_id, path, status FROM findings WHERE id = ?", (finding_id,)
    ).fetchone()
    if row is None:
        raise ExceptionFileError(f"there is no finding {_shown(finding_id)}")
    if row[2] == FindingStatus.STALE:
        raise ExceptionFileError("the finding is stale: run the tool again on the present code")
    known = [entry.record for entry in entries if entry.record.finding_id == finding_id]
    for record in known:
        if (status := status_at(record, now)) is not ExceptionStatus.EXPIRED:
            raise ExceptionFileError(f"{record.id} for this finding is already there: {status}")
    base = "ex-" + hashlib.sha256(finding_id.encode()).hexdigest()[:12]
    used = {entry.record.id for entry in entries}
    names = (f"{base}-{number}" for number in count(2))
    identifier = base if base not in used else next(name for name in names if name not in used)
    try:
        record = ExceptionRecord(
            id=identifier,
            finding_id=finding_id,
            status=ExceptionStatus.PROPOSAL,
            reason=reason,
            rationale=_long(rationale),
        )
    except ValidationError as error:
        raise ExceptionFileError(_reason(error)) from None
    entry = Entry(record, row[0], row[1])
    _write(root, [*entries, entry], now)
    return entry


def approve(
    root: Path, identifier: str, *, approver: str, days: int, commit_sha: str | None, now: int
) -> Entry:
    """Approve a proposal. The caller must have made sure that a person decided this."""

    entries = _editable(root, now)
    position = next((n for n, e in enumerate(entries) if e.record.id == identifier), None)
    if position is None:
        raise ExceptionFileError(f"there is no exception {_shown(identifier)}")
    old = entries[position]
    if old.record.status is not ExceptionStatus.PROPOSAL:
        raise ExceptionFileError(f"{old.record.id} is no proposal: {old.record.status}")
    if not 1 <= days <= MAX_DAYS:
        raise ExceptionFileError(f"an exception lasts from 1 to {MAX_DAYS} days")
    if not approver.strip() or CONTROL.search(approver) or _AGENT.search(approver):
        raise ExceptionFileError("the approver must be the name of a person")
    record = old.record.model_copy(
        update={
            "status": ExceptionStatus.APPROVED,
            "approver": approver.strip(),
            "approved_at": now,
            "expires_at": now + days * _DAY,
            "commit_sha": commit_sha,
        }
    )
    entries[position] = Entry(
        ExceptionRecord.model_validate(record.model_dump()), old.rule_id, old.path
    )
    _write(root, entries, now)
    return entries[position]


def _long(text: str) -> str:
    text = CONTROL.sub(" ", mask_secrets(text)).strip()
    if len(text) > _MAX_TEXT:
        raise ExceptionFileError(f"the rationale has more than {_MAX_TEXT} characters")
    return text


def _editable(root: Path, now: int) -> list[Entry]:
    file = read_exceptions(root, now)
    # Writing would drop what could not be read.
    if file.problems:
        raise ExceptionFileError(f"fix {FILE_NAME} first: {file.problems[0]}")
    return list(file.entries)


def _lines(entries: Sequence[Entry]) -> Iterator[dict[str, str]]:
    for entry in entries:
        record = entry.record.model_dump(mode="json", exclude_none=True)
        for key in _TIMES:
            if key in record:
                time = datetime.fromtimestamp(record[key], UTC)
                record[key] = time.isoformat().replace("+00:00", "Z")
        about = {"rule_id": entry.rule_id, "path": entry.path or ""}
        first = {key: record.pop(key) for key in ("id", "finding_id")}
        yield first | {key: value for key, value in about.items() if value} | record


def _write(root: Path, entries: Sequence[Entry], now: int) -> None:
    path = root / FILE_NAME
    text = HEADER + yaml.safe_dump(
        {"exceptions": list(_lines(entries))}, sort_keys=False, allow_unicode=True, width=100
    )
    if len(text.encode()) > _MAX_BYTES:
        raise ExceptionFileError(f"{FILE_NAME} would be larger than 1 MB")
    if _parse(text, now) != ExceptionFile(tuple(entries)):
        raise ExceptionFileError("the change would not be read back as it was written")
    path.parent.mkdir(exist_ok=True)
    if path.parent.is_symlink():
        raise ExceptionFileError(f"{INDEX_DIRECTORY} must not be a link")
    write_file(path, text.encode())
