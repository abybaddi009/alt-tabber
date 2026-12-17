"""Config schema versioning and external mode definitions."""

from __future__ import annotations

import json

import pytest

from alttabber.core import cli
from alttabber.core.config import ConfigError, load_config, save_config


def test_config_schema_newer_is_rejected(tmp_path, monkeypatch, capsys) -> None:
    path = tmp_path / "config.toml"
    path.write_text("schema_version = 2\n")
    with pytest.raises(ConfigError, match="newer than supported"):
        load_config(path)
    rc = cli.main(["--list", "modes", "--config", str(path)])
    assert rc == 2
    assert "schema_version 2" in capsys.readouterr().err


def test_config_modes_roundtrip_and_schema_saved(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
schema_version = 1

[modes.hello]
command = ["python3", "/tmp/hello.py"]

[modes.quick]
command = "beancount-mode --flag"
"""
    )
    cfg = load_config(path)
    assert cfg.schema_version == 1
    assert cfg.modes["hello"].command == ["python3", "/tmp/hello.py"]
    assert cfg.modes["quick"].command == ["beancount-mode", "--flag"]
    save_config(cfg, path)
    reloaded = load_config(path)
    assert reloaded.schema_version == 1
    assert {k: v.command for k, v in reloaded.modes.items()} == {
        "hello": ["python3", "/tmp/hello.py"],
        "quick": ["beancount-mode", "--flag"],
    }


def test_config_without_schema_version_defaults_to_one(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[palette]\nmax_results = 7\n")
    cfg = load_config(path)
    assert cfg.schema_version == 1
    assert cfg.palette.max_results == 7


def test_cli_list_modes_text_and_jsonl(tmp_path, capsys) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[modes.hello]\ncommand = ["python3", "hi.py"]\n')
    assert cli.main(["--list", "modes", "--config", str(path)]) == 0
    assert capsys.readouterr().out.strip() == "hello\tpython3 hi.py"
    assert (
        cli.main(
            ["--list", "modes", "--format", "jsonl", "--config", str(path)]
        )
        == 0
    )
    record = json.loads(capsys.readouterr().out)
    assert record == {
        "kind": "mode_def",
        "name": "hello",
        "command": ["python3", "hi.py"],
    }
