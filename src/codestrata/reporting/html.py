"""Pages in one file that work offline, without scripts, and on paper: `report.html` here, and that
of a change in `change_page.py`.

Every value comes from an untrusted repository. Jinja escapes all of them, and the policy of the
page allows no script, no request and no form.
"""

from __future__ import annotations

from base64 import b64encode
from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime
from importlib.resources import files
from typing import Any

from jinja2 import Environment, StrictUndefined
from markupsafe import Markup

from codestrata.analysis.dead_code import RULES as DEAD_CODE
from codestrata.analysis.health import RULES as HEALTH
from codestrata.contracts import CONTROL, OriginTool, Severity

# So many of each rule are in the page. All of them are in `assessment.json`.
_MAX_PLACES = 25
_MAX_TASKS = 15
_MAX_ROWS = 10
_MAX_GROUPS = 200
KINDS = {"fix": "Fix this", "decide": "Decide this", "verify": "Check this"}
_ANALYSES = (DEAD_CODE, HEALTH)
_TOOLS = {
    OriginTool.CODEQL: "CodeQL",
    OriginTool.SONAR: "SonarQube",
    OriginTool.SEMGREP: "Semgrep",
    OriginTool.SNYK: "Snyk",
    OriginTool.TRIVY: "Trivy",
}


def render_report(document: Mapping[str, Any]) -> str:
    groups = _groups(document)
    return render_page(
        "report.html.j2",
        **document,
        groups=groups[:_MAX_GROUPS],
        more_groups=len(groups[_MAX_GROUPS:]),
        max_places=_MAX_PLACES,
        kinds=KINDS,
        max_tasks=_MAX_TASKS,
        max_rows=_MAX_ROWS,
    )


def render_page(template: str, **values: Any) -> str:
    """Fill a page of this package. Only our own assets get into it without being escaped."""

    assets = files("codestrata.reporting") / "assets"

    def text(name: str) -> Markup:
        return Markup((assets / name).read_text(encoding="utf-8"))

    def font(name: str) -> Markup:
        return Markup(b64encode((assets / name).read_bytes()).decode())

    environment = Environment(
        autoescape=True,
        undefined=StrictUndefined,
        finalize=_visible,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    environment.filters |= {"date": _date, "number": _number, "words": _words}
    page = environment.from_string(str(text(template))).render(
        **values,
        severities=[severity.value for severity in Severity],
        tokens=text("tokens.css"),
        logo=text("icon-strata.svg"),
        sans=font("GoogleSansFlex-report.woff2"),
        mono=font("IBMPlexMono-Regular.ttf"),
    )
    return page.encode("utf-8", "replace").decode()


def _visible(value: object) -> object:
    """A direction mark could make a path look like another one."""

    is_foreign = isinstance(value, str) and not isinstance(value, Markup)
    return CONTROL.sub("?", str(value)) if is_foreign else value


def _groups(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The findings by tool and rule, the worst first. The document has them in that order.

    Another tool can use the name of one of our rules, but does not get its title and help."""

    rules: dict[tuple[str, str], Mapping[str, Any]]
    rules = {(OriginTool.CODESTRATA, rule["id"]): rule for rule in document["rules"]}
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for finding in document["findings"]:
        groups[finding["origin_tool"], finding["rule_id"]].append(finding)
    return [
        {
            "id": name,
            "tool": _TOOLS.get(OriginTool(tool)),
            "title": rules[tool, name]["title"] if (tool, name) in rules else _title(tool, name),
            "help": rules[tool, name]["help"] if (tool, name) in rules else "",
            "label": rules[tool, name]["label"] if (tool, name) in rules else "",
            "severity": found[0]["severity"],
            "controls": found[0]["control_tags"],
            "findings": found,
        }
        for (tool, name), found in groups.items()
    ]


def _title(tool: str, name: str) -> str:
    """Rules of an analysis have no title of their own, and those of other tools keep their id."""

    is_ours = tool == OriginTool.CODESTRATA and name.startswith(_ANALYSES)
    return _words(name.partition("/")[2]) if is_ours else name


def _date(seconds: int | None) -> str:
    return "" if seconds is None else datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%d")


def _number(value: float) -> str:
    return f"{value:,}"


def _words(name: str) -> str:
    text = name.replace("-", " ").replace("_", " ").replace("/", ": ")
    return text[:1].upper() + text[1:]
