"""Frozen data contracts shared by the engine and readers of `index.db`."""

from __future__ import annotations

import hashlib
import json
import re
from enum import StrEnum
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

EXTERNAL_PREFIX = "external:"
UNRESOLVED_PREFIX = "unresolved:"
DATASTORE_PREFIX = "datastore:"
# Stands for a name or receiver that is not a plain dotted name, as in `handlers[key]()`.
UNNAMED = "?"
# The body of a class without a name, in qualified names. As the receiver of a call, it means
# that the method can belong to that class or to what is around it.
UNNAMED_SCOPE = "<anonymous>"
MAX_EXCEPTION_SECONDS = 365 * 24 * 60 * 60

# Scanned text is untrusted, so every pattern must run in linear time: a repeat that can
# fail late is bounded.
# A token may follow "_" or "=", but not a letter or digit.
_START = r"(?<![A-Za-z0-9])"
_SECRETS = (
    (
        re.compile(
            r"-----BEGIN ([A-Z ]*)PRIVATE KEY( BLOCK)?-----"
            r".*?(?:-----END \1PRIVATE KEY(?: BLOCK)?-----|\Z)",
            re.DOTALL,
        ),
        r"-----BEGIN \1PRIVATE KEY\2-----****",
    ),
    (re.compile(_START + r"(AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"), r"\1****"),
    (
        re.compile(
            _START + r"(gh[pousr]_|github_pat_|npm_|glpat-|xox[a-z]-|[srp]k_live_|sk-|AIza)"
            r"[A-Za-z0-9_-]{16,}"
        ),
        r"\1****",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9_-])(eyJ)[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"),
        r"\1****",
    ),
    (re.compile(r"(?i)\b(bearer\s{1,16})[A-Za-z0-9._~+/=-]{8,}"), r"\1****"),
    (re.compile(r"(://[^\s/:@]{0,256}:)[^\s/@]{1,512}@"), r"\1****@"),
    # A token can stand alone before the host. `git` is a user that everyone has.
    (re.compile(r"(://)[^\s/:@]{8,512}@"), r"\1****@"),
    # A named secret with a quoted value, or a bare value that contains a digit.
    (
        re.compile(
            r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)[\w-]{0,64}"
            r"[\"']?\s{0,16}[=:]\s{0,16})"
            r"(?:\"[^\"\n]{4,}\"?|'[^'\n]{4,}'?|(?=[^\s\"']{0,256}[0-9])[^\s\"'*]{8,})"
        ),
        r"\1****",
    ),
)


# Control characters can rewrite a terminal, and direction marks can disguise a name.
CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


def mask_secrets(text: str) -> str:
    """Mask well-known credential formats, keeping only their public prefix."""

    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


def _repository_path(value: str) -> str:
    parts = value.split("/")
    # Backslashes and drive letters would leave the repository on Windows.
    if re.match(r"[A-Za-z]:", value) or "\\" in value:
        raise ValueError("must not contain a backslash or start with a drive letter")
    if CONTROL.search(value):
        raise ValueError("must not contain control characters")
    # A path must never look like another kind of edge target.
    if "::" in value or re.match(r"(?:external|unresolved|datastore):", value):
        raise ValueError("must not look like a symbol id or an edge target")
    if not value or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("must be a normalized path relative to the repository root")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("must be valid Unicode") from None
    return value


RepoPath = Annotated[str, AfterValidator(_repository_path)]
MaskedText = Annotated[str, AfterValidator(mask_secrets)]
Name = Annotated[str, Field(min_length=1)]
Line = Annotated[int, Field(ge=1)]
Count = Annotated[int, Field(ge=0)]


class Role(StrEnum):
    PROD = "prod"
    TEST = "test"
    CONFIG = "config"
    GENERATED = "generated"
    VENDOR = "vendor"
    DOC = "doc"


class ParseStatus(StrEnum):
    OK = "ok"
    PARTIAL = "partial"  # the tree has errors; facts outside them are kept
    UNKNOWN = "unknown"  # a supported language that could not be read or parsed
    UNSUPPORTED = "unsupported"  # no grammar for this file


class SymbolKind(StrEnum):
    FUNCTION = "function"
    METHOD = "method"
    CLASS = "class"
    INTERFACE = "interface"
    ROUTE = "route"
    EXPORT = "export"


class ReferenceKind(StrEnum):
    IMPORT = "import"
    CALL = "call"
    INHERIT = "inherit"


class EdgeKind(StrEnum):
    IMPORT = "import"
    CALL = "call"
    DISPATCH = "dispatch"
    INHERIT = "inherit"
    READ = "read"
    WRITE = "write"


class Resolution(StrEnum):
    """How an edge was linked, strongest first."""

    EXACT = "exact"
    CONFIG = "config"
    HEURISTIC = "heuristic"
    DYNAMIC = "dynamic"


class OriginTool(StrEnum):
    CODESTRATA = "codestrata"
    CODEQL = "codeql"
    SONAR = "sonar"
    SEMGREP = "semgrep"
    SNYK = "snyk"
    TRIVY = "trivy"


class EvidenceClass(StrEnum):
    AST = "ast"
    SARIF = "sarif"
    GIT = "git"
    CONFIG = "config"
    HEURISTIC = "heuristic"


class Category(StrEnum):
    HEALTH = "health"
    SECURITY = "security"
    SLOP = "slop"
    SUPPLY_CHAIN = "supply_chain"
    AI_READINESS = "ai_readiness"
    ARCH = "arch"


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class FindingStatus(StrEnum):
    OPEN = "open"
    EXCEPTED = "excepted"
    EXPIRED_EXCEPTION = "expired_exception"
    PROPOSAL = "proposal"
    STALE = "stale"


# These count. An excepted finding is decided, and a stale one says nothing about the present code.
OPEN_STATUSES = frozenset(
    {FindingStatus.OPEN, FindingStatus.PROPOSAL, FindingStatus.EXPIRED_EXCEPTION}
)


class ExceptionStatus(StrEnum):
    PROPOSAL = "proposal"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class ExceptionReason(StrEnum):
    FALSE_POSITIVE = "false_positive"
    TEST_FIXTURE = "test_fixture"
    ACCEPTED_RISK = "accepted_risk"
    COMPENSATING_CONTROL = "compensating_control"


class Framework(StrEnum):
    SSDF = "SSDF"
    AI_RMF = "AI_RMF"
    SP_800_53 = "800-53"
    CSF = "CSF"


class VerdictStatus(StrEnum):
    VERIFIED_PASS = "VERIFIED_PASS"
    FAIL = "FAIL"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"
    ATTESTATION_REQUIRED = "ATTESTATION_REQUIRED"


class Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", ser_json_bytes="base64")


class FileRecord(Contract):
    path: RepoPath
    # Empty only when the file could not be read.
    sha256: str = Field(pattern=r"^([0-9a-f]{64})?$")
    language: Name | None = None
    role: Role
    loc: Count
    nloc: Count | None = None
    # Branches outside functions with a name, for example in a script or a callback.
    loose_branches: Count | None = None
    parse_status: ParseStatus

    @model_validator(mode="after")
    def _status_is_honest(self) -> Self:
        if not self.sha256 and self.parse_status is not ParseStatus.UNKNOWN:
            raise ValueError("a file without a hash must have parse_status unknown")
        if not self.has_facts and not self.nloc is self.loose_branches is None:
            raise ValueError("an unparsed file has no nloc or branches; leave them empty, not zero")
        return self

    @property
    def has_facts(self) -> bool:
        return self.parse_status in {ParseStatus.OK, ParseStatus.PARTIAL}


class Symbol(Contract):
    id: Name
    path: RepoPath
    kind: SymbolKind
    name: Name
    qualname: Name
    line_start: Line
    line_end: Line
    cyclomatic: Annotated[int, Field(ge=1)] | None = None
    nesting_depth: Count | None = None
    params: Count | None = None
    # Parameters of a type such as `str` or `int`.
    primitive_params: Count | None = None
    # Separate places where the nesting is two levels or deeper.
    bumps: Count | None = None
    # The most `and` and `or` operators in one condition.
    condition_operators: Count | None = None
    # Unrelated groups of methods in a class. See `ingest.metrics.lcom4`.
    lcom4: Count | None = None
    is_entrypoint: bool = False
    is_exported: bool = False

    @model_validator(mode="after")
    def _is_consistent(self) -> Self:
        if self.line_end < self.line_start:
            raise ValueError("line_end is before line_start")
        base = symbol_id(self.path, self.qualname)
        suffix = self.id.removeprefix(base)
        if self.id != base and not (
            self.id.startswith(base) and re.fullmatch(r"#([2-9]|[1-9][0-9]+)", suffix)
        ):
            raise ValueError("id must be path::qualname, with #2 or higher for duplicates")
        return self


def symbol_id(path: str, qualname: str, occurrence: int = 1) -> str:
    """The id of the nth symbol, in source order, with this qualified name."""

    if occurrence < 1:
        raise ValueError("occurrence starts at 1")
    base = f"{path}::{qualname}"
    return base if occurrence == 1 else f"{base}#{occurrence}"


class Reference(Contract):
    """A name used in a file, before it is linked to a symbol.

    A call has `name`, and its receiver as `qualifier` when one is written. An import has
    the module as `qualifier` (None for a name of the same file), the imported `name` ("*"
    for the module itself) and the `alias` it binds here ("*" when it binds every name).
    A package or namespace declaration is an import of all its own names. A call directly in
    the body of a class without a name has UNNAMED_SCOPE as `qualifier`.
    """

    path: RepoPath
    ord: Count
    src_id: Name
    kind: ReferenceKind
    name: Name
    qualifier: Name | None = None
    alias: Name | None = None
    line: Line
    is_dynamic: bool = False

    @model_validator(mode="after")
    def _only_imports_bind_names(self) -> Self:
        if self.alias is not None and self.kind is not ReferenceKind.IMPORT:
            raise ValueError("only an import has an alias")
        return self


class Edge(Contract):
    src_id: Name
    dst_id: Name
    kind: EdgeKind
    resolution: Resolution

    @model_validator(mode="after")
    def _unresolved_is_never_certain(self) -> Self:
        certain = self.resolution in {Resolution.EXACT, Resolution.CONFIG}
        if certain and self.dst_id.startswith(UNRESOLVED_PREFIX):
            raise ValueError("an unresolved target cannot be exact or config")
        return self


class FileFacts(Contract):
    """Everything one file contributes to the index."""

    file: FileRecord
    symbols: tuple[Symbol, ...] = ()
    references: tuple[Reference, ...] = ()
    # Input for the search for copied code. See `ingest.metrics.code_lines`.
    code_lines: bytes = b""

    @model_validator(mode="after")
    def _belongs_to_file(self) -> Self:
        paths = {s.path for s in self.symbols} | {r.path for r in self.references}
        if paths - {self.file.path}:
            raise ValueError("symbols and references must belong to the file")
        if paths and not self.file.has_facts:
            raise ValueError(f"a file that is {self.file.parse_status} cannot have facts")
        return self


class Finding(Contract):
    id: Name
    rule_id: Name
    origin_tool: OriginTool = OriginTool.CODESTRATA
    evidence_class: EvidenceClass = EvidenceClass.AST
    partial_fingerprint: str | None = None
    source_commit_sha: str | None = None
    ingested_at: Count | None = None
    category: Category
    severity: Severity
    confidence: Confidence
    path: RepoPath
    line_start: Line | None = None
    line_end: Line | None = None
    symbol_id: str | None = None
    message: MaskedText
    evidence_masked: MaskedText | None = None
    control_tags: tuple[Name, ...] = ()
    status: FindingStatus = FindingStatus.OPEN

    @model_validator(mode="after")
    def _lines_are_ordered(self) -> Self:
        if self.line_start and self.line_end and self.line_end < self.line_start:
            raise ValueError("line_end is before line_start")
        return self


def finding_id(rule_id: str, origin: OriginTool, path: str, subject: str | None) -> str:
    """The same finding has the same id in every run, also when the code above it changes.

    The subject is a symbol, what `ingest.anchors` says about a line, or the fingerprint of another
    tool.
    """

    parts = json.dumps([rule_id, origin, path, subject], ensure_ascii=False)
    return hashlib.sha256(parts.encode("utf-8", "replace")).hexdigest()


class ExceptionRecord(Contract):
    """One entry of `.codestrata/exceptions.yaml`. Times are Unix seconds."""

    id: Name
    finding_id: Name
    status: ExceptionStatus
    reason: ExceptionReason
    rationale: Annotated[MaskedText, Field(min_length=1, pattern=r"\S")]
    approver: Annotated[str, Field(pattern=r"\S")] | None = None
    approved_at: Count | None = None
    commit_sha: str | None = None
    expires_at: Count | None = None

    @model_validator(mode="after")
    def _approval_is_complete(self) -> Self:
        if self.status is not ExceptionStatus.APPROVED:
            return self
        if self.approver is None or self.approved_at is None or self.expires_at is None:
            raise ValueError("an approved exception needs approver, approved_at and expires_at")
        if not 0 < self.expires_at - self.approved_at <= MAX_EXCEPTION_SECONDS:
            raise ValueError("an exception must expire within 365 days of its approval")
        return self


class Verdict(Contract):
    snapshot_id: Name
    framework: Framework
    control_id: Name
    verdict: VerdictStatus
    evidence_count: Count
    detail: MaskedText | None = None

    @model_validator(mode="after")
    def _pass_needs_evidence(self) -> Self:
        if self.verdict is VerdictStatus.VERIFIED_PASS and self.evidence_count == 0:
            raise ValueError("VERIFIED_PASS needs evidence; use UNKNOWN")
        return self
