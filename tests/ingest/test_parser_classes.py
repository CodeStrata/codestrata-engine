"""Java, C# and PHP."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.ingest.parsing import imports, parse, references, symbols

from codestrata.contracts import UNNAMED, ParseStatus

JAVA = """\
package com.shop;

import java.util.List;
import static com.lib.Tools.*;
import static com.lib.Tools.trim;

@Service
public class Shop<T> extends lib.Base<T> implements Store, Closer<T> {
    private int size = count();
    public Shop(int a, String... rest) { this(a); }
    @Override
    public static void main(String[] args) {
        new Cart<>(1).open();
        this.items.add(List.of(1));
        super.close();
        com.lib.Tools.trim();
        run(Shop::find, Cart::new, () -> late());
        Class.forName("x").newInstance();
    }
    void find(int a) {}
    void find(String a) {}
    void find(long a) {}
    class Inner {}
}
interface Store extends Base { void get(); private void hide() {} }
enum Color { RED { void paint() {} } }
record Point(int x) { Point { } }
@interface Mark { int value(); }
"""


def test_java_definitions(tmp_path: Path) -> None:
    facts = parse(tmp_path, "Shop.java", JAVA)
    assert facts.file.parse_status is ParseStatus.OK
    found = symbols(facts)
    assert {name.removeprefix("com.shop."): (s.kind, s.params) for name, s in found.items()} == {
        "Shop": ("class", None),
        "Shop.Shop": ("method", 2),
        "Shop.main": ("method", 1),
        "Shop.find": ("method", 1),
        "Shop.find#2": ("method", 1),
        "Shop.find#3": ("method", 1),
        "Shop.Inner": ("class", None),
        "Store": ("interface", None),
        "Store.get": ("method", 0),
        "Store.hide": ("method", 0),
        "Color": ("class", None),
        "Color.RED.paint": ("method", 0),
        "Point": ("class", None),
        "Point.Point": ("method", 0),
        "Mark": ("interface", None),
        "Mark.value": ("method", 0),
    }
    exported = {name.removeprefix("com.shop.") for name, s in found.items() if s.is_exported}
    assert exported == {"Shop", "Shop.Shop", "Shop.main", "Store.get", "Mark.value"}
    assert [name for name, s in found.items() if s.is_entrypoint] == ["com.shop.Shop.main"]
    assert found["com.shop.Store.get"].cyclomatic is None


def test_java_references(tmp_path: Path) -> None:
    facts = parse(tmp_path, "Shop.java", JAVA)
    assert imports(facts) == [
        ("com.shop", "*", "*"),
        ("java.util", "List", "List"),
        ("com.lib.Tools", "*", "*"),
        ("com.lib.Tools", "trim", "trim"),
    ]
    assert references(facts, "inherit") == [
        ("com.shop.Shop", "lib", "Base"),
        ("com.shop.Shop", None, "Store"),
        ("com.shop.Shop", None, "Closer"),
        ("com.shop.Store", None, "Base"),
    ]
    calls = [(source.removeprefix("com.shop."), q, n) for source, q, n in references(facts, "call")]
    assert set(calls) == {
        ("Shop", None, "Service"),
        ("Shop", None, "count"),
        ("Shop.Shop", None, "this"),
        ("Shop.main", None, "Override"),
        ("Shop.main", None, "Cart"),
        ("Shop.main", UNNAMED, "open"),
        ("Shop.main", "this.items", "add"),
        ("Shop.main", "List", "of"),
        ("Shop.main", "super", "close"),
        ("Shop.main", "com.lib.Tools", "trim"),
        ("Shop.main", None, "run"),
        ("Shop.main", "Shop", "find"),
        ("Shop.main", None, "late"),
        ("Shop.main", "Class", "forName!"),
        ("Shop.main", UNNAMED, "newInstance!"),
        ("Color", None, "Color"),
    }


CSHARP = """\
using System;
using static Lib.Tools;
using Text = Lib.Text;

namespace Shop.Web {
    [Route("x")]
    public class Cart<T> : Base<T>, lib.IStore {
        public Cart(int a, params int[] rest) : base(a) { }
        public int Size { get; set; }
        public int Total { get { return sum(); } }
        protected int Count => sum();
        static async Task Main(string[] args) {
            new Order().Open();
            Order order = new();
            this.items.Add(1);
            order?.Close();
            Parse<int>(nameof(args));
            table["k"]();
            type.GetMethod("x").Invoke(null, null);
            void Local() { late(); }
        }
        void Find(int a) { }
        void Find(string a) { }
    }
    interface IStore { void Get(); }
    record Point(int X) : Shape(X);
    enum Color { Red }
}
"""


def test_csharp_definitions(tmp_path: Path) -> None:
    facts = parse(tmp_path, "Cart.cs", CSHARP)
    assert facts.file.parse_status is ParseStatus.OK
    found = symbols(facts)
    assert {name.removeprefix("Shop.Web."): (s.kind, s.params) for name, s in found.items()} == {
        "Cart": ("class", None),
        "Cart.Cart": ("method", 2),
        "Cart.Total": ("method", 0),
        "Cart.Count": ("method", 0),
        "Cart.Main": ("method", 1),
        "Cart.Main.Local": ("function", 0),
        "Cart.Find": ("method", 1),
        "Cart.Find#2": ("method", 1),
        "IStore": ("interface", None),
        "IStore.Get": ("method", 0),
        "Point": ("class", None),
        "Color": ("class", None),
    }
    exported = {name.removeprefix("Shop.Web.") for name, s in found.items() if s.is_exported}
    assert exported == {"Cart", "Cart.Cart", "Cart.Total", "Cart.Count", "IStore.Get"}
    assert [name for name, s in found.items() if s.is_entrypoint] == ["Shop.Web.Cart.Main"]
    assert found["Shop.Web.Cart.Total"].cyclomatic == found["Shop.Web.Cart.Count"].cyclomatic == 1


def test_csharp_references(tmp_path: Path) -> None:
    facts = parse(tmp_path, "Cart.cs", CSHARP)
    assert imports(facts) == [
        ("System", "*", "*"),
        ("Lib.Tools", "*", "*"),
        ("Lib.Text", "*", "Text"),
        ("Shop.Web", "*", "*"),
    ]
    assert [item[1:] for item in references(facts, "inherit")] == [
        (None, "Base"),
        ("lib", "IStore"),
        (None, "Shape"),
    ]
    calls = [(source.removeprefix("Shop.Web."), q, n) for source, q, n in references(facts, "call")]
    assert set(calls) == {
        ("Cart", None, "Route"),
        ("Cart.Cart", None, "base"),
        ("Cart.Total", None, "sum"),
        ("Cart.Count", None, "sum"),
        ("Cart.Main", None, "Order"),
        ("Cart.Main", UNNAMED, "Open"),
        ("Cart.Main", "this.items", "Add"),
        ("Cart.Main", UNNAMED, "Close"),
        ("Cart.Main", None, "Parse"),
        ("Cart.Main", None, UNNAMED + "!"),
        ("Cart.Main", "type", "GetMethod!"),
        ("Cart.Main", UNNAMED, "Invoke!"),
        ("Cart.Main.Local", None, "late"),
    }
    assert calls.count(("Cart.Main", None, "Order")) == 2


PHP = """\
<?php
namespace App\\Shop;

use Lib\\Base;
use Lib\\Text as T;
use Lib\\{Money, Deep\\Tax as Vat};

#[Entity]
abstract class Cart extends Base implements \\Lib\\Store {
    use Logs;
    public function __construct(private int $a, ...$rest) { parent::__construct($a); }
    private static function find() { return static::open(); }
    abstract function open();
    function run($name) {
        new Order();
        new $name();
        $this->items->add(1);
        $this?->close();
        $this->$name();
        self::$name();
        $name();
        [$this, 'go']();
        \\Lib\\trim(\\strlen('x'));
        sub\\go();
        call_user_func('go');
        $f = function () { late(); };
    }
}
interface Store extends Closer {}
trait Logs {}
function help(&$a, $b = 1) {}
require 'a.php';
require_once(__DIR__ . '/b.php');
include $name;
"""


def test_php_definitions(tmp_path: Path) -> None:
    facts = parse(tmp_path, "cart.php", PHP)
    assert facts.file.parse_status is ParseStatus.OK
    found = symbols(facts)
    assert {name.removeprefix("App.Shop."): (s.kind, s.params) for name, s in found.items()} == {
        "Cart": ("class", None),
        "Cart.__construct": ("method", 2),
        "Cart.find": ("method", 0),
        "Cart.open": ("method", 0),
        "Cart.run": ("method", 1),
        "Store": ("interface", None),
        "Logs": ("class", None),
        "help": ("function", 2),
    }
    hidden = [name for name, s in found.items() if not s.is_exported]
    assert hidden == ["App.Shop.Cart.find"]


def test_php_references(tmp_path: Path) -> None:
    facts = parse(tmp_path, "cart.php", PHP)
    assert imports(facts) == [
        ("App.Shop", "*", "*"),
        ("Lib", "Base", "Base"),
        ("Lib", "Text", "T"),
        ("Lib", "Money", "Money"),
        ("Lib.Deep", "Tax", "Vat"),
        ("a.php", "*", None),
        ("/b.php", "*", None),
        (UNNAMED, "*", None),
    ]
    assert [r.is_dynamic for r in facts.references if r.kind == "import"] == [False] * 7 + [True]
    assert [item[1:] for item in references(facts, "inherit")] == [
        (None, "Base"),
        (".Lib", "Store"),
        (None, "Logs"),
        (None, "Closer"),
    ]
    calls = [item[1:] for item in references(facts, "call")]
    assert calls == [
        (None, "Entity"),
        ("parent", "__construct"),
        ("static", "open"),
        (None, "Order"),
        (None, UNNAMED + "!"),
        ("$this.items", "add"),
        ("$this", "close"),
        *[(None, UNNAMED + "!")] * 4,
        (".Lib", "trim"),
        (".", "strlen"),
        ("sub", "go"),
        (None, "call_user_func!"),
        (None, "late"),
    ]


def test_each_php_namespace_names_what_follows_it(tmp_path: Path) -> None:
    lines = "<?php\nnamespace A;\nfunction f() {}\nnamespace B;\nfunction f() {}\n"
    assert list(symbols(parse(tmp_path, "a.php", lines))) == ["A.f", "B.f"]
    blocks = "<?php\nnamespace A { function f() {} }\nnamespace { function f() {} }\n"
    assert list(symbols(parse(tmp_path, "b.php", blocks))) == ["A.f", "f"]


def test_a_csharp_namespace_can_cover_the_file_or_nest(tmp_path: Path) -> None:
    whole = parse(tmp_path, "a.cs", "namespace A.B;\nclass C { void M() { } }\n")
    assert list(symbols(whole)) == ["A.B.C", "A.B.C.M"]
    nested = parse(tmp_path, "b.cs", "namespace A { namespace B { class C { } } class D { } }")
    assert list(symbols(nested)) == ["A.B.C", "A.D"]


def test_php_global_names_stay_different_from_local_ones(tmp_path: Path) -> None:
    source = "<?php namespace App; use \\\\DateTime; use \\\\Time as T; "
    source += "class Exception extends \\\\Exception {} \\\\run(); run(); \\\\eval_it();"
    facts = parse(tmp_path, "a.php", source.replace("\\\\", "\\"))
    assert imports(facts)[1:] == [("DateTime", "*", "DateTime"), ("Time", "*", "T")]
    assert [item[1:] for item in references(facts, "inherit")] == [(".", "Exception")]
    assert [item[1:] for item in references(facts, "call")][:2] == [(".", "run"), (None, "run")]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Cart c = new();", (None, "Cart")),
        ("Cart? c = new();", (None, "Cart")),
        ("Lib.Cart<int> c = new();", ("Lib", "Cart")),
        ("c = new();", (None, UNNAMED + "!")),
        ("return new();", (None, UNNAMED + "!")),
        ("a?.Get<int>();", (UNNAMED, "Get")),
        ("a?.B.Save();", (UNNAMED, "Save")),
    ],
)
def test_csharp_short_forms(tmp_path: Path, body: str, expected: tuple[str | None, str]) -> None:
    facts = parse(tmp_path, "a.cs", f"class A {{ void F() {{ {body} }} }}")
    assert [item[1:] for item in references(facts, "call")] == [expected]


def test_csharp_aliases_of_generic_types(tmp_path: Path) -> None:
    facts = parse(tmp_path, "a.cs", "using A = Lib.Map<int, Lib.Cart>; using B = Map<int>;")
    assert facts.file.parse_status is ParseStatus.OK
    assert imports(facts) == [("Lib", "Map", "A"), ("Map", "*", "B")]


def test_csharp_property_creation_and_private_interface_members(tmp_path: Path) -> None:
    source = (
        "class A { Cart C { get; } = new(); } interface I { void Get(); private void Hide() {} }"
    )
    facts = parse(tmp_path, "a.cs", source)
    assert references(facts, "call") == [("A", None, "Cart")]
    assert [name for name, s in symbols(facts).items() if s.is_exported] == ["I.Get"]


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("Cart::new", (None, "Cart")),
        ("Cart<String>::new", (None, "Cart")),
        ("lib.Cart::new", ("lib", "Cart")),
        ("make(1)::run", (UNNAMED, "run")),
    ],
)
def test_java_method_references(
    tmp_path: Path, expression: str, expected: tuple[str | None, str]
) -> None:
    facts = parse(tmp_path, "A.java", f"class A {{ Object o = {expression}; }}")
    assert expected in [item[1:] for item in references(facts, "call")]


def test_anonymous_classes_do_not_take_the_name_of_a_method(tmp_path: Path) -> None:
    source = "class A { Object o = new Run() { public void run() {} }; void run() {} }"
    java = parse(tmp_path, "A.java", source)
    assert list(symbols(java)) == ["A", "A.<anonymous>.run", "A.run"]
    php = parse(tmp_path, "a.php", "<?php $a = new class { function run() {} }; function run() {}")
    assert list(symbols(php)) == ["<anonymous>.run", "run"]


def test_java_visibility_and_entry_points(tmp_path: Path) -> None:
    source = "public record P(int x) { public P {} void main() {} } interface I { class In {} }"
    found = symbols(parse(tmp_path, "P.java", source))
    assert [name for name, s in found.items() if s.is_exported] == ["P", "P.P", "I.In"]
    assert not any(s.is_entrypoint for s in found.values())


TOKEN = "ghp_" + "a1" * 12


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("A.java", f"package com./* {TOKEN} */shop; class A {{}}"),
        ("A.java", f"import com./* {TOKEN} */lib.Tools; class A {{}}"),
        ("A.java", f'class A {{ Object o = make("{TOKEN}")::new; Object p = "{TOKEN}"::trim; }}'),
        ("a.cs", f"namespace A./* {TOKEN} */B {{ class C {{ }} }}"),
        ("a.cs", f'class A {{ void F() {{ "{TOKEN}".Trim(); }} }}'),
        (
            "a.php",
            f"<?php require '{TOKEN}'; use A\\/* {TOKEN} */B; '{TOKEN}'(); A\\/*{TOKEN}*/b();",
        ),
        ("a.php", "<?php \\A\u202e\\run();"),
    ],
)
def test_only_names_are_stored(tmp_path: Path, name: str, source: str) -> None:
    text = parse(tmp_path, name, source.replace("\\\\", "\\")).model_dump_json()
    assert TOKEN[4:] not in text
    assert "\u202e" not in text and "\\u202e" not in text


@pytest.mark.parametrize(
    ("body", "cyclomatic", "nesting"),
    [
        ("", 1, 0),
        ("if (a) {} else if (b) { while (c && d) {} } else {}", 5, 2),
        ("switch (a) { case 1: case 2: break; default: }", 3, 1),
        ("int x = switch (a) { case 1, 2 -> 3; default -> 4; };", 2, 1),
        ("try { for (var b : c) {} } catch (A | B e) {}", 3, 2),
        ("run(() -> a ? 1 : 2);", 2, 0),
    ],
)
def test_java_complexity(tmp_path: Path, body: str, cyclomatic: int, nesting: int) -> None:
    facts = parse(tmp_path, "A.java", f"class A {{ void f() {{ {body} }} }}")
    symbol = symbols(facts)["A.f"]
    assert (symbol.cyclomatic, symbol.nesting_depth) == (cyclomatic, nesting)


@pytest.mark.parametrize(
    ("body", "cyclomatic", "nesting"),
    [
        ("", 1, 0),
        ("if (a) {} else if (b) { while (c && d) {} } else {}", 5, 2),
        ("switch (a) { case 1: case 2: break; default: break; }", 3, 1),
        ("var x = a switch { 1 => 2, _ => 3 };", 2, 1),
        ("try { foreach (var b in c) {} } catch (E e) when (d) {}", 3, 2),
        ("return a ?? (b ? 1 : 2);", 3, 0),
    ],
)
def test_csharp_complexity(tmp_path: Path, body: str, cyclomatic: int, nesting: int) -> None:
    facts = parse(tmp_path, "a.cs", f"class A {{ void F() {{ {body} }} }}")
    symbol = symbols(facts)["A.F"]
    assert (symbol.cyclomatic, symbol.nesting_depth) == (cyclomatic, nesting)


@pytest.mark.parametrize(
    ("body", "cyclomatic", "nesting"),
    [
        ("", 1, 0),
        ("if ($a) {} elseif ($b) {} else if ($c) { while ($d) {} } else {}", 5, 2),
        ("switch ($a) { case 1: case 2: break; default: }", 3, 1),
        ("return match($a) { 1, 2 => 3, default => 4 };", 2, 1),
        ("try { foreach ($a as $b) {} } catch (E $e) {}", 3, 2),
        ("return $a && $b || $c ?? $d and $e;", 5, 0),
    ],
)
def test_php_complexity(tmp_path: Path, body: str, cyclomatic: int, nesting: int) -> None:
    facts = parse(tmp_path, "a.php", f"<?php function f() {{ {body} }}")
    symbol = symbols(facts)["f"]
    assert (symbol.cyclomatic, symbol.nesting_depth) == (cyclomatic, nesting)


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("A.java", "class A { void good() { go(); } void bad() { int x = = 1; if (a) {} } }"),
        ("a.cs", "class A { void good() { go(); } void bad() { int x = = 1; if (a) {} } }"),
        ("a.php", "<?php class A { function good() { go(); } function bad() { $x = = 1; } }"),
    ],
)
def test_a_method_with_an_error_has_no_complexity(tmp_path: Path, name: str, source: str) -> None:
    facts = parse(tmp_path, name, source)
    found = symbols(facts)
    assert facts.file.parse_status is ParseStatus.PARTIAL
    assert found["A.good"].cyclomatic == 1
    assert "A.bad" not in found or found["A.bad"].cyclomatic is None


@pytest.mark.parametrize(
    ("name", "source", "kept"),
    [
        ("a.cs", "namespace A {" * 60 + "class C { }" + "}" * 60 + " class D { }", ["D"]),
        ("a.cs", f"namespace {'A' * 401} {{ class C {{ }} }} class D {{ }}", ["D"]),
        ("a.php", f"<?php namespace {'A' * 401}; function f() {{}}", []),
        ("a.php", f"<?php use {'A' * 401}\\{{B\\C}}; function f() {{}}", ["f"]),
        ("A.java", f"package {'a' * 401}; class A {{}}", []),
    ],
)
def test_names_beyond_the_limits_are_left_out(
    tmp_path: Path, name: str, source: str, kept: list[str]
) -> None:
    facts = parse(tmp_path, name, source)
    assert facts.file.parse_status is ParseStatus.PARTIAL
    assert list(symbols(facts)) == kept
    assert "None" not in facts.model_dump_json()


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("A.java", "class A { Object x = a" + ".b()" * 100_000 + "; }"),
        ("a.cs", "namespace A {" * 20_000 + "}" * 20_000),
        ("a.php", "<?php " + "namespace A" + "\\A" * 100_000 + "; function f() {}"),
        ("b.php", "<?php " + "if ($a) {" * 20_000 + "}" * 20_000),
    ],
)
def test_hostile_files_stay_small(tmp_path: Path, name: str, source: str) -> None:
    assert len(parse(tmp_path, name, source, timeout=1).model_dump_json()) < 1_000_000


def test_php_calls_of_a_computed_target_are_dynamic(tmp_path: Path) -> None:
    source = "<?php new $this->cls(); $o->{$this->m}(); ($this->cb)(); new ($this->cls)(); (run)();"
    facts = parse(tmp_path, "a.php", source)
    assert references(facts, "call") == [("", None, "?!")] * 4 + [("", None, "run")]


def test_php_include_of_a_constant_is_dynamic(tmp_path: Path) -> None:
    facts = parse(tmp_path, "a.php", "<?php require CONFIG_FILE; require A\\B; require 'c.php';")
    assert [r.is_dynamic for r in facts.references] == [True, True, False]
    assert imports(facts) == [("?", "*", None), ("?", "*", None), ("c.php", "*", None)]


def test_php_function_does_not_inherit_what_its_anonymous_class_does(tmp_path: Path) -> None:
    source = "<?php function make() { return new class extends Base {}; }"
    assert references(parse(tmp_path, "a.php", source), "inherit") == [("", None, "Base")]


def test_csharp_global_names_are_complete(tmp_path: Path) -> None:
    source = """
    using global::Lib.Text;
    using global::Lib;
    class A : global::Base, global::Box<int> {
        void M() { new global::Cart(); global::Lib.X.Go(); global::Cart c = new(); }
    }
    record R(int X) : Lib.Base<int>(X);
    """
    facts = parse(tmp_path, "a.cs", source)
    assert imports(facts) == [("Lib.Text", "*", "*"), ("Lib", "*", "*")]
    assert references(facts, "inherit") == [
        ("A", ".", "Base"),
        ("A", ".", "Box"),
        ("R", "Lib", "Base"),
    ]
    assert references(facts, "call") == [
        ("A.M", ".", "Cart"),
        ("A.M", ".Lib.X", "Go"),
        ("A.M", ".", "Cart"),
    ]


def test_csharp_destructors_and_private_protected(tmp_path: Path) -> None:
    source = (
        "class A { A() {} ~A() {} private protected void M() {} protected internal void N() {} }"
    )
    found = symbols(parse(tmp_path, "a.cs", source))
    assert set(found) == {"A", "A.A", "A.~A", "A.M", "A.N"}
    assert (found["A.M"].is_exported, found["A.N"].is_exported) == (False, True)
