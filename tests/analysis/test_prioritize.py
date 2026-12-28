from __future__ import annotations

from pathlib import Path

import pytest
from tests.analysis.repository import history, indexed

from codestrata.analysis.prioritize import _BY_RULE, Effort, prioritize
from codestrata.contracts import Category, Confidence, Finding, FindingStatus, Severity
from codestrata.rules.model import load_catalog

BRANCHES = "def f(a):\n" + "    if a: pass\n" * 9


def finding(rule: str, path: str, severity: Severity, line: int = 1, **values: object) -> Finding:
    category = Category.HEALTH if rule.startswith(("health/", "dead-")) else Category.SECURITY
    given = {
        "id": f"{rule} {path} {line}",
        "rule_id": rule,
        "category": category,
        "severity": severity,
        "confidence": Confidence.HIGH,
        "path": path,
        "line_start": line,
        "message": f"{rule} in line {line}",
    }
    return Finding.model_validate(given | values)


def test_gain_hotspot_and_effort_make_the_order(tmp_path: Path) -> None:
    with indexed(tmp_path, {"hot.py": BRANCHES, "cold.py": BRANCHES}) as index:
        index.replace_history(
            {"hot.py": history(100), "cold.py": history(0)}, {}, [], head="abc complete 1 True"
        )
        tasks = prioritize(
            index,
            [
                finding("a.a", "cold.py", Severity.MEDIUM),
                finding("a.a", "hot.py", Severity.MEDIUM),
                finding("a.a", "x.yml", Severity.CRITICAL),
                finding("health/brain-class", "hot.py", Severity.MEDIUM),
                finding("a.b", "hot.py", Severity.MEDIUM, confidence=Confidence.LOW),
            ],
        )
    assert [(t.rule_id, t.path, t.hotspot, t.score) for t in tasks] == [
        ("a.a", "x.yml", None, 10.0),
        ("a.a", "hot.py", 2.0, 8.0),
        ("a.a", "cold.py", 1.0, 4.0),
        ("a.b", "hot.py", 2.0, 4.0),
        ("health/brain-class", "hot.py", 2.0, 2.0),
    ]
    assert tasks[-1].effort is Effort.LARGE


def test_what_is_fixed_together_is_one_task(tmp_path: Path) -> None:
    with indexed(tmp_path, {}) as index:
        tasks = prioritize(
            index,
            [
                finding("health/bumpy-road", "a.py", Severity.LOW, 1),
                finding("health/brain-method", "a.py", Severity.MEDIUM, 9),
                finding("dead-code/unused", "a.py", Severity.LOW, 3),
                finding("a.a", "a.py", Severity.LOW, 8),
                finding("a.a", "a.py", Severity.LOW, 7),
            ],
        )
    found = {task.rule_id: (task.line, len(task.findings), task.effort) for task in tasks}
    assert found == {
        "health/brain-method": (9, 2, Effort.MEDIUM),
        "dead-code/unused": (3, 1, Effort.SMALL),
        "a.a": (7, 2, Effort.SMALL),
    }
    # The worst finding names the task, and more of them count more.
    assert next(t.score for t in tasks if t.rule_id == "a.a") == 2.5


def test_the_efforts_name_real_rules() -> None:
    catalog = {name for name in _BY_RULE if "/" not in name}
    assert catalog
    assert all(load_catalog().rule(name) for name in catalog)


@pytest.mark.parametrize("status", list(FindingStatus))
def test_only_open_findings_are_work(tmp_path: Path, status: FindingStatus) -> None:
    with indexed(tmp_path, {}) as index:
        tasks = prioritize(index, [finding("a.a", "a.py", Severity.HIGH, status=status)])
    is_open = status not in {FindingStatus.EXCEPTED, FindingStatus.STALE}
    assert len(tasks) == is_open
