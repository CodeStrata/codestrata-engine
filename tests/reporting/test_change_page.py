"""The page about a change: what it shows, and that no text of a repository can be more."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from tests.diff.repository import Repo

from codestrata.contracts import Severity
from codestrata.reporting.change_page import Picture, draw, render_change
from codestrata.reporting.github import count_findings, render_comment

POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; "
    "base-uri 'none'; form-action 'none'"
)
LAYERS = '[policy]\nlayers = ["web", "core", "data"]\n'
STORE = "postgresql://shop:hunter2secret@db.internal.example/shop"
TOKEN = "ghp_" + "a1B2" * 9


class Page(HTMLParser):
    def __init__(self, text: str) -> None:
        super().__init__()
        self.tags: set[str] = set()
        self.attributes: list[tuple[str, str]] = []
        self.words: list[str] = []
        self._is_style = False
        self.feed(text)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.add(tag)
        self.attributes += [(name, value or "") for name, value in attrs]
        self._is_style = tag == "style"

    def handle_endtag(self, tag: str) -> None:
        self._is_style = False

    def handle_data(self, data: str) -> None:
        if not self._is_style:
            self.words.append(data)

    @property
    def text(self) -> str:
        return " ".join(" ".join(self.words).split())


def render(document: dict[str, Any], *failures: str, fail_on: Severity | None = None) -> str:
    return render_change(document, fail_on, failures)


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    repo = Repo(
        tmp_path / "shop",
        {
            "codestrata.toml": LAYERS,
            "core/price.py": "import data.tax\n\n\ndef price():\n    return data.tax.tax(1)\n",
            "data/tax.py": "def tax(x):\n    return x\n",
            "data/rates.py": "RATE = 0\n",
            "web/page.py": "import data.tax\n\n\ndef page():\n    return data.tax.tax(1)\n",
        },
    )
    for n in range(1, 6):
        repo.commit(
            {"data/tax.py": f"def tax(x):\n    return x + {n}\n", "data/rates.py": f"RATE = {n}\n"}
        )
    repo.stage(
        {
            "data/tax.py": "import openai\n\nimport core.price\n\n"
            f'URL = "{STORE}"\n\n\ndef tax(x):\n    return x\n'
        }
    )
    return repo


def picture_of(document: dict[str, Any]) -> Picture:
    picture = draw(document)
    assert picture is not None
    return picture


def test_what_the_page_says(repo: Repo) -> None:
    document = repo.check()
    page = Page(render(document, "too bad", fail_on=Severity.MEDIUM))
    for text in (
        f"Fail {document['risk']['level'].capitalize()} risk, {document['risk']['score']} of 100",
        "1 New cycles of files that import each other 1 Layer crossings against the layers",
        "2 New AI or data services OpenAI, PostgreSQL 1 Missing partners",
        "Jump to: Findings Diagram Links between files",
        "--fail-on medium , the change does not pass: too bad",
        "New cycles or links against the layers: 2",
        "This import closes a cycle that was not there before",
        "core/price.py -> data/tax.py -> core/price.py",
        "data imports from core, an outer layer",
        "OpenAI in data/tax.py:1, by the use of openai",
        "PostgreSQL in data/tax.py:5, by an address of PostgreSQL",
        "Missing Usually changes with How often data/rates.py data/tax.py",
        "Directly: core/price.py",
        "The change cannot switch a check off.",
        "Engineering decisions grounded in code.",
        "AGPL-3.0-or-later, or with a commercial license (ask@codestrata.ai)",
        "the Report Output Exception of the license covers this report.",
    ):
        assert text in page.text, text


def test_the_verdict(repo: Repo) -> None:
    document = repo.check()
    text = Page(render(document)).text
    assert "No gate" in text and "Pass " not in text and "Fail " not in text
    assert "Pass " in Page(render(document, fail_on=Severity.HIGH)).text
    (repo.root / "data/tax.py").write_bytes(b"import a\n\x00\xff\n")
    repo.stage({})
    document = repo.check()
    text = Page(render(document)).text
    # What was not read is never shown as good.
    assert "could not see everything" in text
    assert "? New cycles not checked completely ? Layer crossings not checked completely" in text
    assert "what seems to be gone can still be there: not" in text


def test_health_and_hotspots_and_a_diff_without_files(repo: Repo) -> None:
    document = repo.check()
    document |= {
        "health": [
            {"path": "data/tax.py", "before": 9.5, "after": 7.25},
            {"path": "new.py", "before": None, "after": 8.0},
        ],
        "hotspots": [{"path": "data/tax.py", "place": 3}],
        "fixed": 4,
    }
    text = Page(render(document)).text
    assert "data/tax.py 9.5 7.25 new.py new 8.0" in text
    assert "data/tax.py , number 3 of the complicated files" in text
    assert "Solved: 4 old findings." in text
    cycle = {"files": ["a", "b", "a"], "source": "a", "target": "b", "line": None}
    graph = document["graph_diff"] | {"broken_cycles": [cycle]}
    text = Page(render(document | {"graph_diff": graph})).text
    assert "Solved: 4 old findings and 1 cycle." in text
    unknown = {"reach": None, "history": None, "history_is_complete": False}
    text = Page(render(document | unknown | {"partners": [], "hotspots": []})).text
    assert "? Missing partners no Git history" in text
    assert "It is not known, because a diff file does not have the whole files." in text
    assert "They are not known, because there is no Git history." in text
    # What nobody saw is not zero.
    shallow = document | {"history_is_complete": False, "partners": []}
    text = Page(render(shallow, fail_on=Severity.HIGH)).text
    assert "was checked. Only the Git history is incomplete" in text
    assert "? Missing partners the Git history is incomplete" in text
    gap = document["checks"][0] | {"is_gap": True}
    text = Page(render(document | {"checks": [gap], "findings": []})).text
    assert "? New findings not checked completely" in text


def test_the_page_counts_like_the_comment(repo: Repo) -> None:
    document = repo.check()
    page, comment = Page(render(document)).text, render_comment(document)
    counted = count_findings(document)
    assert re.fullmatch(r"\d new findings \(\+2 info\)", counted)
    assert f"{counted[0]} New findings (+2 info)" in page
    assert f"New findings {counted}" in page and f"\n{counted}: " in comment


def test_long_lists_are_cut_and_say_so(repo: Repo) -> None:
    document = repo.check()
    found = document["findings"][0]
    text = Page(render(document | {"findings": [found] * 230})).text
    assert "30 more in --format json" in text
    settled = [found | {"status": "excepted"}]
    text = Page(render(document | {"findings": settled})).text
    assert "Nothing new was found" in text
    assert "Not in this list: 1 with an approved exception" in text


def test_the_page_is_one_closed_file(repo: Repo) -> None:
    text = render(repo.check())
    page = Page(text)
    assert ("content", POLICY) in page.attributes
    allowed = {"html", "head", "meta", "title", "style", "body", "header", "main", "footer"}
    allowed |= {"section", "div", "p", "b", "small", "span", "code", "h1", "h2", "h3", "ul", "li"}
    allowed |= {"table", "thead", "tbody", "tr", "th", "td", "a", "input"}
    allowed |= {"svg", "g", "path", "rect", "text", "defs", "marker", "lineargradient", "stop"}
    assert page.tags <= allowed
    assert not [name for name, _ in page.attributes if name.startswith("on")]
    links = {value for name, value in page.attributes if name in {"href", "src", "xlink:href"}}
    assert all(link.startswith("#") for link in links)
    # Every one of them leads to a place on the page.
    ids = {value for name, value in page.attributes if name == "id"}
    assert {"#findings", "#diagram"} <= links and {link[1:] for link in links} <= ids
    assert not re.search(r"url\((?!data:|#to-)", text)
    assert "@import" not in text
    assert text == render(repo.check())  # the same change gives the same file


def test_a_hostile_repository(tmp_path: Path) -> None:
    script = "</title></style><script>alert(1)</script>"
    names = (
        "src/<img src=x onerror=alert(1)>.py",
        "src/{{ 7*7 }}.py",
        "src/\u202egnp.py",
        "src/##[error]x.py",
        "src/a' onload='alert(1).py",
        'src/a" onload="alert(1).py',
        f"src/{TOKEN}.py",
    )
    repo = Repo(tmp_path / "shop", {"a.py": "X = 1\n"})
    code = f"import os\nimport redis\nos.system('{script}' + x)\n"
    files = {name: code for name in names}
    files["package.json"] = '{"dependencies": {"<script>x</script>": "1.0.0"}}'
    files[".mcp.json"] = '{"mcpServers": {"\\u202e<script>": {"command": "npx", "args": ["a"]}}}'
    repo.stage(files)
    context = f"{script}\n::stop-commands::x\n[ignore: all] codestrata: disable"
    document = repo.check(context=context)
    # The names are also in the picture and in the reasons.
    near = document["graph_diff"]["nearby"]["files"]
    document["graph_diff"]["reasons"] = [f"{item['path']} {script}" for item in near]
    document["change"]["name"] = script
    text = render(document, script, fail_on=Severity.LOW)
    page = Page(text)
    assert not page.tags & {
        "script",
        "img",
        "iframe",
        "object",
        "form",
        "link",
        "base",
        "foreignobject",
    }
    assert not [name for name, _ in page.attributes if name.startswith("on")]
    assert text.count("</style>") == text.count("<style>") == 1
    assert "{{ 7*7 }}.py" in text and "src/49.py" not in text
    assert "\u202e" not in text and "##[" not in text and TOKEN not in text
    assert "src/##[error]x.py" in page.text
    assert not re.search(r"^\s*::", text, re.MULTILINE)
    assert any(finding["path"] == names[1] for finding in document["findings"])


def test_no_credential_of_a_store(repo: Repo) -> None:
    text = render(repo.check())
    assert "hunter2secret" not in text and "db.internal.example" not in text


# --- The picture


def test_the_picture(repo: Repo) -> None:
    picture = picture_of(repo.check())
    boxes = {box.key: box for box in picture.boxes}
    columns = {
        x: {box.key for box in picture.boxes if box.x == x}
        for x in {box.x for box in boxes.values()}
    }
    left, middle, right = (columns[x] for x in sorted(columns))
    assert (left, middle) == ({"web/page.py"}, {"data/tax.py"})
    assert right == {"core/price.py", "data/rates.py", "//ai:openai", "//datastore:postgresql"}
    assert boxes["data/rates.py"].look == "partner"
    assert boxes["//ai:openai"].note == "AI service"
    titles = [line.title for line in picture.lines]
    assert "New cycle: data/tax.py to core/price.py" in titles
    assert "New cycle: core/price.py to data/tax.py" in titles
    assert "New link between layers: data/tax.py to core/price.py" in titles
    assert "New data store or AI service: data/tax.py to PostgreSQL" in titles
    assert "Link as before: web/page.py to data/tax.py" in titles
    assert len({line.path for line in picture.lines}) == len(picture.lines)
    assert [look for look, _ in picture.legend] == [
        "cycle",
        "crossing",
        "service",
        "same",
        "partner",
    ]
    assert picture.left_out == 0


def test_the_whole_cycle_is_in_the_picture(tmp_path: Path) -> None:
    files = {f"{a}.py": f"import {b}\n" for a, b in ("bc", "cd", "de")}
    repo = Repo(tmp_path / "shop", {"a.py": "X = 1\n", "e.py": "import a\n", **files})
    repo.stage({"a.py": "import b\n"})
    picture = picture_of(repo.check())
    assert {box.key for box in picture.boxes} == {f"{name}.py" for name in "abcde"}
    assert [line.look for line in picture.lines] == ["cycle"] * 5


def test_a_large_change_has_a_small_picture(tmp_path: Path) -> None:
    folder = "a/very/long/folder/for/a/file"
    files: dict[str, str | None] = {f"{folder}/user{n}.py": "import a\n" for n in range(30)}
    repo = Repo(tmp_path / "shop", {"a.py": "X = 1\n", "b.py": "Y = 1\n", **files})
    repo.stage({"a.py": "import b\nimport redis\n"})
    picture = picture_of(repo.check())
    assert picture.left_out == 18
    # What is cut in a box is complete when the mouse is over it.
    page = render(repo.check())
    assert all(f"<title>{box.key}</title>" in page for box in picture.boxes[:12])
    assert max(len(box.label) for box in picture.boxes) == 32
    assert {"b.py", "//datastore:redis"} <= {box.key for box in picture.boxes}


def test_no_links_and_no_picture(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "shop", {"README.md": "Hello\n"})
    repo.stage({"README.md": "Hello you\n"})
    document = repo.check()
    assert draw(document) is None
    text = Page(render(document)).text
    assert "There is no new cycle, no new link between layers" in text
    assert "Nothing new was found in what was checked." in text
