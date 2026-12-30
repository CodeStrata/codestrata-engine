"""The map: honest colors and links, no credentials, and a page that is safe to open offline."""

import hashlib
import json
import re
from base64 import b64encode
from collections.abc import Iterable
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest
from tests.analysis.repository import history, indexed

from codestrata.analysis.dead_code import find_dead_code
from codestrata.analysis.health import assess_health
from codestrata.config import IngestConfig
from codestrata.contracts import EdgeKind, Resolution
from codestrata.reporting.topology import (
    build_topology,
    redraw,
    render_topology,
    store_name,
    write_topology,
)

FILES = {
    "src/shop/cart.py": "import src.shop.tax\nfrom src.shop.tax import Base\n\n\n"
    "class Cart(Base):\n    pass\n\n\ndef main(a):\n    a.pay()\n    return src.shop.tax.rate(a)\n",
    "src/shop/tax.py": "class Base:\n    pass\n\n\ndef rate(a):\n    return 1 if a else 2\n\n\n"
    "def _old():\n    return 1\n",
    "src/shop/pay.py": "class Till:\n    def pay(self):\n        pass\n",
    "src/shop/broken.py": "def f(:\n",
    "tests/test_cart.py": "import src.shop.cart\n",
    "README.md": "# Shop\n",
    "main.go": "package main\n",
}
TOKEN = "ghp_" + "a1B2" * 9


def modules(topology: dict[str, Any]) -> dict[str, dict[str, Any]]:
    found = {}
    pending = [topology["root"]]
    while pending:
        node = pending.pop()
        pending += node.get("children", [])
        if node["kind"] == "module":
            found[node["file"]] = node
    return found


def nodes(topology: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """All nodes by their numbers, which must differ."""

    found: dict[int, dict[str, Any]] = {}
    pending = [topology["root"]]
    while pending:
        node = pending.pop()
        pending += node.get("children", [])
        assert type(node["id"]) is int and node["id"] not in found
        found[node["id"]] = node
    return found


def paths(topology: dict[str, Any], ids: Iterable[int]) -> list[str]:
    known = nodes(topology)
    return [known[number]["file"] for number in ids]


def test_the_map_of_a_small_repository(tmp_path: Path) -> None:
    with indexed(tmp_path, FILES) as index:
        churn = dict.fromkeys(FILES, history(4)) | {"src/shop/pay.py": history(None)}
        index.replace_history(churn, {}, [], head="abc complete 1 True")
        assess_health(index)
        find_dead_code(tmp_path, index, IngestConfig())
        topology = build_topology(index, "Shop")
    found = modules(topology)
    # Only production code.
    assert set(found) == {
        *(f"src/shop/{n}.py" for n in ("broken", "cart", "pay", "tax")),
        "main.go",
    }
    assert [c["name"] for c in topology["root"]["children"]] == ["main.go", "src/shop"]
    assert (found["src/shop/tax.py"]["health"], found["src/shop/tax.py"]["band"]) == (10, "green")
    # Unknown is null, and never good.
    for path in ("src/shop/broken.py", "main.go"):
        assert (found[path]["health"], found[path]["band"], found[path]["heat"]) == (None,) * 3
    assert (found["src/shop/pay.py"]["churn"], found["src/shop/pay.py"]["heat"]) == (None, None)
    assert found["src/shop/tax.py"]["heat"] == 1
    assert [path for path in sorted(found) if not found[path]["linked"]] == [
        "main.go",
        "src/shop/broken.py",
    ]
    links = {
        (*(path[9:-3] for path in paths(topology, (e["source"], e["target"]))), e["kind"])
        for e in topology["edges"]
    }
    assert links >= {
        ("cart", "tax", "import"),
        ("cart", "tax", "call"),
        ("cart", "tax", "inherit"),
        ("cart", "pay", "possible"),
    }
    assert paths(topology, topology["entryPoints"]) == ["src/shop/cart.py"]
    assert "1 file links to src/shop/tax.py, the most used." in topology["observations"]


def test_without_a_history_no_file_is_called_calm(tmp_path: Path) -> None:
    with indexed(tmp_path, FILES) as index:
        topology = build_topology(index, "Shop")
    assert {(m["churn"], m["heat"]) for m in modules(topology).values()} == {(None, None)}
    assert "The Git history was not read, so hotspots are unknown." in topology["observations"]


def test_a_part_of_the_history_does_not_show_calm_files(tmp_path: Path) -> None:
    files_ = {"a.py": "x = 1 if y else 2\n", "b.py": "x = 1 if y else 2\n"}
    with indexed(tmp_path, files_) as index:
        churn = {"a.py": history(3), "b.py": history(0)}
        index.replace_history(churn, {}, [], head="abc partial 1 True")
        topology = build_topology(index, "a")
    found = {path: (m["churn"], m["heat"]) for path, m in modules(topology).items()}
    assert found == {"a.py": (3, 1), "b.py": (None, None)}
    assert any(o.startswith("Only a part") for o in topology["observations"])


def test_the_summary_has_the_numbers_and_the_first_files_to_look_at(tmp_path: Path) -> None:
    branches = "".join(f"    if a > {n} and b:\n        a += {n}\n" for n in range(80))
    bad = f"def f(a, b):\n{branches}    return a\n"
    files_ = {
        "bad.py": bad,
        "calm.py": "x = 1\n",
        "good.py": "def g(a):\n    return 1 if a else 2\n",
        "broken.py": "def f(:\n",
        "tests/test_a.py": bad,
    }
    with indexed(tmp_path, files_) as index:
        churn = dict.fromkeys(files_, history(2)) | {"bad.py": history(500)}
        index.replace_history(churn, {}, [], head="abc complete 1 True")
        scores = {path: item.score for path, item in assess_health(index).items()}
        topology = build_topology(index, "a")
        lines = dict(index.connection.execute("SELECT path, nloc FROM files"))
    summary = topology["summary"]
    assert scores["bad.py"] < 9.5
    # By lines, and only of production code with a score.
    known = ("bad.py", "calm.py", "good.py")
    average = sum(scores[p] * lines[p] for p in known) / sum(lines[p] for p in known)
    assert summary["avgHealth"] == round(average, 1)
    assert sum(summary["bandCounts"].values()) == 4
    assert (summary["bandCounts"]["green"], summary["bandCounts"]["unknown"]) == (2, 1)
    assert paths(topology, (item["id"] for item in summary["topWorst"])) == ["bad.py"]
    hottest = paths(topology, (item["id"] for item in summary["topHotspots"]))
    assert hottest == ["bad.py", "good.py"]
    assert summary["topHotspots"][0] == {
        "id": modules(topology)["bad.py"]["id"],
        "heat": 1,
        "health": scores["bad.py"],
        "churn": 500,
    }
    # One of the two changed too little.
    assert (summary["history"], summary["hotspotCount"]) == ("complete", 1)


def test_the_summary_does_not_turn_unknown_into_zero(tmp_path: Path) -> None:
    with indexed(tmp_path, {"main.go": "package main\n"}) as index:
        summary = build_topology(index, "a")["summary"]
    assert summary["avgHealth"] is None
    assert summary["bandCounts"] == {"red": 0, "yellow": 0, "green": 0, "unknown": 1}
    assert summary["history"] == "missing"
    assert (summary["hotspotCount"], summary["hiddenCouplingCount"]) == (None, None)
    assert summary["topHotspots"] == summary["topWorst"] == summary["hiddenCouplings"] == []


def test_a_hidden_coupling_needs_two_files_whose_links_are_known(tmp_path: Path) -> None:
    files_ = {
        "a.py": "import b\n",
        "b.py": "x = 1\n",
        "c.py": "y = 1\n",
        "broken.py": "def f(:\n",
        "tests/test_c.py": "z = 1\n",
    }
    pairs = [
        ("a.py", "b.py", 9, 1.0),  # linked
        ("a.py", "c.py", 4, 0.5),
        ("b.py", "c.py", 6, 2 / 3),
        ("a.py", "broken.py", 8, 0.9),  # the links of one are unknown
        ("a.py", "tests/test_c.py", 8, 0.9),  # not on the map
    ]
    with indexed(tmp_path, files_) as index:
        churn = dict.fromkeys(files_, history(2))
        index.replace_history(churn, {}, pairs, head="abc complete 1 True")
        topology = build_topology(index, "a")
    summary = topology["summary"]
    number = {path: node["id"] for path, node in modules(topology).items()}
    assert summary["hiddenCouplingCount"] == 2
    assert summary["hiddenCouplings"] == [
        {"source": number["b.py"], "target": number["c.py"], "sharedCommits": 6, "ratio": 0.6667},
        {"source": number["a.py"], "target": number["c.py"], "sharedCommits": 4, "ratio": 0.5},
    ]


def test_what_is_safe_to_delete_is_a_note_and_a_doubt_is_not(tmp_path: Path) -> None:
    code = "def _old():\n    return 1\n\n\ndef public():\n    return 2\n"
    with indexed(tmp_path, {"a.py": code}) as index:
        find_dead_code(tmp_path, index, IngestConfig())
        notes = modules(build_topology(index, "a"))["a.py"]["notes"]
    assert notes == ["Line 1: Nothing in this repository uses _old. It is safe to delete."]


def test_two_runs_write_the_same_bytes(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    results = []
    for _ in range(2):
        with indexed(tmp_path / "repo", FILES) as index:
            assess_health(index)
            page = write_topology(index, "Shop", None, out)
            results.append((page.read_bytes(), (out / "topology.json").read_bytes()))
    assert results[0] == results[1]
    assert json.loads(results[0][1])["system"] == "Shop"


def test_hostile_names_cannot_leave_the_data(tmp_path: Path) -> None:
    name = "</script><script>alert(1)</script><!--&\u2028/*__D3__*/__SCRIPT_HASHES__"
    with indexed(tmp_path, {"a <img src=x onerror=alert(1)>.py": "x = 1\n"}) as index:
        page = render_topology(build_topology(index, name))
    # The data, D3 and the viewer.
    assert page.count("<script") == page.count("</script>") == 3
    start = '<script type="application/json" id="data">'
    data = json.loads(page.partition(start)[2].partition("</script>")[0])
    assert data["system"] == name
    assert "alert(1)</" not in page
    assert "<img" not in page
    assert "\u2028" not in page


def test_only_the_scripts_of_the_page_may_run_and_nothing_is_loaded(tmp_path: Path) -> None:
    with indexed(tmp_path, {"a.py": "x = 1\n"}) as index:
        page = render_topology(build_topology(index, "__SCRIPT_HASHES__"))
    policy = re.search(r'http-equiv="Content-Security-Policy" content="([^"]*)"', page)
    assert policy
    scripts = re.findall(r"<script>(.*?)</script>", page, re.DOTALL)
    assert len(scripts) == 2
    hashes = [b64encode(hashlib.sha256(s.encode()).digest()).decode() for s in scripts]
    allowed = " ".join(f"'sha256-{h}'" for h in hashes)
    assert f"default-src 'none'; script-src {allowed};" in policy[1]
    assert "unsafe-eval" not in policy[1]
    body = page.partition("</head>")[2]
    assert not re.search(r"""(?:src|href)=["']?(?:https?:)?//|@import|\bfetch\(|\son\w+=""", body)
    assert "https://" not in body.replace("http://www.w3.org", "")


def test_names_with_credentials_are_masked(tmp_path: Path) -> None:
    files_ = {f"{TOKEN}/a.py": "x = 1\n", f"{TOKEN[:-1]}X/a.py": "import os\n"}
    with indexed(tmp_path, files_) as index:
        text = json.dumps(build_topology(index, f"shop {TOKEN}"))
    assert TOKEN[8:20] not in text
    # Two files stay two.
    assert len(modules(json.loads(text))) == 2


@pytest.mark.parametrize(
    ("target", "name"),
    [
        ("datastore:orders", "orders"),
        ("postgres://ada:pw1@db.local:5432/shop?password=pw2#pw3", "db.local:5432/shop"),
        ("datastore:mongodb+srv://ada:pw1@db.local/shop", "db.local/shop"),
        ("Server=db;User Id=ada;Password=pw1", "unnamed store"),
        ("postgres://ada:4711#x@db.local/shop", "unnamed store"),
        ("postgres://ada:4711?x@db.local/shop", "unnamed store"),
        ("ada:pw1@db/shop", "unnamed store"),
        ("postgres://[pw1", "unnamed store"),
        ("", "unnamed store"),
    ],
)
def test_a_data_store_has_a_logical_name(target: str, name: str) -> None:
    assert store_name(target) == name


def test_data_stores_are_on_the_map(tmp_path: Path) -> None:
    with indexed(tmp_path, {"a.py": "x = 1\n"}) as index:
        target = "datastore:postgres://ada:pw1@db.local/shop"
        index.replace_edges([("a.py", target, EdgeKind.WRITE, Resolution.EXACT)])
        topology = build_topology(index, "a")
    (edge,) = topology["edges"]
    known = nodes(topology)
    assert (known[edge["source"]]["name"], edge["kind"]) == ("a.py", "write")
    assert (known[edge["target"]]["name"], known[edge["target"]]["kind"]) == (
        "db.local/shop",
        "datastore",
    )
    assert "pw1" not in json.dumps(topology)


def test_a_store_with_the_name_of_a_file_is_another_node(tmp_path: Path) -> None:
    with indexed(tmp_path, {"a.py": "import orders\n", "orders.py": "x = 1\n"}) as index:
        store = ("a.py", "datastore:orders.py", EdgeKind.READ, Resolution.EXACT)
        module = ("a.py", "orders.py", EdgeKind.IMPORT, Resolution.EXACT)
        index.replace_edges([store, module])
        topology = build_topology(index, "a")
    known = nodes(topology)
    assert {e["kind"]: known[e["target"]]["kind"] for e in topology["edges"]} == {
        "read": "datastore",
        "import": "module",
    }


def test_no_path_is_used_as_an_id(tmp_path: Path) -> None:
    with indexed(tmp_path, FILES) as index:
        index.replace_history(dict.fromkeys(FILES, history(4)), {}, [], head="abc complete 1 True")
        assess_health(index)
        topology = build_topology(index, "Shop")
    known = nodes(topology)
    assert sorted(known) == list(range(len(known)))
    assert topology["root"]["id"] == 0
    links = topology["edges"] + topology["summary"]["hiddenCouplings"]
    ids = [link[end] for link in links for end in ("source", "target")] + topology["entryPoints"]
    ids += [item["id"] for key in ("topHotspots", "topWorst") for item in topology["summary"][key]]
    assert ids and all(type(number) is int and number in known for number in ids)
    # A folder says where it is, because a joined one has only a part of that in its name.
    folders = [node["path"] for node in known.values() if node["kind"] == "folder"]
    assert folders == ["src/shop/"]


def test_very_deep_folders(tmp_path: Path) -> None:
    # Two branches, so that the folders cannot be joined into one.
    path = "/".join("ab"[n % 2] for n in range(400))
    files_ = {f"{path}/x.py": "x = 1\n"} | {f"{path[: 4 * n + 1]}/y.py": "y" for n in range(100)}
    with indexed(tmp_path, files_) as index:
        topology = build_topology(index, "deep")
    assert len(modules(topology)) == 101
    render_topology(topology)


def test_the_viewer_shows_data_only_as_text() -> None:
    assets = files("codestrata.reporting") / "assets"
    page = (assets / "topology-viewer.html").read_text(encoding="utf-8")
    # Nothing in the viewer turns text into HTML or code, so no name can become either.
    for way in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "createContextualFragment",
        "DOMParser",
        "document.write",
        "srcdoc",
        "eval(",
        "new Function",
        "javascript://",
    ):
        assert way not in page
    assert not re.search(r"<[^>]*\son\w+\s*=|\.on[a-z]+\s*=[^=]|setAttribute\([\"']on", page)
    assert "textContent" in page


def test_the_page_has_the_logo_and_every_lens_and_filter() -> None:
    page = render_topology({"root": {}})
    assert "__ICON__" not in page
    assert "CodeStrata sphere" in page
    for label in ("Health", "Hotspots", "Language", "Red (<6)", "Entry points", "Uncertain links"):
        assert f'label: "{label}"' in page


def test_the_map_starts_without_links() -> None:
    page = render_topology({"root": {}})
    assert "kinds: new Set()," in page
    assert "isCoupled: false," in page
    assert '"aria-pressed": "false"' in page
    assert '"Hidden couplings"' in page


def test_no_marker_is_left_and_no_color_is_made_up() -> None:
    page = render_topology({"root": {}})
    assert not re.search(r"__[A-Z0-9_]+__", page)
    assets = files("codestrata.reporting") / "assets"
    viewer = (assets / "topology-viewer.html").read_text(encoding="utf-8")
    assert not re.search(r"#[0-9a-fA-F]{6}\b|rgba?\(\d", viewer)


def _brightness(color: str) -> float:
    values = [int(color[at : at + 2], 16) / 255 for at in (1, 3, 5)]
    red, green, blue = (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in values)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(one: str, other: str) -> float:
    dark, light = sorted((_brightness(one), _brightness(other)))
    return (light + 0.05) / (dark + 0.05)


def test_the_marks_of_the_light_map_can_be_seen_and_told_apart() -> None:
    text = (files("codestrata.reporting") / "assets" / "tokens.css").read_text(encoding="utf-8")
    light = r"--cs-light-(canvas|card|map-canvas|map-panel): (#[0-9a-f]{6});"
    grounds = dict(re.findall(light, text))
    folders = dict(re.findall(r"--cs-map-(folder-[1-4]): (#[0-9a-f]{6});", text))
    marks = dict(re.findall(r"--cs-map-([a-z]+): (#[0-9a-f]{6});", text))
    assert len(grounds) == len(folders) == 4
    assert set(marks) == {
        *("red", "yellow", "green", "blue", "calm", "unknown", "sky", "mauve", "accent")
    }
    assert len(set(marks.values())) == len(marks)
    for ground in [*grounds.values(), *folders.values()]:
        assert all(_contrast(mark, ground) >= 3 for mark in marks.values())
    # A score is written on these in the color of the canvas.
    for name in ("red", "yellow", "green"):
        assert _contrast(marks[name], grounds["map-canvas"]) >= 4.5
    # Names of folders and the text of the panels.
    words = dict(re.findall(r"--cs-light-(ink|ink-soft|muted): (#[0-9a-f]{6});", text))
    assert len(words) == 3
    for ground in (grounds["map-canvas"], grounds["map-panel"], *folders.values()):
        assert all(_contrast(word, ground) >= 4.5 for word in words.values())
    # The check itself can fail: the marks for dark are too pale here.
    assert _contrast("#f9b066", grounds["canvas"]) < 3


def test_the_map_is_light_until_someone_chooses_dark() -> None:
    page = render_topology({"root": {}})
    assert '<html lang="en" class="cs-theme-light cs-map">' in page
    switch = '<input id="theme" type="checkbox" role="switch" class="cs-dark"'
    assert switch in page and "checked>" not in page
    # A sandboxed frame has no storage, and a try to use it would stop the script.
    assert not re.search(r"localStorage|sessionStorage|document\.cookie", page)


def test_the_page_and_the_notice_keep_the_license_of_d3() -> None:
    notice = " ".join((Path(__file__).parents[2] / "NOTICE").read_text(encoding="utf-8").split())
    for text in (" ".join(render_topology({"root": {}}).split()), notice):
        assert "Mike Bostock" in text
        assert "Permission to use, copy, modify, and/or distribute this software" in text
        assert 'THE SOFTWARE IS PROVIDED "AS IS"' in text
    assets = files("codestrata.reporting") / "assets"
    d3 = (assets / "d3-subset.js").read_text(encoding="utf-8")
    names = re.findall(r"d3-[a-z]+(?= \d)", d3.partition("*/")[0])
    assert len(names) == 7
    assert all(name in notice for name in names)
    # Under the BSD license, which the notice does not have.
    assert "Penner" not in d3 and "d3-ease" not in names


def controls(files: dict[str, Any] | None = None, **other: Any) -> dict[str, Any]:
    legend = {"red": "broken", "yellow": "worn", "green": "fine"}
    return {
        "run": {"commit": "abc"},
        "notice": "Only a part",
        "frameworks": [{"name": "Rules", "version": "1", "counts": {"bad": 2, "good": 0}}],
        "map": {"title": "House", "legend": legend, "files": files or {}} | other,
    }


def data_of(page: str) -> dict[str, Any]:
    start = '<script type="application/json" id="data">'
    found: dict[str, Any] = json.loads(page.partition(start)[2].partition("</script>")[0])
    return found


def test_a_controls_file_adds_a_lens_in_its_own_words(tmp_path: Path) -> None:
    with indexed(tmp_path, {"a.py": "x = 1\n", "b.py": "x = 1\n"}) as index:
        topology = json.loads(json.dumps(build_topology(index, "Shop", "abc")))
    marks = {"a.py": {"level": "red", "notes": [f"Rule 1 {TOKEN}"]}, "gone.py": {"level": "green"}}
    found = data_of(redraw(topology, controls(marks) | {"more": "ignored"}))["controls"]
    number = str(modules(topology)["a.py"]["id"])
    # A file that is not named has no level, so the map shows it as not checked.
    assert list(found["files"]) == [number]
    assert found["files"][number]["level"] == "red"
    assert TOKEN not in json.dumps(found)
    assert found["title"] == "House"
    assert found["frameworks"] == [{"name": "Rules 1", "counts": {"bad": 2, "good": 0}}]
    assert "controls" not in data_of(render_topology(topology))


def test_constants_in_a_controls_file_are_shown_as_words(tmp_path: Path) -> None:
    with indexed(tmp_path, {"a.py": "x = 1\n"}) as index:
        topology = build_topology(index, "Shop", "abc")
    counts = {"NOT_YET_SEEN": 3, "BAD": 1, "Half Done": 2, "a_name": 4, "X_": 5}
    given = controls() | {"frameworks": [{"name": "Rules", "version": "1", "counts": counts}]}
    found = data_of(redraw(topology, given))["controls"]["frameworks"][0]["counts"]
    assert found == {"Not yet seen": 3, "Bad": 1, "Half Done": 2, "a_name": 4, "X_": 5}


def test_a_hostile_controls_file_cannot_leave_the_data(tmp_path: Path) -> None:
    with indexed(tmp_path, {"a.py": "x = 1\n"}) as index:
        topology = build_topology(index, "Shop", "abc")
    notes = ["</script><script>alert(1)</script>"]
    page = redraw(topology, controls({"a.py": {"level": "red", "notes": notes}}))
    assert page.count("<script") == page.count("</script>") == 3


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"run": {"commit": "abd"}}, "another commit"),
        ({"run": {}}, "unexpected content"),
        ({"map": None}, "unexpected content"),
        (controls({"a.py": {"level": "blue"}}), "unknown level"),
        (controls({"a.py": []}), "unexpected content"),
        (controls(legend={"red": "x"}), "unexpected content"),
        (controls(title=7), "unexpected content"),
        (
            {"frameworks": [{"name": "x", "version": "1", "counts": {"bad": "many"}}]},
            "unexpected content",
        ),
        (
            {"frameworks": [{"name": "x", "version": "1", "counts": {"b": float("inf")}}]},
            "unexpected content",
        ),
        (
            {"frameworks": [{"name": "x", "version": "1", "counts": {"b": True}}]},
            "unexpected content",
        ),
        (
            {"frameworks": [{"name": "x", "version": "1", "counts": {"b": -1}}]},
            "unexpected content",
        ),
    ],
)
def test_a_wrong_controls_file_is_refused(
    tmp_path: Path, change: dict[str, Any], reason: str
) -> None:
    with indexed(tmp_path, {"a.py": "x = 1\n"}) as index:
        topology = build_topology(index, "Shop", "abc")
        unknown = build_topology(index, "Shop")
    assert redraw(topology, controls())
    with pytest.raises(ValueError, match=reason):
        redraw(topology, controls() | change)
    # Without a commit, nobody knows what the map is about.
    with pytest.raises(ValueError, match="another commit"):
        redraw(unknown, controls() | {"run": {"commit": None}})
    for wrong in ([], {}, {"root": 1, "commit": "abc"}, None):
        with pytest.raises(ValueError, match="unexpected content"):
            redraw(wrong, controls())
