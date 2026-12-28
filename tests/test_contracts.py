from __future__ import annotations

import time
from typing import Any

import pytest
from pydantic import ValidationError

from codestrata.contracts import (
    MAX_EXCEPTION_SECONDS,
    Contract,
    Edge,
    ExceptionRecord,
    FileFacts,
    FileRecord,
    Finding,
    Reference,
    Symbol,
    Verdict,
    mask_secrets,
    symbol_id,
)

SHA = "a" * 64
# Built in parts so that secret scanners do not flag this file.
AWS_KEY = "AKIA" + "Q" * 16
FILE: dict[str, Any] = {
    "path": "src/a.py",
    "sha256": SHA,
    "language": "python",
    "role": "prod",
    "loc": 3,
    "nloc": 2,
    "parse_status": "ok",
}
SYMBOL: dict[str, Any] = {
    "id": "src/a.py::A.run",
    "path": "src/a.py",
    "kind": "method",
    "name": "run",
    "qualname": "A.run",
    "line_start": 1,
    "line_end": 2,
}
REFERENCE: dict[str, Any] = {
    "path": "src/a.py",
    "ord": 0,
    "src_id": "src/a.py",
    "kind": "import",
    "name": "*",
    "qualifier": "os",
    "alias": "os",
    "line": 1,
}
EDGE: dict[str, Any] = {"src_id": "a", "dst_id": "b", "kind": "call", "resolution": "exact"}
FINDING: dict[str, Any] = {
    "id": "f1",
    "rule_id": "r1",
    "category": "security",
    "severity": "high",
    "confidence": "low",
    "path": "src/a.py",
    "message": "bad",
    "control_tags": ["SSDF:PW.7", "CWE-89"],
}
EXCEPTION: dict[str, Any] = {
    "id": "e1",
    "finding_id": "f1",
    "status": "approved",
    "reason": "accepted_risk",
    "rationale": "Internal tool",
    "approver": "reviewer",
    "approved_at": 1000,
    "expires_at": 1000 + MAX_EXCEPTION_SECONDS,
}
VERDICT: dict[str, Any] = {
    "snapshot_id": "s1",
    "framework": "SSDF",
    "control_id": "PW.7",
    "verdict": "VERIFIED_PASS",
    "evidence_count": 1,
}
ALL: list[tuple[type[Contract], dict[str, Any]]] = [
    (FileRecord, FILE),
    (Symbol, SYMBOL),
    (Reference, REFERENCE),
    (Edge, EDGE),
    (Finding, FINDING),
    (ExceptionRecord, EXCEPTION),
    (Verdict, VERDICT),
    (FileFacts, {"file": FILE, "symbols": [SYMBOL], "references": [REFERENCE]}),
]


@pytest.mark.parametrize(("model", "data"), ALL)
def test_json_round_trip_is_stable(model: type[Contract], data: dict[str, Any]) -> None:
    item = model.model_validate(data)
    text = item.model_dump_json()
    assert model.model_validate_json(text) == item
    assert model.model_validate_json(text).model_dump_json() == text


@pytest.mark.parametrize(("model", "data"), ALL)
def test_unknown_fields_and_mutation_are_refused(
    model: type[Contract], data: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError, match="extra"):
        model.model_validate({**data, "surprise": 1})
    item = model.model_validate(data)
    with pytest.raises(ValidationError, match="frozen"):
        setattr(item, next(iter(data)), "changed")


@pytest.mark.parametrize(
    ("model", "data", "change"),
    [
        (FileRecord, FILE, {"parse_status": "failed"}),
        (FileRecord, FILE, {"sha256": "abc"}),
        (FileRecord, FILE, {"sha256": ""}),
        (FileRecord, FILE, {"parse_status": "unsupported", "nloc": 0}),
        (FileRecord, FILE, {"parse_status": "unknown"}),
        (Symbol, SYMBOL, {"line_end": 0}),
        (Symbol, SYMBOL, {"line_start": 5}),
        (Symbol, SYMBOL, {"id": "src/b.py::A.run"}),
        (Symbol, SYMBOL, {"id": "src/a.py::A.run#1"}),
        (Symbol, SYMBOL, {"id": "src/a.py::A.run#02"}),
        (Edge, EDGE, {"resolution": "certain"}),
        (Edge, EDGE, {"dst_id": "unresolved:run"}),
        (Edge, EDGE, {"dst_id": "unresolved:run", "resolution": "config"}),
        (Reference, REFERENCE, {"kind": "call", "alias": "os"}),
        (Finding, FINDING, {"origin_tool": "other"}),
        (ExceptionRecord, EXCEPTION, {"expires_at": 1001 + MAX_EXCEPTION_SECONDS}),
        (ExceptionRecord, EXCEPTION, {"expires_at": 1000}),
        (ExceptionRecord, EXCEPTION, {"expires_at": None}),
        (ExceptionRecord, EXCEPTION, {"approver": None}),
        (ExceptionRecord, EXCEPTION, {"approver": " "}),
        (ExceptionRecord, EXCEPTION, {"approved_at": None}),
        (ExceptionRecord, EXCEPTION, {"rationale": " "}),
        (Verdict, VERDICT, {"evidence_count": 0}),
        (Verdict, VERDICT, {"verdict": "PASS"}),
    ],
)
def test_invalid_values_are_refused(
    model: type[Contract], data: dict[str, Any], change: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate({**data, **change})


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/etc/passwd",
        "../a.py",
        "a/../b.py",
        "./a.py",
        "a//b.py",
        "a\0b",
        "a\x1b[2J.py",
        "a\nb.py",
        "a\u202eyp.exe",
        "a.py::f",
        "a\u200fb.py",
        "external:os.py",
        "unresolved:x.py",
        "a\udcff.py",
        "..\\x",
        "C:/x",
        "C:\\x",
    ],
)
def test_paths_stay_inside_the_repository(path: str) -> None:
    with pytest.raises(ValidationError):
        FileRecord.model_validate({**FILE, "path": path})


def test_unparsed_files_are_valid_without_metrics() -> None:
    for change in (
        {"parse_status": "unsupported", "nloc": None},
        {"parse_status": "unknown", "nloc": None, "sha256": ""},
    ):
        record = FileRecord.model_validate({**FILE, **change})
        assert record.nloc is None
        with pytest.raises(ValidationError, match="cannot have facts"):
            FileFacts(file=record, symbols=(Symbol.model_validate(SYMBOL),))


def test_facts_must_belong_to_their_file() -> None:
    other = Reference.model_validate({**REFERENCE, "path": "src/b.py"})
    with pytest.raises(ValidationError, match="belong"):
        FileFacts(file=FileRecord.model_validate(FILE), references=(other,))


def test_overloads_get_numbered_ids() -> None:
    assert symbol_id("src/a.py", "A.run") == "src/a.py::A.run"
    numbered = symbol_id("src/a.py", "A.run", 12)
    assert Symbol.model_validate({**SYMBOL, "id": numbered}).id == "src/a.py::A.run#12"
    with pytest.raises(ValueError, match="starts at 1"):
        symbol_id("src/a.py", "A.run", 0)


def test_unresolved_and_external_edges() -> None:
    for resolution in ("heuristic", "dynamic"):
        Edge.model_validate({**EDGE, "dst_id": "unresolved:run", "resolution": resolution})
    Edge.model_validate({**EDGE, "dst_id": "external:os"})


def test_a_proposal_needs_no_approver() -> None:
    proposal = {**EXCEPTION, "status": "proposal", "approver": None, "approved_at": None}
    assert ExceptionRecord.model_validate({**proposal, "expires_at": None}).approver is None


PEM = "PRIVATE KEY"


@pytest.mark.parametrize(
    ("secret", "masked"),
    [
        (AWS_KEY, "AKIA****"),
        ("ghp_" + "a" * 36, "ghp_****"),
        ("sk-" + "a" * 40, "sk-****"),
        ("xoxb-" + "1" * 20, "xoxb-****"),
        ("AIza" + "b" * 35, "AIza****"),
        ("sk_live_" + "c" * 24, "sk_live_****"),
        ("eyJhbGciOi.eyJzdWIi.c2ln", "eyJ****"),
        ("Bearer abcdefgh12", "Bearer ****"),
        ("https://user:hunter2@host/x", "https://user:****@host/x"),
        ("password = 'correct horse'", "password = ****"),
        ('"db_password": "hunter2"', '"db_password": ****'),
        ("AWS_SECRET_ACCESS_KEY=abcd/efgh1234", "AWS_SECRET_ACCESS_KEY=****"),
        ("x_ghp_" + "a" * 36, "x_ghp_****"),
        (
            f"-----BEGIN RSA {PEM}-----\nabc\n-----END RSA {PEM}-----",
            f"-----BEGIN RSA {PEM}-----****",
        ),
        (f"-----BEGIN {PEM}-----\ncut off", f"-----BEGIN {PEM}-----****"),
        (f"-----BEGIN PGP {PEM} BLOCK-----\nabc", f"-----BEGIN PGP {PEM} BLOCK-----****"),
    ],
)
def test_secrets_are_masked_everywhere(secret: str, masked: str) -> None:
    assert mask_secrets(f"found: {secret}") == f"found: {masked}"
    assert mask_secrets(masked) == masked
    finding = Finding.model_validate({**FINDING, "message": secret, "evidence_masked": secret})
    assert finding.message == finding.evidence_masked == masked
    verdict = Verdict.model_validate({**VERDICT, "detail": secret})
    exception = ExceptionRecord.model_validate({**EXCEPTION, "rationale": secret})
    assert verdict.detail == exception.rationale == masked


@pytest.mark.parametrize(
    "text",
    [
        "AKIA is a prefix; sk-short; ghp_x; -----BEGIN CERTIFICATE-----",
        "token = get_token(request)",
        "password: this field is required",
        "https://example.com:8080/path and task-runner-configuration-file",
    ],
)
def test_ordinary_text_is_not_masked(text: str) -> None:
    assert mask_secrets(text) == text


@pytest.mark.parametrize(
    "piece",
    ["a", "a+", "a:", "token", "token ", "http://", "://a:", "eyJ", "eyJ-", "eyJ.", "bearer "]
    + ["password=", "password='", "-----BEGIN A", f"-----BEGIN {PEM}-----", "ghp_", "\n \t"],
)
def test_masking_hostile_text_is_fast(piece: str) -> None:
    text = piece * (200_000 // len(piece))
    start = time.process_time()
    mask_secrets(text)
    assert time.process_time() - start < 2


@pytest.mark.parametrize(
    ("start", "end", "is_valid"),
    [(3, 3, True), (3, 9, True), (None, None, True), (3, None, True), (9, 3, False)],
)
def test_finding_lines_are_ordered(start: int | None, end: int | None, is_valid: bool) -> None:
    fields: dict[str, Any] = {
        "id": "f",
        "rule_id": "r",
        "category": "security",
        "severity": "high",
        "confidence": "high",
        "path": "a.py",
        "line_start": start,
        "line_end": end,
        "message": "m",
    }
    if is_valid:
        assert Finding(**fields).line_end == end
    else:
        with pytest.raises(ValidationError, match="line_end is before line_start"):
            Finding(**fields)
