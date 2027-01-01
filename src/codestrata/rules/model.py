"""What a rule is, and the rules that come with CodeStrata, from `catalog/*.yaml`."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cache, cached_property
from importlib.resources import files
from typing import Annotated, Literal, Self

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from codestrata.contracts import Category, Confidence, EvidenceClass, Role, Severity
from codestrata.rules.settings import Family, ValueKind
from codestrata.rules.sites import KINDS, Form


def _pattern(value: str) -> str:
    try:
        re.compile(value)
    except re.error as error:
        raise ValueError(f"not a pattern: {error}") from None
    return value


Pattern = Annotated[str, AfterValidator(_pattern)]
Names = tuple[Annotated[str, Field(min_length=1)], ...]
Language = Literal["csharp", "java", "javascript", "php", "python", "typescript"]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Condition(_Model):
    """Something about a value of a site. All that is given must hold."""

    # A position, a name, or `value` for what is assigned. `any` is the text of all arguments.
    argument: int | str = "value"
    form: Form | None = None
    is_secret: bool = False
    matches: Pattern | None = None
    lacks: Pattern | None = None
    # It is not a class with such a name. Without the argument, that holds.
    not_class: Pattern | None = None


class SiteCheck(_Model):
    """Calls, assignments and other places in code. See `rules.sites`.

    A name can have `*` for any text. It is compared with the full name of what is imported.
    """

    languages: tuple[Language, ...] = Field(min_length=1)
    call: Names = ()
    new: Names = ()
    assign: Names = ()
    pair: Names = ()
    mark: Names = ()
    include: Names = ()
    echo: Names = ()
    # Words of which the file must have one, when the names say too little.
    words: Names = ()
    where: tuple[Condition, ...] = ()
    file_has: Pattern | None = None
    file_lacks: Pattern | None = None

    @model_validator(mode="after")
    def _has_names(self) -> Self:
        if not any(getattr(self, kind) for kind in KINDS):
            raise ValueError("a site needs names")
        return self


class SettingCheck(_Model):
    """Keys and values of configuration files. See `rules.settings`."""

    family: Family | None = None
    key: Pattern | None = None
    value: tuple[ValueKind, ...] = ()
    matches: Pattern | None = None
    lacks: Pattern | None = None
    files: Pattern | None = None
    file_has: Pattern | None = None

    @model_validator(mode="after")
    def _has_key(self) -> Self:
        if self.family is None and self.key is None:
            raise ValueError("a setting needs a family or a key")
        return self


class TextCheck(_Model):
    """Lines of any text file."""

    line: Pattern
    next_line: Pattern | None = None
    # Compared with what `line` found, so that a comment next to it has no effect.
    lacks: Pattern | None = None
    files: Pattern | None = None


class MeasureCheck(_Model):
    """A measurement of the index that is above a limit."""

    of: Literal["function", "class"]
    measure: Literal["cyclomatic", "nesting_depth", "params", "lines"]
    above: int


@dataclass(frozen=True)
class Signal:
    """Something that Python code found and a rule in YAML turns into a finding."""

    name: str
    path: str
    line: int | None = None
    # What it is about, so that two signals of one file differ.
    subject: str = ""
    values: dict[str, str] = field(default_factory=dict)
    # The text of the line is part of the identity, for what has no better name.
    is_about_line: bool = False


class Page(_Model):
    """What a rule says on the first page of a report, for people who do not read code."""

    title: Annotated[str, Field(min_length=1)]  # what to do, with a verb first
    why: Annotated[str, Field(min_length=1)]
    change: Names = Field(min_length=1)
    done_when: Annotated[str, Field(min_length=1)]
    owner: Annotated[str, Field(min_length=1)]  # one sentence for the owner of the business
    who: Literal["agent", "agent_with_review", "person"]


class Rule(_Model):
    id: Annotated[str, Field(pattern=r"^[a-z][a-z_]*\.[a-z0-9_-]+$")]
    title: Annotated[str, Field(min_length=1)]
    category: Category
    severity: Severity
    # For the same thing in a test. Without it, tests are checked only when `roles` says so.
    test_severity: Severity | None = None
    confidence: Confidence
    evidence: EvidenceClass = EvidenceClass.AST
    controls: Names = ()
    roles: tuple[Role, ...] = (Role.PROD,)
    message: Annotated[str, Field(min_length=1)]
    help: Annotated[str, Field(min_length=1)]
    # The value that was found is a credential, or can be one.
    is_secret: bool = False
    # Rules that say more about the same line. Then this one stays silent.
    yields_to: Names = ()
    # Whether the first page can show it. Only a rule that is mostly right on real code can (EN-36).
    surface: Literal["page1", "appendix"] = "appendix"
    page: Page | None = None
    # What a reader must know about every finding of it.
    label: str = ""

    sites: tuple[SiteCheck, ...] = ()
    settings: tuple[SettingCheck, ...] = ()
    text: tuple[TextCheck, ...] = ()
    measure: MeasureCheck | None = None
    signal: str | None = None
    # Another rule, or a finding of an analysis such as `health/`, that is about the same thing.
    # So it is reported once.
    same_as: str | None = None
    # Why this cannot be checked without help from outside.
    unavailable: str | None = None

    @property
    def languages(self) -> tuple[str, ...]:
        """The languages in whose code it looks for sites."""

        return tuple(sorted({name for check in self.sites for name in check.languages}))

    @model_validator(mode="after")
    def _has_one_check(self) -> Self:
        checks = (self.sites, self.settings, self.text, self.measure)
        others = (self.signal, self.same_as, self.unavailable)
        if sum(bool(check) for check in others) + any(checks) != 1:
            raise ValueError(f"{self.id}: needs checks, or one signal, same_as or unavailable")
        if (self.surface == "page1") != (self.page is not None):
            raise ValueError(f"{self.id}: a rule of the first page needs its texts, and no other")
        return self


@dataclass(frozen=True)
class Catalog:
    rules: tuple[Rule, ...]
    digest: str

    def rule(self, identifier: str) -> Rule | None:
        return self._by_id.get(identifier)

    @cached_property
    def _by_id(self) -> dict[str, Rule]:
        return {rule.id: rule for rule in self.rules}


def parse_catalog(sources: Sequence[bytes]) -> Catalog:
    digest = hashlib.sha256()
    rules: list[Rule] = []
    for source in sources:
        digest.update(len(source).to_bytes(8, "big") + source)
        rules += [Rule.model_validate(item) for item in yaml.safe_load(source)["rules"]]
    identifiers = [rule.id for rule in rules]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("two rules have the same id")
    named = {
        name
        for rule in rules
        for name in (*rule.yields_to, rule.same_as)
        if name and "/" not in name
    }
    if unknown := named - set(identifiers):
        raise ValueError(f"no such rule: {', '.join(sorted(unknown))}")
    return Catalog(tuple(sorted(rules, key=lambda rule: rule.id)), digest.hexdigest())


@cache
def load_catalog() -> Catalog:
    folder = files("codestrata.rules") / "catalog"
    names = sorted(item.name for item in folder.iterdir() if item.name.endswith(".yaml"))
    return parse_catalog([(folder / name).read_bytes() for name in names])
