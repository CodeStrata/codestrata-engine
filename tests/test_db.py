from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from codestrata.contracts import (
    Edge,
    EdgeKind,
    FileFacts,
    FileRecord,
    ParseStatus,
    Reference,
    ReferenceKind,
    Resolution,
    Role,
    Symbol,
    SymbolKind,
    symbol_id,
)
from codestrata.db import EdgeRow, Index, IndexUnusableError, open_index

TABLES = {
    "code_lines",
    "ai_harness",
    "control_verdicts",
    "dependencies",
    "edges",
    "exceptions",
    "files",
    "findings",
    "git_cochange",
    "meta",
    "refs",
    "search_fts",
    "snapshots",
    "symbols",
}


def facts(
    path: str, *names: str, sha: str = "a", status: ParseStatus = ParseStatus.OK
) -> FileFacts:
    return FileFacts(
        file=FileRecord(
            path=path, sha256=sha * 64, language="java", role=Role.PROD, loc=9, parse_status=status
        ),
        symbols=tuple(
            Symbol(
                id=symbol_id(path, name, names[:i].count(name) + 1),
                path=path,
                kind=SymbolKind.METHOD,
                name=name.rpartition(".")[2],
                qualname=name,
                line_start=i + 1,
                line_end=i + 1,
                is_exported=True,
            )
            for i, name in enumerate(names)
        ),
        references=tuple(
            Reference(
                path=path,
                ord=i,
                src_id=symbol_id(path, name),
                kind=ReferenceKind.CALL,
                name="help",
                line=i + 1,
            )
            for i, name in enumerate(names)
        ),
    )


def update(index: Index, *items: FileFacts, removed: tuple[str, ...] = (), key: str = "v1") -> None:
    index.update_files(iter(items), removed=removed, extractor_digest=key)


def count(index: Index, table: str) -> int:
    return int(index.connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


def test_new_index_has_every_table_and_safe_settings(tmp_path: Path) -> None:
    with open_index(tmp_path, fresh=False) as index:
        names = {
            row[0]
            for row in index.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if not row[0].startswith("search_fts_")
        }
        assert names == TABLES
        settings = {
            name: index.connection.execute(f"PRAGMA {name}").fetchone()[0]
            for name in ("journal_mode", "foreign_keys", "trusted_schema")
        }
        assert settings == {"journal_mode": "wal", "foreign_keys": 1, "trusted_schema": 0}
        assert index.get_meta("schema_version") == "1"
        assert index.get_meta("missing") is None
    ignored = (tmp_path / ".codestrata" / ".gitignore").read_text(encoding="utf-8")
    assert ignored.split() == ["index.db*", "reports/", "SECRETS.local.md", "*.tmp"]


def test_rows_survive_reopening(tmp_path: Path) -> None:
    item = facts("A.java", "A.run", "A.run", "A.run")
    edge = Edge(
        src_id="A.java::A.run",
        dst_id="A.java::A.run#2",
        kind=EdgeKind.CALL,
        resolution=Resolution.EXACT,
    )
    with open_index(tmp_path, fresh=False) as index:
        update(index, item)
        index.replace_edges([row(edge)])
        digest = index.content_digest()
    with open_index(tmp_path, fresh=False) as index:
        assert index.files() == [item.file]
        assert index.symbols() == list(item.symbols)
        assert [s.id for s in index.symbols()][1:] == ["A.java::A.run#2", "A.java::A.run#3"]
        assert index.references() == list(item.references)
        assert index.edges() == [edge]
        assert index.content_digest() == digest


def test_update_replaces_and_removes_without_orphans(tmp_path: Path) -> None:
    with open_index(tmp_path, fresh=False) as index:
        update(index, facts("A.java", "A.run"), facts("B.java", "B.run"), facts("C.java", "C.run"))
        update(index, facts("A.java", "A.stop", sha="b"), removed=("A.java", "B.java", "gone"))
        assert [f.path for f in index.files()] == ["A.java", "C.java"]
        assert [s.qualname for s in index.symbols()] == ["A.stop", "C.run"]
        assert {r.path for r in index.references()} == {"A.java", "C.java"}
        assert index.search("run") == ["C.java::C.run"]
        updated = index.content_digest()
    with open_index(tmp_path, fresh=True) as index:
        assert count(index, "files") == 0
        update(index, facts("C.java", "C.run"), facts("A.java", "A.stop", sha="b"))
        assert index.content_digest() == updated


def test_failed_update_changes_nothing(tmp_path: Path) -> None:
    good, bad = facts("A.java", "A.run"), facts("B.java", "B.run")
    duplicate = bad.model_copy(update={"symbols": bad.symbols * 2})
    with open_index(tmp_path, fresh=False) as index:
        update(index, good)
        digest = index.content_digest()
        with pytest.raises(sqlite3.IntegrityError, match="symbols.id"):
            update(index, duplicate, removed=("A.java",))
        with pytest.raises(sqlite3.IntegrityError, match="files.path"):
            update(index, good)
        assert index.content_digest() == digest


def test_cache_skips_unknown_files_and_other_grammars(tmp_path: Path) -> None:
    with open_index(tmp_path, fresh=False) as index:
        assert index.cached_hashes("v1") == {}
        update(
            index,
            facts("a.java"),
            facts("b.go", status=ParseStatus.UNSUPPORTED),
            facts("c.java", status=ParseStatus.UNKNOWN),
        )
        assert index.cached_hashes("v1") == {"a.java": "a" * 64, "b.go": "a" * 64}
        assert index.cached_hashes("v2") == {}
        with pytest.raises(ValueError, match="every indexed file"):
            update(index, facts("a.java"), removed=("a.java",), key="v2")
        assert index.get_meta("extractor_digest") == "v1"
        update(index, facts("a.java"), removed=("a.java", "b.go", "c.java"), key="v2")
        assert index.cached_hashes("v2") == {"a.java": "a" * 64}


def row(edge: Edge) -> EdgeRow:
    return edge.src_id, edge.dst_id, edge.kind, edge.resolution


def test_only_changed_edges_are_written(tmp_path: Path) -> None:
    kept = ("a", "b", EdgeKind.CALL, Resolution.EXACT)
    weaker = ("a", "c", EdgeKind.CALL, Resolution.HEURISTIC)
    with open_index(tmp_path, fresh=False) as index:
        index.replace_edges([kept, ("a", "c", EdgeKind.CALL, Resolution.EXACT)])
        before = index.connection.total_changes
        index.replace_edges([weaker, kept])
        assert index.connection.total_changes - before == 3  # one edge, twice, and the mark
        assert [row(edge) for edge in index.edges()] == [kept, weaker]


def test_a_certain_edge_needs_a_target(tmp_path: Path) -> None:
    with open_index(tmp_path, fresh=False) as index:
        for resolution in (Resolution.EXACT, Resolution.CONFIG):
            with pytest.raises(ValueError, match="cannot be exact or config"):
                index.replace_edges([("a", "unresolved:b", EdgeKind.CALL, resolution)])
        assert not index.edges_current


@pytest.mark.parametrize("reverse", [False, True])
def test_strongest_edge_wins_in_any_order(tmp_path: Path, reverse: bool) -> None:
    edges = [
        Edge(src_id="a", dst_id="b", kind=EdgeKind.CALL, resolution=resolution)
        for resolution in (Resolution.DYNAMIC, Resolution.CONFIG, Resolution.HEURISTIC)
    ]
    other = Edge(src_id="a", dst_id="b", kind=EdgeKind.IMPORT, resolution=Resolution.DYNAMIC)
    with open_index(tmp_path, fresh=False) as index:
        index.replace_edges(map(row, [*edges, other][:: -1 if reverse else 1]))
        assert [(e.kind, e.resolution) for e in index.edges()] == [
            ("call", "config"),
            ("import", "dynamic"),
        ]
        index.replace_edges([])
        assert index.edges() == []


def test_search_splits_identifiers(tmp_path: Path) -> None:
    with open_index(tmp_path, fresh=False) as index:
        update(index, facts("src/HTTPClient.java", "HTTPClient.getUserName", "Größe.名前"))
        assert index.search("user name") == ["src/HTTPClient.java::HTTPClient.getUserName"]
        assert index.search("http client", limit=1) != []
        assert index.search("名前") == ["src/HTTPClient.java::Größe.名前"]
        assert index.search("absent") == []


@pytest.mark.parametrize("query", ["", '"', "*", "NOT", "a OR", "text:", "(", "' --"])
def test_search_accepts_any_text(tmp_path: Path, query: str) -> None:
    with open_index(tmp_path, fresh=False) as index:
        update(index, facts("A.java", "A.run"))
        assert index.search(query) in ([], ["A.java", "A.java::A.run"], ["A.java::A.run", "A.java"])


def change(tmp_path: Path, *statements: str) -> Path:
    open_index(tmp_path, fresh=False).close()
    path = tmp_path / ".codestrata" / "index.db"
    connection = sqlite3.connect(path)
    for statement in statements:
        connection.execute(statement)
    connection.commit()
    connection.close()
    return path


def test_newer_schema_is_refused_and_kept(tmp_path: Path) -> None:
    path = change(tmp_path, "UPDATE meta SET value = '2'")
    before = path.read_bytes()
    with pytest.raises(IndexUnusableError, match="newer CodeStrata"):
        open_index(tmp_path, fresh=False)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "statement",
    [
        "DROP TABLE refs",
        "DELETE FROM meta",
        "ALTER TABLE files ADD COLUMN extra TEXT",
        "CREATE TRIGGER planted AFTER INSERT ON files BEGIN DELETE FROM findings; END",
        "CREATE TRIGGER search_fts_x AFTER INSERT ON files BEGIN DELETE FROM findings; END",
        "CREATE VIEW planted AS SELECT 1",
        "DROP TABLE meta",
    ],
)
def test_planted_or_damaged_schema_is_refused(tmp_path: Path, statement: str) -> None:
    change(tmp_path, statement)
    with pytest.raises(IndexUnusableError, match="expected schema"):
        open_index(tmp_path, fresh=False)
    open_index(tmp_path, fresh=True).close()


def test_corrupt_file_is_refused_and_empty_file_is_reused(tmp_path: Path) -> None:
    path = tmp_path / ".codestrata" / "index.db"
    path.parent.mkdir()
    path.write_bytes(b"not a database" * 100)
    with pytest.raises(IndexUnusableError, match="Delete it"):
        open_index(tmp_path, fresh=False)
    path.write_bytes(b"")
    with open_index(tmp_path, fresh=False) as index:
        assert index.files() == []


def test_locked_index_is_not_reported_as_damaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = change(tmp_path)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("PRAGMA journal_mode = DELETE")
    holder.execute("BEGIN EXCLUSIVE")
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: connect(*a, **{**k, "timeout": 0}))
    with pytest.raises(IndexUnusableError, match="Another process"):
        open_index(tmp_path, fresh=False)
    holder.close()


def test_links_are_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim"
    victim.write_text("keep", encoding="utf-8")

    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".codestrata").symlink_to(outside)
    with pytest.raises(IndexUnusableError, match="real directory"):
        open_index(linked, fresh=False)

    dangling = tmp_path / "dangling"
    dangling.mkdir()
    (dangling / ".codestrata").symlink_to(tmp_path / "nowhere")
    with pytest.raises(IndexUnusableError, match="real directory"):
        open_index(dangling, fresh=False)

    for number, name in enumerate(("index.db", "index.db-wal")):
        for hard in (False, True):
            folder = tmp_path / f"repo{number}{hard}" / ".codestrata"
            folder.mkdir(parents=True)
            if hard:
                (folder / name).hardlink_to(victim)
            else:
                (folder / name).symlink_to(victim)
            for fresh in (False, True):
                with pytest.raises(IndexUnusableError, match="not a link"):
                    open_index(folder.parent, fresh=fresh)
    assert victim.read_text(encoding="utf-8") == "keep"
    assert [p.name for p in outside.iterdir()] == ["victim"]


def test_a_file_named_codestrata_is_refused(tmp_path: Path) -> None:
    (tmp_path / ".codestrata").write_text("", encoding="utf-8")
    with pytest.raises(IndexUnusableError, match="real directory"):
        open_index(tmp_path, fresh=False)


def test_existing_gitignore_is_kept(tmp_path: Path) -> None:
    folder = tmp_path / ".codestrata"
    folder.mkdir()
    (folder / ".gitignore").write_text("mine", encoding="utf-8")
    open_index(tmp_path, fresh=False).close()
    assert (folder / ".gitignore").read_text(encoding="utf-8") == "mine"


def test_open_transaction_rolls_back(tmp_path: Path) -> None:
    with open_index(tmp_path, fresh=False) as index:
        with pytest.raises(RuntimeError), index.transaction():
            index.set_meta({"key": "value"})
            raise RuntimeError
        assert index.get_meta("key") is None


def test_a_run_stopped_before_linking_is_detected(tmp_path: Path) -> None:
    with open_index(tmp_path, fresh=False) as index:
        assert not index.edges_current
        update(index, facts("A.java", "A.run"))
        index.replace_edges([])
        assert index.edges_current
        update(index, facts("A.java", "A.stop", sha="b"), removed=("A.java",))
    with open_index(tmp_path, fresh=False) as index:
        assert index.cached_hashes("v1") == {"A.java": "b" * 64}
        assert not index.edges_current
        index.replace_edges([])
        assert index.edges_current


def test_planted_rows_are_dropped_by_a_fresh_index(tmp_path: Path) -> None:
    with open_index(tmp_path, fresh=False) as index:
        update(index, facts("A.java"))
    with pytest.raises(TypeError, match="fresh"):
        open_index(tmp_path)  # type: ignore[call-arg]
    with open_index(tmp_path, fresh=True) as index:
        assert index.cached_hashes("v1") == {}
        assert index.files() == []


@pytest.mark.parametrize(
    ("status", "approver", "approved_at", "allowed"),
    [
        ("approved", "Dana", 1000, True),
        ("proposal", None, None, True),
        ("approved", None, 1000, False),
        ("approved", "Dana", None, False),
        ("approved", None, None, False),
    ],
)
def test_approved_exceptions_need_an_approver_and_a_time(
    tmp_path: Path, status: str, approver: str | None, approved_at: int | None, allowed: bool
) -> None:
    statement = (
        "INSERT INTO exceptions (id, finding_id, status, reason, approver, approved_at, "
        "expires_at, rationale) VALUES ('e1', 'f1', ?, 'accepted_risk', ?, ?, 2000, 'why')"
    )
    with open_index(tmp_path, fresh=True) as index:
        if allowed:
            index.connection.execute(statement, (status, approver, approved_at))
            assert count(index, "exceptions") == 1
        else:
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                index.connection.execute(statement, (status, approver, approved_at))
