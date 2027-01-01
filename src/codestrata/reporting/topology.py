"""The map of a repository: `topology.json` and `TOPOLOGY.html`, which works offline.

The map shows the files of production code in their folders, the links between them, their
language, their health and their hotspots. Run the analyses first; what they did not find out is
unknown on the map and never good.

The page is `assets/topology-viewer.html` with `assets/d3-subset.js`, which are parts of D3, see
`NOTICE`. All data comes from an untrusted repository, so the page shows it only as text, and it may
run no script but its own.
"""

from __future__ import annotations

import hashlib
import json
import re
from base64 import b64encode
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from importlib.resources import files
from math import sqrt
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from codestrata.analysis.dead_code import RULES as DEAD_CODE
from codestrata.analysis.health import RULES as HEALTH
from codestrata.analysis.health import Band, average_health, band, code_read
from codestrata.analysis.hotspots import Ranking, couplings, file_hotspots
from codestrata.contracts import (
    DATASTORE_PREFIX,
    EdgeKind,
    ParseStatus,
    Resolution,
    Role,
    mask_secrets,
)
from codestrata.db import Index
from codestrata.ingest.git_history import Coverage, history_coverage
from codestrata.reporting import write_file

_DATA = "__TOPOLOGY_JSON__"
# The data has a type of its own, so it is no script and needs no permission to run.
_SCRIPT = re.compile(r"<script>(.*?)</script>", re.DOTALL)
# Browsers and JSON readers fail on very deep trees. Deeper folders are shown as one.
_MAX_DEPTH = 24
_MAX_NOTES = 12
_TOP = 5
_MAX_COUPLINGS = 25
# A file is called a hotspot from this heat on. A lower one is no reason to look at it first.
_HOT_ABOVE = 0.1
# The colors that a controls file can give to a file.
_LEVELS = tuple(band.value for band in Band)
_KINDS = {
    EdgeKind.IMPORT: "import",
    EdgeKind.CALL: "call",
    EdgeKind.DISPATCH: "possible",
    EdgeKind.INHERIT: "inherit",
    EdgeKind.READ: "read",
    EdgeKind.WRITE: "write",
}


def build_topology(index: Index, name: str, commit: str | None = None) -> dict[str, Any]:
    """The contents of `topology.json`. `commit` is what was read, so that nobody adds facts about
    other code.

    `root` is a tree of nodes with `id`, `name` and `kind` (`system`, `folder`, `module` or
    `datastore`). An `id` is a whole number that is only valid in this document: the next commit can
    give it to another node. A folder has its `path`. A module is a file and also has `file`, its
    path, `loc`, `language`, `health` from 1 to 10
    with its `band`, `churn` in lines, `heat` from 0 to 1 for a hotspot, `linked` if its links
    were read, and `notes`. What is not known is null.

    `edges` have the ids of a `source` and a `target`, and a `kind`, which is `possible` when the
    target is a guess.

    `summary` has the numbers of the whole map and the files to look at first, see `_summary`.
    """

    paths = _Names()
    rows = index.connection.execute(
        "SELECT path, language, loc, nloc, health_score, churn_12m, parse_status FROM files "
        "WHERE role = ? AND language IS NOT NULL ORDER BY path",
        (Role.PROD,),
    ).fetchall()
    ranking = file_hotspots(index, now=None)
    hottest = max((item.value for item in ranking.ranked), default=0) or 1
    # The root, because a few files change far more than all others.
    heat = {item.path: round(sqrt(item.value / hottest), 4) for item in ranking.ranked}
    # A part of the history can show changes, but not that there were none.
    coverage = history_coverage(index)
    notes = _notes(index)
    modules = {}
    lines = {}
    for path, language, loc, nloc, health, churn, status in rows:
        lines[path] = nloc or 0
        name_ = paths.of(path)
        is_churn_known = coverage is Coverage.COMPLETE or (coverage is Coverage.PARTIAL and churn)
        modules[path] = {
            "name": name_.rpartition("/")[2],
            "kind": "module",
            "file": name_,
            "language": language,
            "loc": loc,
            "health": health,
            "band": None if health is None else band(health).value,
            "churn": churn if is_churn_known else None,
            "heat": heat.get(path) if is_churn_known else None,
            "linked": status == ParseStatus.OK,
            "notes": notes.get(path, []),
        }
    links, stores = _links(index, modules, paths)
    root = _tree(name, modules)
    if stores:
        children = [{"name": store, "kind": "datastore"} for store in sorted(stores)]
        folder = {"path": "data stores/", "name": "Data stores", "kind": "folder"}
        root["children"].append(folder | {"children": children})
    module_ids, store_ids = _number(root)
    edges = sorted(
        (
            module_ids[link.source],
            (store_ids if link.is_store else module_ids)[link.target],
            link.kind,
        )
        for link in links
    )
    entries = index.connection.execute("SELECT DISTINCT path FROM symbols WHERE is_entrypoint")
    return {
        "system": mask_secrets(name),
        "commit": commit,
        "root": root,
        "edges": [{"source": a, "target": b, "kind": kind} for a, b, kind in edges],
        "entryPoints": sorted(modules[path]["id"] for (path,) in entries if path in modules),
        "summary": _summary(index, modules, lines, ranking),
        "observations": _observations(index, modules, links),
    }


def render_topology(topology: Mapping[str, Any]) -> str:
    """The page, with the data and the hashes of its scripts in it."""

    # A script ends at the first "</script>", also inside a string.
    data = json.dumps(topology, separators=(",", ":"), allow_nan=False)
    data = data.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    assets = files("codestrata.reporting") / "assets"
    page = (assets / "topology-viewer.html").read_text(encoding="utf-8")
    for marker, asset in (
        ("/*__TOKENS__*/", "tokens.css"),
        ("<!--__ICON__-->", "icon-strata.svg"),
        ("/*__D3__*/", "d3-subset.js"),
    ):
        page = page.replace(marker, (assets / asset).read_text(encoding="utf-8").strip(), 1)
    hashes = (hashlib.sha256(script.encode()).digest() for script in _SCRIPT.findall(page))
    allowed = " ".join(f"'sha256-{b64encode(digest).decode()}'" for digest in hashes)
    page = page.replace("__SCRIPT_HASHES__", allowed, 1)
    # Last, so that nothing in the data is taken for a marker.
    return page.replace(_DATA, data, 1)


def write_topology(index: Index, name: str, commit: str | None, directory: Path) -> Path:
    """Write both files into an existing directory, and return the path of the page."""

    topology = build_topology(index, name, commit)
    text = json.dumps(topology, indent=1, sort_keys=True, allow_nan=False) + "\n"
    write_file(directory / "topology.json", text.encode())
    page = directory / "TOPOLOGY.html"
    write_file(page, render_topology(topology).encode())
    return page


def redraw(topology: Any, controls: Any) -> str:
    """The page from a finished `topology.json`, with one more lens from a controls file.

    What the colors mean, and why a file has one, is what the controls file says. Nothing is judged
    here. A file of the map that it does not name is unknown. Both files can come from anywhere, so
    a wrong one raises ValueError.
    """

    try:
        found = _read_controls(controls)
        files = {node["file"]: node["id"] for node in _modules(topology["root"])}
        if not topology["commit"] or controls["run"]["commit"] != topology["commit"]:
            raise ValueError("the controls file is about another commit than the map")
        by_id = {
            str(files[name]): file for name, file in found.pop("files").items() if name in files
        }
        return render_topology({**topology, "controls": found | {"files": by_id}})
    except (KeyError, TypeError, AttributeError, RecursionError) as error:
        raise ValueError(f"unexpected content ({type(error).__name__})") from None


def _modules(root: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    pending = [root]
    while pending:
        node = pending.pop()
        pending += node.get("children", [])
        if node["kind"] == "module":
            yield node


def _read_controls(controls: Mapping[str, Any]) -> dict[str, Any]:
    """The part of the file that `docs/cli.md` describes, without what else it has."""

    given = controls["map"]
    files = {}
    for name, file in given["files"].items():
        if file["level"] not in _LEVELS:
            raise ValueError("a file has an unknown level")
        files[name] = {
            "level": file["level"],
            "notes": [_shown(note) for note in file.get("notes", [])],
        }
    return {
        "title": _shown(given["title"]),
        "notice": _shown(controls["notice"]),
        "legend": {level: _shown(given["legend"][level]) for level in _LEVELS},
        "frameworks": [
            {
                "name": _shown(f"{framework['name']} {framework['version']}"),
                "counts": {
                    _words(word): _count(count) for word, count in framework["counts"].items()
                },
            }
            for framework in controls["frameworks"]
        ],
        "files": files,
    }


def _count(number: Any) -> int:
    if type(number) is not int or number < 0:
        raise TypeError
    return number


def _words(name: Any) -> str:
    """A constant such as `NOT_CHECKED` in words. Any other text stays as it is."""

    text = _shown(name)
    is_constant = re.fullmatch(r"[A-Z]+(?:_[A-Z]+)*", text)
    return text.replace("_", " ").capitalize() if is_constant else text


def _shown(text: Any) -> str:
    if not isinstance(text, str):
        raise TypeError
    return mask_secrets(text)


def store_name(target: str) -> str:
    """A name for a data store that holds no credentials: `host:port/name`, or a plain name."""

    text = target.removeprefix(DATASTORE_PREFIX)
    if "://" in text:
        try:
            url = urlsplit(text)
            port = f":{url.port}" if url.port else ""
            rest = f"{url.path}{url.query}{url.fragment}"
            # An `@` further on means that a password was cut in two.
            text = "" if "@" in rest else f"{url.hostname or ''}{port}{url.path}".strip("/")
        except ValueError:
            text = ""
    # Connection strings such as `Server=a;Password=b` have too many forms to clean.
    is_plain = re.fullmatch(r"[\w.:/\\ -]{1,200}", text) is not None
    return mask_secrets(text) if is_plain else "unnamed store"


class _Link(NamedTuple):
    """A link by the names of its ends. A store can have the name of a file."""

    source: str
    target: str
    kind: str
    is_store: bool


class _Names:
    """Paths without credentials. Two that become equal stay apart."""

    def __init__(self) -> None:
        self._names: dict[str, str] = {}
        self._taken: Counter[str] = Counter()

    def of(self, path: str) -> str:
        if path not in self._names:
            name = mask_secrets(path)
            self._taken[name] += 1
            count = self._taken[name]
            self._names[path] = f"{name}~{count}" if count > 1 else name
        return self._names[path]


def _notes(index: Index) -> dict[str, list[str]]:
    """Our findings of health, worst first, and what is safe to delete.

    Another tool can use the same rule names."""

    notes: dict[str, list[str]] = defaultdict(list)
    rows = index.connection.execute(
        "SELECT path, line_start, message FROM findings "
        "WHERE status = 'open' AND origin_tool = 'codestrata' "
        "AND (substr(rule_id, 1, ?) = ? OR rule_id = ?) ORDER BY path, "
        "CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 "
        "WHEN 'low' THEN 3 ELSE 4 END, line_start, id",
        (len(HEALTH), HEALTH, f"{DEAD_CODE}unused"),
    )
    for path, line, message in rows:
        notes[path].append(f"Line {line}: {message}" if line else message)
    return {
        path: [*found[:_MAX_NOTES], f"And {len(found) - _MAX_NOTES} more."]
        if len(found) > _MAX_NOTES
        else found
        for path, found in notes.items()
    }


def _links(
    index: Index, modules: Mapping[str, Mapping[str, Any]], paths: _Names
) -> tuple[list[_Link], set[str]]:
    path_of = dict(index.connection.execute("SELECT id, path FROM symbols"))
    found = set()
    stores = set()
    for source, target, kind, resolution in index.connection.execute(
        "SELECT src_id, dst_id, kind, resolution FROM edges"
    ):
        start = path_of.get(source, source)
        if start not in modules:
            continue
        end = path_of.get(target, target)
        if target.startswith(DATASTORE_PREFIX):
            store = store_name(target)
            stores.add(store)
            found.add(_Link(paths.of(start), store, _KINDS[EdgeKind(kind)], is_store=True))
        elif end in modules and end != start:
            is_certain = resolution in {Resolution.EXACT, Resolution.CONFIG}
            label = _KINDS[EdgeKind(kind)] if is_certain else "possible"
            found.add(_Link(paths.of(start), paths.of(end), label, is_store=False))
    return sorted(found), stores


def _number(root: dict[str, Any]) -> tuple[dict[str, int], dict[str, int]]:
    """Give every node its `id`, from the root down. Return those of the files and the stores."""

    modules: dict[str, int] = {}
    stores: dict[str, int] = {}
    pending = [root]
    count = 0
    while pending:
        node = pending.pop()
        node["id"] = count
        if node["kind"] == "module":
            modules[node["file"]] = count
        elif node["kind"] == "datastore":
            stores[node["name"]] = count
        count += 1
        pending += reversed(node.get("children", []))
    return modules, stores


def _tree(name: str, modules: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    root: dict[str, Any] = {"name": mask_secrets(name), "kind": "system", "children": []}
    folders = {(): root}
    for path in sorted(modules):
        module = modules[path]
        parts = tuple(module["file"].split("/")[:-1][:_MAX_DEPTH])
        for depth in range(1, len(parts) + 1):
            key = parts[:depth]
            if key not in folders:
                folder = {"path": "/".join(key) + "/", "name": key[-1], "kind": "folder"}
                folders[key] = folder | {"children": []}
                folders[key[:-1]]["children"].append(folders[key])
        folders[parts]["children"].append(module)
    return _joined(root)


def _joined(folder: dict[str, Any]) -> dict[str, Any]:
    """Show a folder that holds nothing but another folder as one, as in `src/main/java`."""

    children = [_joined(c) if "children" in c else c for c in folder["children"]]
    if folder["kind"] == "folder" and len(children) == 1 and "children" in children[0]:
        return children[0] | {"name": f"{folder['name']}/{children[0]['name']}"}
    return folder | {"children": children}


def _summary(
    index: Index,
    modules: Mapping[str, Mapping[str, Any]],
    lines: Mapping[str, int],
    ranking: Ranking,
) -> dict[str, Any]:
    """The state of the whole map in a few numbers, and the first files to look at.

    A count is null when it is not known. With a part of the Git history it is too low, and
    `history` says so.
    """

    scores = {path: m["health"] for path, m in modules.items() if m["health"] is not None}
    bands = Counter(m["band"] or "unknown" for m in modules.values())
    worst = sorted((path for path in scores if scores[path] < 10), key=lambda p: (scores[p], p))
    # In the order of the ranking, because the heat is rounded.
    hot = [i.path for i in ranking.ranked if i.path in modules and modules[i.path]["heat"]]
    hidden = [
        pair
        for pair in couplings(index)
        # A missing link says something only if the links of both files were read.
        if not pair.is_linked
        and all(path in modules and modules[path]["linked"] for path in (pair.path_a, pair.path_b))
    ]
    read = code_read(index)
    coverage = history_coverage(index)
    has_history = coverage is not Coverage.MISSING
    return {
        "avgHealth": average_health(scores, lines) if read.is_enough else None,
        "codeRead": read.text,
        "bandCounts": {name: bands[name] for name in (*(b.value for b in Band), "unknown")},
        "history": coverage.value,
        "hotspotAbove": _HOT_ABOVE,
        "hotspotCount": sum(modules[path]["heat"] > _HOT_ABOVE for path in hot)
        if has_history
        else None,
        "topHotspots": [
            {key: modules[path][key] for key in ("id", "heat", "health", "churn")}
            for path in hot[:_TOP]
        ],
        "topWorst": [{key: modules[p][key] for key in ("id", "health")} for p in worst[:_TOP]],
        "hiddenCouplingCount": len(hidden) if has_history else None,
        "hiddenCouplings": [
            {
                "source": modules[pair.path_a]["id"],
                "target": modules[pair.path_b]["id"],
                "sharedCommits": pair.shared_commits,
                "ratio": round(pair.ratio, 4),
            }
            for pair in hidden[:_MAX_COUPLINGS]
        ],
    }


def _observations(
    index: Index,
    modules: Mapping[str, Mapping[str, Any]],
    links: Iterable[_Link],
) -> list[str]:
    """What the summary does not say, in short sentences."""

    found = []
    if text := code_read(index).text:
        found.append(f"{text}.")
    everything = modules.values()
    scored = [module for module in everything if module["health"] is not None]
    if red := [module for module in scored if module["band"] == Band.RED]:
        hot = sum((module["heat"] or 0) > _HOT_ABOVE for module in red)
        also = (
            f", and {hot} of them {'is a hotspot' if hot == 1 else 'are hotspots'}" if hot else ""
        )
        found.append(f"{len(red)} of {_files(len(scored))} with a score are red{also}.")
    users: dict[str, set[str]] = defaultdict(set)
    for link in links:
        if link.kind != "possible":
            users[link.target].add(link.source)
    if users:
        most = min(users, key=lambda target: (-len(users[target]), target))
        count = len(users[most])
        found.append(
            f"{_files(count)} {'links' if count == 1 else 'link'} to {most}, the most used."
        )
    if unscored := len(modules) - len(scored):
        found.append(f"{unscored} of {_files(len(modules))} have no health score.")
    if unranked := sum(module["heat"] is None for module in everything):
        found.append(
            f"For {unranked} of {_files(len(modules))}, it is unknown if they are hotspots."
        )
    coverage = history_coverage(index)
    if coverage is Coverage.PARTIAL:
        found.append(
            "Only a part of the Git history was read, so files changed more than is shown."
        )
    elif coverage != Coverage.COMPLETE:
        found.append("The Git history was not read, so hotspots are unknown.")
    return found


def _files(count: int) -> str:
    return "1 file" if count == 1 else f"{count:,} files"
