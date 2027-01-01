"""What a change can do to be checked less. None of it may look like a clean result."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from tests.diff.repository import Repo, outcomes, rules

from codestrata.config import ConfigError
from codestrata.contracts import FindingStatus
from codestrata.diff.change_risk import is_name_of
from codestrata.diff.changes import ChangeError, read_diff, read_staged
from codestrata.diff.parser import parse_diff
from codestrata.ingest.git import GitError

CODE = "def total(prices):\n    return sum(prices)\n"
UNSAFE = "import os\n\n\ndef run(name):\n    os.system('ls ' + name)\n"
INJECTION = "security.command-injection"
APP = "from shop.price import total\n\n\ndef show(prices):\n    return total(prices)\n"


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo", {"shop/price.py": CODE, "app.py": "x = 1\n"})


def gaps(document: dict[str, Any]) -> set[str]:
    return {check["name"] for check in document["checks"] if check["is_gap"]}


@pytest.mark.parametrize("attribute", ["-diff", "binary", "diff=x -text"])
def test_attributes_do_not_hide_lines(repo: Repo, attribute: str) -> None:
    repo.stage({".gitattributes": f"*.py {attribute}\n", "app.py": "x = 1\nbreakpoint()\n"})
    document = repo.check()
    assert rules(document) == ["change/debug-leftover"]
    assert document["change"]["added"] == 2
    assert gaps(document) == set()


def test_attributes_do_not_hide_a_deleted_or_renamed_test(repo: Repo) -> None:
    test = "def test_total():\n" + "    assert total([1]) == 1\n" * 8
    repo.commit(
        {"tests/test_a.py": test, "tests/test_b.py": test + "    assert True is not None\n"}
    )
    (repo.root / "tests/test_b.py").rename(repo.root / "tests/test_c.py")
    repo.stage(
        {
            ".gitattributes": "*.py -diff\n",
            "tests/test_a.py": None,
            "tests/test_c.py": test + "    assert True\n",
            "app.py": "x = 2\n",
        }
    )
    found = rules(repo.check())
    assert {"change/test-deleted", "change/test-weakened"} <= set(found)


def test_other_line_ends_on_the_disk_are_the_same_code(repo: Repo) -> None:
    repo.stage({"shop/new.py": "from .nothing import x\n"})
    (repo.root / "shop/new.py").write_bytes(b"from .nothing import x\r\n")
    document = repo.check()
    assert outcomes(document)["phantom-import"] == "found"
    assert gaps(document) == set()


def test_another_file_on_the_disk_is_a_gap(repo: Repo) -> None:
    repo.stage({"app.py": "from shop.nothing import x\n"})
    (repo.root / "app.py").write_text("x = 3\n")
    document = repo.check()
    assert outcomes(document)["phantom-import"] == "not_checked"
    assert gaps(document) == {"phantom-import", "broken-use", "new-cycle", "new-crossing"}


@pytest.mark.skipif(os.name != "posix" or os.uname().sysname == "Darwin", reason="needs any bytes")
def test_a_name_that_is_no_text(repo: Repo) -> None:
    (repo.root / os.fsdecode(b"evil\xe9.py")).write_text(UNSAFE)
    repo.git("add", "-A")
    document = repo.check()
    assert {"rules", "debug-leftover", "narration"} <= gaps(document)
    assert any("does not accept: 1" in limit for limit in document["limits"])


def test_a_name_that_is_no_text_in_a_diff() -> None:
    diff = b"--- /dev/null\n+++ b/evil\xe9.py\n@@ -0,0 +1 @@\n+x = 1\n"
    assert (parse_diff(diff).files, parse_diff(diff).refused) == ((), 1)
    assert read_diff(diff, "x").refused == 1


def test_the_configuration_of_the_change_hides_nothing(repo: Repo) -> None:
    repo.commit({"app.py": APP})
    for text in ('exclude = ["app.py"]', "parse_timeout_seconds = 0.000001"):
        repo.stage(
            {
                "shop/price.py": "def cost(prices):\n    return sum(prices)\n",
                "codestrata.toml": f"[ingest]\n{text}\n",
            }
        )
        assert "change/broken-use" in rules(repo.check())


def test_a_bad_configuration_of_before_is_named_without_the_temporary_folder(repo: Repo) -> None:
    repo.commit({"codestrata.toml": "[ai]\nx = 1\n"})
    repo.stage({"app.py": "x = 2\n"})
    with pytest.raises(ConfigError, match=r"^from before the change, codestrata\.toml: "):
        repo.check()


@pytest.mark.parametrize("path", ["deploy.yaml", "app.properties"])
def test_a_file_without_a_language_that_cannot_be_read(repo: Repo, path: str) -> None:
    repo.stage({path: "a: b\0\npassword: x\n"})
    document = repo.check()
    assert outcomes(document)["rules"] == "partial"
    repo.stage({path: "a: b\n"})
    assert outcomes(repo.check())["rules"] == "clean"


def test_a_large_file_without_a_language(repo: Repo) -> None:
    repo.stage({"deploy.yaml": "# comment\n" * 200_000})
    document = repo.check()
    assert outcomes(document)["rules"] == "partial"
    assert any("not read: deploy.yaml" in limit for limit in document["limits"])


def test_a_picture_is_no_gap(repo: Repo) -> None:
    (repo.root / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\0\0\0" * 9)
    repo.git("add", "-A")
    assert gaps(repo.check()) == set()


def test_a_finding_does_not_hide_a_gap(repo: Repo) -> None:
    repo.stage({"new.py": UNSAFE, "broken.py": "def f(:\n"})
    document = repo.check()
    assert INJECTION in rules(document)
    assert outcomes(document)["rules"] == "found"
    assert "rules" in gaps(document)


def test_files_that_no_rule_reads_are_named(repo: Repo) -> None:
    repo.stage({"vendor/run.py": UNSAFE, "main.go": "package main\n"})
    limits = " ".join(repo.check()["limits"])
    assert "no rule checks: vendor/run.py" in limits
    assert "without rules for code: go" in limits


@pytest.mark.parametrize("text", ["# total was removed\n", '"""Was total."""\n', ""])
def test_a_comment_does_not_hide_a_removed_name(repo: Repo, text: str) -> None:
    repo.commit({"app.py": APP})
    repo.stage({"shop/price.py": f"{text}def cost(prices):\n    return sum(prices)\n"})
    assert "change/broken-use" in rules(repo.check())


def test_a_name_in_a_list_is_still_there(repo: Repo) -> None:
    repo.commit({"app.py": APP})
    repo.stage({"shop/price.py": '__all__ = ["total"]\ncost = 1\n'})
    assert "change/broken-use" not in rules(repo.check())


def test_a_comment_does_not_hide_a_missing_name(repo: Repo) -> None:
    repo.commit({"shop/price.py": f"# no nothing here, see globals()\n{CODE}"})
    repo.stage({"app.py": "from shop.price import nothing\n"})
    assert "change/phantom-import" in rules(repo.check())


@pytest.mark.parametrize(
    "line",
    ["# " + " " * 300_000 + "x", "debugger" + " " * 300_000 + "x", "/*" * 150_000],
    ids=["comment", "debugger", "stars"],
)
def test_long_lines_take_no_long_time(repo: Repo, line: str) -> None:
    diff = f"--- a/web/a.ts\n+++ b/web/a.ts\n@@ -0,0 +1 @@\n+{line}\n".encode()
    start = time.monotonic()
    repo.check(read_diff(diff, "x"), context="<!--" * 200_000)
    assert time.monotonic() - start < 10


def test_an_exception_covers_one_finding_and_not_the_next(repo: Repo) -> None:
    handler = "def {}():\n    try:\n        f()\n    except Exception:\n        pass\n\n\n"
    repo.stage({"app.py": handler.format("one")})
    (first,) = [f for f in repo.check()["findings"] if f["rule_id"] == "change/swallowed-error"]
    entry = {
        "id": "ex-1",
        "finding_id": first["id"],
        "rule_id": first["rule_id"],
        "path": first["path"],
        "status": "approved",
        "reason": "false_positive",
        "rationale": "It may fail.",
        "approver": "Ada",
        "approved_at": "2027-01-01",
        "expires_at": "2027-03-01",
    }
    repo.git("reset", "-q", "--hard")
    repo.commit({".codestrata/exceptions.yaml": json.dumps({"exceptions": [entry]})})
    repo.stage({"app.py": handler.format("one") + handler.format("two")})
    document = repo.check()
    statuses = [
        f["status"] for f in document["findings"] if f["rule_id"] == "change/swallowed-error"
    ]
    assert not document["exceptions"]["problems"], document["exceptions"]
    assert sorted(statuses) == [FindingStatus.EXCEPTED, FindingStatus.OPEN]


def test_one_large_file_under_many_names(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codestrata.diff.changes._MAX_TOTAL", 5_000)
    repo.stage({f"f{n}.py": "x = 1\n" * 300 for n in range(5)})
    document = repo.check()
    assert "rules" in gaps(document)
    assert any("not read: f2.py, f3.py, f4.py" in limit for limit in document["limits"])


def test_an_object_that_is_missing_is_a_gap(repo: Repo) -> None:
    repo.stage({"app.py": "x = 2\n"})
    blob = repo.git("rev-parse", ":app.py")
    (repo.root / ".git/objects" / blob[:2] / blob[2:]).unlink()
    assert "rules" in gaps(repo.check())


def test_git_that_fails_is_explained(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object) -> None:
        raise GitError("git took too long")

    change = read_staged(repo.root)
    monkeypatch.setattr("codestrata.diff.changes.read_blobs", fail)
    with pytest.raises(ChangeError, match="took too long"):
        repo.check(change)


# --- Results of other tools


def sarif(folder: Path, *results: str, **run: Any) -> Path:
    path = folder / "a.sarif"
    found = [
        {
            "ruleId": "py/x",
            "message": {"text": "Bad"},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": uri},
                        "region": {"startLine": 1, "endLine": 2_000_000_000},
                    }
                }
            ],
        }
        for uri in results
    ]
    data = {"tool": {"driver": {"name": "CodeQL"}}, "results": found, **run}
    path.write_text(json.dumps({"version": "2.1.0", "runs": [data] if run is not None else []}))
    return path


def imported(repo: Repo, file: Path) -> tuple[str, bool]:
    document = repo.check("HEAD~1..HEAD", sarif=[file])
    check = next(check for check in document["checks"] if check["name"] == "imported")
    return check["outcome"], check["is_gap"]


def test_results_that_prove_nothing(repo: Repo, tmp_path: Path) -> None:
    old = [{"revisionId": repo.git("rev-parse", "HEAD")}]
    repo.commit({"app.py": "x = 2\n"})
    new = [{"revisionId": repo.git("rev-parse", "HEAD")}]
    provenance = "versionControlProvenance"
    # The tool saw the code of before, and nothing says that it saw this one.
    assert imported(repo, sarif(tmp_path, **{provenance: old})) == ("partial", True)
    assert imported(repo, sarif(tmp_path, "shop/price.py", **{provenance: old})) == (
        "partial",
        True,
    )
    # The paths are those of a container.
    assert imported(repo, sarif(tmp_path, "/src/app.py", **{provenance: new})) == ("partial", True)
    other = {"tool": {"driver": {"name": "Nobody"}}, provenance: new}
    assert imported(repo, sarif(tmp_path, **other)) == ("partial", True)
    empty = tmp_path / "empty.sarif"
    empty.write_text('{"version": "2.1.0", "runs": []}')
    assert imported(repo, empty) == ("partial", True)
    # And these are fine.
    assert imported(repo, sarif(tmp_path, **{provenance: new})) == ("clean", False)
    assert imported(repo, sarif(tmp_path, "shop/price.py", **{provenance: new})) == ("clean", False)
    assert imported(repo, sarif(tmp_path, "app.py", **{provenance: new})) == ("found", False)


def test_an_old_result_about_a_file_that_is_gone_proves_nothing(repo: Repo, tmp_path: Path) -> None:
    old = [{"revisionId": repo.git("rev-parse", "HEAD")}]
    repo.commit({"app.py": "x = 2\n"})
    file = sarif(tmp_path, "gone.py", versionControlProvenance=old)
    assert imported(repo, file) == ("partial", True)


def test_a_rule_of_another_tool_with_our_name(repo: Repo, tmp_path: Path) -> None:
    repo.commit({"app.py": "x = 1\n\n\ny = 1\n"})
    new = repo.commit({"app.py": "x = 1\n\n\ny = 2\n"})
    file = sarif(tmp_path, "app.py", versionControlProvenance=[{"revisionId": new}])
    data = json.loads(file.read_text())
    result = data["runs"][0]["results"][0]
    result["ruleId"] = "change/debug-leftover"
    result["locations"][0]["physicalLocation"]["region"] = {"startLine": 1}
    file.write_text(json.dumps(data))
    document = repo.check("HEAD~1..HEAD", sarif=[file])
    assert "change/debug-leftover" not in rules(document)
    assert outcomes(document)["debug-leftover"] == "clean"


@pytest.mark.parametrize(
    ("module", "path", "expected"),
    [
        ("mcp.server.exceptions", "shop/rules/exceptions.py", False),
        ("shop.rules.exceptions", "shop/rules/exceptions.py", True),
        ("rules.exceptions", "src/rules/exceptions.py", True),
        (".exceptions", "shop/rules/exceptions.py", True),
        ("exceptions", "shop/rules/exceptions.py", True),
        ("shop.rules", "shop/rules/__init__.py", True),
        ("./price.js", "web/price.ts", True),
        ("../lib/price", "lib/price.ts", True),
        ("@/price", "src/price.ts", True),
        ("~/lib/price", "src/lib/price.ts", True),
        ("other/price", "src/lib/price.ts", False),
        ("..", "shop/__init__.py", False),
    ],
)
def test_which_file_a_module_means(module: str, path: str, expected: bool) -> None:
    assert is_name_of(module, path) is expected


def test_a_package_with_a_module_of_the_same_name(repo: Repo) -> None:
    repo.commit({"shop/errors.py": "class Missing(Exception):\n    pass\n"})
    repo.stage({"app.py": "from shop.errors import Missing\nfrom pip.errors import Broken\n"})
    assert "change/phantom-import" not in rules(repo.check())
    repo.stage({"app.py": "from shop.errors import Broken\n"})
    assert "change/phantom-import" in rules(repo.check())


# --- What is on the disk and not in the change


RENAMED = "def cost(prices):\n    return sum(prices)\n"


def test_a_use_that_is_corrected_only_on_the_disk(repo: Repo) -> None:
    repo.commit({"app.py": APP})
    repo.stage({"shop/price.py": RENAMED})
    (repo.root / "app.py").write_text(APP.replace("total", "cost"))
    document = repo.check()
    assert outcomes(document)["broken-use"] == "partial"
    assert gaps(document) == {"broken-use"}
    reason = next(c["reason"] for c in document["checks"] if c["name"] == "broken-use")
    assert reason.endswith(": app.py")
    repo.git("add", "-A")
    assert gaps(repo.check()) == set()


def test_a_use_in_a_file_that_is_deleted_only_on_the_disk(repo: Repo) -> None:
    repo.commit({"app.py": APP})
    repo.stage({"shop/price.py": RENAMED})
    (repo.root / "app.py").unlink()
    assert gaps(repo.check()) == {"broken-use"}


def test_a_use_that_is_only_on_the_disk(repo: Repo) -> None:
    repo.stage({"shop/price.py": RENAMED})
    (repo.root / "draft.py").write_text(APP)
    (repo.root / "app.py").write_text(APP)
    document = repo.check()
    assert "change/broken-use" not in rules(document)
    assert gaps(document) == set()


def test_an_importer_that_is_corrected_only_on_the_disk(repo: Repo) -> None:
    repo.commit({"app.py": APP})
    repo.stage({"shop/price.py": None})
    (repo.root / "app.py").write_text("x = 1\n")
    assert gaps(repo.check()) == {"phantom-import"}


def test_other_edits_on_the_disk_are_no_gap(repo: Repo) -> None:
    repo.commit({"app.py": APP, "other.py": "y = 1\n"})
    repo.stage({"shop/price.py": CODE + "\n\n" + RENAMED})
    (repo.root / "app.py").write_text(APP + "\n\nz = 1\n")
    (repo.root / "other.py").write_text("y = 2\n")
    document = repo.check()
    assert document["findings"] == []
    assert gaps(document) == set()


@pytest.mark.parametrize("line", ["from shop.new import x", "from shop import new"])
def test_a_new_file_that_nobody_staged(repo: Repo, line: str) -> None:
    repo.commit({"shop/__init__.py": ""})
    repo.stage({"app.py": f"{line}\n"})
    (repo.root / "shop/new.py").write_text("x = 1\n")
    (finding,) = repo.check()["findings"]
    assert finding["rule_id"] == "change/phantom-import"
    assert finding["message"].startswith("shop/new.py is imported here and is on the disk, but")
    repo.git("add", "-A")
    assert repo.check()["findings"] == []


def test_a_generated_file_that_git_ignores(repo: Repo) -> None:
    repo.commit({".gitignore": "shop/new.py\n"})
    repo.stage({"app.py": "from shop.new import x\n"})
    (repo.root / "shop/new.py").write_text("x = 1\n")
    assert repo.check()["findings"] == []


def test_an_import_of_a_file_that_is_deleted_only_on_the_disk(repo: Repo) -> None:
    repo.stage({"app.py": "from shop.price import total\n"})
    (repo.root / "shop/price.py").unlink()
    assert repo.check()["findings"] == []


def test_a_name_that_is_new_only_on_the_disk(repo: Repo) -> None:
    repo.stage({"app.py": "from shop.price import cost\n"})
    (repo.root / "shop/price.py").write_text(RENAMED)
    assert rules(repo.check()) == ["change/phantom-import"]


# --- Bytes, links and limits


def test_a_test_that_becomes_a_link_is_deleted(repo: Repo) -> None:
    repo.commit({"tests/test_a.py": "def test_a():\n" + "    assert f()\n" * 8})
    (repo.root / "tests/test_a.py").unlink()
    (repo.root / "tests/test_a.py").symlink_to("../app.py")
    repo.stage({".gitattributes": "*.py -diff\n", "app.py": "x = 2\n"})
    document = repo.check()
    assert "change/test-deleted" in rules(document)
    assert any("not followed: tests/test_a.py" in limit for limit in document["limits"])


def test_a_rename_among_many_hidden_files(repo: Repo) -> None:
    body = "def test_a():\n" + "".join(f"    x{n} = f({n})\n" for n in range(40))
    repo.commit(
        {"tests/a.py": body + "    assert f()\n" * 8}
        | {f"m/f{n}.py": "x = 1\n" for n in range(600)}
    )
    (repo.root / "tests/a.py").unlink()
    changed = {f"m/f{n}.py": "x = 2\n" for n in range(600)}
    repo.stage({".gitattributes": "*.py -diff\n", "tests/z.py": body} | changed)
    assert "change/assertions-removed" in rules(repo.check())


@pytest.mark.parametrize("path", ["deploy", "server.pem", "NOTES.md"])
def test_one_byte_does_not_hide_a_file_without_a_language(repo: Repo, path: str) -> None:
    repo.stage({path: "a\n" * 9_000 + "\0"})
    document = repo.check()
    assert "rules" in gaps(document)
    assert any(f"not read: {path}" in limit for limit in document["limits"])


def test_a_picture_is_named(repo: Repo) -> None:
    repo.stage({"logo.png": "a\0"})
    document = repo.check()
    assert gaps(document) == set()
    assert any("without text, which no rule checks: logo.png" in x for x in document["limits"])


def test_a_list_of_packages_that_cannot_be_read(repo: Repo) -> None:
    repo.stage({"requirements.txt": f"evil @ https://example.com/{'a' * 1_100}.whl\n"})
    document = repo.check()
    assert outcomes(document)["needless-dependency"] == "partial"
    assert "needless-dependency" in gaps(document)


def test_the_configured_size_counts_for_all_checks(repo: Repo) -> None:
    repo.commit({"codestrata.toml": "[ingest]\nmax_file_bytes = 8388608\n"})
    repo.stage({"big.py": "# " + "a" * 5_000_000 + "\nbreakpoint()\n"})
    assert "change/debug-leftover" in rules(repo.check())


def test_a_check_that_takes_too_long_is_a_gap(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(*_: object) -> None:
        raise TimeoutError

    monkeypatch.setattr("codestrata.diff.slop_checks.parse_source", slow)
    repo.stage({"app.py": "x = 2\n"})
    assert {"swallowed-error", "debug-leftover"} <= gaps(repo.check())


def test_many_findings_in_one_file_take_no_long_time(repo: Repo) -> None:
    lines = "".join(f"+{line}\n" for line in ["//a=1;", "//a=1;", "//a=1;", "b"] * 10_000)
    diff = f"--- a/web/a.ts\n+++ b/web/a.ts\n@@ -0,0 +1,40000 @@\n{lines}".encode()
    start = time.monotonic()
    document = repo.check(read_diff(diff, "x"))
    assert len(document["findings"]) >= 10_000
    assert time.monotonic() - start < 20
