"""Annotations and the comment, above all with texts that try to be more than a text."""

from __future__ import annotations

from typing import Any

import pytest

from codestrata.reporting.github import MARKER, render_annotations, render_comment, render_line


def finding(**changes: Any) -> dict[str, Any]:
    return {
        "rule_id": "change/debug-leftover",
        "severity": "medium",
        "status": "open",
        "path": "shop.py",
        "line_start": 3,
        "line_end": 4,
        "message": "A print is left",
        **changes,
    }


def document(*findings: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "change": {"name": "HEAD", "files": 1, "added": 2, "removed": 1},
        "risk": {"score": 12, "level": "low", "factors": [{"points": 12, "text": "a <b> thing"}]},
        "checks": [
            {"name": "a", "title": "Alpha", "outcome": "clean", "reason": "", "is_gap": False},
            {
                "name": "b",
                "title": "Beta",
                "outcome": "not_checked",
                "reason": "no history",
                "is_gap": False,
            },
        ],
        "findings": list(findings),
        "fixed": 0,
        "health": [],
        "reach": None,
        "limits": [],
        **changes,
    }


def test_nothing_is_written_when_all_is_well() -> None:
    for quiet in (
        document(),
        document(finding(severity="info")),
        document(finding(status="excepted")),
    ):
        assert render_annotations(quiet) == []
        assert render_comment(quiet) == ""
        assert render_line(quiet) == (
            "CodeStrata: low risk (12 of 100), no new findings. Checks: 1 clean, 1 not checked."
        )


def test_a_check_that_was_not_complete_is_not_silent() -> None:
    partial = {
        "name": "a",
        "title": "Alpha",
        "outcome": "partial",
        "reason": "x.py was not read",
        "is_gap": True,
    }
    text = render_comment(document(checks=[partial]))
    assert "**Partial:** Alpha: x.py was not read" in text


@pytest.mark.parametrize(
    ("severity", "command"),
    [("critical", "error"), ("high", "error"), ("medium", "warning"), ("low", "notice")],
)
def test_annotations(severity: str, command: str) -> None:
    assert render_annotations(document(finding(severity=severity))) == [
        f"::{command} file=shop.py,line=3,endLine=4,title=CodeStrata change/debug-leftover::"
        "A print is left"
    ]


def test_an_annotation_without_a_line() -> None:
    (line,) = render_annotations(document(finding(line_start=None, line_end=None)))
    assert line.startswith("::warning file=shop.py,title=")


def test_a_text_cannot_become_a_command() -> None:
    bad = finding(path="a,line=9::b.py", message="100%\r\n::stop-commands::x")
    (line,) = render_annotations(document(bad))
    assert line == (
        "::warning file=a%2Cline=9%3A%3Ab.py,line=3,endLine=4,"
        "title=CodeStrata change/debug-leftover::100%25%0D%0A::stop-commands::x"
    )


def test_only_so_many_annotations_of_a_kind() -> None:
    many = [finding(line_start=n) for n in range(1, 30)]
    assert len(render_annotations(document(*many, finding(severity="high")))) == 11
    text = render_comment(document(*many))
    assert text.count("| medium |") == 20
    assert "And 9 more." in text


def test_the_comment() -> None:
    found = document(
        finding(),
        fixed=2,
        health=[{"path": "shop.py", "before": 9.0, "after": 7.5}],
        reach={"files": 12, "direct": [f"d{n}.py" for n in range(12)], "tests": [], "is_cut": True},
        limits=["Something"],
    )
    text = render_comment(found)
    assert text.startswith(f"{MARKER}\n### CodeStrata: low risk, 12 of 100\n")
    assert (
        "New findings: 1 (1 medium). Changed files: 1 (+2, -1). Old findings that are gone: 2."
        in text
    )
    assert "| medium | `shop.py:3` | A print is left<br>" in text
    assert "Other files: 12 or more. Test files: 0." in text
    assert "`d9.py` and 2 more" in text
    assert "Code Health of `shop.py`: 9.0 → 7.5" in text
    assert "**Not checked:** Beta: no history" in text


@pytest.mark.parametrize(
    ("bad", "forbidden"),
    [
        ("<img src=x onerror=alert(1)>", "<img"),
        ("<!-- codestrata:pr-check -->", "\n<!--"),
        ("[click](https://evil.example)", "[click]("),
        ("see https://evil.example", "https://"),
        ("see www.evil.example", "www.e"),
        ("thanks @octocat", "@octocat"),
        ("closes #12", "#12"),
        ("closes GH-12", "GH-12"),
        ("a | b | c", " | b"),
        ("one\n\n## two", "\n## two"),
        ("&lt;i&gt;", " &lt;i"),
        ("`code`", " `code`"),
        ("a \\| b", " \\| b"),
        ("##[error]x", "##["),
        ("no " + "3f2a" * 10, "3f2a" * 10),
        ("no 3f2a3f2", "3f2a3f2"),
    ],
)
def test_a_text_cannot_become_a_part_of_the_page(bad: str, forbidden: str) -> None:
    # Before the footer and the marker, which are ours.
    text = render_comment(document(finding(message=bad, rule_id=bad), limits=[bad]))
    assert text.count(MARKER) == 1
    assert forbidden not in text.removeprefix(MARKER)


def test_a_path_cannot_leave_its_code() -> None:
    text = render_comment(document(finding(path="a`b|c ##[x]\n@me.py")))
    row = next(line for line in text.split("\n") if line.startswith("| medium"))
    assert row.startswith("| medium | `a'b\\|c ##\u200b[x] @me.py:3` | A print")
