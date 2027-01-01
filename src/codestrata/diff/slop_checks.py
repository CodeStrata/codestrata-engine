"""Signs that a change was made without care, by a person or by a coding agent.

Weakened tests, imports of files that do not exist, errors that are swallowed, leftovers and noise.
Nothing written in the change, in its description or in a comment can switch a check off. Where the
syntax decides, a check asks the parser and not a pattern.
"""

from __future__ import annotations

import posixpath
import re
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from tree_sitter import Node, Query

from codestrata.config import IngestConfig
from codestrata.contracts import (
    Category,
    Confidence,
    Finding,
    Role,
    Severity,
)
from codestrata.db import Index
from codestrata.diff.change_risk import (
    Comparison,
    change_finding,
    has_name,
    is_name_of,
    is_reviewed,
    module_names,
)
from codestrata.diff.parser import Change, FileDiff
from codestrata.diff.surroundings import Surroundings
from codestrata.ingest.parser import language_of, matches, parse_source
from codestrata.ingest.traverse import (
    PARSED_LANGUAGES,
    decode,
    detect_language,
    detect_role,
    read_file,
)
from codestrata.rules.settings import mask_line
from codestrata.rules.sites import CodeSites, Site, code_of

MIN_REMOVED_ASSERTIONS = 3
MAX_UNTESTED_LINES = 150
MAX_REVIEW_LINES = 800
MAX_REVIEW_FILES = 40
MIN_DESCRIPTION = 20
MIN_COMMENTED_LINES = 3
MIN_NARRATION = 3
MIN_WHITESPACE_LINES = 20

_ASSERTION = re.compile(
    r"\bassert(?:\b|[A-Z_]\w*)|\bAssert\.\w+\s*\(|\bexpect\s*\(|\.should\b|\bShould(?:Be|Have)\w*\("
    r"|\$this->assert\w+"
)
_DISABLED = "testing.disabled"
_FOCUSED = re.compile(
    r"(?:it|test|describe|context|suite)(?:\.\w+)*\.only(?:\.each)?|fit|fdescribe"
)
_ALWAYS_TRUE = re.compile(
    r"^\s*assert\s+(?:True|1|not\s+False)\s*(?:,.*)?(?:#.*)?$"
    r"|\bassert(?:True|_true)?\s*\(\s*(?:true|True)\s*[,)]"
    r"|\bAssert\.(?:True|IsTrue)\s*\(\s*true\s*[,)]"
    r"|\bexpect\s*\(\s*(?P<a>true|false|null|\d+|\"[^\"]*\"|'[^']*')\s*\)"
    r"\s*\.\s*to(?:Be|Equal|StrictEqual)\s*\(\s*(?P=a)\s*\)"
    r"|\bassert(?:Equals?|Same|_equal)\s*\(\s*(?P<b>true|True|null|None|\d+)\s*,\s*(?P=b)\s*[,)]"
)
# A stop in the debugger never belongs into a commit. Output can be meant.
_STOPS = frozenset(
    "breakpoint pdb.set_trace ipdb.set_trace pudb.set_trace debugger Debugger.Break "
    "System.Diagnostics.Debugger.Break dd var_dump xdebug_break".split()
)
_OUTPUT = frozenset(
    "print pprint pprint.pprint console.log console.debug console.dir System.out.print "
    "System.out.println System.err.println Console.Write Console.WriteLine print_r dump".split()
)
_COMMAND_LINE = re.compile(
    r"(?i)(?:^|/)(?:bin|cli|cmd|commands?|console|scripts?|tools?|benchmarks?|examples?)(?:/|$)"
    r"|(?:^|/)(?:[\w-]*(?:cli|command|script)|__main__|main|program|manage|setup|build)\.[a-z]+$"
)
_MAIN = re.compile(rb"__name__\s*==\s*([\"'])__main__\1|([\"'])__main__\2\s*==\s*__name__")
_COMMAND_MODULES = re.compile(rb"(?:argparse|click|typer)(?![\w])")
_CATCHES = {
    "csharp": "(catch_clause body: (block) @body) @catch",
    "java": "(catch_clause body: (block) @body) @catch",
    "javascript": "(catch_clause body: (statement_block) @body) @catch",
    "php": "(catch_clause body: (compound_statement) @body) @catch",
    "python": "(except_clause (block) @body) @catch",
    "tsx": "(catch_clause body: (statement_block) @body) @catch",
    "typescript": "(catch_clause body: (statement_block) @body) @catch",
}
# In Python, only these swallow errors that nobody thought of.
_BROAD = re.compile(rb"except\s*(?::|\(?\s*(?:Base)?Exception\b)")
_MEANT = re.compile(rb"\b(?:ignored?|expected|unused|_)\b")
_COMMENT = re.compile(r"\s*(?:#(?!!|\[)|//+|/\*+|\*(?!/))")
# A longer line was written by a tool.
_MAX_LINE = 2_000
_CODE = re.compile(
    r"^\s*(?:(?:if|for|while|switch|elif|def|class|return|import|from|const|let|var|await|throw|raise"
    r"|public|private|protected|function|try|except|catch|else)\b.*[(){}:;=]\s*$"
    r"|(?:return|import|raise|throw)\s+[\w.()'\"]+;?$"
    r"|[\w.$\[\]'\"]+\s*(?:[-+*/|]?=)\s*\S.*$|[\w.$>-]+\(.*\)\s*[;{:]?$|[{}\])]+[;,)]*$)"
)
_NARRATION = re.compile(
    r"(?i)^(?:step \d+\b|first,? (?:we|let)|(?:now|here|next|then|finally),? (?:we|let|i)\b"
    r"|(?:this|the following) (?:function|method|class|code|line|variable|block)\b"
    r"|(?:initiali[sz]e|create|define|declare|set|get|return|loop|iterate|increment|decrement|check|import"
    r"|call|add|update) (?:a |an |the |our |all |each |through |over |if )\S+)"
)
# Each of them is a line of code.
_TRIVIAL = frozenset(
    "array-first array-last array-unique arr-flatten array-flatten ee-first in-array is-array "
    "is-arrayish is-boolean-object is-buffer is-even is-extglob is-negative-zero is-number "
    "is-number-object is-object is-odd is-plain-object is-positive is-promise is-string "
    "is-undefined is-windows isarray isobject kind-of left-pad leftpad noop object-assign "
    "pad-left path-is-absolute repeat-string right-pad string-repeat to-lower-case trim "
    "upper-case-first".split()
)
_VAGUE = re.compile(r"(?i)(?:^|[_-])(?:utils?|helpers?|common|misc|stuff|shared)$")
_NO_REASON = re.compile(r"https?://\S+|^#+ .*$|^[\w-]{1,40}-by: .*$", re.MULTILINE)
_MAX_DESCRIPTION = 100_000


@dataclass(frozen=True)
class Kind:
    title: str
    # What the check needs besides the lines of the change.
    needs: str = ""  # files | links | context


KINDS = {
    "test-weakened": Kind("Tests that check less", "files"),
    "assertions-removed": Kind("Removed assertions"),
    "test-deleted": Kind("Deleted tests"),
    "untested-code": Kind("New code without tests"),
    "phantom-import": Kind("Imports of what does not exist", "links"),
    "swallowed-error": Kind("Errors that are swallowed", "files"),
    "debug-leftover": Kind("Debug leftovers", "files"),
    "needless-dependency": Kind("Dependencies without a need", "files"),
    "commented-code": Kind("Code in comments"),
    "narration": Kind("Comments that repeat the code"),
    "whitespace-churn": Kind("Changes of whitespace only"),
    "large-change": Kind("Size of the change"),
    "vague-name": Kind("Files with a vague name"),
    "no-context": Kind("Description of the change", "context"),
}


@dataclass(frozen=True)
class _Code:
    """A changed code file as it is after the change."""

    file: FileDiff
    role: Role
    language: str
    content: bytes
    added: frozenset[int]
    seconds: float  # that the parser may take

    @property
    def grammar(self) -> str:
        return "tsx" if self.file.path.lower().endswith(".tsx") else self.language


def find_slop(
    root: Path,
    index: Index | None,
    comparison: Comparison,
    context: str | None,
    around: Surroundings,
) -> tuple[list[Finding], list[str]]:
    """All findings of these checks, and the files that a check could not finish.

    `index` is that of the repository, if it has the files as they are after the change. `context`
    is what the author wrote about the change, or None if nobody can know yet.
    """

    files = [file for file in comparison.change.diff.files if is_reviewed(file.path)]
    found = [
        *_removed_assertions(files),
        *_deleted_tests(files),
        *_untested_code(files),
        *_comments(files),
        *_whitespace(files),
        *_size(files),
        *_vague_names(files),
        *_context(files, context),
    ]
    unfinished = []
    if comparison.change.has_versions:
        for code in _changed_code(files, comparison):
            try:
                found += [*_weakened_tests(code, comparison), *_in_code(code, comparison)]
            except (TimeoutError, RecursionError, ValueError):
                unfinished.append(code.file.path)
        found += _dependencies(files, comparison, context)
    if index is not None:
        found += _phantom_imports(root, index, files, around)
    return found, unfinished


def _at_line(
    rule: str,
    severity: Severity,
    path: str,
    line: int,
    text: str,
    message: str,
    *,
    line_end: int | None = None,
    confidence: Confidence = Confidence.MEDIUM,
) -> Finding:
    # The text of the line and not its number, so that the finding stays the same when it moves.
    return change_finding(
        rule,
        severity,
        path,
        message,
        subject=mask_line(text.strip()),
        line=line,
        line_end=line_end,
        confidence=confidence,
    )


# --- Tests


def _assertions(lines: Iterable[tuple[int, str]]) -> int:
    return sum(
        _ASSERTION.search(text[:_MAX_LINE]) is not None and not _COMMENT.match(text)
        for _, text in lines
    )


def _removed_assertions(files: Sequence[FileDiff]) -> Iterator[Finding]:
    """The balance of all test files, because a test can move to another one."""

    lost = {
        file.path: _assertions(file.removed()) - _assertions(file.added())
        for file in files
        if detect_role(file.path) is Role.TEST and file.change is not Change.DELETED
    }
    total = sum(lost.values())
    if total >= MIN_REMOVED_ASSERTIONS:
        path = max(sorted(lost), key=lambda name: lost[name])
        yield change_finding(
            "assertions-removed",
            Severity.MEDIUM,
            path,
            f"The tests have {total} assertions less than before.",
            confidence=Confidence.MEDIUM,
        )


def _deleted_tests(files: Sequence[FileDiff]) -> Iterator[Finding]:
    is_code_changed = any(
        _is_product_code(file.path) and file.change is not Change.DELETED for file in files
    )
    gone = {
        posixpath.basename(file.path).partition(".")[0].lower()
        for file in files
        if _is_product_code(file.path) and file.change is Change.DELETED
    }
    added = sum(_assertions(f.added()) for f in files if detect_role(f.path) is Role.TEST)
    for file in files:
        if file.change is not Change.DELETED or detect_role(file.path) is not Role.TEST:
            continue
        lost = _assertions(file.removed())
        name = posixpath.basename(file.path).lower()
        # The code went too, or its tests are now somewhere else.
        if not lost or not is_code_changed or any(stem in name for stem in gone) or added >= lost:
            continue
        yield change_finding(
            "test-deleted",
            Severity.HIGH,
            file.path,
            f"This test file with {lost} assertions is deleted, while other code changes.",
        )


def _is_product_code(path: str) -> bool:
    return detect_role(path) is Role.PROD and detect_language(path) is not None


def _untested_code(files: Sequence[FileDiff]) -> Iterator[Finding]:
    new = {
        file.path: sum(bool(text.strip()) for _, text in file.added())
        for file in files
        if _is_product_code(file.path) and detect_language(file.path) in PARSED_LANGUAGES
    }
    has_tests = any(
        detect_role(file.path) is Role.TEST and any(text.strip() for _, text in file.added())
        for file in files
    )
    if sum(new.values()) > MAX_UNTESTED_LINES and not has_tests:
        yield change_finding(
            "untested-code",
            Severity.MEDIUM,
            max(sorted(new), key=lambda name: new[name]),
            f"The change adds {sum(new.values())} lines of code and not one line of a test.",
            confidence=Confidence.HIGH,
        )


def _weakened_tests(code: _Code, comparison: Comparison) -> Iterator[Finding]:
    if code.role is not Role.TEST:
        return
    lines = _lines(code)
    path = code.file.path
    # A rule of the catalog knows how each language switches a test off.
    rows = comparison.after.index.connection.execute(
        "SELECT line_start FROM findings WHERE rule_id = ? AND path = ? ORDER BY line_start",
        (_DISABLED, path),
    )
    for (number,) in rows.fetchall():
        if number in code.added:
            text = lines[number - 1]
            message = "This change switches a test off."
            yield _at_line("test-weakened", Severity.MEDIUM, path, number, text, message)
    for site in _sites(code):
        if site.kind == "call" and site.line in code.added and _FOCUSED.fullmatch(site.name):
            message = f"With {site.name}, all other tests of this file no longer run."
            text = lines[site.line - 1]
            yield _at_line("test-weakened", Severity.HIGH, path, site.line, text, message)
    for number, text in code.file.added():
        if _ALWAYS_TRUE.search(text[:_MAX_LINE]) and not _COMMENT.match(text):
            message = "This assertion is always true, so it checks nothing."
            yield _at_line("test-weakened", Severity.MEDIUM, path, number, text, message)


# --- Code


def _changed_code(files: Sequence[FileDiff], comparison: Comparison) -> Iterator[_Code]:
    for file in files:
        language = detect_language(file.path)
        if file.change is Change.DELETED or language not in PARSED_LANGUAGES:
            continue
        limits = comparison.config.ingest
        # A file that is too large is in the limits of the result.
        content = read_file(comparison.after.root / file.path, limits.max_file_bytes)
        if language and content is not None:
            added = frozenset(number for number, _ in file.added())
            role = detect_role(file.path)
            yield _Code(file, role, language, content, added, limits.parse_timeout_seconds)


def _lines(code: _Code) -> list[str]:
    return decode(code.content).split("\n")


def _sites(code: _Code) -> list[Site]:
    return CodeSites(code.file.path, code.language, code.content, code.seconds).sites


@cache
def _catch_query(grammar: str) -> Query:
    return Query(language_of(grammar), _CATCHES[grammar])


def _in_code(code: _Code, comparison: Comparison) -> Iterator[Finding]:
    path, lines = code.file.path, _lines(code)
    if code.role is Role.PROD:
        for number in _swallowed(code):
            message = "This error is caught and nothing happens, so nobody will learn about it."
            text = lines[number - 1]
            yield _at_line("swallowed-error", Severity.MEDIUM, path, number, text, message)
    limit = comparison.config.ingest.max_file_bytes
    old = read_file(comparison.before.root / comparison.base_path(code.file), limit) or b""
    is_command = code.role is not Role.PROD or bool(_COMMAND_LINE.search(path))
    leftovers = [site for site in _leftovers(code) if site[0] in code.added]
    if not is_command and code.language == "python" and any(n not in _STOPS for _, n in leftovers):
        is_command = _is_command(code)
    writes = {
        name
        for name in {name for _, name in leftovers} - _STOPS
        if re.search(rb"\b%s\s*\(" % re.escape(name).encode(), old)
    }
    for number, name in leftovers:
        is_stop = name in _STOPS
        # A file that already writes output, or a command, means to do so.
        if not is_stop and (is_command or name in writes):
            continue
        yield _at_line(
            "debug-leftover",
            Severity.MEDIUM if is_stop else Severity.LOW,
            path,
            number,
            lines[number - 1],
            f"{name} looks like a leftover from debugging.",
            confidence=Confidence.HIGH if is_stop else Confidence.MEDIUM,
        )


def _is_command(code: _Code) -> bool:
    """Whether a Python file is a program for the command line, so that its output is meant. The
    syntax says it, and no comment or text."""

    try:
        tree = parse_source(code.grammar, code.content, time.monotonic() + code.seconds)
    except (TimeoutError, RecursionError, ValueError):
        return False
    for node in tree.root_node.children:
        if node.type == "if_statement" and (condition := node.child_by_field_name("condition")):
            if _MAIN.fullmatch((condition.text or b"").strip(b"() ")):
                return True
        elif node.type == "import_statement":
            modules = [child.text or b"" for child in node.children_by_field_name("name")]
            if any(_COMMAND_MODULES.match(module) for module in modules):
                return True
        elif node.type == "import_from_statement":
            module = node.child_by_field_name("module_name")
            if module and _COMMAND_MODULES.match(module.text or b""):
                return True
    return False


def _swallowed(code: _Code) -> Iterator[int]:
    """The first lines of handlers that do nothing and do not say why."""

    deadline = time.monotonic() + code.seconds
    tree = parse_source(code.grammar, code.content, deadline)
    for _, captures in matches(_catch_query(code.grammar), tree, deadline):
        catch, body = captures["catch"][0], captures["body"][0]
        first, last = catch.start_point[0] + 1, catch.end_point[0] + 1
        if not any(line in code.added for line in range(first, last + 1)) or not _is_empty(body):
            continue
        text = code.content[catch.start_byte : catch.end_byte]
        if code.language == "python":
            # A comment before `pass` is no part of the block.
            if not _BROAD.match(text) or b"#" in text:
                continue
        elif _MEANT.search(text.partition(b"{")[0]):
            continue
        # The parser puts a comment after `pass` outside of the block.
        end = code.content.find(b"\n", catch.end_byte)
        rest = code.content[catch.end_byte : end if end >= 0 else None]
        if not rest.strip().startswith((b"#", b"//")):
            yield first


def _is_empty(body: Node) -> bool:
    """Whether a block has no statement. A comment in it is a reason, and so is not empty."""

    return all(
        child.type == "pass_statement"
        or child.type == "expression_statement"
        and [c.type for c in child.named_children] == ["ellipsis"]
        for child in body.named_children
    )


def _leftovers(code: _Code) -> Iterator[tuple[int, str]]:
    for site in _sites(code):
        if site.kind == "call" and site.name in _STOPS | _OUTPUT:
            yield site.line, site.name
    if code.language in {"javascript", "typescript"}:
        for number, text in code.file.added():
            if text.replace(";", " ").split() == ["debugger"]:
                yield number, "debugger"


# --- Imports and dependencies


def _phantom_imports(
    root: Path, index: Index, files: Sequence[FileDiff], around: Surroundings
) -> Iterator[Finding]:
    """Imports that lead nowhere: new ones, and old ones of a file that this change removes."""

    connection = index.connection
    changed = {file.path: file for file in files}
    unresolved = connection.execute(
        "SELECT r.path, r.qualifier, min(r.line) FROM refs r JOIN edges e ON e.src_id = r.src_id "
        "AND e.kind = 'import' AND e.dst_id = 'unresolved:' || r.qualifier "
        "WHERE r.kind = 'import' GROUP BY r.path, r.qualifier ORDER BY r.path, 3"
    ).fetchall()
    removed = [
        name
        for file in files
        if (name := file.path if file.change is Change.DELETED else file.old_path)
        and detect_language(name) in PARSED_LANGUAGES
    ]
    for path, module, _ in unresolved:
        lines = [
            int(row[0])
            for row in connection.execute(
                "SELECT DISTINCT line FROM refs WHERE path = ? AND kind = 'import' "
                "AND qualifier = ? ORDER BY line",
                (path, module),
            )
        ]
        file = changed.get(path)
        new = {number for number, _ in file.added()} if file else set()
        place = _place(path, module)
        gone = next((name for name in removed if _leads_to(place, name)), None)
        line = next((number for number in lines if number in new), None)
        if line is None and gone is None:
            continue
        # Built or ignored files are on the disk, but not in the index.
        if gone is None and (
            _is_on_disk(root, place) or any(_leads_to(place, name) for name in around.texts)
        ):
            continue
        yield change_finding(
            "phantom-import",
            Severity.HIGH,
            path,
            f"There is no {_plain(module)} to import"
            + (f", because this change removes {gone}." if gone else "."),
            subject=module,
            line=line or lines[0],
        )
    for file in files:
        yield from _phantom_names(root, index, file, around)


def _phantom_names(
    root: Path, index: Index, file: FileDiff, around: Surroundings
) -> Iterator[Finding]:
    """New imports of a name that its file does not have, or of a file that Git does not have."""

    if detect_language(file.path) not in {"python", "javascript", "typescript"}:
        return
    added = {number for number, _ in file.added()}
    names = index.connection.execute(
        "SELECT name, qualifier, line FROM refs WHERE path = ? AND kind = 'import' "
        "AND qualifier IS NOT NULL AND name NOT IN ('*', 'default') ORDER BY line, ord",
        (file.path,),
    )
    wanted = [row for row in names.fetchall() if row[2] in added]
    if not wanted:
        return
    targets = {
        str(row[0]).partition("::")[0]
        for row in index.connection.execute(
            "SELECT dst_id FROM edges WHERE src_id = ? AND kind = 'import'", (file.path,)
        )
    }
    for name, module, line in wanted:
        sources = [t for t in sorted(targets) if is_name_of(module, t)]
        absent = [t for t in sources if t in around.absent] or [
            t for t in sorted(targets & around.absent) if name in module_names(t)
        ]
        if absent:
            yield change_finding(
                "phantom-import",
                Severity.HIGH,
                file.path,
                f"{absent[0]} is imported here and is on the disk, but it is not in Git.",
                subject=f"{module} {name}",
                line=line,
            )
            continue
        texts = [code_of(source, _text_of(root, source, around)) for source in sources]
        # A submodule has its own link.
        if any(name in module_names(target) for target in targets) or not texts:
            continue
        if not any(_may_have(text, name) for text in texts):
            yield change_finding(
                "phantom-import",
                Severity.HIGH,
                file.path,
                f"{sources[0]} does not have {_plain(name)}.",
                subject=f"{module} {name}",
                line=line,
            )


def _text_of(root: Path, path: str, around: Surroundings) -> str:
    """The text as the change has it. An empty one can have every name."""

    if path in around.texts:
        return around.texts[path] or ""
    return decode(read_file(root / path, IngestConfig().max_file_bytes) or b"")


def _may_have(text: str, name: str) -> bool:
    # With these, a file has names that do not stand in it.
    return (
        has_name(text, name)
        or re.search(r"import\s*\*|export\s*\*|__getattr__|globals\(\)|module\.exports", text)
        is not None
        or not text.strip()
    )


def _place(importer: str, module: str) -> str:
    """The path that an import names, without the end of the file name."""

    folder = posixpath.dirname(importer)
    if module.startswith(("./", "../")) or module in {".", ".."}:
        return posixpath.normpath(posixpath.join(folder, module))
    name = module.lstrip(".")
    for _ in range(len(module) - len(name) - 1):
        folder = posixpath.dirname(folder)
    path = name.replace(".", "/")
    return posixpath.join(folder, path) if name != module else path


def _leads_to(place: str, path: str) -> bool:
    stem = posixpath.splitext(path)[0]
    for name in (stem, stem.removesuffix("/__init__"), stem.removesuffix("/index")):
        if place in {name, path} or name.endswith(f"/{place}") and "/" in place:
            return True
    return False


def _is_on_disk(root: Path, place: str) -> bool:
    folder, name = posixpath.split(place)
    if place.startswith(".."):
        return True  # Outside of what is checked.
    try:
        names = [item.name for item in (root / folder).iterdir()]
    except OSError:
        return False
    return any(item == name or item.startswith(f"{name}.") for item in names)


def _dependencies(
    files: Sequence[FileDiff], comparison: Comparison, context: str | None
) -> Iterator[Finding]:
    def declared(index: Index) -> dict[tuple[str, str], str]:
        rows = index.connection.execute(
            "SELECT ecosystem, name, manifest_path FROM dependencies WHERE is_direct"
        )
        return {(str(e), str(n)): str(path) for e, n, path in rows}

    old, new = declared(comparison.before.index), declared(comparison.after.index)
    words = "\n".join(
        text
        for file in files
        if detect_role(file.path) in {Role.PROD, Role.TEST}
        for _, text in file.added()
    )
    known = f"{words}\n{context or ''}".lower()
    for (ecosystem, name), path in sorted(new.items()):
        if (ecosystem, name) in old:
            continue
        line = next(
            (
                number
                for file in files
                if file.path == path
                for number, text in file.added()
                if name.rpartition(":")[2].lower() in text.lower()
            ),
            None,
        )
        if line is None:
            continue
        if name.lower() in _TRIVIAL:
            message = f"{_plain(name)} does what one line of code can do."
            severity = Severity.MEDIUM
        elif not any(form in known for form in _forms(name)):
            message = f"{_plain(name)} is new, but nothing in this change uses or explains it."
            severity = Severity.LOW
        else:
            continue
        yield change_finding(
            "needless-dependency",
            severity,
            path,
            message,
            subject=f"{ecosystem} {name}",
            line=line,
            category=Category.SUPPLY_CHAIN,
        )


def _forms(name: str) -> set[str]:
    """How code can name a package: `python-dateutil` is `dateutil`, `@a/b` is `b`."""

    short = re.split(r"[/:]", name.lower())[-1]
    parts = {short, short.replace("-", "_"), short.replace("-", "."), short.replace("-", "")}
    parts |= {part for part in re.split(r"[-_.]", short) if len(part) > 3}
    return {part for part in parts if len(part) > 1}


# --- Noise


def _comment(line: str) -> str | None:
    """What a line says when it is a comment and nothing else."""

    match = _COMMENT.match(line[:_MAX_LINE])
    return line[match.end() : _MAX_LINE].strip().removesuffix("*/").strip() if match else None


def _comments(files: Sequence[FileDiff]) -> Iterator[Finding]:
    for file in files:
        if detect_language(file.path) not in PARSED_LANGUAGES:
            continue
        run: list[tuple[int, str]] = []
        blocks: list[list[tuple[int, str]]] = []
        narration = []
        for number, text in file.added():
            comment = _comment(text)
            if comment is None or (run and number != run[-1][0] + 1):
                run = []
            if comment is None:
                continue
            if _NARRATION.match(comment) and not run:
                narration.append(number)
            if _CODE.match(comment):
                if not run:
                    blocks.append(run)
                run.append((number, comment))
            else:
                run = []
        for block in blocks:
            if len(block) >= MIN_COMMENTED_LINES:
                first, last = block[0][0], block[-1][0]
                message = f"{len(block)} lines of code are in a comment. Git keeps old code."
                text = "\n".join(text for _, text in block)
                yield _at_line(
                    "commented-code",
                    Severity.LOW,
                    file.path,
                    first,
                    text,
                    message,
                    line_end=last,
                )
        if len(narration) >= MIN_NARRATION:
            yield change_finding(
                "narration",
                Severity.INFO,
                file.path,
                f"{len(narration)} comments seem to say only what the next line does.",
                line=narration[0],
                confidence=Confidence.LOW,
            )


def _whitespace(files: Sequence[FileDiff]) -> Iterator[Finding]:
    def counted(lines: Iterable[tuple[int, str]]) -> Counter[str]:
        return Counter("".join(text.split()) for _, text in lines)

    for file in files:
        if file.change in {Change.ADDED, Change.DELETED}:
            continue
        old, new = counted(file.removed()), counted(file.added())
        same = (old & new).total()
        if same >= MIN_WHITESPACE_LINES and same >= 0.8 * max(old.total(), new.total()):
            yield change_finding(
                "whitespace-churn",
                Severity.LOW,
                file.path,
                f"{same} lines changed only in their whitespace or place, which hides the rest.",
            )


def _size(files: Sequence[FileDiff]) -> Iterator[Finding]:
    code = [file for file in files if detect_role(file.path) is not Role.DOC]
    lines = {file.path: _changed(file) for file in code}
    total = sum(lines.values())
    if total > MAX_REVIEW_LINES or len(code) > MAX_REVIEW_FILES:
        yield change_finding(
            "large-change",
            Severity.LOW,
            max(sorted(lines), key=lambda name: lines[name]),
            f"{total} changed lines in {len(code)} files are more than a person can review well.",
            confidence=Confidence.HIGH,
        )


def _changed(file: FileDiff) -> int:
    return sum(line[0] != " " for hunk in file.hunks for line in hunk.lines)


def _vague_names(files: Sequence[FileDiff]) -> Iterator[Finding]:
    for file in files:
        stem = posixpath.basename(file.path).partition(".")[0]
        if file.change is Change.ADDED and _is_product_code(file.path) and _VAGUE.search(stem):
            yield change_finding(
                "vague-name",
                Severity.INFO,
                file.path,
                "The name of this new file does not say what belongs into it.",
            )


def _context(files: Sequence[FileDiff], context: str | None) -> Iterator[Finding]:
    if context is None or not files:
        return
    # A template and links are no explanation.
    text = _NO_REASON.sub("", _without_hidden(context[:_MAX_DESCRIPTION]))
    if len(" ".join(text.split())) < MIN_DESCRIPTION:
        yield change_finding(
            "no-context",
            Severity.LOW,
            max(sorted(files, key=lambda f: f.path), key=_changed).path,
            "The description does not say why this change is needed.",
            confidence=Confidence.HIGH,
        )


def _without_hidden(text: str) -> str:
    """The text without the comments of a template, which nobody sees."""

    first, *others = text.split("<!--")
    # Without an end, a comment goes on to the end of the text.
    return first + "".join(part.partition("-->")[2] for part in others)


def _plain(text: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in text)[:200]
