from __future__ import annotations

from pathlib import Path

from tests.analysis.repository import history, indexed

from codestrata.analysis.hotspots import (
    Coupling,
    Hotspot,
    couplings,
    file_hotspots,
    function_hotspots,
)

SIMPLE = "def f(a):\n    return a\n"
BRANCH = "def g(a):\n    if a:\n        return 1\n    return 2\n"


def test_files_and_functions_are_ranked_by_complexity_and_churn(tmp_path: Path) -> None:
    files = {"a.py": SIMPLE, "b.py": SIMPLE + BRANCH, "c.py": "x = 1\n", "tests/test_a.py": BRANCH}
    with indexed(tmp_path, files) as index:
        index.replace_history(
            {"a.py": history(10), "b.py": history(4), "c.py": history(99)},
            {"a.py::f": 5, "b.py::f": 0, "b.py::g": 3},
            [],
            head="abc complete 1 True",
        )
        result = file_hotspots(index, now=3 * 86_400)
        assert result.ranked == (
            Hotspot("b.py", "b.py", 3, 4, None, "Ada", 2),
            Hotspot("a.py", "a.py", 1, 10, None, "Ada", 2),
            Hotspot("c.py", "c.py", 0, 99, None, "Ada", 2),
        )
        assert (result.ranked[0].value, result.unknown) == (12, ())
        functions = function_hotspots(index, now=None)
        assert [(f.id, f.value) for f in functions.ranked] == [
            ("b.py::g", 6),
            ("a.py::f", 5),
            ("b.py::f", 0),
        ]
        assert functions.ranked[0].staleness_days is None
        one = function_hotspots(index, now=None, path="a.py")
        assert [f.id for f in one.ranked] == ["a.py::f"]
        # A commit from the future has no age.
        assert file_hotspots(index, now=1).ranked[0].staleness_days is None


def test_the_unknown_is_never_ranked(tmp_path: Path) -> None:
    files = {
        "a.py": SIMPLE,
        "binary_history.py": SIMPLE,
        "broken.py": "def f(a):\n    return a\n\n\ndef g(:\n",
        "a.go": "package a\n",
    }
    with indexed(tmp_path, files) as index:
        index.replace_history(
            {
                "a.py": history(1),
                "binary_history.py": history(None),
                "broken.py": history(500),
                "a.go": history(500),
            },
            {"a.py::f": 1},
            [],
            head="abc complete 1 True",
        )
        result = file_hotspots(index, now=None)
        assert [item.id for item in result.ranked] == ["a.py"]
        # A language without a grammar is not a candidate at all.
        assert result.unknown == ("binary_history.py", "broken.py")
        functions = function_hotspots(index, now=None)
        assert [item.id for item in functions.ranked] == ["a.py::f"]
        assert "binary_history.py::f" in functions.unknown


def test_branches_without_a_named_function_and_methods_without_a_body(tmp_path: Path) -> None:
    files = {
        "a.php": "<?php\nif ($a) { run(); }\nif ($b) { run(); }\n",
        "b.ts": "interface P { change(): void }\nfunction f(a: P) { return a ? 1 : 2; }\n",
        "c.js": 'app.get("/", (a, b) => { if (a) { b(); } });\n',
    }
    with indexed(tmp_path, files) as index:
        index.replace_history(dict.fromkeys(files, history(1)), {}, [], head="abc complete 1 True")
        result = file_hotspots(index, now=None)
        assert {item.id: item.complexity for item in result.ranked} == {
            "a.php": 2,
            "b.ts": 2,
            "c.js": 1,
        }
        assert function_hotspots(index, now=None).unknown == ("b.ts::f",)


def test_before_the_history_is_read_nothing_is_ranked(tmp_path: Path) -> None:
    with indexed(tmp_path, {"a.py": SIMPLE}) as index:
        assert file_hotspots(index, now=None).unknown == ("a.py",)


def test_without_a_history_nothing_is_ranked(tmp_path: Path) -> None:
    with indexed(tmp_path, {"a.py": SIMPLE}) as index:
        index.replace_history(None, None, [], head="abc complete 1 True")
        assert file_hotspots(index, now=None).unknown == ("a.py",)
        assert couplings(index) == ()


def test_couplings_tell_whether_the_code_is_linked(tmp_path: Path) -> None:
    files = {"a.py": SIMPLE, "b.py": "from a import f\n\n\ndef h():\n    return f(1)\n", "c.py": ""}
    with indexed(tmp_path, files) as index:
        rows = [("a.py", "b.py", 4, 0.8), ("a.py", "c.py", 9, 0.9), ("b.py", "c.py", 3, 0.2)]
        index.replace_history(None, None, rows, head="abc complete 1 True")
        assert couplings(index) == (
            Coupling("a.py", "c.py", 9, 0.9, False),
            Coupling("a.py", "b.py", 4, 0.8, True),
        )
