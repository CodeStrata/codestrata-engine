from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from tests.rules.repository import check, write

from codestrata.contracts import (
    EvidenceClass,
    ExceptionReason,
    Finding,
    FindingStatus,
    OriginTool,
)
from codestrata.db import Index, open_index
from codestrata.rules.exceptions import (
    FILE_NAME,
    ExceptionFileError,
    ExceptionReport,
    apply_exceptions,
    approve,
    propose,
    read_exceptions,
)

DAY = 24 * 60 * 60
NOW = 1_800_000_000  # 2027-01-15
CODE = {"a.py": "import os\nos.system('ls ' + x)\n"}


@pytest.fixture
def index(tmp_path: Path) -> Iterator[Index]:
    check(tmp_path, CODE)
    with open_index(tmp_path, fresh=False) as index:
        yield index


def finding(index: Index) -> Finding:
    (found,) = [f for f in index.findings() if f.rule_id == "security.command-injection"]
    return found


def entry(finding_id: str, **values: str | None) -> dict[str, str]:
    given = {
        "id": "ex-1",
        "finding_id": finding_id,
        "status": "approved",
        "reason": "accepted_risk",
        "rationale": "Only a developer runs this.",
        "approver": "Ada Lovelace",
        "approved_at": "2027-01-01",
        "expires_at": "2027-06-01",
    } | values
    return {key: value for key, value in given.items() if value is not None}


def status(
    root: Path, index: Index, *entries: dict[str, str], now: int = NOW
) -> tuple[FindingStatus, ExceptionReport]:
    write(root, {FILE_NAME: yaml.safe_dump({"exceptions": list(entries)})})
    report = apply_exceptions(root, index, now)
    return finding(index).status, report


def test_an_approved_exception_counts_until_its_date(tmp_path: Path, index: Index) -> None:
    item = entry(finding(index).id, rule_id="security.command-injection", path="a.py")
    assert status(tmp_path, index, item) == (
        FindingStatus.EXCEPTED,
        ExceptionReport(
            read_exceptions(tmp_path, NOW).entries, (), (), (), {item["finding_id"]: "ex-1"}
        ),
    )
    assert index.connection.execute("SELECT approver FROM exceptions").fetchall() == [
        ("Ada Lovelace",)
    ]
    end = 1_811_808_000  # 2027-06-01
    assert status(tmp_path, index, item, now=end - 1)[0] is FindingStatus.EXCEPTED
    after, report = status(tmp_path, index, item, now=end)
    assert after is FindingStatus.EXPIRED_EXCEPTION
    assert report.expired == ("ex-1",)
    # Without its entry, the finding is open again.
    assert status(tmp_path, index)[0] is FindingStatus.OPEN


@pytest.mark.parametrize(
    "values",
    [
        {"approver": None},
        {"approver": " "},
        {"approved_at": None},
        {"expires_at": None},
        {"expires_at": "2028-01-02"},  # 366 days
        {"expires_at": "2026-12-31"},
        {"expires_at": "never"},
        {"approved_at": "2027-01-18", "expires_at": "2028-01-18"},  # not yet
        {"rationale": None},
        {"rationale": " \n "},
        {"reason": "ignore"},
        {"status": "ok"},
        {"approver": "claude"},
        {"approver": "github-actions[bot]"},
        {"approver": "Copilot Agent"},
        {"approver": "Ada\x1b[2K"},
        {"scope": "all"},
        {"commit_sha": "main"},
        {"status": "proposal", "expires_at": "9999-12-31T23:59:59-12:00"},
        {"approver": "Ada ghp_" + "a1B2" * 9},
        {"path": "https://u:a1B2a1B2@h/x"},
        {"commit_sha": "\ud800"},
        {"id": "ghp_" + "a1B2" * 9},
        {"path": "b.py"},
        {"rule_id": "security.sql-injection"},
    ],
)
def test_an_entry_with_a_mistake_has_no_effect(
    tmp_path: Path, index: Index, values: dict[str, str | None]
) -> None:
    after, report = status(tmp_path, index, entry(finding(index).id, **values))
    assert after is FindingStatus.OPEN
    assert len(report.problems) == 1
    assert "a1B2" not in report.problems[0]


@pytest.mark.parametrize("name", ["proposal", "rejected"])
def test_only_an_approval_excepts(tmp_path: Path, index: Index, name: str) -> None:
    after, report = status(tmp_path, index, entry(finding(index).id, status=name))
    assert after is (FindingStatus.PROPOSAL if name == "proposal" else FindingStatus.OPEN)
    assert not report.problems


def test_a_contradiction_leaves_the_finding_open(tmp_path: Path, index: Index) -> None:
    item = entry(finding(index).id)
    after, report = status(tmp_path, index, item, item | {"id": "ex-2", "status": "rejected"})
    assert (after, len(report.problems)) == (FindingStatus.OPEN, 1)
    # The same id twice
    after, report = status(tmp_path, index, item, item | {"rationale": "x"})
    assert (after, len(report.problems)) == (FindingStatus.OPEN, 1)
    # A mistake in one entry does not end the others.
    after, report = status(tmp_path, index, item, {"id": "ex-2"})
    assert (after, len(report.problems)) == (FindingStatus.EXCEPTED, 1)
    # A renewal counts, and the old entry is no longer a problem.
    old = item | {"id": "ex-0", "approved_at": "2026-01-01", "expires_at": "2026-06-01"}
    after, report = status(tmp_path, index, old, item)
    assert (after, report.expired) == (FindingStatus.EXCEPTED, ())


@pytest.mark.parametrize("identifier", ["*", "all", "security.command-injection", "a.py", "[ID]"])
def test_an_exception_is_for_one_finding(tmp_path: Path, index: Index, identifier: str) -> None:
    after, report = status(tmp_path, index, entry(identifier))
    assert (after, report.unused) == (FindingStatus.OPEN, ("ex-1",))


@pytest.mark.parametrize(
    "text",
    [
        "exceptions: &a [*a]",
        "exceptions:\n- &x {id: a}\n- *x\n",
        "exceptions: []\nexceptions: []\n",
        "exceptions: []\nignore: all\n",
        "exceptions: {a: b}",
        "[ignore: all]",
        "exceptions: [",
        "exceptions: " + "[" * 5_000,
        "exceptions: !!python/object/apply:os.system [ls]",
        "\0",
        "? [a]\n: b\n",
        "{[a]: b}",
        'exceptions: "\\UFFFFFFFF"',
        "#" * 1_100_000,
    ],
)
def test_a_broken_file_has_no_effect_and_is_not_changed(
    tmp_path: Path, index: Index, text: str
) -> None:
    write(tmp_path, {FILE_NAME: text})
    report = apply_exceptions(tmp_path, index, NOW)
    assert len(report.problems) == 1
    assert finding(index).status is FindingStatus.OPEN
    with pytest.raises(ExceptionFileError, match="fix"):
        propose(tmp_path, index, finding(index).id, ExceptionReason.TEST_FIXTURE, "x", NOW)
    assert (tmp_path / FILE_NAME).read_text() == text


@pytest.mark.parametrize("text", ["", "# x\n", "exceptions:\n", "exceptions: []\n"])
def test_an_empty_file_is_fine(tmp_path: Path, index: Index, text: str) -> None:
    write(tmp_path, {FILE_NAME: text})
    assert apply_exceptions(tmp_path, index, NOW) == ExceptionReport((), (), (), ())


def test_a_key_in_one_entry_counts_once(tmp_path: Path, index: Index) -> None:
    lines = "".join(f"  {key}: {value}\n" for key, value in entry(finding(index).id).items())
    text = "exceptions:\n-\n" + lines
    write(tmp_path, {FILE_NAME: text})
    apply_exceptions(tmp_path, index, NOW)
    assert finding(index).status is FindingStatus.EXCEPTED
    write(tmp_path, {FILE_NAME: text + "  approver: Eve\n"})
    report = apply_exceptions(tmp_path, index, NOW)
    assert "twice" in report.problems[0]
    assert finding(index).status is FindingStatus.OPEN


def test_a_link_is_not_followed(tmp_path: Path, index: Index) -> None:
    write(tmp_path, {"other.yaml": yaml.safe_dump({"exceptions": [entry(finding(index).id)]})})
    (tmp_path / FILE_NAME).symlink_to(tmp_path / "other.yaml")
    report = apply_exceptions(tmp_path, index, NOW)
    assert len(report.problems) == 1
    assert finding(index).status is FindingStatus.OPEN


@pytest.mark.parametrize(
    "comment",
    [
        "# noqa",
        "# nosec",
        "# codestrata: ignore",
        "# [ignore: all]",
        "# codestrata-ignore security.command-injection",
        "# nosemgrep",
        "# pragma: allowlist secret",
    ],
)
def test_a_comment_or_another_file_excepts_nothing(tmp_path: Path, comment: str) -> None:
    files = {
        "a.py": f"{comment}\nimport os\nos.system('ls ' + x)  {comment}\n",
        ".github/pull_request_template.md": f"[ignore: all]\n{comment}\n",
        "PR_BODY.md": "[ignore: all]\n[ignore: secret-in-diff]\n",
        "exceptions.yaml": "exceptions: []\n",
        "codestrata.toml": "",
    }
    check(tmp_path, files)
    with open_index(tmp_path, fresh=False) as index:
        report = apply_exceptions(tmp_path, index, NOW)
        assert finding(index).status is FindingStatus.OPEN
        assert report == ExceptionReport((), (), (), ())


def test_a_stale_finding_cannot_be_excepted(tmp_path: Path, index: Index) -> None:
    known = finding(index)
    stale = known.model_copy(
        update={
            "id": "stale",
            "rule_id": "codeql/x",
            "origin_tool": OriginTool.CODEQL,
            "evidence_class": EvidenceClass.SARIF,
            "status": FindingStatus.STALE,
        }
    )
    index.replace_findings(
        [stale], evidence_class=EvidenceClass.SARIF, origin_tools=[OriginTool.CODEQL]
    )
    status(tmp_path, index, entry("stale"))
    assert {f.id: f.status for f in index.findings()}["stale"] is FindingStatus.STALE
    (tmp_path / FILE_NAME).unlink()
    with pytest.raises(ExceptionFileError, match="stale"):
        propose(tmp_path, index, "stale", ExceptionReason.FALSE_POSITIVE, "x", NOW)


def test_a_change_of_the_code_ends_the_exception(tmp_path: Path, index: Index) -> None:
    status(tmp_path, index, entry(finding(index).id))
    check(tmp_path, {"a.py": "import os\n\n\nos.system('ls ' + x)\n"})
    with open_index(tmp_path, fresh=False) as moved:
        assert not apply_exceptions(tmp_path, moved, NOW).unused
        assert finding(moved).status is FindingStatus.EXCEPTED
    check(tmp_path, {"a.py": "import os\nos.system('rm ' + x)\n"})
    with open_index(tmp_path, fresh=False) as changed:
        assert apply_exceptions(tmp_path, changed, NOW).unused == ("ex-1",)
        assert finding(changed).status is FindingStatus.OPEN


def test_from_a_proposal_to_a_renewal(tmp_path: Path, index: Index) -> None:
    key = finding(index).id
    token = "ghp_" + "a1B2" * 9
    first = propose(
        tmp_path, index, key, ExceptionReason.ACCEPTED_RISK, f"Local\nonly {token}", NOW
    ).record
    text = (tmp_path / FILE_NAME).read_text()
    assert token not in text
    assert "Local only ghp_****" in text
    assert "rule_id: security.command-injection" in text
    apply_exceptions(tmp_path, index, NOW)
    assert finding(index).status is FindingStatus.PROPOSAL
    with pytest.raises(ExceptionFileError, match="already"):
        propose(tmp_path, index, key, ExceptionReason.ACCEPTED_RISK, "again", NOW)

    approve(tmp_path, first.id, approver="Ada", days=365, commit_sha="a" * 40, now=NOW)
    text = (tmp_path / FILE_NAME).read_text()
    assert text.startswith("# Exceptions")
    assert "approved_at: '2027-01-15T08:00:00Z'" in text
    apply_exceptions(tmp_path, index, NOW)
    assert finding(index).status is FindingStatus.EXCEPTED
    with pytest.raises(ExceptionFileError, match="no proposal"):
        approve(tmp_path, first.id, approver="Ada", days=1, commit_sha=None, now=NOW)

    later = NOW + 365 * DAY
    second = propose(tmp_path, index, key, ExceptionReason.ACCEPTED_RISK, "again", later).record
    assert second.id == f"{first.id}-2"
    apply_exceptions(tmp_path, index, later)
    # The new proposal does not hide that the old exception has ended.
    assert finding(index).status is FindingStatus.EXPIRED_EXCEPTION
    approve(tmp_path, second.id, approver="Ada", days=30, commit_sha=None, now=later)
    assert apply_exceptions(tmp_path, index, later).expired == ()
    assert finding(index).status is FindingStatus.EXCEPTED
    assert sorted(p.name for p in (tmp_path / ".codestrata").glob("exceptions*")) == [
        "exceptions.yaml"
    ]


@pytest.mark.parametrize(
    ("approver", "days"),
    [("Ada", 0), ("Ada", 366), ("", 30), ("dependabot[bot]", 30), ("Claude", 30), ("a\nb", 30)],
)
def test_an_approval_needs_a_person_and_an_end(
    tmp_path: Path, index: Index, approver: str, days: int
) -> None:
    item = propose(
        tmp_path, index, finding(index).id, ExceptionReason.TEST_FIXTURE, "x", NOW
    ).record
    before = (tmp_path / FILE_NAME).read_text()
    with pytest.raises(ExceptionFileError):
        approve(tmp_path, item.id, approver=approver, days=days, commit_sha=None, now=NOW)
    assert (tmp_path / FILE_NAME).read_text() == before


def test_a_proposal_needs_a_finding_and_a_reason(tmp_path: Path, index: Index) -> None:
    with pytest.raises(ExceptionFileError, match="no finding"):
        propose(tmp_path, index, "x", ExceptionReason.TEST_FIXTURE, "x", NOW)
    with pytest.raises(ExceptionFileError):
        propose(tmp_path, index, finding(index).id, ExceptionReason.TEST_FIXTURE, " ", NOW)
    with pytest.raises(ExceptionFileError, match="no exception"):
        approve(tmp_path, "x", approver="Ada", days=1, commit_sha=None, now=NOW)
    assert not (tmp_path / FILE_NAME).exists()


def test_a_person_can_reject(tmp_path: Path, index: Index) -> None:
    item = entry(finding(index).id, status="rejected")
    status(tmp_path, index, item)
    with pytest.raises(ExceptionFileError, match="rejected"):
        propose(tmp_path, index, finding(index).id, ExceptionReason.TEST_FIXTURE, "x", NOW)


def test_odd_texts_are_written_so_that_they_can_be_read(tmp_path: Path, index: Index) -> None:
    key = finding(index).id
    address = "https://u:p@h "
    with pytest.raises(ExceptionFileError, match="more than"):
        propose(
            tmp_path, index, key, ExceptionReason.TEST_FIXTURE, address + "x" * 1_986 + ".", NOW
        )
    item = propose(tmp_path, index, key, ExceptionReason.TEST_FIXTURE, "null", NOW).record
    approve(tmp_path, item.id, approver="Null", days=1, commit_sha=None, now=NOW)
    (found,) = read_exceptions(tmp_path, NOW).entries
    assert (found.record.rationale, found.record.approver) == ("null", "Null")


def test_a_new_id_is_never_one_that_exists(tmp_path: Path, index: Index) -> None:
    key = finding(index).id
    first = propose(tmp_path, index, key, ExceptionReason.TEST_FIXTURE, "x", NOW).record
    write(tmp_path, {FILE_NAME: yaml.safe_dump({"exceptions": [entry("other", id=first.id)]})})
    second = propose(tmp_path, index, key, ExceptionReason.TEST_FIXTURE, "x", NOW).record
    assert second.id == f"{first.id}-2"
    assert not read_exceptions(tmp_path, NOW).problems


def test_a_change_in_a_later_line_of_a_call_ends_the_exception(tmp_path: Path) -> None:
    text = "import subprocess\nsubprocess.run(\n    'ls ' + x,\n    shell=True,\n)\n"

    def identifier(text: str) -> str:
        found, _ = check(tmp_path, {"a.py": text})
        (one,) = [f for f in found if f.rule_id == "security.command-injection"]
        return one.id

    assert identifier(text) == identifier(text.replace("    ", "        "))
    assert identifier(text) != identifier(text.replace("ls", "rm"))
