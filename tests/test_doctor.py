"""`codestrata doctor`: every check with something right and something wrong."""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from tests.diff.repository import Repo
from tests.test_cli import Run, run

from codestrata import doctor
from codestrata.db import INDEX_DIRECTORY, INDEX_NAME
from codestrata.ingest import parser
from codestrata.rules.exceptions import FILE_NAME

__all__ = ["run"]
type Doctor = Callable[..., tuple[int, dict[str, tuple[str, str]]]]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return Repo(tmp_path / "shop", {"shop.py": "a = 1\n"}).root


@pytest.fixture
def examine(run: Run, root: Path) -> Doctor:
    def call(*options: object, folder: Path = root) -> tuple[int, dict[str, tuple[str, str]]]:
        code, out, err = run("doctor", folder, "--json", *options)
        document: dict[str, Any] = json.loads(out)
        assert (document["schema"], document["ok"], err) == ("codestrata.doctor/v1", code == 0, "")
        return code, {c["name"]: (c["status"], c["detail"]) for c in document["checks"]}

    return call


def test_all_is_ready_and_nothing_is_written(run: Run, root: Path, examine: Doctor) -> None:
    code, checks = examine()
    assert code == 0
    assert list(checks) == ["python", "git", "grammars", "config", "exceptions", "index", "mcp"]
    assert {status for status, _ in checks.values()} == {"ok"}
    assert sorted(path.name for path in root.iterdir()) == [".git", "shop.py"]
    code, out, _ = run("doctor", root)
    assert (code, out.count("\n"), out.endswith("\nReady.\n")) == (0, 9, True)


def test_files_that_are_there_and_right(run: Run, root: Path, examine: Doctor) -> None:
    run("init", root)
    run("assess", root)
    before = sorted(path.name for path in (root / INDEX_DIRECTORY).iterdir())
    checks = examine()[1]
    assert sorted(path.name for path in (root / INDEX_DIRECTORY).iterdir()) == before
    assert checks["config"] == ("ok", "codestrata.toml is valid")
    assert checks["exceptions"] == ("ok", f"{FILE_NAME} is valid, entries: 0")
    assert checks["index"] == ("ok", ".codestrata/index.db is sound, schema 1")


def test_configuration(run: Run, root: Path, examine: Doctor, tmp_path: Path) -> None:
    (root / "codestrata.toml").write_text("[report]\n")
    code, checks = examine()
    assert (code, checks["config"][0], "v0.3.1" in checks["config"][1]) == (1, "failed", True)
    assert "Not ready." in run("doctor", root)[1]
    config = tmp_path / "mine.toml"
    config.write_text("")
    assert examine("-c", config)[0] == 0
    assert examine("--config", tmp_path / "none.toml")[0] == 1


def test_exceptions(root: Path, examine: Doctor) -> None:
    (root / FILE_NAME).parent.mkdir()
    (root / FILE_NAME).write_text("exceptions: 5\n")
    assert examine()[1]["exceptions"][0] == "failed"
    entry = {
        "id": "ex-1a2b3c",
        "finding_id": "a" * 64,
        "reason": "false_positive",
        "rationale": "The name comes from a fixed list.",
        "status": "approved",
        "approver": "Ada",
        "approved_at": "2025-01-02",
        "expires_at": "2025-02-01",
    }
    (root / FILE_NAME).write_text(json.dumps({"exceptions": [entry]}))
    code, checks = examine()
    assert (code, checks["exceptions"][0]) == (0, "warning"), checks
    assert checks["exceptions"][1].endswith("entries: 1, of which 1 expired")


def test_an_index_that_cannot_be_used_is_made_anew(run: Run, root: Path, examine: Doctor) -> None:
    run("assess", root)
    path = root / INDEX_DIRECTORY / INDEX_NAME
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    connection.close()
    before = path.read_bytes()
    code, checks = examine()
    assert (code, checks["index"][0]) == (0, "warning")
    assert "newer CodeStrata" in checks["index"][1]
    assert path.read_bytes() == before
    path.write_bytes(b"no database " * 1000)
    assert examine()[1]["index"][0] == "warning"
    assert run("assess", root)[0] == 0
    assert examine()[1]["index"][0] == "ok"


def test_a_damaged_index_is_found(run: Run, root: Path, examine: Doctor) -> None:
    run("assess", root)
    path = root / INDEX_DIRECTORY / INDEX_NAME
    with sqlite3.connect(path) as connection:
        size = connection.execute("PRAGMA page_size").fetchone()[0]
        page = connection.execute(
            "SELECT rootpage FROM sqlite_master WHERE name = 'files'"
        ).fetchone()[0]
    connection.close()
    content = bytearray(path.read_bytes())
    content[(page - 1) * size : page * size] = b"\xff" * size
    path.write_bytes(content)
    assert examine()[1]["index"][0] == "warning"


def test_a_link_in_place_of_the_index(root: Path, examine: Doctor, tmp_path: Path) -> None:
    (tmp_path / "other").mkdir()
    (root / INDEX_DIRECTORY).symlink_to(tmp_path / "other")
    code, checks = examine()
    assert (code, checks["index"][0], "not a link" in checks["index"][1]) == (1, "failed", True)
    (root / INDEX_DIRECTORY).unlink()
    (root / INDEX_DIRECTORY).mkdir()
    (root / INDEX_DIRECTORY / INDEX_NAME).symlink_to(tmp_path / "file")
    assert examine()[0] == 1


def test_a_folder_that_cannot_be_written(examine: Doctor, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codestrata.doctor.os.access", lambda *_: False)
    code, checks = examine()
    assert (code, checks["index"]) == (1, ("failed", ".codestrata cannot be written here"))


def test_git(examine: Doctor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "plain").mkdir()
    code, checks = examine(folder=tmp_path / "plain")
    assert (code, checks["git"][0], "repository" in checks["git"][1]) == (0, "warning", True)
    monkeypatch.setenv("PATH", "")
    code, checks = examine()
    assert (code, checks["git"][0], "not installed" in checks["git"][1]) == (0, "warning", True)


def test_an_old_python(examine: Doctor, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "_OLDEST_PYTHON", (3, 99))
    code, checks = examine()
    assert (code, checks["python"][0]) == (1, "failed")


def test_grammars(run: Run, root: Path, examine: Doctor, monkeypatch: pytest.MonkeyPatch) -> None:
    found = parser.version

    def version(package: str) -> str:
        if package == "tree-sitter-java":
            raise PackageNotFoundError(package)
        return "9.9.9" if package == "tree-sitter-php" else found(package)

    monkeypatch.setattr(parser, "version", version)
    code, checks = examine()
    assert (code, checks["grammars"][0]) == (1, "failed")
    assert "tree-sitter-java is not installed" in checks["grammars"][1]
    assert "tree-sitter-php is 9.9.9, not " in checks["grammars"][1]
    # An assessment says so in a line, too.
    code, out, err = run("assess", root)
    assert (code, out, err.startswith("codestrata: ")) == (2, "", True)
    monkeypatch.undo()
    monkeypatch.setitem(sys.modules, "tree_sitter_java", None)
    parser._grammar.cache_clear()
    problems = parser.grammar_problems()
    assert (len(problems), "java does not load" in problems[0]) == (1, True)


@pytest.mark.parametrize(
    ("missing", "status"),
    [("mcp.server", "not_installed"), ("codestrata.analysis.dead_code", "warning")],
)
def test_the_optional_mcp_package(
    examine: Doctor, monkeypatch: pytest.MonkeyPatch, missing: str, status: str
) -> None:
    monkeypatch.delitem(sys.modules, "codestrata.mcp.server", raising=False)
    monkeypatch.setitem(sys.modules, missing, None)
    code, checks = examine()
    assert (code, checks["mcp"][0]) == (0, status)
    assert "codestrata[mcp]" in checks["mcp"][1]


def test_another_version_of_mcp(examine: Doctor, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "codestrata.mcp.server", raising=False)
    monkeypatch.setitem(sys.modules, "mcp.server", ModuleType("mcp.server"))
    checks = examine()[1]
    assert (checks["mcp"][0], "MCPServer" in checks["mcp"][1]) == ("warning", True)


def test_a_grammar_that_does_not_load_ends_the_run(
    run: Run, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Otherwise, all Java files would be unknown, and `--fail-on` could pass.
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken/tree_sitter_java.py").write_text("raise ImportError('wrong platform')\n")
    monkeypatch.syspath_prepend(tmp_path / "broken")
    monkeypatch.delitem(sys.modules, "tree_sitter_java", raising=False)
    parser._grammar.cache_clear()
    assert run("assess", root)[0] == 0
    (root / "A.java").write_text("class A {}\n")
    code, out, err = run("assess", root, "--fail-on", "high")
    assert (code, out) == (2, "")
    assert "codestrata: the grammar for java does not load: wrong platform" in err


def test_an_index_that_another_process_uses(run: Run, root: Path, examine: Doctor) -> None:
    run("assess", root)
    other = sqlite3.connect(root / INDEX_DIRECTORY / INDEX_NAME)
    other.execute("UPDATE meta SET value = 'x' WHERE key = 'none'")
    assert examine()[1]["index"][0] == "ok"
    other.close()


def test_texts_are_masked(root: Path, examine: Doctor) -> None:
    key = "AKIA" + "Q3EGR7XZ2LMN4PQW"
    (root / "codestrata.toml").write_text(f"{key} = 1\n")
    detail = examine()[1]["config"][1]
    assert (key in detail, "AKIA" in detail) == (False, True)
