from __future__ import annotations

import hashlib
import os
import re
import signal
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from itertools import batched
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from tests.ingest.parsing import CONFIG, imports, parse, references, symbols

from codestrata.config import IngestConfig
from codestrata.contracts import UNNAMED, ParseStatus
from codestrata.db import open_index
from codestrata.ingest import parser
from codestrata.ingest.parser import (
    _GRAMMARS,
    _run_isolated,
    extractor_digest,
    parse_file,
    parse_files,
    worker_count,
)
from codestrata.ingest.traverse import PARSED_LANGUAGES, walk_repository


def test_python_definitions(tmp_path: Path) -> None:
    facts = parse(
        tmp_path,
        "a.py",
        """\
__all__ = ["Shop", "missing"]


@register
class Shop(Base, models.Model, Generic[T], metaclass=Meta):
    @property
    def total(self, tax, /, *items, sale=False, **rest):
        def add(a, b):
            return a + b
        return add(1, 2)

    @staticmethod
    def make(name):
        pass


async def main():
    pass
""",
    )
    found = symbols(facts)
    assert {name: (s.kind, s.line_start, s.line_end, s.params) for name, s in found.items()} == {
        "Shop": ("class", 4, 14, None),
        "Shop.total": ("method", 6, 10, 4),
        "Shop.total.add": ("function", 8, 9, 2),
        "Shop.make": ("method", 12, 14, 1),
        "main": ("function", 17, 18, 0),
    }
    assert [name for name, s in found.items() if s.is_exported] == ["Shop"]
    assert [name for name, s in found.items() if s.is_entrypoint] == ["main"]
    assert references(facts, "inherit") == [
        ("Shop", None, "Base"),
        ("Shop", "models", "Model"),
        ("Shop", None, "Generic"),
    ]
    assert ("Shop", None, "register") in references(facts, "call")
    assert ("Shop.total", None, "property") in references(facts, "call")


def test_python_imports(tmp_path: Path) -> None:
    facts = parse(
        tmp_path,
        "a.py",
        """\
import os, a.b
import c.d as e
from . import f
from ..g.h import i as j, k
from l import *
""",
    )
    assert imports(facts) == [
        ("os", "*", "os"),
        ("a.b", "*", "a.b"),
        ("c.d", "*", "e"),
        (".", "f", "f"),
        ("..g.h", "i", "j"),
        ("..g.h", "k", "k"),
        ("l", "*", "*"),
    ]


def test_python_calls(tmp_path: Path) -> None:
    facts = parse(
        tmp_path,
        "a.py",
        """\
class A(B):
    def run(self):
        help()
        self.x.go()
        super().run()
        make().go()
        table["k"]()
        getattr(self, "k")
        importlib.import_module("m")
        (lambda: 1)()
""",
    )
    assert references(facts, "call") == [
        ("A.run", None, "help"),
        ("A.run", "self.x", "go"),
        ("A.run", "super()", "run"),
        ("A.run", None, "super"),
        ("A.run", UNNAMED, "go"),
        ("A.run", None, "make"),
        ("A.run", None, UNNAMED + "!"),
        ("A.run", None, "getattr!"),
        ("A.run", "importlib", "import_module!"),
    ]


@pytest.mark.parametrize(
    ("body", "cyclomatic", "nesting"),
    [
        ("pass", 1, 0),
        ("if a: pass\n    elif b: pass\n    else: pass", 3, 1),
        ("for a in b:\n        while c and d or e: pass", 5, 2),
        ("try: pass\n    except A: pass\n    except B: pass", 3, 1),
        ("return [x for x in y if x] if z else 1", 4, 0),
        ("match a:\n        case 1: pass\n        case _: pass", 2, 1),
        ("if a: pass\n    if b: pass", 3, 1),
    ],
)
def test_python_complexity(tmp_path: Path, body: str, cyclomatic: int, nesting: int) -> None:
    (symbol,) = parse(tmp_path, "a.py", f"def f():\n    {body}\n").symbols
    assert (symbol.cyclomatic, symbol.nesting_depth) == (cyclomatic, nesting)


@pytest.mark.parametrize(
    ("body", "cyclomatic", "nesting"),
    [
        ("", 1, 0),
        ("if (a) {} else if (b) { for (;;) {} } else {}", 4, 2),
        ("switch (a) { case 1: case 2: break; default: }", 3, 1),
        ("return a && b || c ?? d", 4, 0),
        ("try { do {} while (a) } catch {}", 3, 2),
        ("return b.map(x => x ? 1 : 2)", 2, 0),
    ],
)
@pytest.mark.parametrize("name", ["a.js", "a.ts", "a.tsx"])
def test_javascript_complexity(
    tmp_path: Path, name: str, body: str, cyclomatic: int, nesting: int
) -> None:
    (symbol,) = parse(tmp_path, name, f"function f() {{ {body} }}\n").symbols
    assert (symbol.cyclomatic, symbol.nesting_depth) == (cyclomatic, nesting)


@pytest.mark.parametrize("name", ["a.js", "a.ts", "a.tsx"])
def test_ecmascript_definitions(tmp_path: Path, name: str) -> None:
    facts = parse(
        tmp_path,
        name,
        """\
export function run(a, { b }, ...c) {}
const quiet = x => x;
export const LIMIT = 3, loud = () => 1;
class Shop extends lib.Base {
  static open = () => this.#lock();
  #lock() {}
  get size() { return 1 }
  set size(value) {}
}
const api = { get: function () {}, put() {} };
function late() {}
export { late, quiet as hush };
""",
    )
    found = symbols(facts)
    assert {name: (s.kind, s.params, s.is_exported) for name, s in found.items()} == {
        "run": ("function", 3, True),
        "quiet": ("function", 1, True),
        "LIMIT": ("export", None, True),
        "loud": ("function", 0, True),
        "Shop": ("class", None, False),
        "Shop.open": ("method", 0, False),
        "Shop.#lock": ("method", 0, False),
        "Shop.size": ("method", 0, False),
        "Shop.size#2": ("method", 1, False),
        "get": ("method", 0, False),
        "put": ("method", 0, False),
        "late": ("function", 0, True),
        "hush": ("export", None, True),
    }
    assert references(facts, "import") == [("hush", None, "quiet")]
    assert references(facts, "inherit") == [("Shop", "lib", "Base")]
    assert references(facts, "call") == [("Shop.open", "this", "#lock")]


def test_ecmascript_imports_and_reexports(tmp_path: Path) -> None:
    facts = parse(
        tmp_path,
        "a.js",
        """\
import "side";
import Main, { a, b as c } from "./m";
import * as all from "n";
export { d, e as f } from "./r";
export * from "./s";
export * as t from "./t";
const u = require("u");
const { v, w: x } = require("v");
const y = require("y").z;
import("lazy");
require(name);
""",
    )
    assert {item for item in imports(facts)} == {
        ("side", "*", None),
        ("./m", "default", "Main"),
        ("./m", "a", "a"),
        ("./m", "b", "c"),
        ("n", "*", "all"),
        ("./r", "d", None),
        ("./r", "e", None),
        ("./s", "*", "*"),
        ("./t", "*", None),
        ("u", "*", "u"),
        ("u", "*", None),
        ("v", "v", "v"),
        ("v", "w", "x"),
        ("v", "*", None),
        ("y", "z", "y"),
        ("y", "*", None),
        ("lazy", "*", None),
        (UNNAMED, "*", None),
    }
    assert [r.line for r in facts.references if r.is_dynamic] == [11]
    assert {name for name, s in symbols(facts).items() if s.kind == "export"} == {"d", "f", "t"}


@pytest.mark.parametrize(
    ("source", "expected", "target"),
    [
        ("export default function run() {}", {"default": "export", "run": "function"}, "run"),
        ("export default run;", {"default": "export"}, "run"),
        ("export default () => 1;", {"default": "function"}, None),
        ("export default class {}", {"default": "class"}, None),
        ("module.exports = run;", {"exports": "export"}, "run"),
        ("module.exports = { run };", {"exports": "export"}, "run"),
        ("module.exports = function () {};", {"exports": "function"}, None),
        ("exports.run = run; function run() {}", {"run": "function"}, None),
        ("exports.run = () => 1;", {"run": "method"}, None),
        ("module.exports.LIMIT = 1;", {"LIMIT": "export"}, None),
    ],
)
def test_whole_module_exports(
    tmp_path: Path, source: str, expected: dict[str, str], target: str | None
) -> None:
    facts = parse(tmp_path, "a.js", source)
    found = symbols(facts)
    assert {name: s.kind for name, s in found.items()} == expected
    assert all(s.is_exported for s in found.values())
    links = [] if target is None else [(next(iter(expected)), None, target)]
    assert references(facts, "import") == links


@pytest.mark.parametrize(
    "other", ["const api = { run() {} };", "go(() => { function run() {} });", "a.run = () => 1;"]
)
def test_an_export_is_not_mixed_up_with_an_inner_name(tmp_path: Path, other: str) -> None:
    source = f"import {{ run }} from './b'; {other} export {{ run }};"
    facts = parse(tmp_path, "a.js", source)
    assert sorted((s.kind == "export", s.is_exported) for s in facts.symbols) == [
        (False, False),
        (True, True),
    ]
    assert [r.name for r in facts.references if r.src_id != "a.js" and r.kind == "import"] == [
        "run"
    ]


def test_a_reexport_is_not_mixed_up_with_a_local_name(tmp_path: Path) -> None:
    facts = parse(tmp_path, "a.js", "export { run } from './b'; function run() {}")
    assert [(s.id, s.kind, s.is_exported) for s in facts.symbols] == [
        ("a.js::run", "export", True),
        ("a.js::run#2", "function", False),
    ]
    assert references(facts, "import") == [("run", "./b", "run")]


def test_ecmascript_calls(tmp_path: Path) -> None:
    facts = parse(
        tmp_path,
        "a.jsx",
        """\
go(); a?.b.go(); new Shop(); new lib.Shop();
make().go(); table[key](); eval("x"); new Function("x"); (function () {})();
const view = <Page.Body><Card /><div /></Page.Body>;
""",
    )
    assert references(facts, "call") == [
        ("", None, "go"),
        ("", "a.b", "go"),
        ("", None, "Shop"),
        ("", "lib", "Shop"),
        ("", UNNAMED, "go"),
        ("", None, "make"),
        ("", None, UNNAMED + "!"),
        ("", None, "eval!"),
        ("", None, "Function!"),
        ("", "Page", "Body"),
        ("", None, "Card"),
    ]


@pytest.mark.parametrize(
    ("name", "source", "expected"),
    [
        ("a.js", "(0, lib.run)()", ("lib", "run")),
        ("a.js", "(run)()", (None, "run")),
        ("a.ts", "run!()", (None, "run")),
        ("a.ts", "(lib as any).run()", (UNNAMED, "run")),
        ("a.js", "(a || b)()", (None, UNNAMED + "!")),
        ("a.js", "make()()", (None, UNNAMED + "!")),
        ("a.js", "new (pick())()", (None, UNNAMED + "!")),
        ("a.py", "(table[k])()", (None, UNNAMED + "!")),
        ("a.py", "(a or b)()", (None, UNNAMED + "!")),
        ("a.py", "(run)()", (None, "run")),
        ("a.js", "(0, eval)(code)", (None, "eval!")),
        ("a.py", "(getattr)(o, k)", (None, "getattr!")),
        ("a.js", "pattern.exec(text)", ("pattern", "exec")),
    ],
)
def test_unusual_callees_are_never_dropped(
    tmp_path: Path, name: str, source: str, expected: tuple[str | None, str]
) -> None:
    found = [item[1:] for item in references(parse(tmp_path, name, source), "call")]
    assert expected in found


@pytest.mark.parametrize(
    ("source", "module"),
    [
        ('import(/* webpackChunkName: "x" */ "./x")', "./x"),
        ("require(`./x`)", "./x"),
        ('import x from "./my file.js"', "./my file.js"),
        ("require((name))", UNNAMED),
        ("require(await find())", UNNAMED),
        ("import(`./${name}`)", UNNAMED),
        (r'require("./a\x2fb")', UNNAMED),
        (r'import x from "./a\x2fb"', UNNAMED),
    ],
)
def test_modules_are_exact_or_dynamic(tmp_path: Path, source: str, module: str) -> None:
    facts = parse(tmp_path, "a.js", source)
    (found,) = (r for r in facts.references if r.kind == "import")
    assert (found.qualifier, found.is_dynamic) == (module, module == UNNAMED)


def test_strings_are_masked_and_have_no_control_characters(tmp_path: Path) -> None:
    token = "ghp_" + "a1" * 12
    facts = parse(
        tmp_path,
        "a.js",
        f'''import x from "https://me:{token}@host/x.js";
require("{token}");
const a = {{ "{token}": () => 1, "key {token}": () => 1, "Bearer {token[4:]}": () => 1 }};
''',
    )
    with open_index(tmp_path, fresh=True) as index:
        index.update_files([facts], removed=(), extractor_digest="v1")
        stored = "\n".join(index.connection.iterdump())
    assert "ghp_****" in stored and "https://me:****@host/x.js" in stored
    assert token[4:] not in stored
    escape = parse(tmp_path, "b.js", 'const a = { "\x1b[31m": () => 1, ok() {} };')
    assert escape.file.parse_status is ParseStatus.PARTIAL
    assert list(symbols(escape)) == ["ok"]


def test_typescript_types(tmp_path: Path) -> None:
    facts = parse(
        tmp_path,
        "a.ts",
        """\
import type { T } from "./t";
import legacy = require("legacy");
export interface Store extends Base, lib.Other<T> { get(key: string): T }
export type Key = string;
enum Color { Red }
@Injectable()
export abstract class Impl<T> extends Parent<T> implements Store, lib.Closer {
  private log = () => 1;
  abstract open(): void;
  constructor(private a: T, b?: number) { super(); this.a!.go<T>() }
}
function pick(a: string): void;
function pick(a: any) {}
""",
    )
    found = symbols(facts)
    assert {name: (s.kind, s.params, s.cyclomatic) for name, s in found.items()} == {
        "Store": ("interface", None, None),
        "Store.get": ("method", 1, None),
        "Key": ("interface", None, None),
        "Color": ("class", None, None),
        "Impl": ("class", None, None),
        "Impl.log": ("method", 0, 1),
        "Impl.open": ("method", 0, None),
        "Impl.constructor": ("method", 2, 1),
        "pick": ("function", 1, None),
        "pick#2": ("function", 1, 1),
    }
    assert {name for name, s in found.items() if s.is_exported} == {"Store", "Key", "Impl"}
    assert imports(facts) == [("./t", "T", "T"), ("legacy", "*", "legacy")]
    assert references(facts, "inherit") == [
        ("Store", None, "Base"),
        ("Store", "lib", "Other"),
        ("Impl", None, "Parent"),
        ("Impl", None, "Store"),
        ("Impl", "lib", "Closer"),
    ]
    assert references(facts, "call") == [
        ("", None, "Injectable"),
        ("Impl.constructor", None, "super"),
        ("Impl.constructor", "this.a", "go"),
    ]


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("a.py", '# go()\n"""go()"""\ntext = "go()"\n'),
        ("a.js", '// go()\n/* go() */\nconst text = "go()";\n'),
        ("a.ts", "// go()\n/* class A {} */\nconst text = `go()`;\n"),
        ("A.java", "// go()\n/* class A {} */\n"),
        ("a.cs", '// go();\n/* class A {} */\nvar text = "go()";\n'),
        ("a.php", '<b>go()</b><?php // go()\n# go()\n$text = "go()";\n'),
    ],
)
def test_comments_and_strings_have_no_facts(tmp_path: Path, name: str, source: str) -> None:
    facts = parse(tmp_path, name, source)
    assert (facts.symbols, facts.references) == ((), ())
    assert facts.file.parse_status is ParseStatus.OK


def test_code_lines_leave_out_blanks_and_comments(tmp_path: Path) -> None:
    python = parse(tmp_path, "a.py", "# one\n\nx = 1  # two\n   # three\n")
    assert (python.file.loc, python.file.nloc) == (4, 1)
    script = parse(tmp_path, "a.js", "/* a\n b */ x()\n/* c\n\n*/\n// d\ny()\n")
    assert (script.file.loc, script.file.nloc) == (7, 2)


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("a.py", "def good():\n    go()\n\n\ndef bad(:\n    lost()\n"),
        ("a.ts", "function good() { go() }\nfunction bad( { @@@ lost() \n"),
        ("a.php", "<?php function good() { go(); }\nfunction bad( { @@@ lost(; \n"),
    ],
)
def test_broken_syntax_keeps_only_facts_outside_it(tmp_path: Path, name: str, source: str) -> None:
    facts = parse(tmp_path, name, source)
    assert facts.file.parse_status is ParseStatus.PARTIAL
    metrics = {name: s.cyclomatic for name, s in symbols(facts).items()}
    assert metrics.pop("good") == 1
    # Tree-sitter may recover the name of the broken function, but not its complexity.
    assert set(metrics.values()) <= {None}
    assert ("good", None, "go") in references(facts, "call")


def test_nothing_is_taken_from_an_error_region(tmp_path: Path) -> None:
    source = "def ok():\n    go()\n\ndef bad(:\n    x = (\n\ndef after():\n    lost()\n"
    facts = parse(tmp_path, "a.py", source)
    assert facts.file.parse_status is ParseStatus.PARTIAL
    assert list(symbols(facts)) == ["ok"]
    assert references(facts, "call") == [("ok", None, "go")]


def test_a_function_with_an_error_has_no_complexity(tmp_path: Path) -> None:
    facts = parse(tmp_path, "a.js", "function f() { if (a) { x = = 1 } }\nfunction g() {}\n")
    found = symbols(facts)
    assert facts.file.parse_status is ParseStatus.PARTIAL
    assert (found["f"].cyclomatic, found["f"].nesting_depth) == (None, None)
    assert found["g"].cyclomatic == 1


@pytest.mark.parametrize("content", [b"x = 1\0", b"\xff\xfex\0=\0"])
def test_binary_content_is_unknown(tmp_path: Path, content: bytes) -> None:
    facts = parse(tmp_path, "a.py", content)
    assert (facts.file.parse_status, facts.file.nloc) == (ParseStatus.UNKNOWN, None)
    assert facts.file.sha256


def test_invalid_utf8_and_empty_files_parse(tmp_path: Path) -> None:
    latin = parse(tmp_path, "a.py", b"def f():\n    return '\xe9'\n")
    assert list(symbols(latin)) == ["f"]
    empty = parse(tmp_path, "b.py", b"")
    assert (empty.file.parse_status, empty.file.nloc) == (ParseStatus.OK, 0)


def test_timeout_and_vanished_files_are_unknown(tmp_path: Path) -> None:
    late = parse(tmp_path, "a.py", "x = 1\n" * 50_000, timeout=0.001)
    assert late.file.parse_status is ParseStatus.UNKNOWN
    language, query = parser._grammar("python")
    source = b"f()\n" * 10_000
    tree = parser._parse(language, source, time.monotonic() + 60)
    with pytest.raises(TimeoutError):
        parser.matches(query, tree, time.monotonic() - 1)
    extraction = parser._Extraction(late.file, source, time.monotonic() - 1)
    with pytest.raises(TimeoutError):
        extraction.run(parser.matches(query, tree, time.monotonic() + 60))
    (record,) = walk_repository(tmp_path, CONFIG).files
    (tmp_path / "a.py").unlink()
    gone = parse_file(str(tmp_path), record, max_bytes=100, timeout=10)
    assert (gone.file.sha256, gone.file.parse_status) == ("", ParseStatus.UNKNOWN)


def test_a_failure_in_our_code_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(*_: object) -> None:
        raise RecursionError

    monkeypatch.setattr(parser, "_extract", fail)
    facts = parse(tmp_path, "a.py", "x = 1\n")
    assert facts.file.parse_status is ParseStatus.UNKNOWN
    assert "a.py: cannot be parsed" in caplog.text


_LONG_NAMES = "".join(f"function {c * 398}() {{ " for c in "abc") + f"class {'d' * 390} {{ "


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("scopes.js", "function f(){" * 20_000),
        ("closed.js", "function f(){" * 20_000 + "}" * 20_000),
        ("objects.js", "x = " + "{a(){return " * 10_000 + "1" + "}}" * 10_000),
        ("chain.js", "a" + ".b()" * 100_000),
        ("chain.py", "a" + ".b()" * 100_000),
        ("dots.py", "a" + ".b" * 200_000 + "()"),
        ("name.py", f"def {'f' * 500_000}(): pass"),
        ("parens.py", "(" * 200_000),
        ("operators.js", "x = a" + " && a" * 100_000),
        ("elses.js", "if(a){}" + "else if(a){}" * 40_000),
        ("exports.js", "exports.a = " * 20_000 + "1"),
        ("clause.js", "import { " + "a as b, " * 40_000 + "} from 'm'"),
        ("calls.js", "a()\n" * 250_000),
        ("text.js", _LONG_NAMES + "a(){} " * 50_000 + "}}}}"),
        ("module.js", "import {" + "a," * 50_000 + "} from '" + "m" * 399 + "'"),
        ("literal.ts", "x = [" + "{a:1}," * 80_000 + "]"),
    ],
)
def test_hostile_files_stay_small_and_fast(tmp_path: Path, name: str, source: str) -> None:
    started = time.process_time()
    facts = parse(tmp_path, name, source, timeout=1)
    assert time.process_time() - started < 5
    assert len(facts.symbols) + len(facts.references) <= parser._MAX_FACTS
    assert len(facts.model_dump_json()) < 12_000_000


@pytest.mark.parametrize(
    ("name", "source", "status"),
    [
        ("closed.js", "function f(){" * 2_000 + "}" * 2_000, ParseStatus.PARTIAL),
        ("many.js", "a()\n" * 60_000, ParseStatus.PARTIAL),
        ("text.js", _LONG_NAMES + "a(){} " * 20_000 + "}}}}", ParseStatus.PARTIAL),
        ("chain.js", "a" + ".b()" * 900, ParseStatus.OK),
        ("exports.js", "exports.a = " * 900 + "1", ParseStatus.OK),
        ("clause.js", "import { " + "a as b, " * 10_000 + "} from 'm'", ParseStatus.OK),
        ("elses.js", "if(a){}" + "else if(a){}" * 5_000, ParseStatus.OK),
    ],
)
def test_extreme_files_have_an_honest_status(
    tmp_path: Path, name: str, source: str, status: ParseStatus
) -> None:
    facts = parse(tmp_path, name, source, timeout=30)
    assert facts.file.parse_status is status
    assert len(facts.model_dump_json()) < 12_000_000


def test_a_function_cut_off_by_the_limit_has_no_complexity(tmp_path: Path) -> None:
    source = "function g() {}\nfunction f() {\n" + "a()\n" * 60_000 + "if (a) {} }\n"
    facts = parse(tmp_path, "a.js", source, timeout=30)
    assert {s.name: s.cyclomatic for s in facts.symbols} == {"g": 1, "f": None}


def test_a_definition_beyond_the_limits_does_not_count_for_its_parent(tmp_path: Path) -> None:
    source = f"function f() {{ const {'x' * 401} = () => {{ if (a) go() }}; stay() }}"
    facts = parse(tmp_path, "a.js", source)
    assert facts.file.parse_status is ParseStatus.PARTIAL
    assert facts.symbols[0].cyclomatic == 1
    assert references(facts, "call") == [("f", None, "stay")]


def test_too_many_open_matches_are_not_a_wrong_count(tmp_path: Path) -> None:
    facts = parse(tmp_path, "a.js", "function f() { return a" + " && a" * 5000 + " }")
    assert facts.file.parse_status is ParseStatus.UNKNOWN
    assert facts.symbols == ()
    normal = parse(tmp_path, "b.js", "function f() { return a" + " && a" * 200 + " }")
    assert normal.symbols[0].cyclomatic == 201


def test_chained_exports_are_complete(tmp_path: Path) -> None:
    source = "".join(f"exports.e{n} = " for n in range(100)) + "undefined;"
    facts = parse(tmp_path, "a.js", source)
    assert facts.file.parse_status is ParseStatus.OK
    assert len(facts.symbols) == 100


def test_facts_beyond_the_limits_make_a_file_partial(tmp_path: Path) -> None:
    deep = parse(tmp_path, "a.js", "function f(){" * 60 + "}" * 60)
    assert deep.file.parse_status is ParseStatus.PARTIAL
    assert len(deep.symbols) == 40
    long = parse(tmp_path, "a.py", f"def {'f' * 401}(): pass\ndef g(): pass\n")
    assert long.file.parse_status is ParseStatus.PARTIAL
    assert list(symbols(long)) == ["g"]


# Processes


@pytest.mark.parametrize(
    ("cpus", "limit", "expected"), [(2, 4, 2), (64, 4, 4), (None, 4, 1), (64, 99, 4), (8, 1, 1)]
)
def test_worker_cap(
    monkeypatch: pytest.MonkeyPatch, cpus: int | None, limit: int, expected: int
) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: cpus)
    assert worker_count(limit) == expected


def write_repository(root: Path) -> None:
    for number in range(40):
        (root / f"m{number:02}.py").write_text(f"def f{number}():\n    return g()\n")
    (root / "bad.py").write_text("def (")
    (root / "app.ts").write_text("export const go = () => run();\n")


def test_one_and_four_workers_give_the_same_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_repository(tmp_path)
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    digests = set()
    for workers in (1, 4):
        config = IngestConfig(max_workers=workers)
        files = [f for f in walk_repository(tmp_path, config).files if f.language]
        facts = list(parse_files(tmp_path, files, config))
        assert [f.file.path for f in facts] == [f.path for f in files]
        with open_index(tmp_path, fresh=True) as index:
            index.update_files(facts, removed=(), extractor_digest="v1")
            digests.add(index.content_digest())
    assert len(digests) == 1


def _double(number: int) -> int:
    return number * 2


def _crash_on_seven(number: int) -> int:
    if number in {7, 40}:
        os.kill(os.getpid(), signal.SIGKILL)
    return number * 2


def _always_crash(_: int) -> int:
    os._exit(1)


def _hang_on_three(number: int) -> int:
    if number == 3:
        # Holds the interpreter lock, as a stuck native call would.
        re.match(r"(a|aa)+$", "a" * 60 + "b")
    return number * 2


class _Unsendable:
    def __reduce__(self) -> str:
        raise MemoryError


def _unsendable_five(number: int) -> int:
    return _Unsendable() if number == 5 else number * 2  # type: ignore[return-value]


def _run(function: Callable[[int], int], count: int, seconds: float = 60) -> list[int]:
    chunks = batched(range(count), 16)
    return list(_run_isolated(function, chunks, lambda _: -1, workers=2, seconds=seconds))


@pytest.mark.skipif(os.name == "nt", reason="needs SIGKILL")
def test_a_crash_only_affects_its_own_file() -> None:
    expected = [-1 if n in {7, 40} else n * 2 for n in range(100)]
    assert _run(_crash_on_seven, 100) == expected


def test_runs_without_crashes_and_without_files() -> None:
    assert _run(_double, 100) == [n * 2 for n in range(100)]
    assert _run(_double, 0) == []


def test_every_file_crashing_still_ends() -> None:
    assert _run(_always_crash, 3) == [-1, -1, -1]


def test_a_stuck_process_is_ended() -> None:
    assert _run(_hang_on_three, 6, seconds=2) == [0, 2, 4, -1, 8, 10]


def test_a_result_that_cannot_be_sent_only_affects_its_own_file() -> None:
    assert _run(_unsendable_five, 40) == [-1 if n == 5 else n * 2 for n in range(40)]


def test_chunks_are_bounded_by_count_and_bytes(tmp_path: Path) -> None:
    for number in range(20):
        (tmp_path / f"a{number:02}.py").write_text("x\n")
    for name in ("b.py", "c.py"):
        (tmp_path / name).write_bytes(b"x\n" * 300_000)
    files = walk_repository(tmp_path, CONFIG).files
    assert [len(chunk) for chunk in parser._chunks(tmp_path, files)] == [16, 5, 1]


def test_processes_that_cannot_start_are_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parser, "int", _crash_on_start, raising=False)
    with pytest.raises(RuntimeError, match="__main__"):
        _run(_always_crash, 1)


def _crash_on_start() -> int:
    os._exit(1)


# Cache key


def test_digest_depends_on_queries_grammars_and_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = extractor_digest(CONFIG)
    assert extractor_digest(IngestConfig(max_workers=1, exclude=("x",))) == base
    # A longer timeout must not cost a new parse of the files that already succeeded.
    assert extractor_digest(IngestConfig(parse_timeout_seconds=99)) == base
    assert extractor_digest(IngestConfig(max_file_bytes=5)) != base
    with monkeypatch.context() as patch:
        patch.setattr(parser, "version", lambda _: "9.9")
        assert extractor_digest(CONFIG) != base
    for query in parser._QUERIES.glob("*.scm"):
        (tmp_path / query.name).write_bytes(query.read_bytes())
    monkeypatch.setattr(parser, "_QUERIES", tmp_path)
    assert extractor_digest(CONFIG) == base
    (tmp_path / "python.scm").write_text("(comment) @comment")
    assert extractor_digest(CONFIG) != base


@pytest.mark.parametrize("module", [parser.contracts, parser.traverse])
def test_digest_depends_on_the_code_that_shapes_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: ModuleType
) -> None:
    base = extractor_digest(CONFIG)
    changed = tmp_path / "module.py"
    changed.write_text(Path(str(module.__file__)).read_text(encoding="utf-8") + "# changed\n")
    monkeypatch.setattr(module, "__file__", str(changed))
    assert extractor_digest(CONFIG) != base


def test_every_parsed_language_has_a_grammar() -> None:
    assert set(_GRAMMARS) - {"tsx"} == PARSED_LANGUAGES


def test_hash_belongs_to_the_parsed_content(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    (record,) = walk_repository(tmp_path, CONFIG).files
    (tmp_path / "a.py").write_text("def f(): pass\n")
    facts = parse_file(str(tmp_path), record, max_bytes=100, timeout=10)
    assert facts.file.sha256 == hashlib.sha256(b"def f(): pass\n").hexdigest()
    assert list(symbols(facts)) == ["f"]


def test_a_repository_cannot_shadow_modules_of_the_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proof = tmp_path / "executed"
    root = tmp_path / "repo"
    root.mkdir()
    for name in ("multiprocessing.py", "faulthandler.py", "tree_sitter.py"):
        (root / name).write_text(f"open({str(proof)!r}, 'w').close()\n")
    # As in `cd repo && codestrata assess .`
    monkeypatch.chdir(root)
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    records = walk_repository(root, CONFIG).files
    facts = list(parse_files(root, records, CONFIG))
    assert [item.file.parse_status for item in facts] == [ParseStatus.OK] * 3
    assert not proof.exists()
    assert "PYTHONSAFEPATH" not in os.environ


def test_the_safe_path_setting_of_the_user_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONSAFEPATH", "yes")
    with parser._safe_imports():
        assert os.environ["PYTHONSAFEPATH"] == "1"
    assert os.environ["PYTHONSAFEPATH"] == "yes"


def test_threads_do_not_take_the_setting_from_each_other(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)

    def start(_: int) -> str | None:
        with parser._safe_imports():
            time.sleep(0.001)
            return os.environ.get("PYTHONSAFEPATH")

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert set(pool.map(start, range(40))) == {"1"}
    assert "PYTHONSAFEPATH" not in os.environ


def test_no_worker_starts_when_python_ignores_the_safe_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flags = SimpleNamespace(ignore_environment=1, safe_path=False)
    monkeypatch.setattr(parser.sys, "flags", flags)
    with pytest.raises(RuntimeError, match="PYTHONSAFEPATH"):
        parser._new_pool(1)


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("a.py", "(client  # {}\n.session\n.get())\n"),
        ("a.php", "<?php $a # {}\n->b->c();"),
        ("a.php", "<?php $a // {}\n->b->c();"),
        ("a.js", "a // {}\n.b.c();"),
        ("a.cs", "class A { void M() { a // {}\n.b.c(); } }"),
    ],
)
def test_a_comment_inside_a_receiver_is_not_stored(tmp_path: Path, name: str, source: str) -> None:
    facts = parse(tmp_path, name, source.replace("{}", "ghp_" + "a" * 30))
    (call,) = references(facts, "call")
    assert call[1] == "?"
    assert "ghp_" not in facts.model_dump_json()


def test_private_names_keep_their_receiver(tmp_path: Path) -> None:
    facts = parse(tmp_path, "a.js", "class A { run() { this.#cart.save(); } }")
    assert references(facts, "call") == [("A.run", "this.#cart", "save")]


def test_class_expressions_hold_their_methods(tmp_path: Path) -> None:
    source = """
    module.exports = class Shop extends Base { run() {} };
    const kinds = { Kind: class { go() {} } };
    const mix = (B) => class extends B { act() {} };
    """
    facts = parse(tmp_path, "a.js", source)
    found = symbols(facts)
    assert {"exports", "exports.run", "Kind", "Kind.go", "mix.<anonymous>.act"} <= set(found)
    assert (found["exports"].kind, found["exports"].is_exported) == ("class", True)
    # `mix` does not inherit from B; the class inside it does.
    assert references(facts, "inherit") == [("exports", None, "Base"), ("", None, "B")]


def test_destructured_exports(tmp_path: Path) -> None:
    source = "export const { a, b: c, d = 1, e: f = 2, ...g } = x, [h, i = 3, ...j] = y;"
    found = symbols(parse(tmp_path, "a.ts", source))
    assert set(found) == set("acdfghij")
    assert all(symbol.is_exported for symbol in found.values())


def test_typescript_namespaces_qualify_names(tmp_path: Path) -> None:
    source = """
    namespace A.B { export function run() {} }
    export namespace N { class C {} }
    declare module "lib/x" { function z(): void }
    """
    facts = parse(tmp_path, "a.ts", source)
    assert set(symbols(facts)) == {"A.B.run", "N", "N.C", "lib/x.z"}
    assert imports(facts) == []


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("a.py", "class A(make()): pass"),
        ("a.js", "class A extends mixin(B) {}"),
        ("a.ts", "class A extends mixin(B) {}"),
    ],
)
def test_a_computed_base_class_is_dynamic(tmp_path: Path, name: str, source: str) -> None:
    assert references(parse(tmp_path, name, source), "inherit") == [("A", None, "?!")]


def test_ordinary_bases_are_not_also_dynamic(tmp_path: Path) -> None:
    source = "class A(B, m.C, Generic[T], metaclass=M):  # note\n    pass"
    facts = parse(tmp_path, "a.py", source)
    assert references(facts, "inherit") == [
        ("A", None, "B"),
        ("A", "m", "C"),
        ("A", None, "Generic"),
    ]


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("a.js", "function f(run) { run(); } run();"),
        ("a.ts", "const f = ({ run }: { stop: X }, stop = 1) => { run(); }; run();"),
        ("a.js", "items.map(run => run()); run();"),
        ("a.js", "function f(...run) { items.map(() => run()); } run();"),
        ("a.py", "def f(a, *run, b: run = 1):\n    run()\nrun()"),
        ("a.py", "f = lambda run: run()\nrun()"),
        ("a.cs", "class A { void F(Action run) { run(); } void G() { run(); } }"),
        ("a.cs", "class A { void F() { G(run => run()); run(); } }"),
    ],
)
def test_calling_a_parameter_is_dynamic(tmp_path: Path, name: str, source: str) -> None:
    calls = references(parse(tmp_path, name, source), "call")
    assert [call[2] for call in calls if call[2] in {"run", "run!"}] == ["run!", "run"]


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("a.js", "function f(a = run, { b: c = run }) { run(); }"),
        ("a.ts", "function f(a: run) { run(); }"),
        ("a.py", "def f(a: run = run, b=run): run()"),
        ("a.cs", "class A { void F(run a) { new run(); } }"),
    ],
)
def test_types_and_defaults_of_parameters_hide_nothing(
    tmp_path: Path, name: str, source: str
) -> None:
    assert [call[2] for call in references(parse(tmp_path, name, source), "call")] == ["run"]


def test_warnings_are_masked_and_are_no_commands(caplog: pytest.LogCaptureFixture) -> None:
    key = "AKIA" + "Q3EGR7XZ2LMN4PQW"
    parser._warn(f"##[error]{key}.py: slow\x1b[2J")
    assert "AKIA" in caplog.text
    assert not any(text in caplog.text for text in (key, "##[", "\x1b"))
