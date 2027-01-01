from __future__ import annotations

import errno
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from codestrata.config import IngestConfig
from codestrata.contracts import ParseStatus, Role
from codestrata.ingest.traverse import (
    Skipped,
    Walk,
    detect_language,
    detect_role,
    read_file,
    walk_repository,
)


def write(root: Path, *paths: str, content: bytes = b"x = 1\n") -> None:
    for path in paths:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(content)


def walk(root: Path, *exclude: str, limit: int = 1000) -> Walk:
    return walk_repository(root, IngestConfig(exclude=exclude, max_file_bytes=limit))


def paths(result: Walk) -> list[str]:
    return [file.path for file in result.files]


def test_files_are_sorted_and_described(tmp_path: Path) -> None:
    write(tmp_path, "b/a.py", "a.go", "b.py", content=b"one\ntwo")
    result = walk(tmp_path)
    assert paths(result) == ["a.go", "b.py", "b/a.py"]
    go, python = result.files[:2]
    assert (go.language, go.loc, go.parse_status) == ("go", 2, ParseStatus.UNSUPPORTED)
    assert go.nloc is None
    assert (python.language, python.parse_status) == ("python", ParseStatus.UNKNOWN)
    assert python.sha256 == hashlib.sha256(b"one\ntwo").hexdigest()
    assert result.skipped == ()


def test_a_missing_root_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(NotADirectoryError):
        walk(tmp_path / "missing")


@pytest.mark.parametrize(
    ("content", "lines"), [(b"", 0), (b"a", 1), (b"a\n", 1), (b"a\n\nb", 3), (b"\0\n\n", 0)]
)
def test_line_counts(tmp_path: Path, content: bytes, lines: int) -> None:
    write(tmp_path, "a.txt", content=content)
    assert walk(tmp_path).files[0].loc == lines


def test_large_files_are_listed_without_a_hash(tmp_path: Path) -> None:
    write(tmp_path, "exact.py", content=b"x" * 10)
    write(tmp_path, "large.bin", "large.py", content=b"x" * 11)
    exact, *large = walk(tmp_path, limit=10).files
    assert exact.sha256
    assert [(f.sha256, f.loc, f.parse_status) for f in large] == [("", 0, ParseStatus.UNKNOWN)] * 2


def test_dependencies_and_caches_are_not_entered(tmp_path: Path) -> None:
    write(tmp_path, "node_modules/a.js", "x/.venv/b.py", ".git/config", ".codestrata/index.db")
    write(tmp_path, "sub/.git", "src/venv.py", "git/a.py")
    assert paths(walk(tmp_path)) == ["git/a.py", "src/venv.py"]


@pytest.mark.parametrize(
    ("pattern", "left"),
    [
        ("a", ["ab/x.py", "b/a/x.py", "b/y.ts"]),
        ("a/", ["ab/x.py", "b/a/x.py", "b/y.ts"]),
        ("**/a", ["ab/x.py", "b/y.ts"]),
        ("*.py", ["b/y.ts"]),
        ("b/*.ts", ["a/x.py", "ab/x.py", "b/a/x.py"]),
        ("/", ["a/x.py", "ab/x.py", "b/a/x.py", "b/y.ts"]),
    ],
)
def test_exclude_patterns(tmp_path: Path, pattern: str, left: list[str]) -> None:
    write(tmp_path, "a/x.py", "ab/x.py", "b/a/x.py", "b/y.ts")
    assert paths(walk(tmp_path, pattern)) == left


def test_links_are_never_followed(tmp_path: Path) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    write(outside, "secret.py")
    write(root, "real.py")
    (root / "directory").symlink_to(outside)
    (root / "file.py").symlink_to(outside / "secret.py")
    (root / "loop").symlink_to(root)
    result = walk(root)
    assert paths(result) == ["real.py"]
    reason = "link or special file"
    assert result.skipped == tuple(Skipped(p, reason) for p in ("directory", "file.py", "loop"))


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs O_NOFOLLOW")
def test_reading_refuses_a_file_that_became_a_link(tmp_path: Path) -> None:
    write(tmp_path, "real.py")
    (tmp_path / "link.py").symlink_to(tmp_path / "real.py")
    assert read_file(tmp_path / "real.py", 100) == b"x = 1\n"
    assert read_file(tmp_path / "link.py", 100) is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_named_pipes_do_not_block(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe.py")
    result = walk(tmp_path)
    assert result.files == ()
    assert [item.path for item in result.skipped] == ["pipe.py"]


@pytest.mark.skipif(os.name == "nt", reason="Windows forbids these names")
@pytest.mark.parametrize(
    ("name", "shown"),
    [
        (b"a\\b.py", "a\\b.py"),
        (b"C:x.py", "C:x.py"),
        (b"\x1b[31m.py", "\\x1b[31m.py"),
        (b"a\nb.py", "a\\x0ab.py"),
        (b"a.py::f", "a.py::f"),
        (b"bad\xff.py", "bad\\udcff.py"),
        (b"\\\x1b[31m.py", "\\\\x1b[31m.py"),
    ],
)
def test_unsafe_names_are_skipped_and_reported(tmp_path: Path, name: bytes, shown: str) -> None:
    try:
        descriptor = os.open(os.fsencode(tmp_path) + b"/" + name, os.O_CREAT | os.O_WRONLY)
    except OSError as error:
        if error.errno != errno.EILSEQ:
            raise
        pytest.skip("this file system, such as APFS, only allows UTF-8 names")
    os.close(descriptor)
    result = walk(tmp_path)
    assert result.files == ()
    assert [item.path for item in result.skipped] == [shown]
    assert result.skipped[0].reason.startswith("path must ")


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads all files")
def test_unreadable_files_and_directories_are_reported(tmp_path: Path) -> None:
    write(tmp_path, "file.py", "closed/a.py")
    (tmp_path / "file.py").chmod(0)
    (tmp_path / "closed").chmod(0)
    try:
        result = walk(tmp_path)
    finally:
        (tmp_path / "closed").chmod(0o700)
    assert [(f.path, f.sha256, f.parse_status) for f in result.files] == [
        ("file.py", "", ParseStatus.UNKNOWN)
    ]
    assert [item.path for item in result.skipped] == ["closed"]


@pytest.mark.parametrize(
    ("path", "role"),
    [
        ("src/app.py", Role.PROD),
        ("Latest.java", Role.PROD),
        ("src/main/java/com/example/build/App.java", Role.PROD),
        ("contest.py", Role.PROD),
        ("license.py", Role.PROD),
        ("vendor/lib/tests/a.php", Role.VENDOR),
        ("third_party/x/README.md", Role.VENDOR),
        ("dist/app.js", Role.GENERATED),
        ("web/target/classes/A.java", Role.GENERATED),
        ("src/api_pb2.py", Role.GENERATED),
        ("static/jquery.min.js", Role.GENERATED),
        ("Forms/Main.Designer.cs", Role.GENERATED),
        ("test-fixture-loader/app.py", Role.PROD),
        ("src/test_fixtures_of_shop/app.py", Role.PROD),
        ("test-fixtures/shop/package.json", Role.TEST),
        ("web/Test_Fixtures/shop/index.js", Role.TEST),
        ("tests/helpers.py", Role.TEST),
        ("src/test/java/A.java", Role.TEST),
        ("src/test_app.py", Role.TEST),
        ("src/UserTest.java", Role.TEST),
        ("src/a.spec.tsx", Role.TEST),
        ("README.md", Role.DOC),
        ("LICENSE", Role.DOC),
        ("docs/conf.py", Role.DOC),
        ("package.json", Role.CONFIG),
        ("requirements-dev.txt", Role.CONFIG),
        ("Dockerfile", Role.CONFIG),
        (".env.local", Role.CONFIG),
        ("webpack.config.js", Role.CONFIG),
        (".github/workflows/ci.yml", Role.CONFIG),
    ],
)
def test_roles(path: str, role: Role) -> None:
    assert detect_role(path) is role


@pytest.mark.parametrize(
    ("path", "language"),
    [
        ("a.PY", "python"),
        ("a.mjs", "javascript"),
        ("a.d.ts", "typescript"),
        ("a.tsx", "typescript"),
        ("a.rs", "rust"),
        ("py", None),
        ("dir.py/LICENSE", None),
        ("a.unknown", None),
    ],
)
def test_languages(path: str, language: str | None) -> None:
    assert detect_language(path) == language


def git(root: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=root, check=True, capture_output=True)


def test_files_that_git_ignores_are_not_read(tmp_path: Path) -> None:
    write(tmp_path, "app.py", "new.py", "out/a.py", "out/deep/b.py", "sub/made.py", "sub/c.py")
    write(tmp_path, ".gitignore", content=b"out/\n")
    write(tmp_path, "sub/.gitignore", content=b"made.py\n")
    everything = paths(walk(tmp_path))
    assert "out/a.py" in everything and "sub/made.py" in everything  # Not in Git yet.
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "app.py")
    assert set(everything) - set(paths(walk(tmp_path))) == {
        "out/a.py",
        "out/deep/b.py",
        "sub/made.py",
    }


def test_gitignore_hides_no_file_that_is_in_git(tmp_path: Path) -> None:
    write(tmp_path, "out/a.py", "out/b.py", "other/c.py")
    write(tmp_path, ".gitignore", content=b"*\n")
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "-f", "out/a.py")
    assert paths(walk(tmp_path)) == ["out/a.py"]


def test_a_folder_that_is_ignored_can_be_assessed_itself(tmp_path: Path) -> None:
    write(tmp_path, "out/a.py", "out/b/c.py", "a.py")
    write(tmp_path, ".gitignore", content=b"out/\n")
    git(tmp_path, "init", "-q")
    assert paths(walk(tmp_path / "out")) == ["a.py", "b/c.py"]


def test_paths_are_those_of_the_folder_and_not_of_the_repository(tmp_path: Path) -> None:
    write(tmp_path, "web/made/a.py", "web/b.py", "made/c.py")
    write(tmp_path, ".gitignore", content=b"/web/made/\n")
    git(tmp_path, "init", "-q")
    assert paths(walk(tmp_path / "web")) == ["b.py"]


@pytest.mark.parametrize("is_repository", [True, False])
def test_python_environments_are_not_entered(tmp_path: Path, is_repository: bool) -> None:
    write(tmp_path, "a.py", ".venv-[x]/pyvenv.cfg", ".venv-[x]/lib/b.py")
    if is_repository:
        git(tmp_path, "init", "-q")
    assert paths(walk(tmp_path)) == ["a.py"]


def test_a_marker_of_an_environment_hides_no_file_that_is_in_git(tmp_path: Path) -> None:
    write(tmp_path, "src/pyvenv.cfg", "src/a.py", "src/inner/b.py")
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "src/inner/b.py")
    assert paths(walk(tmp_path)) == ["src/a.py", "src/inner/b.py", "src/pyvenv.cfg"]
    write(tmp_path / "new", "pyvenv.cfg", "a.py")
    assert paths(walk(tmp_path / "new")) == ["a.py", "pyvenv.cfg"]
