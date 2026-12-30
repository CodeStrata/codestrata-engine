from __future__ import annotations

import pytest

from codestrata.rules.settings import (
    Family,
    ValueKind,
    family,
    holds_password,
    read_settings,
    secret_kind,
    value_kind,
)


def read(name: str, text: str) -> list[tuple[int, str, str]]:
    return [(s.line, s.key, s.value) for s in read_settings(name, text)[0]]


def test_yaml_has_the_keys_above_and_the_lines_of_a_text() -> None:
    text = """# a: b
a:
  b: 'x y'  # note
  c:
    - d: 1
      e: http://x
script: |
  one: 1

  two
last: ok # comment
plain text
"""
    assert read("a.yml", text) == [
        (3, "a.b", "x y"),
        (5, "a.c.d", "1"),
        (6, "a.c.e", "http://x"),
        (8, "script", "one: 1"),
        (10, "script", "two"),
        (11, "last", "ok"),
    ]


def test_a_text_in_a_list_ends_before_the_next_key() -> None:
    text = "steps:\n  - run: |\n      a\n    env:\n      B: c\n"
    assert read("a.yaml", text) == [(3, "steps.run", "a"), (5, "steps.env.B", "c")]


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        ("a.toml", '[x."y"]\nk = "v" # n\n', [(2, "x.y.k", "v")]),
        ("a.ini", "[x]\n; k = 1\nk=v ; n\n", [(3, "x.k", "v")]),
        (".env", "export A=b\nC='d e'\n", [(1, "A", "b"), (2, "C", "d e")]),
        ("Dockerfile", "ENV A=b\nRUN x\n", [(1, "A", "b")]),
        ("a.json", '{"a": {"b": "c", "d": true},\n"e": 5}', [(1, "b", "c"), (1, "d", "true")]),
        ("a.xml", "<a><k>v</k></a>", [(1, "k", "v")]),
        ("a.config", '<add key="K" value="v"/>', [(1, "K", "v")]),
        ("b.config", '<x debug="true">', [(1, "debug", "true")]),
        ("a.yml", "a=b\n", []),
        ("a.yml", "env:\n  - A=b c\n  - 'D=e'\n", [(2, "env.A", "b c"), (3, "env.D", "e")]),
        (
            "a.yml",
            "env:\n  - name: A\n    value: b\n",
            [(2, "env.name", "A"), (3, "env.value.A", "b")],
        ),
        (".npmrc", "// x\n//r.org/:_authToken=b\n", [(2, "//r.org/:_authToken", "b")]),
        ("a.properties", "k: 'open\n", [(1, "k", "open")]),
    ],
)
def test_other_formats(name: str, text: str, expected: list[tuple[int, str, str]]) -> None:
    assert read(name, text)[: len(expected) or None] == expected


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("spring.datasource.password", Family.SECRET),
        ("DB_PASSWORD_PROD", Family.SECRET),
        ("clientSecret", Family.SECRET),
        ("API-KEY", Family.SECRET),
        ("token_catalog", None),
        ("password_policy", None),
        ("max_tokens", None),
        ("author", None),
        ("ssl.verify", None),
        ("sslVerify", Family.TLS_VERIFICATION),
        ("trust_all_certs", Family.TLS_BYPASS),
        ("insecure", Family.TLS_BYPASS),
        ("not_insecure", None),
        ("verify_hostname", Family.HOSTNAME_VERIFICATION),
        ("corsAllowedOrigins", Family.CORS_ORIGIN),
        ("APP_DEBUG", Family.DEBUG),
        ("debugger", None),
        ("auth_enabled", Family.AUTHENTICATION),
    ],
)
def test_the_family_of_a_key(key: str, expected: Family | None) -> None:
    assert family(key) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", ValueKind.EMPTY),
        ("*", ValueKind.WILDCARD),
        ("Yes", ValueKind.TRUE),
        ("0", ValueKind.FALSE),
        ("${A}", ValueKind.REFERENCE),
        ("{{ a }}", ValueKind.REFERENCE),
        ("$A", ValueKind.REFERENCE),
        ("/run/secrets/a", ValueKind.REFERENCE),
        ("<your key>", ValueKind.PLACEHOLDER),
        ("xxxxxx", ValueKind.PLACEHOLDER),
        ("CHANGEME", ValueKind.PLACEHOLDER),
        ("S3cr3t$", ValueKind.LITERAL),
    ],
)
def test_the_kind_of_a_value(value: str, expected: ValueKind) -> None:
    assert value_kind(value) is expected


@pytest.mark.parametrize(
    ("value", "key", "expected"),
    [
        ("hunter", "password", ValueKind.LITERAL),
        ("access_level", "token", None),
        ("abcXyz", "token", ValueKind.LITERAL),
        ("3600", "token", None),
        ("two words", "password", None),
        ("12345678", "password", ValueKind.LITERAL),
        ("1.2.3", "token", None),
        ("required", "password", None),
        ("true", "password", None),
        ("changeme", "password", ValueKind.PLACEHOLDER),
        ("Server=a;Pwd=b8c9;", "db", ValueKind.LITERAL),
        ("Server=a;Pwd=${PWD};", "db", ValueKind.REFERENCE),
        ("postgres://me:s3cr3t@host/db", "url", ValueKind.LITERAL),
        # The name of a color in a design system: both the key and the value must say so.
        ("brand_500", "accent_token", None),
        ("colors.brand_500", "dark_background_token", None),
        ("spacing-4", "theme.borderToken", None),
        ("brand_500", "auth_token", ValueKind.LITERAL),
        ("brand_500", "token", ValueKind.LITERAL),
        ("brand_500", "color.token", ValueKind.LITERAL),
        ("brand_500", "background_token_secret", ValueKind.LITERAL),
        ("brand_500", "color_password", ValueKind.LITERAL),
        ("9f8e7d6c5b4a39281706", "accent_token", ValueKind.LITERAL),
        ("tr0ub4dor", "accent_token", ValueKind.LITERAL),
        ("hunter2", "accent_token", ValueKind.LITERAL),
        ("ghp_a1B2c3D4", "accent_token", ValueKind.LITERAL),
        ("brand_500_9f8e7d", "accent_token", ValueKind.LITERAL),
        ("brand_20261229", "accent_token", ValueKind.LITERAL),
    ],
)
def test_what_counts_as_a_credential(value: str, key: str, expected: ValueKind | None) -> None:
    assert secret_kind(value, key) is expected


def test_a_password_can_hide_in_an_address() -> None:
    assert holds_password("mysql://a:b@c")
    assert not holds_password("https://a.b/c:d@e")
