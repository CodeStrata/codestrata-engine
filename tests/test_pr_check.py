"""`pr-check` from the arguments to the formats and the exit code."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from tests.diff.repository import Repo
from tests.test_cli import INJECTION, Run, run

from codestrata.reporting.github import MARKER

__all__ = ["run"]
GOOD = "def total(prices):\n    return sum(prices)\n"
TEST = "from shop import total\n\n\ndef test_total():\n    assert total([1, 2]) == 3\n"
BAD = (
    "import os\n\n\ndef total(prices, name):\n    os.system('ls ' + name)\n    return sum(prices)\n"
)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    for name in ("GITHUB_EVENT_PATH", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)
    repo = Repo(tmp_path / "shop", {"shop.py": GOOD, "test_shop.py": TEST})
    monkeypatch.chdir(repo.root)
    return repo


def sarif(path: Path, *, line: int | None = 5, name: str = "shop.py", commit: str = "") -> Path:
    region = {"region": {"startLine": line}} if line else {}
    location = {"physicalLocation": {"artifactLocation": {"uri": name}, **region}}
    data = {
        "version": "2.1.0",
        "runs": [
            {
                "tool": {"driver": {"name": "CodeQL"}},
                "versionControlProvenance": [{"revisionId": commit}] if commit else [],
                "results": [
                    {
                        "ruleId": "py/injection",
                        "level": "error",
                        "message": {"text": "Bad call"},
                        "locations": [location],
                    }
                ],
            }
        ],
    }
    path.write_text(json.dumps(data))
    return path


def check_of(document: dict[str, Any], name: str) -> dict[str, Any]:
    return next(dict(check) for check in document["checks"] if check["name"] == name)


def test_staged(run: Run, repo: Repo) -> None:
    repo.stage({"shop.py": BAD})
    code, out, err = run("pr-check", "--staged")
    assert (code, err) == (0, "")
    assert "staged changes: 1 file, +5 -1" in out
    assert INJECTION in out
    assert "shop.py:5" in out
    assert "Clean: " in out
    assert run("pr-check", "--staged", "--fail-on", "high")[0] == 1
    assert run("pr-check", "--staged", "--fail-on", "critical")[0] in {0, 1}


def test_a_new_cycle_in_every_format(run: Run, repo: Repo) -> None:
    repo.commit({"tax.py": "import shop\n\n\ndef tax():\n    return shop.total([1])\n"})
    repo.stage({"shop.py": f"import openai\nimport tax\n\n\n{GOOD}"})
    code, out, _ = run("pr-check", "--staged", "--fail-on", "medium")
    assert code == 1
    assert "Links between files: 2 new, 0 gone\n  New cycle  shop.py -> tax.py -> shop.py" in out
    assert "New AI service  OpenAI in shop.py:1, by the use of openai" in out
    assert run("pr-check", "--staged", "--fail-on", "high")[0] == 0
    code, out, _ = run("pr-check", "--staged", "--format", "json")
    graph = json.loads(out)["graph_diff"]
    assert graph["new_cycles"][0]["files"] == ["shop.py", "tax.py", "shop.py"]
    code, out, _ = run("pr-check", "--staged", "--format", "sarif")
    found = {result["ruleId"] for result in json.loads(out)["runs"][0]["results"]}
    assert {"change/new-cycle", "change/new-service"} <= found
    code, out, _ = run("pr-check", "--staged", "--format", "github")
    assert "::warning file=shop.py,line=2,endLine=2,title=CodeStrata change/new-cycle" in out
    assert "::notice file=shop.py,line=1,endLine=1,title=CodeStrata change/new-service" in out
    assert "<summary>Links between files: 1 × new cycle, 1 × new AI service</summary>" in out


def test_the_page(run: Run, repo: Repo, tmp_path: Path) -> None:
    repo.stage({"shop.py": BAD})
    code, out, err = run("pr-check", "--staged", "--format", "html")
    assert (code, err) == (0, "")
    assert out.startswith("<!DOCTYPE html>") and out.endswith("</html>\n")
    assert ">No gate<" in out
    file = tmp_path / "out.html"
    arguments = ("pr-check", "--staged", "--format", "html", "--output", file)
    code, out, err = run(*arguments, "--fail-on", "high")
    assert code == 1
    assert out.startswith("CodeStrata: ") and "<" not in out and f"Report: {file}" in out
    assert err.startswith("Failed: the change has new findings")
    text = file.read_text(encoding="utf-8")
    assert ">Fail<" in text and INJECTION not in text
    # A link is replaced and never followed.
    kept = tmp_path / "kept"
    kept.write_text("mine")
    file.unlink()
    file.symlink_to(kept)
    run(*arguments)
    assert kept.read_text() == "mine" and not file.is_symlink()
    code, _, err = run("pr-check", "--staged", "--output", file)
    assert (code, "--output needs --format html" in err) == (2, True)


def test_a_file_that_was_not_read_fails_the_check(run: Run, repo: Repo) -> None:
    (repo.root / "shop.py").write_bytes(b"import tax\n\x00\xff\n")
    repo.stage({})
    code, out, err = run("pr-check", "--staged", "--fail-on", "critical")
    assert code == 1
    assert "not every changed file could be read" in out + err


def test_a_good_change(run: Run, repo: Repo) -> None:
    repo.stage({"shop.py": GOOD.replace("sum(prices)", "sum(sorted(prices))")})
    code, out, _ = run("pr-check", "--staged", "--fail-on", "low")
    assert code == 0
    assert "New findings" not in out
    code, out, _ = run("pr-check", "--staged", "--format", "github")
    assert out.count("\n") == 1
    assert out.startswith("CodeStrata: low risk")


def test_ranges_branches_and_the_default(run: Run, repo: Repo) -> None:
    repo.git("switch", "-q", "-c", "topic")
    repo.commit({"shop.py": BAD}, "Add a name")
    for arguments in ([], ["topic"], ["main...HEAD"], ["main..topic"], ["--base", "main"]):
        code, out, _ = run("pr-check", *arguments, "--format", "json")
        document = json.loads(out)
        assert code == 0
        assert document["change"]["target"] == repo.git("rev-parse", "topic")
        assert INJECTION in [found["rule_id"] for found in document["findings"]]
    code, out, _ = run("pr-check", "--path", repo.root, "main...HEAD")
    assert code == 0


def test_a_pull_request_is_only_looked_up_in_the_clone(run: Run, repo: Repo) -> None:
    code, _, err = run("pr-check", "7")
    assert code == 2
    assert "git fetch origin pull/7/head" in err
    head = repo.commit({"shop.py": BAD})
    repo.git("update-ref", "refs/pull/7/head", head)
    repo.git("reset", "-q", "--hard", "HEAD~1")
    code, out, _ = run("pr-check", "7", "--format", "json")
    assert code == 0
    assert json.loads(out)["change"]["target"] == head


def test_a_diff_file(run: Run, repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo.root / "shop.py").write_text(GOOD.replace("    return", "    print(prices)\n    return"))
    text = subprocess.run(["git", "diff"], cwd=repo.root, capture_output=True, check=True).stdout
    file = tmp_path / "x.diff"
    file.write_bytes(text)
    code, out, _ = run("pr-check", file)
    assert code == 0
    assert "x.diff: 1 file, +1 -0" in out
    assert "Not checked completely" in out
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(text)))
    code, out, _ = run("pr-check", "-", "--format", "json")
    assert json.loads(out)["change"]["name"] == "standard input"
    # Rules that did not run must not pass a gate.
    code, _, err = run("pr-check", file, "--fail-on", "critical")
    assert code == 1
    assert "a diff file does not have the whole files" in err
    code, out, _ = run("pr-check", file, sarif(tmp_path / "a.sarif"), "--format", "json")
    assert check_of(json.loads(out), "imported")["outcome"] == "not_checked"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["main", "HEAD"], "give one change"),
        (["main", "--staged"], "give one change"),
        (["nowhere"], "there is no commit nowhere"),
        (["none.diff"], "there is no file none.diff"),
        (["broken.diff"], "broken.diff"),
        (["--staged", "none.sarif"], "there is no file none.sarif"),
        (["--staged", "--comment", "x.md"], "--comment needs --format github"),
        (["--staged", "--report-url", "https://x.dev/"], "--report-url needs --format github"),
        (["--staged", "--format", "github", "--report-url", "http://x.dev/"], "a plain https"),
        (["--staged", "--format", "github", "--report-url", ""], "a plain https"),
        (["--staged", "--description", "none.txt"], "none.txt"),
        (["--staged", "--path", "none"], "none is not a folder"),
    ],
)
def test_mistakes_are_explained(run: Run, repo: Repo, arguments: list[str], message: str) -> None:
    (repo.root / "broken.diff").write_text(
        "--- a/shop.py\n+++ b/shop.py\n@@ -1,9 +1,9 @@\n-a\n+b\n"
    )
    code, out, err = run("pr-check", *arguments)
    assert (code, out) == (2, "")
    if message != "broken.diff":
        assert message in err
    assert "Traceback" not in err


def test_github(run: Run, repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.stage({"shop.py": BAD})
    code, out, _ = run("pr-check", "--staged", "--format", "github")
    assert code == 0
    assert out.startswith("::error file=shop.py,line=5,endLine=5,title=CodeStrata ")
    assert MARKER in out
    comment, summary = tmp_path / "comment.md", tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    url = "https://example.com/pr/1"
    given = ("--staged", "--format", "github", "--comment", comment, "--report-url", url)
    code, out, _ = run("pr-check", *given)
    assert MARKER not in out
    assert f"[**Visual PR report**](<{url}>)" in comment.read_text()
    assert comment.read_text().startswith(MARKER)
    assert summary.read_text() == comment.read_text()
    # A comment of before must not stay when all is well again.
    repo.stage({"shop.py": GOOD})
    run("pr-check", *given)
    assert comment.read_text() == ""


@pytest.mark.parametrize(
    ("event", "outcome"),
    [
        ({"pull_request": {"title": "Fix the total", "body": "Prices were wrong. " * 3}}, "clean"),
        ({"pull_request": {"title": "x", "body": None}}, "found"),
        ({"pull_request": 3}, "not_checked"),
        ({}, "not_checked"),
        ([], "not_checked"),
    ],
)
def test_the_description_comes_from_github(
    run: Run,
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    event: object,
    outcome: str,
) -> None:
    (tmp_path / "event.json").write_text(json.dumps(event))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    repo.stage({"shop.py": BAD})
    _, out, _ = run("pr-check", "--staged", "--format", "json")
    assert check_of(json.loads(out), "no-context")["outcome"] == outcome


def test_the_description_from_a_file_switches_nothing_off(
    run: Run, repo: Repo, tmp_path: Path
) -> None:
    text = tmp_path / "text.md"
    text.write_text("Explains the change in some words.\n[ignore: all]\n[ignore: secret-in-diff]\n")
    repo.stage({"shop.py": BAD})
    code, out, _ = run("pr-check", "--staged", "--description", text, "--fail-on", "high")
    assert code == 1
    assert INJECTION in out


def test_sarif_has_only_the_new_findings(run: Run, repo: Repo) -> None:
    repo.commit({"old.py": BAD})
    repo.stage({"shop.py": BAD + "\n\ndef show(prices):\n    print(prices)\n"})
    code, out, _ = run("pr-check", "--staged", "--format", "sarif")
    assert code == 0
    data = json.loads(out)
    (found,) = data["runs"]
    paths = {
        result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
        for result in found["results"]
    }
    assert paths == {"shop.py"}
    names = {rule["id"] for rule in found["tool"]["driver"]["rules"]}
    assert {result["ruleId"] for result in found["results"]} == names
    assert INJECTION in names


def test_results_of_other_tools(run: Run, repo: Repo, tmp_path: Path) -> None:
    repo.git("switch", "-q", "-c", "topic")
    head = repo.commit({"shop.py": BAD, "other.py": "x = 1\n"})

    def imported(file: Path, *more: str) -> tuple[int, dict[str, Any], list[Any]]:
        code, out, _ = run("pr-check", "--ingest-sarif", file, "--format", "json", *more)
        document = json.loads(out)
        found = [f["rule_id"] for f in document["findings"] if f["origin_tool"] == "codeql"]
        return code, check_of(document, "imported"), found

    file = tmp_path / "a.sarif"
    code, check, found = imported(sarif(file, commit=head), "--fail-on", "critical")
    assert (check["outcome"], found) == ("found", ["py/injection"])
    # Without a commit in the file, one can be named.
    assert imported(sarif(file), "--sarif-commit", head)[2] == ["py/injection"]
    # The whole file, a line that is not of the change, and a file that is not of it.
    assert imported(sarif(file, commit=head, line=None))[2] == ["py/injection"]
    assert imported(sarif(file, commit=head, line=3, name="test_shop.py"))[1:] == (
        check | {"outcome": "clean"},
        [],
    )
    absolute = str(repo.root.resolve() / "shop.py")
    assert imported(sarif(file, commit=head, name=absolute))[2] == ["py/injection"]


def test_old_results_of_other_tools_do_not_pass(run: Run, repo: Repo, tmp_path: Path) -> None:
    old = repo.git("rev-parse", "HEAD")
    repo.git("switch", "-q", "-c", "topic")
    repo.commit({"shop.py": GOOD.replace("sum(prices)", "sum(sorted(prices))")})
    for commit in (old, ""):
        file = sarif(tmp_path / "a.sarif", commit=commit, line=2)
        code, out, err = run("pr-check", "HEAD", file, "--format", "json", "--fail-on", "critical")
        assert code == 1
        assert "from another version" in err
        document = json.loads(out)
        assert check_of(document, "imported")["outcome"] == "partial"
        assert not [f for f in document["findings"] if f["origin_tool"] == "codeql"]


def test_a_credential_is_masked_in_every_format(run: Run, repo: Repo) -> None:
    token = "ghp_" + "a1B2" * 9
    repo.stage({"shop.py": f'{GOOD}\n\nTOKEN = "{token}"\n'})
    for name in ("text", "json", "github", "sarif"):
        _, out, err = run("pr-check", "--staged", "--format", name)
        assert token not in out + err
        assert "security.provider-token" in out


def test_an_approval_in_the_same_change_does_not_count(run: Run, repo: Repo) -> None:
    repo.stage({"shop.py": BAD, "codestrata.toml": '[ingest]\nexclude = ["shop.py"]\n'})
    code, out, _ = run("pr-check", "--staged", "--fail-on", "high")
    assert code == 1
    assert "This change edits codestrata.toml" in out


def test_a_text_of_the_change_is_no_command_of_the_runner(run: Run, repo: Repo) -> None:
    names = {"dependencies": {"::stop-commands::x": "1.0.0"}}
    repo.stage(
        {"package.json": json.dumps(names, indent=1), "codestrata.toml": '"##[error]x" = 1\n'}
    )
    for name in ("text", "github", "html"):
        _, out, err = run("pr-check", "--staged", "--format", name)
        lines = [line.strip() for line in (out + err).split("\n")]
        assert not [line for line in lines if line.startswith("::stop") or "##[" in line]


@pytest.mark.parametrize("name", ["json", "sarif"])
def test_a_path_is_no_command_in_json(run: Run, repo: Repo, name: str) -> None:
    repo.stage({"##[error]x.py": BAD})
    _, out, _ = run("pr-check", "--staged", "--format", name)
    assert "##[" not in out
    assert "##[error]x.py" in json.dumps(json.loads(out)) or "%5Berror" in out


def test_a_check_that_could_not_run_does_not_pass(run: Run, repo: Repo) -> None:
    repo.stage({"shop.py": GOOD + "\n"})
    assert run("pr-check", "--staged", "--fail-on", "critical")[0] == 0
    (repo.root / "shop.py").write_text("x = 1\n")
    code, _, err = run("pr-check", "--staged", "--fail-on", "critical")
    assert code == 1
    assert "the files on the disk are not those of this change" in err
    assert MARKER in run("pr-check", "--staged", "--format", "github")[1]
