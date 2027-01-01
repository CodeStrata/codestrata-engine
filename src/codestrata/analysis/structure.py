"""What the links between files and the setup of the tests say about a repository.

Only links that are `exact` or come from a configuration count here, so a guess never becomes a
finding about the architecture.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

from codestrata.analysis.hotspots import file_hotspots
from codestrata.contracts import EdgeKind, Resolution, Role
from codestrata.db import Index
from codestrata.ingest.traverse import read_file
from codestrata.rules.model import Signal

# A file that needs more others than this knows too much. v0.3.1 had 10 for a whole module.
MAX_FAN_OUT = 20
MAX_SHARE = 0.6
_MIN_FILES = 10
_HOTSPOTS = 10
_MAX_BYTES = 1024 * 1024
_MAX_NAMED = 5
_MAX_CI_LINE = 2_000

_FRAMEWORKS = {
    "python": ("celery", "django", "fastapi", "flask", "sqlalchemy", "starlette"),
    "java": ("jakarta.persistence", "javax.persistence", "jakarta.servlet", "javax.servlet")
    + ("org.hibernate", "org.springframework.web", "org.springframework.data"),
    "csharp": ("Microsoft.AspNetCore", "Microsoft.EntityFrameworkCore", "System.ServiceModel")
    + ("System.Web.Http", "System.Web.Mvc"),
    "php": ("CodeIgniter", "Doctrine.ORM", "Illuminate", "Laminas", "Symfony.Component")
    + ("Symfony.Bundle",),
    "javascript": ("@angular/core", "@nestjs/common", "express", "next", "react", "svelte", "vue"),
}
_FRAMEWORKS["typescript"] = _FRAMEWORKS["javascript"]

_CI = re.compile(
    r"^\.github/workflows/[^/]+\.ya?ml$|^\.gitlab-ci\.yml$|^azure-pipelines[^/]*\.ya?ml$"
    r"|^Jenkinsfile$|^\.circleci/config\.yml$|^bitbucket-pipelines\.yml$|^\.travis\.yml$"
)
_RUNS_TESTS = {
    "pypi": re.compile(r"\b(?:pytest|tox|nox|unittest|nose2)\b"),
    "npm": re.compile(
        r"\b(?:jest|vitest|mocha|karma|ava|playwright|cypress)\b"
        r"|\b(?:npm|yarn|pnpm|bun)\s+(?:run\s+)?t(?:est)?\b"
    ),
    "maven": re.compile(r"\bmvnw?\b|\bgradlew?\b"),
    "nuget": re.compile(r"\bdotnet\s+test\b"),
    "composer": re.compile(r"\b(?:phpunit|pest)\b|\bcomposer\s+(?:run\s+)?test"),
}
# Words in a CI file that run nothing: comments, texts, and the packages that a step installs.
_NO_COMMAND = re.compile(
    r"(?m)(?:^|[ \t])#.*$|^[ \t]*(?:-[ \t]*)?name:.*$|\becho\b[^&;|\n]*"
    r"|\b(?:pip3?|pipx|npm|yarn|pnpm|bun|poetry|uv|composer|apt|apt-get)\s+"
    r"(?:install|add|i|require)\b[^&;|\n]*"
)
_RUNS_COVERAGE = re.compile(r"(?i)cov(?:erage)?\b|codecov|coveralls|jacoco|coverlet|\bsonar")
# What a script does is not known from the CI file.
_DELEGATES = re.compile(
    r"\bmake\b|\bjust\b|\.sh\b|\.ps1\b|\bnpm run\b|\byarn\b|\bpnpm\b|uses:\s*\./|\bansible\b"
    r"|uses:\s*\S+/\.github/workflows/|^\s*(?:include|extends|template):"
)
_TEST_TOOLS = {
    "pypi": ("pytest", "nose2", "tox"),
    "npm": ("jest", "vitest", "mocha", "karma", "ava", "@playwright/test", "cypress"),
    "maven": ("junit:junit", "org.junit.jupiter:junit-jupiter", "org.testng:testng"),
    "nuget": ("xunit", "NUnit", "MSTest.TestFramework"),
    "composer": ("phpunit/phpunit", "pestphp/pest"),
}
_TOOL_LANGUAGES = {
    "pypi": ("python",),
    "npm": ("javascript", "typescript"),
    "maven": ("java",),
    "nuget": ("csharp",),
    "composer": ("php",),
}
_COVERAGE_FILES = re.compile(r"(?:^|/)(?:\.coveragerc|\.nycrc(?:\.json)?|codecov\.ya?ml)$")
_COVERAGE_TABLE = re.compile(r"(?m)^\[tool\.coverage|\"coverageThreshold\"|<artifactId>jacoco-")
# Names that the test tools look for, apart from the annotations of Java and C#.
_TEST_NAME = re.compile(r"^(?:test|Test|it|should)|Tests?$|Spec$")
_TEST_CALLS = frozenset(
    "Test ParameterizedTest RepeatedTest TestFactory Fact Theory TestMethod TestCase test it "
    "describe suite".split()
)


def read_structure(
    root: Path, index: Index, *, layers: Sequence[str] = (), looked: dict[str, int] | None = None
) -> list[Signal]:
    """`looked` gets how many things each signal about tests could look at. The others look at
    all production code."""

    looked = {} if looked is None else looked
    links = _links(index)
    signals = [
        *_cycles(links),
        *_fan_out(links),
        *_concentration(index),
        *find_boundaries(links),
        *find_layer_breaks(links, layers),
        *_frameworks(index),
        *_hotspots(index),
        *_unconfirmed_tests(index, looked),
        *_untested(index, looked),
        *_tools(root, index, looked),
    ]
    return sorted(signals, key=lambda s: (s.name, s.path, s.line or 0, s.subject))


def _links(index: Index) -> dict[str, set[str]]:
    """The production files that each production file imports."""

    code = {
        str(path)
        for (path,) in index.connection.execute(
            "SELECT path FROM files WHERE role = ? AND language IS NOT NULL", (Role.PROD,)
        )
    }
    links: dict[str, set[str]] = {path: set() for path in sorted(code)}
    rows = index.connection.execute(
        "SELECT DISTINCT src_id, dst_id FROM edges WHERE kind = ? AND resolution IN (?, ?)",
        (EdgeKind.IMPORT, Resolution.EXACT, Resolution.CONFIG),
    )
    for source, target in rows:
        source, target = source.partition("::")[0], target.partition("::")[0]
        if source in code and target in code and source != target:
            links[source].add(target)
    return links


def _named(names: Sequence[str]) -> str:
    more = f" and {len(names) - _MAX_NAMED} more" if len(names) > _MAX_NAMED else ""
    return ", ".join(names[:_MAX_NAMED]) + more


def _cycles(links: Mapping[str, set[str]]) -> Iterator[Signal]:
    for members in find_circles(links):
        values = {"count": str(len(members)), "files": _named(members)}
        yield Signal("import-cycle", members[0], None, "\n".join(members), values)


def find_circles(links: Mapping[str, set[str]]) -> Iterator[list[str]]:
    """Files that import each other, directly or through others (Tarjan's algorithm)."""

    order: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    for start in links:
        if start in order:
            continue
        work = [(start, iter(sorted(links[start])))]
        order[start] = low[start] = len(order)
        stack.append(start)
        on_stack.add(start)
        while work:
            node, targets = work[-1]
            for target in targets:
                if target not in order:
                    order[target] = low[target] = len(order)
                    stack.append(target)
                    on_stack.add(target)
                    work.append((target, iter(sorted(links[target]))))
                    break
                if target in on_stack:
                    low[node] = min(low[node], order[target])
            else:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[node])
                if low[node] == order[node]:
                    members: list[str] = []
                    while not members or members[-1] != node:
                        members.append(stack.pop())
                    on_stack.difference_update(members)
                    if len(members) > 1:
                        yield sorted(members)


def _fan_out(links: Mapping[str, set[str]]) -> Iterator[Signal]:
    for path, targets in links.items():
        if len(targets) > MAX_FAN_OUT:
            values = {"count": str(len(targets)), "limit": str(MAX_FAN_OUT)}
            yield Signal("fan-out", path, values=values)


def _concentration(index: Index) -> Iterator[Signal]:
    rows = index.connection.execute(
        "SELECT path, nloc FROM files WHERE role = ? AND nloc > 0 ORDER BY nloc DESC, path",
        (Role.PROD,),
    ).fetchall()
    share = rows[0][1] / sum(nloc for _, nloc in rows) if rows else 0
    if len(rows) >= _MIN_FILES and share > MAX_SHARE:
        yield Signal("concentration", rows[0][0], values={"share": f"{share:.0%}"})


def find_boundaries(links: Mapping[str, set[str]]) -> Iterator[Signal]:
    for source, targets in links.items():
        folders = source.lower().split("/")[:-1]
        if "api" not in folders or "internal" in folders:
            continue
        for target in sorted(targets):
            if "internal" in target.lower().split("/")[:-1]:
                yield Signal("api-uses-internal", source, None, target, {"target": target})


def find_layer_breaks(links: Mapping[str, set[str]], layers: Sequence[str]) -> Iterator[Signal]:
    """`layers` are folders from the outside in. A file may use its own layer and those after."""

    def layer(path: str) -> int | None:
        found = [n for n, name in enumerate(layers) if path.startswith(name.strip("/") + "/")]
        # Of nested folders, the longest one is meant.
        return max(found, key=lambda n: len(layers[n]), default=None)

    for source, targets in links.items() if layers else ():
        own = layer(source)
        for target in sorted(targets):
            other = layer(target)
            if own is not None and other is not None and other < own:
                values = {"target": target, "layer": layers[own], "outer": layers[other]}
                yield Signal("layer-direction", source, None, target, values)


def _frameworks(index: Index) -> Iterator[Signal]:
    rows = index.connection.execute(
        "SELECT f.path, f.language, r.qualifier, min(r.line) FROM refs r JOIN files f USING (path) "
        "WHERE r.kind = 'import' AND f.role = ? AND ('/' || lower(f.path)) LIKE '%/domain/%' "
        "AND r.qualifier IS NOT NULL GROUP BY f.path, r.qualifier ORDER BY f.path, r.qualifier",
        (Role.PROD,),
    )
    seen = set()
    for path, language, module, line in rows:
        name = module.replace("\\", ".")
        for framework in _FRAMEWORKS.get(language, ()):
            separators = (f"{framework}.", f"{framework}/")
            is_used = name == framework or name.startswith(separators)
            if is_used and (path, framework) not in seen:
                seen.add((path, framework))
                yield Signal("framework-in-domain", path, line, framework, {"module": framework})


def _hotspots(index: Index) -> Iterator[Signal]:
    for item in file_hotspots(index, now=None).ranked[:_HOTSPOTS]:
        if item.value:
            values = {"complexity": str(item.complexity), "lines": str(item.changed_lines)}
            yield Signal("hotspot", item.path, values=values)


# --- Tests


def _unconfirmed_tests(index: Index, looked: dict[str, int]) -> Iterator[Signal]:
    """Files that look like tests by their own name, but have none in them."""

    rows = index.connection.execute(
        "SELECT path, language FROM files WHERE role = ? AND parse_status = 'ok' "
        "AND nloc > 0 ORDER BY path",
        (Role.TEST,),
    ).fetchall()
    names = defaultdict(set)
    for path, name in index.connection.execute(
        "SELECT path, name FROM symbols UNION SELECT path, name FROM refs WHERE kind = 'call'"
    ):
        names[path].add(name)
    looked["test-file-without-tests"] = len(rows)
    for path, _ in rows:
        file = path.rpartition("/")[2]
        is_named = re.search(r"^test_|_test\.py$|\.(?:test|spec)\.|Tests?\.(?:java|cs|php)$", file)
        found = names[path]
        if is_named and not found & _TEST_CALLS and not any(map(_TEST_NAME.search, found)):
            yield Signal("test-file-without-tests", path)


def _untested(index: Index, looked: dict[str, int]) -> Iterator[Signal]:
    """Production files with branches that no test imports or calls, as one finding."""

    roles = dict(index.connection.execute("SELECT path, role FROM files"))
    looked["untested-files"] = 0
    if Role.TEST not in roles.values():
        return
    linked = set()
    for source, target in index.connection.execute(
        "SELECT DISTINCT src_id, dst_id FROM edges WHERE kind IN ('import', 'call', 'inherit')"
    ):
        if roles.get(source.partition("::")[0]) == Role.TEST:
            linked.add(target.partition("::")[0])
    eligible = [
        str(path)
        for (path,) in index.connection.execute(
            "SELECT path FROM files WHERE role = ? AND parse_status = 'ok' AND path IN "
            "(SELECT path FROM symbols WHERE cyclomatic > 1) ORDER BY path",
            (Role.PROD,),
        )
    ]
    looked["untested-files"] = len(eligible)
    missing = [path for path in eligible if path not in linked]
    if missing:
        values = {
            "count": str(len(missing)),
            "total": str(len(eligible)),
            "files": _named(missing),
        }
        yield Signal("untested-files", missing[0], values=values)


def _tools(root: Path, index: Index, looked: dict[str, int]) -> Iterator[Signal]:
    """Test and coverage tools that are declared, but not used or not run in CI."""

    paths = [str(p) for (p,) in index.connection.execute("SELECT path FROM files ORDER BY path")]
    tests = Counter(
        str(language)
        for (language,) in index.connection.execute(
            "SELECT language FROM files WHERE role = ? AND language IS NOT NULL", (Role.TEST,)
        )
    )
    declared = {
        (str(ecosystem), str(name).lower()): str(path)
        for ecosystem, name, path in index.connection.execute(
            "SELECT ecosystem, name, manifest_path FROM dependencies WHERE is_direct ORDER BY purl"
        )
    }
    found = [
        (tool, ecosystem, declared[ecosystem, tool.lower()])
        for ecosystem, tools in _TEST_TOOLS.items()
        for tool in tools
        if (ecosystem, tool.lower()) in declared
    ]
    ci = "\n".join(_read(root, path) for path in paths if _CI.search(path))
    # A folder inside a repository can be tested by the CI of the whole one.
    is_known = (
        bool(ci)
        and (root / ".git").exists()
        and not any(_DELEGATES.search(line[:_MAX_CI_LINE]) for line in ci.split("\n"))
    )
    commands = _NO_COMMAND.sub("", ci)
    has_tests = [any(tests[name] for name in _TOOL_LANGUAGES[item[1]]) for item in found]
    looked["test-tool-without-tests"] = len(found)
    looked["tests-not-in-ci"] = sum(has_tests) if is_known else 0
    for (tool, ecosystem, path), is_used in zip(found, has_tests, strict=True):
        if not is_used:
            yield Signal("test-tool-without-tests", path, None, tool, {"tool": tool})
        elif is_known and not _RUNS_TESTS[ecosystem].search(commands):
            yield Signal("tests-not-in-ci", path, None, tool, {"tool": tool})
    configured = [
        path
        for path in paths
        if _COVERAGE_FILES.search(path)
        or (
            path.rpartition("/")[2] in {"pyproject.toml", "package.json", "pom.xml"}
            and _COVERAGE_TABLE.search(_read(root, path))
        )
    ]
    looked["coverage-not-in-ci"] = len(configured) if is_known else 0
    if configured and is_known and not _RUNS_COVERAGE.search(ci):
        yield Signal("coverage-not-in-ci", configured[0])


def _read(root: Path, path: str) -> str:
    return (read_file(root / path, _MAX_BYTES) or b"").decode("utf-8", "replace")
