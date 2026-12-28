from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from tests.analysis.repository import indexed

from codestrata.analysis.supply_chain import SupplyChain, read_supply_chain

SHA = "0a" * 20


def read(
    root: Path, files: Mapping[str, str], disallowed: Sequence[str] = ()
) -> tuple[SupplyChain, list[tuple[str, str | None, int, str | None, str]]]:
    with indexed(root, files) as index:
        result = read_supply_chain(root, index, disallowed_licenses=disallowed)
        rows = index.connection.execute(
            "SELECT purl, version, is_direct, license_spdx, license_status FROM dependencies "
            "ORDER BY purl"
        ).fetchall()
    return result, rows


def signals(result: SupplyChain) -> set[tuple[str, str]]:
    return {(signal.name, signal.values["package"]) for signal in result.signals}


def test_python_requirements(tmp_path: Path) -> None:
    text = f"""# comment
-r other.txt
Exact_Name==1.2 --hash=sha256:ab
bounded>=1,<2 ; python_version < "3.13"
open
extra[a]
moving @ git+https://example.com/a.git@main
fixed @ git+https://example.com/a.git@{SHA}
twice==1.0
twice==2.0
again>=1,<2
again>=1,<2
marked==1 ; sys_platform == "win32"
marked==2 ; sys_platform != "win32"
"""
    result, rows = read(tmp_path, {"requirements-dev.txt": text})
    assert signals(result) == {
        ("dependency-unbounded", "open"),
        ("dependency-unbounded", "extra"),
        ("dependency-mutable", "moving"),
        ("dependency-conflict", "twice"),
        ("dependency-duplicate", "again"),
    }
    assert ("pkg:pypi/exact-name@1.2", "1.2", 1, None, "unknown") in rows
    conflict = next(s for s in result.signals if s.name == "dependency-conflict")
    assert (conflict.line, conflict.values["versions"]) == (10, "1.0, 2.0")


def test_pyproject_with_poetry_and_groups(tmp_path: Path) -> None:
    text = """[project]
dependencies = ["one>=1,<2", "two"]
[project.optional-dependencies]
dev = ["three"]
[dependency-groups]
test = ["four==4", {include-group = "dev"}]
[tool.poetry.dependencies]
python = "*"
five = "*"
six = {version = "^6"}
seven = {git = "https://example.com/a"}
"""
    result, rows = read(tmp_path, {"pyproject.toml": text})
    assert signals(result) == {("dependency-unbounded", n) for n in ("two", "three", "five")}
    assert "pkg:pypi/four@4" in {row[0] for row in rows}


def test_a_lock_file_fixes_the_versions(tmp_path: Path) -> None:
    package = {"dependencies": {"open": "*", "moving": "latest", "a": "^1.0.0"}}
    lock = {
        "packages": {
            "": {"dependencies": {"open": "*", "a": "^1.0.0"}},
            "node_modules/open": {"version": "3.0.0", "license": "MIT"},
            "node_modules/a": {"version": "1.4.0", "license": "GPL-3.0-only"},
            "node_modules/a/node_modules/open": {"version": "2.0.0", "license": "MIT OR GPL-3.0"},
            "packages/own": {"version": "1.0.0"},
        }
    }
    files = {"package.json": json.dumps(package)}
    assert signals(read(tmp_path / "x", files)[0]) == {
        ("dependency-unbounded", "open"),
        ("dependency-mutable", "moving"),
    }
    result, rows = read(tmp_path / "y", files | {"package-lock.json": json.dumps(lock)}, ["gpl-*"])
    assert signals(result) == {("license-disallowed", "a")}
    assert rows == [
        ("pkg:npm/a@1.4.0", "1.4.0", 1, "GPL-3.0-only", "denied"),
        ("pkg:npm/moving", None, 1, None, "unknown"),
        ("pkg:npm/open@2.0.0", "2.0.0", 0, "MIT OR GPL-3.0", "allowed"),
        ("pkg:npm/open@3.0.0", "3.0.0", 1, "MIT", "allowed"),
    ]


def test_the_lock_file_of_a_workspace_counts_for_its_packages(tmp_path: Path) -> None:
    package = {"dependencies": {"open": "*"}}
    files = {"packages/a/package.json": json.dumps(package), "yarn.lock": "# yarn\n"}
    assert not signals(read(tmp_path, files)[0])


def test_composer(tmp_path: Path) -> None:
    data = {"require": {"php": ">=8", "a/b": "dev-main", "c/d": "*", "e/f": "1.2.3"}}
    result, rows = read(tmp_path, {"composer.json": json.dumps(data)})
    assert signals(result) == {("dependency-mutable", "a/b"), ("dependency-unbounded", "c/d")}
    assert "pkg:composer/e/f@1.2.3" in {row[0] for row in rows}


def pom(body: str) -> str:
    return f'<project xmlns="http://maven.apache.org/POM/4.0.0">{body}</project>'


def dependency(name: str, version: str = "") -> str:
    version = f"<version>{version}</version>" if version else ""
    return f"<dependency><groupId>g</groupId><artifactId>{name}</artifactId>{version}</dependency>"


def test_maven(tmp_path: Path) -> None:
    items = "".join(
        [
            dependency("exact", "${a.version}"),
            dependency("missing", "${b.version}"),
            dependency("moving", "2.0-SNAPSHOT"),
            dependency("managed"),
        ]
    )
    body = (
        f"<properties><a.version>1.5</a.version></properties><dependencies>{items}</dependencies>"
    )
    result, rows = read(tmp_path / "a", {"pom.xml": pom(body)})
    assert signals(result) == {
        ("dependency-unresolved", "g:missing"),
        ("dependency-mutable", "g:moving"),
    }
    assert "pkg:maven/g/exact@1.5" in {row[0] for row in rows}
    # A parent that is somewhere else can define the property.
    parent = "<parent><groupId>g</groupId><artifactId>p</artifactId></parent>"
    result, _ = read(tmp_path / "b", {"pom.xml": pom(parent + body)})
    assert signals(result) == {("dependency-mutable", "g:moving")}


def test_gradle_and_nuget(tmp_path: Path) -> None:
    gradle = "dependencies {\n  implementation 'g:a:1.+'\n  api(\"g:b:1.2\")\n  api 'g:c:$v'\n}\n"
    project = (
        '<Project><ItemGroup><PackageReference Include="A" Version="1.*" />'
        '<PackageReference Include="B"><Version>2.0.0</Version></PackageReference>'
        '<PackageReference Include="C" Version="$(V)" /></ItemGroup></Project>'
    )
    result, rows = read(tmp_path, {"build.gradle": gradle, "a.csproj": project})
    assert signals(result) == {("dependency-mutable", "g:a"), ("dependency-mutable", "A")}
    assert {"pkg:maven/g/b@1.2", "pkg:nuget/B@2.0.0"} <= {row[0] for row in rows}


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("pom.xml", '<!DOCTYPE a [<!ENTITY b "c">]><project>&b;</project>'),
        ("pom.xml", "<project>"),
        ("package.json", "[" * 100_000),
        ("package.json", "{"),
        ("pyproject.toml", "a = "),
        ("poetry.lock", "[[package]]\nversion = '1'\n"),
    ],
)
def test_a_broken_or_hostile_manifest_is_reported_as_unread(
    tmp_path: Path, name: str, text: str
) -> None:
    result, rows = read(tmp_path, {name: text})
    assert result.unread == (name,)
    assert not rows


def test_other_lock_files(tmp_path: Path) -> None:
    composer = {"packages": [{"name": "A/B", "version": "v1.0", "license": ["MIT", "GPL-2.0"]}]}
    old_npm = {"dependencies": {"a": {"version": "1.0.0"}}}
    result, rows = read(
        tmp_path,
        {
            "composer.lock": json.dumps(composer),
            "uv.lock": '[[package]]\nname = "A_b"\nversion = "1.0"\n',
            "package-lock.json": json.dumps(old_npm),
        },
    )
    assert result.licenses.known > 0
    assert [row[0] for row in rows] == [
        "pkg:composer/a/b@1.0",
        "pkg:npm/a@1.0.0",
        "pkg:pypi/a-b@1.0",
    ]


def test_credentials_in_addresses_are_not_stored(tmp_path: Path) -> None:
    # In two parts, so that no scanner takes this file for a leak.
    token = "q7w8e9" + "r0t1y2u3"
    lock = {"dependencies": {"a": {"version": f"git+https://me:{token}@example.com/a.git#1"}}}
    files = {
        "requirements.txt": f"lib @ git+https://{token}@example.com/lib\n",
        "package-lock.json": json.dumps(lock),
    }
    result, rows = read(tmp_path, files)
    assert signals(result) == {("dependency-mutable", "lib")}
    assert token not in repr(result) + repr(rows)


def test_another_source_of_a_package_is_another_finding(tmp_path: Path) -> None:
    subjects = set()
    for number, source in enumerate(("github:good/lib", "github:evil/lib")):
        text = json.dumps({"dependencies": {"lib": source}, "devDependencies": {"lib": source}})
        result, _ = read(tmp_path / str(number), {"package.json": text})
        subjects |= {signal.subject for signal in result.signals}
    assert len(subjects) == 4


def test_versions_for_two_frameworks_do_not_conflict(tmp_path: Path) -> None:
    group = (
        '<ItemGroup Condition="{0}"><PackageReference Include="A" Version="{0}.0" /></ItemGroup>'
    )
    text = f"<Project>{group.format(6)}{group.format(8)}</Project>"
    assert not signals(read(tmp_path, {"a.csproj": text})[0])


@pytest.mark.parametrize(
    ("expression", "is_denied"),
    [
        ("(MIT OR Apache-2.0) AND AGPL-3.0", True),
        ("MIT OR (Apache-2.0 AND AGPL-3.0)", False),
        ("(AGPL-3.0)", True),
        ("AGPL-3.0 OR AGPL-3.0-only", True),
        (") MIT ((", False),
    ],
)
def test_license_expressions(tmp_path: Path, expression: str, is_denied: bool) -> None:
    lock = {"packages": [{"name": "a/b", "version": "1", "license": [expression]}]}
    result, _ = read(tmp_path, {"composer.lock": json.dumps(lock)}, ["AGPL-*"])
    assert bool(result.signals) is is_denied


def test_a_long_license_is_not_judged_by_its_start(tmp_path: Path) -> None:
    text = "MIT" + " " * 1000 + "AND AGPL-3.0-only"
    lock = {"packages": {"node_modules/a": {"version": "1.0.0", "license": text}}}
    result, rows = read(tmp_path, {"package-lock.json": json.dumps(lock)}, ["AGPL-*"])
    assert (result.licenses.known, rows[0][4]) == (0, "unknown")


def test_hostile_manifests_do_not_take_long(tmp_path: Path) -> None:
    bomb = f"<properties><a>{'${a}' * 200}</a></properties>"
    item = "<dependencies>" + dependency("b", "${a}") + "</dependencies>"
    lock = {"packages": [{"name": "a/b", "version": "1", "license": ["x" + " " * 500_000 + "x"]}]}
    files = {
        "pom.xml": pom(bomb + item),
        "requirements.txt": "a" + " " * 100_000 + "b#\n",
        "package.json": '{"dependencies": {"\\ud800": "*"}}',
        "composer.lock": json.dumps(lock),
        "b/package.json": json.dumps({"dependencies": {f"a{n}": "*" for n in range(50_000)}}),
        "c/pom.xml": "<project><properties><a>"
        + "${b}" * 250
        + f"</a><b>{'x' * 1_000}</b></properties>"
        + "<dependencies>"
        + "".join(dependency("b", f"${{a}}{n}") for n in range(10_000))
        + "</dependencies></project>",
        "d/pom.xml": f'<project xmlns="{"A" * 500_000}">'
        + "".join(f"<a{n}/>" for n in range(40_000))
        + "</project>",
        "a/pyproject.toml": "a" + ".a" * 50_000 + " = 1\n",
        "b/pyproject.toml": 'x = {y = """\nz""", \'b\'' + '."\\"" . a' * 25_000 + " = 1}\n",
        "a.csproj": f'<Project><ItemGroup Condition="{"A" * 400_000}">{"<a/>" * 100_000}'
        "</ItemGroup></Project>",
    }
    start = time.monotonic()
    result, _ = read(tmp_path, files, ["AGPL-*"])
    assert time.monotonic() - start < 10
    assert {"a/pyproject.toml", "b/pyproject.toml"} <= set(result.unread)
    assert "d/pom.xml" not in result.unread


def test_a_comment_or_a_long_line_hides_no_package(tmp_path: Path) -> None:
    long = "x" * 1_100
    files = {
        "requirements.txt": f"django  # {long}\n",
        "a/requirements.txt": f"django ; {long}\n",
        "a/build.gradle": f"implementation 'a:b:1' // {long}\n",
        "a/pyproject.toml": f"[project]\ndependencies = ['django ; {long}', 'b']\n",
    }
    result, _ = read(tmp_path, files)
    assert signals(result) == {("dependency-unbounded", "django"), ("dependency-unbounded", "b")}
    assert result.unread == ("a/build.gradle", "a/pyproject.toml", "a/requirements.txt")


def test_groups_with_one_name_in_two_tables_both_count(tmp_path: Path) -> None:
    text = """[project]
dependencies = ["a"]
[project.optional-dependencies]
dependencies = ["b"]
dev = ["c"]
[dependency-groups]
dev = ["d"]
"""
    result, _ = read(tmp_path, {"pyproject.toml": text})
    assert {name for _, name in signals(result)} == {"a", "b", "c", "d"}
    assert [signal.line for signal in result.signals] == [2, 4, 5, 7]
