from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from tests.rules.repository import check, of, write

from codestrata.config import Config, IngestConfig, PolicyConfig
from codestrata.contracts import EvidenceClass, Finding, OriginTool, Severity
from codestrata.db import open_index
from codestrata.ingest import ingest_repository
from codestrata.ingest.anchors import Anchors
from codestrata.rules.engine import Outcome, evaluate_rules
from codestrata.rules.model import load_catalog

RANDOM = "x9$Kq2" + "Lm7#vR4pZ"
SHELL = "import os\n\n\ndef f(x):\n    os.system(x)\n"
RULE = "security.command-injection"


def test_a_finding_says_where_and_why(tmp_path: Path) -> None:
    findings, report = check(tmp_path, {"a.py": SHELL})
    (finding,) = of(findings, RULE)
    assert (finding.path, finding.line_start, finding.symbol_id) == ("a.py", 5, "a.py::f")
    assert finding.evidence_masked == "os.system(x)"
    assert finding.message.startswith("os.system runs a shell command")
    assert "CWE-78" in finding.control_tags
    assert (finding.origin_tool, finding.evidence_class) == (
        OriginTool.CODESTRATA,
        EvidenceClass.AST,
    )
    result = next(r for r in report.results if r.rule.id == RULE)
    assert (result.outcome, result.findings) == (Outcome.CHECKED, 1)


def identifier(root: Path, text: str) -> str:
    (finding,) = of(check(root, {"a.py": text})[0], RULE)
    return finding.id


def test_the_id_follows_the_code_and_not_the_line(tmp_path: Path) -> None:
    first = identifier(tmp_path, SHELL)
    assert identifier(tmp_path, "# new\n\n" + SHELL) == first
    assert identifier(tmp_path, SHELL.replace("(x)\n", "(x)  \n")) == first
    # Other code on the line is something that nobody has approved.
    assert identifier(tmp_path, SHELL.replace("system(x)", "system(x + x)")) != first
    assert identifier(tmp_path, SHELL.replace("def f", "def g")) != first


def test_equal_lines_get_ids_of_their_own(tmp_path: Path) -> None:
    findings, _ = check(tmp_path, {"a.py": SHELL + "    os.system(x)\n"})
    assert len({finding.id for finding in of(findings, RULE)}) == 2


def test_two_matches_in_one_line_are_one_finding(tmp_path: Path) -> None:
    findings, _ = check(tmp_path, {"a.py": SHELL.replace("(x)\n", "(x); os.system(x + 'a')\n")})
    assert len(of(findings, RULE)) == 1


def test_a_credential_never_reaches_the_index(tmp_path: Path) -> None:
    files = {"a.py": f"password = '{RANDOM}'\n", "app.yml": f"password: '{RANDOM}'\n"}
    findings, report = check(tmp_path, files)
    assert {f.rule_id for f in findings} >= {
        "security.credential-in-code",
        "security.credential-literal",
    }
    assert RANDOM not in repr(findings) + repr(report)
    assert RANDOM.encode() not in (tmp_path / ".codestrata" / "index.db").read_bytes()
    assert report.secrets == (("a.py", 1), ("app.yml", 1))


def test_the_id_of_a_credential_does_not_confirm_a_guess(tmp_path: Path) -> None:
    text = "".join(f"password: 'Tr0ub4dor{n}'\n" for n in range(600))
    write(tmp_path, {"app.yml": text})
    with open_index(tmp_path, fresh=True) as index:
        ingest_repository(tmp_path, index, IngestConfig())
        anchors = Anchors(tmp_path, index, 1_000_000)
        subjects = [anchors.subject("app.yml", n, is_secret=False) for n in range(1, 601)]
    # So many values share so few digests that a fitting guess proves nothing.
    digests = {json.loads(subject or "")[2] for subject in subjects}
    assert max(map(len, digests)) == 2
    assert len(set(subjects)) == 600


def test_a_known_token_is_one_finding_and_not_two(tmp_path: Path) -> None:
    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    findings, _ = check(tmp_path, {"app.yml": f"token: {token}\n"})
    assert [f.rule_id for f in findings] == ["security.provider-token"]


def test_tests_count_less_and_dependencies_not_at_all(tmp_path: Path) -> None:
    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    text = f"{SHELL}y = '{token}'\n"
    files = {"tests/test_a.py": text, "vendor/a.py": text, "a.example.yml": "password: abc12345\n"}
    findings, _ = check(tmp_path, files)
    found = [(f.rule_id, f.path, f.severity) for f in findings if f.rule_id.startswith("security")]
    assert found == [("security.provider-token", "tests/test_a.py", Severity.MEDIUM)]


def test_a_rule_that_did_not_run_says_so(tmp_path: Path) -> None:
    _, report = check(tmp_path, {"a.py": "x = 1\n"})
    reasons = {r.rule.id: r.reason for r in report.results if r.outcome is Outcome.NOT_CHECKED}
    assert reasons.keys() == {
        "architecture.invalid-dependency-direction",
        "license.disallowed",
        "maintainability.dependency_age",
        "maintainability.hotspot",
        "quality.clone_indicator",
        "security.known_vulnerability",
        "technical_debt.deep-nesting",
        "technical_debt.excessive-branching",
        "testing.test-001",
    }
    assert all(reasons.values())
    policy = PolicyConfig(layers=("a", "b"), disallowed_licenses=("GPL-*",))
    _, report = check(tmp_path, config=Config(policy=policy))
    reasons = {r.rule.id: r.reason for r in report.results if r.outcome is Outcome.NOT_CHECKED}
    assert "architecture.invalid-dependency-direction" not in reasons
    assert "no lock file" in reasons["license.disallowed"]


def test_an_unknown_license_makes_the_rule_partial(tmp_path: Path) -> None:
    config = Config(policy=PolicyConfig(disallowed_licenses=("GPL-*",)))
    known, unknown = {"version": "1.0.0", "license": "MIT"}, {"version": "1.0.0"}
    for name, packages, reason in (
        ("a", {"node_modules/a": known}, ""),
        (
            "b",
            {"node_modules/a": known, "node_modules/b": unknown},
            "packages without a known license: 1",
        ),
    ):
        lock = json.dumps({"packages": packages})
        _, report = check(tmp_path / name, {"package-lock.json": lock}, config)
        result = next(r for r in report.results if r.rule.id == "license.disallowed")
        assert result.outcome is (Outcome.PARTIAL if reason else Outcome.CHECKED)
        assert result.reason == reason


def test_a_policy_that_fits_no_license_makes_the_rule_partial(tmp_path: Path) -> None:
    config = Config(policy=PolicyConfig(disallowed_licenses=("GPLv3",)))
    lock = {"packages": {"node_modules/a": {"version": "1.0.0", "license": "GPL-3.0-only"}}}
    _, report = check(tmp_path, {"package-lock.json": json.dumps(lock)}, config)
    result = next(r for r in report.results if r.rule.id == "license.disallowed")
    assert (result.outcome, "GPLv3" in result.reason) == (Outcome.PARTIAL, True)


def test_a_file_that_was_not_read_makes_a_rule_partial(tmp_path: Path) -> None:
    config = Config(ingest=IngestConfig(max_file_bytes=1000))
    files = {"big.py": "x = 1\n" * 1000, "package.json": "{"}
    _, report = check(tmp_path, files, config)
    results = {r.rule.id: r for r in report.results}
    assert results[RULE].outcome is Outcome.PARTIAL
    assert results["security.provider-token"].outcome is Outcome.PARTIAL
    assert results["quality.nesting"].outcome is Outcome.PARTIAL
    assert (
        results["dependency.mutable-version"].reason
        == "files that could not be read or parsed completely: 1"
    )
    assert results["testing.disabled"].outcome is Outcome.CHECKED


def test_a_slow_file_makes_a_rule_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object) -> None:
        raise TimeoutError

    monkeypatch.setattr("codestrata.rules.engine.CodeSites", fail)
    findings, report = check(tmp_path, {"a.py": SHELL})
    assert not of(findings, RULE)
    assert next(r for r in report.results if r.rule.id == RULE).outcome is Outcome.PARTIAL


def test_a_second_run_gives_the_same_and_keeps_other_findings(tmp_path: Path) -> None:
    write(tmp_path, {"a.py": SHELL})
    with open_index(tmp_path, fresh=True) as index:
        ingest_repository(tmp_path, index, IngestConfig())
        first = evaluate_rules(tmp_path, index, Config())
        before = index.findings()
        assert evaluate_rules(tmp_path, index, Config()) == first
        assert index.findings() == before
        other = before[0].model_copy(update={"id": "x", "rule_id": "health/x"})
        index.replace_findings(
            [other], evidence_class=other.evidence_class, origin_tools={OriginTool.CODESTRATA}
        )
        evaluate_rules(tmp_path, index, Config())
        assert "x" in {finding.id for finding in index.findings()}
        assert index.get_meta("ruleset_digest") == load_catalog().digest


def test_names_from_the_repository_cannot_break_a_message(tmp_path: Path) -> None:
    package = '{"dependencies": {"{0.__class__}\\u202e\\n": "*"}}'
    findings, _ = check(tmp_path, {"package.json": package})
    (finding,) = of(findings, "dependency.unbounded-requirement")
    assert finding.message == "{0.__class__}?? has no version, and no lock file sets one."


def test_measures(tmp_path: Path) -> None:
    deep = "def f(a, b, c, d, e, g):\n" + "".join(f"{'    ' * n}if a > {n}:\n" for n in range(1, 7))
    findings, _ = check(tmp_path, {"a.py": f"{deep}{'    ' * 7}return 1\n"})
    measured = {f.rule_id: f.message for f in findings if f.symbol_id == "a.py::f"}
    assert measured.keys() == {"quality.nesting", "technical_debt.excessive-parameters"}
    assert "6 parameters. The limit is 5" in measured["technical_debt.excessive-parameters"]


def rules_of(findings: list[Finding]) -> set[str]:
    return {finding.rule_id for finding in findings}


def test_other_rules_do_not_show_a_credential_in_the_same_line(tmp_path: Path) -> None:
    text = f"const o = {{ privateKey: '{RANDOM}', rejectUnauthorized: false }};\n"
    auth = f"import requests\nrequests.get('u',auth=('{RANDOM}',1),verify=False)\n"
    findings, _ = check(tmp_path, {"a.js": text, "b.py": auth})
    assert len(of(findings, "security.tls-disabled-in-code")) == 2
    assert RANDOM not in repr(findings)


def test_a_comment_cannot_silence_a_token(tmp_path: Path) -> None:
    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    findings, _ = check(tmp_path, {"README.md": f"curl -H '{token}' https://api.example.com\n"})
    assert rules_of(findings) == {"security.provider-token"}


@pytest.mark.parametrize(
    "text",
    [
        "import os\ndef f(x):\n    c = 'ls '\n    c += x\n    os.system(c)\n",
        "import os\nc = 'ls'\ndef f(c):\n    os.system(c)\n",
        "import os\nc = 'ls'\nfor c in read():\n    os.system(c)\n",
        "import os\nc = 'ls'\nc, d = read()\nos.system(c)\n",
    ],
)
def test_a_variable_with_a_second_value_is_not_constant(tmp_path: Path, text: str) -> None:
    assert RULE in rules_of(check(tmp_path / "bad", {"a.py": text})[0])
    safe = "import os\nc = 'ls'\nos.system(c)\n"
    assert RULE not in rules_of(check(tmp_path / "good", {"a.py": safe})[0])


def test_common_places_of_passwords(tmp_path: Path) -> None:
    files = {
        "docker-compose.yml": "services:\n  db:\n    environment:\n      - DB_PASSWORD=S3cret9x\n",
        "k8s.yml": "env:\n  - name: DB_PASSWORD\n    value: S3cret9x\n",
        ".npmrc": "//registry.npmjs.org/:_authToken=0a1b2c3d-4e5f\n",
        "url.yml": "database: postgres://me:S3cret9x@host/db\n",
    }
    findings, _ = check(tmp_path, files)
    found = of(findings, "security.credential-literal")
    assert {finding.path for finding in found} == files.keys()
    assert "S3cret9x" not in repr(findings)


def test_windows_text_is_read_and_binary_settings_are_missed(tmp_path: Path) -> None:
    (tmp_path / ".env").write_bytes("PASSWORD=S3cret9x\r\n".encode("utf-16"))
    findings, _ = check(tmp_path)
    assert "security.credential-literal" in rules_of(findings)
    assert "S3cret9x" not in repr(findings)
    (tmp_path / ".env").write_bytes(b"PASSWORD=S3cret9x\0\n")
    _, report = check(tmp_path)
    outcomes = {result.rule.id: result.outcome for result in report.results}
    assert outcomes["security.credential-literal"] is Outcome.PARTIAL


def test_a_rule_says_when_a_part_is_missing(tmp_path: Path) -> None:
    def partial(folder: str, files: dict[str, str], config: Config | None = None) -> set[str]:
        _, report = check(tmp_path / folder, files, config)
        return {r.rule.id for r in report.results if r.outcome is Outcome.PARTIAL}

    assert "ai.unpinned-mcp-server" in partial("harness", {".mcp.json": "{"})
    assert "security.debug-enabled" in partial("line", {"a.ini": "a=" + "b" * 30_000})
    broken = partial("syntax", {"a.py": "def f(:\n  x = = 1\n"})
    assert {"quality.nesting", "architecture.cycles", RULE} <= broken
    excluded = Config(ingest=IngestConfig(exclude=("a/**",)))
    assert RULE in partial("excluded", {"b.py": "x = 1\n"}, excluded)
    assert not partial("whole", {"b.py": "x = 1\n"})


def test_hidden_text_elsewhere_is_another_finding(tmp_path: Path) -> None:
    findings, _ = check(tmp_path, {"AGENTS.md": "one \u200b\ntwo \u200b\n"})
    assert len(of(findings, "ai.hidden-text")) == 2


def test_hostile_files_do_not_take_long(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    files = {
        "a.ini": ("[" + " " * 19_990 + "!\n") * 20,
        ".github/workflows/a.yml": "run: " + "${{github.event.issue " * 5_000 + "\n",
        ".github/workflows/b.yml": "\n" * 500_000 + "uses:" * 50_000,
        "a.js": "a.innerHTML=b;" * 5_000,
        "b.json": '{"a":"' + '"a":' * 50_000,
        "c.xml": "<add " + "key='" * 20_000,
        "d.py": "x = " + "(" * 1_000 + "1" + ")" * 1_000 + "\n",
        "e.md": "github_pat_" * 20_000,
        ".mcp.json": "/*" * 100_000,
        ".vscode/mcp.json": '\\"' * 400_000,
        "f.md": "-----BEGIN " + "PRIVATE KEY-----\n" + " " * 900_000 + "!",
        "g.yml": ("- A=" + " " * 19_990 + "x\n") * 50,
    }
    start = time.monotonic()
    findings, _ = check(tmp_path, files)
    assert time.monotonic() - start < 20
    assert len(of(findings, "security.html-injection")) == 1


def test_a_slow_condition_stops_at_the_time_limit(tmp_path: Path) -> None:
    text = "q = '" + "select " * 570 + "' + x\n" + "c.execute(q)\n" * 50_000
    config = Config(ingest=IngestConfig(parse_timeout_seconds=1))
    start = time.monotonic()
    _, report = check(tmp_path, {"a.py": text}, config)
    assert time.monotonic() - start < 10
    outcomes = {result.rule.id: result.outcome for result in report.results}
    assert outcomes["security.sql-injection"] is Outcome.PARTIAL


def test_a_message_shows_no_argument(tmp_path: Path) -> None:
    text = f"connect('{RANDOM}', f(1)).execute(f'select a from {{t}}')\n"
    findings, _ = check(tmp_path, {"a.py": text})
    assert of(findings, "security.sql-injection")[0].message.startswith("execute gets")
    assert RANDOM not in repr(findings)


def test_a_credential_that_looks_like_a_name_stays_out_of_its_id(tmp_path: Path) -> None:
    write(tmp_path, {"a.yml": "password: |\n  QWxhZGRpbjpvcGVuMTIz==\n  onlysmallletters=\n"})
    with open_index(tmp_path, fresh=True) as index:
        ingest_repository(tmp_path, index, IngestConfig())
        anchors = Anchors(tmp_path, index, 1_000_000)
        for line in (2, 3):
            subject = json.loads(anchors.subject("a.yml", line, is_secret=True) or "")
            assert subject[1] == ""


@pytest.mark.parametrize(
    "script",
    [
        'cd x ; echo "${{ github.event.issue.title }}"',
        '"echo \\"${{ github.event.issue.title }}\\""',
        "'echo ''${{ github.event.issue.title }}'' x'",
    ],
)
def test_the_whole_value_of_a_script_is_read(tmp_path: Path, script: str) -> None:
    files = {".github/workflows/a.yml": f"jobs:\n  a:\n    steps:\n      - run: {script}\n"}
    assert "ci.script-injection" in rules_of(check(tmp_path, files)[0])


def test_a_very_long_value_makes_a_rule_partial(tmp_path: Path) -> None:
    _, report = check(tmp_path, {"a.yml": f"run: {'a' * 5_000}\n"})
    outcomes = {result.rule.id: result.outcome for result in report.results}
    assert outcomes["ci.script-injection"] is Outcome.PARTIAL


def test_an_attribute_is_not_the_variable_with_its_name(tmp_path: Path) -> None:
    text = """def f(self, cur, t):
    query = f"select a from {t}"
    self.query = query
    cur.execute(query)
"""
    assert "security.sql-injection" in rules_of(check(tmp_path, {"a.py": text})[0])


def test_a_comment_cannot_silence_a_rule_for_code(tmp_path: Path) -> None:
    java = """class A {
  // SecureRandom
  void f() { String token = "" + new Random().nextInt(); }
}
"""
    python = 'import os\nos.system("ls " +  # shlex.quote(\n  x)\n'
    findings, _ = check(tmp_path, {"A.java": java, "a.py": python})
    assert len(of(findings, "security.insecure-random")) == 1
    assert len(of(findings, "security.command-injection")) == 1


def test_the_code_itself_does_silence_a_rule(tmp_path: Path) -> None:
    java = """class A {
  SecureRandom r;
  void f() { String token = "" + new Random().nextInt(); }
}
"""
    python = 'import os, shlex\nos.system("ls " + shlex.quote(x))\n'
    findings, _ = check(tmp_path, {"A.java": java, "a.py": python})
    assert not of(findings, "security.insecure-random")
    assert not of(findings, "security.command-injection")


def test_a_password_in_an_attribute(tmp_path: Path) -> None:
    text = f'<user password="{RANDOM}">bob</user>\n'
    findings, _ = check(tmp_path, {"users.xml": text})
    assert len(of(findings, "security.credential-literal")) == 1


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("app.config.js", "x = '" + "y" * 20_000 + "'; password = 'z'\n"),
        ("a.xml", ("<a>1</a>" * 2_000 + "\n") * 60),
    ],
)
def test_settings_that_were_left_out_make_a_rule_partial(
    tmp_path: Path, name: str, text: str
) -> None:
    _, report = check(tmp_path, {name: text})
    outcomes = {result.rule.id: result.outcome for result in report.results}
    assert outcomes["security.credential-literal"] is Outcome.PARTIAL


def test_many_findings_in_one_long_line(tmp_path: Path) -> None:
    text = json.dumps({"dependencies": {f"a{n:05}": "*" for n in range(40_000)}})
    start = time.monotonic()
    findings, _ = check(tmp_path, {"package.json": text})
    assert time.monotonic() - start < 20
    assert len(findings) >= 40_000


def test_a_private_key_in_joined_texts(tmp_path: Path) -> None:
    header = "-----BEGIN " + "PRIVATE KEY-----"
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEF"
    java = f'class A {{\n  String k = "{header}\\n" +\n    "{body}\\n" +\n    "x";\n}}\n'
    script = f"const k = ['{header}',\n  '{body}'].join('')\n"
    label = f'class B {{\n  String k = "{header}" +\n    name;\n}}\n'
    findings, _ = check(tmp_path, {"A.java": java, "a.js": script, "B.java": label})
    paths = [finding.path for finding in of(findings, "security.private-key-material")]
    assert paths == ["A.java", "a.js"]
