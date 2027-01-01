"""The first page: safety first, few entries, and no all-clear above a real hole (EN-36)."""

from __future__ import annotations

import json
import re
import subprocess
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.rules.repository import write

from codestrata.analysis.first_page import APPENDIX, MAX_ENTRIES, headline, surface
from codestrata.assessment import assess
from codestrata.config import Config
from codestrata.db import open_index
from codestrata.reporting.html import render_report
from codestrata.reporting.sarif import build_sarif
from codestrata.rules.model import load_catalog, parse_catalog

ALL_CLEAR = "No high-priority safety issues found in"
ACTION = ".github/workflows/ci.yml"
WORKFLOW = "on: push\njobs:\n  a:\n    steps:\n      - uses: someone/thing@v1\n"
TLS = "import requests\n\n\ndef get(u):\n    return requests.get(u, verify=False)\n"
BRANCHES = "def f{n}(a):\n" + "    if a: pass\n" * 14
TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
FIELDS = (
    "id kind title targets why change done_when severity confidence who conflicts_with review "
    "evidence_for"
).split()


def document(root: Path, given: dict[str, str], **values: Any) -> dict[str, Any]:
    write(root, given)
    with open_index(root, fresh=True) as index:
        return assess(root, index, Config(), now=1_800_000_000, name="shop", **values).document


def rules(found: dict[str, Any]) -> list[tuple[str, str]]:
    return [(entry["rule_id"], entry["kind"]) for entry in found["first_page"]]


def test_every_rule_has_a_tier_and_every_rule_of_the_first_page_its_texts() -> None:
    folder = files("codestrata.rules") / "catalog"
    given = [
        rule
        for item in folder.iterdir()
        if item.name.endswith(".yaml")
        for rule in yaml.safe_load(item.read_text(encoding="utf-8"))["rules"]
    ]
    assert not [rule["id"] for rule in given if "surface" not in rule]
    pages = {rule["id"] for rule in given if rule["surface"] == "page1"}
    assert pages == {
        "ai.bypass-permissions",
        "ai.hook-downloads-code",
        "ai.remote-model-code",
        "ai.secret-in-harness",
        "ai.unsafe-model-file",
        "ai.wildcard-permission",
        "ci.script-injection",
        "ci.unpinned-action",
        "ci.untrusted-checkout",
        "ci.write-all",
        "security.authentication-disabled",
        "security.hostname-verification-disabled",
        "security.known_vulnerability",
        "security.private-key-material",
        "security.provider-token",
        "security.tls-disabled-in-code",
        "security.tls-verification-disabled",
        "security.unverified-jwt",
        "security.xml-external-entities",
    }
    for rule in load_catalog().rules:
        if rule.surface == "page1":
            assert rule.page and len(rule.page.change) >= 1
            # A title starts with a verb, and an owner reads one sentence.
            assert rule.page.title.split()[0] in {
                "Check",
                "Fix",
                "Give",
                "Let",
                "Limit",
                "Load",
                "Replace",
                "Revoke",
                "Stop",
                "Switch",
                "Take",
                "Update",
            }
            assert rule.page.owner.count(".") == 1 and "\u2014" not in repr(rule.page)
    assert {surface(f"{name}x", load_catalog()) for name in APPENDIX} == {"appendix"}


@pytest.mark.parametrize("change", ["surface: page1", "surface: appendix\n    page: {}"])
def test_a_rule_of_the_first_page_without_texts_is_refused(change: str) -> None:
    text = (
        f"rules:\n  - id: a.b\n    title: x\n    {change}\n    category: security\n"
        "    severity: low\n    confidence: low\n    message: x\n    help: x\n    signal: x\n"
    )
    with pytest.raises(ValueError, match="page"):
        parse_catalog([text.encode()])


def test_safety_comes_first_and_style_never(tmp_path: Path) -> None:
    given = {ACTION: WORKFLOW, "src/a.py": TLS}
    given |= {f"src/b{n}.py": BRANCHES.format(n=n) for n in range(20)}
    given |= {f"web/c{n}.js": f"el.innerHTML = '<b>' + name{n};\n" for n in range(5)}
    found = document(tmp_path, given)
    assert rules(found) == [
        ("security.tls-disabled-in-code", "fix"),
        ("ci.unpinned-action", "fix"),
    ]
    assert found["first_page_facts"]["all_clear"] is False
    for entry in found["first_page"]:
        assert set(FIELDS) <= entry.keys() and entry["targets"][0]["path"] in given
        assert entry["review"] == {"state": "unreviewed"} and entry["id"].startswith("A-")
    # Nothing is lost for machines: the findings and SARIF have all of them.
    names = [finding["rule_id"] for finding in found["findings"]]
    assert names.count("security.html-injection") == 5
    results = build_sarif(found)["runs"][0]["results"]
    assert sorted(result["ruleId"] for result in results) == sorted(names)
    page = render_report(found)
    assert page.index("Check certificates again") < page.index("All tasks</h2>")
    assert "Pattern match: verify the data source" in page
    assert ALL_CLEAR not in page


def test_what_is_held_back_is_one_question_and_no_all_clear(tmp_path: Path) -> None:
    code = "app.post('/pay', (req, res) => {\n  res.json(eval(req.body.amount));\n});\n"
    found = document(tmp_path, {"app.js": code})
    assert rules(found) == [("held-back", "decide")]
    (entry,) = found["first_page"]
    assert entry["why"]["consequence"] == (
        "1 place puts text into a command, a query, a page or a file name. Ask your developer "
        "whether visitors can control it."
    )
    assert entry["targets"][0] | {"finding_ids": 0} == {
        "path": "app.js",
        "line_start": 2,
        "line_end": 2,
        "symbol": None,
        "finding_ids": 0,
    }
    assert ALL_CLEAR not in render_report(found)


def test_there_are_at_most_five_and_the_question_keeps_its_place(tmp_path: Path) -> None:
    given = {
        "a.py": TLS + "import os\nos.system('ls ' + x)\n",
        "b.py": "import jwt\njwt.decode(t, options={'verify_signature': False})\n",
        ACTION: "on: push\npermissions: write-all\n" + WORKFLOW.partition("\n")[2],
        "app.yml": f"token: {TOKEN}\nverify_ssl: false\nauth_enabled: false\n",
    }
    found = document(tmp_path, given)
    assert len(found["first_page"]) == MAX_ENTRIES
    assert found["first_page"][-1]["kind"] == "decide"
    facts = found["first_page_facts"]
    assert facts["safety"] == MAX_ENTRIES - 1 + facts["not_shown"] and facts["not_shown"] > 0


def test_a_token_in_a_test_or_for_a_web_page_is_a_question(tmp_path: Path) -> None:
    key = "AIza" + "Sy0123abcDEF" * 2 + "x9y8z7w6v5u"
    given = {
        "tests/test_a.py": f"x = '{TOKEN}'\n",
        "web/fire.js": f"const c = {{apiKey: '{key}'}};\n",
    }
    found = document(tmp_path, given)
    # The one of the page comes first, and nobody takes the one of the test for it.
    assert rules(found) == [("security.provider-token", "verify")] * 2
    web, test = found["first_page"]
    assert web["place"] is None and web["targets"][0]["path"] == "web/fire.js"
    assert found["headline"]["text"].startswith("An access key is in the code, and a person")
    assert test["place"] == "test code" and test["who"] == "person" and test["places"] == 1
    assert test["title"] == "Check the access key in test code"
    assert "It is in test code" in test["why"]["reasons"]
    assert TOKEN not in repr(found) and key not in repr(found)
    assert all(f["severity"] != "critical" for f in found["findings"])
    found = document(tmp_path / "b", {"src/a.py": f"x = '{TOKEN}'\n"})
    assert rules(found) == [("security.provider-token", "fix")]


KEY = "-----BEGIN " + "PRIVATE KEY-----\n" + "MIIEvwIBADANBgkqhkiG9w0BAQEFAASC\n" * 4
KEY += "-----END " + "PRIVATE KEY-----\n"


def test_a_private_key_of_a_test_is_no_password_and_no_alarm(tmp_path: Path) -> None:
    keys = {f"tests/fixtures/mtls/{name}.key": KEY for name in ("client", "server")}
    found = document(tmp_path / "a", {**keys, "src/a.py": "x = 1\n"})
    text = "2 private keys are in test code. Check that nothing real uses them."
    assert found["headline"] == {"state": "ask", "text": text}
    (entry,) = found["first_page"]
    assert (entry["kind"], entry["place"], entry["owner"]) == ("verify", "test code", text)
    assert entry["title"] == "Check the private keys in test code"
    facts = found["first_page_facts"]
    assert (facts["safety"], facts["secrets_outside_production"]) == (0, 1)
    assert not facts["all_clear"]
    page = render_report(found)
    assert "looks like a password" not in page and "has no date" in page
    # No finding is lost, and both files are named.
    assert [t["path"] for t in entry["targets"]] == sorted(keys)
    assert {f["path"] for f in found["findings"]} >= set(keys)
    # A problem in code that runs comes first, and says what the page is about.
    found = document(tmp_path / "b", {**keys, "src/a.py": TLS})
    assert [entry["place"] for entry in found["first_page"]] == [None, "test code"]
    assert found["headline"]["state"] == "act" and "test code" not in found["headline"]["text"]
    # One finding for a folder says how many places it stands for.
    copied = {f"vendor/{name}.py": f'key = "{TOKEN}{name}"\n' for name in "ab"}
    (entry,) = document(tmp_path / "d", {**copied, "src/a.py": "x = 1\n"})["first_page"]
    assert entry["owner"].startswith("2 access keys are in copied code."), entry
    # In code that runs, a private key stays a problem and no question.
    found = document(tmp_path / "c", {"deploy/server.key": KEY, "src/a.py": "x = 1\n"})
    assert rules(found) == [("security.private-key-material", "fix")]
    assert found["headline"]["state"] == "act"


def test_other_code_is_counted_and_is_no_entry(tmp_path: Path) -> None:
    found = document(tmp_path, {"tests/a.py": TLS, "demo/b.py": TLS, "src/c.py": "x = 1\n"})
    assert rules(found) == []
    assert found["first_page_facts"]["outside_production"] == 2
    assert "in the list below: 2." in render_report(found)


@pytest.mark.parametrize(
    "path", ["demo/b.py", "tests/b.py", "vendor/b.py", "build/b.py", "examples/b.py"]
)
def test_a_severe_finding_elsewhere_stops_the_all_clear(tmp_path: Path, path: str) -> None:
    code = "import os\nos.system('ls ' + x)\n"
    found = document(tmp_path / "a", {path: code, "src/c.py": "x = 1\n"})
    assert not found["first_page_facts"]["all_clear"]
    assert "Nothing urgent in the code that runs, but 1 place needs" in render_report(found)
    # Without any production code there is nothing to be calm about.
    assert not document(tmp_path / "b", {path: "x = 1\n"})["first_page_facts"]["all_clear"] or (
        path.startswith("demo")
    )


def test_a_token_in_copied_code_is_a_question(tmp_path: Path) -> None:
    found = document(tmp_path, {"vendor/a.js": f"x = '{TOKEN}';\n", "src/c.py": "x = 1\n"})
    assert rules(found) == [("security.provider-token", "verify")]
    assert TOKEN not in repr(found)


def test_results_of_other_tools_are_only_counted(tmp_path: Path) -> None:
    location = {"artifactLocation": {"uri": "a.py"}, "region": {"startLine": 1}}
    result = {"ruleId": "py/x", "level": "error", "message": {"text": "Bad."}}
    result["locations"] = [{"physicalLocation": location}]
    run = {"tool": {"driver": {"name": "CodeQL"}}, "results": [result]}
    path = tmp_path.parent / f"{tmp_path.name}.sarif"
    path.write_text(json.dumps({"version": "2.1.0", "runs": [run]}))
    found = document(tmp_path, {"a.py": "x = 1\n"}, sarif=[path])
    assert found["first_page"] == []
    assert found["first_page_facts"]["other_tools"] == (found["findings"][0]["status"] == "open")
    is_severe = found["findings"][0]["severity"] == "high"
    assert found["first_page_facts"]["all_clear"] is not is_severe
    # The file names no commit, so its result is out of date: nobody can say that all is well.
    assert found["findings"][0]["status"] == "stale" and is_severe
    assert found["first_page_facts"]["severe_other_tools"] == 0
    assert found["headline"]["state"] != "clear"
    assert "Nothing on this page needs you now" not in render_report(found)


def test_a_clean_repository_says_so_and_an_unread_one_does_not(tmp_path: Path) -> None:
    found = document(tmp_path / "a", {"a.py": "x = 1\n"})
    assert found["first_page"] == [] and found["first_page_facts"]["all_clear"]
    assert ALL_CLEAR in render_report(found)
    found = document(tmp_path / "b", {"a.py": "x = 1\n", "b.go": "package main\n" * 50})
    assert not found["first_page_facts"]["all_clear"]
    assert ALL_CLEAR not in render_report(found)
    found = document(tmp_path / "c", {"a.py": "x = 1\n", "b.py": "def f(:\n"})
    assert ALL_CLEAR not in render_report(found)


def test_the_page_starts_with_one_sentence_of_a_fixed_set() -> None:
    names = (
        "safety",
        "not_confirmed",
        "secrets_outside_production",
        "severe_outside_production",
        "severe_other_tools",
        "accepted",
    )
    calm = dict.fromkeys(names, 0) | {"all_clear": False}

    def said(
        percent: float | None = 100.0, kind: str = "fix", rule: str = "x", **facts: object
    ) -> tuple[str, str]:
        entries = [
            {"kind": kind, "rule_id": rule, "owner": "The owner sentence.", "place": "test code"}
        ]
        is_enough = percent is not None and percent >= 50
        found = headline(entries, calm | facts, percent, is_enough=is_enough)
        return found["state"], found["text"]

    # A real problem comes first, also when most of the code was not read (AR-10).
    assert said(2.0, safety=1, not_confirmed=3) == ("act", "The owner sentence.")
    assert said(kind="verify", safety=1)[1].startswith("A value in the code looks like a password,")
    key = said(kind="verify", rule="security.private-key-material", safety=1)[1]
    assert key == "A private key is in the code, and a person has to check whether it is real."
    # A credential in a test never hides what matters more.
    assert "No problem is confirmed" in said(not_confirmed=1, secrets_outside_production=1)[1]
    assert "Too little" in said(2.4, secrets_outside_production=1)[1]
    assert said(secrets_outside_production=1) == ("ask", "The owner sentence.")
    assert said(2.0, not_confirmed=1) == (
        "ask",
        "No problem is confirmed, but 1 place needs an answer from your developer.",
    )
    assert "2,000 places need" in said(not_confirmed=2000)[1]
    assert said(2.4) == (
        "cannot_say",
        "Too little could be read for a verdict: 2% of your code. No Code Health score is shown.",
    )
    assert "less than 1% of your code" in said(0.3, severe_outside_production=1)[1]
    assert "2 places need a look in tests or copies" in said(severe_outside_production=2)[1]
    assert said(all_clear=True)[1] == "No high-priority safety issues found in the code we read."
    assert "in the 98% of code we read." in said(98.2, all_clear=True)[1]
    both = said(all_clear=True, accepted=2)
    assert both == (
        "clear",
        "No high-priority safety issue is open in the code we read. "
        "A person accepted 2 severe risks.",
    )
    state, text = said(severe_other_tools=1)
    assert state == "ask" and "1 severe result of other tools must be looked at" in text
    # Files that are too large to count are not in the share.
    unknown = headline([], calm, 100.0, is_enough=False)["text"]
    assert unknown.startswith("Too little could be read for a verdict. No")
    assert said() == said(None) and said()[0] == "cannot_say"


def test_the_page_has_little_before_the_first_action_and_none_of_our_names(tmp_path: Path) -> None:
    found = document(tmp_path, {"src/a.py": TLS})
    page = render_report(found).partition("<body>")[2]
    first = page[: page.index("</section>")]
    before = re.sub(
        "<[^>]+>", " ", re.sub("<svg.*?</svg>", "", first[: first.index("Ask your developer:")])
    )
    assert len(before.split()) < 200
    assert found["headline"]["text"] in first and "We could not see" in first
    assert not re.search(r"security\.|Level \d|A-[0-9a-f]{12}|[A-Z]+_[A-Z]+", first)
    assert first.index("At a glance") < page.index("Code Health, 1 to 10")


def repeat(root: Path, name: str, text: str, commits: int) -> None:
    git = ["git", "-C", str(root), "-c", "user.name=Ada", "-c", "user.email=ada@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    for number in range(commits):
        write(root, {name: f"{text}# {number}\n"})
        subprocess.run([*git, "add", name], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "x"], check=True)


@pytest.mark.parametrize(("paths", "commits", "count"), [(40, 6, 1), (40, 2, 0), (20, 6, 0)])
def test_where_to_start(tmp_path: Path, paths: int, commits: int, count: int) -> None:
    code = "def big(a):\n" + "    if a: pass\n" * paths
    repeat(tmp_path, "src/a.py", code, commits)
    found = document(tmp_path, {})
    assert rules(found) == [("where-to-start", "decide")] * count
    if count:
        (entry,) = found["first_page"]
        assert entry["targets"][0]["symbol"] == "src/a.py::big"
        page = render_report(found)
        # It is no safety problem, so the good news stays.
        assert ALL_CLEAR in page and "Where to start in the code" in page


def test_the_id_changes_with_the_places_and_not_with_the_lines(tmp_path: Path) -> None:
    def identifier(name: str, text: str) -> str:
        return str(document(tmp_path / name, {"a.py": text})["first_page"][0]["id"])

    first = identifier("a", TLS)
    assert identifier("b", "# new\n\n" + TLS) == first
    # Nobody confirms a place that they have not seen.
    assert identifier("c", TLS + TLS.replace("get(", "post(")) != first


def test_a_task_says_its_worst_finding_and_samples_rank_last(tmp_path: Path) -> None:
    code = "".join(
        f"def f{n}(a):\n" + "    if a: pass\n" * paths + "\n\n" for n, paths in ((1, 14), (2, 40))
    )
    found = document(tmp_path, {"src/a.py": code, "demo/b.py": TLS})
    first, last = found["next"][0], found["next"][-1]
    assert "f2" in first["message"] and first["place"] == ""
    assert last["path"] == "demo/b.py" and last["place"] == "sample code"


def test_a_package_named_like_a_sample_is_production(tmp_path: Path) -> None:
    code = 'class A { void f(java.sql.Statement s, String n) throws Exception { s.executeQuery("SELECT * FROM u WHERE n=" + n); } }\n'  # noqa: E501
    found = document(tmp_path, {"src/main/java/com/example/demo/A.java": code})
    assert found["first_page_facts"]["not_confirmed"] == 1
    assert found["first_page_facts"]["outside_production"] == 0


def test_an_unread_file_outside_production_stops_the_all_clear(tmp_path: Path) -> None:
    files = {"src/a.py": "x = 1\n", "vendor/pay.js": "f();\n" * 300_000}
    found = document(tmp_path, files)
    assert not found["first_page_facts"]["all_clear"]
    assert any("could not be read completely: 1" in limit for limit in found["limits"])
