from __future__ import annotations

import json
import time
from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path

import pytest
from tests.analysis.repository import indexed

from codestrata.analysis.installed import installed_license
from codestrata.analysis.licenses import (
    Verdict,
    from_name,
    list_version,
    parse_license,
    unlisted,
)
from codestrata.analysis.supply_chain import Licenses, read_supply_chain


@pytest.mark.parametrize(
    ("text", "expected", "verdict"),
    [
        ("mit", "MIT", Verdict.ALLOWED),
        ("MIT or GPL-2.0-only", "MIT OR GPL-2.0-only", Verdict.ALLOWED),
        ("MIT AND GPL-2.0-only", "MIT AND GPL-2.0-only", Verdict.DENIED),
        # AND binds more than OR.
        ("MIT OR ISC AND GPL-2.0-only", "MIT OR ISC AND GPL-2.0-only", Verdict.ALLOWED),
        ("(MIT OR ISC) AND GPL-2.0-only", "(MIT OR ISC) AND GPL-2.0-only", Verdict.DENIED),
        (
            "gpl-2.0-only with classpath-exception-2.0",
            "GPL-2.0-only WITH Classpath-exception-2.0",
            Verdict.DENIED,
        ),
        ("Apache-2.0+", "Apache-2.0+", Verdict.ALLOWED),
        # The old name of a license is no way around the policy.
        ("GPL-2.0", "GPL-2.0", Verdict.DENIED),
        ("GPL-2.0-or-later", "GPL-2.0-or-later", Verdict.ALLOWED),
        # What nobody knows is not allowed, unless there is another choice.
        ("Made-Up-1.0", "Made-Up-1.0", Verdict.UNKNOWN),
        ("LicenseRef-Ours", "LicenseRef-Ours", Verdict.UNKNOWN),
        ("Made-Up-1.0 AND MIT", "Made-Up-1.0 AND MIT", Verdict.UNKNOWN),
        ("Made-Up-1.0 AND GPL-2.0-only", "Made-Up-1.0 AND GPL-2.0-only", Verdict.DENIED),
        ("Made-Up-1.0 OR MIT", "Made-Up-1.0 OR MIT", Verdict.ALLOWED),
        ("Made-Up-1.0 OR GPL-2.0-only", "Made-Up-1.0 OR GPL-2.0-only", Verdict.UNKNOWN),
        ("MIT WITH Made-Up-exception", "MIT WITH Made-Up-exception", Verdict.UNKNOWN),
    ],
)
def test_expressions(text: str, expected: str, verdict: Verdict) -> None:
    found = parse_license(text)
    assert (found.text, found.is_valid) == (expected, True)
    assert found.verdict(["gpl-2.0-ONLY"]) is verdict


def test_a_policy_with_the_old_name_means_the_new_one_too() -> None:
    assert parse_license("GPL-3.0-only").verdict(["GPL-3.0"]) is Verdict.DENIED
    assert parse_license("GPL-3.0-or-later").verdict(["GPL-3.0+"]) is Verdict.DENIED
    assert parse_license("GPL-3.0+").verdict(["GPL-3.0-or-later"]) is Verdict.DENIED
    assert parse_license("LGPL-3.0-only").verdict(["GPL-3.0"]) is Verdict.ALLOWED


@pytest.mark.parametrize(
    ("text", "pattern"),
    [
        ("GPL-2.0-with-classpath-exception", "GPL-2.0-only"),
        ("GPL-3.0-with-GCC-exception", "GPL-3.0"),
        ("eCos-2.0", "GPL-2.0-or-later"),
        ("wxWindows", "LGPL-2.0+"),
        ("StandardML-NJ", "SMLNJ"),
        ("SMLNJ", "StandardML-NJ"),
        ("BSD-2-Clause-NetBSD", "BSD-2-Clause"),
        # "Or later" includes the version itself.
        ("SSPL-1.0+", "SSPL-1.0"),
        ("MPL-2.0+", "mpl-2.0"),
        ("eCos-2.0+", "GPL-2.0-or-later"),
        ("AGPL-3.0+", "AGPL-3.0-or-later"),
    ],
)
def test_an_old_name_is_no_way_around_an_exact_policy(text: str, pattern: str) -> None:
    assert parse_license(text).verdict([pattern]) is Verdict.DENIED
    assert parse_license(text).verdict(["MIT"]) is Verdict.ALLOWED


def test_or_later_is_another_license_only_where_the_list_says_so() -> None:
    assert parse_license("AGPL-3.0+").verdict(["AGPL-3.0-only"]) is Verdict.ALLOWED
    assert parse_license("GPL-2.0-or-later").verdict(["eCos-2.0"]) is Verdict.ALLOWED


@pytest.mark.parametrize("text", ["GPL-2.0-only+", "GPL-2.0-or-later+", "GPL-2.0++", "+"])
def test_a_plus_that_makes_no_sense_is_unknown(text: str) -> None:
    assert parse_license(text).unknown == (text,)
    assert parse_license(text).verdict(["MIT"]) is Verdict.UNKNOWN


def test_a_policy_that_fits_nothing_is_named() -> None:
    patterns = ["GPLv3", "gpl-*", "GPL-3.0-only", "LicenseRef-Ours", "UNLICENSED"]
    assert unlisted(patterns) == ["GPLv3"]


@pytest.mark.parametrize(
    "text",
    [
        *("", "MIT ISC", "MIT OR", "OR MIT", "(MIT", "MIT)", "()", "MIT WITH", "MIT WITH (ISC)"),
        *("(MIT OR ISC) WITH LLVM-exception", "SEE LICENSE IN x", "(" * 900),
        "(" * 40 + "MIT" + ")" * 40,
    ],
)
def test_a_text_that_is_no_expression_is_unknown(text: str) -> None:
    found = parse_license(text)
    assert (found.is_valid, found.unknown, found.text) == (False, (text,), text)
    assert found.verdict(["GPL-*"]) is Verdict.UNKNOWN
    assert text == "" or found.verdict(["*"]) is Verdict.DENIED


def test_the_rest_of_a_long_text_counts() -> None:
    hidden = "MIT" + " " * 1000 + "AND GPL-3.0-only"
    started = time.monotonic()
    either = "MIT OR" + " " * 1000 + "own terms apply"
    for text in (hidden, either, "MIT" + " " * 2_000_000, "MIT AND " * 1000, "." * 1_000_000):
        found = parse_license(text)
        assert found.unknown
        assert found.verdict(["GPL-*"]) is Verdict.UNKNOWN
        # The same when it is read again from the index.
        assert parse_license(found.text) == found
        assert from_name(text) is None
    assert time.monotonic() - started < 2


def test_unknown_and_deprecated_names() -> None:
    found = parse_license("(Foo AND GPL-2.0) OR AGPL-3.0+ OR MIT WITH Nokia-Qt-exception-1.1")
    assert found.unknown == ("Foo",)
    assert found.deprecated == ("GPL-2.0", "AGPL-3.0", "Nokia-Qt-exception-1.1")
    assert parse_license("MIT").deprecated == parse_license("MIT").unknown == ()
    assert list_version() == "3.29.0"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Apache License, Version 2.0", "Apache-2.0"),
        ("The Apache Software License, Version 2.0", "Apache-2.0"),
        ("Eclipse Public License - v 2.0", "EPL-2.0"),
        ("Mozilla Public License 2.0 (MPL 2.0)", "MPL-2.0"),
        ("The MIT License", "MIT"),
        ("MIT License (MIT)", "MIT"),
        ("MIT License (some files GPL-3.0-only)", None),
        ("MIT License (MIT) (GPL)", None),
        ("MIT License \u0438 GPL", None),
        ("MIT License \u53ca\u5176\u4ed6", None),
        ("MIT OR ISC", "MIT OR ISC"),
        # These fit more than one license, or none.
        ("Apache Software License", None),
        ("BSD License", None),
        ("GNU General Public License v3 (GPLv3)", None),
        ("Public Domain", None),
        ("", None),
        ("x" * 5000, None),
    ],
)
def test_names_in_words(text: str, expected: str | None) -> None:
    found = from_name(text)
    assert (found.text if found else None) == expected


def write(root: Path, files: Mapping[str, str]) -> Path:
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    return root


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ("License-Expression: mit OR Apache-2.0\nLicense: ISC", "MIT OR Apache-2.0"),
        ("License: BSD-3-Clause", "BSD-3-Clause"),
        # A statement that is not understood, or that differs, is not replaced by a better one.
        ("License: GPLv2\nClassifier: License :: OSI Approved :: MIT License", None),
        ("License: ISC\nClassifier: License :: OSI Approved :: MIT License", None),
        ("License: MIT\nClassifier: License :: OSI Approved :: MIT License", "MIT"),
        ("License: MIT\nClassifier: License :: OSI Approved :: GNU Something (GPLv3)", None),
        (
            "License: MIT\nClassifier: License :: OSI Approved :: MIT License\n"
            "Classifier: License :: OSI Approved :: GNU Something (GPLv3)",
            None,
        ),
        ("License: Apache-2.0\nClassifier: License :: OSI Approved :: BSD License", None),
        ("License: Apache-2.0\nClassifier: License :: X :: Apache Software License", "Apache-2.0"),
        (
            "License: MIT OR ISC\nClassifier: License :: OSI Approved\n"
            "Classifier: License :: OSI Approved :: MIT License",
            "MIT OR ISC",
        ),
        ("License: MIT\nLicense: GPL-3.0-only", None),
        ("License-Expression: MIT\nLicense-Expression: GPL-3.0-only", None),
        ("License: UNKNOWN\nClassifier: License :: OSI Approved :: MIT License", "MIT"),
        ("License: Copyright by us\n All rights\nClassifier: License :: OSI Approved :: X", None),
        ("Classifier: Topic :: X\nClassifier: License :: OSI Approved :: MIT License", "MIT"),
        # A choice, or both? Nothing says it.
        (
            "Classifier: License :: OSI Approved :: MIT License\n"
            "Classifier: License :: OSI Approved :: ISC License (ISCL)",
            None,
        ),
        ("Name: x\n\nLicense: MIT", None),
    ],
)
def test_python_packages(tmp_path: Path, headers: str, expected: str | None) -> None:
    write(tmp_path, {"A_b.c-1.0.dist-info/METADATA": headers})
    assert installed_license([tmp_path / "no", tmp_path], "pypi", "a-b-c", "1.0") == expected
    assert installed_license([tmp_path], "pypi", "a-b-c", "1.1") is None


def pom(content: str, parent: str = "") -> str:
    return f'<project xmlns="http://maven.apache.org/POM/4.0.0">{parent}{content}</project>'


def test_maven_packages(tmp_path: Path) -> None:
    def licenses(*names: str) -> str:
        items = "".join(f"<license><name>{name}</name></license>" for name in names)
        return f"<licenses>{items}</licenses>"

    def parent(name: str) -> str:
        return (
            f"<parent><groupId>g.h</groupId><artifactId>{name}</artifactId>"
            "<version>1</version></parent>"
        )

    write(
        tmp_path,
        {
            "g/h/a/1/a-1.pom": pom(licenses("Apache License, Version 2.0", "MIT")),
            "g/h/child/1/child-1.pom": pom("", parent("a")),
            "g/h/vague/1/vague-1.pom": pom(licenses("BSD License", "MIT")),
            "g/h/loop/1/loop-1.pom": pom("", parent("loop")),
            "g/h/out/1/out-1.pom": pom("", parent("../a")),
            "g/h/bad/1/bad-1.pom": '<!DOCTYPE x [<!ENTITY a "b">]><project/>',
        },
    )
    found = {
        name: installed_license([tmp_path], "maven", f"g.h:{name}", "1")
        for name in ("a", "child", "vague", "loop", "out", "bad", "missing")
    }
    assert found == {
        "a": "Apache-2.0 OR MIT",
        "child": "Apache-2.0 OR MIT",
        **dict.fromkeys(("vague", "loop", "out", "bad", "missing")),
    }


@pytest.mark.parametrize(
    ("licenses", "expected"),
    [
        ("<license><name>MIT</name></license>", "MIT"),
        ("<license><name>MIT</name><comments> </comments></license>", "MIT"),
        (
            "<license><name>MIT</name>"
            "<comments>A business-friendly OSS license</comments></license>",
            "MIT",
        ),
        # One that nobody can read may be needed in addition to the other one.
        ("<license><name>MIT</name></license><license><name>Our terms</name></license>", None),
        (
            "<license><name>MIT</name></license><license><url>https://x.example</url></license>",
            None,
        ),
        ("<license><name>MIT</name></license><license/>", None),
        # An addendum can take back what the name allows.
        ("<license><name>MIT</name><comments>Not for sale</comments></license>", None),
        (
            "<license><name>MIT</name><comments/><comments>Not for sale</comments></license>",
            None,
        ),
        (
            "<license><name>MIT</name></license>"
            "<license><name>ISC</name><comments>Only the tests</comments></license>",
            None,
        ),
    ],
)
def test_what_a_pom_says_beside_a_known_license(
    tmp_path: Path, licenses: str, expected: str | None
) -> None:
    write(tmp_path, {"g/a/1/a-1.pom": pom(f"<licenses>{licenses}</licenses>")})
    assert installed_license([tmp_path], "maven", "g:a", "1") == expected


_OLD_NAMES = [
    ("GPL-2.0-with-autoconf-exception", "GPL-2.0-only WITH Autoconf-exception-2.0"),
    ("GPL-2.0-with-bison-exception", "GPL-2.0-only WITH Bison-exception-2.2"),
    ("GPL-2.0-with-classpath-exception", "GPL-2.0-only WITH Classpath-exception-2.0"),
    ("GPL-2.0-with-font-exception", "GPL-2.0 WITH Font-exception-2.0"),
    ("GPL-2.0-with-GCC-exception", "GPL-2.0-only WITH GCC-exception-2.0"),
    ("GPL-3.0-with-autoconf-exception", "GPL-3.0-only WITH Autoconf-exception-3.0"),
    ("GPL-3.0-with-GCC-exception", "GPL-3.0-only WITH GCC-exception-3.1"),
    ("eCos-2.0", "GPL-2.0-or-later WITH eCos-exception-2.0"),
    ("wxWindows", "LGPL-2.0-or-later WITH WxWindows-exception-3.1"),
]


@pytest.mark.parametrize(("old", "new"), _OLD_NAMES)
def test_an_old_name_with_an_exception_and_its_new_form_are_one(old: str, new: str) -> None:
    base, _, exception = new.partition(" WITH ")
    assert parse_license(new).verdict([old]) is Verdict.DENIED
    assert parse_license(old).verdict([exception]) is Verdict.DENIED
    # The license alone, or with another exception, is something else.
    assert parse_license(base).verdict([old]) is Verdict.ALLOWED
    assert parse_license(f"{base} WITH LLVM-exception").verdict([old]) is Verdict.ALLOWED
    assert parse_license(old).verdict(["LLVM-exception"]) is Verdict.ALLOWED


def test_every_old_name_with_an_exception_is_covered() -> None:
    data = json.loads((files("codestrata.analysis") / "spdx.json").read_text(encoding="utf-8"))
    combined = {name for name in data["deprecated"] if "-with-" in name.lower()}
    assert combined | {"eCos-2.0", "wxWindows"} == {old for old, _ in _OLD_NAMES}


def test_nuget_packages(tmp_path: Path) -> None:
    def package(content: str) -> str:
        return f"<package><metadata>{content}</metadata></package>"

    write(
        tmp_path,
        {
            "a.b/1.0/a.b.nuspec": package('<license type="expression">mit</license>'),
            "old/1.0/old.nuspec": package(
                "<licenseUrl>https://licenses.nuget.org/MIT%20OR%20ISC</licenseUrl>"
            ),
            "file/1.0/file.nuspec": package(
                '<license type="file">OWN.txt</license>'
                "<licenseUrl>https://licenses.nuget.org/MIT</licenseUrl>"
            ),
            "url/1.0/url.nuspec": package("<licenseUrl>https://aka.ms/MIT</licenseUrl>"),
            "part/1.0/part.nuspec": package(
                '<license type="expression">MIT<b/> AND GPL-3.0-only</license>'
            ),
            "two/1.0/two.nuspec": package(
                '<license type="expression">MIT</license><license type="file">x</license>'
            ),
        },
    )
    names = ("A.B", "Old", "File", "url", "part", "two", "missing")
    found = [installed_license([tmp_path], "nuget", name, "1.0") for name in names]
    assert found == ["MIT", "MIT OR ISC", None, None, None, None, None]


@pytest.mark.parametrize("name", ["..", "../x", "a/../../x", ".x", "x\n", "c:x"])
def test_a_name_in_the_repository_cannot_lead_out_of_the_folder(tmp_path: Path, name: str) -> None:
    text = '<package><metadata><license type="expression">MIT</license></metadata></package>'
    # Each file is where a path without the check would lead.
    folder = tmp_path / "deep" / "packages"
    folder.mkdir(parents=True)
    target = folder / name / "1" / f"{name}.nuspec"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    assert target.exists()
    assert installed_license([folder], "nuget", name, "1") is None
    assert installed_license([folder], "nuget", "x", "../1") is None


def test_licenses_of_a_repository(tmp_path: Path) -> None:
    packages = write(
        tmp_path / "packages",
        {
            "a-1.0.dist-info/METADATA": "License-Expression: GPL-3.0",
            "b-1.0.dist-info/METADATA": "License: Our own terms",
        },
    )
    lock = {
        "": {},
        "node_modules/x": {"version": "1.0.0", "license": "mit"},
        "node_modules/y": {"version": "1.0.0", "license": "Foo"},
    }
    files = {
        "requirements.txt": "a==1.0\nb==1.0\nc\n",
        "package-lock.json": json.dumps({"packages": lock}),
    }

    def rows() -> dict[str, tuple[str | None, str]]:
        query = "SELECT name, license_spdx, license_status FROM dependencies"
        return {name: (text, status) for name, text, status in index.connection.execute(query)}

    policy = ["GPL-*"]
    with indexed(tmp_path / "repo", files) as index:
        without = read_supply_chain(tmp_path / "repo", index, disallowed_licenses=policy)
        assert not [s for s in without.signals if s.name == "license-disallowed"]
        assert rows()["a"] == (None, "unknown")
        found = read_supply_chain(
            tmp_path / "repo", index, disallowed_licenses=policy, installed=[packages]
        )
        assert found.licenses == Licenses(5, 2, {"Foo": 1}, {"GPL-3.0": 1}, "3.29.0")
        expected = {
            "a": ("GPL-3.0", "denied"),
            "b": (None, "unknown"),
            "c": (None, "unknown"),
            "x": ("MIT", "allowed"),
            "y": ("Foo", "unknown"),
        }
        assert rows() == expected
        denied = [s.values["package"] for s in found.signals if s.name == "license-disallowed"]
        assert denied == ["a"]
        # `exception propose` assesses again, and must still find what a person wants to except.
        kept = read_supply_chain(
            tmp_path / "repo", index, disallowed_licenses=policy, keep_licenses=True
        )
        assert (kept.licenses, rows()) == (found.licenses, expected)
        # A lock file that no longer names a license does not count with its old content.
        del lock["node_modules/x"]["license"]
        text = json.dumps({"packages": lock})
        (tmp_path / "repo/package-lock.json").write_text(text, encoding="utf-8")
        read_supply_chain(tmp_path / "repo", index, keep_licenses=True)
        assert (rows()["a"][0], rows()["x"][0]) == ("GPL-3.0", None)
        read_supply_chain(tmp_path / "repo", index, disallowed_licenses=policy)
        assert rows()["a"] == (None, "unknown")


def test_two_lock_files_that_differ(tmp_path: Path) -> None:
    def lock(license_: str) -> str:
        return json.dumps(
            {"packages": {"node_modules/a": {"version": "1.0.0", "license": license_}}}
        )

    files = {f"{name}/package-lock.json": lock(name) for name in ("GPL-3.0-only", "MIT")}
    with indexed(tmp_path, files) as index:
        read_supply_chain(tmp_path, index, disallowed_licenses=["GPL-*"])
        query = "SELECT license_spdx, license_status FROM dependencies"
        assert index.connection.execute(query).fetchall() == [("GPL-3.0-only", "denied")]
