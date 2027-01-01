"""One document for all reports: complete, the same in every run, and without credentials."""

from __future__ import annotations

import json
import re
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.rules.repository import write

from codestrata.assessment import assess
from codestrata.config import Config, IngestConfig
from codestrata.db import open_index
from codestrata.reporting.html import render_report
from codestrata.reporting.sarif import build_sarif
from codestrata.reporting.topology import build_topology
from codestrata.rules.exceptions import FILE_NAME

NOW = 1_800_000_000  # 2027-01-15
TOKEN = "ghp_" + "a1B2" * 9
PASSWORD = "x9$Kq2" + "Lm7#vR4pZ"
FILES = {
    "src/shop.py": "import os\n\n\ndef run(name):\n    os.system('ls ' + name)\n",
    "src/a b.py": "import os\nos.system('rm ' + x)\n",
    "app.yml": f"db:\n  password: '{PASSWORD}'\n",
    "notes.md": f"Use {TOKEN} here\n",
    "requirements.txt": "django\n",
}


def sarif(tool: str, commit: str) -> dict[str, Any]:
    location = {"artifactLocation": {"uri": "src/shop.py"}, "region": {"startLine": 5}}
    result = {
        "ruleId": "py/command-line-injection",
        "message": {"text": "This command line depends on <b>input</b>."},
        "locations": [{"physicalLocation": location}],
    }
    return {
        "version": "2.1.0",
        "runs": [
            {
                "tool": {"driver": {"name": tool}},
                "versionControlProvenance": [{"revisionId": commit}],
                "results": [result],
            }
        ],
    }


def document(root: Path, config: Config | None = None, **values: Any) -> dict[str, Any]:
    with open_index(root, fresh=True) as index:
        return assess(root, index, config or Config(), now=NOW, name="shop", **values).document


def commit(root: Path) -> str:
    git = ["git", "-C", str(root), "-c", "user.name=Ada", "-c", "user.email=ada@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "src", "requirements.txt"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "x"], check=True)
    done = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return done.stdout.strip()


def test_the_document_says_what_was_found_and_what_was_not_checked(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    found = document(tmp_path)
    summary = found["engine"]["summary"]
    assert summary["report_type"] == "assessment"
    assert summary["findings"] == len(found["findings"]) == sum(summary["by_severity"].values())
    assert found["repository"] == {
        "name": "shop",
        "commit": None,
        "history": "missing",
        "commits_12m": 0,
    }
    outcomes = {rule["id"]: rule["outcome"] for rule in found["rules"]}
    assert outcomes["security.command-injection"] == "checked"
    assert outcomes["security.known_vulnerability"] == "not_checked"
    assert found["next"][0]["severity"] == "high"
    assert found["sarif"] is None


def test_two_runs_give_the_same_and_name_no_place_of_this_computer(tmp_path: Path) -> None:
    texts = []
    for name in ("one", "two"):
        root = tmp_path / name
        write(root, FILES)
        commit(root)
        texts.append(json.dumps(document(root)["findings"]))
        assert str(tmp_path) not in json.dumps(document(root))
        assert json.dumps(document(root)) == json.dumps(document(root))
    assert texts[0] == texts[1]


def test_no_report_has_a_credential_or_a_name_of_an_author(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    commit(tmp_path)
    with open_index(tmp_path, fresh=True) as index:
        result = assess(tmp_path, index, Config(), now=NOW, name=f"shop {TOKEN}")
    reports = [
        json.dumps(result.document),
        json.dumps(build_sarif(result.document)),
        render_report(result.document),
    ]
    for report in reports:
        assert TOKEN not in report
        assert PASSWORD not in report
        assert "Ada" not in report
        assert "ada@example.com" not in report
    assert result.secrets == (("app.yml", 2), ("notes.md", 1))


def test_an_exclusion_is_visible(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    config = Config(ingest=IngestConfig(exclude=("src/*",)))
    found = document(tmp_path, config)
    assert found["coverage"]["excluded_by_configuration"] == ["src/*"]
    assert {rule["outcome"] for rule in found["rules"]} == {"partial", "not_checked"}
    assert (
        "The configuration excludes files, and nothing in them was checked: src/*"
        in render_report(found)
    )


def test_limits_are_in_every_report(tmp_path: Path) -> None:
    files = {
        "vendor/a.py": "import os\nos.system('ls ' + x)\n",
        "main.go": "package main\n",
        "b.py": "def f(:\n",
    }
    write(tmp_path, files)
    (tmp_path / "a\nb.py").write_text("import os\nos.system('ls ' + x)\n")
    found = document(tmp_path)
    assert found["limits"] == [
        "Paths that could not be read: 1",
        "We could read 0% of your code (go: 50%, python: 50%)",
        "Code files that could not be parsed completely: 1",
        "Files of others and generated files, which only security rules check: 1",
        "Languages without rules for code and without a health score: go (1)",
        "There is no Git history, so hotspots are unknown",
        "AI services that the code calls are not listed here. The CodeStrata NIST scan does that",
    ]
    assert "checked" not in {rule["outcome"] for rule in found["rules"]}
    (invocation,) = build_sarif(found)["runs"][0]["invocations"]
    texts = [note["message"]["text"] for note in invocation["toolExecutionNotifications"]]
    assert texts == found["limits"]
    page = render_report(found)
    assert all(limit in page for limit in found["limits"])


def test_code_that_was_set_aside_by_its_folder_is_named(tmp_path: Path) -> None:
    write(tmp_path, {f"tests/shop/{n}.py": "import os\nos.system('ls ' + x)\n" for n in range(11)})
    found = document(tmp_path)
    assert found["coverage"]["set_aside"] == [
        {"folder": "tests/", "reason": "test code", "files": 11}
    ]
    (limit,) = [text for text in found["limits"] if "because of their name" in text]
    assert "11 code files" in limit and "tests/ (test code, 11)" in limit
    page = render_report(found)
    assert "No production code in a supported language was found" not in page
    assert "Is that right for <code>tests/</code>" in page
    (finding,) = [f for f in found["findings"] if f["rule_id"] == "security.command-injection"]
    assert finding["id"] in found["set_aside_findings"]
    assert "11 such places in test code below tests/" in finding["message"]
    # With a few files, it is a small project that has only tests.
    write(tmp_path / "b", {"tests/a.py": "x = 1\n"})
    assert "No production code in a supported" in render_report(document(tmp_path / "b"))


def test_only_the_entry_that_counts_is_named_as_the_approval(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    entry = excepted(tmp_path)
    wrong = entry | {"id": "ex-0", "path": "src/other.py", "approver": "Eve"}
    write(tmp_path, {FILE_NAME: yaml.safe_dump({"exceptions": [wrong, entry]})})
    result = result_of(build_sarif(document(tmp_path)), entry["finding_id"])
    assert result["suppressions"][0]["properties"]["id"] == "ex-1"


def test_rules_of_other_tools_keep_their_names(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    data = sarif("Trivy", "b" * 40)
    data["runs"][0]["results"][0]["ruleId"] = "CVE-2024-1234"
    source = tmp_path.parent / f"{tmp_path.name}.sarif"
    source.write_text(json.dumps(data))
    assert "<b>CVE-2024-1234</b>" in render_report(document(tmp_path, sarif=[source]))


@pytest.mark.parametrize("rule", ["health/complex-method", "dead-code/unused", "testing.disabled"])
def test_another_tool_cannot_speak_for_codestrata(tmp_path: Path, rule: str) -> None:
    write(tmp_path, FILES)
    data = sarif("CodeQL", commit(tmp_path))
    data["runs"][0]["results"][0] |= {"ruleId": rule, "message": {"text": "Invented by a visitor."}}
    source = tmp_path.parent / f"{tmp_path.name}.sarif"
    source.write_text(json.dumps(data))
    with open_index(tmp_path, fresh=True) as index:
        found = assess(tmp_path, index, Config(), now=NOW, name="shop", sarif=[source]).document
        notes = json.dumps(build_topology(index, "shop"))
    assert "Invented by a visitor." in json.dumps(found)
    assert "Invented by a visitor." not in notes
    assert found["engine"]["summary"]["findings_of_other_tools"] == 1
    assert f"<b>{rule}</b>" in (page := render_report(found))
    assert "from CodeQL" in page


def excepted(root: Path, **values: str) -> dict[str, Any]:
    (one,) = [
        f
        for f in document(root)["findings"]
        if f["rule_id"] == "security.command-injection" and f["path"] == "src/shop.py"
    ]
    entry = {
        "id": "ex-1",
        "finding_id": one["id"],
        "path": "src/shop.py",
        "status": "approved",
        "reason": "accepted_risk",
        "rationale": "Only we run this.",
        "approver": "Ada Lovelace",
        "approved_at": "2027-01-01",
        "expires_at": "2027-06-01",
    } | values
    write(root, {FILE_NAME: yaml.safe_dump({"exceptions": [entry]})})
    return entry


def result_of(report: dict[str, Any], fingerprint: str) -> dict[str, Any]:
    (one,) = [
        result
        for result in report["runs"][0]["results"]
        if result["partialFingerprints"]["codestrata/v1"] == fingerprint
    ]
    return dict(one)


def test_an_approved_exception_is_a_suppression_with_its_approval(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    before = document(tmp_path)["engine"]["summary"]["findings"]
    entry = excepted(tmp_path)
    found = document(tmp_path)
    assert found["engine"]["summary"]["findings"] == before - 1
    assert entry["finding_id"] not in json.dumps(found["next"])
    (suppression,) = result_of(build_sarif(found), entry["finding_id"])["suppressions"]
    assert suppression["status"] == "accepted"
    assert suppression["justification"] == "accepted_risk: Only we run this."
    assert suppression["properties"]["approver"] == "Ada Lovelace"
    page = render_report(found)
    assert "Ada Lovelace" in page
    assert "2027-06-01" in page


@pytest.mark.parametrize(
    "values",
    [
        {"status": "proposal"},
        {"status": "rejected"},
        {"approved_at": "2026-01-01", "expires_at": "2026-06-01"},
        {"path": "src/other.py"},
    ],
)
def test_nothing_else_is_a_suppression(tmp_path: Path, values: dict[str, str]) -> None:
    write(tmp_path, FILES)
    before = document(tmp_path)["engine"]["summary"]["findings"]
    entry = excepted(tmp_path, **values)
    found = document(tmp_path)
    assert found["engine"]["summary"]["findings"] == before
    result = result_of(build_sarif(found), entry["finding_id"])
    assert "suppressions" not in result
    assert (result["kind"], result["level"]) == ("fail", "error")
    assert "We could not see" in render_report(found)


def test_a_stale_result_is_a_question_and_no_finding(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    head = commit(tmp_path)
    source = tmp_path.parent / f"{tmp_path.name}.sarif"
    source.write_text(json.dumps(sarif("CodeQL", head)))
    fresh = document(tmp_path, sarif=[source])
    source.write_text(json.dumps(sarif("CodeQL", "b" * 40)))
    stale = document(tmp_path, sarif=[source])
    count = fresh["engine"]["summary"]["findings"]
    assert stale["engine"]["summary"]["findings"] == count - 1
    assert (fresh["sarif"]["stale"], stale["sarif"]["stale"]) == (0, 1)
    for found, kind, level in ((fresh, "fail", "warning"), (stale, "review", "none")):
        (one,) = [f for f in found["findings"] if f["origin_tool"] == "codeql"]
        assert "ingested_at" not in one
        result = result_of(build_sarif(found), one["id"])
        assert (result["kind"], result["level"]) == (kind, level)
        page = render_report(found)
        assert "&lt;b&gt;input&lt;/b&gt;" in page
        assert "<b>input" not in page
        assert ("Stale results of other tools: 1." in page) == (kind == "review")
        # Whoever ran CodeStrata gave these results, so every report says who did not check them.
        assert "given to this run: 1. CodeStrata did not check them" in page
    assert "did not check them" not in render_report(document(tmp_path))


def test_sarif_is_complete(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    found = document(tmp_path)
    (run,) = build_sarif(found)["runs"]
    rules = run["tool"]["driver"]["rules"]
    assert len(run["results"]) == len(found["findings"])
    for result in run["results"]:
        assert rules[result["ruleIndex"]]["id"] == result["ruleId"]
    uris = {
        r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] for r in run["results"]
    }
    assert "src/a%20b.py" in uris
    by_id = {rule["id"]: rule for rule in rules}
    injection = by_id["security.command-injection"]["properties"]
    assert (injection["security-severity"], "security" in injection["tags"]) == ("8.0", True)
    notes = run["invocations"][0]["toolConfigurationNotifications"]
    assert "security.known_vulnerability" in {n["associatedRule"]["id"] for n in notes}


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: set[str] = set()
        self.attributes: list[tuple[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.add(tag)
        self.attributes += attrs


def test_the_page_is_one_safe_file(tmp_path: Path) -> None:
    files = FILES | {
        "src/<img src=x onerror=alert(1)>.py": "import os\nos.system('ls ' + x)\n",
        "src/{{ 7*7 }}.py": "import os\nos.system('ls ' + x)\n",
        "src/evil.py": "import os\nos.system('</td><script>alert(1)</script>' + x)\n",
        ".mcp.json": '{"mcpServers": {"\\u202e<script>": {"command": "npx", "args": ["a"]}}}',
    }
    write(tmp_path, files)
    text = render_report(document(tmp_path))
    page = _Page()
    page.feed(text)
    assert not page.tags & {"script", "img", "iframe", "object", "form", "link", "base"}
    assert not [name for name, _ in page.attributes if name.startswith("on")]
    links = {value for name, value in page.attributes if name in {"href", "src"}}
    assert all(link and (link.startswith("#") or link == "TOPOLOGY.html") for link in links)
    policy = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:"
    assert ("content", policy) in page.attributes
    assert not re.search(r"url\((?!data:)", text)
    assert "{{ 7*7 }}.py" in text
    assert "\u202e" not in text
    assert "@media print" in text


def test_an_empty_repository(tmp_path: Path) -> None:
    found = document(tmp_path)
    assert found["engine"]["summary"]["code_health"] is None
    page = render_report(found)
    assert "unknown" in page
    assert "There is nothing to fix in what was checked." in page
    assert build_sarif(found)["runs"][0]["results"] == []


def looked_at(root: Path, files: dict[str, str]) -> dict[str, int]:
    write(root, files)
    return {rule["id"]: rule["looked_at"] for rule in document(root)["rules"]}


def test_a_rule_says_how_much_it_could_look_at(tmp_path: Path) -> None:
    seen = looked_at(tmp_path, FILES | {".github/workflows/ci.yml": "on: push\njobs: {}\n"})
    assert seen["security.command-injection"] == 2
    assert seen["ci.write-all"] == 1
    assert seen["dependency.mutable-version"] == 1
    assert seen["security.provider-token"] == 6


@pytest.mark.parametrize(
    "files",
    [
        {"README.md": "hello\n"},
        # A rule for production code does not read examples, and none reads the code of others.
        {"examples/a.py": "eval(x)\n", "vendor/b.py": "eval(x)\n", "generated/c.py": "eval(x)\n"},
        {"main.go": "package main\n"},
    ],
)
def test_nothing_to_look_at_is_said(tmp_path: Path, files: dict[str, str]) -> None:
    seen = looked_at(tmp_path, files)
    for rule in ("security.code-injection", "ci.write-all", "ai.wildcard-permission"):
        assert seen[rule] == 0
    assert seen["dependency.mutable-version"] == seen["testing.ci_gap"] == 0


def test_a_language_that_a_rule_does_not_read_is_not_counted(tmp_path: Path) -> None:
    write(tmp_path, {"src/Shop.java": "class Shop {}\n"})
    rules = {rule["id"]: rule for rule in document(tmp_path)["rules"]}
    rule = rules["security.server-side-request"]
    assert rule["looked_at"] == 0 and "java" not in rule["languages"]
    assert rules["security.sql-injection"]["looked_at"] == 1
    assert rules["ci.write-all"]["languages"] == []


def test_tests_that_run_in_ci_are_told_from_an_unknown_setup(tmp_path: Path) -> None:
    files = {
        "app.py": "def run(a):\n    return a if a else 1\n",
        "tests/test_app.py": "def test_run():\n    assert True\n",
        "requirements.txt": "pytest==8.0.0\n",
    }
    assert looked_at(tmp_path, files)["testing.ci_gap"] == 0
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    files[".github/workflows/ci.yml"] = "on: push\njobs: {a: {steps: [{run: pytest}]}}\n"
    seen = looked_at(tmp_path, files)
    assert seen["testing.ci_gap"] == seen["testing.test-002"] == seen["testing.test-003"] == 1
    assert seen["quality.test_association"] == 1


def test_a_setting_rule_counts_only_files_with_its_setting(tmp_path: Path) -> None:
    rule = "security.authentication-disabled"
    write(tmp_path, {".gitignore": "out/\n", "package-lock.json": "{}", "app.yml": "name: shop\n"})
    assert looked_at(tmp_path, {"app.py": "x = 1\n"})[rule] == 0
    assert looked_at(tmp_path, {"app.yml": "authentication_enabled: true\n"})[rule] == 1


def test_a_binary_file_was_not_looked_at(tmp_path: Path) -> None:
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\0")
    (tmp_path / "keys.txt").write_bytes(b"\0" + TOKEN.encode())
    rules = {rule["id"]: rule for rule in document(tmp_path)["rules"]}
    assert rules["security.provider-token"]["looked_at"] == 0
    assert rules["security.provider-token"]["outcome"] == "partial"


def test_rules_for_agents_count_the_files_that_they_read(tmp_path: Path) -> None:
    seen = looked_at(tmp_path, {"CLAUDE.md": "Be kind\n"})
    assert seen["ai.hidden-text"] == 1
    assert seen["ai.wildcard-permission"] == seen["ai.insecure-mcp-url"] == 0
    seen = looked_at(tmp_path, {".mcp.json": "{}", ".claude/settings.json": "{}"})
    assert seen["ai.wildcard-permission"] == seen["ai.insecure-mcp-url"] == 1


def test_a_format_for_agents_that_is_not_understood_is_said(tmp_path: Path) -> None:
    write(tmp_path, {".codex/config.toml": 'approval_policy = "never"\n'})
    rules = {rule["id"]: rule for rule in document(tmp_path)["rules"]}
    assert rules["ai.wildcard-permission"]["outcome"] == "partial"


@pytest.mark.parametrize(
    ("step", "findings"),
    [
        ("pytest -q", 0),
        ("pip install -r requirements.txt && pytest", 0),
        ("pip install pytest", 1),
        ("echo pytest", 1),
        ("ruff check .  # TODO pytest", 1),
        ("npm test", 1),
    ],
)
def test_a_word_in_ci_is_no_test_run(tmp_path: Path, step: str, findings: int) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    ci = f"on: push\njobs:\n  a:\n    steps:\n      - name: Run pytest\n        run: {step}\n"
    write(
        tmp_path,
        {
            "app.py": "x = 1\n",
            "tests/test_app.py": "def test_run():\n    assert True\n",
            "requirements.txt": "pytest==8.0.0\n",
            ".github/workflows/ci.yml": ci,
        },
    )
    rules = {rule["id"]: rule for rule in document(tmp_path)["rules"]}
    assert rules["testing.ci_gap"]["findings"] == findings
