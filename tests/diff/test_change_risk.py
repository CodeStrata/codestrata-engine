from __future__ import annotations

from pathlib import Path

import pytest
from tests.diff.repository import NOW, Repo, outcomes, rules

from codestrata.config import Config
from codestrata.contracts import OriginTool, Severity, finding_id
from codestrata.db import open_index
from codestrata.diff.change_risk import (
    HealthChange,
    Level,
    assess_risk,
    change_finding,
    health_findings,
)
from codestrata.diff.changes import read_diff, read_staged
from codestrata.diff.check import check_change
from codestrata.ingest import ingest_repository
from codestrata.rules.engine import evaluate_rules

SHOP = {
    "shop/__init__.py": "",
    "shop/price.py": "def price(x):\n    return x * 2\n\n\ndef tax(x):\n    return x\n",
    "shop/cart.py": "from shop.price import price\n\n\ndef total(x):\n    return price(x) + 1\n",
    "shop/page.py": "from shop.cart import total\n\n\ndef page(xs):\n    return str(total(xs))\n",
    "shop/other.py": "import shop.price\n\n\ndef other():\n    return shop.price.tax(1)\n",
    "tests/test_cart.py": "from shop.cart import total\n\n\ndef test_it():\n    assert total(1)\n",
}
SAFE = "import subprocess\n\n\ndef run(name):\n    subprocess.run(['ls', name])\n"
UNSAFE = "import subprocess\n\n\ndef run(name):\n    subprocess.run('ls ' + name, shell=True)\n"


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo", SHOP)


def nested(name: str, size: int) -> str:
    """A long function with many paths and deep nesting."""

    lines = [f"def {name}(x):", "    total = 0"]
    for n in range(size):
        lines += [f"    if x > {n}:", f"        if x % {n + 2}:", f"            if x < {n * 9}:"]
        lines += [f"                total += {n}"]
    return "\n".join([*lines, "    return total", ""])


def test_a_small_clean_change(repo: Repo) -> None:
    repo.stage({"shop/other.py": SHOP["shop/other.py"].replace("tax(1)", "tax(2)")})
    document = repo.check()
    assert document["findings"] == document["limits"] == document["health"] == []
    assert document["risk"] == {"score": 0, "factors": [], "level": "low"}
    assert outcomes(document)["rules"] == outcomes(document)["health-drop"] == "clean"
    assert document["change"] == {
        "name": "staged changes",
        "base": repo.git("rev-parse", "HEAD"),
        "target": None,
        "files": 1,
        "added": 1,
        "removed": 1,
    }


# --- Rules


def test_only_what_the_change_brings_in_counts(repo: Repo) -> None:
    repo.commit({"old.py": UNSAFE})
    repo.stage({"old.py": "# moved down\n" + UNSAFE, "new.py": UNSAFE})
    document = repo.check()
    assert [(f["rule_id"], f["path"], f["line_start"]) for f in document["findings"]] == [
        ("security.command-injection", "new.py", 5)
    ]
    assert document["risk"]["score"] == 30
    repo.stage({"old.py": SAFE, "new.py": SAFE})
    document = repo.check()
    assert (document["findings"], document["fixed"]) == ([], 1)


def test_an_old_line_in_a_renamed_function_or_file_is_not_new(repo: Repo) -> None:
    text = UNSAFE + "".join(f"x{n} = {n}\n" for n in range(20))
    repo.commit({"old.py": text, "moved.py": text})
    (repo.root / "moved.py").rename(repo.root / "there.py")
    repo.stage({"old.py": text.replace("def run(", "def start(")})
    assert repo.check()["findings"] == []


def test_the_id_of_a_finding_is_that_of_an_assessment(repo: Repo) -> None:
    repo.stage({"new.py": UNSAFE})
    (finding,) = repo.check()["findings"]
    with open_index(repo.root, fresh=True) as index:
        ingest_repository(repo.root, index, Config().ingest)
        evaluate_rules(repo.root, index, Config())
        assert finding["id"] in {item.id for item in index.findings()}


def test_a_change_cannot_excuse_itself(repo: Repo) -> None:
    repo.stage({"new.py": UNSAFE})
    (finding,) = repo.check()["findings"]
    approval = (
        "exceptions:\n- id: ex-1\n"
        f"  finding_id: {finding['id']}\n  rule_id: {finding['rule_id']}\n  path: new.py\n"
        "  status: approved\n  reason: accepted_risk\n  rationale: Known.\n  approver: Ada\n"
        "  approved_at: 2027-01-01\n  expires_at: 2027-06-01\n"
    )
    repo.stage(
        {".codestrata/exceptions.yaml": approval, "codestrata.toml": "[ingest]\nexclude=['*.py']\n"}
    )
    document = repo.check()
    assert document["findings"][0]["status"] == "open"
    assert document["risk"]["score"] == 30
    assert "edits .codestrata/exceptions.yaml and codestrata.toml" in " ".join(document["limits"])
    # After a person has merged the approval, it counts.
    repo.git("reset", "-q", "new.py")
    repo.git("rm", "-q", "--cached", "codestrata.toml")
    (repo.root / "codestrata.toml").unlink()
    repo.git("commit", "-q", "-m", "Approve")
    repo.git("add", "new.py")
    document = repo.check()
    assert document["findings"][0]["status"] == "excepted"
    assert document["risk"]["score"] == 0


def test_a_credential_is_never_shown(repo: Repo) -> None:
    key = "AKIA" + "Q3ZT7MBR5XKW9D2B"
    repo.stage({"app.py": f'# key {key}\nclient = make(aws_access_key_id="{key}")\n'})
    document = repo.check()
    assert "security.provider-token" in rules(document)
    assert key not in str(document)


# --- Health


def test_health_that_goes_down(repo: Repo) -> None:
    repo.stage({"shop/price.py": SHOP["shop/price.py"] + nested("tariff", 20)})
    document = repo.check()
    (change,) = document["health"]
    assert (change["path"], change["before"]) == ("shop/price.py", 10.0)
    assert change["after"] < 9.0
    assert change["reasons"][0] == "brain-method"
    finding = next(f for f in document["findings"] if f["rule_id"] == "change/health-drop")
    assert "from 10.0 to" in finding["message"]
    assert outcomes(document)["health-drop"] == "found"


@pytest.mark.parametrize(
    ("before", "after", "severity"),
    [
        (10.0, 8.8, "low"),
        (9.9, 8.0, "low"),
        (10.0, 8.0, "medium"),
        (9.0, 7.9, "medium"),
        (4.0, 2.8, "medium"),
        (7.5, 6.9, "low"),  # As before, less than one point.
        (6.2, 5.6, "medium"),
        (None, 7.5, "medium"),
        (None, 8.5, None),
        (9.0, 8.6, None),
    ],
)
def test_how_much_a_drop_counts(before: float | None, after: float, severity: str | None) -> None:
    change = HealthChange("a.py", before, after, ("brain-method",))
    assert [f.severity for f in health_findings([change])] == ([severity] if severity else [])


def test_health_that_goes_up_or_was_always_low(repo: Repo) -> None:
    repo.commit({"shop/price.py": SHOP["shop/price.py"] + nested("tariff", 20)})
    repo.stage({"shop/price.py": SHOP["shop/price.py"] + "X = 1\n" + nested("tariff", 20)})
    document = repo.check()
    assert document["health"] == document["findings"] == []
    repo.stage({"shop/price.py": SHOP["shop/price.py"]})
    document = repo.check()
    assert document["health"][0]["after"] == 10.0
    assert rules(document) == []


# --- What depends on it


def test_what_depends_on_the_change(repo: Repo) -> None:
    repo.stage({"shop/price.py": SHOP["shop/price.py"].replace("x * 2", "x * 3")})
    reach = repo.check()["reach"]
    # Nothing uses `price` in other.py, although it imports the file.
    assert reach["direct"] == ["shop/cart.py"]
    assert reach["files"] == 2
    assert reach["tests"] == ["tests/test_cart.py"]
    # Code outside functions runs for everybody who imports the file, but a comment does not.
    text = SHOP["shop/price.py"]
    repo.stage({"shop/price.py": text + "RATE = 2\n"})
    assert repo.check()["reach"]["direct"] == ["shop/cart.py", "shop/other.py"]
    repo.stage({"shop/price.py": "# A comment\nimport os\n" + text})
    assert repo.check()["reach"]["symbols"] == 0


def test_a_new_constructor_reaches_those_who_make_the_object(repo: Repo) -> None:
    box = "class Box:\n    def __init__(self):\n        self.a = 1\n"
    repo.commit({"box.py": box, "use.py": "from box import Box\n\n\ndef f():\n    return Box()\n"})
    repo.stage({"box.py": box.replace("= 1", "= 2")})
    assert repo.check()["reach"]["direct"] == ["use.py"]


def test_a_removed_function_that_is_still_used(repo: Repo) -> None:
    repo.stage({"shop/price.py": "def cost(x):\n    return x\n"})
    found = [f for f in repo.check()["findings"] if f["rule_id"] == "change/broken-use"]
    assert [(f["path"], f["line_start"]) for f in found] == [
        ("shop/cart.py", 1),
        ("shop/other.py", 5),
    ]
    assert found[0]["severity"] == "high"
    assert "removes it from shop/price.py" in found[0]["message"]


@pytest.mark.parametrize(
    "text",
    [
        # Still there under its name, but no longer as a function.
        "from shop.rates import price, tax\n",
        "price = tax = lambda x: x\n",
    ],
)
def test_a_name_that_is_still_there_is_not_broken(repo: Repo, text: str) -> None:
    repo.stage({"shop/price.py": text, "shop/rates.py": SHOP["shop/price.py"]})
    assert "change/broken-use" not in rules(repo.check())


def test_an_equal_name_from_somewhere_else_is_not_broken(repo: Repo) -> None:
    repo.commit(
        {
            "lib.py": "def price():\n    pass\n",
            "shop/cart.py": "import shop.price\nfrom lib import price\n\n\ndef f(o):\n"
            "    price()\n    o.price()\n    return shop.price.tax(1)\n",
        }
    )
    repo.stage({"shop/price.py": "def tax(x):\n    return x\n"})
    assert "change/broken-use" not in rules(repo.check())


def test_links_that_are_not_those_of_the_change(repo: Repo) -> None:
    repo.stage({"shop/price.py": "def cost(x):\n    return x\n"})
    (repo.root / "shop/price.py").write_text(SHOP["shop/price.py"])
    document = repo.check()
    assert outcomes(document)["broken-use"] == "not_checked"
    assert "estimate" in document["limits"][0]
    assert "change/broken-use" not in rules(document)


# --- History


def test_a_file_that_usually_changes_too(repo: Repo) -> None:
    for n in range(4):
        repo.commit({"api.py": f"v = {n}\n", "docs/api.md": f"{n}\n", "x.min.js": f"{n}"})
    repo.stage({"api.py": "v = 9\n"})
    document = repo.check()
    assert [(p["path"], p["partner"]) for p in document["partners"]] == [("api.py", "docs/api.md")]
    assert "together with docs/api.md (" in document["findings"][0]["message"]
    repo.stage({"docs/api.md": "9\n"})
    assert repo.check()["partners"] == []
    # A partner that this change deletes, or that is gone, is not missing.
    repo.stage({"docs/api.md": None})
    assert repo.check()["partners"] == []


def test_the_history_survives_an_edit_and_is_read_only_once(repo: Repo) -> None:
    for n in range(4):
        repo.commit({"hot.py": nested("f", 5 + n), "docs/hot.md": f"{n}\n"})
    head = repo.git("rev-parse", "HEAD")
    with open_index(repo.root, fresh=True) as index:
        for n in range(3):
            repo.stage({"hot.py": nested("g", 9 + n)})
            document = check_change(repo.root, index, read_staged(repo.root), now=NOW)
            assert document["hotspots"] == [{"path": "hot.py", "place": 1}]
            assert document["partners"][0]["partner"] == "docs/hot.md"
            assert document["history"] == head
            repo.git("commit", "-q", "-m", "More")
    assert "hotspots" in [factor["name"] for factor in document["risk"]["factors"]]


def test_without_a_history(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "new")
    repo.stage({"a.py": "a = 1\n"})
    document = repo.check()
    assert outcomes(document)["missing-partner"] == "not_checked"
    assert document["history"] is None


# --- Limits


def test_a_diff_file_says_what_it_cannot_tell(repo: Repo) -> None:
    repo.stage({"new.py": UNSAFE})
    diff = repo.git("diff", "--cached").encode() + b"\n"
    document = repo.check(read_diff(diff, "standard input"))
    assert document["change"]["added"] == 5
    assert document["reach"] is None
    not_checked = {name for name, outcome in outcomes(document).items() if outcome == "not_checked"}
    assert {"rules", "health-drop", "broken-use", "phantom-import"} <= not_checked
    assert not {"missing-partner", "untested-code", "large-change"} & not_checked
    assert "does not have the whole files" in document["limits"][0]


def test_files_that_cannot_be_read_or_parsed_are_named(repo: Repo) -> None:
    repo.commit({"codestrata.toml": "[ingest]\nexclude = ['gone/*']\nmax_file_bytes = 50\n"})
    repo.stage({"broken.py": "def f(:\n", "large.py": "x = 1\n" * 50, "a\tb.py": "x = 1\n"})
    document = repo.check()
    limits = " ".join(document["limits"])
    assert "not read: large.py" in limits
    assert "completely: broken.py" in limits
    # Nothing was found, but that proves little.
    assert outcomes(document)["rules"] == outcomes(document)["swallowed-error"] == "partial"
    assert outcomes(document)["commented-code"] == "partial"
    assert "does not accept: 1" in limits
    assert "excludes files: gone/*" in limits


def test_an_excluded_file_is_not_clean(repo: Repo) -> None:
    repo.commit({"codestrata.toml": "[ingest]\nexclude = ['shop/*']\n"})
    repo.stage({"shop/new.py": UNSAFE})
    document = repo.check()
    assert "were not read: shop/new.py" in " ".join(document["limits"])
    assert outcomes(document)["rules"] == "partial"


def test_the_result_is_the_same_twice(repo: Repo) -> None:
    repo.stage({"new.py": UNSAFE, "shop/price.py": "def cost():\n    pass\n"})
    assert repo.check() == repo.check()


# --- The score


def test_the_score_has_limits_and_reasons() -> None:
    findings = [
        change_finding("x", severity, f"{n}.py", "Text.") for severity in Severity for n in range(9)
    ]
    risk = assess_risk([], findings, None, [(1, "a.py"), (2, "b.py"), (9, "c.py")])
    assert [(f.name, f.points) for f in risk.factors] == [("findings", 70), ("hotspots", 15)]
    assert (risk.score, risk.level) == (85, Level.HIGH)
    assert "9 critical, 9 high" in risk.factors[0].text
    low = assess_risk([], findings[27:28], None, [])
    assert (low.score, low.level) == (3, Level.LOW)
    # Many notes together are no failure.
    assert assess_risk([], findings[27:36], None, []).score == 15
    assert findings[0].id == finding_id("change/x", OriginTool.CODESTRATA, "0.py", None)
