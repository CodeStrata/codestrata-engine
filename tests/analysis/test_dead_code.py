"""Dead code: what is safe to delete, and every doubt that makes it review-only."""

import time
from pathlib import Path

import pytest
from tests.analysis.repository import indexed

from codestrata.analysis.dead_code import Doubt, find_dead_code
from codestrata.config import IngestConfig
from codestrata.contracts import Finding
from codestrata.ingest import ingest_repository

DEAD = "def _old(a):\n    return a + 1\n"
JAVA_MAIN = "class Z { static void main(String[] a) { new A(); } }\n"


def find(
    root: Path, files: dict[str, str], *, max_bytes: int = 1024 * 1024
) -> tuple[dict[str, set[Doubt]], list[Finding]]:
    with indexed(root, files) as index:
        found = find_dead_code(root, index, IngestConfig(max_file_bytes=max_bytes))
        return {item.id: set(item.doubts) for item in found}, index.findings()


def test_code_that_nothing_uses_is_safe_to_delete(tmp_path: Path) -> None:
    files = {
        "a.py": DEAD + "\n\ndef _used():\n    return 1\n\n\nprint(_used())\n",
        "b.js": "function oldB(a) {\n  return a ? oldB(a - 1) : 0;\n}\nexport const b = 1;\n",
        "c.ts": "class Cart {\n  #oldC() {\n    return 1;\n  }\n}\nnew Cart();\n",
        "D.java": "public class D {\n  private int oldD(int a) {\n    return a;\n  }\n}\n",
        "E.cs": "public class E {\n  private int OldE(int a) {\n    return a;\n  }\n}\n",
        "f.php": "<?php\nclass F {\n  private function oldF() {\n    return 1;\n  }\n}\nnew F();\n",
    }
    found, findings = find(tmp_path, files)
    safe = {name for name, doubts in found.items() if not doubts}
    assert safe == {
        "a.py::_old",
        "b.js::oldB",
        "c.ts::Cart.#oldC",
        "D.java::D.oldD",
        "E.cs::E.OldE",
        "f.php::F.oldF",
    }
    messages = {f.symbol_id: (f.rule_id, f.message) for f in findings}
    assert messages["a.py::_old"] == (
        "dead-code/unused",
        "Nothing in this repository uses _old. It is safe to delete.",
    )
    assert messages["D.java::D"][0] == "dead-code/review"


@pytest.mark.parametrize(
    ("other", "doubt"),
    [
        # Links whose target is a guess, or chosen at run time.
        ("def f(cart):\n    return cart._old(1)\n", Doubt.UNCERTAIN_LINK),
        ("def f(_old):\n    return _old(1)\n", Doubt.UNCERTAIN_LINK),
        # Uses that are not in the graph.
        ("import a\n\nTABLE = {1: a._old}\n", Doubt.MENTIONED),
        ("NAME = '_old'\n", Doubt.MENTIONED),
        ("import a\n\n\ndef f(name):\n    return getattr(a, '_' + name)(1)\n", Doubt.COMPUTED_NAME),
        ("import a\n\n\ndef f(name):\n    return vars(a)[name]\n", Doubt.COMPUTED_NAME),
    ],
)
def test_a_possible_use_makes_it_review_only(tmp_path: Path, other: str, doubt: Doubt) -> None:
    found, findings = find(tmp_path, {"a.py": DEAD, "b.py": other})
    assert doubt in found["a.py::_old"]
    assert not any(f.rule_id == "dead-code/unused" for f in findings)


def test_lookups_that_cannot_reach_it_do_not_matter(tmp_path: Path) -> None:
    other = "def f(cart, name):\n    return getattr(cart, 'total')\n"
    unrelated = "def g(cart, name):\n    return getattr(cart, name)\n"
    found, _ = find(tmp_path, {"a.py": DEAD, "b.py": f"import a\n\n\n{other}", "c.py": unrelated})
    assert found["a.py::_old"] == set()


@pytest.mark.parametrize("path", ["config.yaml", "page.html", "tests/test_a.py"])
def test_a_name_in_another_kind_of_file(tmp_path: Path, path: str) -> None:
    found, _ = find(tmp_path, {"a.py": DEAD, path: "x = '_old'\n"})
    assert Doubt.MENTIONED in found["a.py::_old"]


def test_a_name_in_the_documentation_is_no_use(tmp_path: Path) -> None:
    found, _ = find(tmp_path, {"a.py": DEAD, "CHANGELOG.md": "Added `_old`.\n"})
    assert found["a.py::_old"] == set()


@pytest.mark.parametrize(
    ("path", "code", "symbol", "doubt"),
    [
        ("a.py", "def old():\n    return 1\n", "old", Doubt.PUBLIC),
        ("a.js", "export function old() {\n  return 1;\n}\n", "old", Doubt.PUBLIC),
        ("a.php", "<?php\nfunction old() {\n  return 1;\n}\n", "old", Doubt.PUBLIC),
        (
            "a.py",
            "import x\n\n\n@x.route('/')\ndef _old():\n    return 1\n",
            "_old",
            Doubt.ANNOTATED,
        ),
        (
            "A.java",
            "class A {\n  @PostConstruct\n  private void old() {\n    int a = 1;\n  }\n}\n"
            + JAVA_MAIN,
            "A.old",
            Doubt.ANNOTATED,
        ),
        (
            "A.cs",
            "class A {\n  [OnLoad]\n  private void Old() {\n    var a = 1;\n  }\n}\n"
            "class Z { static void Main() { new A(); } }\n",
            "A.Old",
            Doubt.ANNOTATED,
        ),
        (
            "a.py",
            "import x\n\n\nclass A(x.Base):\n    def _old(self):\n        return 1\n\n\nA()\n",
            "A._old",
            Doubt.OVERRIDE,
        ),
        (
            "a.js",
            "class A {\n  old() {\n    return 1;\n  }\n}\nnew A();\n",
            "A.old",
            Doubt.COMPUTED_NAME,
        ),
        (
            "A.java",
            "class A {\n  private int old() {\n    return 1;\n  }\n"
            "  Object f() { return A.class.getDeclaredMethods(); }\n}\n" + JAVA_MAIN,
            "A.old",
            Doubt.COMPUTED_NAME,
        ),
        ("a.py", "def _old():\n    return 1\n\n\ndef f(:\n", "_old", Doubt.INCOMPLETE),
    ],
)
def test_code_that_something_unseen_can_use(
    tmp_path: Path, path: str, code: str, symbol: str, doubt: Doubt
) -> None:
    found, findings = find(tmp_path, {path: code})
    assert doubt in found[f"{path}::{symbol}"]
    assert not any(f.symbol_id == f"{path}::{symbol}" and "unused" in f.rule_id for f in findings)


DO_GET = "function doGet(e) {\n  return e;\n}\n"
MODULE = "export const a = 1;\n"


@pytest.mark.parametrize(
    ("files", "symbol"),
    [
        # A framework or a compiler finds these without a link or a name.
        (
            {"A.cs": "class P {\n  static void Main() {\n    new B();\n  }\n}\n"},
            "A.cs::P",
        ),
        (
            {"A.cs": "public class A : Mono {\n  private void Hit(int a) {\n    a++;\n  }\n}\n"},
            "A.cs::A.Hit",
        ),
        ({"A.cs": "internal class A : IHandler<B> {\n  int a;\n}\n"}, "A.cs::A"),
        ({"A.cs": "internal class AController {\n  int a;\n}\n"}, "A.cs::AController"),
        (
            {
                "A.cs": "public partial class A : B { }\n",
                "B.cs": "public partial class A {\n  private void Hit() {\n    a++;\n  }\n}\n",
            },
            "B.cs::A.Hit",
        ),
        (
            {"A.cs": "class A {\n  internal void Deconstruct(out int a) {\n    a = 1;\n  }\n}\n"},
            "A.cs::A.Deconstruct",
        ),
        (
            {"A.cs": "class A { int n; [Loaded] private void Old(int c) { n = 1; } }\n"},
            "A.cs::A.Old",
        ),
        ({"A.java": "class A {\n  void main() {\n    int a = 1;\n  }\n}\n"}, "A.java::A.main"),
        ({"a.py": "class _Csv(Plugin):\n    suffix = 1\n"}, "a.py::_Csv"),
        ({"a.py": "class _Csv(metaclass=Registry):\n    suffix = 1\n"}, "a.py::_Csv"),
        ({"a.py": "class _Csv:\n    suffix = register('csv')\n"}, "a.py::_Csv"),
        (
            {"a.py": "class _T:\n    @app.route('/')\n    def _f():\n        return 1\n"},
            "a.py::_T",
        ),
        (
            {"a.py": "class T:\n    def _repr_html_(self):\n        return 1\n"},
            "a.py::T._repr_html_",
        ),
        ({"a.js": "module.exports = {\n  Cart: class {\n    f() {}\n  }\n};\n"}, "a.js::Cart"),
        ({"a.js": "function handler(event) {\n  return event;\n}\n"}, "a.js::handler"),
        # The name stands somewhere, but in another form.
        ({"a.js": "function $old() {\n  return 1;\n}\nexport const t = [$old];\n"}, "a.js::$old"),
        (
            {"A.cs": "class A {\n  private void \u0130ptal() {\n    b += \u0130ptal;\n  }\n}\n"},
            "A.cs::A.\u0130ptal",
        ),
        (
            {"a.py": DEAD.replace("_old", "_find"), "b.py": "import a\nx = a._\ufb01nd\n"},
            "a.py::_find",
        ),
        (
            {
                "a.js": MODULE + "function old() {\n  return 1;\n}\n",
                "b.js": "export const page = '<script>\\nold()</script>';\n",
            },
            "a.js::old",
        ),
        (
            {"a.js": MODULE + "function old() {\n  return 1;\n}\ntable.push(\\u006fld);\n"},
            "a.js::old",
        ),
        ({"a.js": MODULE + "t.push(old); function*\nold() {\n  yield 1;\n}\n"}, "a.js::old"),
        (
            {"A.cs": "record A {\n  private int PrintMembers() {\n    return 1;\n  }\n}\n"},
            "A.cs::A.PrintMembers",
        ),
        (
            {"A.java": "class A {\n  private void afterUnmarshal(B b) {\n    a = 1;\n  }\n}\n"},
            "A.java::A.afterUnmarshal",
        ),
        (
            {"x/__init__.py": "def _jupyter_paths():\n    return 1\n"},
            "x/__init__.py::_jupyter_paths",
        ),
        ({"a.py": "def __lldb_init_module(a):\n    a.run()\n"}, "a.py::__lldb_init_module"),
        (
            {
                "a.js": "function doGet(e) {\n  return e;\n}\n"
                "if (typeof module !== 'undefined') {\n  module.exports = {};\n}\n"
            },
            "a.js::doGet",
        ),
        ({"a.js": "function run(e) {\n  return e;\n}\nwasm.exports.go();\n"}, "a.js::run"),
        (
            {"a.ts": "export class A {\n  @on({\n    a: 1,\n  })\n  #hit() {\n    b();\n  }\n}\n"},
            "a.ts::A.#hit",
        ),
        # The caller knows the name of the method.
        (
            {
                "a.py": "class _Quiet:\n    def filter(self, record):\n        return record.a\n"
                "log.addFilter(_Quiet())\n"
            },
            "a.py::_Quiet.filter",
        ),
        # Scripts that look like modules.
        *(
            ({"a.js": DO_GET + rest}, "a.js::doGet")
            for rest in (
                "if (typeof(module) !== 'undefined') {\n  module.exports = {};\n}\n",
                "if (typeof window === 'undefined') {\n  module.exports = {};\n}\n",
                "if (typeof(exports) === 'object')\nmodule.exports = {};\n",
                "/*\nexport the rows as CSV\nexport default values\n*/\n",
                "// a\nimport the rows\n",
                "const {\n  name,\n  importance,\n} = settings;\n",
            )
        ),
        # Names that are put together at run time.
        (
            {
                "commands.py": "def _cmd_start():\n    return 1\n",
                "bin/tool": "#!/usr/bin/env python3\nimport sys, commands\n"
                "getattr(commands, '_cmd_' + sys.argv[1])()\n",
            },
            "commands.py::_cmd_start",
        ),
        (
            {
                "commands.py": "def _cmd_start():\n    return 1\n",
                "bin/tool": "#!/usr/bin/python\nimport sys, commands\n"
                "getattr(commands, sys.argv[1])()\n",
            },
            "commands.py::_cmd_start",
        ),
        (
            {
                "shop.py": "class Shop:\n    def _to_csv(self):\n        return 1\n",
                "bin/tool": "#!/usr/bin/env python3\nfrom shop import Shop\n"
                "getattr(Shop(), '_to_' + x)()\n",
            },
            "shop.py::Shop._to_csv",
        ),
        (
            {
                "hooks.py": "def _started():\n    return 1\n",
                "a.py": "import hooks\nfrom core import call\n\ncall(hooks, '_' + x)\n",
                "core.py": "def call(m, n):\n    return getattr(m, n)()\n",
            },
            "hooks.py::_started",
        ),
        (
            {
                "a.php": "<?php\nclass A {\n  private function loadCsv() {\n    return 1;\n  }\n"
                "  function f($k) {\n    return array_map([__CLASS__, 'load' . $k], []);\n  }\n}\n"
            },
            "a.php::A.loadCsv",
        ),
        (
            {
                "a.php": "<?php\nclass A {\n  private function loadCsv() {\n    return 1;\n  }\n"
                "  function f($k) {\n    return array_map([static::class, $k], []);\n  }\n}\n"
            },
            "a.php::A.loadCsv",
        ),
        (
            {
                "a.php": "<?php\nclass A {\n  private function by_date($a) {\n    return 1;\n  }\n"
                "  function f($k) {\n    usort($r, array($this, 'by_' . $k));\n  }\n}\n"
            },
            "a.php::A.by_date",
        ),
        (
            {
                "a.py": "def _cmd_start():\n    return 1\n",
                "b.py": "import a\nfrom c import call\n\ncall(a, '_cmd_' + x)\n",
                "c.py": "def call(m, n):\n    return getattr(m, n)()\n",
            },
            "a.py::_cmd_start",
        ),
        (
            {
                "a.php": "<?php\nclass A {\n  private function loadCsv() {\n    return 1;\n  }\n"
                "  function f($k) {\n    return $this->{'load' . $k}();\n  }\n}\n"
            },
            "a.php::A.loadCsv",
        ),
        (
            {
                "a.php": "<?php\nclass A {\n  private function loadCsv() {\n    return 1;\n  }\n"
                "  function f($k) {\n    return array_map([$this, 'load' . $k], []);\n  }\n}\n"
            },
            "a.php::A.loadCsv",
        ),
        (
            {
                "plugins/csv.py": "def _init_csv():\n    return 1\n",
                "b.py": "m = import_module(n)\ngetattr(m, '_init_' + n)()\n",
            },
            "plugins/csv.py::_init_csv",
        ),
        (
            {
                "plugins/csv.py": "def _init_csv():\n    return 1\n",
                "b.py": "m = import_module('plugins.' + n)\nfor f in vars(m).values():\n    f()\n",
            },
            "plugins/csv.py::_init_csv",
        ),
    ],
)
def test_used_code_is_never_safe_to_delete(
    tmp_path: Path, files: dict[str, str], symbol: str
) -> None:
    found, findings = find(tmp_path, files)
    assert found.get(symbol) != set()
    # It is reported, or the class around it is.
    reported = any(symbol == name or symbol.startswith(f"{name}.") for name in found)
    assert reported or symbol == "A.cs::P"
    assert not any(f.rule_id == "dead-code/unused" for f in findings)


PHP = "<?php\nclass F {\n  private function oldF() {\n    return 1;\n  }\n}\nnew F();\n"


@pytest.mark.parametrize(
    ("files", "symbol"),
    [
        ({"a.py": DEAD, "b.py": "def f(n, i):\n    return n + '_' + str(i)\n"}, "a.py::_old"),
        ({"f.php": PHP, "b.php": "<?php\nreturn $c[self::KEY];\n"}, "f.php::F.oldF"),
        ({"f.php": PHP, "b.php": "<?php\nself::$a = self::$b;\n"}, "f.php::F.oldF"),
        (
            {"f.php": PHP, "b.php": "<?php\nadd_action('init', array($this, 'boot'));\n"},
            "f.php::F.oldF",
        ),
        *(
            (
                {
                    "A.java": "class A {\n  private int X(int a) {\n    a++;\n  }\n}\n".replace(
                        "X", name
                    )
                },
                f"A.java::A.{name}",
            )
            for name in ("hashOf", "issueRefund", "settle", "once")
        ),
        (
            {"a.ts": f"{MODULE}if (typeof window === 'undefined') {{ }}\n{DO_GET}"},
            "a.ts::doGet",
        ),
        ({"a.js": f"{DO_GET}module.exports = {{}};\n"}, "a.js::doGet"),
    ],
)
def test_ordinary_code_leaves_no_doubt(tmp_path: Path, files: dict[str, str], symbol: str) -> None:
    assert find(tmp_path, files)[0][symbol] == set()


def test_a_file_that_cannot_be_read_leaves_a_doubt(tmp_path: Path) -> None:
    with indexed(tmp_path, {"a.py": DEAD, "config.yaml": "x: _old\n"}) as index:
        (tmp_path / "config.yaml").unlink()
        (item,) = find_dead_code(tmp_path, index, IngestConfig())
    assert item.doubts == (Doubt.INCOMPLETE,)


def test_an_excluded_file_leaves_a_doubt(tmp_path: Path) -> None:
    with indexed(tmp_path, {"a.py": DEAD}) as index:
        (item,) = find_dead_code(tmp_path, index, IngestConfig(exclude=("app.py",)))
    assert Doubt.INCOMPLETE in item.doubts


def test_a_large_notebook_leaves_a_doubt(tmp_path: Path) -> None:
    files = {"a.py": DEAD, "b.ipynb": "from a import _old" + " " * 200, "c.csv": " " * 300}
    assert find(tmp_path, files, max_bytes=100)[0]["a.py::_old"] == {Doubt.INCOMPLETE}
    files.pop("b.ipynb")
    assert find(tmp_path / "other", files, max_bytes=100)[0]["a.py::_old"] == set()


def test_a_name_in_a_file_in_utf_16(tmp_path: Path) -> None:
    with indexed(tmp_path, {"a.py": DEAD, "Main.xaml": ""}) as index:
        (tmp_path / "Main.xaml").write_bytes('<Button Click="_old"/>'.encode("utf-16"))
        ingest_repository(tmp_path, index, IngestConfig(max_workers=1))
        (item,) = find_dead_code(tmp_path, index, IngestConfig())
    assert item.doubts == (Doubt.MENTIONED,)


def test_a_link_to_code_outside_leaves_a_doubt(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (tmp_path / "b.py").write_text("import a\na._old()\n")
    (root / "same.py").symlink_to("a.py")
    assert find(root, {"a.py": DEAD})[0] == {"a.py::_old": set()}
    (root / "b.py").symlink_to("../b.py")
    assert find(root, {"a.py": DEAD})[0] == {"a.py::_old": {Doubt.INCOMPLETE}}


def test_unread_and_changed_files_leave_a_doubt(tmp_path: Path) -> None:
    files = {"a.py": DEAD, "big.py": "x = 1\n" * 100}
    found, _ = find(tmp_path, files, max_bytes=100)
    assert found["a.py::_old"] == {Doubt.INCOMPLETE}
    with indexed(tmp_path, files) as index:
        (tmp_path / "big.py").write_text("y = 1\n")
        (item,) = find_dead_code(tmp_path, index, IngestConfig())
        assert item.doubts == (Doubt.INCOMPLETE,)
        (tmp_path / "big.py").unlink()
        ingest_repository(tmp_path, index, IngestConfig(max_workers=1))
        assert find_dead_code(tmp_path, index, IngestConfig())[0].is_safe_to_delete


def test_code_that_only_dead_code_uses(tmp_path: Path) -> None:
    chain = "def _one():\n    return _two()\n\n\ndef _two():\n    return _one\n"
    found, _ = find(tmp_path, {"a.py": chain})
    assert found == {"a.py::_one": set(), "a.py::_two": set()}
    # One use of the last one keeps the whole chain.
    found, _ = find(tmp_path, {"a.py": chain, "b.py": "import a\n\nx = a._two\n"})
    assert found == {"a.py::_one": {Doubt.MENTIONED}, "a.py::_two": {Doubt.MENTIONED}}


def test_what_is_never_reported(tmp_path: Path) -> None:
    files = {
        "a.py": "class _Cart:\n    def __init__(self):\n        self._load()\n\n"
        "    def __len__(self):\n        return _size()\n\n    def _load(self):\n        pass\n\n\n"
        "def _size():\n    return 1\n\n\ndef main():\n    _Cart()\n",
        "tests/test_b.py": "def _helper():\n    return 1\n",
        "I.java": "interface I {\n  void run();\n}\nclass J {\n  private J() {\n  }\n"
        "  private void readObject(Object in) {\n  }\n}\n",
    }
    found, _ = find(tmp_path, files)
    assert set(found) == {"I.java::J"}


def test_a_class_that_only_uses_itself(tmp_path: Path) -> None:
    code = "class _Old:\n    def __init__(self):\n        self._new()\n\n"
    code += "    def _new(self):\n        return _Old()\n"
    found, _ = find(tmp_path, {"a.py": code})
    assert found == {"a.py::_Old": set()}


def test_a_method_can_be_safe_when_its_class_is_not(tmp_path: Path) -> None:
    code = "public class D {\n  private int old() {\n    return 1;\n  }\n"
    code += "  public int f() {\n    return 2;\n  }\n}\n"
    found, _ = find(tmp_path, {"D.java": code})
    assert found == {"D.java::D": {Doubt.CONVENTION, Doubt.PUBLIC}, "D.java::D.old": set()}


def test_a_dead_class_is_reported_without_its_methods(tmp_path: Path) -> None:
    code = (
        "class _Old:\n    def run(self):\n        return self.stop()\n\n    def stop(self): ...\n"
    )
    found, _ = find(tmp_path, {"a.py": code})
    assert found == {"a.py::_Old": set()}


def test_other_code_on_the_same_line_counts(tmp_path: Path) -> None:
    files = {
        "a.js": "function old() { return 1; } const table = [old];\nexport default table;\n",
        "b.js": "function old2() {\n  return 1;\n} const table = [old2];\nexport default table;\n",
    }
    found, _ = find(tmp_path, files)
    assert found == {"a.js::old": {Doubt.MENTIONED}, "b.js::old2": {Doubt.MENTIONED}}


def test_names_that_a_language_writes_in_another_way(tmp_path: Path) -> None:
    files = {
        "a.py": "class A:\n    def __old(self):\n        return 1\n\n\nTABLE = A()._A__old\n",
        "b.php": "<?php\nclass B {\n  private function old() {\n    return 1;\n  }\n"
        "  function f() {\n    return [$this, 'OLD'];\n  }\n}\nnew B();\n",
    }
    found, _ = find(tmp_path, files)
    assert Doubt.MENTIONED in found["a.py::A.__old"] & found["b.php::B.old"]


def test_two_runs_give_the_same_result(tmp_path: Path) -> None:
    files = {"a.py": DEAD, "b.py": "def _b():\n    return 1\n\n\ndef c(x):\n    x._b()\n"}
    with indexed(tmp_path, files) as index:
        first = find_dead_code(tmp_path, index, IngestConfig()), index.findings()
        assert (find_dead_code(tmp_path, index, IngestConfig()), index.findings()) == first


def test_hostile_code_takes_linear_time(tmp_path: Path) -> None:
    files = {
        "same.py": "".join("def _a(): _a()\n" for _ in range(20_000)),
        "deep.py": "".join(" " * n + f"def _d{n}():\n" for n in range(90)) + " " * 90 + "pass\n",
        "chain.py": "".join(f"def _c{n}():\n    return _c{n + 1}\n" for n in range(15_000)),
        "words.js": "_" * 900_000,
        "blank.js": "function a() {}" + "\n" * 900_000,
        "accents.json": "\u0301" * 200_000 + "\u0323" * 200_000,
        "line.js": "".join(f"function a{n}(){{}}" for n in range(24_000)),
        "above.js": "//"
        + " " * 500_000
        + "\n"
        + "".join(f"function b{n}(){{}}" for n in range(24_000)),
        "comments.js": "/*" * 400_000,
        "stars.js": "/*" + "*" * 900_000,
        "spaces.php": "<?php $a->" + " " * 900_000 + "b;",
        "bases.py": "class _C0: pass\n"
        + "".join(
            f"class _C{n}(_C{n - 1}):\n  def _m{n}(self): return 1\n" for n in range(1, 8_000)
        ),
        "mangled.js": "_a__" * 200_000,
        "lookup.py": "getattr(" + "a." * 400_000 + "\n",
    }
    with indexed(tmp_path, files) as index:
        started = time.process_time()
        find_dead_code(tmp_path, index, IngestConfig())
        assert time.process_time() - started < 45
