from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from codestrata.diff import parser
from codestrata.diff.parser import Change, DiffError, parse_diff

SIMPLE = b"""\
diff --git a/app.py b/app.py
index 111..222 100644
--- a/app.py
+++ b/app.py
@@ -2,3 +2,4 @@ def f():
 one
-two
+TWO
+three
 four
@@ -20,2 +21,1 @@
 x
-y
"""


def test_lines_have_the_numbers_of_both_sides() -> None:
    (file,) = parse_diff(SIMPLE).files
    assert (file.path, file.change, file.old_path) == ("app.py", Change.MODIFIED, None)
    assert list(file.added()) == [(3, "TWO"), (4, "three")]
    assert list(file.removed()) == [(3, "two"), (21, "y")]
    assert [file.old_line(n) for n in (1, 2, 3, 4, 5, 6, 21, 22)] == [
        1,
        2,
        None,
        None,
        4,
        5,
        20,
        22,
    ]


def test_code_that_looks_like_a_header_stays_code() -> None:
    diff = b"""\
--- a/q.sql
+++ b/q.sql
@@ -1,3 +1,3 @@
--- a/secret.py
-@@ -1 +1 @@
-diff --git a/x b/x
+++ b/other.py
+@@ -9 +9 @@
+diff --git a/y b/y
"""
    (file,) = parse_diff(diff).files
    assert file.path == "q.sql"
    assert [text for _, text in file.added()] == [
        "++ b/other.py",
        "@@ -9 +9 @@",
        "diff --git a/y b/y",
    ]
    assert [text for _, text in file.removed()][0] == "-- a/secret.py"


@pytest.mark.parametrize(
    ("diff", "message"),
    [
        (b"hello\n", "not a unified diff"),
        (SIMPLE.replace(b"-2,3 +2,4", b"-2,3 +2,3"), "other lines|more lines"),
        (SIMPLE.replace(b"-2,3 +2,4", b"-2,2 +2,3"), "more lines"),
        (SIMPLE.replace(b"-2,3 +2,4", b"-2,9 +2,9"), "other lines"),
        (SIMPLE.replace(b"-20,2 +21,1", b"-20,3 +21,2"), "not complete"),
        (b"@@ -1 +1 @@\n-a\n+b\n", "without a file"),
        (SIMPLE.replace(b"@@ -20,2 +21,1 @@", b"@@ nonsense"), "not the header"),
        (b"diff --cc a.py\n", "merge"),
        (SIMPLE.replace(b"@@ -2,3 +2,4 @@", b"@@@ -2,3 -2,3 +2,4 @@@"), "not the header"),
    ],
)
def test_a_diff_that_does_not_add_up_is_refused(diff: bytes, message: str) -> None:
    with pytest.raises(DiffError, match=message):
        parse_diff(diff)


def test_a_very_large_diff_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parser, "MAX_BYTES", 10)
    with pytest.raises(DiffError, match="larger"):
        parse_diff(SIMPLE)


def test_an_empty_diff_has_no_files() -> None:
    assert parse_diff(b"").files == parse_diff(b"\n").files == ()


def test_paths_outside_the_repository_are_counted_and_not_used() -> None:
    names = [b"../etc/passwd", b"/etc/passwd", b'"a/x\\033[2J"', b"C:\\x"]
    diff = b"".join(b"--- %s\n+++ %s\n@@ -1 +1 @@\n-a\n+b\n" % (name, name) for name in names)
    result = parse_diff(diff + SIMPLE)
    assert result.refused == len(names)
    assert [file.path for file in result.files] == ["app.py"]


def test_other_writers_of_diffs() -> None:
    plain = (
        b"diff -u -r old/a.txt new/a.txt\n--- src/a b.txt\t2026-01-01 10:00:00\n"
        b"+++ src/a b.txt\t2026-01-02 10:00:00\n@@ -1 +1 @@\n-a\n+b\n\\ No newline at end of file\n"
        b"Only in new: c\n"
    )
    assert [file.path for file in parse_diff(plain).files] == ["src/a b.txt"]
    mail = (
        b"From 123 Mon Sep 17\nSubject: x\n\n- a list\n+ in the message\n---\n a.py | 1 +\n\n"
        + SIMPLE
        + b"-- \n2.43.0\n\n"
    )
    assert len(parse_diff(mail).files) == 1
    # An editor removed the space of an empty line, and one wrote Windows line ends.
    empty = b"--- a/x\n+++ b/x\n@@ -1,2 +1,3 @@\n\n+b\n c\n"
    assert list(parse_diff(empty).files[0].added()) == [(2, "b")]
    windows = parse_diff(SIMPLE.replace(b"\n", b"\r\n")).files[0]
    assert (windows.path, len(windows.hunks)) == ("app.py", 2)
    blank = b"--- a/x\r\n+++ b/x\r\n@@ -1,2 +1,3 @@\r\n\r\n+b\r\n c\r\n"
    assert list(parse_diff(blank).files[0].added()) == [(2, "b\r")]


def _git(root: Path, *arguments: str) -> bytes:
    identity = ["-c", "user.name=A", "-c", "user.email=a@example.com"]
    return subprocess.run(
        ["git", *identity, *arguments], cwd=root, check=True, capture_output=True
    ).stdout


@pytest.mark.parametrize(
    "options",
    [
        [],
        ["-U0"],
        ["--no-prefix"],
        ["--src-prefix=i/", "--dst-prefix=w/"],
        ["-c", "core.quotePath=false"],
    ],
)
def test_what_git_writes(tmp_path: Path, options: list[str]) -> None:
    text = "".join(f"line {n}\n" for n in range(30))
    old = {
        "changed.py": text,
        "gone.py": "x\ny\n",
        "moved.py": text + "moved\n",
        "with space.txt": "a\n",
        "é.txt": "a\n",
        'quo"te\ttab.txt': "a\n",
        "image.bin": "\0\1",
        "no-end.txt": "a",
        "script.sh": "echo\n",
        "to-empty.txt": "a\n",
    }
    _git(tmp_path, "init", "-q")
    for name, content in old.items():
        (tmp_path / name).write_text(content)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "one")
    (tmp_path / "changed.py").write_text(text.replace("line 3\n", "").replace("line 20", "LINE"))
    (tmp_path / "gone.py").unlink()
    (tmp_path / "moved.py").rename(tmp_path / "new name.py")
    for name in ("with space.txt", "é.txt", 'quo"te\ttab.txt', "no-end.txt"):
        (tmp_path / name).write_text("b")
    (tmp_path / "image.bin").write_bytes(b"\0\2")
    (tmp_path / "script.sh").chmod(0o755)
    (tmp_path / "to-empty.txt").write_text("")
    (tmp_path / "empty.txt").write_text("")
    (tmp_path / "added.py").write_text("one\ntwo\n")
    _git(tmp_path, "add", "-A")
    first = [options.pop(0), options.pop(0)] if options[:1] == ["-c"] else []
    diff = parse_diff(_git(tmp_path, *first, "diff", "--cached", "-M", *options))
    files = {file.path: file for file in diff.files}
    # A control character in a name is refused.
    assert diff.refused == 1
    assert files.keys() == {
        "changed.py",
        "gone.py",
        "new name.py",
        "with space.txt",
        "é.txt",
        "image.bin",
        "no-end.txt",
        "script.sh",
        "to-empty.txt",
        "empty.txt",
        "added.py",
    }
    assert files["gone.py"].change is Change.DELETED
    assert files["added.py"].change is files["empty.txt"].change is Change.ADDED
    assert files["new name.py"].change is Change.RENAMED
    assert files["new name.py"].old_path == "moved.py"
    assert files["image.bin"].is_binary
    assert not files["script.sh"].hunks
    assert list(files["changed.py"].added()) == [(20, "LINE")]
    assert list(files["changed.py"].removed()) == [(4, "line 3"), (21, "line 20")]
    assert files["changed.py"].old_line(10) == 11
    assert files["changed.py"].old_line(2) == 2
