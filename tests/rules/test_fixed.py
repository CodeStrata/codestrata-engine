"""An SQL statement that is put together only from the code itself is no injection.

Each text of UNSAFE differs from a safe one in the detail that lets a value in from outside.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.rules.repository import check, of

RULE = "security.sql-injection"
YAML = "security.unsafe-deserialization"

SAFE = {
    "loop over names": (
        "def f(c):\n    for t in ('a', 'b'):\n        c.execute(f'DELETE FROM {t}')\n"
    ),
    "loop over pairs": (
        "def f(c, rows):\n    for t, k, v in (('a', 'x', rows), ('b', 'y', rows)):\n"
        "        c.executemany(f'UPDATE {t} SET {k} = ?', v)\n"
    ),
    "names of the module": (
        "_ALL = ('a', 'b')\ndef f(c):\n    for t in _ALL:\n"
        "        c.execute(f'SELECT * FROM {t}')\n"
    ),
    "columns in a variable": (
        "def f(c):\n    names = 'a, b'\n    return c.execute(f'SELECT {names} FROM t')\n"
        "def g(c, names):\n    return len(names)\n"
    ),
    "joined tuple": (
        "def f(c):\n    names = ('a', 'b')\n    c.execute(f\"SELECT {', '.join(names)} FROM t\")\n"
    ),
    "fields of a class": (
        "from typing import NamedTuple\nclass Row(NamedTuple):\n    a: int\n"
        "_NAMES = ', '.join(Row._fields)\n"
        "def f(c):\n    c.execute(f'SELECT {_NAMES} FROM t')\n"
        "    sets = ', '.join(f'{name} = ?' for name in Row._fields)\n"
        "    c.execute(f'UPDATE t SET {sets}', ())\n"
    ),
    "fields of an imported model": (
        "from models import Row\ndef f(c, row):\n    names = tuple(Row.model_fields)\n"
        "    shown = ', '.join('a_json' if n == 'a' else n for n in names)\n"
        "    marks = ', '.join('?' * len(names))\n"
        "    c.execute(f'INSERT INTO t ({shown}) VALUES ({marks})', row)\n"
    ),
    "numbers": (
        "def f(c, rows):\n    order = ', '.join(str(i + 1) for i in range(len(rows)))\n"
        "    c.execute(f'SELECT * FROM t ORDER BY {order}')\n"
        "    c.execute(f'SELECT * FROM t LIMIT {int(rows[0])}')\n"
    ),
    "two fixed values": (
        "def f(c, up):\n    order = 'ASC'\n    if up:\n        order = 'DESC'\n"
        "    c.execute(f'SELECT a FROM t ORDER BY a {order}')\n"
    ),
}

UNSAFE = {
    "parameter": "def f(c, t):\n    c.execute(f'DELETE FROM {t}')\n",
    "parameter with a type": (
        "from typing import Literal\ndef f(c, t: Literal['a'] = 'a'):\n"
        "    c.execute(f'DELETE FROM {t}')\n"
    ),
    "parameter hides the name of the module": (
        "t = 'a'\ndef f(c, t):\n    c.execute(f'DELETE FROM {t}')\n"
    ),
    "parameter of a lambda": "t = 'a'\nf = lambda c, t: c.execute(f'DELETE FROM {t}')\n",
    "loop over a parameter": (
        "def f(c, names):\n    for t in names:\n        c.execute(f'DELETE FROM {t}')\n"
    ),
    "one name of the loop is not fixed": (
        "def f(c, x):\n    for t in ('a', x):\n        c.execute(f'DELETE FROM {t}')\n"
    ),
    "one place of a pair is not fixed": (
        "def f(c, x):\n    for t, k in (('a', 'b'), ('b', x)):\n"
        "        c.execute(f'UPDATE {t} SET {k} = 1')\n"
    ),
    "a pair that is spread": (
        "def f(c, x):\n    for t, k in (('a', 'b'), (*x, 'c')):\n"
        "        c.execute(f'UPDATE {t} SET a = 1')\n"
    ),
    "a second value": (
        "def f(c, x):\n    t = 'a'\n    if x:\n        t = x\n    c.execute(f'DELETE FROM {t}')\n"
    ),
    "a longer text": (
        "def f(c, x):\n    w = 'a = 1'\n    w += x\n    c.execute(f'DELETE FROM t WHERE {w}')\n"
    ),
    "a list that grows": (
        "def f(c, x):\n    w = ['a = 1']\n    w.append(x)\n"
        "    c.execute(f\"DELETE FROM t WHERE {' AND '.join(w)}\")\n"
    ),
    "a list in a tuple": (
        "def f(c, x):\n    w = (['a = 1'],)\n    w[0].append(x)\n    for p in w:\n"
        "        c.execute(f\"DELETE FROM t WHERE {' AND '.join(p)}\")\n"
    ),
    "a comprehension over a parameter with its name": (
        "def f(c, x):\n    c.execute(f\"SELECT {', '.join(x for x in x)} FROM t\")\n"
    ),
    "keys of data": (
        "def f(c, row):\n    names = ', '.join(row)\n"
        "    c.execute(f'INSERT INTO t ({names}) VALUES (1)')\n"
    ),
    "separator": ("def f(c, x):\n    c.execute(f\"SELECT a FROM t WHERE {x.join(('a', 'b'))}\")\n"),
    "fields of a class that is a parameter": (
        "def f(c, Row):\n    c.execute(f\"SELECT {', '.join(Row._fields)} FROM t\")\n"
    ),
    "fields of a value": (
        "Row = make()\ndef f(c):\n    c.execute(f\"SELECT {', '.join(Row._fields)} FROM t\")\n"
    ),
    "attribute": (
        "class A:\n    t = 'a'\n    def f(self, c):\n        c.execute(f'DELETE FROM {self.t}')\n"
    ),
    "name of the class is not seen in a method": (
        "class A:\n    t = 'a'\n    def f(self, c):\n        c.execute(f'DELETE FROM {t}')\n"
    ),
    "global": (
        "t = 'a'\ndef g(x):\n    global t\n    t = x\n"
        "def f(c):\n    c.execute(f'DELETE FROM {t}')\n"
    ),
    "nonlocal": (
        "def f(c, x):\n    t = 'a'\n    def g():\n        nonlocal t\n        t = x\n    g()\n"
        "    c.execute(f'DELETE FROM {t}')\n"
    ),
    "a star import can replace it": (
        "t = 'a'\nfrom other import *\ndef f(c):\n    c.execute(f'DELETE FROM {t}')\n"
    ),
    "with": (
        "def f(c):\n    t = 'a'\n    with name() as t:\n        c.execute(f'DELETE FROM {t}')\n"
    ),
    "walrus": (
        "def f(c):\n    t = 'a'\n    if t := name():\n        c.execute(f'DELETE FROM {t}')\n"
    ),
    "match": (
        "def f(c, x):\n    t = 'a'\n    match x:\n        case [t]:\n"
        "            c.execute(f'DELETE FROM {t}')\n"
    ),
    "unpacked": "def f(c, x):\n    t = 'a'\n    t, u = x\n    c.execute(f'DELETE FROM {t}')\n",
    "own int": "def int(x):\n    return x\ndef f(c, x):\n    c.execute(f'DELETE FROM t{int(x)}')\n",
    "str": "def f(c, x):\n    c.execute(f'DELETE FROM t WHERE a = {str(x)}')\n",
    "format of a value": "def f(c, x):\n    c.execute(f\"DELETE FROM {'a':{x}}\")\n",
    "one of two": "def f(c, x):\n    c.execute(f\"DELETE FROM {'a' if x is None else x}\")\n",
    "imported": "from other import t\ndef f(c):\n    c.execute(f'DELETE FROM {t}')\n",
}

SAFE_LOADERS = {
    "a class of its own": (
        "import yaml\nclass _Loader(yaml.BaseLoader):\n    pass\n"
        "def f(x):\n    return yaml.load(x, Loader=_Loader)\n"
    ),
    "two steps": (
        "import yaml\nfrom yaml import SafeLoader\nclass A(SafeLoader):\n    pass\n"
        "class B(A):\n    pass\ndef f(x):\n    return yaml.load(x, B)\n"
    ),
    "imported": (
        "import yaml\nfrom yaml import SafeLoader\nyaml.load(open('a'), Loader=SafeLoader)\n"
    ),
    "in C": "import yaml\nyaml.load(open('a'), Loader=yaml.CSafeLoader)\n",
    "only texts": "import yaml\nyaml.load(open('a'), yaml.loader.BaseLoader)\n",
}

UNSAFE_LOADERS = {
    "no loader": "import yaml\ndef f(x):\n    return yaml.load(x)\n",
    "full loader": "import yaml\ndef f(x):\n    return yaml.load(x, yaml.FullLoader)\n",
    "a class of its own": (
        "import yaml\nclass _Loader(yaml.Loader):\n    pass\n"
        "def f(x):\n    return yaml.load(x, Loader=_Loader)\n"
    ),
    "only the name is safe": (
        "import yaml\nclass SafeLoader2(yaml.UnsafeLoader):\n    pass\n"
        "def f(x):\n    return yaml.load(x, Loader=SafeLoader2)\n"
    ),
    "an imported name that only ends like a safe one": (
        "import yaml\nfrom y import NotSafeLoader\nyaml.load(open('a'), Loader=NotSafeLoader)\n"
    ),
    "an imported name that only starts like a safe one": (
        "import yaml\nfrom y import SafeLoaderOff\nyaml.load(open('a'), Loader=SafeLoaderOff)\n"
    ),
    "a base of another file": (
        "import yaml\nfrom y import UnSafeLoader\nclass A(UnSafeLoader):\n    pass\n"
        "yaml.load(open('a'), Loader=A)\n"
    ),
    "one of two bases": (
        "import yaml\nclass A(yaml.SafeLoader, yaml.Loader):\n    pass\n"
        "def f(x):\n    return yaml.load(x, Loader=A)\n"
    ),
    "one of two definitions": (
        "import yaml\nif X:\n    class A(yaml.SafeLoader): ...\n"
        "else:\n    class A(yaml.Loader): ...\n"
        "def f(x):\n    return yaml.load(x, Loader=A)\n"
    ),
    "no base": (
        "import yaml\nclass SafeA:\n    pass\ndef f(x):\n    return yaml.load(x, Loader=SafeA)\n"
    ),
    "base of itself": (
        "import yaml\nclass SafeA(SafeA):\n    pass\n"
        "def f(x):\n    return yaml.load(x, Loader=SafeA)\n"
    ),
    "the data is called safe": "import yaml\ndef f(SafeX):\n    return yaml.load(SafeX.read())\n",
    "a comment": "import yaml\ndef f(x):\n    return yaml.load(x, yaml.Loader  # Safe\n    )\n",
}


@pytest.fixture(scope="module")
def found(tmp_path_factory: pytest.TempPathFactory) -> set[tuple[str, str]]:
    """The rule and the file of each finding."""

    groups = {"safe": SAFE, "unsafe": UNSAFE, "yes": SAFE_LOADERS, "no": UNSAFE_LOADERS}
    files = {
        f"{group}{number}.py": text
        for group, cases in groups.items()
        for number, text in enumerate(cases.values())
    }
    findings, _ = check(tmp_path_factory.mktemp("fixed"), files)
    return {(f.rule_id, f.path) for f in findings}


@pytest.mark.parametrize("case", SAFE)
def test_a_statement_from_the_code_itself_is_silent(found: set[tuple[str, str]], case: str) -> None:
    assert (RULE, f"safe{list(SAFE).index(case)}.py") not in found


@pytest.mark.parametrize("case", UNSAFE)
def test_a_value_from_outside_is_found(found: set[tuple[str, str]], case: str) -> None:
    assert (RULE, f"unsafe{list(UNSAFE).index(case)}.py") in found


@pytest.mark.parametrize("case", SAFE_LOADERS)
def test_a_loader_that_makes_only_simple_values(found: set[tuple[str, str]], case: str) -> None:
    assert (YAML, f"yes{list(SAFE_LOADERS).index(case)}.py") not in found


@pytest.mark.parametrize("case", UNSAFE_LOADERS)
def test_a_loader_that_can_make_any_object(found: set[tuple[str, str]], case: str) -> None:
    assert (YAML, f"no{list(UNSAFE_LOADERS).index(case)}.py") in found


def test_a_value_that_is_too_large_to_follow_is_found(tmp_path: Path) -> None:
    names = ", ".join(f"'t{i}'" for i in range(3_000))
    text = f"def f(c):\n    for t in ({names}):\n        c.execute(f'DELETE FROM {{t}}')\n"
    assert of(check(tmp_path, {"a.py": text})[0], RULE)
