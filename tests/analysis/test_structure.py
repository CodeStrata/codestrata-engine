from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from tests.analysis.repository import history, indexed

from codestrata.analysis.structure import read_structure
from codestrata.analysis.supply_chain import read_supply_chain
from codestrata.rules.model import Signal


def read(root: Path, files: dict[str, str], layers: Sequence[str] = ()) -> list[Signal]:
    with indexed(root, files) as index:
        read_supply_chain(root, index)
        return read_structure(root, index, layers=layers)


def of(signals: list[Signal], name: str) -> list[Signal]:
    return [signal for signal in signals if signal.name == name]


def test_files_that_import_each_other(tmp_path: Path) -> None:
    files = {
        "a.py": "import b\n",
        "b.py": "import c\n",
        "c.py": "import a\n",
        "d.py": "import a\nimport e\n",
        "e.py": "x = 1\n",
        "p.py": "import q\n",
        "q.py": "import p\n",
    }
    cycles = of(read(tmp_path, files), "import-cycle")
    assert [(s.path, s.values["count"]) for s in cycles] == [("a.py", "3"), ("p.py", "2")]
    assert cycles[0].values["files"] == "a.py, b.py, c.py"


def test_fan_out_has_a_limit(tmp_path: Path) -> None:
    files = {f"m{n}.py": "x = 1\n" for n in range(21)}
    lines = [f"import m{n}\n" for n in range(21)]
    signals = read(tmp_path, files | {"a.py": "".join(lines), "b.py": "".join(lines[:20])})
    assert [s.path for s in of(signals, "fan-out")] == ["a.py"]


def test_concentration_needs_enough_files(tmp_path: Path) -> None:
    files = {"big.py": "x = 1\n" * 100} | {f"m{n}.py": "x = 1\n" for n in range(9)}
    assert [s.path for s in of(read(tmp_path / "a", files), "concentration")] == ["big.py"]
    files.pop("m0.py")
    assert not of(read(tmp_path / "b", files), "concentration")


def test_boundaries_layers_and_frameworks(tmp_path: Path) -> None:
    files = {
        "api/a.py": "from internal import x\nfrom domain import y\n",
        "internal/__init__.py": "x = 1\n",
        "domain/__init__.py": "y = 1\n",
        "domain/b.py": "import api.a\nimport flask.views\nimport flask\nimport json\n",
        "web/c.py": "import flask\n",
    }
    signals = read(tmp_path, files, layers=["api", "domain/"])
    assert [(s.path, s.subject) for s in of(signals, "api-uses-internal")] == [
        ("api/a.py", "internal/__init__.py")
    ]
    assert [(s.path, s.subject) for s in of(signals, "layer-direction")] == [
        ("domain/b.py", "api/a.py")
    ]
    assert [(s.path, s.subject) for s in of(signals, "framework-in-domain")] == [
        ("domain/b.py", "flask")
    ]


def test_hotspots_need_a_history(tmp_path: Path) -> None:
    code = "def f(x):\n    if x:\n        return 1\n"
    with indexed(tmp_path, {"a.py": code, "b.py": code}) as index:
        assert not of(read_structure(tmp_path, index), "hotspot")
        index.replace_history(
            {"a.py": history(5), "b.py": history(0)}, {}, [], head="abc complete 1 True"
        )
        assert [s.path for s in of(read_structure(tmp_path, index), "hotspot")] == ["a.py"]


BRANCH = "def f(x):\n    if x:\n        return 1\n"


def test_code_without_a_test(tmp_path: Path) -> None:
    files = {"a.py": BRANCH, "b.py": BRANCH, "c.py": "x = 1\n"}
    assert not of(read(tmp_path / "a", files), "untested-files")
    files["tests/test_a.py"] = "import a\ndef test_a():\n    a.f(1)\n"
    (signal,) = of(read(tmp_path / "b", files), "untested-files")
    assert signal.values == {"count": "1", "total": "2", "files": "b.py"}


def test_a_test_file_without_tests(tmp_path: Path) -> None:
    files = {
        "tests/test_a.py": "x = 1\n",
        "tests/test_b.py": "def test_b(): ...\n",
        "tests/helper.py": "x = 1\n",
        "a.test.ts": "it('a', () => {});\n",
        "ATest.java": "class ATest { @Test void a() {} }\n",
        "BTest.java": "class BTest { void a() {} }\n",
    }
    found = of(read(tmp_path, files), "test-file-without-tests")
    # The class of a JUnit 3 test has the name alone, so it stays silent.
    assert [s.path for s in found] == ["tests/test_a.py"]


WORKFLOW = ".github/workflows/a.yml"


def test_tests_that_ci_does_not_run(tmp_path: Path) -> None:
    files = {
        "requirements.txt": "pytest==9.0\n",
        "test_a.py": "def test_a(): ...\n",
        ".coveragerc": "[run]\n",
    }

    def names(folder: str, workflow: str | None, *, is_whole: bool = True) -> set[str]:
        root = tmp_path / folder
        (root / ".git").mkdir(parents=True) if is_whole else root.mkdir()
        extra = {} if workflow is None else {WORKFLOW: workflow}
        return {s.name for s in read(root, files | extra)}

    both = {"tests-not-in-ci", "coverage-not-in-ci"}
    assert names("lint", "run: ruff check\n") == both
    assert names("tests", "run: pytest\n") == {"coverage-not-in-ci"}
    assert names("all", "run: pytest --cov\n") == set()
    # What a script or a workflow outside does is unknown, and so is a repository without CI.
    assert names("script", "run: ./ci.sh\n") == set()
    assert names("none", None) == set()
    assert names("part", "run: ruff check\n", is_whole=False) == set()


def test_a_test_tool_without_tests(tmp_path: Path) -> None:
    files = {"package.json": '{"devDependencies": {"jest": "1.0.0"}}', "test_a.py": BRANCH}
    assert [s.subject for s in of(read(tmp_path, files), "test-tool-without-tests")] == ["jest"]
