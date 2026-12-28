from __future__ import annotations

import socket
from pathlib import Path

import pytest
from pydantic import ValidationError

from codestrata.config import MAX_WORKERS, Config, ConfigError, load_config


def write(root: Path, text: str) -> Path:
    path = root / "codestrata.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_need_no_file_key_or_network(tmp_path: Path) -> None:
    config = load_config(tmp_path, environ={})
    assert config == Config()
    assert config.ingest.max_workers == MAX_WORKERS == 4
    assert list(tmp_path.iterdir()) == []


def test_network_calls_fail_in_tests() -> None:
    with pytest.raises(AssertionError, match="network"):
        socket.create_connection(("127.0.0.1", 9))


def test_file_overrides_defaults_and_environment_overrides_file(tmp_path: Path) -> None:
    write(tmp_path, '[ingest]\nmax_workers = 2\nexclude = ["a/**"]\n')
    assert load_config(tmp_path, environ={}).ingest.max_workers == 2
    environ = {"CODESTRATA_MAX_WORKERS": "1", "CODESTRATA_EXCLUDE": "b/**, c/**"}
    ingest = load_config(tmp_path, environ=environ).ingest
    assert ingest.max_workers == 1
    assert ingest.exclude == ("b/**", "c/**")


def test_process_environment_is_used_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODESTRATA_MAX_FILE_BYTES", "10")
    assert load_config(tmp_path).ingest.max_file_bytes == 10


def test_shipped_example_is_the_default() -> None:
    engine = Path(__file__).resolve().parents[1]
    assert load_config(engine, environ={}) == Config()


@pytest.mark.parametrize("workers", ["5", "64", "0", "-1", "many"])
def test_worker_cap_cannot_be_raised(tmp_path: Path, workers: str) -> None:
    with pytest.raises(ConfigError, match="CODESTRATA_MAX_WORKERS"):
        load_config(tmp_path, environ={"CODESTRATA_MAX_WORKERS": workers})


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[ingest", "not valid TOML"),
        ("[ingest]\nworkers = 2", "unknown setting ingest.workers"),
        ("[typo]\n", "unknown setting typo"),
        ("[repository]\npath = '.'", "v0.3.1 configuration"),
        ("ingest = 3", "ingest"),
        ("[ingest]\nparse_timeout_seconds = inf", "parse_timeout_seconds"),
        ("#" * 70_000, "larger than"),
        ("a = " + "[" * 20_000, "not valid TOML"),
        ("a = " + "1" * 5_000, "not valid TOML"),
    ],
)
def test_bad_files_give_a_clear_error(tmp_path: Path, text: str, message: str) -> None:
    path = write(tmp_path, text)
    with pytest.raises(ConfigError, match=message) as caught:
        load_config(tmp_path, environ={})
    assert str(path) in str(caught.value)


def test_environment_with_a_malformed_ingest_value(tmp_path: Path) -> None:
    write(tmp_path, "ingest = 3")
    with pytest.raises(ConfigError, match="must be a table"):
        load_config(tmp_path, environ={"CODESTRATA_MAX_WORKERS": "1"})


def test_non_utf8_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "codestrata.toml").write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigError, match="not valid TOML"):
        load_config(tmp_path, environ={})


def test_repository_file_cannot_be_a_link_or_directory(tmp_path: Path) -> None:
    outside = tmp_path / "outside.toml"
    outside.write_text("[ingest]\nmax_workers = 1\n", encoding="utf-8")
    linked, folder = tmp_path / "linked", tmp_path / "folder"
    linked.mkdir()
    (linked / "codestrata.toml").symlink_to(outside)
    (folder / "codestrata.toml").mkdir(parents=True)
    for root in (linked, folder):
        with pytest.raises(ConfigError, match="regular file"):
            load_config(root, environ={})
    # A path that the user chose may be a link.
    chosen = load_config(tmp_path, path=linked / "codestrata.toml", environ={})
    assert chosen.ingest.max_workers == 1


def test_explicit_path_must_exist(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path, path=tmp_path / "missing.toml", environ={})


def test_config_is_frozen() -> None:
    with pytest.raises(ValidationError):
        Config().ingest = None  # type: ignore[misc,assignment]


def test_errors_never_show_control_characters(tmp_path: Path) -> None:
    (tmp_path / "codestrata.toml").write_text('"\\u001b[2J" = 1\n')
    with pytest.raises(ConfigError) as caught:
        load_config(tmp_path, environ={})
    assert "\x1b" not in str(caught.value)
