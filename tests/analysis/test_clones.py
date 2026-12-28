from __future__ import annotations

from pathlib import Path

import pytest
from tests.analysis.repository import indexed

from codestrata.analysis.clones import MIN_LINES, Clone, find_clones


def block(name: str = "total", number: int = 1, lines: int = 8) -> str:
    """Code of one function. Every line has about ten tokens and is unique in the block."""

    return "".join(
        f"    {name}{n} = {name}{n - 1} + price{n}(cart, {number}, 'text {number}')\n"
        for n in range(lines)
    )


def test_a_copy_with_other_literals_and_comments(tmp_path: Path) -> None:
    first = f"def pay(cart):\n{block()}"
    lines = block(number=2).splitlines(keepends=True)
    second = (
        f"import os\n\n\ndef buy(cart):\n{''.join([*lines[:3], '    # Why\n', '\n', *lines[3:]])}"
    )
    with indexed(tmp_path, {"a.py": first, "b.py": second}) as index:
        result = find_clones(index)
    assert result.clones == (
        Clone("a.py", 2, 9, "b.py", 5, 14, 8, 98),
        Clone("b.py", 5, 14, "a.py", 2, 9, 8, 98),
    )
    # The line with `def` is not a copy, and the import does not count.
    assert result.ratios == {"a.py": round(8 / 9, 6), "b.py": round(8 / 9, 6)}


@pytest.mark.parametrize(
    "other",
    [
        block("sum"),  # Other names are other code.
        block(lines=MIN_LINES - 1),
        "".join(f"    x{n}()\n" for n in range(9)),
    ],
)
def test_what_is_not_a_copy(tmp_path: Path, other: str) -> None:
    files = {"a.py": f"def f():\n{block()}", "b.py": f"def g():\n{other}"}
    with indexed(tmp_path, files) as index:
        assert find_clones(index).clones == ()


def test_short_lines_need_enough_tokens(tmp_path: Path) -> None:
    few = "".join(f"    x{n}()\n" for n in range(9))
    with indexed(tmp_path, {"a.py": f"def f():\n{few}", "b.py": f"def g():\n{few}"}) as index:
        assert find_clones(index).clones == ()


def test_imports_and_docstrings_are_not_copies(tmp_path: Path) -> None:
    imports = "".join(f"from package.module{n} import (a{n}, b{n}, c{n}, d{n})\n" for n in range(9))
    words = "\n".join(f"One two three four five six seven eight nine {n}." for n in range(9))
    text = f'"""{words}"""\n{imports}'
    with indexed(tmp_path, {"a.py": text, "b.py": text}) as index:
        assert find_clones(index).clones == ()


def test_copies_in_one_file_do_not_overlap(tmp_path: Path) -> None:
    same = "    add(first, second, third, fourth)\n" * 30
    files = {
        "a.py": f"def f():\n{block()}\n\ndef g():\n{block()}",
        # Repeated lines are a copy of each other, but a piece is never compared with itself.
        "b.py": f"def h():\n{same}",
    }
    with indexed(tmp_path, files) as index:
        result = find_clones(index)
    assert [c for c in result.clones if c.path == "a.py"] == [
        Clone("a.py", 2, 9, "a.py", 13, 20, 8, 98),
        Clone("a.py", 13, 20, "a.py", 2, 9, 8, 98),
    ]
    for clone in result.clones:
        if clone.path == clone.other_path:
            assert clone.line_end < clone.other_start or clone.other_end < clone.line_start
    assert all(0 <= ratio <= 1 for ratio in result.ratios.values())


def test_roles_are_compared_separately(tmp_path: Path) -> None:
    code = f"def f():\n{block()}"
    files = {"a.py": code, "tests/test_a.py": code, "vendor/a.py": code, "vendor/b.py": code}
    with indexed(tmp_path, files) as index:
        result = find_clones(index)
    assert (result.clones, set(result.ratios)) == ((), {"a.py", "tests/test_a.py"})


def test_many_copies_take_linear_time(tmp_path: Path) -> None:
    code = f"def f():\n{block(lines=40)}"
    with indexed(tmp_path, {f"m{n}.py": code for n in range(200)}) as index:
        result = find_clones(index)
    assert len(result.clones) == 200
    assert set(result.ratios.values()) == {1.0}


@pytest.mark.parametrize(
    ("path", "line"),
    [
        ("{}.js", "s.replace(/\"/g, {}{}).replace(/\"/g, 'x');\n"),
        ("{}.cs", 'Copy(@"C:\\in\\", {}{}, "x", 1, 2, 3);\n'),
    ],
)
def test_a_quote_in_a_pattern_hides_no_names(tmp_path: Path, path: str, line: str) -> None:
    files = {}
    for name in ("alpha", "beta"):
        lines = "".join(line.format(name, number) for number in range(12))
        files[path.format(name)] = f"class {name} {{ void f() {{\n{lines}}} }}\n"
        if path.endswith("js"):
            files[path.format(name)] = lines
    with indexed(tmp_path, files) as index:
        assert find_clones(index).clones == ()
