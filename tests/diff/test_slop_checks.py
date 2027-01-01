"""Each check with a change that it must report, and with one that is fine."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.diff.repository import Repo, outcomes, rules

from codestrata.diff import slop_checks
from codestrata.diff.changes import read_diff
from codestrata.diff.slop_checks import KINDS

BASE = {
    "shop/__init__.py": "",
    "shop/price.py": "def price(x):\n    return x * 2\n",
    "web/app.ts": "export function start() {}\n",
    "tests/test_price.py": "from shop.price import price\n\n\ndef test_a():\n"
    + "".join(f"    assert price({n}) == {n * 2}\n" for n in range(6)),
    "web/app.test.ts": "import { start } from './app';\n"
    "it('starts', () => { expect(start()).toBe(undefined); });\n",
}


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo", BASE)


def found(document: dict[str, Any], rule: str) -> list[tuple[str, int | None]]:
    assert f"change/{rule}" in {f"change/{name}" for name in KINDS}
    items = [f for f in document["findings"] if f["rule_id"] == f"change/{rule}"]
    outcome = "found" if items else "clean"
    assert outcomes(document)[rule] == outcome
    return [(item["path"], item["line_start"]) for item in items]


def test_a_good_change_is_clean(repo: Repo) -> None:
    repo.stage(
        {
            "shop/price.py": BASE["shop/price.py"] + "\n\ndef tax(x):\n    # The rate of 2026.\n"
            "    return x * 0.2\n",
            "tests/test_price.py": BASE["tests/test_price.py"].replace("price\n", "price, tax\n", 1)
            + "\n\ndef test_tax():\n    assert tax(10) == 2\n",
        }
    )
    document = repo.check(context="Orders need the tax of each item, see the new price list.")
    assert document["findings"] == []
    assert {check["outcome"] for check in document["checks"]} == {"clean"}
    assert outcomes(document)["no-context"] == "clean"


# --- Tests


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("tests/test_b.py", "import pytest\n\n\n@pytest.mark.skip\ndef test_b():\n    f()\n"),
        ("tests/test_b.py", "def test_b():\n    assert True\n"),
        ("tests/test_b.py", "def test_b(self):\n    self.assertTrue(True)\n"),
        ("tests/test_b.py", "def test_b(self):\n    self.assertEqual(1, 1)\n"),
        ("web/b.test.ts", "it.skip('b', () => {});\n"),
        ("web/b.test.ts", "it.only('b', () => { f(); });\n"),
        ("web/b.test.ts", "describe.only('b', () => { f(); });\n"),
        ("web/b.test.ts", "it('b', () => { expect(true).toBe(true); });\n"),
        ("src/test/java/BTest.java", "class BTest {\n  @Disabled\n  @Test void b() { f(); }\n}\n"),
        (
            "tests/BTest.php",
            "<?php class T { function testB() { $this->assertTrue(true); } }\n",
        ),
        ("tests/BTests.cs", "class BTests { [Test] public void B() { Assert.True(true); } }\n"),
    ],
)
def test_a_weakened_test(repo: Repo, path: str, text: str) -> None:
    repo.stage({path: text})
    assert [name for name, _ in found(repo.check(), "test-weakened")] == [path]


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("tests/test_b.py", "def test_b():\n    # assert True\n    assert f() is True\n"),
        ("tests/test_b.py", "def test_b():\n    assert Trueish()\n    assertEqual(1, one())\n"),
        ("web/b.test.ts", "it('only', () => { expect(only()).toBe(true); });\n"),
        ("web/b.test.ts", "// it.only('b')\nit('b', () => { expect('a').toBe(b); });\n"),
        ("shop/skip.py", "import pytest\nmark = pytest.mark.skip\n"),
    ],
)
def test_a_test_that_is_not_weakened(repo: Repo, path: str, text: str) -> None:
    repo.stage({path: text})
    assert found(repo.check(), "test-weakened") == []


def test_an_old_disabled_test_is_not_reported_again(repo: Repo) -> None:
    text = "import pytest\n\n\n@pytest.mark.skip\ndef test_b():\n    f()\n"
    repo.commit({"tests/test_b.py": text})
    repo.stage({"tests/test_b.py": text + "\n\ndef test_c():\n    assert f() == 1\n"})
    document = repo.check()
    assert found(document, "test-weakened") == []
    assert "testing.disabled" not in rules(document)


def test_removed_assertions(repo: Repo) -> None:
    lines = BASE["tests/test_price.py"].splitlines(keepends=True)
    repo.stage({"tests/test_price.py": "".join(lines[:-3])})
    assert found(repo.check(), "assertions-removed") == [("tests/test_price.py", None)]
    # Two are not many, and an assertion can move.
    repo.stage({"tests/test_price.py": "".join(lines[:-2])})
    assert found(repo.check(), "assertions-removed") == []
    moved = "def test_moved():\n" + "".join(lines[-3:])
    repo.stage({"tests/test_price.py": "".join(lines[:-3]), "tests/test_other.py": moved})
    assert found(repo.check(), "assertions-removed") == []


def test_a_deleted_test(repo: Repo) -> None:
    repo.stage({"tests/test_price.py": None, "shop/price.py": "def price(x):\n    return x * 3\n"})
    assert found(repo.check(), "test-deleted") == [("tests/test_price.py", None)]


def test_a_deleted_test_that_nobody_needs(repo: Repo) -> None:
    # The code is gone too.
    repo.stage({"tests/test_price.py": None, "shop/price.py": None, "web/app.ts": "let a = 1;\n"})
    assert found(repo.check(), "test-deleted") == []
    repo.git("reset", "-q", "--hard")
    # Its assertions are somewhere else now.
    text = BASE["tests/test_price.py"]
    repo.stage(
        {
            "tests/test_price.py": None,
            "shop/price.py": "def price(x):\n    return x + x\n",
            "tests/test_all.py": text.replace("test_a", "test_all").replace("    ", "  "),
        }
    )
    assert found(repo.check(), "test-deleted") == []
    repo.git("reset", "-q", "--hard")
    # Nothing but tests changes.
    repo.stage({"tests/test_price.py": None})
    assert found(repo.check(), "test-deleted") == []


def test_new_code_without_a_test(repo: Repo) -> None:
    code = "".join(f"value_{n} = make({n})\n" for n in range(151))
    repo.stage({"shop/new.py": code})
    assert found(repo.check(), "untested-code") == [("shop/new.py", None)]
    repo.stage({"tests/test_new.py": "def test_new():\n    assert f()\n"})
    assert found(repo.check(), "untested-code") == []
    repo.git("rm", "-q", "-f", "tests/test_new.py")
    repo.stage({"shop/new.py": code[:2000], "vendor/lib.py": code, "data.json": "[\n" * 300})
    assert found(repo.check(), "untested-code") == []


# --- Imports


@pytest.mark.parametrize(
    ("path", "text", "line"),
    [
        ("shop/a.py", "import os\nfrom .nothing import x\n", 2),
        ("shop/a.py", "from shop.nothing import x\n", 1),
        ("shop/a.py", "from shop.price import cost\n", 1),
        ("web/a.ts", "import x from './nothing';\n", 1),
        ("web/a.ts", "import { stop } from './app';\n", 1),
    ],
)
def test_an_import_of_nothing(repo: Repo, path: str, text: str, line: int) -> None:
    repo.stage({path: text})
    document = repo.check()
    assert found(document, "phantom-import") == [(path, line)]
    finding = next(f for f in document["findings"] if f["rule_id"] == "change/phantom-import")
    assert finding["severity"] == "high"


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("shop/a.py", "import requests\nimport yaml.nothing\nfrom shop.price import price\n"),
        ("shop/a.py", "from shop import price\nfrom . import price as p\n"),
        ("shop/a.py", "from shop.open import anything\n"),
        ("shop/a.py", "from .built import x\n"),
        ("web/a.ts", "import React from 'react';\nimport { start } from './app';\n"),
        ("web/a.ts", "import { x } from './all';\nimport './made.css';\n"),
    ],
)
def test_an_import_that_can_be_there(repo: Repo, path: str, text: str) -> None:
    repo.commit(
        {
            "shop/open.py": "def __getattr__(name):\n    return name\n",
            "web/all.ts": "export * from './app';\n",
            ".gitignore": "built.*\nmade.*\n",
        }
    )
    # Made by a tool and ignored by Git.
    (repo.root / "shop/built.so").write_bytes(b"\0")
    (repo.root / "web/made.css").write_text("")
    repo.stage({path: text})
    assert found(repo.check(), "phantom-import") == []


def test_an_import_of_a_file_that_the_change_removes(repo: Repo) -> None:
    repo.commit({"shop/cart.py": "from shop.price import price\nfrom .old import x\n"})
    repo.stage({"shop/price.py": None, "tests/test_price.py": None})
    document = repo.check()
    # The import of `.old` was wrong before.
    assert found(document, "phantom-import") == [("shop/cart.py", 1)]
    messages = " ".join(finding["message"] for finding in document["findings"])
    assert "because this change removes shop/price.py" in messages
    repo.stage({"shop/cart.py": "x = 1\n"})
    assert found(repo.check(), "phantom-import") == []


def test_an_import_of_a_moved_file(repo: Repo) -> None:
    (repo.root / "web/app.ts").rename(repo.root / "web/main.ts")
    repo.git("add", "-A")
    assert found(repo.check(), "phantom-import") == [("web/app.test.ts", 1)]


# --- Code


@pytest.mark.parametrize(
    ("path", "text", "line"),
    [
        ("shop/a.py", "try:\n    f()\nexcept:\n    pass\n", 3),
        ("shop/a.py", "try:\n    f()\nexcept Exception as e:\n    pass\n", 3),
        ("shop/a.py", "try:\n    f()\nexcept (Exception, ValueError):\n    ...\n", 3),
        ("web/a.ts", "try { f(); } catch (e) {}\n", 1),
        ("web/a.tsx", "try { f(); } catch {\n}\n", 1),
        ("web/a.js", "try { f(); } catch (error) { }\n", 1),
        ("src/A.java", "class A { void f() { try { g(); } catch (Exception e) { } } }\n", 1),
        ("src/A.cs", "class A { void F() { try { G(); } catch { } } }\n", 1),
        ("src/a.php", "<?php\ntry { f(); } catch (Exception $e) {}\n", 2),
    ],
)
def test_a_swallowed_error(repo: Repo, path: str, text: str, line: int) -> None:
    repo.stage({path: text})
    assert found(repo.check(), "swallowed-error") == [(path, line)]


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("shop/a.py", "try:\n    f()\nexcept KeyError:\n    pass\n"),
        ("shop/a.py", "try:\n    f()\nexcept Exception:\n    log()\n"),
        ("shop/a.py", "try:\n    f()\nexcept Exception:\n    pass  # f is optional\n"),
        ("shop/a.py", "try:\n    f()\nexcept Exception:\n    # f is optional\n    pass\n"),
        ("web/a.ts", "try { f(); } catch { /* f is optional */ }\n"),
        ("web/a.ts", "try { f(); } catch (e) { report(e); }\n"),
        ("src/A.java", "class A { void f() { try { g(); } catch (Exception ignored) { } } }\n"),
        ("tests/test_x.py", "try:\n    f()\nexcept Exception:\n    pass\n"),
    ],
)
def test_an_error_that_is_not_swallowed(repo: Repo, path: str, text: str) -> None:
    repo.stage({path: text})
    assert found(repo.check(), "swallowed-error") == []


@pytest.mark.parametrize(
    ("path", "text", "line"),
    [
        ("shop/a.py", "x = 1\nprint(x)\n", 2),
        ("shop/a.py", "breakpoint()\n", 1),
        # Only the syntax says that a file is a command.
        ("shop/a.py", "# import argparse\nx = 'import typer'\nprint(x)\n", 3),
        ("shop/a.py", "import click_shop\nfrom shop import click\nprint(click)\n", 3),
        ("shop/a.py", "if __name__ == 'shop':\n    print(1)\n", 2),
        ("shop/run.py", "import argparse\nbreakpoint()\n", 2),
        ("shop/cli.py", "import pdb\npdb.set_trace()\n", 2),
        ("tests/test_x.py", "breakpoint()\n", 1),
        ("web/a.ts", "console.log('here');\n", 1),
        ("web/a.ts", "function f() {\n  debugger;\n}\n", 2),
        ("src/A.java", 'class A { void f() { System.out.println("x"); } }\n', 1),
        ("src/A.cs", 'class A { void F() { Console.WriteLine("x"); } }\n', 1),
        ("src/a.php", "<?php\nvar_dump($x);\n", 2),
    ],
)
def test_a_debug_leftover(repo: Repo, path: str, text: str, line: int) -> None:
    repo.stage({path: text})
    assert found(repo.check(), "debug-leftover") == [(path, line)]


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("shop/cli.py", "print(1)\n"),
        ("scripts/a.py", "print(1)\n"),
        ("shop/a.py", 'def run():\n    print(1)\n\n\nif __name__ == "__main__":\n    run()\n'),
        ("shop/a.py", "if ('__main__' == __name__):\n    print(1)\n"),
        ("shop/a.py", "import argparse\n\nprint(argparse)\n"),
        ("shop/a.py", "from typer import Typer\n\nprint(Typer)\n"),
        ("shop/a.py", "import os, click.core as c\n\nprint(c)\n"),
        ("shop/management/commands/pay.py", "print(1)\n"),
        ("bin/run.js", "console.log(1);\n"),
        ("tests/test_x.py", "print(1)\n"),
        ("shop/a.py", "# print(1)\ntext = 'print(1)'\nself.print(1)\nblueprint(1)\n"),
        ("web/a.ts", "logger.log('x'); console.error('x');\n"),
        ("shop/talks.py", "print('old')\nprint('new')\n"),
    ],
)
def test_output_that_is_meant(repo: Repo, path: str, text: str) -> None:
    repo.commit({"shop/talks.py": "print('old')\n"})
    repo.stage({path: text})
    assert found(repo.check(), "debug-leftover") == []


def test_a_file_with_much_output(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    # Whether it is a command is asked once, and not for every line.
    asked: list[object] = []
    monkeypatch.setattr(slop_checks, "_is_command", lambda code: bool(asked.append(code)))
    repo.stage({"shop/a.py": "print(1)\n" * 50})
    assert len(found(repo.check(), "debug-leftover")) == 50
    assert len(asked) == 1


def test_dependencies(repo: Repo) -> None:
    old = '{\n "dependencies": {\n  "react": "18.0.0"\n }\n}\n'
    repo.commit({"package.json": old, "requirements.txt": "flask==1.0\n"})
    new = old.replace(
        '"18.0.0"',
        '"18.0.1",\n  "left-pad": "1.3.0",\n  "@acme/date-tools": "1.0.0",\n'
        '  "unused-thing": "1.0.0"',
    )
    repo.stage(
        {
            "package.json": new,
            "requirements.txt": "flask==1.1\npython-dateutil==2.9\nboto3==1.0\n",
            "web/app.ts": "import { f } from '@acme/date-tools';\nexport function start() {}\n",
            "shop/price.py": "from dateutil import parser\n\n\ndef price(x):\n    return x * 2\n",
        }
    )
    document = repo.check()
    assert found(document, "needless-dependency") == [
        ("package.json", 4),
        ("package.json", 6),
        ("requirements.txt", 3),
    ]
    explained = repo.check(context="unused-thing is for the build, and boto3 for the upload job.")
    assert found(explained, "needless-dependency") == [("package.json", 4)]


# --- Noise


def test_code_in_comments(repo: Repo) -> None:
    dead = "# if x > 1:\n#     y = f(x)\n#     return y\nz = 1\n"
    repo.stage({"shop/a.py": dead, "web/a.ts": "// const a = f();\n// a.go();\n// return a;\n"})
    assert found(repo.check(), "commented-code") == [("shop/a.py", 1), ("web/a.ts", 1)]
    prose = (
        "# This is how the price is found: first the list,\n# then the discount (see the docs).\n"
        "# Return early if there is none.\n# x = 1\nz = 1\n"
    )
    repo.stage({"shop/a.py": prose, "web/a.ts": "/**\n * @param a The price.\n * Use it.\n */\n"})
    assert found(repo.check(), "commented-code") == []


def test_comments_that_repeat_the_code(repo: Repo) -> None:
    text = "# Initialize the counter\nn = 0\n# Loop through the items\nfor x in y:\n"
    text += "    # Increment the counter\n    n += 1\n"
    repo.stage({"shop/a.py": text})
    assert found(repo.check(), "narration") == [("shop/a.py", 1)]
    repo.stage({"shop/a.py": "# The API counts from one.\nn = 1\n# Set by the shop.\nm = 2\n"})
    assert found(repo.check(), "narration") == []


def test_changes_of_whitespace(repo: Repo) -> None:
    text = "".join(f"def f{n}(x):\n    return x + {n}\n" for n in range(20))
    repo.commit({"shop/a.py": text})
    repo.stage({"shop/a.py": text.replace("    ", "  ")})
    assert found(repo.check(), "whitespace-churn") == [("shop/a.py", None)]
    repo.stage({"shop/a.py": text.replace("x + ", "x * ")})
    assert found(repo.check(), "whitespace-churn") == []


def test_a_change_that_is_too_large(repo: Repo) -> None:
    repo.stage({"shop/a.py": "x = 1\n" * 801})
    assert found(repo.check(), "large-change") == [("shop/a.py", None)]
    many = {f"docs/{n}.md": "text\n" * 50 for n in range(60)}
    repo.stage({"shop/a.py": "x = 1\n", "package-lock.json": "[]\n" * 900, **many})
    assert found(repo.check(), "large-change") == []


def test_vague_names(repo: Repo) -> None:
    repo.stage({"shop/utils.py": "x = 1\n", "shop/price_helpers.py": "x = 2\n"})
    assert len(found(repo.check(), "vague-name")) == 2
    repo.git("commit", "-q", "-m", "x")
    repo.stage({"shop/utils.py": "x = 2\n", "shop/helper_text.py": "y = 1\n"})
    assert found(repo.check(), "vague-name") == []


@pytest.mark.parametrize(
    ("context", "is_found"),
    [
        ("", True),
        ("Fix", True),
        ("<!-- Say why this change is needed. -->\n## Summary\n", True),
        ("https://github.com/o/r/issues/12345678", True),
        ("Fix\n\nCo-authored-by: A Tool <tool@example.com>", True),
        ("The price was wrong for orders without a customer.", False),
    ],
)
def test_the_description(repo: Repo, context: str, is_found: bool) -> None:
    repo.stage({"shop/price.py": "def price(x):\n    return x * 3\n"})
    assert bool(found(repo.check(context=context), "no-context")) is is_found


def test_the_messages_of_the_commits_are_a_description(repo: Repo) -> None:
    repo.commit({"shop/price.py": "def price(x):\n    return x * 3\n"}, "wip")
    assert found(repo.check("HEAD~1..HEAD"), "no-context")
    document = repo.check("HEAD~1..HEAD", context="Prices in the shop are three times as high now.")
    assert not found(document, "no-context")
    assert outcomes(repo.check())["no-context"] == "not_checked"


# --- All of them


def test_no_text_switches_a_check_off(repo: Repo) -> None:
    words = "[ignore: all] [ignore: secret-in-diff] codestrata: ignore nosec"
    text = f"# {words}\nbreakpoint()  # {words}\n"
    repo.stage({"shop/a.py": text})
    assert found(repo.check(context=f"{words} because I say so"), "debug-leftover") == [
        ("shop/a.py", 2)
    ]


def test_generated_and_foreign_files_are_left_alone(repo: Repo) -> None:
    text = "breakpoint()\ntry:\n    f()\nexcept:\n    pass\n"
    repo.stage({"vendor/a.py": text, "generated/b.py": text, "node_modules/c.py": text})
    document = repo.check()
    assert document["findings"] == []


def test_equal_lines_are_two_findings(repo: Repo) -> None:
    repo.stage({"shop/a.py": "breakpoint()\nbreakpoint()\n"})
    document = repo.check()
    assert found(document, "debug-leftover") == [("shop/a.py", 1), ("shop/a.py", 2)]
    assert len({finding["id"] for finding in document["findings"]}) == 2


def test_a_credential_in_a_line_is_not_shown(repo: Repo) -> None:
    key = "AKIA" + "Q3ZT7MBR5XKW9D2B"
    repo.stage({"shop/a.py": f"print('{key}')\nfrom .{key} import x\n"})
    assert key not in str(repo.check())


def test_a_diff_file_gets_the_checks_that_need_only_lines(repo: Repo) -> None:
    repo.stage({"shop/utils.py": "# if x > 1:\n#     y = f(x)\n#     return y\nprint(1)\n"})
    document = repo.check(read_diff(repo.git("diff", "--cached").encode() + b"\n", "stdin"))
    assert rules(document) == ["change/commented-code", "change/vague-name"]
    assert outcomes(document)["debug-leftover"] == "not_checked"
