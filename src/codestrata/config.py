"""Optional configuration. Every setting has a working default.

Precedence: environment variables, then `codestrata.toml`, then defaults.
"""

from __future__ import annotations

import os
import stat
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from codestrata.contracts import CONTROL

CONFIG_NAME = "codestrata.toml"
MAX_WORKERS = 4
_MAX_CONFIG_BYTES = 64 * 1024

_ENVIRONMENT = {
    "CODESTRATA_EXCLUDE": "exclude",
    "CODESTRATA_MAX_FILE_BYTES": "max_file_bytes",
    "CODESTRATA_MAX_WORKERS": "max_workers",
    "CODESTRATA_PARSE_TIMEOUT_SECONDS": "parse_timeout_seconds",
}
# Top-level tables that only the v0.3.1 configuration had.
_V03_TABLES = frozenset(
    {"ai", "knowledge", "profile", "report", "repository", "static_analysis", "workspace"}
)


class ConfigError(ValueError):
    """The configuration cannot be used. The message says what to change."""

    def __init__(self, message: str) -> None:
        # The file can belong to the scanned repository, so its text must not reach a terminal.
        super().__init__(CONTROL.sub("?", message))


class IngestConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    exclude: tuple[Annotated[str, StringConstraints(min_length=1)], ...] = ()
    max_file_bytes: int = Field(default=1024 * 1024, ge=1, le=64 * 1024 * 1024)
    # An upper bound. The parser also never uses more workers than there are CPUs.
    max_workers: int = Field(default=MAX_WORKERS, ge=1, le=MAX_WORKERS)
    parse_timeout_seconds: float = Field(default=10.0, gt=0, le=300, allow_inf_nan=False)


class PolicyConfig(BaseModel):
    """What the owners of a repository demand of it. A policy only adds findings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # SPDX names. `*` stands for any text, as in `AGPL-*`.
    disallowed_licenses: tuple[Annotated[str, StringConstraints(min_length=1)], ...] = ()
    # Folders from the outside in. Code may use its own layer and those after it.
    layers: tuple[Annotated[str, StringConstraints(min_length=1)], ...] = ()


class Config(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ingest: IngestConfig = IngestConfig()
    policy: PolicyConfig = PolicyConfig()


def load_config(
    root: Path,
    *,
    path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    ignore_file: bool = False,
) -> Config:
    """Load `path`, or `codestrata.toml` in `root` when it exists.

    For an untrusted repository, use `ignore_file`, because the file in `root` belongs to it.
    The environment belongs to the user and always counts.
    """

    source = path or root / CONFIG_NAME
    data = {} if ignore_file else _read_toml(source, required=path is not None)
    unknown = _V03_TABLES.intersection(data)
    if unknown:
        names = ", ".join(sorted(unknown))
        raise ConfigError(
            f"{source}: this looks like a v0.3.1 configuration ({names}). "
            "Remove those tables; every setting is now optional. Or use --no-config."
        )
    overrides = _read_environment(os.environ if environ is None else environ)
    if overrides:
        ingest = data.get("ingest", {})
        if not isinstance(ingest, dict):
            raise ConfigError(f"{source}: ingest must be a table")
        data = {**data, "ingest": {**ingest, **overrides}}
    try:
        return Config.model_validate(data)
    except ValidationError as error:
        raise ConfigError(_describe(source, error)) from None


def _read_toml(source: Path, *, required: bool) -> dict[str, Any]:
    try:
        info = source.stat() if required else source.lstat()
    except FileNotFoundError:
        if required:
            raise ConfigError(f"{source}: file not found") from None
        return {}
    except OSError as error:
        raise ConfigError(f"{source}: {error.strerror}") from None
    # A repository could point codestrata.toml at a file outside itself.
    if not stat.S_ISREG(info.st_mode):
        raise ConfigError(f"{source}: must be a regular file, not a link or a directory")
    if info.st_size > _MAX_CONFIG_BYTES:
        raise ConfigError(f"{source}: larger than {_MAX_CONFIG_BYTES} bytes")
    try:
        return tomllib.loads(source.read_text(encoding="utf-8"))
    # Deep nesting and very long numbers raise errors that tomllib does not wrap.
    except (ValueError, RecursionError) as error:
        raise ConfigError(f"{source}: not valid TOML: {error}") from None
    except OSError as error:
        raise ConfigError(f"{source}: {error.strerror}") from None


def _read_environment(environ: Mapping[str, str]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for name, field in _ENVIRONMENT.items():
        raw = environ.get(name, "").strip()
        if raw:
            is_list = field == "exclude"
            values[field] = [p.strip() for p in raw.split(",") if p.strip()] if is_list else raw
    return values


def _describe(source: Path, error: ValidationError) -> str:
    variables = {field: name for name, field in _ENVIRONMENT.items()}
    problems = []
    for item in error.errors():
        location = ".".join(str(part) for part in item["loc"])
        variable = variables.get(str(item["loc"][-1]))
        if item["type"] == "extra_forbidden":
            problems.append(f"unknown setting {location}")
        else:
            hint = f" (or {variable})" if variable else ""
            problems.append(f"{location}{hint}: {item['msg']}")
    return f"{source}: " + "; ".join(problems)
