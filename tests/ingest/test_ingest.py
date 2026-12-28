from __future__ import annotations

import gc
from pathlib import Path
from typing import Any

import pytest

from codestrata import ingest
from codestrata.config import IngestConfig
from codestrata.contracts import ParseStatus
from codestrata.db import open_index
from codestrata.ingest import IngestResult, ingest_repository

CONFIG = IngestConfig(max_workers=1)
FILES = {
    "src/cart.py": "class Cart:\n    def add(self): pass\n",
    "src/app.py": "from cart import Cart\ndef run():\n    Cart().add()\n    Cart.add(1)\n",
    "web/util.ts": "export function go() {}\n",
    "web/app.ts": "import { go } from './util';\nimport { x } from '@/x';\ngo();\n",
    "web/x.ts": "export function x() {}\n",
    "web/tsconfig.json": "{}",
    "Shop.java": "package a; class Shop { void run() { new Item(); } }",
    "Item.cs": "namespace A; class Item {}",
    "tax.php": "<?php function tax() {} tax();",
    "README.md": "# Shop\n",
}


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def run(
    root: Path, *, fresh: bool = False, config: IngestConfig = CONFIG
) -> tuple[IngestResult, str]:
    with open_index(root, fresh=fresh) as index:
        result = ingest_repository(root, index, config)
        return result, index.content_digest()


def edges(root: Path) -> set[tuple[str, str]]:
    with open_index(root, fresh=False) as index:
        return {(edge.src_id, edge.dst_id) for edge in index.edges()}


def test_an_incremental_run_equals_a_cold_run(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    first, before = run(tmp_path)
    assert (first.files, first.updated, first.removed, first.linked) == (10, 10, 0, True)
    assert ("src/app.py::run", "src/cart.py::Cart.add") in edges(tmp_path)

    def step(updated: int, removed: int) -> str:
        result, digest = run(tmp_path)
        assert (result.updated, result.removed, result.linked) == (updated, removed, True)
        assert run(tmp_path, fresh=True)[1] == digest
        return digest

    # Another file loses its target, although that file did not change.
    write(tmp_path, {"src/cart.py": "class Cart:\n    def put(self): pass\n"})
    assert step(1, 0) != before
    assert ("src/app.py::run", "src/cart.py::Cart.add") not in edges(tmp_path)
    # A configuration file that is not code can change edges.
    assert ("web/app.ts", "web/x.ts::x") not in edges(tmp_path)
    write(tmp_path, {"web/tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./*"]}}}'})
    step(1, 0)
    assert ("web/app.ts", "web/x.ts::x") in edges(tmp_path)
    (tmp_path / "web/util.ts").rename(tmp_path / "web/tools.ts")
    step(1, 1)
    (tmp_path / "Shop.java").unlink()
    step(0, 1)
    write(tmp_path, FILES)
    (tmp_path / "web/tools.ts").unlink()
    assert step(4, 1) == before


def test_a_change_inside_a_function_only_links_that_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path, FILES)
    run(tmp_path)
    linked: list[object] = []
    link = ingest.link

    def record(*args: Any, calls_of: Any) -> Any:
        linked.append(calls_of)
        return link(*args, calls_of=calls_of)

    monkeypatch.setattr(ingest, "link", record)
    source = FILES["src/app.py"]
    steps = {
        # Lines move, a call goes and another comes: nothing else can notice.
        source.replace("def", "\n\ndef").replace("Cart.add(1)", "run()"): {"src/app.py"},
        # These can change what the names of other files mean.
        source.replace("run", "go"): None,
        source.replace("import Cart", "import Cart as run"): None,
        source + "class A(Cart): pass\n": None,
        source + "class A(run): pass\n": None,
        "def (": None,
    }
    for text, expected in steps.items():
        write(tmp_path, {"src/app.py": text})
        result, digest = run(tmp_path)
        assert (result.updated, linked.pop()) == (1, expected)
        assert run(tmp_path, fresh=True)[1] == digest
        assert linked.pop() is None
    write(tmp_path, {"README.md": "changed"})
    run(tmp_path)
    assert linked == [None]  # it could be a configuration file


def test_the_order_of_linking_does_not_matter(tmp_path: Path) -> None:
    # Many star imports, so that stored answers could make a difference.
    count = 300
    write(tmp_path, {f"pkg/m{n}.py": f"def f{n}(): pass\n" for n in range(count)})
    stars = "".join(f"from .m{n} import *\n" for n in range(count))
    body = "from pkg import *\nfrom utils import *\ndef run():\n    helper()\n    f3()\n"
    write(tmp_path, {"pkg/__init__.py": stars, "utils.py": "def helper(): pass\n"})
    write(tmp_path, {"a.py": body, "b.py": body})
    run(tmp_path)
    write(tmp_path, {"b.py": body + "\n"})
    _, digest = run(tmp_path)
    assert run(tmp_path, fresh=True)[1] == digest
    assert ("b.py::run", "pkg/m3.py::f3") in edges(tmp_path)


def test_nothing_is_done_when_nothing_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path, FILES)
    _, digest = run(tmp_path)

    def fail(*_: object) -> None:
        raise AssertionError("must not run")

    monkeypatch.setattr(ingest, "link", fail)
    monkeypatch.setattr("codestrata.ingest.parser._new_pool", fail)
    result, again = run(tmp_path)
    assert (result.updated, result.removed, result.linked, again) == (0, 0, False, digest)


def test_a_failed_file_is_retried_but_is_not_a_change(tmp_path: Path) -> None:
    write(tmp_path, {"a.py": "x = 1\n", "b.py": "y = 1\n"})
    (tmp_path / "b.py").write_bytes(b"\0binary")
    assert run(tmp_path)[0].updated == 2
    result, digest = run(tmp_path)
    assert (result.updated, result.linked) == (0, False)
    # A result that a crashed run left behind is replaced.
    with open_index(tmp_path, fresh=False) as index:
        index.connection.execute(
            "UPDATE files SET parse_status = 'unknown', nloc = NULL, loose_branches = NULL "
            "WHERE path = 'a.py'"
        )
    result, repaired = run(tmp_path)
    assert (result.updated, result.linked, repaired) == (1, True, digest)
    with open_index(tmp_path, fresh=False) as index:
        assert [f.parse_status for f in index.files()] == [ParseStatus.OK, ParseStatus.UNKNOWN]


def test_a_new_extractor_replaces_every_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path, FILES)
    run(tmp_path)
    monkeypatch.setattr(ingest, "extractor_digest", lambda _: "new")
    result, _ = run(tmp_path)
    assert (result.updated, result.linked) == (10, True)


def test_a_run_stopped_while_linking_is_finished_by_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stop(*_: object, **__: object) -> None:
        raise KeyboardInterrupt

    write(tmp_path, FILES)
    expected = run(tmp_path, fresh=True)[1]
    with monkeypatch.context() as patch, open_index(tmp_path, fresh=True) as index:
        patch.setattr(ingest, "link", stop)
        with pytest.raises(KeyboardInterrupt):
            ingest_repository(tmp_path, index, CONFIG)
        assert not index.edges_current
    assert gc.isenabled()
    result, digest = run(tmp_path)
    assert (result.updated, result.linked, digest) == (0, True, expected)


def test_excluded_files_leave_the_index(tmp_path: Path) -> None:
    write(tmp_path, FILES)
    run(tmp_path)
    result, digest = run(tmp_path, config=IngestConfig(max_workers=1, exclude=("web",)))
    assert (result.files, result.removed) == (6, 4)
    cold = run(tmp_path, fresh=True, config=IngestConfig(max_workers=1, exclude=("web",)))
    assert cold[1] == digest


def test_an_empty_repository(tmp_path: Path) -> None:
    result, _ = run(tmp_path)
    assert (result.files, result.updated, result.linked) == (0, 0, True)
    assert run(tmp_path)[0].linked is False


@pytest.mark.parametrize(
    ("files", "change"),
    [
        (  # Whether a method overrides another depends on their parameters.
            {
                "Base.java": "class Base { void save(int i) {} }\n",
                "A.java": "class A extends Base { void save(int i) {} void go() { save(1); } }\n",
            },
            {"Base.java": "class Base { void save() {} }\n"},
        ),
        (
            {
                "x.py": "def go(): pass\n",
                "y.py": "from x import go\n",
                "a.py": "from x import go\nfrom y import go\ngo()\n",
            },
            {"a.py": "from x import go\nfrom y import go\n\ngo()\n"},
        ),
        (  # Two programs with a class of the same name.
            {
                "P.java": "class P { void save() {} }\n",
                "Q.java": "class Q { void save() {} }\n",
                "a/X.java": "class X extends P { void go() { this.save(); } }\n",
                "b/X.java": "class X extends Q { void go() { this.save(); } }\n",
            },
            {"b/X.java": "\nclass X extends Q { void go() { this.save(); } }\n"},
        ),
        (
            {
                "a.py": "from b import *\nfrom c import *\nrun()\n",
                "b.py": "from c import run\nfrom a import *\n",
                "c.py": "from b import *\ndef run(): pass\n",
            },
            {"a.py": "from b import *\nfrom c import *\n\nrun()\n"},
        ),
    ],
)
def test_a_changed_line_gives_the_edges_of_a_cold_run(
    tmp_path: Path, files: dict[str, str], change: dict[str, str]
) -> None:
    write(tmp_path, files)
    run(tmp_path)
    write(tmp_path, change)
    _, digest = run(tmp_path)
    assert run(tmp_path, fresh=True)[1] == digest
