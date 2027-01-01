"""The workflow for pull requests that people copy: few rights, and no foreign text in commands."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.main import get_command

from codestrata.cli import app
from codestrata.reporting.github import MARKER

FOLDER = Path(__file__).parents[1] / "examples/github-actions"
JOB = yaml.safe_load((FOLDER / "pr-check.yml").read_text())["jobs"]["pr-check"]
STEPS: dict[str, dict[str, Any]] = {
    step.get("id") or step.get("name"): step for step in JOB["steps"]
}
# In place of the real one: it answers with the comments that are there, and notes every call.
GH = """#!/bin/sh
echo "$@" | tr '\\n' ' ' >> "$CALLS"
echo >> "$CALLS"
case "$*" in *--paginate*) while [ "$1" != --jq ]; do shift; done; jq -r "$2" "$THERE" ;; esac
"""


def test_few_rights() -> None:
    text = (FOLDER / "pr-check.yml").read_text()
    workflow = yaml.safe_load(text)
    # YAML 1.1 reads the key `on` as true.
    assert workflow[True] == "pull_request"
    assert workflow["permissions"] == {}
    assert JOB["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert "secrets." not in text
    for step in JOB["steps"]:
        assert "${{" not in step.get("run", "")
        if "uses" in step:
            assert re.fullmatch(r"actions/[a-z-]+@[0-9a-f]{40}", step["uses"])
        # Only the last step gets the right to write.
        assert ("GH_TOKEN" in step.get("env", {})) is (step is JOB["steps"][-1])
    assert JOB["steps"][0]["with"]["persist-credentials"] is False


def test_the_page_is_always_kept() -> None:
    step = STEPS["report"]
    assert step["if"] == "always()"
    assert step["with"] == {
        "path": "${{ runner.temp }}/pr-report.html",
        "archive": False,
        "if-no-files-found": "error",
    }


def test_every_option_exists() -> None:
    command = get_command(app).commands["pr-check"]  # type: ignore[attr-defined]
    known = {name for parameter in command.params for name in parameter.opts}
    commands = [s["run"] for s in JOB["steps"] if s.get("run", "").startswith("codestrata")]
    assert len(commands) == 2
    for text in commands:
        assert text.startswith("codestrata pr-check ")
        assert set(re.findall(r"(?<= )--[a-z-]+", text)) <= known


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq, in place of that in gh")
@pytest.mark.parametrize(
    ("text", "there", "expected"),
    [
        ("", [], None),
        ("news", [], "--method POST repos/acme/shop/issues/7/comments --field body=@"),
        ("news", [5, 6], "--method PATCH repos/acme/shop/issues/comments/5 --field body=@"),
        # All is well again.
        ("", [5], "--method DELETE repos/acme/shop/issues/comments/5"),
    ],
)
def test_one_comment(tmp_path: Path, text: str, there: list[int], expected: str | None) -> None:
    step = JOB["steps"][-1]
    (tmp_path / "gh").write_text(GH)
    (tmp_path / "gh").chmod(0o755)
    (tmp_path / "pr-comment.md").write_text(text)
    bot = "github-actions[bot]"
    comments = [
        {"id": 1, "user": {"login": "mallory"}, "body": MARKER},
        {"id": 2, "user": {"login": bot}, "body": f"Another one about {MARKER}"},
        *({"id": number, "user": {"login": bot}, "body": f"{MARKER}\nold"} for number in there),
    ]
    (tmp_path / "there.json").write_text(json.dumps(comments))
    environment = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "CALLS": str(tmp_path / "calls"),
        "THERE": str(tmp_path / "there.json"),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_REPOSITORY": "acme/shop",
        "NUMBER": "7",
    }
    subprocess.run(["bash", "-e", "-c", step["run"]], env=environment, check=True)
    first, *calls = (tmp_path / "calls").read_text().splitlines()
    assert first.startswith("api --paginate repos/acme/shop/issues/7/comments?per_page=100")
    assert len(calls) == (expected is not None)
    assert expected is None or expected in calls[0]
