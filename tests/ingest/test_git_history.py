from __future__ import annotations

import os
import random
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from codestrata.config import IngestConfig
from codestrata.db import FileHistory, open_index
from codestrata.ingest import git, git_history, ingest_repository
from codestrata.ingest.git_history import (
    Coverage,
    HistoryResult,
    ingest_history,
    modified_paths,
)

CONFIG = IngestConfig(max_workers=1)
DAY = 86_400
START = 1_700_000_000
UNKNOWN = FileHistory(None, None, None, None, None, None, None)


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.time = START
        root.mkdir(exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *arguments: str, author: str = "Ada <ada@example.com>") -> str:
        name, _, email = author.partition(" <")
        identity = {
            f"GIT_{role}_{key}": value
            for role in ("AUTHOR", "COMMITTER")
            for key, value in (
                ("NAME", name),
                ("EMAIL", email.rstrip(">")),
                ("DATE", f"@{self.time} +0000"),
            )
        }
        environment = os.environ | identity | {"GIT_CONFIG_GLOBAL": os.devnull}
        arguments = ("-c", "protocol.file.allow=always", *arguments)
        done = subprocess.run(
            ["git", *arguments], cwd=self.root, env=environment, check=True, capture_output=True
        )
        return done.stdout.decode().strip()

    def write(self, path: str, text: str) -> None:
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_bytes(text.encode())

    def commit(self, message: str = "change", *, author: str = "Ada <ada@example.com>") -> str:
        self.time += DAY
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message, author=author)
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo")


def read(root: Path) -> tuple[HistoryResult, dict[str, FileHistory], dict[str, int | None]]:
    with open_index(root, fresh=True) as index:
        ingest_repository(root, index, CONFIG)
        result = ingest_history(root, index)
        columns = ", ".join(FileHistory._fields)
        rows = index.connection.execute(f"SELECT path, {columns} FROM files").fetchall()
        churn = dict(index.connection.execute("SELECT id, churn_12m FROM symbols").fetchall())
    return result, {row[0]: FileHistory(*row[1:]) for row in rows}, churn


def body(lines: int, tag: str = "x") -> str:
    return "".join(f"    {tag}{number} = {number}\n" for number in range(lines))


def test_churn_ownership_and_fixes(repo: Repo) -> None:
    repo.write("a.py", "one\ntwo\nthree\n")
    repo.write("same.py", "")
    repo.commit("Add a")
    repo.write("a.py", "one\nTWO\nthree\n")
    repo.commit("Fix the second line", author="Bob <BOB@example.com>")
    repo.write("a.py", "one\nTWO\nthree\nfour\n")
    head = repo.commit("Add more", author="Bobby <bob@example.com>")
    result, files, _ = read(repo.root)
    assert result == HistoryResult(head, Coverage.COMPLETE, 3, True)
    # Bob and Bobby have one address. Both have three lines, and the address decides.
    assert files["a.py"] == FileHistory(6, 3, 1, repo.time, "Ada", 0.5, 1)
    # A file without changed lines has no owner.
    assert files["same.py"] == FileHistory(0, 1, 0, START + DAY, None, None, None)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("fix: total", 1),
        ("Fixed the total", 1),
        ("hotfix total", 1),
        ('Revert "Add total"', 1),
        ("Bump x for CVE-2026-1234", 1),
        ("Handle zero\n\nFixes #12", 1),
        ("Handle zero\n\nThis reverts commit abc.", 1),
        ("Add a prefix and suffix", 0),
        ("Add fixtures", 0),
        ("Add total\n\nA later change will fix the rest.", 0),
        ("Add total\n\nCloses #12", 0),
    ],
)
def test_words_that_mark_a_fix(repo: Repo, message: str, expected: int) -> None:
    repo.write("a.py", "one\n")
    repo.commit(message)
    assert read(repo.root)[1]["a.py"].bugfix_commits_12m == expected


def test_no_address_is_stored(repo: Repo) -> None:
    repo.write("a.py", "one\n")
    repo.commit(author="ada@example.com <ada@example.com>")
    assert read(repo.root)[1]["a.py"].top_owner == "ada"
    assert b"@example.com" not in (repo.root / ".codestrata/index.db").read_bytes()


def test_the_mailmap_joins_authors(repo: Repo) -> None:
    repo.write(".mailmap", "Ada L <ada@example.com> <old@example.com>\n")
    repo.write("a.py", "one\n")
    repo.commit()
    repo.write("a.py", "two\n")
    repo.commit(author="A <old@example.com>")
    history = read(repo.root)[1]["a.py"]
    assert (history.top_owner, history.owner_share, history.contributors_50pct) == ("Ada L", 1, 1)


def test_renames_keep_the_history(repo: Repo) -> None:
    text = f"def f():\n{body(20)}"
    other = f"def g():\n{body(20, 'other')}"
    repo.write("a.py", text)
    repo.write("b.py", other)
    repo.commit()
    # Both files swap their names, which needs a third one.
    for old, new in (("a.py", "t.py"), ("b.py", "a.py"), ("t.py", "b.py")):
        repo.git("mv", old, new)
        repo.commit()
    repo.git("mv", "b.py", "c d.py")
    repo.commit()
    # A new file with an old name has its own history.
    repo.write("b.py", "new = 1\n")
    repo.commit()
    _, files, churn = read(repo.root)
    assert {path: history.churn_12m for path, history in files.items()} == {
        "a.py": 21,
        "b.py": 1,
        "c d.py": 21,
    }
    assert files["c d.py"].commits_12m == 4
    assert churn == {"a.py::g": 21, "c d.py::f": 21}


def test_only_the_last_12_months_count(repo: Repo) -> None:
    repo.write("a.py", "def f():\n    return 1\n")
    repo.commit()
    repo.time += 400 * DAY
    repo.write("a.py", "def f():\n    return 2\n")
    repo.commit()
    result, files, churn = read(repo.root)
    assert (result.commits, files["a.py"].churn_12m, churn) == (1, 2, {"a.py::f": 2})


def test_binary_files_have_no_churn(repo: Repo) -> None:
    repo.write("logo.png", "\0")
    repo.commit()
    history = read(repo.root)[1]["logo.png"]
    assert (history.churn_12m, history.commits_12m, history.top_owner) == (None, 1, None)


def test_strange_names_and_messages(repo: Repo) -> None:
    names = ["ü.py", "a b.py", "a => b.py", "{x => y}.py", 'q".py', "-r.py"]
    for name in names:
        repo.write(name, "def f():\n    return 1\n")
    repo.commit(f"Add\n\n{'a' * 40}\n1\t2\ta.py")
    _, files, churn = read(repo.root)
    assert {name: files[name].churn_12m for name in names} == dict.fromkeys(names, 2)
    # Git writes this name in another form in a patch, so the history of its symbols is left out.
    assert {i for i, lines in churn.items() if lines != 2} == {'q".py::f'}
    assert churn['q".py::f'] is None


def test_files_that_change_together(repo: Repo) -> None:
    for number in range(4):
        repo.write("a.py", f"{number}\n")
        repo.write("b.py", f"{number}\n")
        if number < 2:
            repo.write("c.py", f"{number}\n")
        repo.commit()
    repo.write("a.py", "last\n")
    repo.commit()
    many = range(git_history.MAX_COUPLED_FILES + 1)
    for number in range(3):
        for name in many:
            repo.write(f"many/{name}.txt", f"{number}\n")
        repo.commit()
    with open_index(repo.root, fresh=True) as index:
        ingest_repository(repo.root, index, CONFIG)
        ingest_history(repo.root, index)
        rows = index.connection.execute("SELECT * FROM git_cochange").fetchall()
    assert rows == [("a.py", "b.py", 4, 0.8)]


def test_lines_are_followed_to_their_function(repo: Repo) -> None:
    first, second = f"def f():\n{body(3)}", f"def g():\n{body(3, 'y')}"
    repo.write("a.py", f"{first}\n\n{second}")
    repo.commit()
    # Lines above both functions move them.
    repo.write("a.py", f"import os\n\n\n{first}\n\n{second}")
    repo.commit()
    second = second.replace("y1 = 1", "y1 = 7\n    more = 1")
    repo.write("a.py", f"import os\n\n\n{first}\n\n{second}")
    repo.commit()
    first = first.replace("    x1 = 1\n", "")
    repo.write("a.py", f"{first}\n\n{second}")
    repo.commit()
    assert read(repo.root)[2] == {"a.py::f": 4 + 1, "a.py::g": 4 + 3}


def test_changes_of_a_merge_count_once(repo: Repo) -> None:
    repo.write("a.py", f"def f():\n{body(3)}\n\ndef g():\n{body(3, 'y')}")
    repo.commit()
    repo.git("checkout", "-q", "-b", "side")
    repo.write("a.py", f"def f():\n{body(3)}\n\ndef g():\n{body(5, 'y')}")
    repo.commit("Fix it")
    repo.git("checkout", "-q", "main")
    repo.write("b.py", "one\n")
    repo.commit()
    repo.git("merge", "-q", "--no-ff", "-m", "Merge fix", "side")
    result, files, churn = read(repo.root)
    assert result.commits == 3
    assert files["a.py"][:3] == (12, 2, 1)
    assert churn == {"a.py::f": 4, "a.py::g": 6}


def test_random_edits_reach_the_right_function(tmp_path: Path) -> None:
    """Every edit here writes new unique lines, so what it changed is known."""

    for seed in range(4):
        repo = Repo(tmp_path / str(seed))
        choose = random.Random(seed)
        unique = iter(range(10**6))
        functions: dict[str, list[str]] = {}
        expected: Counter[str] = Counter()

        def line(unique: object = unique) -> str:
            return f"    v = {next(unique)}\n"  # type: ignore[call-overload]

        for _ in range(25):
            for _ in range(choose.randint(1, 3)):
                name = choose.choice([*functions, ""])
                if not name:
                    name = f"f{next(unique)}"
                    functions[name] = [line() for _ in range(4)]
                    expected[name] = 5
                elif len(functions) > 3 and choose.random() < 0.2:
                    del functions[name]
                    del expected[name]
                else:
                    lines = functions[name]
                    at = choose.randrange(1, len(lines))
                    if choose.random() < 0.6 or len(lines) < 4:
                        lines.insert(at, line())
                        expected[name] += 1
                    else:
                        # Not the last line: see `_Lines._count`.
                        del lines[min(at, len(lines) - 2)]
                        expected[name] += 1
                texts = [f"def {n}():\n{''.join(ls)}\n" for n, ls in functions.items()]
                repo.write("a.py", "".join(texts))
                repo.commit()
        churn = read(repo.root)[2]
        assert churn == {f"a.py::{name}": lines for name, lines in expected.items()}


def test_an_unchanged_repository_is_not_read_again(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.write("a.py", "def f():\n    return 1\n")
    repo.commit()
    with open_index(repo.root, fresh=True) as index:
        ingest_repository(repo.root, index, CONFIG)
        first = ingest_history(repo.root, index)
        ingest_repository(repo.root, index, CONFIG)
        with monkeypatch.context() as patch:
            patch.setattr(git_history, "_commits", None)
            assert ingest_history(repo.root, index) == first
        # New facts of a file have no history yet.
        repo.write("b.py", "one\n")
        ingest_repository(repo.root, index, CONFIG)
        assert index.get_meta("history") == ""
        assert ingest_history(repo.root, index) == first


def test_what_is_not_in_the_commit_is_unknown(repo: Repo) -> None:
    repo.write("a.py", "def f():\n    return 1\n")
    repo.write("same.py", "def f():\n    return 1\n")
    repo.commit()
    repo.write("a.py", "def new():\n    return 1\n\n\ndef f():\n    return 1\n")
    repo.write("new.py", "def f():\n    return 1\n")
    _, files, churn = read(repo.root)
    assert files["new.py"] == UNKNOWN
    # The file has a history, but its lines have moved.
    assert files["a.py"].churn_12m == 2
    assert churn == {"a.py::new": None, "a.py::f": None, "same.py::f": 2, "new.py::f": None}


def test_a_folder_without_its_own_history(repo: Repo) -> None:
    repo.write("a.py", "one\n")
    repo.commit()
    repo.write("unpacked/b.py", "one\n")
    result, files, _ = read(repo.root / "unpacked")
    assert (result.coverage, files["b.py"]) == (Coverage.MISSING, UNKNOWN)


def test_a_deleted_file_leaves_nothing_to_the_next_one(repo: Repo) -> None:
    repo.write("y.py", body(100, "y"))
    repo.commit(author="Bob <bob@example.com>")
    (repo.root / "y.py").unlink()
    repo.commit(author="Bob <bob@example.com>")
    repo.write("x.py", body(10))
    repo.commit()
    repo.git("mv", "x.py", "y.py")
    repo.commit()
    history = read(repo.root)[1]["y.py"]
    assert (history.churn_12m, history.top_owner, history.owner_share) == (10, "Ada", 1)


def test_an_edit_on_a_branch_follows_a_rename(repo: Repo) -> None:
    repo.write("a.py", body(20))
    repo.commit()
    repo.git("checkout", "-q", "-b", "side")
    repo.git("checkout", "-q", "main")
    repo.git("mv", "a.py", "b.py")
    repo.commit()
    repo.git("checkout", "-q", "side")
    repo.write("a.py", body(22))
    repo.commit("Fix it")
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-ff", "-m", "Merge", "side")
    assert read(repo.root)[1]["b.py"][:3] == (22, 3, 1)


def test_a_shim_does_not_count_for_the_renamed_file(repo: Repo) -> None:
    repo.write("a.py", body(20))
    repo.commit()
    repo.git("mv", "a.py", "b.py")
    repo.commit()
    renamed = repo.time
    repo.write("a.py", "from b import *\n")
    repo.commit()
    (repo.root / "a.py").unlink()
    repo.commit()
    history = read(repo.root)[1]["b.py"]
    assert (*history[:3], history.last_commit_unix) == (20, 2, 0, renamed)


def test_the_same_rename_on_two_branches(repo: Repo) -> None:
    repo.write("a.py", body(20))
    repo.commit()
    repo.git("checkout", "-q", "-b", "side")
    repo.git("mv", "a.py", "b.py")
    repo.commit()
    repo.git("checkout", "-q", "main")
    repo.git("mv", "a.py", "b.py")
    repo.commit()
    repo.git("merge", "-q", "--no-ff", "-m", "Merge", "side")
    history = read(repo.root)[1]["b.py"]
    assert (*history[:3], history.top_owner) == (20, 3, 0, "Ada")


def test_a_file_that_moves_back_and_forth_is_read_quickly(repo: Repo) -> None:
    commits = (
        git_history._Commit(str(n), (str(n + 1),), 1, "A", "a", False, [(new, old, 0)])
        for n in range(20_000)
        for new, old in ([("a", "b"), ("b", "a")][n % 2],)
    )
    history = git_history._follow(commits, ["a"], False)
    assert history.files["a"].found().commits == 20_000


def test_too_many_edits_are_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_history, "_MAX_EDITS", 3)
    edits = [("a", None, 1), ("b", None, 1)]
    commits = [
        git_history._Commit(str(n), (str(n + 1),), 1, "A", "a", False, [*edits]) for n in range(9)
    ]
    history = git_history._follow(commits, ["a"], False)
    assert (history.is_partial, history.files["a"].commits) == (True, 1)


def test_a_link_that_became_a_file(repo: Repo) -> None:
    repo.write("b.py", "one\n")
    (repo.root / "a.py").symlink_to("b.py")
    repo.commit()
    (repo.root / "a.py").unlink()
    repo.write("a.py", "def f():\n    return 1\n")
    repo.commit()
    assert read(repo.root)[2] == {"a.py::f": 2}


def test_attributes_that_hide_a_patch(repo: Repo) -> None:
    repo.write("a.py", "def f():\n    return 1\n")
    repo.commit()
    repo.write(".gitattributes", "*.py -diff\n")
    repo.commit()
    _, files, churn = read(repo.root)
    assert (files["a.py"].churn_12m, churn) == (None, {"a.py::f": None})


def test_long_lines(repo: Repo) -> None:
    long = "x" * 200_000
    repo.write("a.py", f"def f():\n    a = '{long}'\n    return a\n\n\ndef g():\n    return 1")
    repo.commit()
    repo.write("a.py", f"def f():\n    a = '{long}y'\n    return a\n\n\ndef g():\n    return 2")
    repo.commit()
    assert read(repo.root)[2] == {"a.py::f": 5, "a.py::g": 4}


@pytest.mark.parametrize("time", ["1", "9" * 30, "9" * 5000], ids=len)
def test_strange_dates(repo: Repo, time: str) -> None:
    repo.write("a.py", "one\n")
    repo.git("add", "-A")
    tree = repo.git("write-tree")
    person = f"A <a@example.com> {time} +0000"
    raw = repo.root.parent / "commit"
    raw.write_text(f"tree {tree}\nauthor {person}\ncommitter {person}\n\nmessage\n")
    options = ("-t", "commit", "-w", "--literally")
    head = repo.git("hash-object", *options, str(raw))
    repo.git("reset", "-q", "--hard", head)
    history = read(repo.root)[1]["a.py"]
    if time == "1":
        assert (history.churn_12m, history.last_commit_unix) == (1, 1)
    else:
        assert history.last_commit_unix is None


def test_replaced_commits_are_not_used(repo: Repo) -> None:
    repo.write("a.py", "one\n")
    head = repo.commit()
    repo.write("a.py", "two\n")
    other = repo.commit()
    repo.git("reset", "-q", "--hard", head)
    repo.git("replace", head, other)
    repo.write("a.py", "two\n")
    with open_index(repo.root, fresh=True) as index:
        ingest_repository(repo.root, index, CONFIG)
        assert modified_paths(repo.root, index, head) == {"a.py"}


def test_the_configuration_of_the_user_changes_nothing(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "def f():\n    a = 1\n    return a\n\n\ndef {}():\n    a = 1\n    return a\n"
    repo.write("a.py", text.format("g"))
    repo.commit(author="Zoë <zoe@example.com>")
    repo.write("a.py", text.format("h") + "\n\n" + text[text.index("def {}") :].format("g"))
    repo.commit(author="Zoë <zoe@example.com>")
    expected = read(repo.root)
    home = tmp_path / "home"
    home.mkdir()
    (home / "map").write_text("Other <zoe@example.com>\n")
    (home / "attributes").write_text("*.py -diff\n")
    (home / ".gitconfig").write_text(
        f"[mailmap]\nfile = {home}/map\n[core]\nattributesFile = {home}/attributes\n"
        "[diff]\nindentHeuristic = false\nnoprefix = false\nrenames = false\n"
        f"orderFile = {home}/missing\ncontext = 9\nalgorithm = patience\n"
        "[i18n]\nlogOutputEncoding = latin1\n[log]\nshowSignature = true\n"
        "[color]\nui = always\n[format]\npretty = oneline\n"
    )
    monkeypatch.setenv("HOME", str(home))
    assert read(repo.root) == expected
    assert expected[1]["a.py"].top_owner == "Zoë"


def test_a_git_program_in_the_repository_is_not_started(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.write("a.py", "one\n")
    marker = tmp_path / "started"
    repo.write("git", f"#!/bin/sh\ntouch {marker}\n")
    (repo.root / "git").chmod(0o755)
    repo.commit()
    path = os.environ["PATH"]
    monkeypatch.chdir(repo.root)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", path]))
    assert read(repo.root)[0].coverage is Coverage.COMPLETE
    monkeypatch.setenv("PATH", str(repo.root))
    assert read(repo.root)[0].coverage is Coverage.MISSING
    assert not marker.exists()


def test_a_file_named_head(repo: Repo) -> None:
    repo.write("HEAD", "one\n")
    repo.commit()
    assert read(repo.root)[0].coverage is Coverage.COMPLETE


def test_without_git_everything_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.py").write_text("def f():\n    return 1\n")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    for path in (os.environ["PATH"], ""):
        monkeypatch.setenv("PATH", path)
        result, files, churn = read(tmp_path)
        assert result == HistoryResult(None, Coverage.MISSING)
        assert (files["a.py"], churn) == (UNKNOWN, {"a.py::f": None})


def test_a_shallow_clone_does_not_invent_changes(repo: Repo, tmp_path: Path) -> None:
    for number in range(4):
        repo.write("a.py", f"def f():\n    return {number}\n")
        repo.commit()
    for depth, commits in ((1, 0), (3, 2)):
        root = tmp_path / f"clone{depth}"
        repo.git("clone", "-q", f"--depth={depth}", repo.root.as_uri(), str(root))
        result, files, churn = read(root)
        assert result.commits == commits
        if commits:
            assert result.coverage is Coverage.PARTIAL
            assert (files["a.py"].churn_12m, churn) == (4, {"a.py::f": 4})
        else:
            assert result.coverage is Coverage.MISSING
            assert (files["a.py"], churn) == (UNKNOWN, {"a.py::f": None})


def test_a_long_history_is_partial(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_history, "MAX_COMMITS", 2)
    for number in range(4):
        repo.write("a.py", f"{number}\n")
        repo.commit()
    result, files, _ = read(repo.root)
    assert (result.coverage, result.commits) == (Coverage.PARTIAL, 2)
    assert files["a.py"].commits_12m == 2


def test_a_folder_of_a_repository(repo: Repo) -> None:
    repo.write("app/a.py", "def f():\n    return 1\n")
    repo.write("a.py", "one\n")
    head = repo.commit()
    _, files, churn = read(repo.root / "app")
    assert (files["a.py"].churn_12m, churn) == (2, {"a.py::f": 2})
    with open_index(repo.root / "app", fresh=False) as index:
        assert modified_paths(repo.root / "app", index, head) == frozenset()


def test_the_configuration_of_the_repository_starts_nothing(repo: Repo, tmp_path: Path) -> None:
    marker = tmp_path / "started"
    script = tmp_path / "script.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    script.chmod(0o755)
    repo.write(".gitattributes", "*.py diff=x filter=x\n")
    repo.write("a.py", "def f():\n    return 1\n")
    repo.commit()
    for name in (
        "core.fsmonitor",
        "core.pager",
        "core.sshCommand",
        "diff.external",
        "diff.x.command",
        "diff.x.textconv",
        "filter.x.clean",
        "filter.x.process",
        "gpg.program",
    ):
        repo.git("config", name, str(script))
    repo.git("config", "log.showSignature", "true")
    (repo.root / "a.py").write_text("def f():\n    return 2\n")
    result, files, _ = read(repo.root)
    assert result.head and files["a.py"].churn_12m == 2
    with open_index(repo.root, fresh=False) as index:
        assert modified_paths(repo.root, index, result.head) == {"a.py"}
    assert not marker.exists()


def test_missing_objects_are_not_downloaded(repo: Repo, tmp_path: Path) -> None:
    for number in range(2):
        repo.write("a.py", f"def f():\n    return {number}\n")
        repo.commit()
    repo.git("config", "uploadpack.allowFilter", "true")
    root = tmp_path / "clone"
    repo.git("clone", "-q", "--filter=blob:none", repo.root.as_uri(), str(root))
    result, files, churn = read(root)
    assert result.coverage is Coverage.MISSING
    assert (files["a.py"], churn) == (UNKNOWN, {"a.py::f": None})


def test_variables_of_git_are_ignored(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.write("a.py", "one\n")
    head = repo.commit()
    monkeypatch.setenv("GIT_DIR", "/nowhere")
    assert read(repo.root)[0].head == head


def test_a_slow_git_is_stopped(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.write("a.py", "one\n")
    repo.commit()
    with open_index(repo.root, fresh=True) as index:
        ingest_repository(repo.root, index, CONFIG)
        with monkeypatch.context() as patch:
            patch.setattr(git, "_TIMEOUT_SECONDS", 0.0)
            assert ingest_history(repo.root, index).coverage is Coverage.MISSING
        # The next run is not bound to a temporary failure.
        assert ingest_history(repo.root, index).coverage is Coverage.COMPLETE


def test_modified_paths(repo: Repo) -> None:
    for name in ("same.py", "edited.py", "windows.py"):
        repo.write(name, "one\ntwo\n")
    head = repo.commit()
    repo.write("edited.py", "one\n")
    repo.write("windows.py", "one\r\ntwo\r\n")
    repo.write("new.py", "one\n")
    with open_index(repo.root, fresh=True) as index:
        ingest_repository(repo.root, index, CONFIG)
        assert modified_paths(repo.root, index, head) == {"edited.py", "new.py"}
        # The index has another content than the disk.
        repo.write("same.py", "other\n")
        assert "same.py" in modified_paths(repo.root, index, head)
        assert len(modified_paths(repo.root, index, "f" * 40)) == 4


@pytest.mark.parametrize("others", [0, 3, 6])
def test_unrelated_files_on_a_branch_change_no_names(repo: Repo, others: int) -> None:
    names = [f"o{number}.py" for number in range(6)]
    for name in ("a.py", *names):
        repo.write(name, body(3, name[:2]))
    base = repo.commit()
    repo.git("checkout", "-q", "-b", "feature")
    repo.write("b.py", body(30))
    repo.commit()
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-ff", "-m", "merge", "feature")
    for name in names[:others]:
        repo.write(name, body(4, name[:2]))
    repo.commit()
    # Another branch uses the name `b.py` for a moment.
    repo.git("checkout", "-q", "-b", "other", base)
    repo.git("mv", "a.py", "b.py")
    repo.commit()
    repo.git("mv", "b.py", "z.py")
    repo.commit()
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "-m", "merge", "other")
    files = read(repo.root)[1]
    assert (files["b.py"].churn_12m, files["b.py"].commits_12m) == (30, 1)
    assert (files["z.py"].churn_12m, files["z.py"].commits_12m) == (3, 3)


@pytest.mark.parametrize("others", [0, 1, 4])
def test_a_shim_and_an_edit_on_a_branch(repo: Repo, others: int) -> None:
    names = [f"o{number}.py" for number in range(4)]
    for name in ("a.py", *names):
        repo.write(name, body(20, name[:2]))
    base = repo.commit()
    repo.git("mv", "a.py", "b.py")
    repo.commit()
    repo.write("a.py", "from b import *\n")
    repo.commit()
    repo.git("checkout", "-q", "-b", "side", base)
    for name in ("a.py", *names[:others]):
        repo.write(name, body(19, name[:2]) + "    last = 1\n")
    repo.commit()
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "-X", "ours", "-s", "ours", "-m", "merge", "side")
    files = read(repo.root)[1]
    assert (files["b.py"].churn_12m, files["b.py"].commits_12m) == (20, 2)
    # The edit on the branch had the name that belongs to the shim today.
    assert (files["a.py"].churn_12m, files["a.py"].commits_12m) == (3, 2)


def test_a_replaced_file_and_an_edit_on_a_branch(repo: Repo) -> None:
    bob = "Bob <bob@example.com>"
    repo.write("y.py", body(100, "y"))
    repo.commit(author=bob)
    repo.write("x.py", body(10))
    base = repo.commit()
    repo.git("rm", "-q", "y.py")
    repo.commit()
    repo.git("mv", "x.py", "y.py")
    repo.commit()
    repo.git("checkout", "-q", "-b", "side", base)
    repo.write("y.py", body(99, "y") + "    last = 1\n")
    repo.commit(author=bob)
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "-s", "ours", "-m", "merge", "side")
    file = read(repo.root)[1]["y.py"]
    # Only the edit on the branch, which had the same name, counts too.
    assert (file.churn_12m, file.top_owner) == (12, "Ada")


def test_a_merge_with_many_parents_is_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_history, "_MAX_NAMES", 1_000)
    edits = [(f"{number}.py", None, 1) for number in range(100)]
    parents = tuple(f"p{number}" for number in range(5_000))
    copied = 0

    class Names(dict[str, object]):
        def __init__(self, names: dict[str, object]) -> None:
            nonlocal copied
            copied += len(names)
            super().__init__(names)

    monkeypatch.setattr(git_history, "dict", Names, raising=False)
    commits = [
        git_history._Commit("a", ("m",), START, "Ada", "a", False, edits),
        git_history._Commit("m", parents, START, "Ada", "a", False),
        git_history._Commit("p0", (), START, "Ada", "a", False, edits),
    ]
    assert git_history._follow(commits, [], False).is_partial
    assert copied <= 1_200


def test_a_file_with_a_binary_change_has_no_owner(repo: Repo) -> None:
    (repo.root / "a.cs").write_bytes("class A { }\n".encode("utf-16"))
    repo.commit(author="Bob <bob@example.com>")
    repo.write("a.cs", "class A { }\n")
    repo.commit()
    repo.write("a.cs", "class A { int a; }\n")
    repo.commit()
    assert read(repo.root)[1]["a.cs"][-3:] == (None, None, None)


def test_a_credential_as_the_name_of_an_author(repo: Repo) -> None:
    token = "ghp_" + "a1B2" * 9
    repo.write("a.py", "one\n")
    repo.commit(author=f"{token} <ci@example.com>")
    repo.write("b.py", "one\n")
    repo.commit(author="https://u:hunter2pass@example.com <b@example.com>")
    read(repo.root)
    content = (repo.root / ".codestrata/index.db").read_bytes()
    assert token.encode() not in content and b"hunter2pass" not in content


def test_authors_without_an_address(repo: Repo) -> None:
    repo.write("a.py", body(10))
    repo.commit(author="Ada <>")
    repo.write("a.py", body(20))
    repo.commit(author="Bob <>")
    assert read(repo.root)[1]["a.py"].owner_share == 0.5


def test_two_branches_that_rename_a_file_differently(repo: Repo) -> None:
    repo.write("utils.py", body(20))
    base = repo.commit()
    repo.git("mv", "utils.py", "helpers.py")
    repo.commit()
    repo.git("checkout", "-q", "-b", "side", base)
    repo.git("mv", "utils.py", "tools.py")
    repo.commit()
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "-s", "ours", "-m", "merge", "side")
    repo.git("mv", "helpers.py", "tools.py")
    repo.commit()
    file = read(repo.root)[1]["tools.py"]
    assert (file.churn_12m, file.commits_12m) == (20, 4)
