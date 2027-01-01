"""The command line. It needs no configuration, no key and no network.

Exit codes: 0 when all is well, 1 when a check that was asked for failed, 2 when a command could
not run. The commands, options and exit codes are a contract, see `docs/cli.md`.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sqlite3
import sys
import time
import traceback
from collections.abc import Iterator, Mapping, Sequence
from enum import StrEnum
from glob import glob
from pathlib import Path
from typing import Annotated, Any

import typer

from codestrata import __version__
from codestrata.assessment import Assessment, assess, unusable
from codestrata.config import CONFIG_NAME, Config, ConfigError, load_config
from codestrata.contracts import (
    CONTROL,
    OPEN_STATUSES,
    ExceptionReason,
    Severity,
    mask_secrets,
)
from codestrata.db import INDEX_DIRECTORY, SCHEMA_VERSION, Index, IndexUnusableError
from codestrata.diff.changes import (
    ChangeError,
    ChangeSet,
    read_commits,
    read_diff,
    read_staged,
)
from codestrata.diff.check import check_change
from codestrata.diff.graph import graph_lines
from codestrata.diff.parser import MAX_BYTES, DiffError
from codestrata.doctor import Status, examine
from codestrata.ingest.git import GitError, tracked
from codestrata.ingest.sarif import SarifError
from codestrata.ingest.traverse import decode, read_file
from codestrata.reporting import write_file
from codestrata.reporting.change_page import render_change
from codestrata.reporting.github import is_address, render_annotations, render_comment, render_line
from codestrata.reporting.html import KINDS, render_report
from codestrata.reporting.sarif import build_change_sarif, build_sarif
from codestrata.reporting.topology import redraw, write_topology
from codestrata.rules.exceptions import (
    FILE_NAME,
    HEADER,
    MAX_DAYS,
    ExceptionFileError,
    approve,
    propose,
    read_exceptions,
)
from codestrata.workspace import UsageError, below, find_finding, is_same, open_workspace

_MAX_JSON = 512 * 1024 * 1024
REPORTS = ("TOPOLOGY.html", "assessment.json", "assessment.sarif", "report.html", "topology.json")
SECRETS = "SECRETS.local.md"
_MAX_SHOWN = 30
_DEFAULT_CONFIG = """\
# Optional. CodeStrata works without this file; these are the defaults.

[ingest]
# Glob patterns to skip, relative to this folder. Every report says that files were excluded.
exclude = []

[policy]
# SPDX names such as "AGPL-*". A policy only adds findings.
disallowed_licenses = []
# Folders from the outside in. Code may use its own layer and those after it.
layers = []
"""
# Set by tools in which an agent types the commands.
_AGENTS = ("CI", "CLAUDECODE", "CODEX_SANDBOX", "CURSOR_AGENT", "GEMINI_CLI")

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    help="Find what to fix first in a repository. Nothing leaves this computer.",
)
exceptions = typer.Typer(no_args_is_help=True, help="Propose, approve and check exceptions.")
app.add_typer(exceptions, name="exception")

Target = Annotated[str, typer.Argument(metavar="[PATH]", help="The folder of the repository.")]
AsJson = Annotated[bool, typer.Option("--json", help="Write JSON to the standard output.")]
Output = Annotated[
    Path | None,
    typer.Option(
        "--output", "-o", help=f"The folder for the reports. Default: {INDEX_DIRECTORY}/reports"
    ),
]
ConfigPath = Annotated[
    Path | None,
    typer.Option(
        "--config", "-c", help=f"Settings to use instead of the {CONFIG_NAME} of the repository."
    ),
]
NoConfig = Annotated[
    bool, typer.Option("--no-config", help=f"Ignore the {CONFIG_NAME} of the repository.")
]


class Format(StrEnum):
    TEXT = "text"
    JSON = "json"
    GITHUB = "github"
    SARIF = "sarif"
    HTML = "html"


# --- Commands


@app.callback(invoke_without_command=True)
def _main(
    version: Annotated[bool, typer.Option("--version", help="Show the version.")] = False,
) -> None:
    if version:
        _say(f"codestrata {__version__}")
        raise typer.Exit


@app.command("version")
def version_command() -> None:
    """Show the version, the environment, the schema of the index and the license."""

    _say(f"codestrata {__version__}")
    for name, value in (
        ("Engine", __version__),
        ("Python", platform.python_version()),
        ("System", f"{platform.system()} {platform.release()} ({platform.machine()})"),
        ("Index schema", SCHEMA_VERSION),
        ("Edition", "Community"),
        ("License", "AGPL-3.0-or-later, or a commercial license"),
    ):
        _say(f"{name + ':':<14}{value}")


@app.command("doctor")
def doctor_command(path: Target = ".", config: ConfigPath = None, as_json: AsJson = False) -> None:
    """Check whether everything is ready. Exit with 1 when an assessment could not run."""

    root = _root(path)
    checks = examine(root, config, now=int(time.time()))
    is_ready = all(check.status is not Status.FAILED for check in checks)
    if as_json:
        rows = [
            {"name": check.name, "status": check.status, "detail": _clean(check.detail)}
            for check in checks
        ]
        _json(
            {"schema": "codestrata.doctor/v1", "version": __version__, "ok": is_ready}
            | {"checks": rows}
        )
    else:
        for check in checks:
            _say(f"{check.status:<14}{check.name:<12}{_one_line(check.detail)}")
        _say("\nReady." if is_ready else "\nNot ready.")
    if not is_ready:
        raise typer.Exit(1)


@app.command("init")
def init_command(
    path: Target = ".",
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help=f"Where to write the settings, not {CONFIG_NAME}."),
    ] = None,
) -> None:
    """Write a configuration and an empty list of exceptions. Both are optional."""

    root = _root(path)
    _folder(root, root / INDEX_DIRECTORY)
    settings = config or root / CONFIG_NAME
    for name, file, text in (
        (config or CONFIG_NAME, settings, _DEFAULT_CONFIG),
        (FILE_NAME, root / FILE_NAME, f"{HEADER}exceptions: []\n"),
    ):
        if os.path.lexists(file):
            _say(f"{name} is already there")
        else:
            write_file(file, text.encode())
            _say(f"{name} written")


@app.command("assess")
def assess_command(
    paths: Annotated[
        list[str] | None,
        typer.Argument(metavar="[PATH]", help="The folder of the repository.", show_default="."),
    ] = None,
    repo: Annotated[
        str | None, typer.Option("--repo", "-r", help="The folder, instead of PATH.")
    ] = None,
    output: Output = None,
    config: ConfigPath = None,
    quiet: Annotated[
        bool, typer.Option("--quiet", "-q", help="Show only errors and failed checks.")
    ] = False,
    json_summary: Annotated[
        bool,
        typer.Option(
            "--json-summary", help="Write one line of JSON to the standard output, and no text."
        ),
    ] = False,
    ingest_sarif: Annotated[
        list[str] | None,
        typer.Option(help="Results of CodeQL, SonarQube, Semgrep, Snyk or Trivy, also as a glob."),
    ] = None,
    sarif_commit: Annotated[
        str | None,
        typer.Option(help="The commit that those tools checked, if their files do not say it."),
    ] = None,
    packages: Annotated[
        list[Path] | None,
        typer.Option(
            help="A folder of installed packages, to read their licenses: site-packages, "
            "~/.m2/repository or ~/.nuget/packages."
        ),
    ] = None,
    fail_on: Annotated[
        Severity | None,
        typer.Option(
            help="Exit with 1 on an open finding this severe or worse, and on imported results "
            "that are stale or could not be used."
        ),
    ] = None,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help="Exit with 1 when files were excluded, unread or not fully parsed.",
        ),
    ] = False,
    write_secrets: Annotated[
        bool,
        typer.Option(help=f"Also write the credentials to {INDEX_DIRECTORY}/{SECRETS}, unmasked."),
    ] = False,
    no_config: NoConfig = False,
    no_ai: Annotated[
        bool, typer.Option("--no-ai", help="Has no effect, because no command uses AI.")
    ] = False,
) -> None:
    """Assess a repository and write HTML, JSON, SARIF and a map."""

    # After `--ingest-sarif *.sarif`, the shell puts all files but the first here.
    given = paths or []
    sources = [name for name in given if name.lower().endswith(".sarif")]
    folders = [name for name in given if name not in sources]
    if repo is not None:
        folders.append(repo)
    if len(folders) > 1:
        raise UsageError(f"give one folder, not {len(folders)}")
    started = time.monotonic()
    root = _root(folders[0] if folders else ".")
    settings = _settings(root, config, no_config)
    with open_workspace(root) as index:
        # The index has made the folder and its `.gitignore`.
        folder, own = _folder(root, output)
        if write_secrets:
            _check_ignored(root)
        result = _assess(
            root,
            index,
            settings,
            [*(ingest_sarif or []), *sources],
            own,
            commit=sarif_commit,
            keep_imported=False,
            packages=_package_folders(packages or []),
        )
        document = result.document
        text = json.dumps(document, indent=1, ensure_ascii=False) + "\n"
        content = text.encode("utf-8", "replace")
        write_file(folder / "assessment.json", content)
        # Whoever reads both can tell that they are of one run.
        index.set_meta({"assessment_sha256": hashlib.sha256(content).hexdigest()})
        write_file(folder / "assessment.sarif", json.dumps(build_sarif(document)).encode())
        write_file(folder / "report.html", render_report(document).encode())
        page = _map(index, document, folder)
    if write_secrets:
        _write_secrets(root, result)
    if json_summary:
        summary = document["engine"]["summary"]
        files = {
            "run_directory": folder,
            "html_report": folder / "report.html",
            "json_report": folder / "assessment.json",
            "sarif_report": folder / "assessment.sarif",
            "topology_report": page,
        }
        _json(
            {
                "repository": document["repository"]["name"],
                "duration_ms": round((time.monotonic() - started) * 1000),
                "findings": summary["findings"],
                "code_health": summary["code_health"],
                "prod_coverage_pct": summary["prod_coverage_pct"],
                "health_status": summary["health_status"],
            }
            | {name: _clean(os.path.abspath(file)) for name, file in files.items()},
            indent=None,
        )
    elif not quiet:
        _show_summary(document)
        if write_secrets:
            _say(f"\n{len(result.secrets)} credentials, not masked: {INDEX_DIRECTORY}/{SECRETS}")
        _say(f"\nReport: {folder / 'report.html'}")
    failures = list(_failures(document, fail_on, strict))
    for failure in failures:
        _say(f"Failed: {failure}", error=True)
    if failures:
        raise typer.Exit(1)


@app.command("topology")
def topology_command(
    path: Target = ".",
    output: Output = None,
    config: ConfigPath = None,
    no_config: NoConfig = False,
    source: Annotated[
        Path | None,
        typer.Option(
            "--from",
            help="Draw the map again from this topology.json, together with --controls. "
            "No repository is read.",
        ),
    ] = None,
    controls: Annotated[
        Path | None,
        typer.Option(help="A file that says what each file means for a set of controls."),
    ] = None,
) -> None:
    """Write only the map, TOPOLOGY.html."""

    if (source is None) != (controls is None):
        raise UsageError("give --from and --controls together")
    if source is not None and controls is not None:
        if path != "." or config or no_config:
            raise UsageError("--from reads no repository, so give no folder and no configuration")
        try:
            content = redraw(_json_file(source), _json_file(controls))
        except ValueError as error:
            raise UsageError(f"{source} and {controls} cannot be used: {error}") from None
        folder = output or source.parent
        folder.mkdir(parents=True, exist_ok=True)
        write_file(folder / "TOPOLOGY.html", content.encode())
        _say(f"Map: {folder / 'TOPOLOGY.html'}")
        return
    root = _root(path)
    settings = _settings(root, config, no_config)
    with open_workspace(root) as index:
        folder, own = _folder(root, output)
        document = _assess(root, index, settings, own=own).document
        page = _map(index, document, folder)
    _say(f"Map: {page}")


@app.command("health")
def health_command(
    path: Target = ".",
    config: ConfigPath = None,
    as_json: AsJson = False,
    no_config: NoConfig = False,
) -> None:
    """Show Code Health from 1 to 10, the hotspots and the dead code."""

    document = _document(path, config, no_config)
    names = ("health", "hotspots", "dead_code", "limits")
    if as_json:
        _json({name: document[name] for name in names})
        return
    production = document["health"]["prod"]
    bands = production["files"]
    _show_health(production["average"], document)
    _say(f"Files: {bands['red']} red, {bands['yellow']} yellow, {bands['green']} green")
    _table(
        "Lowest scores",
        [
            (f"{item['score']:>5}", item["path"], ", ".join(item["reasons"]))
            for item in document["health"]["worst"][:10]
        ],
    )
    for title, items in document["hotspots"].items():
        _table(
            f"Hotspots: {title} (paths through the code, changed lines)",
            [(f"{i['complexity']:>5}", f"{i['changed_lines']:>6}", i["id"]) for i in items[:10]],
        )
    dead = document["dead_code"]
    _say(f"\nNo certain use: {dead['candidates']}. Safe to delete: {dead['safe_to_delete']}.")
    _show_limits(document)


@app.command("next")
def next_command(
    path: Target = ".",
    config: ConfigPath = None,
    limit: Annotated[int, typer.Option(min=1, max=50, help="How many tasks to show.")] = 10,
    as_json: AsJson = False,
    no_config: NoConfig = False,
) -> None:
    """Show what to fix first: gain times hotspot, divided by effort."""

    document = _document(path, config, no_config)
    tasks = document["next"][:limit]
    if as_json:
        _json({"tasks": document["tasks"], "next": tasks, "limits": document["limits"]})
        return
    _show_tasks(tasks)
    _say(f"\n{len(tasks)} of {document['tasks']} tasks.")
    _show_limits(document)


@app.command("pr-check")
def pr_check_command(
    targets: Annotated[
        list[str] | None,
        typer.Argument(
            metavar="[PR|RANGE|FILE]",
            help="A pull request, a range such as main...HEAD, a branch, a .diff file, or - for "
            "the standard input. Default: the current branch.",
        ),
    ] = None,
    staged: Annotated[bool, typer.Option("--staged", help="Check what is staged.")] = False,
    path: Annotated[Path, typer.Option(help="The folder of the repository.")] = Path("."),
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help=f"Settings to use instead of {CONFIG_NAME}. Of a file in the repository, the "
            "version of before the change counts.",
        ),
    ] = None,
    base: Annotated[
        str | None, typer.Option(help="What a branch or pull request will be merged into.")
    ] = None,
    ingest_sarif: Annotated[
        list[str] | None,
        typer.Option(help="Results of CodeQL, SonarQube, Semgrep, Snyk or Trivy, also as a glob."),
    ] = None,
    sarif_commit: Annotated[
        str | None,
        typer.Option(help="The commit that those tools checked, if their files do not say it."),
    ] = None,
    output_format: Annotated[
        Format, typer.Option("--format", help="How to show the result.")
    ] = Format.TEXT,
    description: Annotated[
        Path | None,
        typer.Option(help="A file with the description. GitHub Actions gives it by itself."),
    ] = None,
    comment: Annotated[
        Path | None,
        typer.Option(help="With --format github: a file for the comment, empty when all is well."),
    ] = None,
    report_url: Annotated[
        str | None,
        typer.Option(
            help="With --format github: the https address of the HTML report, for a link in the "
            "comment."
        ),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option(help="With --format html: the file to write, instead of the output."),
    ] = None,
    fail_on: Annotated[
        Severity | None,
        typer.Option(
            help="Exit with 1 on a new finding this severe or worse, and when something could not "
            "be checked completely."
        ),
    ] = None,
    no_config: NoConfig = False,
) -> None:
    """Check a change: its risk, its new findings and signs of careless work."""

    given = targets or []
    # After `--ingest-sarif *.sarif`, the shell puts all files but the first here.
    sources = [name for name in given if name.lower().endswith(".sarif")]
    names = [name for name in given if name not in sources]
    if len(names) + staged > 1:
        raise UsageError("give one change: a pull request, a range, a file or --staged")
    if comment and output_format is not Format.GITHUB:
        raise UsageError("--comment needs --format github")
    if report_url is not None:
        if output_format is not Format.GITHUB:
            raise UsageError("--report-url needs --format github")
        if not is_address(report_url):
            # Without the address, which can have a key in it or a command for the runner.
            raise UsageError(
                "--report-url takes only a plain https address, such as https://example.com/pr/1"
            )
    if output and output_format is not Format.HTML:
        raise UsageError("--output needs --format html")
    _check_settings(config, no_config)
    root = _root(str(path))
    change = _change(root, names[0] if names else None, staged, base)
    context = _context(description)
    with open_workspace(root) as index:
        document = check_change(
            root,
            index,
            change,
            now=int(time.time()),
            context=context,
            sarif=_sarif_files([*(ingest_sarif or []), *sources]),
            sarif_commit=sarif_commit,
            config_path=config,
            ignore_config=no_config,
        )
    failures = list(_change_failures(document, fail_on))
    if output_format is Format.JSON:
        _json(document)
    elif output_format is Format.SARIF:
        _json(build_change_sarif(document))
    elif output_format is Format.GITHUB:
        _show_for_github(document, comment, report_url)
    elif output_format is Format.HTML:
        page = render_change(document, fail_on, failures).encode()
        if output:
            write_file(output, page)
            _say(f"{render_line(document)}\nReport: {output}")
        else:
            # Bytes, so that no system changes the line ends or the characters.
            typer.echo(page, nl=False)
    else:
        _show_change(document)
    if failures:
        for failure in failures:
            _say(f"Failed: {failure}", error=True)
        raise typer.Exit(1)


def _change(root: Path, name: str | None, staged: bool, base: str | None) -> ChangeSet:
    if staged:
        return read_staged(root)
    if name == "-":
        return read_diff(sys.stdin.buffer.read(MAX_BYTES + 1), "standard input")
    if name and name.lower().endswith((".diff", ".patch")):
        try:
            with open(name, "rb") as file:
                return read_diff(file.read(MAX_BYTES + 1), Path(name).name)
        except FileNotFoundError:
            raise UsageError(f"there is no file {name}") from None
    return read_commits(root, name or "HEAD", base)


def _context(description: Path | None) -> str | None:
    """What the author wrote about the change, if somebody says where that is."""

    if description:
        return decode(description.read_bytes())
    event = os.environ.get("GITHUB_EVENT_PATH")
    if not event:
        return None
    try:
        pull = json.loads(Path(event).read_text(encoding="utf-8")).get("pull_request")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(pull, dict):
        return None
    return f"{pull.get('title') or ''}\n\n{pull.get('body') or ''}"


def _change_failures(document: Mapping[str, Any], fail_on: Severity | None) -> Iterator[str]:
    if fail_on is None:
        return
    severe = list(Severity)[: list(Severity).index(fail_on) + 1]
    if any(f["severity"] in severe and f["status"] in OPEN_STATUSES for f in document["findings"]):
        yield f"the change has new findings of severity {fail_on} or worse"
    # What was not checked cannot be judged, so it must not pass.
    gaps: dict[str, list[str]] = {}
    for check in document["checks"]:
        if check["is_gap"]:
            gaps.setdefault(check["reason"], []).append(check["title"])
    for reason, titles in gaps.items():
        yield f"not checked completely, because {reason}: {', '.join(titles)}"


def _show_change(document: Mapping[str, Any]) -> None:
    change, risk = document["change"], document["risk"]
    _say(
        f"{change['name']}: {change['files']} file{'' if change['files'] == 1 else 's'}, "
        f"+{change['added']} -{change['removed']}\n"
        f"Risk: {risk['score']} of 100 ({risk['level']})"
    )
    for factor in risk["factors"]:
        _say(f"  +{factor['points']:<3} {factor['text']}")
    findings = [f for f in document["findings"] if f["status"] in OPEN_STATUSES]
    if findings:
        _say(f"\nNew findings: {len(findings)}")
    for finding in findings[:_MAX_SHOWN]:
        _say(f"  {finding['severity']:<8} {_place(finding['path'], finding['line_start'])}")
        _say(f"           {_one_line(finding['message'])}")
        _say(f"           {finding['rule_id']} {finding['id'][:12]}")
    if len(findings) > _MAX_SHOWN:
        _say(f"  and {len(findings) - _MAX_SHOWN} more, see --format json")
    if document["fixed"]:
        _say(f"\nOld findings that are gone: {document['fixed']}")
    _table(
        "Code Health",
        [
            (item["path"], f"{_or_new(item['before'])} -> {item['after']}")
            for item in document["health"][:10]
        ],
    )
    if (reach := document["reach"]) and (reach["files"] or reach["tests"]):
        _table(
            f"Depends on this change: {reach['files']} files and {len(reach['tests'])} test files",
            [("-", name) for name in [*reach["direct"][:5], *reach["tests"][:5]]],
        )
    _show_graph(document["graph_diff"])
    checks = document["checks"]
    clean = [check["title"] for check in checks if check["outcome"] == "clean"]
    if clean:
        _say(f"\nClean: {', '.join(clean)}")
    _table(
        "Not checked completely",
        [(check["title"], check["reason"]) for check in checks if check["reason"]],
    )
    _show_limits(document)


def _show_graph(graph: Mapping[str, Any]) -> None:
    """Links between files. What is new is also a finding, with its line."""

    count = graph["edge_counts"]
    if not (count["added"] or count["removed"] or graph["reasons"]):
        return
    partial = ", not complete" if graph["status"] == "partial" else ""
    _table(
        f"Links between files: {count['added']} new, {count['removed']} gone{partial}",
        [(title, text) for title, texts in graph_lines(graph).items() for text in texts],
    )


def _or_new(value: object) -> object:
    return "new" if value is None else value


def _show_for_github(
    document: Mapping[str, Any], comment: Path | None, report_url: str | None
) -> None:
    for line in render_annotations(document):
        _say(line, is_command=True)
    _say(render_line(document))
    for limit in document["limits"]:
        _say(f"- {limit}")
    text = render_comment(document, report_url)
    if comment:
        write_file(comment, text.encode("utf-8", "replace"))
    elif text:
        _say(f"\n{text}")
    # GitHub shows this file on the page of the run.
    if text and (summary := os.environ.get("GITHUB_STEP_SUMMARY")):
        with open(summary, "a", encoding="utf-8", errors="replace") as file:
            file.write(text)


@exceptions.command("propose")
def propose_command(
    finding: Annotated[str, typer.Argument(help="The id of the finding, or its first 8 digits.")],
    reason: Annotated[ExceptionReason, typer.Option()],
    rationale: Annotated[str, typer.Option(help="Why the finding can stay, in a sentence.")],
    path: Target = ".",
) -> None:
    """Propose an exception. The finding stays open until a person approves it."""

    root = _root(path)
    now = int(time.time())
    with open_workspace(root) as index:
        _assess(root, index, load_config(root))
        entry = propose(root, index, find_finding(index, finding), reason, rationale, now)
    _say(f"{entry.record.id} proposed in {FILE_NAME}. It changes nothing yet.")
    _say(f"A person can approve it: codestrata exception approve {entry.record.id}")


@exceptions.command("approve")
def approve_command(
    identifier: Annotated[str, typer.Argument(metavar="EXCEPTION", help="Such as ex-1a2b3c.")],
    path: Target = ".",
) -> None:
    """Approve a proposal. Only a person at a terminal can do this."""

    if not (sys.stdin.isatty() and sys.stdout.isatty()) or any(map(os.environ.get, _AGENTS)):
        raise UsageError("only a person at a terminal can approve an exception")
    root = _root(path)
    now = int(time.time())
    with open_workspace(root) as index:
        document = _assess(root, index, load_config(root)).document
    known = {entry.record.id: entry for entry in read_exceptions(root, now).entries}
    findings = {item["id"]: item for item in document["findings"]}
    entry = known.get(identifier)
    finding = findings.get(entry.record.finding_id) if entry else None
    if entry is None or finding is None:
        raise UsageError(f"there is no exception {identifier} for a finding of this code")
    _say(f"Finding:   {finding['rule_id']} ({finding['severity']})")
    _say(f"Where:     {_place(finding['path'], finding['line_start'])}")
    _say(f"What:      {finding['message']}")
    _say(f"Reason:    {entry.record.reason}")
    _say(f"Rationale: {entry.record.rationale}\n")
    approver = typer.prompt("Your name")
    days = typer.prompt(f"For how many days, at most {MAX_DAYS}", type=int)
    if typer.prompt(f"Type {entry.record.id} to approve it") != entry.record.id:
        raise UsageError("not approved")
    done = approve(
        root,
        identifier,
        approver=approver,
        days=days,
        commit_sha=document["repository"]["commit"],
        now=now,
    )
    _say(f"{done.record.id} approved for {days} days. Commit {FILE_NAME} and have it reviewed.")


@exceptions.command("check")
def check_command(path: Target = ".") -> None:
    """Check the exceptions. Exit with 1 when one expired or has a mistake."""

    found = _document(path)["exceptions"]
    for problem in found["problems"]:
        _say(f"without effect: {problem}", error=True)
    for identifier in found["expired"]:
        _say(f"expired: {identifier}", error=True)
    for identifier in found["unused"]:
        _say(f"not needed for this code: {identifier}")
    _say(f"{len(found['applied'])} of {len(found['entries'])} exceptions count.")
    if found["problems"] or found["expired"]:
        raise typer.Exit(1)


@app.command("mcp")
def mcp_command(path: Target = ".") -> None:
    """Answer the questions of a coding agent over standard input and output (MCP)."""

    root = _root(path)
    try:
        from codestrata.mcp.server import build_server
    except ModuleNotFoundError as error:
        if (error.name or "").partition(".")[0] != "mcp":
            raise
        raise UsageError("this needs one more package: pip install 'codestrata[mcp]'") from None
    build_server(root).run("stdio")


def _failures(document: Mapping[str, Any], fail_on: Severity | None, strict: bool) -> Iterator[str]:
    summary, coverage = document["engine"]["summary"], document["coverage"]
    if fail_on is not None:
        order = list(Severity)
        if any(summary["by_severity"][name] for name in order[: order.index(fail_on) + 1]):
            yield f"there are open findings of severity {fail_on} or worse"
        # What the tools found cannot be judged, so it must not pass.
        if summary["by_status"]["stale"]:
            yield "imported results are stale, see --sarif-commit"
        if document["sarif"] and unusable(document["sarif"]["skipped"]):
            yield "imported results could not be used"
    if strict:
        status = coverage["by_parse_status"]
        if coverage["excluded_by_configuration"]:
            yield "the configuration excludes files"
        if coverage["skipped"] or status.get("partial") or status.get("unknown"):
            yield "files could not be read or parsed completely"


# --- The repository and its index


def _root(path: str) -> Path:
    if re.match(r"[a-z][a-z0-9+.-]*://|git@", path, re.IGNORECASE):
        raise UsageError("this version reads only local folders: clone the repository first")
    root = Path(path)
    if not root.is_dir():
        raise UsageError(f"{path} is not a folder")
    return root.resolve()


def _check_settings(config: Path | None, no_config: bool) -> None:
    if config and no_config:
        raise UsageError("give --config or --no-config, not both")


def _settings(root: Path, config: Path | None, no_config: bool) -> Config:
    _check_settings(config, no_config)
    return load_config(root, path=config, ignore_file=no_config)


def _assess(
    root: Path,
    index: Index,
    settings: Config,
    patterns: Sequence[str] = (),
    own: frozenset[str] = frozenset(),
    *,
    commit: str | None = None,
    keep_imported: bool = True,
    packages: Sequence[Path] = (),
) -> Assessment:
    return assess(
        root,
        index,
        settings,
        now=int(time.time()),
        name=root.name or "repository",
        sarif=_sarif_files(patterns),
        own=own,
        sarif_commit=commit,
        keep_imported=keep_imported,
        packages=packages,
    )


def _package_folders(folders: Sequence[Path]) -> list[Path]:
    # A typing mistake must not look like packages without a license.
    for folder in folders:
        if not folder.expanduser().is_dir():
            raise UsageError(f"there is no folder {folder}")
    return [folder.expanduser() for folder in folders]


def _sarif_files(patterns: Sequence[str]) -> list[Path]:
    sources: list[Path] = []
    for pattern in patterns:
        found = [pattern] if os.path.exists(pattern) else sorted(glob(pattern))
        if not found:
            raise UsageError(f"there is no file {pattern}")
        sources += [Path(name) for name in found if Path(name) not in sources]
    return sources


def _document(path: str, config: Path | None = None, no_config: bool = False) -> dict[str, Any]:
    root = _root(path)
    settings = _settings(root, config, no_config)
    with open_workspace(root) as index:
        return _assess(root, index, settings).document


# --- Files


def _folder(root: Path, output: Path | None) -> tuple[Path, frozenset[str]]:
    """The folder for the reports, and the paths of the reports in the repository.

    The next run must not assess them, and a link in a repository must not lead them elsewhere.
    """

    if output is None:
        output = root / INDEX_DIRECTORY / "reports"
    place = below(root, output)
    if place is None:
        output.mkdir(parents=True, exist_ok=True)
        return output, frozenset()
    folder = root
    for part in place.parts:
        # Two spellings can be the same folder, as on a Mac.
        names = [entry.name for entry in os.scandir(folder)]
        if part not in names and (folder / part).exists():
            part = next(
                n for n in names if (folder / n).exists() and is_same(folder / n, folder / part)
            )
        folder = folder / part
        if folder.is_symlink() or folder.is_junction():
            raise UsageError(f"{output} goes through a link of the repository")
        folder.mkdir(exist_ok=True)
    return folder, frozenset((folder / name).relative_to(root).as_posix() for name in REPORTS)


def _map(index: Index, document: Mapping[str, Any], folder: Path) -> Path:
    repository = document["repository"]
    return write_topology(index, repository["name"], repository["commit"], folder)


def _json_file(path: Path) -> Any:
    content = read_file(path, _MAX_JSON)
    if content is None:
        raise UsageError(f"{path} cannot be read")
    return json.loads(content)


def _check_ignored(root: Path) -> None:
    """Credentials may only be written where Git does not see them."""

    folder = root / INDEX_DIRECTORY
    # As Git reads it: bytes, and only a line feed ends a line.
    lines = (read_file(folder / ".gitignore", 10_000) or b"").split(b"\n")
    if folder.is_symlink() or SECRETS.encode() not in lines or any(b"!" in line for line in lines):
        raise UsageError(f"{INDEX_DIRECTORY}/.gitignore must be a file with the line {SECRETS}")
    try:
        is_tracked = tracked(root, f"{INDEX_DIRECTORY}/{SECRETS}")
    except GitError:
        # Git can refuse to answer about a repository of another user.
        if any(os.path.lexists(parent / ".git") for parent in (root, *root.parents)):
            raise UsageError(f"Git does not say whether it has {SECRETS}") from None
        return
    if is_tracked:
        raise UsageError(f"{INDEX_DIRECTORY}/{SECRETS} is in Git: remove it there first")


def _write_secrets(root: Path, result: Assessment) -> None:
    # A minute can lie between the first check and now.
    _check_ignored(root)
    lines = ["# Credentials in this repository", "", "Revoke each one. Never commit this file.", ""]
    for path, number in result.secrets:
        content = decode(read_file(root / path, 64 * 1024 * 1024) or b"").split("\n")
        text = content[number - 1].strip()[:4_000] if number <= len(content) else ""
        lines += [f"## {path}:{number}", "", f"    {CONTROL.sub('?', text)}", ""]
    write_file(
        root / INDEX_DIRECTORY / SECRETS, "\n".join(lines).encode("utf-8", "replace"), mode=0o600
    )


# --- Output


def _say(text: str, *, error: bool = False, is_command: bool = False) -> None:
    """Texts of a repository can hold credentials, and characters that rewrite a terminal."""

    lines = [_clean(line) for line in text.split("\n")]
    if not is_command:
        # GitHub Actions reads `::name::` at the start of a line, and `##[name]`, as commands.
        lines = [re.sub(r"^\s*:(?=:)|##(?=\[)", r"\g<0> ", line) for line in lines]
    clean = "\n".join(lines).encode("utf-8", "replace").decode()
    encoding = (sys.stderr if error else sys.stdout).encoding or "utf-8"
    typer.echo(clean.encode(encoding, "replace").decode(encoding), err=error)


def _clean(text: str) -> str:
    return CONTROL.sub("?", mask_secrets(text))


def _json(data: Mapping[str, Any], *, indent: int | None = 1) -> None:
    # The runner of GitHub reads `##[` as a command anywhere in a line.
    typer.echo(json.dumps(data, indent=indent).replace("##[", "#\\u0023["))


def _show_health(score: float | None, document: Mapping[str, Any]) -> None:
    text = document["coverage"]["production"]["text"]
    if score is None:
        _say(f"Code Health: not shown. {text}" if text else "Code Health: unknown")
    else:
        _say(f"Code Health: {score} of 10" + (f". {text}" if text else ""))


def _place(path: str, line: int | None) -> str:
    return f"{path}:{line}" if line else path


def _table(title: str, rows: Sequence[Sequence[str]]) -> None:
    if rows:
        _say(f"\n{title}")
    for row in rows:
        _say("  " + "  ".join(" ".join(cell.split("\n")) for cell in row))


def _show_tasks(tasks: Sequence[Mapping[str, Any]]) -> None:
    for number, task in enumerate(tasks, start=1):
        more = len(task["findings"]) - 1
        _say(f"{number:>3}. {_place(task['path'], task['line'])}")
        _say(f"     {task['severity']}, {task['effort']} effort: {_one_line(task['message'])}")
        _say(
            f"     {task['rule_id']} {task['findings'][0][:12]}"
            + (f" and {more} more" if more else "")
        )


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _show_limits(document: Mapping[str, Any]) -> None:
    _table("Limits of this result", [("-", limit) for limit in document["limits"]])


def _show_summary(document: Mapping[str, Any]) -> None:
    summary = document["engine"]["summary"]
    counts = ", ".join(f"{count} {name}" for name, count in summary["by_severity"].items() if count)
    _say(f"{document['repository']['name']}: {document['coverage']['files']} files")
    _show_health(summary["code_health"], document)
    _say(f"Open findings: {summary['findings']}" + (f" ({counts})" if counts else ""))
    for item in document["first_page"]:
        target = item["targets"][0]
        more = f" and {item['places'] - 1} more" if item["places"] > 1 else ""
        _say(f"\n{KINDS[item['kind']]}: {item['title']}")
        _say(f"     {_place(target['path'], target['line_start'])}{more}")
        _say(f"     {item['why']['consequence']}")
    if document["next"]:
        _say("\nFix first")
        _show_tasks(document["next"][:5])
    _show_limits(document)


def main() -> None:
    try:
        app()
    except (
        ChangeError,
        ConfigError,
        DiffError,
        ExceptionFileError,
        IndexUnusableError,
        OSError,
        SarifError,
        UsageError,
        # A package is missing or does not load. `codestrata doctor` says which.
        ImportError,
        # Another process can use the index, or the disk can be full.
        sqlite3.Error,
    ) as error:
        _say(f"codestrata: {error}", error=True)
        sys.exit(2)
    except Exception:
        # Python would exit with 1, which means that a check failed.
        _say(traceback.format_exc(), error=True)
        sys.exit(2)


if __name__ == "__main__":
    main()
