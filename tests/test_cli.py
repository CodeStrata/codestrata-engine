"""The command line, from the arguments to the files and the exit code."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
import typer
import yaml
from tests.rules.repository import write

from codestrata import cli, workspace
from codestrata.rules.exceptions import FILE_NAME

type Run = Callable[..., tuple[int, str, str]]

PASSWORD = "x9$Kq2" + "Lm7#vR4pZ"
TOKEN = "ghp_" + "a1B2" * 9
FILES = {
    "shop.py": "import os\n\n\ndef run(name):\n    os.system('ls ' + name)\n",
    "app.yml": f"db:\n  password: '{PASSWORD}'\n",
}
INJECTION = "security.command-injection"


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> Run:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    for name in cli._AGENTS:
        monkeypatch.delenv(name, raising=False)

    def call(*arguments: object) -> tuple[int, str, str]:
        monkeypatch.setattr(sys, "argv", ["codestrata", *map(str, arguments)])
        with pytest.raises(SystemExit) as exit_:
            cli.main()
        found = capsys.readouterr()
        return int(exit_.value.code or 0), found.out, found.err

    return call


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "shop"
    write(folder, FILES)
    return folder


def read(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir())}


def document(folder: Path) -> dict[str, object]:
    return dict(json.loads((folder / "assessment.json").read_text()))


def test_assess_writes_the_same_reports_twice(run: Run, root: Path, tmp_path: Path) -> None:
    code, out, _ = run("assess", root, "--no-ai", "--output", tmp_path / "one")
    assert code == 0
    assert "Open findings: " in out
    assert "shop.py:5" in out
    run("assess", root, "--output", tmp_path / "two")
    one, two = read(tmp_path / "one"), read(tmp_path / "two")
    assert tuple(one) == cli.REPORTS
    assert one == two
    assert not any(PASSWORD.encode() in content for content in one.values())
    # Nothing but our own folder is new in the repository.
    assert sorted(p.name for p in root.iterdir()) == [".codestrata", "app.yml", "shop.py"]


def test_the_index_knows_the_report_of_its_run(run: Run, root: Path) -> None:
    folder = root / ".codestrata"
    assert run("assess", root)[0] == 0
    report = next(folder.rglob("assessment.json"))
    with closing(sqlite3.connect(folder / "index.db")) as index:
        (stored,) = index.execute(
            "SELECT value FROM meta WHERE key = 'assessment_sha256'"
        ).fetchone()
    assert stored == hashlib.sha256(report.read_bytes()).hexdigest()


def test_the_default_folder_and_a_folder_in_the_repository(run: Run, root: Path) -> None:
    run("assess", root)
    reports = root / ".codestrata" / "reports"
    first = read(reports)
    assert tuple(first) == cli.REPORTS
    assert "reports/" in (root / ".codestrata" / ".gitignore").read_text().splitlines()
    # Our own reports are not assessed in the next run, and other files next to them are.
    run("assess", root, "--output", root / "out")
    run("assess", root, "--output", root / "out")
    assert read(root / "out") == first
    write(root, {"out/x.py": "x = 1\n"})
    run("assess", root, "--output", root / "out")
    assert document(root / "out")["coverage"] != document(reports)["coverage"]


def test_fail_on(run: Run, root: Path) -> None:
    assert run("assess", root, "--fail-on", "critical")[0] == 0
    code, _, err = run("assess", root, "--fail-on", "medium")
    assert code == 1
    assert "medium or worse" in err


@pytest.mark.parametrize(
    ("arguments", "words"),
    [
        (["assess", "missing"], "not a folder"),
        (["assess", "https://github.com/a/b"], "clone"),
        (["assess", "git@github.com:a/b"], "clone"),
        (["assess", ".", ".."], "one folder"),
        (["assess", ".", "--ingest-sarif", "none-*.sarif"], "no file"),
        (["exception", "approve", "ex-1", "."], "only a person"),
    ],
)
def test_mistakes_are_explained(
    run: Run,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    words: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    code, _, err = run(*arguments)
    assert code == 2
    assert words in err


def test_a_broken_configuration_is_explained_and_can_be_ignored(run: Run, root: Path) -> None:
    write(root, {"codestrata.toml": "[ai]\nx = 1\n"})
    code, _, err = run("assess", root)
    assert (code, "--no-config" in err) == (2, True)
    write(root, {"codestrata.toml": "[ingest]\nexclude = ['*.py']\n"})
    assert "excludes files" in run("next", root)[1]
    assert "excludes files" not in run("next", root, "--no-config")[1]


def test_init_writes_only_what_is_missing(run: Run, root: Path) -> None:
    write(root, {FILE_NAME: "# mine\n"})
    assert run("init", root)[0] == 0
    assert (root / FILE_NAME).read_text() == "# mine\n"
    assert "exclude = []" in (root / "codestrata.toml").read_text()
    code, out, _ = run("exception", "check", root)
    assert (code, "0 of 0" in out) == (0, True)
    # The defaults change nothing.
    assert "excludes" not in run("next", root)[1]


def test_health_next_and_topology(run: Run, root: Path) -> None:
    assert "Code Health: 10.0 of 10" in run("health", root)[1]
    assert json.loads(run("health", root, "--json")[1])["health"]["prod"]["average"] == 10.0
    assert "shop.py:5" in run("next", root)[1]
    found = json.loads(run("next", root, "--json", "--limit", "1")[1])
    assert len(found["next"]) == 1
    assert found["tasks"] > 1
    code, out, _ = run("topology", root)
    assert (code, "TOPOLOGY.html" in out) == (0, True)
    assert set(read(root / ".codestrata" / "reports")) == {"TOPOLOGY.html", "topology.json"}
    assert run("--version")[1].startswith("codestrata 0.")


def test_the_map_is_drawn_again_from_its_file(run: Run, root: Path, tmp_path: Path) -> None:
    for command in (["init", "-q"], ["add", "shop.py"], ["commit", "-q", "-m", "x"]):
        author = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        subprocess.run(["git", *author, *command], cwd=root, check=True)
    out = tmp_path / "out"
    run("topology", root, "-o", out)
    before = read(out)
    commit = json.loads(before["topology.json"])["commit"]
    assert len(commit) == 40
    legend = dict.fromkeys(("red", "yellow", "green"), "x")
    files = {"shop.py": {"level": "red", "notes": ["one"]}}
    given = {
        "run": {"commit": commit},
        "notice": "n",
        "frameworks": [],
        "map": {"title": "House", "legend": legend, "files": files},
    }
    file = tmp_path / "controls.json"
    file.write_text(json.dumps(given))
    draw = ("topology", "--from", out / "topology.json", "--controls", file)
    # The folder of the repository is not needed.
    root.rename(tmp_path / "moved")
    code, text, _ = run(*draw)
    assert (code, "TOPOLOGY.html" in text) == (0, True)
    after = read(out)
    assert after["topology.json"] == before["topology.json"]
    assert after["TOPOLOGY.html"] != before["TOPOLOGY.html"]
    assert run(*draw, "-o", tmp_path / "new")[0] == 0
    assert read(tmp_path / "new") == {"TOPOLOGY.html": after["TOPOLOGY.html"]}
    # A wrong call or file changes nothing.
    for wrong in (json.dumps(given | {"run": {"commit": "x"}}), "{", "[" * 100_000):
        file.write_text(wrong)
        assert run(*draw)[0] == 2
    assert run("topology", "--from", out / "topology.json")[0] == 2
    assert run("topology", "--controls", file)[0] == 2
    assert run(*draw, "--no-config")[0] == 2
    assert run("topology", tmp_path, *draw[1:])[0] == 2
    assert run("topology", "--from", tmp_path / "none", "--controls", file)[0] == 2
    assert read(out) == after


def test_an_index_from_the_repository_is_not_trusted(run: Run, root: Path) -> None:
    run("assess", root)
    path = root / ".codestrata" / "index.db"
    original = path.read_bytes()

    def poison(token: str | None) -> None:
        for item in path.parent.glob("index.db*"):
            item.unlink()
        path.write_bytes(original)
        with sqlite3.connect(path) as connection:
            connection.execute("UPDATE files SET role = 'vendor'")
            if token is not None:
                connection.execute("UPDATE meta SET value = ? WHERE key = 'index_token'", (token,))
        connection.close()

    for token in ("", "0" * 64):
        poison(token)
        assert "shop.py:5" in run("next", root)[1]
    # Our own index is used again.
    poison(None)
    run("next", root)
    path.write_bytes(b"no database")
    assert "shop.py:5" in run("next", root)[1]


def test_our_own_index_is_used_again(
    run: Run, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = []
    real = workspace.open_index

    def spy(root: Path, *, fresh: bool) -> object:
        opened.append(fresh)
        return real(root, fresh=fresh)

    monkeypatch.setattr(workspace, "open_index", spy)
    run("next", root)
    run("next", root)
    assert opened == [True, False]
    # Without a cache folder, each run starts again and still works.
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "file"))
    assert run("next", root)[0] == run("next", root)[0] == 0
    assert opened == [True, False, True, True]


def test_links_of_a_repository_are_not_followed(run: Run, root: Path, tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep").write_text("mine")
    (root / ".codestrata").mkdir()
    (root / ".codestrata" / "reports").symlink_to(target)
    code, _, err = run("assess", root)
    assert (code, "link" in err) == (2, True)
    assert [p.name for p in target.iterdir()] == ["keep"]
    (root / ".codestrata" / "reports").unlink()
    (root / ".codestrata" / "reports").mkdir()
    (root / ".codestrata" / "reports" / "report.html").symlink_to(target / "keep")
    assert run("assess", root)[0] == 0
    assert (target / "keep").read_text() == "mine"


def sarif(folder: Path, name: str, tool: str) -> Path:
    location = {"artifactLocation": {"uri": "shop.py"}, "region": {"startLine": 5}}
    result = {
        "ruleId": f"{tool}-rule",
        "message": {"text": "x"},
        "locations": [{"physicalLocation": location}],
    }
    run = {"tool": {"driver": {"name": tool}}, "results": [result]}
    path = folder / name
    path.write_text(json.dumps({"version": "2.1.0", "runs": [run]}))
    return path


def test_results_of_other_tools(run: Run, root: Path, tmp_path: Path) -> None:
    one, two = sarif(tmp_path, "a.sarif", "CodeQL"), sarif(tmp_path, "b.sarif", "Semgrep")
    out = tmp_path / "out"

    def tools() -> set[str]:
        return {
            f["origin_tool"] for f in json.loads((out / "assessment.json").read_text())["findings"]
        }

    for given in ([tmp_path / "*.sarif"], [one, two]):
        assert run("assess", root, "--output", out, "--ingest-sarif", *given)[0] == 0
        assert tools() == {"codestrata", "codeql", "semgrep"}
    # The other commands remember them, and the next assessment has only what it is given.
    assert "Stale results of other tools: 2" in run("health", root)[1]
    run("assess", root, "--output", out)
    assert tools() == {"codestrata"}


def test_credentials_go_only_to_the_ignored_file(run: Run, root: Path) -> None:
    code, out, _ = run("assess", root)
    path = root / ".codestrata" / cli.SECRETS
    assert not path.exists()
    code, out, _ = run("assess", root, "--write-secrets")
    assert code == 0
    assert PASSWORD not in out
    assert PASSWORD in path.read_text()
    assert "app.yml:2" in path.read_text()
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("text", ["", "index.db*\n", f"{cli.SECRETS}\n!{cli.SECRETS}\n"])
def test_credentials_are_not_written_where_git_sees_them(run: Run, root: Path, text: str) -> None:
    write(root, {".codestrata/.gitignore": text})
    code, _, err = run("assess", root, "--write-secrets")
    assert (code, ".gitignore" in err) == (2, True)
    assert not (root / ".codestrata" / cli.SECRETS).exists()


def test_credentials_are_not_written_to_a_file_in_git(run: Run, root: Path) -> None:
    write(root, {f".codestrata/{cli.SECRETS}": "x\n"})
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-f", ".codestrata"], check=True)
    code, _, err = run("assess", root, "--write-secrets")
    assert (code, "is in Git" in err) == (2, True)
    assert (root / ".codestrata" / cli.SECRETS).read_text() == "x\n"


def finding_id(root: Path) -> str:
    found = json.loads((root / ".codestrata" / "reports" / "assessment.json").read_text())
    return str(next(f["id"] for f in found["findings"] if f["rule_id"] == INJECTION))


def answers(monkeypatch: pytest.MonkeyPatch, *given: object) -> None:
    left = list(given)
    monkeypatch.setattr(typer, "prompt", lambda *_, **__: left.pop(0))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)


def test_from_a_proposal_to_an_approval(
    run: Run, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run("assess", root)
    key = finding_id(root)
    given = ("--reason", "accepted_risk", "--rationale", f"We run this. {TOKEN}", root)
    assert "at least" in run("exception", "propose", key[:7], *given)[2]
    assert "no finding" in run("exception", "propose", "0" * 8, *given)[2]
    code, out, _ = run("exception", "propose", key[:8], *given)
    assert code == 0
    (entry,) = yaml.safe_load((root / FILE_NAME).read_text())["exceptions"]
    assert entry["id"] in out
    assert TOKEN not in out + (root / FILE_NAME).read_text()
    assert run("assess", root, "--fail-on", "high")[0] == 1

    # Not without a terminal, not in a tool of an agent, and not without the typed name.
    before = (root / FILE_NAME).read_text()
    assert run("exception", "approve", entry["id"], root)[0] == 2
    answers(monkeypatch, "Ada", 30, entry["id"])
    monkeypatch.setenv("CLAUDECODE", "1")
    assert run("exception", "approve", entry["id"], root)[0] == 2
    monkeypatch.delenv("CLAUDECODE")
    answers(monkeypatch, "Ada", 30, "yes")
    assert "not approved" in run("exception", "approve", entry["id"], root)[2]
    answers(monkeypatch, "Ada", 366, entry["id"])
    assert run("exception", "approve", entry["id"], root)[0] == 2
    assert "no exception" in run("exception", "approve", "ex-0", root)[2]
    assert (root / FILE_NAME).read_text() == before

    answers(monkeypatch, "Ada", 30, entry["id"])
    code, out, _ = run("exception", "approve", entry["id"], root)
    assert code == 0
    assert "shop.py:5" in out
    assert "1 of 1 exceptions count" in run("exception", "check", root)[1]
    assert INJECTION not in run("next", root)[1]


def test_check_fails_on_an_expired_or_broken_exception(run: Run, root: Path) -> None:
    run("assess", root)
    entry = {
        "id": "ex-1",
        "finding_id": finding_id(root),
        "status": "approved",
        "reason": "accepted_risk",
        "rationale": "x",
        "approver": "Ada",
        "approved_at": "2025-01-01",
        "expires_at": "2025-06-01",
    }
    write(root, {FILE_NAME: yaml.safe_dump({"exceptions": [entry]})})
    code, _, err = run("exception", "check", root)
    assert (code, "expired: ex-1" in err) == (1, True)
    write(root, {FILE_NAME: yaml.safe_dump({"exceptions": [entry | {"approver": "claude"}]})})
    code, _, err = run("exception", "check", root)
    assert (code, "not a person" in err) == (1, True)
    write(root, {FILE_NAME: yaml.safe_dump({"exceptions": [entry | {"finding_id": "x"}]})})
    code, out, _ = run("exception", "check", root)
    assert (code, "not needed for this code: ex-1" in out) == (0, True)


def test_the_terminal_gets_no_control_characters(run: Run, tmp_path: Path) -> None:
    root = tmp_path / "a\x1b[31mb"
    write(root, FILES)
    _, out, _ = run("assess", root)
    assert "\x1b" not in out


def test_it_runs_as_a_program(root: Path, tmp_path: Path) -> None:
    # No key and no setting, as in the local CI gate.
    environment = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    environment["PYTHONPATH"] = str(Path(cli.__file__).parents[1])
    done = subprocess.run(
        [sys.executable, "-m", "codestrata.cli", "assess", str(root), "--no-ai"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "Report: " in done.stdout


def test_another_way_to_the_repository_is_the_same(run: Run, root: Path, tmp_path: Path) -> None:
    (tmp_path / "way").symlink_to(tmp_path)
    way = tmp_path / "way" / "shop"
    run("assess", way, "--output", way / "out")
    first = read(root / "out")
    run("assess", way, "--output", way / "out")
    assert read(root / "out") == first
    # A link in the repository is refused also on this way, and before anything is made.
    (tmp_path / "target").mkdir()
    (root / "link").symlink_to(tmp_path / "target")
    for folder in (way / "link", way / "link" / "new", root / "link"):
        assert "link of the repository" in run("assess", way, "--output", folder)[2]
    assert not list((tmp_path / "target").iterdir())
    # The system takes `..` from where a link leads, and not from where it is.
    (root / "src").mkdir(exist_ok=True)
    (tmp_path / "other").symlink_to(root / "src")
    assert "with .." in run("assess", root, "--output", tmp_path / "other" / ".." / "new")[2]
    assert not (root / "new").exists()
    assert not (tmp_path / "new").exists()
    # A link from outside to a folder of the repository is that folder.
    run("assess", root, "--output", tmp_path / "other" / "out")
    first = read(root / "src" / "out")
    run("assess", root, "--output", tmp_path / "other" / "out")
    assert read(root / "src" / "out") == first


@pytest.mark.parametrize(
    "name", [f".codestrata/{cli.SECRETS.lower()}", f".codestrata/{cli.SECRETS}"]
)
def test_a_tracked_file_in_any_spelling_is_refused(run: Run, root: Path, name: str) -> None:
    write(root, {name: "x\n"})
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-f", name], check=True)
    assert "is in Git" in run("assess", root, "--write-secrets")[2]


def test_a_gitignore_that_git_reads_in_another_way(run: Run, root: Path, tmp_path: Path) -> None:
    path = root / ".codestrata" / ".gitignore"
    path.parent.mkdir()
    for content in (
        f"{cli.SECRETS}\n".encode("utf-16"),
        f"foo\x0c{cli.SECRETS}\n".encode(),
        f"foo\r{cli.SECRETS}\n".encode(),
    ):
        path.write_bytes(content)
        assert ".gitignore" in run("assess", root, "--write-secrets")[2]
    path.unlink()
    path.symlink_to(tmp_path / "nowhere")
    assert ".gitignore" in run("assess", root, "--write-secrets")[2]
    assert not (path.parent / cli.SECRETS).exists()


def test_git_that_does_not_answer_stops_the_credentials(run: Run, root: Path) -> None:
    (root / ".git").write_text("gitdir: /nowhere\n")
    assert "Git does not say" in run("assess", root, "--write-secrets")[2]


def commit(root: Path) -> str:
    git = ["git", "-C", str(root), "-c", "user.name=Ada", "-c", "user.email=ada@example.com"]
    for arguments in (["init", "-q"], ["add", "shop.py"], ["commit", "-q", "-m", "x"]):
        subprocess.run([*git, *arguments], check=True)
    done = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return done.stdout.strip()


def test_imported_results_that_prove_nothing_do_not_pass(
    run: Run, root: Path, tmp_path: Path
) -> None:
    head = commit(root)
    source = sarif(tmp_path, "a.sarif", "Semgrep")
    given = ("assess", root, "--fail-on", "critical", "--ingest-sarif", source)
    code, _, err = run(*given)
    assert (code, "--sarif-commit" in err) == (1, True)
    assert run(*given, "--sarif-commit", head)[0] == 0
    assert run(*given, "--sarif-commit", "b" * 40)[0] == 1
    code, out, err = run(*given[:-1], sarif(tmp_path, "b.sarif", "Checkov"))
    assert (code, "could not be used" in err, "unsupported tool (1)" in out) == (1, True, True)


def test_strict(run: Run, root: Path) -> None:
    assert run("assess", root, "--strict")[0] == 0
    write(root, {"codestrata.toml": "[ingest]\nexclude = ['*']\n"})
    assert run("assess", root)[0] == 0
    assert "excludes files" in run("assess", root, "--strict")[2]
    write(root, {"bad.py": "def f(:\n"})
    assert "completely" in run("assess", root, "--strict", "--no-config")[2]


def test_a_busy_or_odd_index(run: Run, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run("next", root)
    with sqlite3.connect(root / ".codestrata" / "index.db") as connection:
        connection.execute("UPDATE meta SET value = '\u00e9' WHERE key = 'index_token'")
    connection.close()
    assert run("next", root)[0] == 0

    def busy(*_: object, **__: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cli, "assess", busy)
    code, _, err = run("next", root)
    assert (code, "locked" in err) == (2, True)


def test_a_credential_in_a_file_name(run: Run, root: Path) -> None:
    write(root, {f"{TOKEN}.py": FILES["shop.py"]})
    code, out, _ = run("next", root, "--json")
    assert (code, TOKEN in out) == (0, False)
    run("assess", root)
    assert not any(TOKEN.encode() in c for c in read(root / ".codestrata" / "reports").values())


def test_the_environment_counts_without_the_file(
    run: Run, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODESTRATA_EXCLUDE", "*.py")
    assert "excludes files" in run("next", root, "--no-config")[1]


def test_the_server_needs_one_more_package(
    run: Run, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "mcp.server", None)
    monkeypatch.delitem(sys.modules, "codestrata.mcp.server", raising=False)
    code, _, err = run("mcp", root)
    assert code == 2
    assert "pip install 'codestrata[mcp]'" in err


def test_the_licenses_of_installed_packages(run: Run, root: Path, tmp_path: Path) -> None:
    write(root, {"requirements.txt": "a==1.0\n"})
    write(tmp_path / "packages", {"a-1.0.dist-info/METADATA": "License-Expression: AGPL-3.0\n"})
    write(root, {"codestrata.toml": "[policy]\ndisallowed_licenses = ['AGPL-*', 'GPLv3']\n"})
    output = root / ".codestrata/reports"
    assert run("assess", root)[0] == 0
    before = document(output)
    assert "Packages without a known license: 1 of 1" in str(before["limits"])
    assert run("assess", root, "--packages", tmp_path / "packages")[0] == 0
    after = document(output)
    assert after["licenses"] == {
        "spdx_list": "3.29.0",
        "packages": 1,
        "known": 1,
        "not_on_list": [],
        "deprecated": [{"name": "AGPL-3.0", "packages": 1}],
    }
    assert "without a known license" not in str(after["limits"])
    assert "fit no name on the SPDX list, so they may do nothing: GPLv3" in str(after["limits"])
    findings = [f for f in json.loads(json.dumps(after["findings"])) if "license" in f["rule_id"]]
    assert len(findings) == 1
    # The finding is still there for the next command, which does not get the folder.
    proposal = ("--reason", "accepted_risk", "--rationale", "A test")
    assert run("exception", "propose", findings[0]["id"], root, *proposal)[0] == 0
    code, _, error = run("assess", root, "--packages", tmp_path / "missing")
    assert (code, "there is no folder" in error) == (2, True)
