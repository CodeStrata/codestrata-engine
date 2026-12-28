from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from codestrata.config import IngestConfig
from codestrata.contracts import (
    Category,
    Confidence,
    EvidenceClass,
    Finding,
    FindingStatus,
    OriginTool,
    Severity,
)
from codestrata.db import open_index
from codestrata.ingest import ingest_repository, sarif
from codestrata.ingest.sarif import SarifError, SarifResult, ingest_sarif
from codestrata.rules.exceptions import FILE_NAME, apply_exceptions

CONFIG = IngestConfig(max_workers=1)
HEAD = "a" * 40
NOW = 1_800_000_000
SOURCE = "import os\n\n\nclass Shop:\n    def pay(self, card):\n        os.system(card)\n"


def result(line: int | None = 6, **changes: Any) -> dict[str, Any]:
    region = {"region": {"startLine": line}} if line else {}
    location = {"physicalLocation": {"artifactLocation": {"uri": "src/shop.py"}, **region}}
    return {
        "ruleId": "py/command-injection",
        "message": {"text": "Command injection"},
        "locations": [location],
        **changes,
    }


def at(uri: str, **changes: Any) -> dict[str, Any]:
    return result(locations=[{"physicalLocation": {"artifactLocation": {"uri": uri, **changes}}}])


def run(*results: Any, tool: str = "CodeQL", commit: str | None = HEAD, **changes: Any) -> Any:
    provenance = [{"revisionId": commit}] if commit else []
    rules = changes.pop("rules", [])
    return {
        "tool": {"driver": {"name": tool, "rules": rules}},
        "versionControlProvenance": provenance,
        "results": list(results),
        **changes,
    }


def ingest(
    root: Path,
    *runs: Any,
    head: str | None = HEAD,
    commit: str | None = None,
    modified: tuple[str, ...] = (),
) -> tuple[SarifResult, list[Finding]]:
    path = root / "src/shop.py"
    if not path.exists():
        path.parent.mkdir(parents=True)
        path.write_text(SOURCE)
        (root / "Dockerfile").write_text("FROM scratch\n")
    source = root.parent / f"{root.name}.sarif"
    source.write_text(json.dumps({"version": "2.1.0", "runs": runs}))
    with open_index(root, fresh=False) as index:
        ingest_repository(root, index, CONFIG)
        done = ingest_sarif(
            root, index, [source], head=head, modified=modified, now=NOW, commit=commit
        )
        return done, index.findings()


def only(root: Path, *results: Any, **changes: Any) -> Finding:
    _, (finding,) = ingest(root, run(*results, **changes))
    return finding


def test_a_codeql_result_lands_on_its_method(tmp_path: Path) -> None:
    rule = {
        "id": "py/command-injection",
        "defaultConfiguration": {"level": "error"},
        "properties": {
            "tags": ["security", "external/cwe/cwe-078", "external/cwe/cwe-088"],
            "precision": "high",
            "security-severity": "9.8",
        },
    }
    finding = only(
        tmp_path,
        result(ruleIndex=0, partialFingerprints={"primaryLocationLineHash": "39fa:1", "a": "b"}),
        rules=[rule],
    )
    assert finding.symbol_id == "src/shop.py::Shop.pay"
    assert (finding.origin_tool, finding.evidence_class) == ("codeql", "sarif")
    assert (finding.severity, finding.confidence) == (Severity.CRITICAL, Confidence.HIGH)
    assert (finding.category, finding.status) == (Category.SECURITY, FindingStatus.OPEN)
    assert finding.control_tags == ("CWE-78", "CWE-88")
    assert finding.partial_fingerprint == "primaryLocationLineHash:39fa:1"
    assert (finding.source_commit_sha, finding.ingested_at) == (HEAD, NOW)


def test_other_tools(tmp_path: Path) -> None:
    semgrep_rule = {
        "id": "python.eval",
        "properties": {
            "precision": "very-high",
            "tags": ["CWE-95: Eval Injection", "LOW CONFIDENCE", "security"],
        },
    }
    sonar_rule = {"id": "S1481", "properties": {"tags": ["code-smell"]}}
    done, findings = ingest(
        tmp_path,
        run(
            result(ruleId="python.eval", fingerprints={"matchBasedId/v1": "77"}),
            tool="Semgrep OSS",
            rules=[semgrep_rule],
        ),
        run(result(ruleId="S1481", level="note"), tool="SonarQube", rules=[sonar_rule]),
        run(result(ruleId="SNYK-PYTHON-X-1", level="error"), tool="Snyk Open Source"),
        run(at("Dockerfile") | {"ruleId": "CVE-2026-1"}, tool="Trivy"),
        run(result(), result(), tool="ESLint"),
    )
    by_tool = {finding.origin_tool: finding for finding in findings}
    assert by_tool[OriginTool.SEMGREP].control_tags == ("CWE-95",)
    assert by_tool[OriginTool.SEMGREP].confidence is Confidence.LOW
    assert by_tool[OriginTool.SEMGREP].partial_fingerprint == "matchBasedId/v1:77"
    assert by_tool[OriginTool.SONAR].category is Category.HEALTH
    assert by_tool[OriginTool.SONAR].severity is Severity.LOW
    assert by_tool[OriginTool.SNYK].category is Category.SUPPLY_CHAIN
    assert by_tool[OriginTool.TRIVY].path == "Dockerfile"
    assert done == SarifResult(4, 0, 0, {"unsupported tool": 2})


@pytest.mark.parametrize(
    ("commit", "head", "asserted", "status"),
    [
        (HEAD, HEAD, None, "open"),
        (HEAD[:12], HEAD, None, "open"),
        ("b" * 40, HEAD, None, "stale"),
        ("b" * 40, HEAD, HEAD, "stale"),  # What the tool recorded wins.
        (HEAD, None, None, "stale"),
        (None, HEAD, None, "stale"),
        (None, HEAD, HEAD, "open"),
        (None, HEAD, "b" * 40, "stale"),
        ("a", HEAD, None, "stale"),
        ("main", "main", None, "stale"),
    ],
)
def test_only_proven_evidence_is_open(
    tmp_path: Path, commit: str | None, head: str | None, asserted: str | None, status: str
) -> None:
    _, (finding,) = ingest(tmp_path, run(result(), commit=commit), head=head, commit=asserted)
    assert finding.status == status
    # The lines of old evidence can be those of another method.
    assert (finding.symbol_id is None) == (status == "stale")


def test_the_hash_of_a_file_decides(tmp_path: Path) -> None:
    digest = hashlib.sha256(SOURCE.encode()).hexdigest()
    location = {"uri": "src/shop.py", "index": 0}
    for value, commit, status in ((digest, None, "open"), ("0" * 64, HEAD, "stale")):
        artifacts = [{"location": location, "hashes": {"sha-256": value}}]
        finding = only(tmp_path, at("src/shop.py", index=0), commit=commit, artifacts=artifacts)
        assert finding.status == status
        # The index is optional.
        finding = only(tmp_path, at("./src/shop.py"), commit=commit, artifacts=artifacts)
        assert finding.status == status


def test_a_modified_file_is_not_the_one_of_the_commit(tmp_path: Path) -> None:
    items = run(result(), at("Dockerfile"))
    _, findings = ingest(tmp_path, items, modified=("src/shop.py",))
    assert {f.path: f.status for f in findings} == {"src/shop.py": "stale", "Dockerfile": "open"}


def test_runs_with_two_commits_prove_nothing(tmp_path: Path) -> None:
    provenance = [{"revisionId": HEAD}, {"revisionId": "b" * 40}]
    assert only(tmp_path, result(), versionControlProvenance=provenance).status == "stale"


def test_a_changed_file_makes_its_findings_stale(tmp_path: Path) -> None:
    assert only(tmp_path, result()).status == "open"
    (tmp_path / "src/shop.py").write_text(f"\n{SOURCE}")
    with open_index(tmp_path, fresh=False) as index:
        ingest_repository(tmp_path, index, CONFIG)
        (finding,) = index.findings()
    assert (finding.status, finding.symbol_id) == ("stale", None)


def test_the_same_content_keeps_its_findings_open(tmp_path: Path) -> None:
    assert only(tmp_path, result()).symbol_id
    with open_index(tmp_path, fresh=False) as index:
        index.set_meta({"extractor_digest": "older"})
        assert ingest_repository(tmp_path, index, CONFIG).updated == 2
        (finding,) = index.findings()
    assert (finding.status, finding.symbol_id) == ("open", "src/shop.py::Shop.pay")


def test_a_missing_file_is_stale(tmp_path: Path) -> None:
    assert only(tmp_path, at("src/gone.py")).status == "stale"


def test_a_suppression_in_the_file_does_not_silence_a_finding(tmp_path: Path) -> None:
    silenced = result(suppressions=[{"kind": "inSource", "status": "accepted"}])
    assert only(tmp_path, silenced).status == "open"


def test_results_that_are_not_problems(tmp_path: Path) -> None:
    done, findings = ingest(
        tmp_path,
        run(
            result(kind="pass"),
            result(baselineState="absent"),
            result(ruleId=""),
            result(locations=[]),
            result(kind="informational"),
        ),
    )
    assert [finding.severity for finding in findings] == [Severity.INFO]
    assert done.skipped == {
        "fixed since the baseline": 1,
        "no location in the repository": 1,
        "no rule": 1,
        "not a problem": 1,
    }


def test_paths(tmp_path: Path) -> None:
    bases = {
        "%SRCROOT%": {"uri": "file:///ci/work/repo/"},
        "SRC": {"uri": "src/", "uriBaseId": "%SRCROOT%"},
        "LOOP": {"uri": "a/", "uriBaseId": "LOOP"},
    }
    good = [
        at("src/shop.py"),
        at("./src/x/../shop.py"),
        at("src%2Fshop.py"),
        at("shop.py", uriBaseId="SRC"),
        at("file:///ci/work/repo/src/shop.py"),
        at(f"file://{tmp_path.resolve()}/src/shop.py"),
        at(f"{tmp_path.resolve()}/src/shop.py"),
    ]
    for item in good:
        assert only(tmp_path, item, originalUriBaseIds=bases).path == "src/shop.py"
    bad = [
        "../../etc/passwd",
        "/etc/passwd",
        "file:///ci/work/repo/../other/a.py",
        "file://host/ci/work/repo/a.py",
        "https://example.com/a.py",
        "src\\shop.py",
        "a%00b.py",
        "http://[x",
        "C:/a.py",
        "",
    ]
    done, findings = ingest(tmp_path, run(*map(at, bad), originalUriBaseIds=bases))
    assert (findings, done.skipped) == ([], {"no location in the repository": len(bad)})
    assert only(tmp_path, at("x.py", uriBaseId="LOOP"), originalUriBaseIds=bases).path


def test_a_base_is_not_always_the_repository(tmp_path: Path) -> None:
    root = tmp_path.resolve().as_uri()
    bases = {
        "%SRCROOT%": {"uri": "file:///ci/repo/"},
        "SRC": {"uri": "file:///ci/repo/src/"},
        "HOME": {"uri": "file:///home/ci/.m2/"},
        "LOCAL": {"uri": f"{root}/src/"},
        "ROOTPATH": {"uri": "file:///"},
    }
    for item in (
        at("file:///ci/repo/src/shop.py"),
        at("shop.py", uriBaseId="SRC"),
        at("shop.py", uriBaseId="LOCAL"),
        at("src/shop.py", uriBaseId="ROOTPATH"),
        at("src/shop.py", uriBaseId="UNKNOWN"),
    ):
        assert only(tmp_path, item, originalUriBaseIds=bases).path == "src/shop.py"
    _, findings = ingest(
        tmp_path, run(at("src/shop.py", uriBaseId="HOME"), originalUriBaseIds=bases)
    )
    assert findings == []
    # A scan of one folder of the repository.
    folder = {"%SRCROOT%": {"uri": f"{root}/src/"}}
    item = at("shop.py", uriBaseId="%SRCROOT%")
    assert only(tmp_path, item, originalUriBaseIds=folder).path == "src/shop.py"
    provenance = [{"revisionId": HEAD, "mappedTo": {"uri": "file:///other/"}}]
    item = at("file:///other/src/shop.py")
    assert only(tmp_path, item, versionControlProvenance=provenance).path == "src/shop.py"


def test_a_scan_of_more_than_the_repository(tmp_path: Path) -> None:
    root = tmp_path / "packages/a"
    root.mkdir(parents=True)
    parent = tmp_path.resolve().as_uri()
    bases = {"%SRCROOT%": {"uri": f"{parent}/"}}
    inside = at("packages/a/src/shop.py", uriBaseId="%SRCROOT%")
    outside = at(f"{parent}/src/shop.py")
    _, findings = ingest(root, run(inside, outside, originalUriBaseIds=bases))
    assert [finding.path for finding in findings] == ["src/shop.py"]
    # Another machine, as Trivy writes it.
    bases = {"ROOTPATH": {"uri": "file:///ci/a/"}}
    item = at("src/shop.py", uriBaseId="ROOTPATH")
    assert only(root, item, originalUriBaseIds=bases).path == "src/shop.py"


def test_paths_that_are_not_escaped_or_go_through_a_link(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    (root / "C#").mkdir(parents=True)
    for name in ("a.cs", "b.cs"):
        (root / "C#" / name).write_text("class A {}\n")
    link = tmp_path / "link"
    link.symlink_to(root, target_is_directory=True)
    items = [at(f"{root.resolve()}/C#/a.cs"), at(f"{link.as_uri()}/C%23/b.cs")]
    _, findings = ingest(link, run(*items))
    assert {finding.path for finding in findings} == {"C#/a.cs", "C#/b.cs"}


def test_a_file_that_is_too_large_to_read_is_never_proven(tmp_path: Path) -> None:
    with (tmp_path / "package-lock.json").open("wb") as handle:
        handle.truncate(CONFIG.max_file_bytes + 1)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/shop.py").write_text(SOURCE)
    assert only(tmp_path, at("package-lock.json")).status == "stale"


def test_the_innermost_symbol(tmp_path: Path) -> None:
    done, findings = ingest(tmp_path, run(*map(result, (1, 4, 5, 6, 7, 99))))
    assert done.findings == 6
    shop = "src/shop.py::Shop"
    symbols = [finding.symbol_id for finding in sorted(findings, key=lambda f: f.line_start or 0)]
    assert symbols == [None, shop, f"{shop}.pay", f"{shop}.pay", None, None]


def test_the_path_can_be_in_the_list_of_artifacts(tmp_path: Path) -> None:
    artifacts = [{"location": {"uri": "src/shop.py"}}]
    item = result(locations=[{"physicalLocation": {"artifactLocation": {"index": 0}}}])
    assert only(tmp_path, item, artifacts=artifacts).path == "src/shop.py"
    # But not when the result names another file.
    outside = run(at("/etc/passwd", index=0), artifacts=artifacts)
    assert ingest(tmp_path, outside)[1] == []


def test_a_repeated_result_keeps_the_worst(tmp_path: Path) -> None:
    done, (finding,) = ingest(
        tmp_path,
        run(
            result(level="note", taxa=[{"id": "79", "toolComponent": {"name": "CWE"}}]),
            result(level="error", taxa=[{"id": "CWE-8"}]),
        ),
    )
    assert done.duplicates == 1
    assert (finding.severity, finding.control_tags) == (Severity.HIGH, ("CWE-8", "CWE-79"))


def test_the_order_of_repeated_results_does_not_matter(tmp_path: Path) -> None:
    notes = [result(level=level) for level in ("note", "error")]
    for items in (notes, notes[::-1]):
        assert only(tmp_path, *items).severity is Severity.HIGH
    # Proven evidence is worth more than old evidence.
    runs = [run(result(level="note")), run(result(level="error"), commit="b" * 40)]
    for ordered in (runs, runs[::-1]):
        _, (finding,) = ingest(tmp_path, *ordered)
        assert (finding.status, finding.severity) == ("open", Severity.LOW)
        assert finding.symbol_id


def test_two_packages_with_one_vulnerability(tmp_path: Path) -> None:
    items = [at("Dockerfile") | {"ruleId": "CVE-2026-1"} for _ in range(2)]
    for item, name in zip(items, ("openssl", "libssl"), strict=True):
        item["locations"][0]["message"] = {"text": f"Dockerfile: {name}@3.0"}
    done, findings = ingest(tmp_path, run(*items, tool="Trivy"))
    assert (len(findings), done.duplicates) == (2, 0)


@pytest.mark.parametrize(
    "changes",
    [
        {"results": None},
        {"results": [], "invocations": [{"executionSuccessful": False}]},
        {"results": [{"kind": "pass"}], "invocations": [{"executionSuccessful": False}]},
    ],
)
def test_a_failed_run_does_not_clear_the_findings(tmp_path: Path, changes: Any) -> None:
    ingest(tmp_path, run(result()))
    with pytest.raises(SarifError, match="codeql run failed"):
        ingest(tmp_path, run() | changes)
    with open_index(tmp_path, fresh=False) as index:
        assert len(index.findings()) == 1


def test_a_new_run_replaces_the_findings_of_its_tool(tmp_path: Path) -> None:
    ingest(tmp_path, run(result()), run(result(), tool="Semgrep"))
    _, findings = ingest(tmp_path, run())
    assert [finding.origin_tool for finding in findings] == ["semgrep"]


def test_the_same_input_gives_the_same_rows(tmp_path: Path) -> None:
    runs = run(result(), result(4), at("Dockerfile"))
    assert ingest(tmp_path, runs)[1] == ingest(tmp_path, runs)[1]


def test_secrets_are_masked(tmp_path: Path) -> None:
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    region = {"startLine": 6, "snippet": {"text": f"key = '{key}'"}}
    place = {"artifactLocation": {"uri": "src/shop.py"}, "region": region}
    item = result(message={"text": f"Found {key}\x1b[31m"}, locations=[{"physicalLocation": place}])
    finding = only(tmp_path, item)
    assert finding.message == "Found AKIA**** [31m"
    assert finding.evidence_masked == "key = 'AKIA****'"
    # An unknown kind of secret cannot be masked, so its text is not stored.
    assert only(tmp_path, item | {"ruleId": "generic-api-key"}).evidence_masked is None


def test_a_credential_is_not_cut_before_masking(tmp_path: Path) -> None:
    url = "https://u:pw123456@host"
    for padding in ("x" * 1981 + " ", " " * 1981, " " * 19_980, "x " * 20_000):
        region = {"startLine": 6, "snippet": {"text": padding + url}}
        place = {"artifactLocation": {"uri": "src/shop.py"}, "region": region}
        messages: list[dict[str, Any]] = [
            {"text": padding + url},
            {"text": "{0}", "arguments": [padding + url]},
            {"text": padding + "https://u:{0}@host", "arguments": ["pw123456"]},
        ]
        for message in messages:
            item = result(message=message, locations=[{"physicalLocation": place}])
            assert "pw123" not in only(tmp_path, item).model_dump_json()


def test_a_credential_with_wide_spacing_is_masked(tmp_path: Path) -> None:
    text = "x" * 469 + " password" + " " * 17 + "= correcthorsebattery9"
    region = {"startLine": 6, "snippet": {"text": text}}
    place = {"artifactLocation": {"uri": "src/shop.py"}, "region": region}
    evidence = only(tmp_path, result(locations=[{"physicalLocation": place}])).evidence_masked
    assert evidence and "correct" not in evidence


def test_shared_texts_do_not_multiply(tmp_path: Path) -> None:
    cwes = " ".join(f"CWE-{number}" for number in range(1, 9_000))
    rule = {"id": "py/command-injection", "properties": {"cwe": [cwes, *cwes.split()]}}
    assert len(only(tmp_path, result(), rules=[rule]).control_tags) <= 50
    bases = {"B": {"uri": "a" * 5_000}}
    _, findings = ingest(tmp_path, run(at("x", uriBaseId="B"), originalUriBaseIds=bases))
    assert findings == []


def test_a_message_template_cannot_grow(tmp_path: Path) -> None:
    message = {"text": "{0}" * 600, "arguments": ["A " * 9_000]}
    assert len(only(tmp_path, result(message=message)).message) <= 2_000


def test_the_code_around_a_secret_is_not_stored(tmp_path: Path) -> None:
    region = {"startLine": 6, "snippet": {"text": 'connect("hunter2hunter2")'}}
    place = {"artifactLocation": {"uri": "src/shop.py"}, "region": region}
    item = result(ruleId="S2068", locations=[{"physicalLocation": place}])
    cwe = item | {"taxa": [{"id": "798", "toolComponent": {"name": "CWE"}}]}
    assert only(tmp_path, cwe).evidence_masked is None
    rule = {"id": "S2068", "shortDescription": {"text": "Hard-coded credentials"}}
    assert only(tmp_path, item, rules=[rule]).evidence_masked is None
    assert only(tmp_path, item).evidence_masked


def test_properties_of_trivy_and_snyk(tmp_path: Path) -> None:
    trivy = {"tags": ["vulnerability", "security", "LOW"], "precision": "very-high"}
    rule = {"id": "py/command-injection", "properties": trivy}
    assert only(tmp_path, result(), rules=[rule]).confidence is Confidence.HIGH
    rule = {"id": "py/command-injection", "properties": {"cwe": ["CWE-79"], "tags": ["XSS"]}}
    assert only(tmp_path, result(), rules=[rule]).control_tags == ("CWE-79",)
    item = result(ruleId="snyk:lic:npm:x:GPL-3.0")
    assert only(tmp_path, item).category is Category.SUPPLY_CHAIN


def test_the_exact_rule_comes_before_its_parent(tmp_path: Path) -> None:
    rules = [
        {"id": "r", "defaultConfiguration": {"level": "note"}},
        {"id": "r/a", "defaultConfiguration": {"level": "error"}},
    ]
    assert only(tmp_path, result(ruleId="r/a"), rules=rules).severity is Severity.HIGH
    assert only(tmp_path, result(ruleId="r/b"), rules=rules).severity is Severity.LOW


def test_rules_in_extensions_and_message_templates(tmp_path: Path) -> None:
    rule = {
        "id": "CA1",
        "messageStrings": {"default": {"text": "{0} calls {1} and {9}"}},
        "relationships": [{"target": {"id": "22", "toolComponent": {"name": "cwe"}}}],
    }
    tool = {"driver": {"name": "CodeQL"}, "extensions": [{"rules": [{"id": "other"}, rule]}]}
    message = {"id": "default", "arguments": ["a", "b"]}
    indexed = result(message=message, rule={"index": 1, "toolComponent": {"index": 0}})
    del indexed["ruleId"]
    for item in (indexed, result(message=message, ruleId="CA1/2")):
        _, (finding,) = ingest(tmp_path, run(item) | {"tool": tool})
        assert finding.message == "a calls b and {9}"
        assert finding.control_tags == ("CWE-22",)


def test_the_time_of_the_scan(tmp_path: Path) -> None:
    for end, expected in (
        ("2026-12-22T00:00:00Z", 1_797_897_600),
        ("2026-12-22T00:00:00", 1_797_897_600),
        ("2999-01-01T00:00:00Z", NOW),
        ("yesterday", NOW),
        (7, NOW),
    ):
        invocations = [{"endTimeUtc": end}]
        assert only(tmp_path, result(), invocations=invocations).ingested_at == expected


@pytest.mark.parametrize(
    "junk",
    [
        None,
        7,
        [],
        {"ruleId": 7},
        result(kind=[], baselineState={}),
        result(partialFingerprints={"\ud800": "\ud800"}),
        {"ruleId": "r", "locations": {}, "ruleIndex": -1},
        result(ruleIndex=True, rule=[], level=[], message=[], taxa=7),
        result(10**30),
        result(-1),
        result(ruleId="\ud800"),
        result(partialFingerprints={"a": 1}, message={"text": "{0}", "arguments": 7}),
    ],
)
def test_malformed_results_do_not_stop_the_others(tmp_path: Path, junk: Any) -> None:
    _, findings = ingest(tmp_path, run(junk, result(4)))
    assert any(finding.line_start == 4 for finding in findings)


@pytest.mark.parametrize("score", ["high", None, "NaN", -1, "99", [], 10**400])
def test_a_wrong_score_falls_back_to_the_level(tmp_path: Path, score: Any) -> None:
    rule = {"id": "py/command-injection", "properties": {"security-severity": score}}
    assert only(tmp_path, result(level="error"), rules=[rule]).severity is Severity.HIGH


def test_files_that_are_not_sarif(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "x.sarif"
    root = tmp_path / "repository"
    root.mkdir()
    monkeypatch.setattr(sarif, "_MAX_BYTES", 200_000)
    with open_index(root, fresh=True) as index:

        def message() -> str:
            with pytest.raises(SarifError) as error:
                ingest_sarif(root, index, [source], head=HEAD, modified=(), now=NOW)
            return str(error.value)

        assert "No such file" in message()
        for text, expected in (
            ("{", "not valid JSON"),
            ("[" * 150_000, "not valid JSON"),
            ("[]", "no runs"),
            ('{"runs": []}', "only SARIF 2.1.0"),
            (" " * 200_001, "larger than"),
        ):
            source.write_text(text)
            assert expected in message()
        source.write_bytes(b"\xef\xbb\xbf" + b'{"version": "2.1.0", "runs": [7]}')
        assert ingest_sarif(root, index, [source], head=HEAD, modified=(), now=NOW).findings == 0


def test_findings_of_others_are_not_replaced(tmp_path: Path) -> None:
    own = Finding(
        id="x",
        rule_id="r",
        category=Category.HEALTH,
        severity=Severity.LOW,
        confidence=Confidence.HIGH,
        path="a.py",
        message="m",
    )
    with open_index(tmp_path, fresh=True) as index:
        index.replace_findings(
            [own], evidence_class=EvidenceClass.AST, origin_tools={OriginTool.CODESTRATA}
        )
        with pytest.raises(ValueError, match="does not belong"):
            index.replace_findings(
                [own], evidence_class=EvidenceClass.SARIF, origin_tools={OriginTool.CODEQL}
            )
        assert index.findings() == [own]


def test_semgrep_without_an_account_has_no_fingerprint(tmp_path: Path) -> None:
    item = result(fingerprints={"matchBasedId/v1": "requires login"})
    assert only(tmp_path, item, tool="Semgrep OSS").partial_fingerprint is None


def test_a_secret_in_a_message_is_not_stored(tmp_path: Path) -> None:
    rule = {"id": "js/hardcoded-credentials", "shortDescription": {"text": "Hard-coded secrets"}}
    text = 'The hard-coded value "hunter2hunter2" is used as [password](1).'
    found = result(ruleId="js/hardcoded-credentials", message={"text": text})
    assert only(tmp_path, found, rules=[rule]).message == "Hard-coded secrets"
    assert only(tmp_path, found).message == "js/hardcoded-credentials"
    assert b"hunter2" not in (tmp_path / ".codestrata/index.db").read_bytes()
    # Other messages stay as they are.
    assert only(tmp_path, result(message={"text": 'Uses "x"'})).message == 'Uses "x"'


def test_a_credential_in_the_path_of_a_missing_file(tmp_path: Path) -> None:
    done, findings = ingest(tmp_path, run(at("backup/ghp_" + "a1B2" * 9 + ".txt"), result()))
    assert done.skipped == {"a credential in the path": 1}
    assert [f.path for f in findings] == ["src/shop.py"]


def test_repeated_results_and_hashes_take_linear_time(tmp_path: Path) -> None:
    def taxa(first: int) -> list[Any]:
        return [{"id": str(first + n), "toolComponent": {"name": "CWE"}} for n in range(50)]

    results = [result(taxa=taxa(50 * n + 2_000)) for n in range(1_000)] + [result()] * 20_000
    hashes = [
        {"location": {"uri": "src/shop.py"}, "hashes": {"sha-256": f"{n:064}"}}
        for n in range(20_000)
    ]
    started = time.process_time()
    done, (finding,) = ingest(tmp_path, run(*results, artifacts=hashes))
    assert time.process_time() - started < 30
    assert done.duplicates == 20_999
    # The same 50 tags in any order.
    assert finding.control_tags == tuple(f"CWE-{n}" for n in range(2_000, 2_050))
    assert finding.status is FindingStatus.STALE


def test_bases_cannot_make_a_path_very_long(tmp_path: Path) -> None:
    bases = {f"B{n}": {"uri": "a" * 3_000 + "/", "uriBaseId": f"B{n + 1}"} for n in range(4)}
    done, findings = ingest(tmp_path, run(at("x.py", uriBaseId="B0"), originalUriBaseIds=bases))
    assert (done.skipped, findings) == ({"no location in the repository": 1}, [])


def test_the_id_follows_the_code_and_not_the_line(tmp_path: Path) -> None:
    first = only(tmp_path, result())
    path = tmp_path / "src/shop.py"
    path.write_text("# new\n\n" + SOURCE)
    moved = only(tmp_path, result(8))
    assert (moved.id, moved.line_start) == (first.id, 8)
    lines = SOURCE.split("\n")
    lines[5] += "  # changed"
    path.write_text("\n".join(lines))
    assert only(tmp_path, result()).id != first.id


def test_a_stale_result_never_has_the_id_of_proven_code(tmp_path: Path) -> None:
    """So an exception for the code that a person has seen cannot cover it."""

    fresh = only(tmp_path, result())
    stale = only(tmp_path, result(), commit="b" * 40)
    assert (stale.status, stale.id != fresh.id) == (FindingStatus.STALE, True)
    # With a fingerprint they are the same finding, and no exception changes what is stale.
    print_ = {"partialFingerprints": {"primaryLocationLineHash": "39fa:1"}}
    ids = {only(tmp_path, result(n, **print_), commit="b" * 40).id for n in (6, 9)}
    assert len(ids) == 1


def test_packages_that_share_a_line_stay_apart(tmp_path: Path) -> None:
    def vulnerability(name: str) -> dict[str, Any]:
        item = result(3, ruleId="CVE-2024-1")
        item["locations"][0]["message"] = {"text": name}
        return item

    _, findings = ingest(tmp_path, run(vulnerability("a"), vulnerability("b"), tool="Trivy"))
    assert len({finding.id for finding in findings}) == 2


def spot(line: int, column: int, mark: str | None, **changes: Any) -> dict[str, Any]:
    marks = {"partialFingerprints": {"primaryLocationLineHash": mark}} if mark else {}
    item = result(line, **marks, **changes)
    item["locations"][0]["physicalLocation"]["region"]["startColumn"] = column
    return item


def ids(root: Path, *results: Any) -> set[str]:
    return {finding.id for finding in ingest(root, run(*results))[1]}


def test_a_fingerprint_is_the_identity(tmp_path: Path) -> None:
    first = only(tmp_path, spot(6, 9, "39fa:1"))
    path = tmp_path / "src/shop.py"
    # It survives a move to another place, also when the tool says the same of another text.
    path.write_text("# new\n\n" + SOURCE.replace("card", "number"))
    assert only(tmp_path, spot(8, 9, "39fa:1")).id == first.id
    # A second problem of the same rule, in the same file and method, is not covered.
    both = ids(tmp_path, spot(8, 9, "39fa:1"), spot(8, 9, "77cc:1"))
    assert (len(both), first.id in both) == (2, True)
    assert only(tmp_path, spot(8, 9, "39fa:1", ruleId="py/other")).id != first.id
    _, findings = ingest(tmp_path, run(), run(spot(8, 9, "39fa:1"), tool="Semgrep"))
    assert first.id not in {finding.id for finding in findings}


def test_an_exception_covers_one_finding_also_after_a_move(tmp_path: Path) -> None:
    first = only(tmp_path, spot(6, 9, "39fa:1"))
    entry = {
        "id": "ex-1",
        "finding_id": first.id,
        "status": "approved",
        "reason": "accepted_risk",
        "rationale": "The card comes from us.",
        "approver": "Ada",
        "approved_at": "2027-01-01",
        "expires_at": "2027-06-01",
    }
    (tmp_path / FILE_NAME).parent.mkdir(exist_ok=True)
    (tmp_path / FILE_NAME).write_text(yaml.safe_dump({"exceptions": [entry]}))

    def statuses(*results: Any) -> list[str]:
        ingest(tmp_path, run(*results))
        with open_index(tmp_path, fresh=False) as index:
            assert not apply_exceptions(tmp_path, index, NOW).problems
            return sorted(finding.status for finding in index.findings())

    (tmp_path / "src/shop.py").write_text("# new\n\n" + SOURCE)
    assert statuses(spot(8, 9, "39fa:1")) == ["excepted"]
    assert statuses(spot(8, 9, "39fa:1"), spot(8, 19, "77cc:1")) == ["excepted", "open"]
    # The tool gives both the same fingerprint, so a person has to look again.
    assert statuses(spot(8, 9, "39fa:1"), spot(8, 19, "39fa:1")) == ["open", "open"]
    # A stale finding has the same ID, but the exception does not count for it.
    ingest(tmp_path, run(spot(8, 9, "39fa:1"), commit="b" * 40))
    with open_index(tmp_path, fresh=False) as index:
        report = apply_exceptions(tmp_path, index, NOW)
        assert [f.status for f in index.findings()] == ["stale"]
    assert (report.applied, report.expired, report.unused) == ({}, (), ())


@pytest.mark.parametrize("mark", ["39fa:1", None])
def test_two_findings_never_share_an_id(tmp_path: Path, mark: str | None) -> None:
    alone = only(tmp_path, spot(6, 9, mark)).id
    # On one line, and on two lines of one method.
    pairs = [(spot(6, 9, mark), spot(6, 19, mark)), (spot(5, 9, mark), spot(6, 9, mark))]
    for pair in pairs:
        before = ids(tmp_path, *pair)
        assert (len(before), before) == (2, ids(tmp_path, *pair[::-1]))
        if mark:
            # Which of the two a person has seen is not known, so an exception covers neither.
            assert alone not in before
    # They keep their IDs when the code moves.
    before = ids(tmp_path, *pairs[0])
    (tmp_path / "src/shop.py").write_text("# new\n\n" + SOURCE)
    assert ids(tmp_path, spot(8, 9, mark), spot(8, 19, mark)) == before


@pytest.mark.parametrize("line", [3, 6, 60])
def test_results_that_differ_only_in_their_words_or_their_end(tmp_path: Path, line: int) -> None:
    """The line can be empty, a statement, or not in the file."""

    said = [result(line, message={"text": text}) for text in ("argument user", "argument path")]
    ends = [result(line), result(line), result(line)]
    for item, end in zip(ends, (None, 400, 500), strict=True):
        item["locations"][0]["physicalLocation"]["region"]["endLine"] = end
    packages = [result(line, ruleId="DLA-1"), result(line, ruleId="DLA-1")]
    for item, name in zip(packages, "ab", strict=True):
        item["locations"][0]["message"] = {"text": name}
    for items in (said, ends, packages):
        together = ids(tmp_path, *items)
        assert (len(together), together) == (len(items), ids(tmp_path, *items[::-1]))
        # The digest of a readable line has its end, so those are never the same.
        if items is not ends:
            assert only(tmp_path, items[0]).id not in together


def test_two_secrets_on_one_line(tmp_path: Path) -> None:
    items = [result(ruleId="hardcoded-secret", message={"text": text}) for text in ("ab", "cd")]
    assert len(ids(tmp_path, *items)) == 2


def test_long_fingerprints(tmp_path: Path) -> None:
    first, second = (only(tmp_path, spot(6, 9, "f" * 300 + end)) for end in "ab")
    assert first.id != second.id
    assert first.partial_fingerprint and len(first.partial_fingerprint) == 200


def test_a_run_that_failed_after_some_results_says_so(tmp_path: Path) -> None:
    failed = run(result(), invocations=[{"executionSuccessful": False}])
    done, findings = ingest(tmp_path, failed)
    assert (len(findings), done.skipped) == (1, {"the tool did not finish": 1})
    assert ingest(tmp_path, run(tool="Checkov"))[0].skipped == {"no run of a supported tool": 1}


def test_an_old_result_for_another_problem_on_the_line_stays(tmp_path: Path) -> None:
    current, old = spot(6, 9, "39fa:1"), spot(6, 9, "77cc:1")
    done, findings = ingest(tmp_path, run(current), run(current, old, commit="b" * 40))
    assert sorted(f.status for f in findings) == ["open", "stale"]
    assert (done.stale, done.duplicates) == (1, 1)


def test_findings_of_a_whole_file_stay_apart(tmp_path: Path) -> None:
    items = [result(None, message={"text": text}) for text in ("No user", "No health check")]
    assert len(ids(tmp_path, *items, *items)) == 2


def test_old_evidence_does_not_change_the_id_of_a_current_finding(tmp_path: Path) -> None:
    current = run(spot(6, 9, "39fa:1"))
    (alone,) = ingest(tmp_path, current)[1]
    for lines in ((3,), (3, 4)):
        old = run(*(spot(line, 9, "39fa:1") for line in lines), commit="b" * 40)
        for runs in ((current, old), (old, current)):
            findings = ingest(tmp_path, *runs)[1]
            assert len(findings) == len({f.id for f in findings}) == len(lines) + 1
            assert [f.id for f in findings if f.status is FindingStatus.OPEN] == [alone.id]


def test_of_too_many_results_the_worst_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sarif, "_MAX_FINDINGS", 3)
    levels = ["note"] * 9 + ["error", "warning"]
    items = [
        spot(6, 9, None, level=level, message={"text": f"no {number}"})
        for number, level in enumerate(levels)
    ]
    done, first = ingest(tmp_path, run(*items))
    assert sorted(f.severity for f in first) == ["high", "low", "medium"]
    assert done.skipped == {"too many results": 8}
    for others in (items[::-1], items[5:] + items[:5]):
        again, findings = ingest(tmp_path, run(*others))
        assert (findings, again.skipped) == (first, done.skipped)
    # A repeated result counts once, and the worst of its levels decides.
    more = [spot(6, 9, None, level="error", message={"text": f"no {n}"}) for n in (0, 1)]
    for others in ((*more, *items), (*items, *more)):
        again, findings = ingest(tmp_path, run(*others))
        assert (again.skipped, again.duplicates) == (done.skipped, 2)
        assert [f.severity for f in findings] == ["high"] * 3


def test_an_exception_does_not_pass_to_another_when_its_finding_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alone = only(tmp_path, spot(6, 9, "39fa:1", level="note")).id
    monkeypatch.setattr(sarif, "_MAX_FINDINGS", 1)
    worse = spot(6, 19, "39fa:1", level="error")
    done, (finding,) = ingest(tmp_path, run(spot(6, 9, "39fa:1", level="note"), worse))
    assert (finding.severity, finding.id != alone) == (Severity.HIGH, True)
    assert done.skipped == {"too many results": 1}
