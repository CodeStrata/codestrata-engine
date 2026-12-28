"""How AI agents are set up in a repository: instructions, permissions, MCP servers and hooks.

These files are read and never run. What is found goes into the table `ai_harness`, without any
credential, and becomes signals for the rules.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from codestrata.contracts import CONTROL, Role
from codestrata.db import Index
from codestrata.ingest.traverse import decode, read_file
from codestrata.rules.model import Signal
from codestrata.rules.settings import Family, ValueKind, family, mask_line, secret_kind

_MAX_BYTES = 1024 * 1024
_MAX_SHOWN = 50
# More rules, servers or hooks than this are no real setup.
_MAX_ITEMS = 1_000


class Kind(StrEnum):
    INSTRUCTIONS = "instructions"
    PERMISSIONS = "permissions"
    MCP_CONFIG = "mcp_config"
    HOOK = "hook"
    AGENT = "agent"
    WORKFLOW = "workflow"


_FILES = (
    (
        Kind.INSTRUCTIONS,
        re.compile(
            r"(?:^|/)(?:CLAUDE|AGENTS|GEMINI)\.md$|(?:^|/)\.(?:cursorrules|windsurfrules|clinerules)$"
            r"|(?:^|/)\.cursor/rules/[^/]+$|(?:^|/)\.claude/rules/.+\.md$"
            r"|(?:^|/)\.github/copilot-instructions\.md$|(?:^|/)\.github/instructions/.+\.md$"
        ),
    ),
    (
        Kind.PERMISSIONS,
        re.compile(r"(?:^|/)\.claude/settings(?:\.local)?\.json$|(?:^|/)\.codex/config\.toml$"),
    ),
    (Kind.MCP_CONFIG, re.compile(r"(?:^|/)(?:\.mcp|\.(?:cursor|vscode)/mcp)\.json$")),
    (Kind.HOOK, re.compile(r"(?:^|/)\.claude/hooks/[^/]+$")),
    (
        Kind.AGENT,
        re.compile(r"(?:^|/)\.claude/(?:(?:agents|commands)/.+\.md|skills/.+/SKILL\.md)$"),
    ),
    (Kind.WORKFLOW, re.compile(r"(?:^|/)\.github/workflows/[^/]+\.ya?ml$")),
)
_AGENT_ACTIONS = re.compile(
    r"(?i)anthropics/claude-code|openai/codex|google-github-actions/run-gemini|\bclaude -p\b"
    r"|\bcodex exec\b"
)
# Any command, or one that can do any harm with free arguments.
_WILDCARD = re.compile(
    r"^(?:\*|Bash|Bash\((?:\*|:\*|\*:\*)\)|Bash\((?:sudo|rm|curl|wget|sh|bash|eval|python3?|node)"
    r"(?:[ :]\*)?\)|mcp__\*)$"
)
_BYPASS = re.compile(
    r"--dangerously-skip-permissions|--dangerously-bypass-approvals-and-sandbox"
    r"|--permission-mode[ =]bypassPermissions|\bdanger-full-access\b"
)
_DOWNLOAD_AND_RUN = re.compile(
    r"(?:curl|wget)\b[^\n;]{0,500}\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b"
    r"|(?:curl|wget)\b[^\n;]{0,500}\|\s*(?:python3?|node|perl|ruby)\b"
    r"|\b(?:ba|z)?sh\s+(?:-c\s+)?[\"']?[<$]\((?:curl|wget)\b|\beval\s+[\"']?\$\((?:curl|wget)\b"
)
# Marks that change the reading order, letters without width and invisible tags. An agent reads
# them and a person does not see them. The joiner in emoji is common and harmless.
_HIDDEN = re.compile(
    "[\u202a-\u202e\u2066-\u2069\u200b\u200c\u200e\u200f\u2060-\u2064\U000e0000-\U000e007f]"
)
_LOCAL = re.compile(
    r"^http://(?:localhost|127\.\d+\.\d+\.\d+|\[::1\]|host\.docker\.internal|0\.0\.0\.0)(?:[:/?#]|$)"
)
_RUNNERS = frozenset({"npx", "bunx", "uvx", "pnpx"})
# VS Code allows comments and a comma at the end of a list.
_JSON_NOISE = re.compile(
    r'"(?:[^"\\]|\\.)*(?:"|\\?\Z)|//[^\n]*|/\*.{0,500}?\*/|,(?=\s{0,200}[}\]])', re.DOTALL
)
_FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---", re.DOTALL)
_TOOLS = re.compile(r"(?m)^(?:allowed-)?tools:[ \t]*(.*(?:\n[ \t]*-[ \t].*)*)$")
_SCHEME = re.compile(r"^(?:Bearer|Basic|Token)\s+", re.IGNORECASE)


@dataclass
class _File:
    path: str
    kind: Kind
    text: str
    signals: list[Signal] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)

    def add(
        self, name: str, line: int | None, subject: str, identity: str = "", **values: str
    ) -> None:
        """`identity` has what a person judges, when the subject is only a name."""

        shown = {"subject": _shown(subject)} | {key: _shown(text) for key, text in values.items()}
        is_about_line = name in {"harness-hidden-text", "harness-secret"}
        subject = _shown(f"{subject} {identity}".strip())
        self.signals.append(Signal(name, self.path, line, subject, shown, is_about_line))

    def line(self, word: str) -> int | None:
        position = self.text.find(word)
        return None if position < 0 else self.text.count("\n", 0, position) + 1


# What each signal reads. The others read every file for agents.
_READS = {
    "harness-wildcard-permission": {Kind.PERMISSIONS, Kind.AGENT},
    "harness-bypass-permissions": {Kind.PERMISSIONS, Kind.HOOK, Kind.WORKFLOW, Kind.MCP_CONFIG},
    "harness-all-mcp-servers": {Kind.PERMISSIONS},
    "harness-no-deny-rules": {Kind.PERMISSIONS},
    "harness-unpinned-mcp-server": {Kind.MCP_CONFIG},
    "harness-insecure-mcp-url": {Kind.MCP_CONFIG},
    "harness-secret": {Kind.PERMISSIONS, Kind.MCP_CONFIG},
    "harness-download-and-run": {Kind.HOOK, Kind.PERMISSIONS},
}


@dataclass(frozen=True)
class Harness:
    signals: tuple[Signal, ...]
    unread: tuple[str, ...]
    kinds: tuple[Kind, ...] = ()  # of each file

    def looked_at(self, signal: str) -> int:
        return sum(kind in _READS.get(signal, set(Kind)) for kind in self.kinds)


def read_harness(root: Path, index: Index) -> Harness:
    """Read all files for AI agents, store what they allow, and say what is risky."""

    found = []
    for path, kind in _harness_files(index):
        content = read_file(root / path, _MAX_BYTES)
        file = _File(path, kind, "" if content is None else decode(content).replace("\r\n", "\n"))
        if content is not None and kind is Kind.WORKFLOW and not _AGENT_ACTIONS.search(file.text):
            continue
        if content is None:
            file.summary["unread"] = True
        _check(file)
        found.append(file)
    index.replace_harness(
        (file.path, file.kind, _risk(file), json.dumps(file.summary, sort_keys=True))
        for file in found
    )
    signals = [signal for file in found for signal in file.signals]
    has_code = index.connection.execute(
        "SELECT 1 FROM files WHERE role = ? AND language IS NOT NULL LIMIT 1", (Role.PROD,)
    ).fetchone()
    if has_code and not any(file.kind is Kind.INSTRUCTIONS for file in found):
        signals.append(Signal("harness-missing-instructions", "AGENTS.md"))
    signals.sort(key=lambda s: (s.name, s.path, s.line or 0, s.subject))
    return Harness(
        tuple(signals),
        tuple(f.path for f in found if "unread" in f.summary),
        tuple(f.kind for f in found),
    )


def _harness_files(index: Index) -> Iterator[tuple[str, Kind]]:
    rows = index.connection.execute(
        "SELECT path FROM files WHERE role NOT IN (?, ?) ORDER BY path", (Role.TEST, Role.VENDOR)
    )
    for (path,) in rows.fetchall():
        for kind, pattern in _FILES:
            if pattern.search(path):
                yield path, kind
                break


def _risk(file: _File) -> str:
    risky = {signal.name for signal in file.signals} - {"harness-no-deny-rules"}
    return "high" if risky else "review" if file.signals or "unread" in file.summary else "ok"


def _check(file: _File) -> None:
    for number, line in enumerate(file.text.split("\n"), start=1):
        # A workflow or a script uses them, and an instruction only mentions them.
        is_code = file.kind not in {Kind.INSTRUCTIONS, Kind.AGENT}
        if is_code and (match := _BYPASS.search(line)):
            file.add("harness-bypass-permissions", number, match[0])
        if file.kind is Kind.HOOK and (match := _DOWNLOAD_AND_RUN.search(line)):
            file.add("harness-download-and-run", number, match[0])
        if hidden := _HIDDEN.findall(line):
            codes = sorted({f"U+{ord(character):04X}" for character in hidden})
            file.add("harness-hidden-text", number, " ".join(codes[:5]))
    if file.kind is Kind.AGENT:
        _agent(file)
    if file.path.endswith(".toml"):
        # Only its text is searched. What Codex allows and which servers it uses is not known.
        file.summary["unread"] = True
    if file.path.endswith(".json"):
        try:
            data = json.loads(_plain(file.text))
        except (ValueError, RecursionError):
            file.summary["unread"] = True
            return
        if file.kind is Kind.PERMISSIONS:
            _permissions(file, _dict(data))
        else:
            _servers(file, _dict(data))


def _agent(file: _File) -> None:
    front = _FRONT_MATTER.match(file.text)
    tools = _TOOLS.search(front[1]) if front else None
    names = [name.strip("[]\"' ") for name in re.split(r",|\n[ \t]*-", tools[1])] if tools else []
    names = [name for name in names if name]
    # Every agent may use tools that ask first. Only a command needs no more questions.
    if tools and "allowed" in tools[0]:
        _wildcards(file, names)
    file.summary["tools"] = [_shown(name) for name in names[:_MAX_SHOWN]]


def _permissions(file: _File, data: dict[str, Any]) -> None:
    permissions = _dict(data.get("permissions"))
    allow, deny = _texts(permissions.get("allow")), _texts(permissions.get("deny"))
    mode = str(permissions.get("defaultMode", ""))
    _wildcards(file, allow)
    if mode == "bypassPermissions":
        file.add("harness-bypass-permissions", file.line("bypassPermissions"), mode)
    if data.get("enableAllProjectMcpServers") is True:
        line = file.line("enableAllProjectMcpServers")
        file.add("harness-all-mcp-servers", line, "enableAllProjectMcpServers")
    if any(rule.startswith(("Bash", "*")) for rule in allow) and not deny:
        file.add("harness-no-deny-rules", file.line("allow"), "permissions.deny")
    commands = list(_commands(data.get("hooks")))
    if len(commands) > _MAX_ITEMS:
        file.summary["unread"] = True
    for command in commands[:_MAX_ITEMS]:
        if match := _DOWNLOAD_AND_RUN.search(command):
            file.add("harness-download-and-run", file.line(match[0]), match[0])
    _secrets(file, "env", _dict(data.get("env")))
    file.summary |= {
        "allow": [_shown(rule) for rule in allow[:_MAX_SHOWN]],
        "deny": [_shown(rule) for rule in deny[:_MAX_SHOWN]],
        "mode": _shown(mode),
        "hooks": len(commands),
    }


def _wildcards(file: _File, rules: list[str]) -> None:
    if len(rules) > _MAX_ITEMS:
        file.summary["unread"] = True
    for rule in rules[:_MAX_ITEMS]:
        if _WILDCARD.match(rule):
            file.add("harness-wildcard-permission", file.line(rule), rule)


def _commands(hooks: object) -> Iterator[str]:
    for matchers in _dict(hooks).values():
        for matcher in matchers if isinstance(matchers, list) else []:
            entries = _dict(matcher).get("hooks")
            for hook in entries if isinstance(entries, list) else []:
                if isinstance(command := _dict(hook).get("command"), str):
                    yield command


def _servers(file: _File, data: dict[str, Any]) -> None:
    servers = _dict(data.get("mcpServers")) | _dict(data.get("servers"))
    if len(servers) > _MAX_ITEMS:
        file.summary["unread"] = True
    for name, value in list(servers.items())[:_MAX_ITEMS]:
        server = _dict(value)
        arguments = _texts(server.get("args"))
        line = file.line(f'"{name}"')
        command = str(server.get("command", "")).rpartition("/")[2].removesuffix(".cmd")
        if package := _unpinned(command, arguments):
            file.add("harness-unpinned-mcp-server", line, name, package, package=package)
        url = server.get("url")
        if isinstance(url, str) and url.startswith("http://") and not _LOCAL.match(url):
            file.add("harness-insecure-mcp-url", line, name, url)
        _secrets(file, name, _dict(server.get("env")) | _dict(server.get("headers")))
    file.summary["servers"] = [_shown(name) for name in sorted(servers)[:_MAX_SHOWN]]


def _unpinned(command: str, arguments: list[str]) -> str | None:
    """The package or image without a fixed version, if the command downloads one."""

    values = [argument for argument in arguments if not argument.startswith("-")]
    if command in _RUNNERS and values:
        # `uvx --from package==1.0 tool`
        at = arguments.index("--from") + 1 if "--from" in arguments else 0
        package = arguments[at] if 0 < at < len(arguments) else values[0]
        if package.startswith((".", "/")):
            return None
        version = re.search(r".(?:@|==)([^@=]+)$", package)
        return None if version and version[1] != "latest" else package
    if command == "docker" and "run" in values:
        image = next((v for v in values if "/" in v and "=" not in v and ":/" not in v), None)
        if image and "@sha256:" not in image:
            tag = image.rpartition("/")[2].partition(":")[2]
            return None if tag and tag != "latest" else image
    return None


def _secrets(file: _File, owner: str, values: dict[str, Any]) -> None:
    owner = _shown(owner)
    if len(values) > _MAX_ITEMS:
        file.summary["unread"] = True
    for key, value in list(values.items())[:_MAX_ITEMS]:
        is_named = family(key) is Family.SECRET or key.lower() == "authorization"
        text = _SCHEME.sub("", value).strip() if isinstance(value, str) else ""
        if is_named and secret_kind(text) is ValueKind.LITERAL:
            file.add("harness-secret", file.line(f'"{key}"'), f"{owner}.{key}")


def _shown(text: str) -> str:
    # A lone surrogate is valid JSON, but cannot be stored.
    text = text.encode("utf-8", "replace").decode()
    return CONTROL.sub("?", mask_line(text))[:200]


def _plain(text: str) -> str:
    # Twice, because a comment can stand between a comma and the end of its list.
    for _ in range(2):
        text = _JSON_NOISE.sub(lambda m: m[0] if m[0].startswith('"') else "", text)
    return text


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _texts(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []
