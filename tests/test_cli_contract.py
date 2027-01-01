"""What other programs rely on: `docs/cli.md`, the options for them, and the one line of JSON."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
import typer
from tests.diff.repository import Repo
from tests.test_cli import INJECTION, Run, root, run

from codestrata import __version__, cli
from codestrata.contracts import ExceptionReason, Severity

__all__ = ["root", "run"]
DOCUMENT = Path(__file__).resolve().parents[1] / "docs" / "cli.md"
FIELDS = [
    "repository",
    "duration_ms",
    "findings",
    "code_health",
    "prod_coverage_pct",
    "health_status",
    "run_directory",
    "html_report",
    "json_report",
    "sarif_report",
    "topology_report",
]
EXCLUDES = '[ingest]\nexclude = ["shop.py"]\n'


def _commands(command: Any, name: str = "codestrata") -> dict[str, Any]:
    found = {} if name == "codestrata exception" else {name: command}
    for key, item in getattr(command, "commands", {}).items():
        found |= _commands(item, f"{name} {key}")
    return found


def _sections() -> dict[str, str]:
    parts = re.split(r"^## `(codestrata[^`]*)`$", DOCUMENT.read_text(encoding="utf-8"), flags=re.M)
    names = [re.sub(r" \[?[A-Z].*", "", heading) for heading in parts[1::2]]
    return dict(zip(names, parts[2::2], strict=True))


def test_the_document_has_every_command_and_option_and_no_other() -> None:
    commands, sections = _commands(typer.main.get_command(cli.app)), _sections()
    assert commands.keys() == sections.keys()
    for name, command in commands.items():
        options = {text for p in command.params for text in p.opts if text.startswith("-")}
        rows = re.findall(r"^\| (`-[^|]*) \|", sections[name], flags=re.M)
        assert set(re.findall(r"`(-[^`]+)`", " ".join(rows))) - {"--help"} == options, name


def test_the_document_has_the_values_and_fields() -> None:
    sections = _sections()
    fields = sections["codestrata assess"].partition("| Field |")[2]
    fields, _, first_page = fields.partition("| In the file |")
    assert re.findall(r"^\| `([a-z_]+)` \|", fields, flags=re.M) == FIELDS
    names = re.findall(r"^\| `([a-z_]+)` \|", first_page, flags=re.M)
    assert names == ["first_page", "first_page_facts", "headline", "set_aside_findings"]
    for values, name in ((Severity, "assess"), (ExceptionReason, "exception propose")):
        assert all(f"`{value}`" in sections[f"codestrata {name}"] for value in values)
    assert all(f"`{value}`" in sections["codestrata pr-check"] for value in cli.Format)


def test_the_command_groups_of_v0_3_1_are_gone() -> None:
    names = {
        name.split(" ")[1] for name in _commands(typer.main.get_command(cli.app)) if " " in name
    }
    assert names == {
        *("version", "doctor", "init", "assess", "topology", "health"),
        *("next", "pr-check", "exception", "mcp"),
    }


def test_version(run: Run) -> None:
    code, out, _ = run("version")
    lines = out.splitlines()
    assert (code, lines[0]) == (0, run("--version")[1].strip()) == (0, f"codestrata {__version__}")
    names = [line.partition(":")[0] for line in lines[1:]]
    assert names == ["Engine", "Python", "System", "Index schema", "Edition", "License"]
    assert "AGPL-3.0-or-later" in lines[-1]


def test_one_line_of_json_and_nothing_else(run: Run, root: Path, tmp_path: Path) -> None:
    for more in ((), ("--quiet",), ("-q", "--write-secrets")):
        code, out, err = run("assess", "-r", root, "-o", tmp_path / "out", "--json-summary", *more)
        assert (code, err, out.count("\n"), out[-1]) == (0, "", 1, "\n")
        summary = json.loads(out)
        assert list(summary) == FIELDS
        assert (summary["repository"], type(summary["duration_ms"])) == ("shop", int)
        report = json.loads(Path(summary["json_report"]).read_text())
        assert summary["findings"] == report["engine"]["summary"]["findings"] > 0
        assert summary["code_health"] == report["engine"]["summary"]["code_health"]
        assert summary["run_directory"] == str(tmp_path / "out")
        names = {os.path.basename(summary[name]) for name in FIELDS[7:]}
        assert names == set(cli.REPORTS) - {"topology.json"}
        assert all(Path(summary[name]).is_file() for name in FIELDS[7:])


def test_a_failed_check_still_gives_the_line(run: Run, root: Path) -> None:
    code, out, err = run("assess", root, "--json-summary", "--fail-on", "high")
    assert (code, json.loads(out)["repository"]) == (1, "shop")
    assert err.startswith("Failed: ")


def test_unknown_health_is_null(run: Run, tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    out = run("assess", tmp_path / "empty", "--json-summary")[1]
    assert json.loads(out)["code_health"] is None


def test_a_command_that_cannot_run_writes_no_line(run: Run, root: Path, tmp_path: Path) -> None:
    code, out, err = run("assess", "--repo", tmp_path / "none", "--json-summary")
    assert (code, out, "is not a folder" in err) == (2, "", True)


def test_an_unexpected_error_is_no_failed_check(
    run: Run, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> None:
        raise RuntimeError("no workers")

    monkeypatch.setattr(cli, "_settings", fail)
    code, out, err = run("assess", root, "--json-summary")
    assert (code, out, "RuntimeError: no workers" in err) == (2, "", True)


def test_paths_are_masked_and_are_no_command_of_the_runner(
    run: Run, root: Path, tmp_path: Path
) -> None:
    key = "AKIA" + "Q3EGR7XZ2LMN4PQW"
    out = run("assess", root, "-o", tmp_path / f"##[x]{key}", "--json-summary")[1]
    assert (key in out, "##[" in out, out.count("\n")) == (False, False, 1)
    assert "##[x]AKIA" in json.loads(out)["run_directory"]


def test_quiet_hides_the_summary_but_no_failure(run: Run, root: Path) -> None:
    assert run("assess", root, "--quiet") == (0, "", "")
    code, out, err = run("assess", root, "-q", "--fail-on", "low")
    assert (code, out, err.startswith("Failed: ")) == (1, "", True)
    assert (root / ".codestrata/reports/report.html").is_file()


def test_the_folder_is_given_once(run: Run, root: Path) -> None:
    code, _, err = run("assess", root, "--repo", root)
    assert (code, "one folder" in err) == (2, True)


@pytest.mark.parametrize("command", ["assess", "topology", "health", "next"])
def test_a_named_configuration(run: Run, root: Path, tmp_path: Path, command: str) -> None:
    # The one of the repository cannot be used, so only the named one can have been read.
    (root / "codestrata.toml").write_text("[unknown]\n")
    config = tmp_path / "mine.toml"
    config.write_text(EXCLUDES)
    code, out, err = run(command, root, "-c", config)
    assert (code, err) == (0, "")
    if command != "topology":
        assert "excludes" in out
    for wrong, message in (
        (["--config", tmp_path / "none.toml"], "file not found"),
        (["--config", config, "--no-config"], "not both"),
        ([], "unknown"),
    ):
        code, out, err = run(command, root, *wrong)
        assert (code, out, message in err) == (2, "", True)


def test_init_writes_the_configuration_elsewhere(run: Run, root: Path, tmp_path: Path) -> None:
    config = tmp_path / "mine.toml"
    assert run("init", root, "--config", config)[0] == 0
    assert run("assess", root, "--config", config)[0] == 0
    assert not (root / "codestrata.toml").exists()
    config.write_text("# mine\n")
    assert "already there" in run("init", root, "-c", config)[1]
    assert config.read_text() == "# mine\n"
    assert run("init", root, "-c", tmp_path / "none" / "mine.toml")[0] == 2


BAD = {"shop.py": "import os\n\n\ndef run(name):\n    os.system('ls ' + name)\n"}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    repo = Repo(tmp_path / "shop", {"shop.py": "a = 1\n", "ci/scan.toml": "# all\n"})
    monkeypatch.chdir(repo.root)
    return repo


def test_a_change_cannot_edit_the_named_configuration(run: Run, repo: Repo) -> None:
    repo.stage({**BAD, "ci/scan.toml": EXCLUDES})
    out = run("pr-check", "--staged", "-c", "ci/scan.toml")[1]
    assert INJECTION in out
    assert "This change edits ci/scan.toml" in out
    # Also not from a folder below, whose change does not show the file.
    repo.git("commit", "-qm", "x")
    repo.commit({"in/shop.py": "a = 1\n", "ci/scan.toml": "# all\n"})
    repo.stage({f"in/{name}": text for name, text in BAD.items()} | {"ci/scan.toml": EXCLUDES})
    out = run("pr-check", "--staged", "--path", "in", "-c", "ci/scan.toml")[1]
    assert INJECTION in out


def test_a_configuration_that_is_ignored_is_not_mentioned(run: Run, repo: Repo) -> None:
    repo.stage({"codestrata.toml": EXCLUDES})
    assert "edits codestrata.toml" in run("pr-check", "--staged")[1]
    assert "edits codestrata.toml" not in run("pr-check", "--staged", "--no-config")[1]


def test_the_named_configuration_of_before_counts(run: Run, repo: Repo) -> None:
    repo.commit({"ci/scan.toml": EXCLUDES})
    repo.stage(BAD)
    out = run("pr-check", "--staged", "--config", repo.root / "ci/scan.toml")[1]
    assert INJECTION not in out
    assert "The configuration excludes files: shop.py" in out
    repo.commit({"ci/scan.toml": "[unknown]\n"})
    repo.stage({"shop.py": "a = 2\n"})
    code, _, err = run("pr-check", "--staged", "-c", "ci/scan.toml")
    assert (code, "from before the change, ci/scan.toml: " in err) == (2, True)


def test_a_configuration_that_came_with_the_change_is_refused(
    run: Run, repo: Repo, tmp_path: Path
) -> None:
    (repo.root / "link.toml").symlink_to(tmp_path / "mine.toml")
    repo.stage({**BAD, "new.toml": EXCLUDES})
    for name in ("new.toml", "link.toml"):
        code, out, err = run("pr-check", "--staged", "-c", name)
        assert (code, out, "not in the code from before" in err) == (2, "", True)


def test_a_configuration_outside_the_repository_is_the_choice_of_the_user(
    run: Run, repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.stage(BAD)
    config = tmp_path / "mine.toml"
    config.write_text(EXCLUDES)
    code, out, _ = run("pr-check", "--staged", "-c", config)
    assert (code, INJECTION in out) == (0, False)
    code, _, err = run("pr-check", "--staged", "-c", config, "--no-config")
    assert (code, "not both" in err) == (2, True)
    # A diff file can be checked outside Git.
    (tmp_path / "a.diff").write_text(repo.git("diff", "--cached") + "\n")
    (tmp_path / "plain").mkdir()
    diff = ("pr-check", tmp_path / "a.diff", "--path", tmp_path / "plain", "-c", config)
    assert "The configuration excludes files" in run(*diff)[1]
    # But the folder can hold the changed files, and nothing says how its files were before.
    (tmp_path / "plain/mine.toml").write_text(EXCLUDES)
    assert run(*diff[:-1], tmp_path / "plain/mine.toml")[0] == 2
    # Also above the folder, when Git does not answer.
    (repo.root / "in").mkdir()
    (repo.root / "mine.toml").write_text(EXCLUDES)
    monkeypatch.setenv("PATH", "")
    assert run(*diff[:2], "--path", repo.root / "in", "-c", repo.root / "mine.toml")[0] == 2
