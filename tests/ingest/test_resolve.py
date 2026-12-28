from __future__ import annotations

import time
from pathlib import Path

import pytest
from tests.ingest.parsing import CONFIG

from codestrata.contracts import FileFacts
from codestrata.db import open_index
from codestrata.ingest.modules import PythonModules, ScriptModules
from codestrata.ingest.parser import parse_file
from codestrata.ingest.resolve import link
from codestrata.ingest.traverse import PARSED_LANGUAGES, walk_repository


def linked(root: Path, files: dict[str, str]) -> dict[tuple[str, str, str], str]:
    """The resolution of each edge, by (source, target, kind)."""

    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    facts = [
        parse_file(str(root), record, max_bytes=CONFIG.max_file_bytes, timeout=10)
        if record.language in PARSED_LANGUAGES
        else FileFacts(file=record)
        for record in walk_repository(root, CONFIG).files
    ]
    with open_index(root, fresh=True) as index:
        index.update_files(facts, removed=(), extractor_digest="v1")
        index.replace_edges(link(root, index, CONFIG.max_file_bytes))
        return {(e.src_id, e.dst_id, e.kind.value): e.resolution.value for e in index.edges()}


def calls(edges: dict[tuple[str, str, str], str], src: str) -> set[tuple[str, str]]:
    return {(dst, how) for (s, dst, kind), how in edges.items() if (s, kind) == (src, "call")}


def imports(edges: dict[tuple[str, str, str], str], src: str) -> set[tuple[str, str]]:
    return {(dst, how) for (s, dst, kind), how in edges.items() if (s, kind) == (src, "import")}


def bases(edges: dict[tuple[str, str, str], str], src: str) -> set[tuple[str, str]]:
    return {(dst, how) for (s, dst, kind), how in edges.items() if (s, kind) == (src, "inherit")}


# Python


def test_python_names_follow_scopes_and_imports(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "shop/__init__.py": "from .cart import Cart as Basket\n",
            "shop/cart.py": "class Cart:\n    def add(self): pass\ndef total(): pass\n",
            "shop/tax.py": "RATE = 1\n",
            "app.py": """\
import os.path
import requests
import shop.cart
import shop.cart as sc
from shop import Basket, tax
from shop.tax import RATE

def helper(): pass

def run():
    def helper(): pass
    helper()
    Basket()
    Basket.add(1)
    shop.cart.total()
    os.path.join()
    requests.get()
    print()

def outer():
    helper()
    sc.total()
""",
        },
    )
    assert imports(edges, "app.py") == {
        ("external:os", "exact"),
        ("external:requests", "exact"),
        ("shop/cart.py", "exact"),
        ("shop/__init__.py", "exact"),
        ("shop/cart.py::Cart", "exact"),
        ("shop/tax.py", "exact"),
    }
    assert calls(edges, "app.py::run") == {
        ("app.py::run.helper", "exact"),
        ("shop/cart.py::Cart", "exact"),
        ("shop/cart.py::Cart.add", "exact"),
        ("shop/cart.py::total", "exact"),
        ("external:os", "exact"),
        ("external:requests", "exact"),
        ("unresolved:print", "heuristic"),
    }
    assert calls(edges, "app.py::outer") == {
        ("app.py::helper", "exact"),
        ("shop/cart.py::total", "exact"),
    }


def test_python_methods_use_the_class_and_its_bases(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "base.py": "class Base:\n    def save(self): pass\n    def load(self): pass\n",
            "a.py": """\
from base import Base
from lib import Other

class A(Base):
    def run(self):
        self.save()
        self.step()
        super().load()
        self.client.close()
    def step(self): pass
    def load(self): pass

class B(Other, Base):
    def run(self):
        self.save()
""",
        },
    )
    assert calls(edges, "a.py::A.run") == {
        ("base.py::Base.save", "exact"),
        ("a.py::A.step", "exact"),
        ("base.py::Base.load", "exact"),
        ("unresolved:close", "heuristic"),
    } | {("unresolved:super", "heuristic")}
    assert bases(edges, "a.py::B") == {("external:lib", "exact"), ("base.py::Base", "exact")}
    # `Other` comes first and could define `save`.
    assert calls(edges, "a.py::B.run") == {("base.py::Base.save", "heuristic")}
    assert edges["base.py::Base.load", "a.py::A.load", "dispatch"] == "heuristic"


def test_a_name_alone_is_never_exact(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "a.py": "class A:\n    def only(self): pass\n    def twice(self): pass\n",
            "b.py": "class B:\n    def twice(self): pass\ndef only_function(): pass\n",
            "c.py": "def run(x):\n    x.only()\n    x.twice()\n    only_function()\n",
            "d.js": "export function f(x) { x.only(); }",
        },
    )
    assert calls(edges, "c.py::run") == {
        ("a.py::A.only", "heuristic"),
        ("unresolved:twice", "heuristic"),
        ("unresolved:only_function", "heuristic"),
    }
    assert calls(edges, "d.js::f") == {("unresolved:only", "heuristic")}  # another language


def test_calls_chosen_at_run_time_are_never_better_than_dynamic(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "a.py": """\
from importlib import import_module
import importlib
def target(): pass
def run(target, name):
    target()
    getattr(run, name)()
    importlib.import_module(name)
""",
            "b.js": "import(name); class A extends mix(B) {}",
        },
    )
    assert calls(edges, "a.py::run") == {
        ("unresolved:target", "dynamic"),
        ("unresolved:getattr", "dynamic"),
        ("unresolved:?", "dynamic"),
        ("external:importlib", "dynamic"),
    }
    assert imports(edges, "b.js") == {("unresolved:?", "dynamic")}
    assert bases(edges, "b.js::A") == {("unresolved:?", "dynamic")}


def test_definitions_with_one_name_are_all_candidates(tmp_path: Path) -> None:
    source = "try:\n    from lib import run\nexcept ImportError:\n    def run(): pass\nrun()\n"
    twice = "def go(): pass\ndef go(): pass\ndef main(): go()\n"
    edges = linked(tmp_path, {"a.py": source, "b.py": twice})
    assert calls(edges, "a.py") == {("a.py::run", "heuristic"), ("external:lib", "heuristic")}
    assert calls(edges, "b.py::main") == {("b.py::go", "heuristic"), ("b.py::go#2", "heuristic")}


def test_python_import_cycles_and_star_imports(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "a.py": "from b import *\nfrom b import missing\ndef one(): two()\n",
            "b.py": "from a import *\nfrom c import *\ndef three(): one()\n",
            "c.py": "def two(): pass\n",
        },
    )
    assert calls(edges, "a.py::one") == {("c.py::two", "exact")}
    assert calls(edges, "b.py::three") == {("a.py::one", "exact")}
    assert ("b.py", "exact") in imports(edges, "a.py")


def test_imports_inside_a_function_stay_there(tmp_path: Path) -> None:
    source = "def f():\n    from lib import go\n    go()\ndef g():\n    go()\n"
    edges = linked(tmp_path, {"a.py": source})
    assert calls(edges, "a.py::f") == {("external:lib", "exact")}
    assert calls(edges, "a.py::g") == {("unresolved:go", "heuristic")}


# JavaScript and TypeScript


def test_script_imports_and_exports(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "src/cart.ts": """\
export function add() {}
function hidden() {}
export default class Cart { static make() {} }
export { hidden as shown };
""",
            "src/index.ts": 'export * from "./cart.js";\nexport { add as plus } from "./cart";\n',
            "src/old.js": "module.exports = { go };\nfunction go() {}\n",
            "src/one.js": "function solo() {}\nmodule.exports = solo;\n",
            "src/app.tsx": """\
import React, { useState } from "react";
import Cart, { add as plusOne } from "./cart";
import * as all from ".";
import "./style.css";
const old = require("./old");
const solo = require("./one");
export function App() {
  useState();
  plusOne();
  Cart.make();
  all.shown();
  all.plus();
  old.go();
  solo();
  this.missing();
}
""",
            "src/style.css": "a {}",
        },
    )
    assert imports(edges, "src/app.tsx") == {
        ("external:react", "exact"),
        ("src/cart.ts::Cart", "exact"),
        ("src/cart.ts::add", "exact"),
        ("src/index.ts", "exact"),
        ("src/style.css", "exact"),
        ("src/old.js", "exact"),
        ("src/one.js", "exact"),
    }
    assert calls(edges, "src/app.tsx::App") == {
        ("external:react", "exact"),
        ("src/cart.ts::add", "exact"),
        ("src/cart.ts::Cart.make", "exact"),
        ("src/cart.ts::hidden", "exact"),
        ("src/old.js::go", "exact"),
        ("src/one.js::solo", "exact"),
        ("unresolved:missing", "heuristic"),
    }


def test_configuration_chooses_modules(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "tsconfig.json": '{"references": [{"path": "./tsconfig.app.json"}]}',
            "tsconfig.app.json": """\
{
  // comments and trailing commas are allowed
  "extends": "./base.json", /* "paths": {} */
  "compilerOptions": { "paths": { "@/*": ["src/*"], "@/lib/*": ["lib/*"], "~url": ["src//x"], }, },
}
""",
            "base.json": '{"compilerOptions": {"baseUrl": "."}}',
            "src/x.ts": "export function x() {}",
            "lib/y.ts": "export function y() {}",
            "packages/ui/package.json": '{"name": "@shop/ui", "main": "dist/index.js"}',
            "packages/ui/src/index.ts": "export function Button() {}",
            "packages/ui/src/icons.ts": "export function Icon() {}",
            "src/a.ts": """\
import { x } from "@/x";
import { y } from "@/lib/y";
import { x as again } from "src/x";
import { Button } from "@shop/ui";
import { Icon } from "@shop/ui/icons";
import { other } from "@shop/other/deep/file";
import { gone } from "./gone";
import { gone2 } from "@/gone";
x();
""",
        },
    )
    assert imports(edges, "src/a.ts") == {
        ("src/x.ts::x", "config"),
        ("lib/y.ts::y", "config"),
        ("packages/ui/src/index.ts::Button", "config"),
        ("packages/ui/src/icons.ts::Icon", "config"),
        ("external:@shop/other", "exact"),
        ("unresolved:./gone", "heuristic"),
        ("unresolved:@/gone", "heuristic"),
    }
    assert calls(edges, "src/a.ts") == {("src/x.ts::x", "config")}


@pytest.mark.parametrize(
    "text",
    [
        "[]",
        '{"compilerOptions": 1, "extends": 2, "references": 3}',
        '{"compilerOptions": {"baseUrl": 1, "paths": {"a": 1, "b": [2]}}, "references": [1, {}]}',
        '{"extends": "./tsconfig.json"}',
        '{"compilerOptions": {"baseUrl": "../../.."}}',
        '{"compilerOptions": {"paths": {"*": ["/etc/*", "../*"]}}}',
        "[" * 100_000,
        '"' + '\\"' * 200_000,
        "/*" * 200_000,
        "\udcff",
    ],
)
def test_hostile_configuration_only_selects_indexed_files(tmp_path: Path, text: str) -> None:
    (tmp_path / "tsconfig.json").write_bytes(text.encode("utf-8", "surrogateescape"))
    (tmp_path / "package.json").write_bytes(text.encode("utf-8", "surrogateescape"))
    edges = linked(tmp_path, {"a.js": 'import "passwd"; import "../../b"; import "%";'})
    assert imports(edges, "a.js") == {
        ("external:passwd", "exact"),
        ("unresolved:../../b", "heuristic"),
        ("unresolved:%", "heuristic"),
    }


def test_script_globals_and_shadowed_methods(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "a.js": """\
const api = { run() { run(); } };
class A extends B { constructor() { super(); } }
""",
            "b.js": "function run() {} class B {}",
        },
    )
    # Scripts share global functions, so the only `run` is a good guess and not a fact.
    assert calls(edges, "a.js::run") == {("b.js::run", "heuristic")}
    assert calls(edges, "a.js::A.constructor") == {("unresolved:B", "heuristic")}


# Java, C# and PHP


def test_java_names(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "shop/Cart.java": """\
package com.shop;
public class Cart extends Base {
  public Cart() { super(); }
  static Cart make() { return new Cart(); }
  void run() { save(); make(); new Item(); List.of(); Tax.rate(); this.save(); trim(); }
  class Item {}
}
""",
            "shop/Base.java": "package com.shop; class Base { void save() {} }",
            "tax/Tax.java": "package com.tax; public class Tax { public static void rate() {} }",
            "tax/Text.java": "package com.tax; public class Text { static void trim() {} }",
            "tax/Order.java": """\
package com.tax;
import com.shop.*;
import com.shop.Missing;
class Order { void go() { new Cart(); Cart.make(); com.shop.Cart.make(); new Tax(); new Nope(); } }
""",
        }
        | {
            "shop/Uses.java": """\
package com.shop;
import java.util.List;
import com.tax.Tax;
import static com.tax.Text.trim;
class Uses { void go() { List.of(); Tax.rate(); trim(); save(); } }
"""
        },
    )
    assert calls(edges, "shop/Cart.java::com.shop.Cart.run") == {
        ("shop/Base.java::com.shop.Base.save", "exact"),
        ("shop/Cart.java::com.shop.Cart.make", "exact"),
        ("shop/Cart.java::com.shop.Cart.Item", "exact"),
        ("unresolved:of", "heuristic"),
        ("tax/Tax.java::com.tax.Tax.rate", "heuristic"),  # not imported
        ("unresolved:trim", "heuristic"),
    }
    assert calls(edges, "shop/Cart.java::com.shop.Cart.Cart") == {
        ("shop/Base.java::com.shop.Base", "exact")
    }
    assert calls(edges, "shop/Cart.java::com.shop.Cart.make") == {
        ("shop/Cart.java::com.shop.Cart", "exact")
    }
    assert calls(edges, "tax/Order.java::com.tax.Order.go") == {
        ("shop/Cart.java::com.shop.Cart", "exact"),
        ("shop/Cart.java::com.shop.Cart.make", "exact"),
        ("tax/Tax.java::com.tax.Tax", "exact"),
        ("unresolved:Nope", "heuristic"),
    }
    assert imports(edges, "tax/Order.java") == {("unresolved:com.shop.Missing", "heuristic")}
    assert calls(edges, "shop/Uses.java::com.shop.Uses.go") == {
        ("external:java.util", "exact"),
        ("tax/Tax.java::com.tax.Tax.rate", "exact"),
        ("tax/Text.java::com.tax.Text.trim", "exact"),
        ("unresolved:save", "heuristic"),  # only visible in subclasses of Base
    }


def test_an_unknown_inner_base_makes_outer_methods_uncertain(tmp_path: Path) -> None:
    source = """\
package p;
class A {
  void save() {}
  void run() { new Thread() { public void go() { save(); } }; }
  class In extends Unknown { void go() { save(); } }
  class Plain { void go() { save(); } }
}
"""
    edges = linked(tmp_path, {"A.java": source})
    target = "A.java::p.A.save"
    assert calls(edges, "A.java::p.A.run.<anonymous>.go") == {(target, "heuristic")}
    assert calls(edges, "A.java::p.A.In.go") == {(target, "heuristic")}
    assert calls(edges, "A.java::p.A.Plain.go") == {(target, "exact")}


def test_overloads_are_all_candidates(tmp_path: Path) -> None:
    source = "package p; class A { void f(int a) {} void f(String a) {} void g() { f(1); } }"
    edges = linked(tmp_path, {"A.java": source})
    assert calls(edges, "A.java::p.A.g") == {
        ("A.java::p.A.f", "heuristic"),
        ("A.java::p.A.f#2", "heuristic"),
    }


def test_csharp_names(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "Cart.cs": """\
namespace Shop.Core {
  public class Cart : Base { public static void Make() {} void Run() { new Tax(); base.Save(); } }
}
""",
            "Base.cs": "namespace Shop.Core; public class Base { public void Save() {} }",
            "Tax.cs": "namespace Shop; public class Tax {}",
            "Other.cs": "namespace Other; public class Cart {} public class Only {}",
            "App.cs": """\
using System.Text;
using Shop.Core;
using static Shop.Core.Cart;
using T = Shop.Tax;
class App {
  void One() { Cart.Make(); Make(); new T(); global::Shop.Tax.X(); new Base(); }
  void Two(Cart c) { c.Save(); Other.Only.Y(); }
}
""",
            "Both.cs": "using Shop.Core; using Other; class Both { void Go() { new Cart(); } }",
        },
    )
    assert bases(edges, "Cart.cs::Shop.Core.Cart") == {("Base.cs::Shop.Core.Base", "exact")}
    assert calls(edges, "Cart.cs::Shop.Core.Cart.Run") == {
        ("Tax.cs::Shop.Tax", "exact"),
        ("Base.cs::Shop.Core.Base.Save", "exact"),
    }
    assert imports(edges, "App.cs") == {
        ("external:System.Text", "exact"),
        ("Cart.cs::Shop.Core.Cart", "exact"),
        ("Tax.cs::Shop.Tax", "exact"),
    }
    assert calls(edges, "App.cs::App.One") == {
        ("Cart.cs::Shop.Core.Cart.Make", "exact"),
        ("Tax.cs::Shop.Tax", "exact"),
        ("unresolved:X", "heuristic"),
        ("Base.cs::Shop.Core.Base", "exact"),
    }
    assert calls(edges, "App.cs::App.Two") == {
        ("Base.cs::Shop.Core.Base.Save", "heuristic"),
        ("unresolved:Y", "heuristic"),
    }
    assert calls(edges, "Both.cs::Both.Go") == {
        ("Cart.cs::Shop.Core.Cart", "heuristic"),
        ("Other.cs::Other.Cart", "heuristic"),
    }


def test_a_class_never_inherits_itself_or_a_method(tmp_path: Path) -> None:
    source = "namespace N; class Bar : Bar { Bar() {} } class Foo : Run { void Run() {} }"
    edges = linked(tmp_path, {"a.cs": source})
    assert bases(edges, "a.cs::N.Bar") == {("unresolved:Bar", "heuristic")}
    assert bases(edges, "a.cs::N.Foo") == {("unresolved:Run", "heuristic")}


def test_php_names(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "src/Cart.php": """\
<?php
namespace Shop;
use Lib\\Client;
use Shop\\Tax\\Rate as R;
require __DIR__ . '/boot.php';
require 'boot.php';
require $path;
class Cart extends Base {
  function run() {
    $this->save(); self::make(); parent::save(); new R(); Client::open();
    tax(); \\tax(); strlen(); new Plain();
  }
  static function make() {}
}
""",
            "src/Base.php": "<?php namespace Shop; class Base { function save() {} } ",
            "src/Rate.php": "<?php namespace Shop\\Tax; class Rate {}",
            "src/boot.php": "<?php function tax() {} class Plain {}",
        },
    )
    assert imports(edges, "src/Cart.php") == {
        ("external:Lib", "exact"),
        ("src/Rate.php::Shop.Tax.Rate", "exact"),
        ("src/boot.php", "exact"),
        ("unresolved:?", "dynamic"),
    }
    assert calls(edges, "src/Cart.php::Shop.Cart.run") == {
        ("src/Base.php::Shop.Base.save", "exact"),
        ("src/Cart.php::Shop.Cart.make", "exact"),
        ("src/Rate.php::Shop.Tax.Rate", "exact"),
        ("external:Lib", "exact"),
        ("src/boot.php::tax", "exact"),
        ("unresolved:strlen", "heuristic"),
        ("unresolved:Plain", "heuristic"),  # classes are not looked up outside the namespace
    }


# Names that look certain and are not


def test_this_inside_an_object_literal_is_not_the_class(tmp_path: Path) -> None:
    source = "class A { save(){} run(){ return { go(){ this.save(); } }; } }"
    edges = linked(tmp_path, {"a.js": source})
    assert calls(edges, "a.js::A.run.go") == {("a.js::A.save", "heuristic")}


def test_several_bases_with_the_same_method(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "a.py": """\
class A:
    def save(self): pass
    def only(self): pass
class B(A): pass
class C(A):
    def save(self): pass
class D(B, C):
    def go(self): self.save(); self.only()
""",
            "a.php": """\
<?php
class Base { function save() {} function load() {} }
interface I { function load(); }
trait T { function save() {} }
class X extends Base implements I { use T; function go() { $this->save(); $this->load(); } }
""",
            "A.java": """\
class Base { void save() {} }
interface I { void save(); }
class X extends Base implements I { void go() { save(); } }
""",
        },
    )
    assert calls(edges, "a.py::D.go") == {
        ("a.py::A.save", "heuristic"),
        ("a.py::C.save", "heuristic"),
        ("a.py::A.only", "exact"),
    }
    assert calls(edges, "a.php::X.go") == {
        ("a.php::Base.save", "heuristic"),
        ("a.php::T.save", "heuristic"),
        ("a.php::Base.load", "exact"),
    }
    # Whether these are one method or two overloads depends on their parameters.
    assert calls(edges, "A.java::X.go") == {("A.java::Base.save", "heuristic")}


def test_a_function_in_a_property_is_not_a_name(tmp_path: Path) -> None:
    source = (
        "api.close = function(){}; X.prototype.save = () => 1; function f(){ close(); save(); }"
    )
    edges = linked(tmp_path, {"a.js": source})
    assert calls(edges, "a.js::f") == {
        ("unresolved:close", "heuristic"),
        ("unresolved:save", "heuristic"),
    }


def test_the_innermost_import_wins(tmp_path: Path) -> None:
    source = """\
def outer():
    def go(): pass
    def inner():
        from lib import go
        go()
    def missing():
        from .gone import go
        go()
    go()
"""
    edges = linked(tmp_path, {"a.py": source})
    assert calls(edges, "a.py::outer.inner") == {("external:lib", "exact")}
    assert calls(edges, "a.py::outer.missing") == {("unresolved:go", "heuristic")}
    assert calls(edges, "a.py::outer") == {("a.py::outer.go", "exact")}


def test_classes_outside_the_namespace_are_not_found(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "plain.php": "<?php class Plain { static function make() {} } function tax() {}",
            "a.php": "<?php namespace Shop; function tax() {} class A { function go() { "
            "Plain::make(); \\Plain::make(); } } tax();",
            "Plain.java": "class Plain { static void make() {} }",
            "A.java": "package p; class A { void go() { Plain.make(); } }",
        },
    )
    assert ("plain.php::Plain.make", "exact") in calls(edges, "a.php::Shop.A.go")
    assert calls(edges, "a.php") == {("a.php::Shop.tax", "exact")}
    assert calls(edges, "A.java::p.A.go") == {("Plain.java::Plain.make", "heuristic")}


def test_csharp_imports_compete_with_outer_namespaces(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "Tax.cs": "namespace Shop { class Tax {} class Only {} }",
            "Other.cs": "namespace Other { class Tax {} class T {} }",
            "A.cs": """\
using T = Other.Tax;
namespace Shop.Core {
  using Other;
  class A { void Go() { new Tax(); } void Two() { new Only(); } void Three() { new T(); } }
  class T {}
}
""",
        },
    )
    assert calls(edges, "A.cs::Shop.Core.A.Go") == {
        ("Tax.cs::Shop.Tax", "heuristic"),
        ("Other.cs::Other.Tax", "heuristic"),
    }
    assert calls(edges, "A.cs::Shop.Core.A.Two") == {("Tax.cs::Shop.Only", "exact")}
    assert calls(edges, "A.cs::Shop.Core.A.Three") == {
        ("A.cs::Shop.Core.T", "heuristic"),
        ("Other.cs::Other.Tax", "heuristic"),
    }


def test_a_local_module_can_hide_a_standard_one(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {"queue.py": "", "app.py": "import queue\n", "pkg/__init__.py": "", "pkg/json.py": ""}
        | {"pkg/a.py": "import json\n"},
    )
    assert imports(edges, "app.py") == {("queue.py", "heuristic")}
    assert imports(edges, "pkg/a.py") == {("external:json", "exact")}


def test_this_in_a_callback_is_not_the_class(tmp_path: Path) -> None:
    source = """\
class A {
  close() {}
  one() { on("end", function () { this.close(); }); }
  two() { on("end", () => { this.close(); }); }
}
const make = function () { return class B { shut() {} three() { this.shut(); } }; };
"""
    edges = linked(tmp_path, {"a.js": source})
    assert ("a.js::A.close", "heuristic") in calls(edges, "a.js::A.one")
    assert ("a.js::A.close", "exact") in calls(edges, "a.js::A.two")


def test_an_unknown_ancestor_makes_later_bases_uncertain(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "a.py": """\
from lib import External
class B(External): pass
class C:
    def save(self): pass
class D(B, C):
    def go(self): self.save()
class E(C, B):
    def go(self): self.save()
""",
            "a.php": """\
<?php
class Base { function save() {} }
class X extends Base { use \\Vendor\\Thing; function go() { $this->save(); } }
class Y extends Base { function go() { $this->save(); } }
""",
            "A.java": """\
class Outer { void save() {}
  class Local extends Thread {}
  class In extends Local { void go() { save(); } } }
""",
        },
    )
    assert calls(edges, "a.py::D.go") == {("a.py::C.save", "heuristic")}
    assert calls(edges, "a.py::E.go") == {("a.py::C.save", "exact")}
    assert calls(edges, "a.php::X.go") == {("a.php::Base.save", "heuristic")}
    assert calls(edges, "a.php::Y.go") == {("a.php::Base.save", "exact")}
    assert calls(edges, "A.java::Outer.In.go") == {("A.java::Outer.save", "heuristic")}


def test_unknown_ancestors_count_wherever_they_are(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "Screen.java": """\
class LocalBase {}
class Screen {
  Object getItem(int i) { return null; }
  class Items extends ArrayAdapter {
    class Holder extends LocalBase {}
    void bind() { getItem(0); }
  }
}
""",
            "a.php": """\
<?php
trait T { use \\Vendor\\Thing; }
class Base { function save() {} }
class X extends Base { use T; function go() { $this->save(); } }
""",
            "b.py": "def run(): pass\n",
            "c.py": "from vendor import *\n",
            "d.py": "from b import *\nfrom c import *\nrun()\n",
            "e.py": "from b import *\nrun()\n",
        },
    )
    assert calls(edges, "Screen.java::Screen.Items.bind") == {
        ("Screen.java::Screen.getItem", "heuristic")
    }
    assert calls(edges, "a.php::X.go") == {("a.php::Base.save", "heuristic")}
    assert calls(edges, "d.py") == {("b.py::run", "heuristic")}
    assert calls(edges, "e.py") == {("b.py::run", "exact")}


def test_a_member_with_the_name_of_its_type(tmp_path: Path) -> None:
    source = """\
namespace N;
class Address {}
class A { public Address Address => new Address(); void Go() { Run(); } void Run() {} }
"""
    edges = linked(tmp_path, {"a.cs": source})
    assert ("a.cs::N.Address", "heuristic") in calls(edges, "a.cs::N.A.Address")
    assert calls(edges, "a.cs::N.A.Go") == {("a.cs::N.A.Run", "exact")}


def test_an_unknown_star_import_can_replace_names(tmp_path: Path) -> None:
    source = "from utils import *\nfrom tkinter import *\nButton()\n"
    edges = linked(tmp_path, {"utils.py": "def Button(): pass\n", "a.py": source})
    assert calls(edges, "a.py") == {("utils.py::Button", "heuristic")}


def test_csharp_alias_against_an_outer_type(tmp_path: Path) -> None:
    source = """\
using T = Other.Tax;
namespace Shop.Core { class A { void Go() { new T(); } } }
namespace Shop { class T {} }
namespace Other { class Tax {} }
"""
    edges = linked(tmp_path, {"a.cs": source})
    assert calls(edges, "a.cs::Shop.Core.A.Go") == {
        ("a.cs::Shop.T", "heuristic"),
        ("a.cs::Other.Tax", "heuristic"),
    }


# Limits


def test_a_name_with_very_many_definitions(tmp_path: Path) -> None:
    files = {f"t{n}.php": "<?php function tax() {} class Plain {}" for n in range(20)}
    files |= {f"T{n}.java": "class Plain { static void make() {} }" for n in range(20)}
    source = (
        "<?php namespace Shop; class A { function go() { tax(); new Plain(); Plain::make(); } }"
    )
    java = "package p; class A extends Plain { void go() { new Plain(); Plain.make(); make(); } }"
    edges = linked(tmp_path, files | {"a.php": source, "A.java": java})
    names = {("unresolved:tax", "heuristic"), ("unresolved:Plain", "heuristic")}
    assert names <= calls(edges, "a.php::Shop.A.go")
    assert {how for _, how in calls(edges, "A.java::p.A.go")} == {"heuristic"}


def test_a_project_is_found_again_after_another_refers_to_it(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "a/tsconfig.json": '{"references": [{"path": ".."}]}',
            "a/a.ts": "import '@/x';",
            "tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["src/*"]}}}',
            "b/b.ts": "import '@/x';",
            "src/x.ts": "",
        },
    )
    assert imports(edges, "a/a.ts") == imports(edges, "b/b.ts") == {("src/x.ts", "config")}


def test_configuration_must_be_json(tmp_path: Path) -> None:
    # Otherwise a change of its text would not be seen as a change of configuration.
    settings = '{"compilerOptions": {"paths": {"@/*": ["./*"]}}}'
    files = {"tsconfig.json": '{"extends": "./paths.py"}', "paths.py": settings}
    edges = linked(tmp_path, files | {"a.ts": "import '@/x';", "x.ts": ""})
    assert imports(edges, "a.ts") == {("unresolved:@/x", "heuristic")}


def test_huge_configuration_is_read_once(tmp_path: Path) -> None:
    paths = ", ".join(f'"p{n}/*": ["x/*"]' for n in range(30_000))
    references = ", ".join(['{"path": "b.json"}'] * 40_000)
    files = {
        "tsconfig.json": f'{{"references": [{references}]}}',
        "b.json": f'{{"extends": "./b.json", "compilerOptions": {{"paths": {{{paths}}}}}}}',
        "a.ts": "".join(f"import 'q{n}/a';\n" for n in range(5_000)),
    }
    start = time.perf_counter()
    edges = linked(tmp_path, files)
    assert len(imports(edges, "a.ts")) == 5_000
    assert time.perf_counter() - start < 20


def test_very_deep_directories(tmp_path: Path) -> None:
    modules = ScriptModules(tmp_path, {"d/" * 5_000 + "a.js": ""}, 1000)
    found = modules.find("d/" * 5_000 + "a.js", "lib")
    assert found == ("external:lib", "exact")
    names = [f"{'d/' * 3_000}{n}/utils.py" for n in range(50)]
    python = PythonModules(names)
    assert python.find(names[7].replace("utils", "app"), "utils") == (names[7], "exact")


def test_repeated_names_do_not_multiply(tmp_path: Path) -> None:
    source = "def f(): pass\n" * 5_000 + "".join(f"def g{n}(): f()\n" for n in range(5_000))
    edges = linked(tmp_path, {"a.py": source})
    assert calls(edges, "a.py::g7") == {("unresolved:f", "heuristic")}


def test_long_and_circular_inheritance_ends(tmp_path: Path) -> None:
    chain = "".join(f"class A{n}(A{n + 1}): pass\n" for n in range(3_000))
    source = chain + "class A3000(A0):\n    def go(self): self.missing()\n"
    edges = linked(tmp_path, {"a.py": source})
    assert calls(edges, "a.py::A3000.go") == {("unresolved:missing", "heuristic")}


def test_modules_that_all_import_each_other(tmp_path: Path) -> None:
    stars = "".join(f"from m{n} import *\n" for n in range(100))
    files = {f"m{n}.py": f"{stars}def f{n}(): pass\n" for n in range(100)}
    names = "".join(f"x{n}()\n" for n in range(10_000))
    start = time.perf_counter()
    edges = linked(tmp_path, files | {"a.py": f"{stars}{names}f7()\n"})
    assert ("m7.py::f7", "exact") in calls(edges, "a.py")
    assert time.perf_counter() - start < 20


def test_long_export_chains_end(tmp_path: Path) -> None:
    files = {f"m{n}.js": f"export * from './m{(n + 1) % 200}';" for n in range(200)}
    edges = linked(tmp_path, files | {"a.js": "import { x } from './m0'; x();"})
    assert calls(edges, "a.js") == {("unresolved:x", "heuristic")}


# Names that look certain and are not


def test_a_class_inside_a_class_uses_its_own_base(tmp_path: Path) -> None:
    inner = "class A { int save() { return 2; } class B extends Base { int x = save(); } }\n"
    java = "class Base { int save() { return 1; } }\n" + inner
    edges = linked(tmp_path, {"A.java": java})
    assert calls(edges, "A.java::A.B") == {("A.java::Base.save", "exact")}


@pytest.mark.parametrize("suffix", ["java", "cs"])
def test_overloads_in_base_types_are_candidates(tmp_path: Path, suffix: str) -> None:
    extends = "extends" if suffix == "java" else ":"
    source = f"""\
class Base {{ void save(String s, int i) {{}} void load() {{}} }}
class A {extends} Base {{ void save(int i) {{}} void go() {{ save("x"); this.save(1); load(); }} }}
class D {extends} Base {{ void save(int i, int j) {{}} void go() {{ save(1, 2); }} }}
class B {extends} Vendor {{ void save(int i) {{}} void go() {{ save(1); }} }}
class C {{ void save(int i) {{}} void go() {{ save(1); }} }}
"""
    name = f"A.{suffix}"
    edges = linked(tmp_path, {name: source})
    assert calls(edges, f"{name}::A.go") == {
        (f"{name}::A.save", "heuristic"),
        (f"{name}::Base.save", "heuristic"),
        (f"{name}::Base.load", "exact"),
    }
    # It can override the other one. The types of the parameters decide that.
    assert calls(edges, f"{name}::D.go") == {(f"{name}::D.save", "heuristic")}
    assert calls(edges, f"{name}::B.go") == {(f"{name}::B.save", "heuristic")}
    assert calls(edges, f"{name}::C.go") == {(f"{name}::C.save", "exact")}


def test_each_part_of_a_partial_class_can_name_a_base(tmp_path: Path) -> None:
    one = "partial class A { void Save(int i) {} void Go() { Save(1); } }\n"
    two = "class Base { void Save() {} }\npartial class A : Base { }\n"
    edges = linked(tmp_path, {"A.cs": one, "B.cs": two})
    targets = {("A.cs::A.Save", "heuristic"), ("B.cs::Base.Save", "heuristic")}
    assert calls(edges, "A.cs::A.Go") == targets


def test_an_unknown_base_can_hide_a_static_import(tmp_path: Path) -> None:
    go = "{ void go() { start(); new Tax(); } }\n"
    head = "package p; import static q.Text.start; import static lib.Text.stop; import q.Tax;\n"
    edges = linked(
        tmp_path,
        {
            "q/Text.java": "package q; public class Text { public static void start() {} }\n",
            "q/Tax.java": "package q; public class Tax { }\n",
            "p/A.java": f"{head}class A extends Thread {go}",
            "p/B.java": f"{head}class B {go}",
            "p/C.java": f"{head}class C extends Thread {{ void go() {{ stop(); }} }}\n",
        },
    )
    start, tax = "q/Text.java::q.Text.start", "q/Tax.java::q.Tax"
    assert calls(edges, "p/A.java::p.A.go") == {(start, "heuristic"), (tax, "exact")}
    assert calls(edges, "p/B.java::p.B.go") == {(start, "exact"), (tax, "exact")}
    assert calls(edges, "p/C.java::p.C.go") == {("external:lib.Text", "heuristic")}


def test_a_star_import_can_replace_a_definition(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "b.py": "__all__ = ['run']\ndef run(): pass\ndef open(p): pass\ndef _own(): pass\n",
            "a.py": "def run(): pass\ndef stay(): pass\nfrom b import *\nrun()\nstay()\n",
            "c.py": "from b import *\nopen('x')\n_own()\nrun()\n",
            "d.py": "from vendor import *\ndef run(): pass\nrun()\n",
            "e.py": "from a import run\nrun()\n",
        },
    )
    either = {("a.py::run", "heuristic"), ("b.py::run", "heuristic")}
    assert calls(edges, "a.py") == {*either, ("a.py::stay", "exact")}
    assert calls(edges, "c.py") == {
        ("b.py::open", "heuristic"),
        ("b.py::_own", "heuristic"),
        ("b.py::run", "exact"),
    }
    assert calls(edges, "d.py") == {("d.py::run", "heuristic")}
    assert calls(edges, "e.py") == either


def test_a_fallback_for_a_missing_import_is_not_exact(tmp_path: Path) -> None:
    fallback = "try:\n    from ._fast import run\nexcept ImportError:\n    "
    edges = linked(
        tmp_path,
        {
            "p/__init__.py": "",
            "p/_slow.py": "def run(): pass\n",
            "p/a.py": f"{fallback}from ._slow import run\nrun()\n",
            "p/m.py": f"{fallback}def run(): pass\n",
            "p/b.py": "from .m import run\nrun()\n",
        },
    )
    assert calls(edges, "p/a.py") == {("p/_slow.py::run", "heuristic")}
    assert calls(edges, "p/b.py") == {("p/m.py::run", "heuristic")}


def test_self_and_cls_are_only_the_first_parameter(tmp_path: Path) -> None:
    source = """\
class Registry:
    def create(self): pass
    @classmethod
    def make(cls: type): cls.create()
    def run(self, handlers):
        for cls in handlers:
            cls.create()
            cls()
    def each(self, items): items.sort(key=lambda self: self.create())
    @staticmethod
    def other(item, self): self.create()
    def good(self): self.create()
"""
    edges = linked(tmp_path, {"a.py": source})
    create = "a.py::Registry.create"
    for name in ("make", "good"):
        assert (create, "exact") in calls(edges, f"a.py::Registry.{name}")
    assert calls(edges, "a.py::Registry.run") == {
        (create, "heuristic"),
        ("unresolved:cls", "heuristic"),
    }
    assert (create, "heuristic") in calls(edges, "a.py::Registry.each")
    assert (create, "heuristic") in calls(edges, "a.py::Registry.other")


def test_calls_in_the_body_of_an_unnamed_class(tmp_path: Path) -> None:
    java = """\
class A { void add(String s) {}
  Object l() { return new java.util.ArrayList<String>() {{ add("x"); this.add("y"); }}; }
  Object m() { add("z"); return null; } }
enum E { ONE { int v = size(); }; int size() { return 1; } }
"""
    script = "class A { go() {} run() { return class { x = this.go(); }; } }\n"
    edges = linked(tmp_path, {"A.java": java, "a.js": script})
    assert calls(edges, "A.java::A.l") >= {("A.java::A.add", "heuristic")}
    assert ("A.java::A.add", "exact") not in calls(edges, "A.java::A.l")
    assert calls(edges, "A.java::A.m") == {("A.java::A.add", "exact")}
    assert ("A.java::E.size", "heuristic") in calls(edges, "A.java::E")
    assert calls(edges, "a.js::A.run") == {("a.js::A.go", "heuristic")}


def test_many_functions_can_import_the_same_name(tmp_path: Path) -> None:
    functions = "".join(f"def f{i}():\n    from y import go\n    go()\n" for i in range(30))
    go = "def go(): pass\n"
    edges = linked(tmp_path, {"x.py": go, "y.py": go, "a.py": f"from x import go\n{functions}"})
    assert calls(edges, "a.py::f29") == {("y.py::go", "exact")}


def test_too_many_imports_of_one_name_are_not_exact(tmp_path: Path) -> None:
    lines = "from x import go\n" * 17 + "from y import go\ngo()\n"
    go = "def go(): pass\n"
    edges = linked(tmp_path, {"x.py": go, "y.py": go, "a.py": lines})
    assert calls(edges, "a.py") == {("x.py::go", "heuristic")}


def test_an_unknown_using_inside_a_namespace_comes_first(tmp_path: Path) -> None:
    go = "class A { void Go() { new Tax(); } }"
    edges = linked(
        tmp_path,
        {
            "Tax.cs": "namespace Shop { class Tax {} }\n",
            "A.cs": f"namespace Shop.Core; using Vendor; {go}\n",
            "B.cs": f"using Vendor; namespace Shop.More {{ {go} }}\n",
        },
    )
    assert calls(edges, "A.cs::Shop.Core.A.Go") == {("Tax.cs::Shop.Tax", "heuristic")}
    assert calls(edges, "B.cs::Shop.More.A.Go") == {("Tax.cs::Shop.Tax", "exact")}


def test_a_search_of_base_classes_that_stops_early_is_not_exact(tmp_path: Path) -> None:
    chain = "".join(f"class B{i}(B{i + 1}): pass\n" for i in range(70))
    source = f"""\
class A:
    def save(self): pass
class C(A): pass
class B70(A):
    def save(self): pass
{chain}class E(C, B0):
    def go(self): self.save()
"""
    many = "".join(f"class M{i}: pass\n" for i in range(40))
    names = ", ".join(f"M{i}" for i in range(40))
    wide = f"{many}class Last:\n    def save(self): pass\nclass W(Last, {names}):\n"
    wide += "    def go(self): self.save()\n"
    edges = linked(tmp_path, {"a.py": source, "w.py": wide})
    assert calls(edges, "a.py::E.go") == {("a.py::A.save", "heuristic")}
    assert calls(edges, "w.py::W.go") == {("w.py::Last.save", "heuristic")}


def test_a_private_function_does_not_hide_an_export(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "b.ts": "export function run() {}\n",
            "index.ts": 'function run() {}\nexport * from "./b";\n',
            "a.ts": 'import { run } from "./index";\nrun();\n',
        },
    )
    assert calls(edges, "a.ts") == {("b.ts::run", "exact")}


def test_star_imports_beyond_the_limits_are_not_exact(tmp_path: Path) -> None:
    files = {f"m{i}.py": f"def f{i}(): pass\n" for i in range(520)}
    stars = "".join(f"from m{i} import *\n" for i in range(520))
    dense = {f"n{i}.py": "".join(f"from n{j} import *\n" for j in range(150)) for i in range(150)}
    edges = linked(
        tmp_path,
        files
        | dense
        | {"a.py": f"{stars}f0()\n", "z.py": "def go(): pass\n"}
        | {"b.py": "from z import *\nfrom n0 import *\ngo()\n"},
    )
    assert calls(edges, "a.py") == {("m0.py::f0", "heuristic")}
    assert calls(edges, "b.py") == {("z.py::go", "heuristic")}


def test_very_deep_namespaces_do_not_slow_linking(tmp_path: Path) -> None:
    names = ".".join(["a"] * 100)
    body = "".join(f"F{i}();" for i in range(20_000))
    source = f"namespace {names} {{ class A {{ void Go() {{ {body} }} }} }}\n"
    start = time.perf_counter()
    edges = linked(tmp_path, {"A.cs": source})
    assert time.perf_counter() - start < 10
    assert ("unresolved:F0", "heuristic") in calls(edges, f"A.cs::{names}.A.Go")


def test_a_method_can_override_one_of_each_base_type(tmp_path: Path) -> None:
    java = """\
interface I { void save(int i); }
class Root { void save(int i) {} void save() {} }
class Base extends Root { void save(int i) {} }
class X extends Base implements I { void save(int i) {} }
"""
    edges = linked(tmp_path, {"A.java": java})
    dispatches = {(src, dst) for src, dst, kind in edges if kind == "dispatch"}
    assert dispatches == {
        ("A.java::I.save", "A.java::X.save"),
        ("A.java::Base.save", "A.java::X.save"),
        ("A.java::Root.save", "A.java::Base.save"),
    }


def test_one_module_that_two_imports_reach_is_exact(tmp_path: Path) -> None:
    source = "try:\n    from m1 import run\nexcept ImportError:\n    from m2 import run\nrun()\n"
    files = {"m1.py": "def run(): pass\n", "m2.py": "from m1 import run\n", "a.py": source}
    assert calls(linked(tmp_path, files), "a.py") == {("m1.py::run", "exact")}


def test_two_programs_with_a_class_of_the_same_name(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "P.java": "class P { void save() {} }\n",
            "Q.java": "class Q { void save() {} }\n",
            "a/X.java": "class X extends P { void go() { this.save(); } }\n",
            "b/X.java": "class X extends Q { void go() { this.save(); } }\n",
        },
    )
    assert calls(edges, "a/X.java::X.go") == {("P.java::P.save", "exact")}
    assert calls(edges, "b/X.java::X.go") == {("Q.java::Q.save", "exact")}


def test_star_imports_that_hide_a_missing_name_are_fast(tmp_path: Path) -> None:
    stars = "".join(f"from m{n} import *\n" for n in range(150))
    files = {
        f"m{n}.py": stars + "".join(f"from m{(n + k) % 150} import x\n" for k in range(1, 17))
        for n in range(150)
    }
    functions = "".join(f"def f{n}():\n    x()\n" for n in range(2_000))
    start = time.perf_counter()
    linked(tmp_path, {**files, "a.py": f"from m0 import *\n{functions}"})
    assert time.perf_counter() - start < 10


def test_a_call_in_an_unnamed_class_keeps_all_candidates(tmp_path: Path) -> None:
    java = """\
class A { void save() {} void save(int i) {}
  Object run() { return new Thread() {{ save(); }}; } }
"""
    edges = linked(tmp_path, {"A.java": java, "B.java": "class B { void save() {} }\n"})
    saves = {("A.java::A.save", "heuristic"), ("A.java::A.save#2", "heuristic")}
    assert saves < calls(edges, "A.java::A.run")


def test_many_overloads_do_not_hide_the_closest_method(tmp_path: Path) -> None:
    visits = " ".join(f"void visit(T{n} x) {{}}" for n in range(20))
    java = f"""\
class Base {{ {visits} }}
class S extends Base {{ void visit(T1 x, int depth) {{}} void go(T1 t) {{ visit(t, 1); }} }}
"""
    edges = linked(tmp_path, {"A.java": java})
    assert calls(edges, "A.java::S.go") == {("A.java::S.visit", "heuristic")}


def test_a_method_can_override_any_overload_with_as_many_parameters(tmp_path: Path) -> None:
    java = """\
class Base { void visit(A a) {} void visit(B b) {} }
class Sub extends Base { void visit(B b) {} }
"""
    one = "partial class P { public override void Save() {} }\n"
    two = "class Top { public virtual void Save() {} }\npartial class P : Top {}\n"
    edges = linked(tmp_path, {"A.java": java, "A.cs": one, "B.cs": two})
    assert {(src, dst) for src, dst, kind in edges if kind == "dispatch"} == {
        ("A.java::Base.visit", "A.java::Sub.visit"),
        ("A.java::Base.visit#2", "A.java::Sub.visit"),
        ("B.cs::Top.Save", "A.cs::P.Save"),
    }


def test_export_star_leaves_out_the_default_export(tmp_path: Path) -> None:
    edges = linked(
        tmp_path,
        {
            "b.ts": "export default function run() {}\n",
            "index.ts": 'export * from "./b";\n',
            "a.ts": 'import run from "./index";\nrun();\n',
        },
    )
    assert calls(edges, "a.ts") == {("index.ts", "heuristic")}


def test_a_long_chain_of_base_classes_is_not_exact(tmp_path: Path) -> None:
    chain = "".join(f"class C{n} extends C{n + 1} {{}}\n" for n in range(1, 64))
    first = "class C0 extends C1 { void save(int i) {} void go() { save(1); } }\n"
    last = "class C64 { void save(String s, int i) {} }\n"
    edges = linked(tmp_path, {"A.java": first + chain + last})
    assert calls(edges, "A.java::C0.go") == {("A.java::C0.save", "heuristic")}


def test_an_outer_class_can_inherit_the_base_of_an_inner_one(tmp_path: Path) -> None:
    java = """\
class P { class Base { void save() {} } }
class Base { void save() {} }
class A extends P { class B extends Base { void go() { save(); } } }
class Q { class B extends Base { void go() { save(); } } }
"""
    edges = linked(tmp_path, {"A.java": java})
    assert bases(edges, "A.java::A.B") == {
        ("A.java::Base", "heuristic"),
        ("A.java::P.Base", "heuristic"),
    }
    assert ("A.java::P.Base.save", "heuristic") in calls(edges, "A.java::A.B.go")
    assert calls(edges, "A.java::Q.B.go") == {("A.java::Base.save", "exact")}


def test_an_unknown_using_in_an_outer_namespace(tmp_path: Path) -> None:
    source = """\
namespace Org { class Tax {} }
namespace Org.Shop { using Vendor; namespace Core { class A { void Go() { new Tax(); } } } }
"""
    edges = linked(tmp_path, {"A.cs": source})
    assert calls(edges, "A.cs::Org.Shop.Core.A.Go") == {("A.cs::Org.Tax", "heuristic")}


def test_overriding_many_overloads_has_a_limit(tmp_path: Path) -> None:
    methods = " ".join(f"void m(T{n} a);" for n in range(17))
    interfaces = "".join(f"interface I{n} {{ {methods} }}\n" for n in range(32))
    names = ", ".join(f"I{n}" for n in range(32))
    edges = linked(
        tmp_path, {"A.java": f"{interfaces}class X implements {names} {{ void m(A a) {{}} }}"}
    )
    assert sum(kind == "dispatch" for _, _, kind in edges) == 32


def test_a_star_import_of_nothing_is_fast(tmp_path: Path) -> None:
    java = "".join(
        f"class C{n} {{ {' '.join(f'void m{k}() {{}}' for k in range(100))} }}\n"
        for n in range(100)
    )
    body = "".join(f"f{n}()\n" for n in range(10_000))
    start = time.perf_counter()
    linked(tmp_path, {"A.java": java, "b.py": "", "a.py": f"from b import *\n{body}"})
    assert time.perf_counter() - start < 10


def test_a_partial_base_class_is_one_class(tmp_path: Path) -> None:
    source = """\
class Top { public virtual void Save() {} }
partial class P : Top { public override void Save() {} }
partial class P { }
class X : P { void Go() { Save(); } }
class Y : P { public override void Save() {} void Go() { Save(); } }
"""
    edges = linked(tmp_path, {"A.cs": source})
    assert calls(edges, "A.cs::X.Go") == {("A.cs::P.Save", "heuristic")}
    assert calls(edges, "A.cs::Y.Go") == {("A.cs::Y.Save", "heuristic")}


def test_an_inherited_base_of_other_inner_classes(tmp_path: Path) -> None:
    java = """\
class P { class Base { void save() {} } class Mid { class Deep {} } }
class Base { void save() {} }
class A extends P {
  void run() { class L extends Base { void go() { save(); } } }
  class C extends Mid { class B extends Deep {} }
}
"""
    edges = linked(tmp_path, {"A.java": java})
    either = {("A.java::P.Base", "heuristic"), ("A.java::Base", "heuristic")}
    assert bases(edges, "A.java::A.run.L") == either
    assert bases(edges, "A.java::A.C") == {("A.java::P.Mid", "exact")}
    assert bases(edges, "A.java::A.C.B") == {("A.java::P.Mid.Deep", "exact")}


def test_too_many_possible_bases_keep_the_first_answer(tmp_path: Path) -> None:
    parts = "partial class Base {}\n" * 16
    source = f"{parts}class P {{ public class Base {{}} }}\nclass A : P {{ class B : Base {{}} }}\n"
    found = bases(linked(tmp_path, {"A.cs": source}), "A.cs::A.B")
    assert ("A.cs::Base", "heuristic") in found


def test_a_static_import_does_not_hide_an_inherited_method(tmp_path: Path) -> None:
    source = """\
import static org.lib.X.save;
class A { Object run() { return new Base() {{ save(); }}; } }
"""
    edges = linked(tmp_path, {"Base.java": "class Base { void save() {} }\n", "A.java": source})
    assert ("Base.java::Base.save", "heuristic") in calls(edges, "A.java::A.run")
    assert ("external:org.lib.X", "heuristic") in calls(edges, "A.java::A.run")


def test_a_long_chain_that_ends_in_two_possible_bases(tmp_path: Path) -> None:
    chain = "".join(f"class C{n} extends C{n + 1} {{}}\n" for n in range(1, 61))
    java = f"""\
class C0 extends C1 {{ void save(int i) {{}} void go() {{ save(1); }} }}
{chain}class C61 extends A.C62 {{}}
class Base {{}}
class A extends P {{ static class C62 extends Base {{}} }}
class P {{ static class Base {{ void save(String s, int i) {{}} }} }}
"""
    edges = linked(tmp_path, {"A.java": java})
    assert ("A.java::C0.save", "heuristic") in calls(edges, "A.java::C0.go")


def test_a_package_under_src_imports_itself(tmp_path: Path) -> None:
    files = {
        "src/shop/__init__.py": "",
        "src/shop/tax.py": "def rate(): pass\n",
        "src/shop/cart.py": "from shop.tax import rate\nrate()\n",
    }
    edges = linked(tmp_path, files)
    assert calls(edges, "src/shop/cart.py") == {("src/shop/tax.py::rate", "exact")}
