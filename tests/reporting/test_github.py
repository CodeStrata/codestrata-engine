"""Annotations and the comment, above all with texts that try to be more than a text."""

from __future__ import annotations

from typing import Any

import pytest

from codestrata.reporting.github import (
    MARKER,
    is_address,
    render_annotations,
    render_comment,
    render_line,
)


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
        "partners": [],
        "graph_diff": {
            "status": "complete",
            "reasons": [],
            "new_cycles": [],
            "new_crossings": [],
            "new_external_edges": [],
            "broken_cycles": [],
            "edge_counts": {"added": 0, "removed": 0},
            "nearby": {"files": [], "links": [], "more_files": 0, "more_links": 0},
        },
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


def test_notes_are_counted_apart() -> None:
    note = finding(severity="info")
    assert "\n2 new findings (+1 info): 1 high, 1 medium. Changed" in render_comment(
        document(finding(), finding(severity="high"), note, note | {"status": "excepted"})
    )
    link = note | {"rule_id": "change/new-service"}
    assert "\nNo new findings (+1 info). Changed" in render_comment(document(link))


def test_solved_problems_are_next_to_each_other() -> None:
    cycle = {"files": ["a.py", "b.py", "a.py"], "source": "a.py", "target": "b.py", "line": None}
    graph = document()["graph_diff"]

    def text(count: int, *findings: dict[str, Any]) -> str:
        solved = graph | {"broken_cycles": [cycle] * count}
        return render_comment(document(*findings, fixed=2, graph_diff=solved), "https://x.dev/1")

    assert "-1). Old findings that are gone: 2. Broken cycles: 1.\n" in text(1, finding())
    # The list ends there.
    assert "Broken cycles: 10 or more.\n" in text(10, finding())
    assert "Broken cycles" not in text(0, finding())
    # Good news and a page are no reason to disturb anybody.
    assert text(1) == ""


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/acme/shop/actions/runs/1/artifacts/2",
        "https://reports.example.com:8443/pr/12?a=1&copy=2#top",
        "https://localhost/a_(b)*c*~d'/%5B1%5D",
        "https://xn--bcher-kva.example",
    ],
)
def test_the_link_to_the_page(url: str) -> None:
    assert is_address(url)
    lines = render_comment(document(finding()), url).split("\n")
    assert lines[5] == f"[**Visual PR report**](<{url.replace('&', '&amp;')}>)"
    assert lines[4] == lines[6] == ""


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://example.com/",
        "HTTPS://example.com/",
        "//example.com/",
        "javascript:alert(1)",
        "data:text/html,x",
        "https://",
        "https:///path",
        "https://github.com@example.com/",
        "https://user:key@example.com/",
        "https://-example.com/",
        "https://example..com/",
        "https://[::1]/",
        "https://example.com:x/",
        "https://example.com\\@other.example/",
        "https://example.com/a b",
        " https://example.com/",
        "https://example.com/\n",
        "https://example.com/\n::error::x",
        "https://example.com/>) [x](https://other.example",
        "https://example.com/##[error]x",
        "https://example.com/](x)",
        "https://example.com/`x`",
        "https://example.com/|",
        "https://example.com/%zz",
        "https://example.com/\u202e",
        "https://ex\u0430mple.com/",
        "https://g\u0131thub.com/",
        "https://\u017fhop.example/",
        "https://\u212a.example/",
        "https://example.com/" + "a" * 2_000,
    ],
)
def test_other_addresses_are_refused(url: str) -> None:
    assert not is_address(url)
    with pytest.raises(ValueError, match="no plain https address"):
        render_comment(document(finding()), url)


def test_a_comment_is_never_too_long_for_github() -> None:
    many = [finding(message="&" * 600, path=f"{'x' * 200}/{n}.py") for n in range(20)]
    text = render_comment(document(*many, limits=["<" * 600] * 30))
    assert 55_000 < len(text.encode()) < 65_536
    assert text.endswith("\n\nThe rest is too long for a comment.\n")
    assert text.count("<details>") == text.count("</details>")
    text = render_comment(document(*many[:5], limits=["<" * 600] * 60))
    assert text.endswith("\n\n</details>\n\nThe rest is too long for a comment.\n")
    assert text.count("<details>") == text.count("</details>")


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
    assert "\nNo new findings, but not everything could be checked. Changed" in text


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
        "1 new finding: 1 medium. Changed files: 1 (+2, -1). Old findings that are gone: 2." in text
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
