"""Keys and values of configuration files: YAML, JSON, TOML, XML, INI, `.env` and the like.

Read line by line and not with a parser for each format, so that every value has its line, a
broken file still gives what it has, and a hostile one cannot grow in memory. The words for keys
and placeholders come from v0.3.1.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from itertools import islice
from unicodedata import combining, normalize

from codestrata.contracts import mask_secrets


class Family(StrEnum):
    """What a key is about."""

    AUTHENTICATION = "authentication"
    CORS_ORIGIN = "cors_origin"
    DEBUG = "debug"
    HOSTNAME_VERIFICATION = "hostname_verification"
    SECRET = "secret"
    TLS_VERIFICATION = "tls_verification"
    # For keys that switch a protection off when they are true, such as `insecure`.
    TLS_BYPASS = "tls_bypass"


class ValueKind(StrEnum):
    EMPTY = "empty"
    REFERENCE = "reference"  # The value comes from somewhere else, such as `${PASSWORD}`.
    PLACEHOLDER = "placeholder"
    TRUE = "true"
    FALSE = "false"
    WILDCARD = "wildcard"
    LITERAL = "literal"


@dataclass(frozen=True, slots=True)
class Setting:
    line: int
    key: str  # with the keys around it: `spring.datasource.password`
    value: str


# Written by a tool, with nothing in it that somebody sets. The limits count them. No other name of
# a file or folder keeps its settings from being read (EN-38).
SKIPPED_FILES = re.compile(
    r"(?i)(?:^|/)(?:package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml)$"
    r"|\.(?:lock|schema\.json|xsd|xlf|resx|ipynb|map|svg)$"
)
# Formats that often have everything in one line.
_ONE_LINE = frozenset({"json", "jsonc", "json5"})
_MAX_LINE = 20_000
_MAX_SETTINGS = 100_000
_MAX_KEYS = 8  # above a setting

_KEY = r"[\w$@/][\w./$@:\\-]{0,200}"
_PAIR = re.compile(
    rf"^(?P<indent>[ \t]*)(?P<items>(?:-[ \t]+)*)(?:(?:export|ENV|ARG|set)[ \t]+)?"
    rf"(?P<quote>[\"']?)(?P<key>{_KEY}?)(?P=quote)[ \t]*(?P<separator>[:=])(?:[ \t]+|(?<==)|$)"
    r"(?P<value>.*)$"
)
_JSON_PAIR = re.compile(
    r'"((?:[^"\\]|\\.){1,200})"\s{0,20}:\s{0,20}("(?:[^"\\]|\\.)*"|[\w.+-]+|[\[{])'
)
_SECTION = re.compile(r"\[{1,2}([^\[\]]{1,200})\]{1,2}")
_XML_NAMED = re.compile(
    r"""(?i)\b(?:key|name)\s{0,9}=\s{0,9}["']([^"']{1,200})["'][^<>]{0,500}?"""
    r"""\b(?:value|connectionstring)\s{0,9}=\s{0,9}["']([^"']*)["']"""
)
_XML_TEXT = re.compile(r"<([\w.:-]{1,200})(?:\s[^<>]{0,500})?>([^<>]*)</\1>")
_XML_ATTRIBUTE = re.compile(r"""\s([\w.:-]{1,200})\s{0,9}=\s{0,9}["']([^"']*)["']""")
_COMMENT = re.compile(r"^\s*(?:#|;|//(?!\S+:_)|!|<!--|\*|REM\b)")
# An item of a list of variables, as in `- PASSWORD=x` of Docker Compose.
_VARIABLE = re.compile(r"^\s*-\s+[\"']?([A-Za-z_]\w{0,200})=(.*)$")
_BLOCK = re.compile(r"^[|>][0-9+-]{0,2}(?:\s+#.*)?$")


def read_settings(path: str, text: str) -> tuple[list[Setting], bool]:
    """The settings of a file, and whether a part of it was left out."""

    suffix = path.rpartition(".")[2].lower()
    lines = text.split("\n")
    is_cut = suffix not in _ONE_LINE and any(len(line) > _MAX_LINE for line in lines)
    if is_cut:
        lines = [line[:_MAX_LINE] for line in lines]
    if suffix in _ONE_LINE:
        found = _json(lines)
    elif suffix in {"xml", "config", "csproj", "props", "targets"}:
        found = _xml(lines)
    else:
        found = _lines(lines, is_nested=suffix in {"yaml", "yml"})
    settings = list(islice(found, _MAX_SETTINGS))
    return settings, is_cut or len(settings) == _MAX_SETTINGS


def _json(lines: list[str]) -> Iterator[Setting]:
    for number, line in enumerate(lines, start=1):
        for match in _JSON_PAIR.finditer(line):
            if match[2][0] not in "[{":
                yield Setting(number, match[1], match[2].strip('"'))


def _xml(lines: list[str]) -> Iterator[Setting]:
    for number, line in enumerate(lines, start=1):
        for pattern in (_XML_NAMED, _XML_TEXT, _XML_ATTRIBUTE):
            for key, value in pattern.findall(line):
                yield Setting(number, key, value.strip())


def _lines(lines: list[str], *, is_nested: bool) -> Iterator[Setting]:
    section = ""
    named: tuple[int, str] | None = None  # `name: X`, which can belong to a `value:` below
    around: list[tuple[int, str]] = []  # the keys above, with their indentation
    block: tuple[int, str] | None = None
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if block is not None:
            # Each line of a text such as `run: |` is a value of its own.
            if indent > block[0]:
                yield Setting(number, block[1], line.strip())
                continue
            block = None
        if _COMMENT.match(line):
            continue
        if not is_nested and (match := _SECTION.match(line.lstrip())):
            section = match[1].replace('"', "").strip() + "."
            continue
        if is_nested and (match := _VARIABLE.match(line)):
            yield Setting(
                number,
                ".".join([*(n for _, n in around[-_MAX_KEYS:]), match[1]]),
                match[2].strip(" \t\r\"'"),
            )
            continue
        match = _PAIR.match(line)
        if match is None:
            continue
        column = len(match["indent"]) + len(match["items"])
        while around and around[-1][0] >= column:
            around.pop()
        # In YAML, `a:b` is a text and not a pair.
        if is_nested and match["separator"] == "=":
            continue
        key = section + ".".join([*(name for _, name in around[-_MAX_KEYS:]), match["key"]])
        value = _value(match["value"], is_nested=is_nested)
        if match["key"] == "name":
            named = (column, value)
        elif match["key"] == "value" and named and named[0] == column:
            key = f"{key}.{named[1][:200]}"
        elif column < (named[0] if named else 0):
            named = None
        if is_nested and _BLOCK.match(value):
            block = (column, key[-500:])
        elif is_nested and not value:
            around.append((column, match["key"]))
        else:
            yield Setting(number, key[-500:], value)


_IN_QUOTES = re.compile(r"\"((?:[^\"\\]|\\.)*)|'((?:[^']|'')*)")


def _value(text: str, *, is_nested: bool) -> str:
    text = text.strip()
    if match := _IN_QUOTES.match(text):
        return match[1] or match[2] or ""
    # In YAML, `;` is a part of the value.
    comment = r"\s#" if is_nested else r"\s[#;]"
    return re.split(comment, text, maxsplit=1)[0].rstrip(" ,;")


_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_SECRET_WORDS = (
    "password passwd pwd passphrase secret token credential credentials api_key apikey access_key "
    "secret_key private_key client_secret account_key connection_string auth_key signing_key "
    "encryption_key"
).split()
# Words after the name of a secret that do not change what the value is.
_VARIANT = re.compile(r"(?:_(?:value|prod|production|dev|staging|test|old|new|primary|[0-9]+))+$")
_TLS_WORDS = "verify_ssl ssl_verify tls_verify verify_tls verify_peer verify_certificate".split()
_BYPASS_WORDS = (
    "trust_all trustall insecure_skip skip_tls ssl_insecure tls_insecure skip_ssl "
    "allow_insecure trust_server"
).split()
# `skipVerifySsl` and `disable_certificate_validation` say the opposite of `verify_ssl`.
_OPPOSITES = frozenset("bypass disable disabled ignore insecure no skip".split())
_CHECKS = frozenset(
    "cert certificate certificates errors hostname validate validation verification verify".split()
)
_CERTIFICATES = frozenset("cert certificate certificates hostname https ssl tls".split())
_HOSTNAME_WORDS = "hostname_verification verify_hostname hostname_verify check_hostname".split()
_AUTHENTICATION_WORDS = (
    "authentication authentication_enabled auth_enabled enable_authentication enable_auth"
).split()
_CORS_WORDS = "allowed_origin allowed_origins allowedorigins allow_origin allow_origins".split()

_PLACEHOLDERS = frozenset(
    "changeme change_me change-me password secret example sample dummy test token insert_key_here "
    "replace_me replace-me todo fixme none null n/a not_a_real_secret not-a-real-secret undefined "
    "redacted placeholder akiaiosfodnn7example".split()
)
_PLACEHOLDER = re.compile(
    r"(?i)^(?:your[_ -].*|<.*>|\[[a-z_ -]+\]|[*•x.]{3,}|.*example(?:key)?|(?:replace|change|insert|"
    r"enter)[_ -].*|.*[_-](?:here|placeholder))$"
)
_REFERENCE = re.compile(
    r"\$\{|\$\(|\{\{|<%|^\$[A-Za-z_]\w*$|^%[A-Za-z_]\w*%$|^#\{|^!|^@|^env[.(:]|^process\.env"
    r"|^os\.|^vault:|^arn:|^ssm:|^op://|^secretref|^file:|^keyvault|^ENC\[|^ENC\(|^/[\w./-]+$"
    r"|^\*\w+$|^&\w+$"
)
# Plain words that describe a value or say where it is.
_DESCRIPTIONS = frozenset(
    "any array basic bearer boolean disabled enabled file inherit integer number object optional "
    "read required string write env environment plain manual auto default local internal".split()
)
# `accent_token: brand_500` is the name of a color or a size in a design system. Both the key and
# the value must say so: `accent_token: 9f8e7d6c5b4a` and `auth_token: brand_500` are credentials.
_DESIGN_KEY = re.compile(
    r"(?:^|_)(?:accent|background|border|colou?r|fill|font|foreground|shadow|spacing|surface)_token$"
)
_DESIGN_VALUE = re.compile(r"[a-z]{2,20}(?:[._-][a-z]{2,20}){0,4}[._-][0-9]{1,3}")
# In translations, the key `password` has the word for it as its value. These are the words for a
# password and for what a sign-in page says next to it, in many languages and without accents.
_LABELS = frozenset(
    "adgangskode clave contrasena contrasenya contrasinal credentials credenziali geheim geheimnis "
    "geslo hasło haslo heslo jelszo kata katasandi kennwort kode lozinka lykilord losenord "
    "matkhau motdepasse palavra parola paroli parole parool passcode passord passphrase password "
    "passwort pasahitza salasana salasõna schluessel schlussel secret segredo segreto senha sifre "
    "slaptazodis token wachtwoord zugangsdaten".split()
)
# `forgot_password: Vergessen` is the text of a button.
_ACTION_KEY = re.compile(
    r"^(?:change|choose|confirm|create|current|enter|forgot|forgotten|hide|invalid|lost|new|old|"
    r"repeat|reset|set|show|wrong|your)_(?:[a-z]+_)*(?:password|passphrase|pwd|credentials?)$"
)
# `required|string|max:500` and `required,min=8` say what a value must look like.
_VALIDATION = re.compile(
    r"(?:nullable|optional|omitempty|required|sometimes|string|confirmed|bail|filled|present|"
    r"unique|exists|alpha_num|min|max|size|between)(?:[:=][0-9]{1,6}(?:,[0-9]{1,6})?)?"
    r"(?:[|,][a-z_]{2,30}(?:[:=](?:[0-9]{1,6}(?:,[0-9]{1,6})?|[a-z_]{1,40}))?){0,20}"
)
# The version of a package that has `credential` in its name.
_VERSION = re.compile(
    r"[\^~v=]{0,2}[0-9]{1,5}(?:\.(?:[0-9]{1,8}|x|\*)){1,3}(?:-(?:alpha|beta|canary|dev|next|pre|preview|rc)[0-9.]{0,9})?"
)
_PASSWORD_KEY = re.compile(r"(?i)passw|passphrase|pwd|credential")
_PASSWORD_IN_VALUE = re.compile(r"(?i)(?:^|;)\s*(?:password|pwd)\s*=\s*([^;]+)")
_PASSWORD_IN_URL = re.compile(r"^[a-z][a-z0-9+.:-]{1,40}://[^\s/:@]{0,200}:([^\s/@]{1,200})@")


def _words(key: str) -> list[str]:
    # Of `spring.datasource.password`, the last part says most.
    *_, last = re.split(r"[.:/]", key)
    return [word.lower() for word in _WORDS.findall(last)]


def family(key: str) -> Family | None:
    words = _words(key)
    joined = "_".join(words)

    def has(names: list[str]) -> bool:
        return any(f"_{name}_" in f"_{joined}_" for name in names)

    def is_about(names: list[str]) -> bool:
        """Whether the key ends with a name. The value of `token_catalog` is no token."""

        return any(f"_{_VARIANT.sub('', joined)}".endswith(f"_{name}") for name in names)

    is_tls = "ssl" in words or "tls" in words
    about = set(words)
    if about & _OPPOSITES and about & _CHECKS and about & _CERTIFICATES:
        return Family.TLS_BYPASS
    if has(_HOSTNAME_WORDS):
        return Family.HOSTNAME_VERIFICATION
    if has(_BYPASS_WORDS) or words[:1] == ["insecure"]:
        return Family.TLS_BYPASS
    if has(_TLS_WORDS) or (is_tls and ("verify" in words or "verification" in words)):
        return Family.TLS_VERIFICATION
    if has(_CORS_WORDS) or ("cors" in words and {"origin", "origins"} & set(words)):
        return Family.CORS_ORIGIN
    if joined in {"debug", "debug_mode", "app_debug", "django_debug", "flask_debug"}:
        return Family.DEBUG
    if is_about(_AUTHENTICATION_WORDS):
        return Family.AUTHENTICATION
    if is_about(_SECRET_WORDS):
        return Family.SECRET
    return None


def value_kind(value: str) -> ValueKind:
    value = value.strip()
    lower = value.lower()
    if not value:
        return ValueKind.EMPTY
    if value == "*":
        return ValueKind.WILDCARD
    if lower in {"true", "yes", "on"} or value == "1":
        return ValueKind.TRUE
    if lower in {"false", "no", "off"} or value == "0":
        return ValueKind.FALSE
    if _REFERENCE.search(value):
        return ValueKind.REFERENCE
    if lower in _PLACEHOLDERS or _PLACEHOLDER.match(value):
        return ValueKind.PLACEHOLDER
    return ValueKind.LITERAL


def holds_password(value: str) -> bool:
    """Whether a password is part of an address or a connection string, whatever its key is."""

    return bool(_PASSWORD_IN_VALUE.search(value) or _PASSWORD_IN_URL.match(value))


def secret_kind(value: str, key: str = "") -> ValueKind | None:
    """What a value of a key such as `password` is, or None if it is no credential at all."""

    match = _PASSWORD_IN_VALUE.search(value) or _PASSWORD_IN_URL.match(value)
    if match:
        return value_kind(match[1])
    if (is_label := _is_label(value, key)) is not False:
        return None if is_label else ValueKind.PLACEHOLDER
    kind = value_kind(value)
    if kind is ValueKind.PLACEHOLDER:
        return kind
    if kind is not ValueKind.LITERAL:
        return None
    if (
        len(value) < 4
        or re.search(r"\s|[{}<>()\[\]]|://", value)
        or value.lower() in _DESCRIPTIONS
        or re.fullmatch(r"[0-9]{1,5}|[0-9]+(?:\.[0-9]+)+|[0-9.]+(?:ms|s|m|h|d)", value)
    ):
        return None
    if _DESIGN_VALUE.fullmatch(value) and _DESIGN_KEY.search("_".join(_words(key))):
        return None
    # `token: access_level` names something. Only people choose plain words, for a password.
    is_word = re.fullmatch(r"[A-Za-z]+(?:[ _.-][A-Za-z]+)*", value) and not re.search(
        r"[a-z][A-Z]", value
    )
    return None if is_word and key and not _PASSWORD_KEY.search(key) else kind


def _is_label(value: str, key: str) -> bool | None:
    """Whether a value is a text for people, a rule for a form or a version, in any language. None
    when it could be a text or a password that a person chose, such as `Grüffelo`."""

    if _VALIDATION.fullmatch(value) or _VERSION.fullmatch(value):
        return True
    # `Password!` is a common password, and `Passwort *` marks a field.
    text = re.sub(r"(?:[:…]|\s\*)+$", "", value.strip()).strip()
    if " " in text:
        text = text.rstrip("*.!?").strip()
    # Only a text for people starts with a capital letter or has letters beyond ASCII. In lower
    # case, `password: geheim` can be a real one.
    if not re.fullmatch(r"[^\W\d_]+(?:[ '’-][^\W\d_]+)*", text) or (
        text.isascii() and not text[0].isupper()
    ):
        return False
    plain = "".join(c for c in normalize("NFKD", text.lower()) if not combining(c))
    if plain in _LABELS or " " in text or _ACTION_KEY.search("_".join(_words(key))):
        return True
    if text.isascii():
        return False
    # Nobody types a password for a server in another alphabet.
    return None if re.search(r"[a-z]", plain) else True


def is_credential(value: str) -> bool:
    """A text in code is often a label or a name. A credential has digits and mixed letters."""

    if secret_kind(value) is not ValueKind.LITERAL or len(value) < 8:
        return False
    has_digit = any(character.isdigit() for character in value)
    has_other = any(character.isupper() or not character.isalnum() for character in value)
    is_name = re.fullmatch(r"[a-z]+(?:[_.:/-][a-z0-9]+)*|[A-Z]+(?:_[A-Z0-9]+)*", value)
    return has_digit and (has_other or len(value) >= 16) and not is_name


# The closing quote stays, because it can also be the first one of the next text.
_QUOTED = re.compile(r"([\"'`])([^\"'`\s]{8,200})(?=\1)")


def mask_line(text: str) -> str:
    """Mask known formats, and every quoted text that could be a credential."""

    return _QUOTED.sub(lambda m: f"{m[1]}****" if is_credential(m[2]) else m[0], mask_secrets(text))
