from __future__ import annotations

from pathlib import Path

import pytest
from tests.diff.repository import Repo

from codestrata.diff.changes import (
    ChangeError,
    Sides,
    read_commits,
    read_staged,
    write_policy,
    write_sides,
)
from codestrata.diff.parser import Change


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo", {"a.py": "a = 1\n", "b.py": "b = 1\n"})


def _sides(repo: Repo, change: str | None = None, max_bytes: int = 10_000) -> Sides:
    folder = repo.root.parent / "sides"
    folder.mkdir()
    found = read_commits(repo.root, change) if change else read_staged(repo.root)
    return write_sides(repo.root, found, folder, max_bytes)


def _files(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): path.read_text()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_the_index_of_git_counts_and_not_the_disk(repo: Repo) -> None:
    repo.stage({"a.py": "a = 2\n", "b.py": None, "c/d.py": "new\n"})
    (repo.root / "a.py").write_text("a = 3  # not staged\n")
    change = read_staged(repo.root)
    assert {f.path: f.change for f in change.diff.files} == {
        "a.py": Change.MODIFIED,
        "b.py": Change.DELETED,
        "c/d.py": Change.ADDED,
    }
    assert change.target is None
    sides = _sides(repo)
    assert _files(sides.before) == {"a.py": "a = 1\n", "b.py": "b = 1\n"}
    assert _files(sides.after) == {"a.py": "a = 2\n", "c/d.py": "new\n"}
    assert not sides.unread


def test_a_repository_without_a_commit(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "new")
    repo.stage({"a.py": "a = 1\n"})
    change = read_staged(repo.root)
    assert (change.base, len(change.diff.files)) == (None, 1)
    sides = _sides(repo)
    assert (_files(sides.before), _files(sides.after)) == ({}, {"a.py": "a = 1\n"})


def test_only_the_folder_that_is_checked_counts(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo", {"in/a.py": "1\n", "out.py": "1\n", "in/codestrata.toml": "\n"})
    repo.stage({"in/a.py": "2\n", "out.py": "2\n"})
    change = read_staged(repo.root / "in")
    assert [file.path for file in change.diff.files] == ["a.py"]
    folder = tmp_path / "sides"
    folder.mkdir()
    sides = write_sides(repo.root / "in", change, folder, 100)
    assert _files(sides.after) == {"a.py": "2\n"}
    assert _files(write_policy(repo.root / "in", change, folder)) == {"codestrata.toml": "\n"}


def test_a_renamed_file_can_be_compared_unless_it_becomes_something_else(repo: Repo) -> None:
    text = "".join(f"line = {n}\n" for n in range(20))
    repo.commit({"old.py": text, "tests/test_x.py": text + "# test\n"})
    (repo.root / "old.py").rename(repo.root / "new.py")
    (repo.root / "tests/test_x.py").rename(repo.root / "x.py")
    repo.git("add", "-A")
    sides = _sides(repo)
    assert _files(sides.before).keys() == {"new.py", "tests/test_x.py"}
    assert _files(sides.after).keys() == {"new.py", "x.py"}


def test_the_rules_of_before_count(repo: Repo) -> None:
    repo.commit({"codestrata.toml": "# old\n", ".codestrata/exceptions.yaml": "exceptions: []\n"})
    repo.stage({"codestrata.toml": "# new\n", ".codestrata/exceptions.yaml": None})
    sides = _sides(repo)
    assert _files(write_policy(repo.root, read_staged(repo.root), sides.after.parent)) == {
        "codestrata.toml": "# old\n",
        ".codestrata/exceptions.yaml": "exceptions: []\n",
    }
    # Each side gets its own index there.
    assert _files(sides.after).keys() == {"codestrata.toml"}


def test_rules_that_are_a_link_are_refused(repo: Repo) -> None:
    (repo.root / "codestrata.toml").symlink_to("a.py")
    repo.commit({})
    repo.stage({"a.py": "2\n"})
    with pytest.raises(ChangeError, match="link"):
        write_policy(repo.root, read_staged(repo.root), repo.root)


def test_links_and_large_files_are_not_written(repo: Repo) -> None:
    (repo.root / "link.py").symlink_to("/etc/passwd")
    repo.stage({"large.py": "x" * 200_000, "a.py": "2\n"})
    sides = _sides(repo)
    assert _files(sides.after) == {"a.py": "2\n"}
    assert sides.unread == {"large.py"}


def test_a_range_a_branch_and_a_pull_request(repo: Repo) -> None:
    start = repo.git("rev-parse", "HEAD")
    repo.git("checkout", "-q", "-b", "topic")
    topic = repo.commit({"a.py": "a = 2\n"}, "Why this is needed")
    repo.git("update-ref", "refs/pull/7/head", topic)
    repo.git("checkout", "-q", "main")
    main = repo.commit({"b.py": "b = 2\n"})
    for text in ("main...topic", "topic", "7", "#7", "https://github.com/o/r/pull/7/files"):
        change = read_commits(repo.root, text)
        assert (change.base, change.target) == (start, topic), text
        assert [file.path for file in change.diff.files] == ["a.py"]
        assert change.messages == ("Why this is needed",)
    exact = read_commits(repo.root, "main..topic")
    assert exact.base == main
    assert {file.path for file in exact.diff.files} == {"a.py", "b.py"}
    assert read_commits(repo.root, "topic..").target == main
    assert read_commits(repo.root, "7", base="topic").base == topic


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("nothing", "no commit nothing"),
        ("--output=x", "no commit"),
        ("main..--output=x", "no commit"),
        ("12", "git fetch origin pull/12/head"),
        ("https://github.com/o/r/pull/12", "git fetch"),
        ("a\nb", "no commit"),
    ],
)
def test_what_is_not_there_is_explained(repo: Repo, text: str, message: str) -> None:
    with pytest.raises(ChangeError, match=message):
        read_commits(repo.root, text)
    assert not (repo.root / "x").exists()


def test_unrelated_histories_and_a_missing_main_branch(repo: Repo) -> None:
    repo.git("checkout", "-q", "--orphan", "other")
    repo.commit({"a.py": "a = 5\n"})
    with pytest.raises(ChangeError, match="unshallow"):
        read_commits(repo.root, "main...other")
    repo.git("branch", "-q", "-D", "main")
    with pytest.raises(ChangeError, match="--base"):
        read_commits(repo.root, "other")


def test_a_conflict_is_refused(repo: Repo) -> None:
    repo.git("checkout", "-q", "-b", "topic")
    repo.commit({"a.py": "a = 2\n"})
    repo.git("checkout", "-q", "main")
    repo.commit({"a.py": "a = 3\n"})
    with pytest.raises(Exception, match="merge"):
        repo.git("merge", "topic")
    with pytest.raises(ChangeError, match=r"a\.py has a conflict"):
        read_staged(repo.root)


def test_without_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.setenv("PATH", "")
    with pytest.raises(ChangeError, match="git is not installed"):
        read_staged(tmp_path)


def test_the_repository_cannot_start_a_program(repo: Repo, tmp_path: Path) -> None:
    trap = tmp_path / "trap.sh"
    trap.write_text(f"#!/bin/sh\ntouch {tmp_path}/caught\ncat\n")
    trap.chmod(0o755)
    for name in ("diff.x.command", "diff.x.textconv", "filter.x.smudge", "diff.external"):
        repo.git("config", name, str(trap))
    repo.git("config", "core.fsmonitor", str(trap))
    (repo.root / ".gitattributes").write_text("*.py diff=x filter=x\n")
    repo.git("-c", "core.fsmonitor=false", "add", ".gitattributes")
    (repo.root / "a.py").write_text("a = 2\n")
    repo.git("-c", "core.fsmonitor=false", "add", "a.py")
    (tmp_path / "caught").unlink(missing_ok=True)
    sides = _sides(repo)
    assert _files(sides.after)["a.py"] == "a = 2\n"
    assert not (tmp_path / "caught").exists()
