"""Links between files before and after a change."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from tests.diff.repository import NOW, Repo, outcomes, rules

from codestrata.config import Config
from codestrata.db import open_index
from codestrata.diff import graph
from codestrata.diff.changes import read_diff, read_staged
from codestrata.diff.check import check_change
from codestrata.diff.services import _AI, _DATASTORES, service_of, texts_with_service
from codestrata.ingest import ingest_repository
from codestrata.reporting.github import render_annotations, render_comment, render_line
from codestrata.reporting.sarif import build_change_sarif

A = "import b\n\n\ndef fa():\n    return b.fb()\n"
B = "import c\n\n\ndef fb():\n    return c.fc()\n"
C = "def fc():\n    return 1\n"
CLOSED = "import a\n\n\ndef fc():\n    return a.fa()\n"
CHAIN = {"a.py": A, "b.py": B, "c.py": C}


def make(tmp_path: Path, files: Mapping[str, str | None]) -> Repo:
    return Repo(tmp_path / "shop", files)


def circles(document: Mapping[str, Any], name: str = "new_cycles") -> list[list[str]]:
    return [cycle["files"] for cycle in document["graph_diff"][name]]


def services(document: Mapping[str, Any]) -> list[tuple[str, str]]:
    return [(e["path"], e["target"]) for e in document["graph_diff"]["new_external_edges"]]


# --- Cycles


def test_a_cycle_of_two_files(tmp_path: Path) -> None:
    repo = make(tmp_path, {"b.py": B, "c.py": C})
    repo.stage({"c.py": "import b\n\n\ndef fc():\n    return b.fb()\n"})
    document = repo.check()
    assert document["graph_diff"] == {
        "status": "complete",
        "reasons": [],
        "new_cycles": [
            {
                "files": ["b.py", "c.py", "b.py"],
                "source": "c.py",
                "target": "b.py",
                "line": 1,
                "package_only": False,
            }
        ],
        "new_crossings": [],
        "new_external_edges": [],
        "broken_cycles": [],
        "edge_counts": {"added": 1, "removed": 0},
        "nearby": {
            "files": [{"path": "c.py", "change": "modified"}],
            "links": [
                {"source": "c.py", "target": "b.py", "state": "new"},
                {"source": "b.py", "target": "c.py", "state": "same"},
            ],
            "more_files": 0,
            "more_links": 0,
        },
    }
    (finding,) = [f for f in document["findings"] if f["rule_id"] == "change/new-cycle"]
    assert (finding["path"], finding["line_start"], finding["severity"]) == ("c.py", 1, "medium")
    assert "b.py -> c.py -> b.py" in finding["message"]
    assert outcomes(document)["new-cycle"] == "found"
    (factor,) = [f for f in document["risk"]["factors"] if f["name"] == "graph"]
    assert factor["points"] == 10


def test_the_links_around_the_changed_files(tmp_path: Path) -> None:
    repo = make(
        tmp_path,
        {
            "a.py": "import b\nimport gone\nimport kept\n",
            "b.py": "X = 1\n",
            "gone.py": "X = 1\n",
            "kept.py": "import far\n",
            "far.py": "X = 1\n",
            "user.py": "import a\n",
            "test_a.py": "import a\n",
        },
    )

    def nearby() -> tuple[set[tuple[str, str, str]], list[dict[str, str]]]:
        near = repo.check()["graph_diff"]["nearby"]
        assert (near["more_files"], near["more_links"]) == (0, 0)
        return {(x["source"], x["target"], x["state"]) for x in near["links"]}, near["files"]

    kept = {("a.py", "kept.py", "same"), ("a.py", "b.py", "same"), ("user.py", "a.py", "same")}
    # No link differs.
    repo.stage({"a.py": "import b\nimport gone\nimport kept\nY = 1\n"})
    links, files = nearby()
    assert links == {*kept, ("a.py", "gone.py", "same")}
    assert files == [{"path": "a.py", "change": "modified"}]
    repo.stage({"a.py": "import b\nimport kept\nimport new\n", "new.py": "", "gone.py": None})
    links, files = nearby()
    assert links == {*kept, ("a.py", "gone.py", "gone"), ("a.py", "new.py", "new")}
    assert {x["path"]: x["change"] for x in files if x["path"].endswith(".py")} == {
        "a.py": "modified",
        "gone.py": "deleted",
        "new.py": "added",
    }


@pytest.mark.parametrize("rest", ["\0", "def broken(:\n  ((\n"])
def test_nothing_is_gone_in_a_file_that_was_not_read(tmp_path: Path, rest: str) -> None:
    text = "import os\nimport redis\nimport b\n\n\ndef f(x):\n    os.system('ls ' + x)\n"
    repo = make(tmp_path, {"a.py": text, "b.py": "import a\n"})
    repo.stage({"a.py": rest})
    document = repo.check()
    graph = document["graph_diff"]
    assert document["fixed"] == 0
    assert (graph["status"], graph["broken_cycles"]) == ("partial", [])
    assert graph["edge_counts"]["removed"] == 0
    assert "gone" not in {link["state"] for link in graph["nearby"]["links"]}


def test_nothing_is_gone_behind_a_file_that_was_not_read(tmp_path: Path) -> None:
    repo = make(
        tmp_path,
        {
            "src/api/get.ts": "import { k } from '..';\nexport const get = k;\n",
            "src/index.ts": "export { k } from './public/k';\n",
            "src/public/k.ts": "import { get } from '../api/get';\nexport const k = () => get;\n",
        },
    )
    repo.stage({"src/index.ts": "export { k } from './public/k';\n\0\n"})
    graph = repo.check()["graph_diff"]
    assert (graph["status"], graph["broken_cycles"]) == ("partial", [])
    assert graph["edge_counts"]["removed"] == 0


@pytest.mark.parametrize("name", ["tsconfig.json", "base.json"])
@pytest.mark.parametrize("encoding", ["utf-16", "broken"])
def test_settings_that_cannot_be_read(tmp_path: Path, name: str, encoding: str) -> None:
    settings = json.dumps({"compilerOptions": {"paths": {"@/*": ["./src/*"]}}})
    files = {
        name: settings,
        "src/a.ts": "import { b } from '@/b';\nexport const a = () => b;\n",
        "src/b.ts": "import { a } from '@/a';\nexport const b = () => a;\n",
        "data.json": "{}\n",
    }
    if name == "base.json":
        files["tsconfig.json"] = '{"extends": "./base.json"}\n'
    repo = make(tmp_path, files)
    # A file that is no setting can have any content.
    repo.stage({"data.json": "{{ no JSON }}\n", "src/a.ts": files["src/a.ts"] + "// one\n"})
    graph = repo.check()["graph_diff"]
    assert (graph["status"], graph["edge_counts"]["removed"]) == ("complete", 0)
    text = settings.encode("utf-16") if encoding == "utf-16" else settings[:-1].encode()
    (repo.root / name).write_bytes(text)
    repo.stage({})
    graph = repo.check()["graph_diff"]
    assert graph["status"] == "partial"
    assert "settings of the import paths could not be read" in " ".join(graph["reasons"])
    assert (graph["broken_cycles"], graph["edge_counts"]["removed"]) == ([], 0)


def test_every_changed_file_with_a_link_is_named(tmp_path: Path) -> None:
    files = {f"a{n:02}.py": "X = 1\n" for n in range(75)}
    repo = make(tmp_path, {"z.py": "Y = 1\n", **files})
    repo.stage({name: "import z\n" for name in files})
    near = repo.check()["graph_diff"]["nearby"]
    named = {item["path"] for item in near["files"]}
    assert {link["source"] for link in near["links"]} <= named
    assert len(near["files"]) + near["more_files"] == 75


def test_a_shallow_clone_says_that_its_history_is_not_complete(tmp_path: Path) -> None:
    repo = make(tmp_path, {"a.py": "X = 1\n"})
    for n in range(3):
        repo.commit({"a.py": f"X = {n + 5}\n"})
    repo.git("clone", "-q", "--depth", "2", repo.root.as_uri(), str(tmp_path / "second"))
    clone = Repo.__new__(Repo)
    clone.root = tmp_path / "second"
    clone.stage({"a.py": "X = 3\n"})
    document = clone.check()
    assert any("history is incomplete" in limit for limit in document["limits"])
    check = next(c for c in document["checks"] if c["name"] == "missing-partner")
    assert (check["outcome"], check["is_gap"]) == ("partial", False)
    assert not document["history_is_complete"]
    repo.stage({"a.py": "X = 3\n"})
    assert not any("history is incomplete" in limit for limit in repo.check()["limits"])


def test_only_so_many_links_around_the_change(tmp_path: Path) -> None:
    users = {f"u{n:02}.py": "import a\n" for n in range(70)}
    repo = make(tmp_path, {"a.py": "X = 1\n", "b.py": "Y = 1\n", **users})
    repo.stage({"a.py": "import b\n"})
    near = repo.check()["graph_diff"]["nearby"]
    assert near["links"][0] == {"source": "a.py", "target": "b.py", "state": "new"}
    assert (len(near["links"]), near["more_links"]) == (60, 11)


def test_a_cycle_of_three_files_with_its_path(tmp_path: Path) -> None:
    repo = make(tmp_path, CHAIN)
    repo.stage({"c.py": CLOSED})
    document = repo.check()
    assert circles(document) == [["a.py", "b.py", "c.py", "a.py"]]
    assert "a.py -> b.py -> c.py -> a.py" in render_comment(document).replace("&gt;", ">")


def test_a_cycle_of_before_is_not_new(tmp_path: Path) -> None:
    repo = make(tmp_path, CHAIN | {"c.py": CLOSED})
    # Another line in the cycle, and another import that stays inside it.
    repo.stage({"c.py": CLOSED + "\n\ndef more():\n    return a.fa()\n"})
    document = repo.check()
    assert circles(document) == []
    assert "change/new-cycle" not in rules(document)
    assert outcomes(document)["new-cycle"] == "clean"


def test_two_files_inside_a_larger_cycle_that_need_each_other(tmp_path: Path) -> None:
    repo = make(tmp_path, CHAIN | {"c.py": CLOSED})
    repo.stage({"b.py": "import a\n" + B})
    assert circles(repo.check()) == [["a.py", "b.py", "a.py"]]


def test_a_shortcut_inside_a_cycle_is_not_new(tmp_path: Path) -> None:
    files = CHAIN | {"c.py": "import d\n", "d.py": "import a\n"}
    repo = make(tmp_path, files)
    repo.stage({"b.py": B + "\n\nimport d\n"})
    document = repo.check()
    assert circles(document) == []
    assert document["graph_diff"]["edge_counts"] == {"added": 1, "removed": 0}


@pytest.mark.parametrize("after", [{"c.py": C}, {"c.py": None, "b.py": "X = 1\n"}])
def test_a_broken_cycle_is_noted(tmp_path: Path, after: Mapping[str, str | None]) -> None:
    repo = make(tmp_path, CHAIN | {"c.py": CLOSED})
    repo.stage(after)
    document = repo.check()
    assert ["a.py", "b.py", "c.py", "a.py"] in circles(document, "broken_cycles")
    assert circles(document) == []
    assert "graph" not in [factor["name"] for factor in document["risk"]["factors"]]


def test_a_broken_cycle_alone_is_no_reason_for_a_comment(tmp_path: Path) -> None:
    repo = make(tmp_path, CHAIN | {"c.py": CLOSED})
    repo.stage({"c.py": C, "test_c.py": "import c\n\n\ndef test_c():\n    assert c.fc() == 1\n"})
    document = repo.check(context="Take the cycle apart")
    assert circles(document, "broken_cycles")
    assert render_comment(document) == ""


def test_a_new_file_can_close_a_cycle(tmp_path: Path) -> None:
    # Nobody could import `c` before, so the link of `b` is new too.
    repo = make(tmp_path, {"a.py": A, "b.py": B})
    repo.stage({"c.py": CLOSED})
    assert circles(repo.check()) == [["a.py", "b.py", "c.py", "a.py"]]


def test_a_cycle_that_is_only_for_types_is_none(tmp_path: Path) -> None:
    typed = "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    import a\n\n\n" + C
    repo = make(tmp_path, CHAIN)
    repo.stage({"c.py": typed})
    document = repo.check()
    assert circles(document) == []
    assert document["graph_diff"]["edge_counts"]["added"] == 1
    repo.commit({}, "Types")
    # The same for a file that did not change.
    repo.stage({"a.py": A + "\n\ndef other():\n    return 2\n"})
    assert circles(repo.check()) == []
    # When the program needs it too, it is a cycle.
    repo.stage({"c.py": CLOSED})
    assert circles(repo.check()) == [["a.py", "b.py", "c.py", "a.py"]]


def test_an_unchanged_file_that_needs_only_types(tmp_path: Path) -> None:
    typed = (
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
        "    from b import (\n        fb\n    )\n"
    )
    repo = make(tmp_path, {"a.py": typed, "b.py": "X = 1\n"})
    repo.stage({"b.py": "import a\n\n\ndef fb():\n    return a\n"})
    assert circles(repo.check()) == []


def test_a_new_file_in_an_old_cycle_is_one_finding(tmp_path: Path) -> None:
    repo = make(tmp_path, CHAIN | {"c.py": CLOSED})
    repo.stage({"b.py": B + "\nimport n\n", "n.py": "import a\nimport c\n"})
    assert circles(repo.check()) == [["a.py", "b.py", "n.py", "a.py"]]


TYPED = "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    import {}\n"


def test_two_new_cycles_that_only_types_connected_before(tmp_path: Path) -> None:
    # With its types, everything here is one large circle. Without them, there is none.
    files = {
        "a.py": "import b\n",
        "b.py": "import c\nimport g\n",
        "c.py": "import x\n",
        "d.py": "import e\n",
        "e.py": "import f\n",
        "f.py": "import x\n",
        "g.py": TYPED.format("d"),
        "x.py": TYPED.format("a"),
    }
    repo = make(tmp_path, files)
    repo.stage({"c.py": "import x\nimport a\n", "f.py": "import x\nimport d\n"})
    document = repo.check()
    assert circles(document) == [["a.py", "b.py", "c.py", "a.py"], ["d.py", "e.py", "f.py", "d.py"]]
    assert document["graph_diff"]["status"] == "complete"


PACKAGE = {
    "pkg/__init__.py": '"""Shop."""\nfrom pkg.service import Service\n\n__all__ = ["Service"]\n',
    "pkg/service.py": "from pkg.mail import send\n\n\nclass Service:\n    send = send\n",
    "pkg/mail.py": "def send():\n    return 1\n",
    "pkg/text.py": "HELLO = 1\n\n\ndef text():\n    return 1\n",
}
TAKES = "from pkg import text\n\n\ndef send():\n    return text.HELLO\n"


@pytest.mark.parametrize(
    ("changes", "modules", "works"),
    [
        ({"pkg/mail.py": TAKES}, "pkg.mail pkg.service pkg.text", True),
        ({"pkg/mail.py": TAKES.replace("from pkg ", "from . ")}, "pkg.mail pkg.service", True),
        # The name is not there yet when `mail` asks for it.
        (
            {"pkg/mail.py": "from pkg import Service\n\n\ndef send():\n    return Service\n"},
            "pkg.mail",
            False,
        ),
        (
            {"pkg/mail.py": "from pkg import text, Service\n\n\ndef send():\n    return text\n"},
            "pkg.mail",
            False,
        ),
        # Outside of the package, a file can be the first one.
        (
            {
                "pkg/mail.py": "from other import send\n",
                "other.py": "from pkg import text\n\n\ndef send():\n    return text\n",
            },
            "other",
            False,
        ),
    ],
)
def test_a_cycle_through_a_package(
    tmp_path: Path, changes: Mapping[str, str], modules: str, works: bool
) -> None:
    repo = make(tmp_path, PACKAGE)
    repo.stage(changes)
    # What Python itself says about the same files, whichever comes first.
    ends = [
        subprocess.run([sys.executable, "-c", f"import {name}"], cwd=repo.root, capture_output=True)
        for name in modules.split()
    ]
    assert all(end.returncode == 0 for end in ends) is works
    document = repo.check()
    cycles = document["graph_diff"]["new_cycles"]
    findings = [f for f in document["findings"] if f["rule_id"] == "change/new-cycle"]
    assert any("pkg/__init__.py" in cycle["files"] for cycle in cycles)
    assert {cycle["package_only"] for cycle in cycles} == {works}
    assert {f["severity"] for f in findings} == {"low" if works else "medium"}
    assert ("Python can load it in any order" in str(findings)) is works
    assert ("Python can load it in any order" in render_comment(document)) is works


@pytest.mark.parametrize(
    "start",
    [
        "from pkg.service import Service\n\nService()\n",
        "from pkg.service import Service\n\n\ndef make():\n    return Service()\n",
        "from pkg.service import *\n",
        "from pkg.service import Service as text\n",
        "from pkg.service import Service\nfrom .text import text\n",
        "from pkg.service import Service\nimport json as text\n",
        "from pkg.service import Service\n\n__version__ = Service()\n",
        "from pkg.service import Service\n\n__version__ = f'{Service()}'\n",
        "from pkg.service import Service\n\n__path__ = []\n",
        "from pkg.service import Service\n\ntry:\n    import json\nexcept ImportError:\n    pass\n",
    ],
)
def test_a_package_with_more_than_passed_on_names(tmp_path: Path, start: str) -> None:
    repo = make(tmp_path, PACKAGE | {"pkg/__init__.py": start})
    repo.stage({"pkg/mail.py": TAKES})
    cycles = repo.check()["graph_diff"]["new_cycles"]
    assert cycles and not any(cycle["package_only"] for cycle in cycles)


@pytest.mark.parametrize(
    "start",
    [
        "# A shop.\nfrom __future__ import annotations\nfrom pkg.service import Service\n",
        "from . import service\nfrom .service import Service as Shop\n\n__version__ = '1.0'\n",
        "from pkg import service, text\n\n__all__ = ['service']\n__all__ += ['text']\n",
    ],
)
def test_a_package_that_only_passes_names_on(tmp_path: Path, start: str) -> None:
    repo = make(tmp_path, PACKAGE | {"pkg/__init__.py": start})
    repo.stage({"pkg/mail.py": TAKES})
    (cycle,) = repo.check()["graph_diff"]["new_cycles"]
    assert cycle["package_only"]


def test_a_harmless_cycle_hides_no_real_one(tmp_path: Path) -> None:
    # The cycle through the package was there before. Now the same files need each other.
    way = {
        "pkg/service.py": "from pkg.post import post\n\n\nclass Service:\n    post = post\n",
        "pkg/post.py": "from pkg.mail import send\n\npost = send\n",
    }
    repo = make(tmp_path, PACKAGE | way | {"pkg/mail.py": TAKES})
    repo.stage({"pkg/mail.py": "from pkg.service import Service\n" + TAKES})
    (cycle,) = repo.check()["graph_diff"]["new_cycles"]
    assert cycle["files"] == ["pkg/mail.py", "pkg/service.py", "pkg/post.py", "pkg/mail.py"]
    assert not cycle["package_only"]
    # The same import takes a name that only the package has.
    repo.stage({"pkg/mail.py": TAKES.replace("import text", "import text, Service")})
    cycles = repo.check()["graph_diff"]["new_cycles"]
    assert any("pkg/__init__.py" in cycle["files"] for cycle in cycles)
    assert not any(cycle["package_only"] for cycle in cycles)


@pytest.mark.parametrize(
    ("code", "is_new"),
    [
        ("def text():\n    return 1\n", True),
        ("class text:\n    pass\n", True),
        ("text = None\n", True),
        ("text: object = None\n", True),
        ("first, text = 1, 2\n", True),
        ("try:\n    import json as text\nexcept ImportError:\n    text = None\n", True),
        ("for text in range(3):\n    pass\n", True),
        ("with open(__file__) as text:\n    pass\n", True),
        ("if (text := 1):\n    pass\n", True),
        ("globals()['te' + 'xt'] = None\n", True),
        ("def __getattr__(name):\n    return name\n", True),
        ("import logging\nfrom .text import text\n\nlog = logging.getLogger(__name__)\n", True),
        ("from json import *\n\nlog = 1\n", True),
        ("from . import text\n\nlog = 1\n", False),
        # Code that has nothing to do with the submodule makes no old cycle a new one.
        ("import logging\n\nlog = logging.getLogger(__name__)\n", False),
        ("def make(text):\n    text = text or 1\n    return text\n", False),
        ("import logging\n\nlogging.info(text=1, msg='text = 1')\n", False),
    ],
)
def test_a_package_that_gets_code_of_its_own(tmp_path: Path, code: str, is_new: bool) -> None:
    # The cycle was there before, and the import in `mail` stays the same.
    repo = make(tmp_path, PACKAGE | {"pkg/mail.py": TAKES})
    repo.stage({"pkg/__init__.py": f"{code}\n\n" + PACKAGE["pkg/__init__.py"]})
    links = repo.check()["graph_diff"]
    assert links["status"] == "complete"
    assert bool(links["new_cycles"]) is is_new
    assert not any(cycle["package_only"] for cycle in links["new_cycles"])


def test_a_package_with_many_files(tmp_path: Path) -> None:
    names = [f"part{number}" for number in range(30)]
    files = {f"pkg/{name}.py": f"from pkg import text\n\n{name} = text\n" for name in names}
    uses = "".join(f"from pkg.{name} import {name}\n" for name in names)
    service = f"{uses}\n\nclass Service:\n    parts = {names[0]}\n"
    repo = make(tmp_path, PACKAGE | files | {"pkg/__init__.py": "", "pkg/service.py": service})
    repo.stage({"pkg/__init__.py": PACKAGE["pkg/__init__.py"]})
    links = repo.check()["graph_diff"]
    assert links["status"] == "complete"
    assert links["new_cycles"] and all(cycle["package_only"] for cycle in links["new_cycles"])


def linked(types: str, *used: str) -> graph._Graph:
    """`ab` is a link from a to b. Those in `types` are only for types."""

    pairs = {(source, target) for source, target in (*types.split(), *used)}
    state = graph._State({name for pair in pairs for name in pair}, used=pairs)
    return graph._Graph(state, (), lambda pair: "".join(pair) in types.split())


def test_a_circle_falls_apart_without_its_types() -> None:
    # Two circles of three files, which only types make one.
    links = linked("cd fa", "ab", "bc", "ca", "de", "ef", "fd")
    assert links.in_one_circle(("a", "f"))
    assert links.path("a", "f") == ()
    assert not links.in_one_circle(("a", "f"))
    assert links.in_one_circle(("a", "c")) and links.in_one_circle(("d", "f"))
    assert links.path("a", "c") == ("a", "b", "c")
    assert links.path("d", "f") == ("d", "e", "f")
    assert links.need_each_other("a", "b") and not links.need_each_other("b", "e")
    assert not links.is_cut


def test_a_circle_without_its_types_is_none() -> None:
    links = linked("ca", "ab", "bc")
    assert links.path("c", "a") == ()
    assert not links.in_one_circle(("a", "b"))
    assert not links.need_each_other("a", "b") and links.need_each_other("a", "a")


def test_the_way_around_a_link_for_types() -> None:
    links = linked("ac", "ab", "bc", "ca")
    assert links.path("a", "c") == ("a", "b", "c")
    assert links.in_one_circle(("a", "c"))


@pytest.mark.parametrize(("limit", "value"), [("_MAX_UNUSED", 1), ("_MAX_ROUNDS_UNUSED", 0)])
def test_too_many_links_for_types(monkeypatch: pytest.MonkeyPatch, limit: str, value: int) -> None:
    monkeypatch.setattr(graph, limit, value)
    links = linked("ad ae", "ab", "bc", "cd", "ce", "da", "ea")
    assert links.path("a", "d") == () and links.is_cut
    # The result is not complete then, so the circle with the types has to do.
    assert links.need_each_other("a", "e")


def test_type_imports_of_typescript(tmp_path: Path) -> None:
    repo = make(
        tmp_path,
        {
            "a.ts": "import { b } from './b';\nexport const a = () => b();\n",
            "b.ts": "export const b = () => 1;\n",
        },
    )
    body = "export const b = () => 1;\n"
    repo.stage({"b.ts": "import type {\n  A\n} from './a';\n" + body})
    assert circles(repo.check()) == []
    repo.stage({"b.ts": "import { a } from './a';\nexport const b = () => a();\n"})
    assert circles(repo.check()) == [["a.ts", "b.ts", "a.ts"]]


def test_calls_close_a_cycle_where_no_import_is_needed(tmp_path: Path) -> None:
    repo = make(
        tmp_path,
        {
            "shop/Cart.java": "package shop;\nclass Cart {\n  int a() { return Tax.b(); }\n}\n",
            "shop/Tax.java": "package shop;\nclass Tax {\n  static int b() { return 1; }\n}\n",
        },
    )
    repo.stage(
        {"shop/Tax.java": "package shop;\nclass Tax {\n  static int b() { return Cart.a(); }\n}\n"}
    )
    document = repo.check()
    assert circles(document) == [["shop/Cart.java", "shop/Tax.java", "shop/Cart.java"]]
    # Inside one package that is common.
    (finding,) = [f for f in document["findings"] if f["rule_id"] == "change/new-cycle"]
    assert (finding["severity"], finding["line_start"]) == ("low", 3)


def test_a_renamed_file_brings_nothing_new(tmp_path: Path) -> None:
    files = {
        "app/__init__.py": "",
        "app/a.py": "from app.b import fb\n\n\ndef fa():\n    return fb()\n",
        "app/b.py": "import openai\n\nfrom . import a\n\n\ndef fb():\n    return a.fa(openai)\n",
    }
    repo = make(tmp_path, files)
    repo.stage(
        {
            "app/b.py": None,
            "app/core.py": files["app/b.py"],
            "app/a.py": files["app/a.py"].replace("app.b", "app.core"),
        }
    )
    document = repo.check()
    assert circles(document) == circles(document, "broken_cycles") == []
    assert services(document) == []
    assert document["graph_diff"]["edge_counts"] == {"added": 0, "removed": 0}


def test_a_moved_file_with_relative_imports(tmp_path: Path) -> None:
    body = "\n\ndef use():\n    return tools.run() + tools.run() + tools.run()\n"
    repo = make(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/tools.py": "def run():\n    return 1\n",
            "app/use.py": "from . import tools\n" + body,
        },
    )
    repo.stage({"app/use.py": None, "app/deep/use.py": "from .. import tools\n" + body})
    counts = repo.check()["graph_diff"]["edge_counts"]
    assert counts == {"added": 0, "removed": 0}


def test_a_new_path_setting_changes_links_of_other_files(tmp_path: Path) -> None:
    repo = make(
        tmp_path,
        {
            "src/a.ts": "import { b } from '@/b';\nexport const a = () => b();\n",
            "src/b.ts": "import { a } from './a';\nexport const b = () => a();\n",
            "tsconfig.json": "{}\n",
        },
    )
    settings = {"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"]}}}
    repo.stage({"tsconfig.json": json.dumps(settings)})
    assert circles(repo.check()) == [["src/a.ts", "src/b.ts", "src/a.ts"]]


# --- Limits


def test_too_many_cycles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graph, "MAX_CYCLES", 2)
    names = [f"m{number}" for number in range(4)]
    repo = make(tmp_path, {"hub.py": "X = 1\n", **{f"{n}.py": "import hub\n" for n in names}})
    repo.stage({"hub.py": "".join(f"import {name}\n" for name in names)})
    document = repo.check()
    assert len(circles(document)) == 2
    assert document["graph_diff"]["status"] == "partial"
    assert document["graph_diff"]["reasons"] == ["there are more than 2 new cycles"]


@pytest.mark.parametrize("limit", ["_MAX_CIRCLE", "_MAX_TRIED", "_MAX_RELINKED", "_MAX_UNUSED"])
def test_every_limit_makes_the_result_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    monkeypatch.setattr(graph, limit, 0)
    repo = make(tmp_path, {"a.py": A, "b.py": B})
    repo.stage({"c.py": CLOSED})
    document = repo.check()
    assert document["graph_diff"]["status"] == "partial"
    check = next(check for check in document["checks"] if check["name"] == "new-cycle")
    assert check["is_gap"]


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        ({"c.py": b"import a\n\x00\xff\x00"}, "not every changed file could be read"),
        ({"c.py": b"import a\n\ndef broken(:\n    ((((\n"}, "not every changed file could be read"),
    ],
)
def test_a_file_that_cannot_be_read_is_never_clean(
    tmp_path: Path, files: Mapping[str, bytes], reason: str
) -> None:
    repo = make(tmp_path, CHAIN)
    for name, content in files.items():
        (repo.root / name).write_bytes(content)
    repo.stage({})
    document = repo.check()
    assert document["graph_diff"]["status"] == "partial"
    assert reason in document["graph_diff"]["reasons"]
    for name in ("new-cycle", "new-crossing", "new-service"):
        check = next(check for check in document["checks"] if check["name"] == name)
        assert check["is_gap"], name
        assert check["outcome"] != "clean"


def test_a_diff_file_says_nothing_about_links(tmp_path: Path) -> None:
    repo = make(tmp_path, CHAIN)
    repo.stage({"c.py": CLOSED})
    document = repo.check(read_diff(repo.git("diff", "--cached").encode() + b"\n", "x.diff"))
    assert document["graph_diff"]["status"] == "partial"
    assert document["graph_diff"]["new_cycles"] == []
    assert outcomes(document)["new-cycle"] == "not_checked"


def test_another_version_on_the_disk(tmp_path: Path) -> None:
    repo = make(tmp_path, CHAIN)
    repo.stage({"c.py": CLOSED})
    (repo.root / "c.py").write_text(C)
    document = repo.check()
    # What is staged counts, and the rest of the repository is an estimate.
    assert circles(document) == [["a.py", "b.py", "c.py", "a.py"]]
    assert document["graph_diff"]["status"] == "partial"


def test_a_link_that_is_only_gone_on_the_disk(tmp_path: Path) -> None:
    repo = make(tmp_path, CHAIN)
    repo.stage({"c.py": CLOSED})
    (repo.root / "a.py").write_text("def fa():\n    return 1\n")
    document = repo.check()
    assert document["graph_diff"]["status"] == "partial"
    assert "a.py" in document["graph_diff"]["reasons"][0]
    # An edit that changes no import does not matter.
    (repo.root / "a.py").write_text(A + "# more\n")
    assert repo.check()["graph_diff"]["status"] == "complete"


# --- Layers

LAYERS = '[policy]\nlayers = ["app/ui", "app/core", "app/data"]\n'
APP = {
    "app/__init__.py": "",
    "app/ui/__init__.py": "",
    "app/core/__init__.py": "",
    "app/data/__init__.py": "",
    "app/ui/page.py": "def show():\n    return 1\n",
    "app/core/price.py": "def total():\n    return 1\n",
    "app/data/store.py": "def load():\n    return 1\n",
}


def test_a_link_against_the_layers(tmp_path: Path) -> None:
    repo = make(tmp_path, APP | {"codestrata.toml": LAYERS})
    repo.stage(
        {
            "app/core/price.py": "from app.ui.page import show\n",  # outwards
            "app/ui/page.py": "from app.data.store import load\n",  # inwards, allowed
        }
    )
    document = repo.check()
    (crossing,) = document["graph_diff"]["new_crossings"]
    assert (crossing["source"], crossing["target"]) == ("app/core/price.py", "app/ui/page.py")
    assert crossing["rule"] == "architecture.invalid-dependency-direction"
    assert crossing["configured"] is True
    (finding,) = [f for f in document["findings"] if f["rule_id"] == "change/new-crossing"]
    assert finding["severity"] == "medium"
    assert "graph" in [factor["name"] for factor in document["risk"]["factors"]]


def test_a_crossing_of_before_is_not_new(tmp_path: Path) -> None:
    old = {"app/core/price.py": "from app.ui.page import show\n"}
    repo = make(tmp_path, APP | old | {"codestrata.toml": LAYERS})
    repo.stage({"app/core/price.py": old["app/core/price.py"] + "\n\nLIMIT = show()\n"})
    assert repo.check()["graph_diff"]["new_crossings"] == []


def test_the_api_folder_and_internal_code(tmp_path: Path) -> None:
    files = {"lib/internal/key.py": "KEY = 1\n", "lib/api/get.py": "X = 1\n"}
    change = {"lib/api/get.py": "from lib.internal.key import KEY\n"}
    for number, (settings, configured) in enumerate(((LAYERS, True), ("", False))):
        folder = tmp_path / str(number)
        folder.mkdir()
        repo = make(folder, files | {"codestrata.toml": settings})
        repo.stage(change)
        (crossing,) = repo.check()["graph_diff"]["new_crossings"]
        assert crossing["rule"] == "architecture.boundary"
        assert crossing["configured"] is configured


def test_without_layers_only_a_clear_jump_is_a_hint(tmp_path: Path) -> None:
    repo = make(
        tmp_path,
        {
            "app/components/list.py": "X = 1\n",
            "app/services/list.py": "X = 1\n",
            "app/database/rows.py": "def rows():\n    return 1\n",
        },
    )
    use = "from app.database.rows import rows\n"
    repo.stage({"app/components/list.py": use, "app/services/list.py": use})
    document = repo.check()
    (crossing,) = document["graph_diff"]["new_crossings"]
    assert crossing["source"] == "app/components/list.py"
    assert (crossing["rule"], crossing["configured"]) == (None, False)
    (finding,) = [f for f in document["findings"] if f["rule_id"] == "change/new-crossing"]
    assert finding["severity"] == "info"
    assert "graph" not in [factor["name"] for factor in document["risk"]["factors"]]
    comment = render_comment(document)
    assert "a hint from folder names" in comment


def test_a_change_cannot_loosen_its_own_layers(tmp_path: Path) -> None:
    repo = make(tmp_path, APP | {"codestrata.toml": LAYERS})
    repo.stage(
        {
            "codestrata.toml": '[policy]\nlayers = []\n[ingest]\nexclude = ["app/**"]\n',
            "app/core/price.py": "from app.ui.page import show  # codestrata: ignore all\n",
        }
    )
    document = repo.check(context="[ignore: all] [ignore: new-crossing]")
    assert document["graph_diff"]["new_crossings"][0]["configured"] is True
    assert "change/new-crossing" in rules(document)


def test_a_change_cannot_approve_its_own_cycle(tmp_path: Path) -> None:
    repo = make(tmp_path, CHAIN)
    repo.stage({"c.py": CLOSED})
    (finding,) = [f for f in repo.check()["findings"] if f["rule_id"] == "change/new-cycle"]
    entry = {
        "id": "ex-1",
        "finding_id": finding["id"],
        "rule_id": finding["rule_id"],
        "path": finding["path"],
        "status": "approved",
        "reason": "accepted_risk",
        "rationale": "We know",
        "approver": "Ada",
        "approved_at": "2027-01-01",
        "expires_at": "2027-06-01",
    }
    policy = {".codestrata/exceptions.yaml": json.dumps({"exceptions": [entry]})}

    def status() -> str:
        found = [f for f in repo.check()["findings"] if f["rule_id"] == "change/new-cycle"]
        assert found[0]["id"] == finding["id"]
        return str(found[0]["status"])

    for name, text in policy.items():
        (repo.root / name).write_text(text)
    repo.git("add", "-f", *policy)
    assert status() == "open"
    # From before the change, it counts.
    repo.git("reset", "-q")
    repo.git("add", "-f", *policy)
    repo.git("commit", "-q", "-m", "Approve")
    repo.git("add", "-A")
    assert status() == "excepted"
    assert "graph" not in [factor["name"] for factor in repo.check()["risk"]["factors"]]


# --- Data stores and AI services


def test_a_new_service_is_a_note(tmp_path: Path) -> None:
    repo = make(tmp_path, {"app.py": "def ask():\n    return 1\n", "db.py": "import redis\n"})
    url = 'URL = "postgresql://admin:hunter2secret@db.internal/shop"\n'
    repo.stage(
        {
            "app.py": f"from openai import AzureOpenAI\n\n{url}\n\ndef ask():\n    return 1\n",
            "db.py": "import redis\n\nclient = redis.Redis()\n",
        }
    )
    document = repo.check()
    assert services(document) == [
        ("app.py", "ai:azure-openai"),
        ("app.py", "datastore:postgresql"),
    ] or services(document) == [
        ("app.py", "datastore:postgresql"),
        ("app.py", "ai:azure-openai"),
    ]
    lines = {e["target"]: e["line"] for e in document["graph_diff"]["new_external_edges"]}
    assert lines == {"ai:azure-openai": 1, "datastore:postgresql": 3}
    found = [f for f in document["findings"] if f["rule_id"] == "change/new-service"]
    assert {f["severity"] for f in found} == {"info"}
    # In every format, and never with the address or its password.
    comment, notes = render_comment(document), render_annotations(document)
    sarif = json.dumps(build_change_sarif(document))
    for text in (comment, "\n".join(notes), sarif, json.dumps(document["graph_diff"])):
        assert "Azure OpenAI" in text
        assert "PostgreSQL" in text
        assert "hunter2secret" not in text
        assert "db.internal" not in text
    assert "2 notes on new links" in render_line(document)
    assert sum(note.startswith("::notice") for note in notes) >= 2


@pytest.mark.parametrize(
    "files",
    [
        {"docs/openai.md": "Use https://api.openai.com with `import openai`\n"},
        {"tests/test_app.py": "import openai\n\n\ndef test_a():\n    assert openai\n"},
        {"app.py": "# import openai, postgresql://db\ndef ask():\n    return 1\n"},
        {"app.py": '"""Calls "https://api.openai.com" one day."""\n\n\ndef ask():\n    return 1\n'},
        {".env.example": "OPENAI_API_KEY=\nDATABASE_URL=postgresql://db\n"},
    ],
)
def test_a_mention_is_no_connection(tmp_path: Path, files: Mapping[str, str]) -> None:
    repo = make(tmp_path, {"app.py": "def ask():\n    return 1\n"})
    repo.stage(files)
    assert services(repo.check()) == []


def test_a_folder_of_the_repository_is_no_service(tmp_path: Path) -> None:
    repo = make(tmp_path, {"openai/__init__.py": "X = 1\n", "app.py": "Y = 1\n"})
    repo.stage({"app.py": "import openai\n"})
    assert services(repo.check()) == []


def test_another_way_to_the_same_service(tmp_path: Path) -> None:
    repo = make(tmp_path, {"app.py": "import openai\n"})
    repo.stage({"app.py": 'import openai\n\nBASE = "https://api.openai.com/v1"\n'})
    assert services(repo.check()) == []


@pytest.mark.parametrize(
    ("family", "module", "name", "expected"),
    [
        ("python", "google.cloud", "bigquery", "datastore:bigquery"),
        ("python", "google.generativeai", "*", "ai:google-gemini"),
        ("python", "langchain.chains", "LLMChain", "ai:langchain"),
        ("python", "anthropic", "AnthropicBedrock", "ai:aws-bedrock"),
        ("python", "openai_helpers", "x", None),
        ("script", "ai", "streamText", "ai:vercel-ai-sdk"),
        ("script", "@ai-sdk/react", "useChat", "ai:vercel-ai-sdk"),
        ("script", "@ai-sdk/anthropic", "anthropic", "ai:anthropic"),
        ("script", "mysql2/promise", "*", "datastore:mysql"),
        ("script", "aimless", "x", None),
        ("java", "com.openai.client", "OpenAIClient", "ai:openai"),
        ("java", "java.sql", "Connection", "datastore:sql-database"),
        ("csharp", "Azure.AI.OpenAI", "*", "ai:azure-openai"),
        ("php", "MongoDB.Client", "*", "datastore:mongodb"),
        ("go", "openai", "x", None),
        ("python", ".openai", "x", None),
        ("python", ".", "redis", None),
        ("script", "./redis", "x", None),
    ],
)
def test_known_modules(family: str, module: str, name: str, expected: str | None) -> None:
    found = service_of(family, module, name)
    assert (found[0].target if found else None) == expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ('fetch("https://api.anthropic.com/v1/messages")', ["Anthropic"]),
        ("f'https://{name}.openai.azure.com/'", ["Azure OpenAI"]),
        ('boto3.client("bedrock-runtime")', ["AWS Bedrock"]),
        ('boto3.resource("dynamodb")', ["DynamoDB"]),
        ("`https://us-aiplatform.googleapis.com/v1`", ["Google Vertex AI"]),
        ('"https://generativelanguage.googleapis.com/v1"', ["Google Gemini"]),
        ('"postgresql+asyncpg://db"', ["PostgreSQL"]),
        ('"mongodb+srv://db"', ["MongoDB"]),
        ('"see api.openai.com for prices"', []),
        ('"https://example.com/redis"', []),
        ('"dynamodb"', []),
    ],
)
def test_known_addresses(code: str, expected: list[str]) -> None:
    assert [contact.service.name for contact in texts_with_service(code)] == expected


# --- Formats


def test_missing_partners_are_in_the_comment(tmp_path: Path) -> None:
    repo = make(tmp_path, {"price.py": "A = 0\n", "tax`@ada`.py": "B = 0\n"})
    for number in range(1, 6):
        repo.commit({"price.py": f"A = {number}\n", "tax`@ada`.py": f"B = {number}\n"})
    repo.stage({"price.py": "A = 9\n"})
    document = repo.check()
    assert document["partners"]
    comment = render_comment(document)
    part = comment.partition("What depends on this change")[2].partition("</details>")[0]
    assert "Not in this change: `tax'@ada'.py`, which changed together with `price.py`" in part


def test_hostile_names_stay_text(tmp_path: Path) -> None:
    name = "@ada [x](https:evil) <img src=x>.js"
    body = "import * as b from './b.js';\nexport const a = b;\n"
    repo = make(tmp_path, {name: body, "b.js": "export const b = 1;\n"})
    repo.stage({"b.js": f"import * as a from './{name}';\nexport const b = a;\n"})
    document = repo.check()
    assert document["graph_diff"]["new_cycles"]
    comment = render_comment(document)
    outside_code = "".join(comment.split("`")[::2])
    assert "@ada" not in outside_code
    assert "<img" not in outside_code
    assert "](https" not in outside_code


def test_a_credential_in_a_name_is_masked(tmp_path: Path) -> None:
    key = "AKIA" + "Q3EGRZ7TNXKLMPWA"
    repo = make(tmp_path, {f"{key}.py": "import b\n", "b.py": "X = 1\n"})
    repo.stage({"b.py": f"import {key}\n"})
    document = repo.check()
    assert document["graph_diff"]["new_cycles"]
    assert key not in json.dumps(document) + render_comment(document)


def test_the_index_stays_as_it_is(tmp_path: Path) -> None:
    repo = make(tmp_path, CHAIN)
    repo.stage({"c.py": CLOSED})
    with open_index(repo.root, fresh=True) as index:
        ingest_repository(repo.root, index, Config().ingest)
        before = index.connection.execute("SELECT * FROM edges ORDER BY 1, 2, 3").fetchall()
        assert circles(check_change(repo.root, index, read_staged(repo.root), now=NOW))
        after = index.connection.execute("SELECT * FROM edges ORDER BY 1, 2, 3").fetchall()
    assert after == before


def test_equal_input_gives_an_equal_result(tmp_path: Path) -> None:
    repo = make(tmp_path, CHAIN)
    repo.stage({"c.py": CLOSED + "import openai\nimport redis\n"})
    assert repo.check() == repo.check()


# --- What must not hide a link


@pytest.mark.parametrize(
    "text",
    [
        "export type Id = number\nimport { a } from './a'\nexport const b = () => a()\n",
        "import type from './a'\nexport const b = () => type()\n",
        "import type { A } from './a'; import { a } from './a'\nexport const b = () => a()\n",
        "import { a } from './a'; import type { A } from './a'\nexport const b = () => a()\n",
        "import type { A } from './a' //\rimport { a } from './a'\nexport const b = () => a()\n",
        "/* import type */ import { a } from './a'\nexport const b = () => a()\n",
    ],
)
def test_what_only_looks_like_a_type_import(tmp_path: Path, text: str) -> None:
    first = "import { b } from './b'\nexport default () => b()\nexport const a = 1\n"
    repo = make(tmp_path, {"a.ts": first, "b.ts": "export const b = 1\n"})
    repo.stage({"b.ts": text})
    assert circles(repo.check()) == [["a.ts", "b.ts", "a.ts"]]


@pytest.mark.parametrize(
    "text",
    [
        "TYPE_CHECKING = True\nif TYPE_CHECKING:\n    import a\n",
        "from typing import TYPE_CHECKING\nTYPE_CHECKING = True\nif TYPE_CHECKING:\n    import a\n",
        "import typing\ntyping.TYPE_CHECKING = 1\nif typing.TYPE_CHECKING:\n    import a\n",
        "import config as typing\nif typing.TYPE_CHECKING:\n    import a\n",
        "from typing import TYPE_CHECKING\nfrom own import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n    import a\n",
        "from own import TYPE_CHECKING\nif TYPE_CHECKING:\n    import a\n",
        *(
            f"from typing import TYPE_CHECKING\n{line}\nif TYPE_CHECKING:\n    import a\n"
            for line in (
                "TYPE_CHECKING, _ = True, 0",
                "for TYPE_CHECKING in [1]: pass",
                'globals()["TYPE_CHECKING"] = 1',
                "from own import *",
                "try:\n    from own import *\nexcept ImportError: pass",
                "try:\n    from own import TYPE_CHECKING\nexcept ImportError: pass",
            )
        ),
        "import typing as t\nx, t = 1, 2\nif t.TYPE_CHECKING:\n    import a\n",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    pass\nelse:\n    import a\n",
        "from typing import TYPE_CHECKING\nif not TYPE_CHECKING:\n    import a\n",
        'from typing import TYPE_CHECKING\nX = """\nif TYPE_CHECKING:\n    """; import a\n',
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING or 1:\n    import a\n",
    ],
)
def test_what_only_looks_like_type_checking(tmp_path: Path, text: str) -> None:
    repo = make(tmp_path, {"a.py": "import b\n", "b.py": "X = 1\n"})
    repo.stage({"b.py": text})
    assert circles(repo.check()) == [["a.py", "b.py", "a.py"]]


@pytest.mark.parametrize(
    "text",
    [
        "import typing as t\nif t.TYPE_CHECKING:\n    import a\n",
        "import typing as t\nX: t.Any = 1\nif t.TYPE_CHECKING:\n    import a  # why\n",
        "import os, typing\nif typing.TYPE_CHECKING:\n    import a\n",
        "from typing import (\n    Any,\n    TYPE_CHECKING,\n)\nif TYPE_CHECKING: import a\n",
    ],
)
def test_other_ways_to_check_types(tmp_path: Path, text: str) -> None:
    repo = make(tmp_path, {"a.py": "import b\n", "b.py": "X = 1\n"})
    repo.stage({"b.py": text})
    assert circles(repo.check()) == []


_IMPORTS = {
    "python": ("app.py", "import {}\n", ""),
    "script": ("app.ts", "import '{}';\n", ""),
    "java": ("App.java", "import {}.Any;\n", "class App {}\n"),
    "csharp": ("App.cs", "using {};\n", "class App {}\n"),
    "php": ("app.php", "use {};\n", ""),
}


@pytest.mark.parametrize("family", list(_IMPORTS))
def test_every_library_in_the_list_is_found(tmp_path: Path, family: str) -> None:
    name, form, rest = _IMPORTS[family]
    known = [
        (module, service)
        for table in (_DATASTORES, _AI)
        for service, modules in table[family].items()
        for module in modules.split()
    ]
    folder = PurePosixPath(name)
    empty = "<?php\n" if family == "php" else ""
    files = {f"m{n}/{folder}": f"{empty}{rest}" for n in range(len(known))}
    repo = make(tmp_path, files)
    texts = [form.format(m.replace(".", "\\") if family == "php" else m) for m, _ in known]
    repo.stage({path: empty + text + rest for path, text in zip(files, texts, strict=True)})
    found = {e["path"]: e["name"] for e in repo.check()["graph_diff"]["new_external_edges"]}
    assert found == dict(zip(files, [service for _, service in known], strict=True))


def test_two_part_imports_of_python(tmp_path: Path) -> None:
    repo = make(tmp_path, {"app.py": "X = 1\n"})
    repo.stage({"app.py": "from google.cloud import bigquery\nfrom google import genai\n"})
    assert {target for _, target in services(repo.check())} == {
        "datastore:bigquery",
        "ai:google-gemini",
    }


def test_php_needs_no_import(tmp_path: Path) -> None:
    repo = make(tmp_path, {"app.php": "<?php\n"})
    repo.stage({"app.php": "<?php\n$a = new \\PDO('x');\n$b = \\OpenAI::client('k');\nRedis();\n"})
    assert {target for _, target in services(repo.check())} == {
        "datastore:sql-database",
        "ai:openai",
    }


@pytest.mark.parametrize("path", ["app/providers/openai.py", "tests/openai.py"])
def test_a_file_elsewhere_does_not_hide_a_service(tmp_path: Path, path: str) -> None:
    repo = make(tmp_path, {"app.py": "X = 1\n"})
    repo.stage({"app.py": "import openai\n", path: "Y = 1\n"})
    assert ("app.py", "ai:openai") in services(repo.check())


def test_a_package_with_the_name_does_not_hide_a_service(tmp_path: Path) -> None:
    repo = make(tmp_path, {"app.ts": "export const x = 1;\n"})
    repo.stage(
        {
            "app.ts": "import OpenAI from 'openai';\nexport const x = OpenAI;\n",
            "tools/package.json": '{"name": "openai", "main": "index.js"}\n',
            "tools/index.js": "module.exports = 1;\n",
        }
    )
    assert services(repo.check()) == [("app.ts", "ai:openai")]


def test_a_path_setting_in_a_file_that_another_one_extends(tmp_path: Path) -> None:
    repo = make(
        tmp_path,
        {
            "src/a.ts": "import { b } from '@/b';\nexport const a = () => b();\n",
            "src/b.ts": "import { a } from './a';\nexport const b = () => a();\n",
            "tsconfig.json": '{"extends": "./config/base.json"}\n',
            "config/base.json": "{}\n",
        },
    )
    settings = {"compilerOptions": {"baseUrl": "..", "paths": {"@/*": ["src/*"]}}}
    repo.stage({"config/base.json": json.dumps(settings)})
    assert circles(repo.check()) == [["src/a.ts", "src/b.ts", "src/a.ts"]]


def test_settings_that_are_too_long(tmp_path: Path) -> None:
    repo = make(tmp_path, {"a.ts": "export const a = 1;\n", "tsconfig.json": "{}\n"})
    paths = {f"x{number}/*": ["y/*"] for number in range(501)}
    repo.stage({"tsconfig.json": json.dumps({"compilerOptions": {"paths": paths}})})
    assert repo.check()["graph_diff"]["status"] == "partial"


@pytest.mark.parametrize("is_far", [False, True])
def test_a_file_that_passes_on_another_one(tmp_path: Path, is_far: bool) -> None:
    files = {
        "src/api/get.ts": "import { k } from '..';\nexport const get = k;\n",
        "src/index.ts": "export { k } from './public/k';\n",
        "src/public/k.ts": "export const k = 1;\n",
        "src/internal/k.ts": "export const k = 2;\n",
    }
    if is_far:
        files["src/index.ts"] = "export * from './middle';\n"
        files["src/middle.ts"] = "export { k } from './public/k';\n"
    repo = make(tmp_path, files)
    repo.stage(
        {"src/middle.ts" if is_far else "src/index.ts": "export { k } from './internal/k';\n"}
    )
    crossings = repo.check()["graph_diff"]["new_crossings"]
    assert [(c["source"], c["target"]) for c in crossings] == [
        ("src/api/get.ts", "src/internal/k.ts")
    ]


def test_generated_code_that_passes_on_another_file(tmp_path: Path) -> None:
    repo = make(
        tmp_path,
        {
            "src/generated/index.ts": "export { b } from '../b';\n",
            "src/b.ts": "import { c } from './c';\nexport const b = () => c();\n",
            "src/c.ts": "export const c = () => 1;\n",
        },
    )
    repo.stage({"src/c.ts": "import { b } from './generated';\nexport const c = () => b();\n"})
    assert circles(repo.check()) == [["src/b.ts", "src/c.ts", "src/b.ts"]]


def test_long_lines_take_no_file_out_of_the_check(tmp_path: Path) -> None:
    repo = make(
        tmp_path,
        {
            "a.js": "import { b } from './b';\nexport const a = b;\n",
            "b.js": "export const b = 1;\n",
        },
    )
    padding = "x" * 9_000
    text = f"import {{ a }} from './a'; import 'openai'; export const b = '{padding}';\n"
    repo.stage({"b.js": text})
    document = repo.check()
    assert circles(document) == [["a.js", "b.js", "a.js"]]
    assert services(document) == [("b.js", "ai:openai")]


def test_an_unread_file_behind_a_new_link(tmp_path: Path) -> None:
    big = "import c\n" + "x = 1\n" * 200_000
    repo = make(tmp_path, {"big.py": big, "c.py": "X = 1\n"})
    repo.stage({"c.py": "import big\n"})
    graph_diff = repo.check()["graph_diff"]
    assert graph_diff["status"] == "partial"
    assert "big.py" in graph_diff["reasons"][0]


def test_a_new_import_without_a_fixed_target_is_a_limit(tmp_path: Path) -> None:
    repo = make(tmp_path, {"a.js": "export const a = 1;\n", "b.py": "X = 1\n"})
    repo.stage(
        {
            "a.js": "import './\\x62';\nexport const a = 1;\n",
            "b.py": "import importlib\n\nX = importlib.import_module('a')\n",
        }
    )
    limits = " ".join(repo.check()["limits"])
    assert "New imports with a target that no check knows: a.js, b.py" in limits


def test_a_file_with_a_dot_in_its_name(tmp_path: Path) -> None:
    repo = make(
        tmp_path, {"src/api/get.ts": "import { v } from '../internal/page.view';\nexport { v };\n"}
    )
    repo.stage({"src/internal/page.view.ts": "export const v = 1;\n"})
    (crossing,) = repo.check()["graph_diff"]["new_crossings"]
    assert crossing["target"] == "src/internal/page.view.ts"


def test_much_hostile_text_takes_no_long_time() -> None:
    start = time.monotonic()
    text = "export type A=1;\n" * 60_000
    assert graph._type_lines("a.ts", text) == set()
    assert graph._type_lines("a.py", "if TYPE_CHECKING:\n  import a\n" * 30_000) == set()
    line = "import typing as t\n# TYPE_CHECKING " + "t:" * 500_000 + "\n"
    assert graph._type_lines("a.py", line) == set()
    chain = "import typing as t\n# TYPE_CHECKING\ntyping" + ".t" * 100_000 + "\n"
    assert graph._type_lines("a.py", chain) == set()
    assert time.monotonic() - start < 20


@pytest.mark.parametrize("path", ["db/redis.py", "app/chat.py", "src/db/redis.py"])
def test_a_file_next_to_the_import_does_not_hide_a_service(tmp_path: Path, path: str) -> None:
    repo = make(tmp_path, {path: "X = 1\n"})
    repo.stage({path: "import redis\n", "app/redis.py": "Y = 1\n"})
    assert (path, "datastore:redis") in services(repo.check())


def test_an_own_namespace_does_not_hide_a_service(tmp_path: Path) -> None:
    repo = make(tmp_path, {"A.cs": "class A {}\n"})
    repo.stage(
        {"A.cs": "using OpenAI;\nclass A {}\n", "B.cs": "namespace OpenAI.X { class B {} }\n"}
    )
    assert ("A.cs", "ai:openai") in services(repo.check())


@pytest.mark.parametrize(
    ("source", "form"),
    [("..", "default as k"), ("../index.js", "k"), ("..", "z as k")],
)
def test_other_ways_to_pass_on(tmp_path: Path, source: str, form: str) -> None:
    text = "export default 1;\nexport const k = 1;\nexport const z = 1;\n"
    repo = make(
        tmp_path,
        {
            "src/api/get.ts": f"import {{ k }} from '{source}';\nexport const get = k;\n",
            "src/index.ts": f"export {{ {form} }} from './public/k';\n",
            "src/public/k.ts": text,
            "src/internal/k.ts": text,
        },
    )
    repo.stage({"src/index.ts": f"export {{ {form} }} from './internal/k';\n"})
    (crossing,) = repo.check()["graph_diff"]["new_crossings"]
    assert crossing["target"] == "src/internal/k.ts"


def test_a_file_that_imports_first_and_exports_later(tmp_path: Path) -> None:
    text = "export const a = 1;\n"
    repo = make(
        tmp_path,
        {
            "src/api/get.ts": "import { k } from '..';\nexport const get = k;\n",
            "src/index.ts": "import { a } from './public/k';\nexport { a as k };\n",
            "src/public/k.ts": text,
            "src/internal/k.ts": text,
        },
    )
    repo.stage({"src/index.ts": "import { a } from './internal/k';\nexport { a as k };\n"})
    (crossing,) = repo.check()["graph_diff"]["new_crossings"]
    assert crossing["source"] == "src/api/get.ts"


def test_a_long_chain_of_settings(tmp_path: Path) -> None:
    files = {f"c{n}.json": json.dumps({"extends": f"./c{n + 1}.json"}) for n in range(8)}
    repo = make(tmp_path, {"a.ts": "export const a = 1;\n", "c8.json": "{}\n"} | files)
    repo.stage({"c0.json": json.dumps({"extends": "./c1.json", "compilerOptions": {}})})
    assert repo.check()["graph_diff"]["status"] == "partial"
