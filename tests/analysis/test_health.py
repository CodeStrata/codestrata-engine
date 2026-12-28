from __future__ import annotations

import time
from pathlib import Path

import pytest
from tests.analysis.repository import history, indexed

from codestrata.analysis.health import (
    RULES,
    Band,
    FileHealth,
    Smell,
    _Around,
    assess_health,
    band,
)
from codestrata.contracts import Finding
from codestrata.db import Index

CALM = "def add(a, b):\n    return a + b\n"


def branches(count: int) -> str:
    return "".join(f"    if a == c{n}:\n        b += d{n}\n" for n in range(count))


def nested(levels: int) -> str:
    lines = [f"{'    ' * (n + 1)}if a > {n}:\n" for n in range(levels)]
    return "".join(lines) + "    " * (levels + 1) + "b += 1\n"


BRAIN = f"def brain(a, b):\n{nested(3)}{branches(31)}    return b\n"


def assess(root: Path, files: dict[str, str]) -> tuple[dict[str, FileHealth], list[Finding]]:
    with indexed(root, files) as index:
        return assess_health(index), index.findings()


def smells(health: FileHealth) -> dict[str, float]:
    return {smell.value: points for smell, points in health.reasons}


def test_calm_code_has_the_best_score(tmp_path: Path) -> None:
    health, findings = assess(tmp_path, {"a.py": CALM})
    assert health["a.py"] == FileHealth("a.py", 10.0, ())
    assert (health["a.py"].band, findings) == (Band.GREEN, [])


@pytest.mark.parametrize(
    ("score", "expected"),
    [(1.0, "red"), (5.9, "red"), (6.0, "yellow"), (9.4, "yellow"), (9.5, "green"), (10, "green")],
)
def test_bands(score: float, expected: str) -> None:
    assert band(score) == expected


def test_a_brain_method(tmp_path: Path) -> None:
    health, findings = assess(tmp_path, {"a.py": BRAIN})
    assert smells(health["a.py"]) == {"brain-method": 1.2, "untested-complexity": 0.3}
    assert health["a.py"].score == 8.5
    finding = next(f for f in findings if f.rule_id == f"{RULES}{Smell.BRAIN_METHOD}")
    assert finding.message == "brain has 68 lines, 35 paths and 3 levels of nesting."
    assert (finding.symbol_id, finding.line_start, finding.line_end) == ("a.py::brain", 1, 68)


@pytest.mark.parametrize(
    "code",
    [
        f"def f(a, b):\n{nested(2)}{branches(31)}    return b\n",  # not deep
        f"def f(a, b):\n{nested(3)}{branches(8)}    return b\n",  # short
        f"def f(a, b):\n{nested(3)}{'    b += a\n' * 70}    return b\n",  # few paths
    ],
)
def test_each_part_of_a_brain_method_is_needed(tmp_path: Path, code: str) -> None:
    assert "brain-method" not in smells(assess(tmp_path, {"a.py": code})[0]["a.py"])


def test_a_bumpy_road(tmp_path: Path) -> None:
    two = f"def two(a, b):\n{nested(2)}{nested(3)}    return b\n"
    # One block, with two deep places inside it.
    one = f"def one(a, b):\n    if a:\n{nested(1).replace('    ', '        ', 1)}"
    health, findings = assess(tmp_path, {"two.py": two, "one.py": one + "    return b\n"})
    assert smells(health["two.py"]) == {"bumpy-road": 0.3}
    assert smells(health["one.py"]) == {}
    assert [f.message for f in findings] == ["two has 2 separate blocks of nested logic."]


def test_a_complex_conditional(tmp_path: Path) -> None:
    files = {
        "a.py": "def f(a, b, c, d):\n    return 1 if (a and b) or (c and d) else 2\n",
        # Two conditions with two operators each.
        "b.py": "def f(a, b, c):\n    if a and b and c:\n        return a or b or c\n",
        "c.js": "function f(a, b, c, d) { return a ?? b ?? c ?? d; }\n",
        "d.js": "function f(a, b, c, d) { return a && !(b || c && d); }\n",
        # Conditions inside another one, but not a part of it.
        "e.jsx": "function V({s, a, b, c}) {\n"
        "  return s && <p>{a && <A/>}{b && <B/>}{c && <C/>}</p>;\n}\n",
        "g.py": "def f(a, b, c, d):\n    return a and (\n        b or c or d  # why\n    )\n",
        "f.js": "function f(a, xs) { return a && xs.some(x => x.b && x.c && x.d); }\n",
    }
    health, _ = assess(tmp_path, files)
    found = {path for path, item in health.items() if "complex-conditional" in smells(item)}
    assert found == {"a.py", "d.js", "g.py"}


def test_primitive_parameters(tmp_path: Path) -> None:
    files = {
        "a.py": "def f(a: str, b: int = 1, c: str | None = None, *, d: bool):\n    return a\n",
        "b.py": "def f(a: str, b: int, c: Cart, d: list[str]):\n    return a\n",
        "c.py": "def f(a, b, c, d, e):\n    return a\n",
        "d.ts": "function f(a: string, b?: number, c: boolean, d = 1, e: string) {}\n",
        "E.java": "class E { void f(String a, int b, final long c, Boolean d) {} }\n",
        "F.cs": "class F { void G(string a, int? b, bool c, decimal d) {} }\n",
        "g.php": "<?php function f(string $a, ?int $b, bool $c, float $d) {}\n",
    }
    health, _ = assess(tmp_path, files)
    found = {path for path, item in health.items() if "primitive-obsession" in smells(item)}
    assert found == {"a.py", "d.ts", "E.java", "F.cs", "g.php"}


COHESION = {
    "a.py": """class Three:
    def __init__(self): self.a = self.b = self.c = 0
    def one(self): return self.a
    def two(self): return self.b
    def three(self): return self.c
    def tool(self): return 1
""",
    "b.py": """class One:
    def one(self): return self.a
    def two(self): return self.a + self.b
    def three(self): self.two()
""",
    "c.ts": """class Three {
  constructor() { this.a = this.b = this.c = 0; }
  one() { return this.a; }
  two() { return this?.b; }
  three() { return this.#c; }
}
""",
    "D.java": """class D {
  private int a, b; private String c;
  D() { a = b = 0; c = ""; }
  int one() { return a; }
  int two() { return b; }
  String three() { return c; }
}
""",
    "E.cs": """class E {
  private int a; public int B { get; set; } string c;
  int One() { return a; }
  int Two() { return B; }
  string Three() { return c; }
}
""",
    "f.php": """<?php class F {
  function __construct() { $this->a = $this->b = 1; }
  function one() { return $this->a; }
  function two() { return $this->b; }
  function three() { return static::$c; }
}
""",
    "h.js": """class H {
  a() { return this.#x(); } #x() { return this.p; }
  b() { return this.#y(); } #y() { return this.q; }
}
""",
    "i.js": """class I {
  a() { return this.x; } b() { return this.y; } c() { return this.z; }
  sum() { const { x = 0, y: n, z } = this; return x + n + z; }
}
""",
    "k.js": """class K {
  a() { const { id } = this.x; return id; }
  b() { const { id } = this.y; return id; }
  c() { const { id } = this.z; return id; }
}
""",
    "J.java": """enum J { A;
  int a; int f() { return a + g(); } int g() { return a; } int h() { return a; }
}
""",
    "G.java": """class G {
  private int a, b, c;
  int one() { return a; }
  int two() { return b + three(); }
  int three() { return c + a; }
}
""",
}


COHESIVE = {
    "default.js": """class S {
  a() { return this.x; } b() { return this.y; } c() { return this.z; }
  all() { const { x, y, z, opts = {} } = this; return x + y + z; }
}""",
    "nested.js": """class S {
  a() { return this.x; } b() { return this.y; } c() { return this.z; }
  all() { const { x, // note
    y, z: { n } } = this; return x + y + n; }
}""",
    "dollar.ts": """class S {
  a() { return this.$x; } b() { return this.$y; } c() { return this.$$z; }
  all() { let $x, $y; ({ $x, $y, $$z: this.t } = this); return $x + $y; }
}""",
    "suffix.ts": """class S {
  a() { this.x$.next(1); } b() { return this.$load(); } $load() { return 1; }
  all() { const { x$ } = this; return x$ + this.$load(); }
}""",
    "cast.ts": """class S {
  a() { const { x } = this as S; return x; } b() { return this.x; } c() { return this.a(); }
}""",
    "Primary.cs": """class S(Repo repo) {
  int a, b, c;
  int One() => repo.X() + a; int Two() => repo.X() + b; int Three() => repo.X() + c;
}""",
    "Event.cs": """class S {
  event Action Changed; int a, b, c;
  void One() { Changed(a); } void Two() { Changed(b); } void Three() { Changed(c); }
}""",
    "Record.java": """record S(int size, int a, int b, int c) {
  int one() { return size + a; } int two() { return size + b; } int three() { return size + c; }
}""",
    "Umlaut.java": """class S { int größe, a, b, c;
  int one() { return größe + a; } int two() { return größe + b; } int three() { return größe + c; }
}""",
}


def test_cohesion_of_members_in_other_forms(tmp_path: Path) -> None:
    with indexed(tmp_path, COHESIVE) as index:
        groups = {s.path: s.lcom4 for s in index.symbols() if s.kind == "class"}
    assert groups == dict.fromkeys(COHESIVE, 1)


def test_similar_names_outside_ascii_are_different(tmp_path: Path) -> None:
    code = "class S:\n    def one(self): return self.größe\n    def two(self): return self.grün\n"
    with indexed(tmp_path, {"a.py": code}) as index:
        assert [s.lcom4 for s in index.symbols() if s.kind == "class"] == [2]


def test_long_names_do_not_fill_the_memory() -> None:
    around = _Around({"q7", "q7.a"})
    for number in range(500):
        found = around.names(f"q{number}" + ".a" * 200)
        assert found == (("q7", "q7.a") if number == 7 else ())
    assert len(around._found) < 20_000


def test_low_cohesion(tmp_path: Path) -> None:
    with indexed(tmp_path, COHESION) as index:
        health = assess_health(index)
        groups = {s.path: s.lcom4 for s in index.symbols() if s.kind == "class"}
    assert groups == {
        "a.py": 3,
        "b.py": 1,
        "c.ts": 3,
        "D.java": 3,
        "E.cs": 3,
        "f.php": 3,
        "G.java": 1,
        "h.js": 2,
        "i.js": 1,
        "J.java": 1,
        "k.js": 3,
    }
    assert smells(health["a.py"]) == {"low-cohesion": 0.5}
    assert smells(health["b.py"]) == {}


def test_a_class_without_own_state_has_no_cohesion(tmp_path: Path) -> None:
    code = "class A:\n    def one(self): return 1\n    def two(self): return 2\n"
    with indexed(tmp_path, {"a.py": code}) as index:
        assert [s.lcom4 for s in index.symbols() if s.kind == "class"] == [None]


def test_a_brain_class_and_a_brain_module(tmp_path: Path) -> None:
    indented = "".join(f"    {line}\n" for line in BRAIN.splitlines())
    methods = "".join(indented.replace("brain(", f"m{n}(self, ") for n in range(3))
    functions = "".join(BRAIN.replace("brain", f"f{n}") for n in range(8))
    files = {"a.py": f"class Big:\n{methods}", "b.py": functions, "c.py": functions[:400] + "0\n"}
    health, findings = assess(tmp_path, files)
    assert smells(health["a.py"])["brain-class"] == 1.5
    assert smells(health["b.py"])["brain-class"] == 1.5
    assert {f.symbol_id for f in findings if f.rule_id == "health/brain-class"} == {
        "a.py::Big",
        None,
    }


def test_a_brain_module_in_a_namespace(tmp_path: Path) -> None:
    lines = "".join(f"  if ($a == $c{n}) {{\n    $b += $d{n};\n  }}\n" for n in range(31))
    deep = "if ($a) { if ($b) { if ($c) { $b++; } } }\n"
    functions = "".join(f"function f{n}($a, $b) {{\n{deep}{lines}}}\n" for n in range(8))
    health, _ = assess(tmp_path, {"a.php": f"<?php\nnamespace App;\n{functions}"})
    assert smells(health["a.php"])["brain-class"] == 1.5


def test_hostile_code_takes_linear_time(tmp_path: Path) -> None:
    started = time.process_time()
    files = {
        "spaces.js": " " * 900_000 + "x = 1",
        "quotes.js": "x = /" + '\\"' * 400_000 + "/;",
        "classes.js": "class A1{f(){}}" * 24_000,
        "Many.java": "class Many { int "
        + ", ".join(f"a{n}" for n in range(60_000))
        + "; "
        + "".join(f"void b{n}(){{}}" for n in range(24_000))
        + "}",
        "calls.py": "".join("def run(x):0\n" for _ in range(24_000)),
        "tests/test_a.py": "".join(f"def a{n}(x):x.run()\n" for n in range(24_000)),
    }
    _, findings = assess(tmp_path, files)
    assert {f.rule_id for f in findings} == {"health/copied-code"}
    assert time.process_time() - started < 30


def test_each_kind_of_problem_has_a_limit(tmp_path: Path) -> None:
    functions = "".join(BRAIN.replace("brain", f"f{n}") for n in range(20))
    health, _ = assess(tmp_path, {"a.py": functions})
    points = smells(health["a.py"])
    assert (points["brain-method"], points["untested-complexity"]) == (3.0, 1.5)
    assert health["a.py"].score >= 1


def test_what_a_test_reaches_is_not_untested(tmp_path: Path) -> None:
    files = {
        "a.py": BRAIN,
        "b.py": f"from a import brain\n\n\n{BRAIN.replace('brain', 'alone')}\n\n"
        "def use(x):\n    return brain(x, 1)\n",
        "tests/test_b.py": "from b import use\n\n\ndef test_use():\n    assert use(1)\n",
        # Only the name is known here, and that is enough for doubt.
        "d.py": "class D:\n"
        + "".join(f"    {x}\n" for x in BRAIN.replace("brain", "__init__").splitlines()),
        "g.py": "class G:\n"
        + "".join(f"    {x}\n" for x in BRAIN.replace("brain", "__init__").splitlines()),
        "tests/test_g.py": "def test_g(shop):\n    shop.G(1)\n",
        "tests/test_d.py": "from d import D\nclass E(D): pass\ndef test_e(): E(1)\n",
        "c.py": "class C:\n" + "".join(f"    {x}\n" for x in BRAIN.splitlines()),
        "tests/test_c.py": "def test_c(thing):\n    thing.build().brain(1)\n",
    }
    with indexed(tmp_path, files) as index:
        health = assess_health(index)
        crap = dict(index.connection.execute("SELECT id, crap_score FROM symbols").fetchall())
    assert crap["a.py::brain"] == 35
    assert crap["b.py::alone"] == 35**2 + 35
    assert "untested-complexity" not in smells(health["a.py"])
    assert "untested-complexity" in smells(health["b.py"])
    assert crap["c.py::C.brain"] == crap["d.py::D.__init__"] == crap["g.py::G.__init__"] == 35


def test_copied_code(tmp_path: Path) -> None:
    body = "".join(f"    total{n} = price{n}(cart, 1) + tax{n}(cart)\n" for n in range(9))
    health, findings = assess(
        tmp_path, {"a.py": f"def f(cart):\n{body}", "b.py": f"def g(cart):\n{body}"}
    )
    assert smells(health["a.py"]) == {"copied-code": 1.5}
    assert findings[0].message.endswith("The longest piece has 9 lines, also at b.py:2.") or (
        findings[0].message.endswith("The longest piece has 9 lines, also at a.py:2.")
    )


def test_bug_fixes(tmp_path: Path) -> None:
    with indexed(tmp_path, {"a.py": CALM, "b.py": CALM, "c.py": CALM}) as index:
        files = {"a.py": history(9, 9, 5), "b.py": history(9, 9, 1)}
        index.replace_history(files, {}, [], head="abc complete 1 True")
        health = assess_health(index)
    assert smells(health["a.py"]) == {"defect-risk": 0.4}
    assert smells(health["b.py"]) == smells(health["c.py"]) == {}


def test_only_complete_code_has_a_score(tmp_path: Path) -> None:
    files = {
        "a.py": CALM,
        "broken.py": "def f(:\n",
        "vendor/a.py": CALM,
        "a.go": "package a\n",
        "tests/test_a.py": BRAIN,
    }
    with indexed(tmp_path, files) as index:
        assess_health(index)
        scores = dict(index.connection.execute("SELECT path, health_score FROM files").fetchall())
        findings = index.findings()
    assert scores == {
        "a.py": 10.0,
        "broken.py": None,
        "vendor/a.py": None,
        "a.go": None,
        "tests/test_a.py": 8.8,
    }
    assert findings == []


def snapshot(index: Index) -> list[object]:
    tables = ("files", "symbols", "findings")
    return [index.connection.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in tables]


def test_the_result_is_always_the_same(tmp_path: Path) -> None:
    files = COHESION | {"x.py": BRAIN, "y.py": BRAIN}
    with indexed(tmp_path, files) as index:
        first = assess_health(index)
        stored = snapshot(index)
        assert assess_health(index) == first
        assert snapshot(index) == stored


def test_a_finding_stays_the_same_when_the_code_moves(tmp_path: Path) -> None:
    _, before = assess(tmp_path, {"a.py": BRAIN})
    _, after = assess(tmp_path, {"a.py": f"\n\n{BRAIN}"})
    assert {f.id for f in before} == {f.id for f in after}
    assert before != after
