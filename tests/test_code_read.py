"""EN-35: no Code Health score when less than half of the production code was read."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from tests.rules.repository import write
from tests.test_assessment import document
from tests.test_cli import Run, run

from codestrata.config import Config, IngestConfig
from codestrata.db import open_index
from codestrata.reporting.html import render_report
from codestrata.reporting.topology import build_topology

__all__ = ["run"]


def js(lines: int) -> str:
    return "const a = 1;\n" * lines


def go(lines: int) -> str:
    return "var a = 1\n" * lines


def summary(root: Path, files: dict[str, str], config: Config | None = None) -> dict[str, Any]:
    write(root, files)
    found: dict[str, Any] = document(root, config)["engine"]["summary"]
    return found


@pytest.mark.parametrize(
    ("read", "percent", "status"),
    [
        (0, 0.0, "insufficient_coverage"),
        (2, 2.0, "insufficient_coverage"),
        (49, 49.0, "insufficient_coverage"),
        (50, 50.0, "scored"),
        (100, 100.0, "scored"),
    ],
)
def test_half_of_the_lines_decides(tmp_path: Path, read: int, percent: float, status: str) -> None:
    files = {"a.js": js(read), "b.go": go(100 - read)}
    found = summary(tmp_path, {name: text for name, text in files.items() if text})
    assert (found["prod_coverage_pct"], found["health_status"]) == (percent, status)
    assert (found["code_health"] is None) == (status != "scored")


def test_almost_half_is_not_half(tmp_path: Path) -> None:
    found = summary(tmp_path, {"a.js": js(9_999), "b.go": go(10_001)})
    assert (found["prod_coverage_pct"], found["code_health"]) == (49.9, None)


@pytest.mark.parametrize(("suffix", "language"), [("go", "go"), ("pl", "perl"), ("rb", "ruby")])
def test_many_files_in_a_language_without_a_grammar(
    tmp_path: Path, suffix: str, language: str
) -> None:
    write(tmp_path, {f"m{n}.{suffix}": "x = 1\n" * 3 for n in range(49)} | {"a.js": js(3)})
    found = document(tmp_path)
    text = f"We could read 2% of your code ({language}: 98%)"
    assert found["engine"]["summary"]["code_health"] is None
    assert found["health"]["prod"]["average"] is None
    assert text in found["limits"]
    assert "partial_score" not in json.dumps(found)
    page = render_report(found)
    assert text in page
    assert "10.0" not in page.partition("<main>")[2].partition('id="next"')[0]


def test_what_is_no_program_never_changes_the_share(tmp_path: Path) -> None:
    files = {"a.js": js(1), "b.go": go(2)}
    more = {"c.css": "a{}\n" * 99, "d.html": "<p>\n" * 99, "e.sql": "x\n" * 99, "f.sh": "ls\n" * 99}
    alone = summary(tmp_path / "one", files)
    other = summary(tmp_path / "two", files | more | {"g.md": "x\n" * 99, "h.py": "", "i.rb": ""})
    assert alone["prod_coverage_pct"] == other["prod_coverage_pct"] == 33.3


def test_a_file_that_nobody_could_count_is_named(tmp_path: Path) -> None:
    config = Config(ingest=IngestConfig(max_file_bytes=2_000))
    write(tmp_path, {"a.js": js(2), "b.js": js(900), "c.js": js(900)})
    found = document(tmp_path, config)
    assert found["engine"]["summary"]["health_status"] == "insufficient_coverage"
    assert any("b.js, c.js" in limit for limit in found["limits"])
    assert "We could read 1 of 3 code files (2 files not counted)" in found["limits"]


def test_only_comments_give_no_score_and_no_empty_sentence(tmp_path: Path) -> None:
    write(tmp_path, {"a/__init__.py": "# nothing\n"})
    found = document(tmp_path)
    summary_ = found["engine"]["summary"]
    assert (summary_["code_health"], summary_["health_status"]) == (None, "no_production_code")
    assert "None, so" not in render_report(found)


def test_code_that_was_read_only_in_part_does_not_count(tmp_path: Path) -> None:
    found = summary(tmp_path, {"a.py": "def f(:\n  = (\n" * 5, "b.py": "x = 1\n" * 4})
    assert found["code_health"] is None


def test_without_production_code_the_share_is_unknown(tmp_path: Path) -> None:
    found = summary(tmp_path, {"README.md": "x\n"})
    assert (found["prod_coverage_pct"], found["health_status"]) == (None, "no_production_code")


def test_the_map_and_the_command_line_show_no_number(run: Run, tmp_path: Path) -> None:
    root = tmp_path / "shop"
    write(root, {"a.js": js(2), "b.go": go(98)})
    with open_index(root, fresh=True) as index:
        document_ = build_topology(index, "a")
        assert document_["summary"]["codeRead"] is None  # nothing was read yet
    text = "We could read 2% of your code (go: 98%)"
    for command in ("assess", "health"):
        assert f"Code Health: not shown. {text}" in run(command, root)[1]
    line = json.loads(run("assess", root, "--json-summary")[1])
    assert (line["code_health"], line["prod_coverage_pct"]) == (None, 2.0)
    assert line["health_status"] == "insufficient_coverage"
    topology = json.loads(Path(line["json_report"]).with_name("topology.json").read_text())
    assert (topology["summary"]["avgHealth"], topology["summary"]["codeRead"]) == (None, text)
    assert topology["observations"][0] == f"{text}."


def test_a_score_from_most_of_the_code_says_what_is_missing(run: Run, tmp_path: Path) -> None:
    root = tmp_path / "shop"
    write(root, {"a.js": js(90), "b.go": go(10)})
    shown = run("health", root)[1]
    first = shown.splitlines()[0]
    assert first.startswith("Code Health: ")
    assert first.endswith(" of 10. We could read 90% of your code (go: 10%)")
