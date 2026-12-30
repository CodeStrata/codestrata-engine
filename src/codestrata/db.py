"""The local index, `.codestrata/index.db`: schema, connection and per-file updates."""

from __future__ import annotations

import hashlib
import heapq
import json
import os
import re
import sqlite3
import stat
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from types import TracebackType
from typing import Any, NamedTuple, Self

from codestrata.contracts import (
    UNRESOLVED_PREFIX,
    Contract,
    Edge,
    EdgeKind,
    EvidenceClass,
    ExceptionRecord,
    FileFacts,
    FileRecord,
    Finding,
    FindingStatus,
    OriginTool,
    Reference,
    Resolution,
    Symbol,
)

SCHEMA_VERSION = 1
INDEX_DIRECTORY = ".codestrata"
INDEX_NAME = "index.db"
_INDEX_FILES = (INDEX_NAME, f"{INDEX_NAME}-wal", f"{INDEX_NAME}-shm", f"{INDEX_NAME}-journal")
_GITIGNORE = "index.db*\nreports/\nSECRETS.local.md\n*.tmp\n"

# Section 3 of the build spec. A repository test compares the two.
_SPEC_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE files (
    path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    language TEXT,
    role TEXT NOT NULL,                -- prod | test | config | generated | vendor | doc
    loc INTEGER NOT NULL,
    nloc INTEGER,
    loose_branches INTEGER,            -- branches outside named functions
    health_score REAL,                 -- 1.0..10.0 (NULL if unsupported)
    parse_status TEXT NOT NULL,        -- ok | partial | unknown | unsupported
    churn_12m INTEGER DEFAULT 0,
    commits_12m INTEGER DEFAULT 0,
    bugfix_commits_12m INTEGER DEFAULT 0,
    last_commit_unix INTEGER,
    top_owner TEXT,
    owner_share REAL,
    contributors_50pct INTEGER
);

CREATE TABLE symbols (
    id TEXT PRIMARY KEY,               -- path::qualname
    path TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
    kind TEXT NOT NULL,                -- function | method | class | interface | route | export
    name TEXT NOT NULL,
    qualname TEXT NOT NULL,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    cyclomatic INTEGER,
    nesting_depth INTEGER,
    params INTEGER,
    primitive_params INTEGER,          -- parameters of a type such as str or int
    bumps INTEGER,                     -- separate places with nesting of 2 or more
    condition_operators INTEGER,       -- most and/or operators in one condition
    lcom4 REAL,
    crap_score REAL,
    is_entrypoint INTEGER DEFAULT 0,
    is_exported INTEGER DEFAULT 0,
    churn_12m INTEGER DEFAULT 0        -- enables function-level X-Ray!
);

CREATE TABLE code_lines (             -- input of the clone search; can be rebuilt
    path TEXT PRIMARY KEY REFERENCES files(path) ON DELETE CASCADE,
    lines BLOB NOT NULL
);

CREATE TABLE edges (
    src_id TEXT NOT NULL,              -- symbol id or file path
    dst_id TEXT NOT NULL,              -- symbol id, file path, or datastore:<name>
    kind TEXT NOT NULL,                -- import | call | dispatch | inherit | read | write
    resolution TEXT NOT NULL,          -- exact | heuristic | config | dynamic
    PRIMARY KEY (src_id, dst_id, kind)
);

CREATE TABLE git_cochange (
    path_a TEXT NOT NULL,
    path_b TEXT NOT NULL,
    shared_commits INTEGER NOT NULL,
    coupling_ratio REAL NOT NULL,
    PRIMARY KEY (path_a, path_b)
);

CREATE TABLE findings (
    id TEXT PRIMARY KEY,  -- deterministic hash(rule_id, origin_tool, path, line_start, symbol_id)
    rule_id TEXT NOT NULL,
    origin_tool TEXT NOT NULL DEFAULT 'codestrata',
    evidence_class TEXT NOT NULL DEFAULT 'ast',     -- ast | sarif | git | config | heuristic
    partial_fingerprint TEXT,          -- SARIF deduplication key across runs/tools
    source_commit_sha TEXT,            -- stale SARIF fails closed on compliance verdicts
    ingested_at INTEGER,               -- unix timestamp when finding was produced/ingested
    category TEXT NOT NULL,  -- health | security | slop | supply_chain | ai_readiness | arch
    severity TEXT NOT NULL,            -- critical | high | medium | low | info
    confidence TEXT NOT NULL,          -- high | medium | low
    path TEXT NOT NULL,
    line_start INTEGER,
    line_end INTEGER,
    symbol_id TEXT,
    message TEXT NOT NULL,
    evidence_masked TEXT,              -- secrets ALWAYS redacted before insert
    control_tags_json TEXT,            -- e.g. ["SSDF:PW.7", "CWE-89", "AIRMF:MEASURE-2.5"]
    status TEXT NOT NULL DEFAULT 'open' -- open | excepted | expired_exception | proposal | stale
);

CREATE TABLE dependencies (
    purl TEXT PRIMARY KEY,             -- pkg:npm/express@4.19.2
    name TEXT NOT NULL,
    version TEXT,
    ecosystem TEXT NOT NULL,           -- npm | pypi | maven | nuget | composer | ...
    manifest_path TEXT NOT NULL,
    is_direct INTEGER DEFAULT 1,
    is_pinned INTEGER DEFAULT 0,
    license_spdx TEXT,
    license_status TEXT,               -- allowed | denied | unknown
    vuln_count INTEGER DEFAULT 0
);

CREATE TABLE ai_harness (
    path TEXT PRIMARY KEY,  -- CLAUDE.md, AGENTS.md, .claude/settings.json, .mcp.json, ...
    kind TEXT NOT NULL,  -- instructions | permissions | mcp_config | hook | agent | workflow
    risk_level TEXT NOT NULL,          -- ok | review | high
    summary_json TEXT NOT NULL  -- allow/deny rules, MCP server names, wildcard perms (no secrets!)
);

CREATE TABLE exceptions (  -- mirrors .codestrata/exceptions.yaml (proposal-only for agents)
    id TEXT PRIMARY KEY,
    finding_id TEXT NOT NULL,
    status TEXT NOT NULL,              -- proposal | approved | rejected | expired
    reason TEXT NOT NULL,  -- false_positive | test_fixture | accepted_risk | compensating_control
    approver TEXT,                     -- required when status='approved'
    approved_at INTEGER,               -- UTC unix time of approval; expiry is measured from it
    commit_sha TEXT,
    expires_at INTEGER,                -- mandatory ≤ approved_at + 365d for accepted_risk
    rationale TEXT NOT NULL,
    CHECK (status != 'approved' OR (approver IS NOT NULL AND approved_at IS NOT NULL))
);

CREATE TABLE control_verdicts (
    snapshot_id TEXT NOT NULL,
    framework TEXT NOT NULL,           -- SSDF | AI_RMF | 800-53 | CSF
    control_id TEXT NOT NULL,
    verdict TEXT NOT NULL,  -- VERIFIED_PASS | FAIL | PARTIAL | UNKNOWN | ATTESTATION_REQUIRED
    evidence_count INTEGER NOT NULL,
    detail_json TEXT,
    PRIMARY KEY (snapshot_id, framework, control_id)
);

CREATE TABLE snapshots (
    snapshot_id TEXT PRIMARY KEY,
    commit_sha TEXT,
    ruleset_digest TEXT,
    created_unix INTEGER NOT NULL,
    summary_json TEXT NOT NULL         -- compact trend delta & report-index/v1 fields
);

CREATE VIRTUAL TABLE search_fts USING fts5(id, kind, path, name, text);
"""

# Approved additions, listed in the Engine v2 requirements.
_ADDED_SCHEMA = """
CREATE TABLE refs (                    -- raw references, before linking
    path TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
    ord INTEGER NOT NULL,              -- source order within the file
    src_id TEXT NOT NULL,              -- enclosing symbol id or file path
    kind TEXT NOT NULL,                -- import | call | inherit
    name TEXT NOT NULL,
    qualifier TEXT,                    -- receiver or module, when written
    alias TEXT,                        -- local name that an import binds
    line INTEGER NOT NULL,
    is_dynamic INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (path, ord)
);
CREATE INDEX idx_symbols_path ON symbols(path);
CREATE INDEX idx_symbols_name ON symbols(name);
CREATE INDEX idx_edges_dst ON edges(dst_id);
CREATE INDEX idx_findings_path ON findings(path);
"""

# SQLite stores the text of each statement, and `_check_schema` compares it. Leave comments
# out, so that rewording one does not make existing indexes unusable.
SCHEMA = re.sub(r" *--.*", "", _SPEC_SCHEMA + _ADDED_SCHEMA)

# Tables that ingestion fills, in a fixed order, for `Index.content_digest`.
_CONTENT_TABLES = ("files", "symbols", "code_lines", "refs", "edges", "search_fts")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+|[^\W\d_a-zA-Z]+")


class FileHistory(NamedTuple):
    """What Git knows about a file. None is unknown, for example the churn of a binary file."""

    churn_12m: int | None
    commits_12m: int | None
    bugfix_commits_12m: int | None
    last_commit_unix: int | None
    top_owner: str | None
    owner_share: float | None
    contributors_50pct: int | None


_HISTORY = ", ".join(FileHistory._fields)
# The whole statement for each record, so that no caller can put text into one.
_ALL_ROWS: Mapping[type[Contract], str] = {
    model: f"SELECT {', '.join(model.model_fields)} FROM {table} ORDER BY {order}"
    for model, table, order in (
        (FileRecord, "files", "path"),
        (Symbol, "symbols", "path, line_start, id"),
        (Reference, "refs", "path, ord"),
        (Edge, "edges", "src_id, dst_id, kind"),
    )
}


def _finding_row(finding: Finding) -> tuple[Any, ...]:
    values = finding.model_dump() | {"control_tags": json.dumps(finding.control_tags)}
    return tuple(values.values())


class IndexUnusableError(RuntimeError):
    """The index cannot be used safely. The message says what to do."""


def _insert(table: str, model: type[Contract]) -> str:
    columns = tuple(model.model_fields)
    placeholders = ", ".join("?" * len(columns))
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"


_INSERT_FILE = _insert("files", FileRecord)
_INSERT_SYMBOL = _insert("symbols", Symbol)
_INSERT_REFERENCE = _insert("refs", Reference)
_INSERT_FINDING = _insert("findings", Finding).replace("control_tags", "control_tags_json")
_INSERT_SEARCH = "INSERT INTO search_fts (id, kind, path, name, text) VALUES (?, ?, ?, ?, ?)"
_STRENGTH: dict[str, int] = {resolution: rank for rank, resolution in enumerate(Resolution)}
_CERTAIN = frozenset({Resolution.EXACT, Resolution.CONFIG})

# The fields of an `Edge`. There can be hundreds of thousands, too many to build a model of each.
type EdgeRow = tuple[str, str, EdgeKind, Resolution]

# The purl, name, version, ecosystem, manifest, whether it is direct and pinned, the license and
# its status.
type DependencyRow = tuple[str, str, str | None, str, str, bool, bool, str | None, str]


class Index:
    """An open index. Use `open_index` to get one."""

    def __init__(self, connection: sqlite3.Connection, path: Path) -> None:
        self.connection = connection
        self.path = path

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Commit everything in the block, or nothing."""

        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise
        self.connection.execute("COMMIT")

    def get_meta(self, key: str) -> str | None:
        row = self.connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def dependency_count(self) -> int:
        return int(self.connection.execute("SELECT count(*) FROM dependencies").fetchone()[0])

    def set_meta(self, values: Mapping[str, str]) -> None:
        self.connection.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            sorted(values.items()),
        )

    def cached_hashes(self, extractor_digest: str) -> dict[str, str]:
        """SHA-256 by path for files that need no new parse if unchanged.

        Empty when the grammars or queries changed. Files with status `unknown`
        are left out, so each run tries them again.
        """

        if self.get_meta("extractor_digest") != extractor_digest:
            return {}
        rows = self.connection.execute(
            "SELECT path, sha256 FROM files WHERE parse_status != 'unknown'"
        )
        return dict(rows.fetchall())

    def update_files(
        self, facts: Iterable[FileFacts], *, removed: Collection[str], extractor_digest: str
    ) -> None:
        """Replace what is stored for each file, and drop the `removed` paths.

        `removed` must include every path in `facts` that is already indexed. It is
        separate so that `facts` can be streamed. A failure leaves the index as it was.
        """

        with self.transaction():
            self._delete(removed)
            if self.get_meta("extractor_digest") != extractor_digest and self._has_files():
                raise ValueError("new grammars or queries: every indexed file must be replaced")
            for item in facts:
                self._add(item)
            self.connection.execute(
                f"UPDATE files SET ({_HISTORY}) = (SELECT {_HISTORY} FROM temp.stale s "
                "WHERE s.path = files.path) WHERE path IN (SELECT path FROM temp.stale)"
            )
            self._mark_stale()
            self.set_meta(
                {"extractor_digest": extractor_digest, "edges_current": "0", "history": ""}
            )

    def _has_files(self) -> bool:
        return self.connection.execute("SELECT 1 FROM files LIMIT 1").fetchone() is not None

    def _delete(self, paths: Collection[str]) -> None:
        # The search table has no index on path, so scan it once for the whole batch.
        self.connection.execute(
            "CREATE TEMP TABLE IF NOT EXISTS stale "
            f"(path TEXT PRIMARY KEY, sha256 TEXT, {_HISTORY})"
        )
        self.connection.execute("DELETE FROM temp.stale")
        self.connection.executemany(
            f"INSERT OR IGNORE INTO temp.stale SELECT path, sha256, {_HISTORY} FROM files "
            "WHERE path = ?",
            ((path,) for path in paths),
        )
        for table in ("search_fts", "files"):
            self.connection.execute(
                f"DELETE FROM {table} WHERE path IN (SELECT path FROM temp.stale)"
            )

    def _mark_stale(self) -> None:
        """The lines of another tool's finding belong to the content that it saw."""

        self.connection.execute(
            "UPDATE findings SET status = 'stale', symbol_id = NULL WHERE evidence_class = 'sarif' "
            "AND EXISTS (SELECT 1 FROM temp.stale s WHERE s.path = findings.path AND NOT EXISTS "
            "(SELECT 1 FROM files f WHERE f.path = s.path AND f.sha256 = s.sha256))"
        )
        self.connection.execute(
            "UPDATE findings SET symbol_id = NULL "
            "WHERE evidence_class = 'sarif' AND symbol_id NOT IN (SELECT id FROM symbols)"
        )

    def _add(self, facts: FileFacts) -> None:
        file = facts.file
        self.connection.execute(_INSERT_FILE, _values(file))
        self.connection.executemany(_INSERT_SYMBOL, map(_values, facts.symbols))
        self.connection.executemany(_INSERT_REFERENCE, map(_values, facts.references))
        if facts.code_lines:
            self.connection.execute(
                "INSERT INTO code_lines VALUES (?, ?)", (file.path, facts.code_lines)
            )
        name = file.path.rpartition("/")[2]
        self.connection.execute(
            _INSERT_SEARCH, (file.path, "file", file.path, name, _words(file.path))
        )
        self.connection.executemany(
            _INSERT_SEARCH,
            ((s.id, s.kind, s.path, s.name, _words(s.qualname)) for s in facts.symbols),
        )

    def interface(self, paths: Iterable[str]) -> list[tuple[Any, ...]]:
        """What the edges of other files can depend on in these files.

        That is everything but the calls and the lines. A file without a grammar can be a
        configuration file, so all of its content counts.
        """

        rows: list[tuple[Any, ...]] = []
        for path in sorted(paths):
            for query in (
                "SELECT path, language, CASE WHEN nloc IS NULL THEN sha256 END FROM files "
                "WHERE path = ?",
                "SELECT id, kind, name, qualname, is_exported, params FROM symbols WHERE path = ? "
                "ORDER BY line_start, id",
                "SELECT src_id, kind, name, qualifier, alias, is_dynamic FROM refs "
                "WHERE path = ? AND kind != 'call' ORDER BY ord",
            ):
                rows += self.connection.execute(query, (path,))
        return rows

    def replace_edges(
        self, edges: Iterable[EdgeRow], *, calls_of: Collection[str] | None = None
    ) -> None:
        """Replace all edges, or only the calls in the files `calls_of`.

        When several edges link the same pair, the strongest wins.
        """

        strongest: dict[tuple[str, str, str], str] = {}
        for src, dst, kind, resolution in edges:
            key: tuple[str, str, str] = (src, dst, kind)
            known = strongest.setdefault(key, resolution)
            if known is not resolution and _STRENGTH[resolution] < _STRENGTH[known]:
                strongest[key] = resolution
        with self.transaction():
            # Most runs change few edges, and writing all of them takes longer than linking.
            stale = []
            for src, dst, stored_kind, stored in self._edge_rows(calls_of):
                key = (src, dst, stored_kind)
                wanted = strongest.pop(key, None)
                if wanted != stored:
                    stale.append(key)
                    if wanted is not None:
                        strongest[key] = wanted
            certain = (dst for (_, dst, _), how in strongest.items() if how in _CERTAIN)
            if any(dst.startswith(UNRESOLVED_PREFIX) for dst in certain):
                raise ValueError("an unresolved target cannot be exact or config")
            self.connection.executemany(
                "DELETE FROM edges WHERE src_id = ? AND dst_id = ? AND kind = ?", stale
            )
            self.connection.executemany(
                "INSERT INTO edges (src_id, dst_id, kind, resolution) VALUES (?, ?, ?, ?)",
                ((*key, resolution) for key, resolution in sorted(strongest.items())),
            )
            self.set_meta({"edges_current": "1"})

    def replace_findings(
        self,
        findings: Iterable[Finding],
        *,
        evidence_class: EvidenceClass,
        origin_tools: Collection[OriginTool],
        rules: str = "",
    ) -> None:
        """Replace the findings of these tools that rest on this kind of evidence.

        With `rules`, only those whose rule starts with it, so that analyses keep each other's.
        """

        rows = []
        for finding in findings:
            if (
                finding.evidence_class != evidence_class
                or finding.origin_tool not in origin_tools
                or not finding.rule_id.startswith(rules)
            ):
                raise ValueError("a finding does not belong to what is replaced")
            rows.append(_finding_row(finding))
        with self.transaction():
            self.connection.executemany(
                "DELETE FROM findings WHERE evidence_class = ? AND origin_tool = ? "
                "AND substr(rule_id, 1, ?) = ?",
                [(evidence_class, tool, len(rules), rules) for tool in sorted(origin_tools)],
            )
            self.connection.executemany(_INSERT_FINDING, sorted(rows))

    def replace_rule_findings(self, findings: Iterable[Finding]) -> None:
        """Replace the findings of the rule catalog. Only the rules of an analysis have a `/`."""

        rows = [_finding_row(finding) for finding in findings]
        with self.transaction():
            self.connection.execute(
                "DELETE FROM findings WHERE origin_tool = ? AND instr(rule_id, '/') = 0",
                (OriginTool.CODESTRATA,),
            )
            self.connection.executemany(_INSERT_FINDING, sorted(rows))

    def replace_dependencies(self, rows: Iterable[DependencyRow]) -> None:
        with self.transaction():
            self.connection.execute("DELETE FROM dependencies")
            self.connection.executemany(
                "INSERT INTO dependencies (purl, name, version, ecosystem, manifest_path, "
                "is_direct, is_pinned, license_spdx, license_status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                sorted(rows),
            )

    def replace_harness(self, rows: Iterable[tuple[str, str, str, str]]) -> None:
        """Rows of path, kind, risk level and summary."""

        with self.transaction():
            self.connection.execute("DELETE FROM ai_harness")
            self.connection.executemany("INSERT INTO ai_harness VALUES (?, ?, ?, ?)", sorted(rows))

    def replace_exceptions(
        self, records: Iterable[ExceptionRecord], statuses: Mapping[str, FindingStatus]
    ) -> None:
        """Store the exceptions and give the findings their statuses. The others are open."""

        fields = tuple(ExceptionRecord.model_fields)
        columns = ", ".join(fields)
        rows = [tuple(record.model_dump()[name] for name in fields) for record in records]
        with self.transaction():
            self.connection.execute("DELETE FROM exceptions")
            self.connection.executemany(
                f"INSERT INTO exceptions ({columns}) VALUES ({', '.join('?' * len(fields))})",
                rows,
            )
            # An exception was made for the present code, and nobody knows if a stale finding is.
            self.connection.execute(
                "UPDATE findings SET status = ? WHERE status != ?",
                (FindingStatus.OPEN, FindingStatus.STALE),
            )
            self.connection.executemany(
                "UPDATE findings SET status = ? WHERE id = ? AND status != ?",
                [(status, key, FindingStatus.STALE) for key, status in sorted(statuses.items())],
            )

    def replace_health(self, files: Mapping[str, float], crap: Mapping[str, float]) -> None:
        """Replace the health of all files and the CRAP score of all functions."""

        with self.transaction():
            for table, column, key, values in (
                ("files", "health_score", "path", files),
                ("symbols", "crap_score", "id", crap),
            ):
                self.connection.execute(f"UPDATE {table} SET {column} = NULL")
                self.connection.executemany(
                    f"UPDATE {table} SET {column} = ? WHERE {key} = ?",
                    ((value, name) for name, value in values.items()),
                )

    def replace_history(
        self,
        files: Mapping[str, FileHistory] | None,
        symbols: Mapping[str, int] | None,
        cochange: Iterable[tuple[str, str, int, float]],
        *,
        head: str,
    ) -> None:
        """Replace the Git history of all files and symbols. What is missing is not known."""

        columns = ", ".join(f"{name} = ?" for name in FileHistory._fields)
        empty = FileHistory(None, None, None, None, None, None, None)
        with self.transaction():
            self.connection.execute(f"UPDATE files SET {columns}", empty)
            self.connection.executemany(
                f"UPDATE files SET {columns} WHERE path = ?",
                ((*history, path) for path, history in (files or {}).items()),
            )
            self.connection.execute("UPDATE symbols SET churn_12m = NULL")
            self.connection.executemany(
                "UPDATE symbols SET churn_12m = ? WHERE id = ?",
                ((lines, symbol) for symbol, lines in (symbols or {}).items()),
            )
            self.connection.execute("DELETE FROM git_cochange")
            self.connection.executemany("INSERT INTO git_cochange VALUES (?, ?, ?, ?)", cochange)
            # An edit makes the history old, but the files keep it until it is read again.
            self.set_meta({"history": head, "history_read": head if files else ""})

    def _edge_rows(self, calls_of: Collection[str] | None) -> Iterator[tuple[str, str, str, str]]:
        query = "SELECT src_id, dst_id, kind, resolution FROM edges"
        if calls_of is None:
            yield from self.connection.execute(query)
            return
        query += (
            " WHERE kind = 'call' AND src_id IN "
            "(SELECT id FROM symbols WHERE path = ? UNION ALL SELECT ?)"
        )
        for path in calls_of:
            yield from self.connection.execute(query, (path, path)).fetchall()

    @property
    def edges_current(self) -> bool:
        """False when files changed after the last linking, even if that run was stopped."""

        return self.get_meta("edges_current") == "1"

    def files(self) -> list[FileRecord]:
        return self._read(FileRecord)

    def symbols(self) -> list[Symbol]:
        return self._read(Symbol)

    def references(self) -> list[Reference]:
        return self._read(Reference)

    def edges(self) -> list[Edge]:
        return self._read(Edge)

    def findings(self) -> list[Finding]:
        columns = tuple(Finding.model_fields)
        names = ", ".join("control_tags_json" if c == "control_tags" else c for c in columns)
        rows = self.connection.execute(f"SELECT {names} FROM findings ORDER BY id")
        values = [dict(zip(columns, row, strict=True)) for row in rows]
        return [
            Finding.model_validate(v | {"control_tags": json.loads(v["control_tags"] or "[]")})
            for v in values
        ]

    def sections(self, path: str) -> tuple[list[int], list[str | None]]:
        """The first lines of sections that have one innermost symbol, and that symbol."""

        rows = self.connection.execute(
            "SELECT line_start, line_end, id FROM symbols WHERE path = ? AND kind != 'export' "
            "ORDER BY line_start DESC",
            (path,),
        ).fetchall()
        starts = sorted({line for start, end, _ in rows for line in (start, end + 1)})
        symbols: list[str | None] = []
        around: list[tuple[int, int, str, int]] = []  # The shortest one is the innermost.
        for line in starts:
            while rows and rows[-1][0] <= line:
                start, end, identifier = rows.pop()
                heapq.heappush(around, (end - start, -start, identifier, end))
            while around and around[0][3] < line:
                heapq.heappop(around)
            symbols.append(around[0][2] if around else None)
        return starts, symbols

    def symbol_paths(self) -> list[str]:
        rows = self.connection.execute("SELECT DISTINCT path FROM symbols ORDER BY path")
        return [str(row[0]) for row in rows]

    def _read[T: Contract](self, model: type[T]) -> list[T]:
        columns = tuple(model.model_fields)
        rows = self.connection.execute(_ALL_ROWS[model])
        return [model.model_validate(dict(zip(columns, row, strict=True))) for row in rows]

    def search(self, query: str, limit: int = 20) -> list[str]:
        """Ids of files and symbols that contain every word of `query`, best first."""

        words = _words(query).split()
        if not words:
            return []
        rows = self.connection.execute(
            "SELECT id FROM search_fts WHERE search_fts MATCH ? ORDER BY rank, id LIMIT ?",
            ("text : (" + " ".join(f'"{word}"' for word in words) + ")", limit),
        )
        return [str(row[0]) for row in rows]

    def content_digest(self) -> str:
        """SHA-256 of the ingested rows. Equal content gives an equal digest."""

        digest = hashlib.sha256()
        for table in _CONTENT_TABLES:
            digest.update(f"{table}\n".encode())
            count = len(self.connection.execute(f"SELECT * FROM {table} LIMIT 0").description)
            order = ", ".join(str(position + 1) for position in range(count))
            for row in self.connection.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                digest.update(f"{row!r}\n".encode())
        return digest.hexdigest()


def open_index(root: Path, *, fresh: bool) -> Index:
    """Open the index of the repository at `root`, creating it when missing.

    `fresh` has no default, because a repository can ship an index with false rows.
    Use `fresh=True` unless CodeStrata itself wrote the existing index.
    """

    directory = root / INDEX_DIRECTORY
    _prepare_directory(directory)
    path = directory / INDEX_NAME
    for name in _INDEX_FILES:
        _check_index_file(directory / name, remove=fresh)
    # An interrupted first run can leave an empty file.
    created = not path.exists() or path.stat().st_size == 0
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        # Never run functions with side effects from a schema this code did not write.
        connection.execute("PRAGMA trusted_schema = OFF")
        if created:
            _create_schema(connection)
        else:
            _check_schema(connection, path)
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.execute("PRAGMA foreign_keys = ON")
    except sqlite3.OperationalError as error:
        connection.close()
        raise IndexUnusableError(f"{path}: {error}. Another process may be using it.") from error
    except sqlite3.DatabaseError as error:
        connection.close()
        raise IndexUnusableError(f"{path}: {error}. Delete it to rebuild the index.") from error
    except BaseException:
        connection.close()
        raise
    return Index(connection, path)


def index_problem(root: Path) -> str | None:
    """Why the index of an earlier run cannot be used, or None. This changes no row.

    An error means that a new index could not be written either.
    """

    directory = root / INDEX_DIRECTORY
    if os.path.lexists(directory) and not stat.S_ISDIR(directory.lstat().st_mode):
        raise IndexUnusableError(f"{directory}: must be a real directory, not a link")
    for name in _INDEX_FILES:
        _check_index_file(directory / name, remove=False)
    path = directory / INDEX_NAME
    if not path.exists():
        return None
    # SQLite would add its side files here, unless it knows that nobody else writes.
    is_open = any((directory / name).exists() for name in _INDEX_FILES if name != INDEX_NAME)
    mode = "mode=ro" if is_open else "immutable=1"
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?{mode}", uri=True)) as connection:
            connection.execute("PRAGMA trusted_schema = OFF")
            _check_schema(connection, path)
            answer = str(connection.execute("PRAGMA quick_check(1)").fetchone()[0])
    except (IndexUnusableError, sqlite3.Error) as error:
        return str(error)
    return None if answer == "ok" else answer


def _prepare_directory(directory: Path) -> None:
    with suppress(FileExistsError):
        directory.mkdir()
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise IndexUnusableError(f"{directory}: must be a real directory, not a link")
    # "x" never follows a link and never replaces the user's own file.
    with (
        suppress(FileExistsError),
        (directory / ".gitignore").open("x", encoding="utf-8") as handle,
    ):
        handle.write(_GITIGNORE)


def _check_index_file(path: Path, *, remove: bool) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    # A hard link would let a write change a file outside the repository.
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise IndexUnusableError(f"{path}: must be a regular file, not a link")
    if remove:
        path.unlink()


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        f"BEGIN;{SCHEMA}"
        f"INSERT INTO meta (key, value) VALUES ('schema_version', '{SCHEMA_VERSION}');COMMIT;"
    )


def _check_schema(connection: sqlite3.Connection, path: Path) -> None:
    has_meta = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    row = (
        connection.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if has_meta
        else None
    )
    version = None if row is None else str(row[0])
    if version is not None and version.isdecimal() and int(version) > SCHEMA_VERSION:
        raise IndexUnusableError(
            f"{path}: written by a newer CodeStrata (schema {version}). Upgrade CodeStrata."
        )
    expected = sqlite3.connect(":memory:")
    try:
        _create_schema(expected)
        matches = _schema_objects(connection) == _schema_objects(expected)
    finally:
        expected.close()
    if version != str(SCHEMA_VERSION) or not matches:
        raise IndexUnusableError(
            f"{path}: does not have the expected schema. Delete it to rebuild the index."
        )


def _schema_objects(connection: sqlite3.Connection) -> list[tuple[Any, ...]]:
    # SQLite writes the search_fts_* tables itself, so their SQL can vary by SQLite version.
    return connection.execute(
        "SELECT type, name, tbl_name, "
        "CASE WHEN type = 'table' AND name GLOB 'search_fts_*' THEN '' ELSE sql END "
        "FROM sqlite_master ORDER BY type, name"
    ).fetchall()


def _values(item: Contract) -> tuple[Any, ...]:
    return tuple(getattr(item, field) for field in type(item).model_fields)


def _words(text: str) -> str:
    """Split paths and identifiers, such as `getUserName`, into lower-case words."""

    return " ".join(_WORD.findall(text)).lower()
