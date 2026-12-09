"""Doctor reports selected engine failures without installing or repairing state."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ytp import cli


@pytest.fixture
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("YTP_CONFIG", raising=False)
    monkeypatch.setenv("YTP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config-home"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_doctor_missing_system_engine_fails_without_changing_configuration(
    environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = environment / "config.toml"
    missing = environment / "missing-yt-dlp"
    contents = f'[engine]\nprovider = "system"\nexecutable = {json.dumps(str(missing))}\n'
    config.write_text(contents, encoding="utf-8")
    args = ["--config", str(config), "--offline", "--json"]

    # Passive inventory can report a configured executable without claiming health.
    assert cli.main(["engine", "status", *args]) == 0
    assert json.loads(capsys.readouterr().out)["result"]["executable"] == str(missing)
    assert cli.main(["doctor", *args]) == 1
    output = capsys.readouterr()
    result = json.loads(output.out)["result"]
    assert len(output.out.splitlines()) == 1
    assert result["engine"]["health"]["status"] == "broken"
    assert "Cannot find" in result["engine"]["health"]["error"]
    assert not (environment / "data").exists()
    assert config.read_text(encoding="utf-8") == contents


def test_doctor_uninstalled_default_engine_is_informational(
    environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["doctor", "--offline", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["result"]
    assert result["engine"]["health"]["status"] == "uninstalled"
    assert any("first download" in note.lower() for note in result["notes"])
    assert not (environment / "data").exists()


def test_doctor_missing_explicit_pin_is_a_broken_selection(
    environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = environment / "config.toml"
    config.write_text('[engine]\npin = "2026.12.6"\n', encoding="utf-8")
    assert cli.main(["doctor", "--config", str(config), "--offline", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)["result"]
    assert result["engine"]["health"]["status"] == "broken"
    assert not (environment / "data").exists()


def test_policy_exclusion_is_visible_without_becoming_a_cli_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = {
        "planned": 4,
        "succeeded": 1,
        "failed": 0,
        "deferred": 0,
        "policy_excluded": 3,
    }
    assert cli._has_failure(result) is False
    cli._print_result(result, False)
    assert "3 excluded by policy" in capsys.readouterr().out
