from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ytp import cli
from ytp.archive import Archive
from ytp.config import Settings
from ytp.service import Application


@pytest.fixture
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("YTP_CONFIG", raising=False)
    monkeypatch.setenv("YTP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config-home"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize("content", [None, "[engine\n", '[engine]\nprovider="invalid"'])
@pytest.mark.parametrize("selection", ["flag", "environment", "default"])
def test_config_path_remains_available_for_missing_or_invalid_config(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    content: str | None,
    selection: str,
) -> None:
    path = environment / "config-home/ytp/config.toml"
    if content is not None:
        path.parent.mkdir(parents=True)
        path.write_text(content)
    if selection == "environment":
        monkeypatch.setenv("YTP_CONFIG", str(path))
    arguments = ["--config", str(path)] if selection == "flag" else []

    def forbidden(*args, **kwargs):
        pytest.fail("Locating the configuration must not construct an application")

    monkeypatch.setattr(cli, "Application", forbidden)
    assert cli.main([*arguments, "config", "path", "--json"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == {"schema_version": 1, "result": str(path.resolve())}
    assert output.err == ""
    assert not (environment / "data").exists()
    if content is None:
        assert not path.exists()
    else:
        assert path.read_text() == content


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["get", "--json"], "required: source"),
        (["get", "https://example.test/item", "--recipe", "wrong", "--json"], "invalid choice"),
        (["--json", "get", "https://example.test/item", "--limit", "zero"], "positive integer"),
        (["--json", "doctor", "--wrong-option"], "unrecognized arguments"),
        (["engine", "pin", "--json"], "required: version"),
        (["auth", "set", "fixture", "--json"], "required"),
        (["status", "--json", "--", "--format", "best"], "arguments after --"),
    ],
)
def test_json_usage_errors_are_one_document_without_application_state(
    environment: Path, arguments: list[str], message: str
) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "ytp", *arguments],
        cwd=environment,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == 1
    assert message in payload["error"]
    assert len(result.stdout.splitlines()) == 1
    assert not result.stderr
    assert not (environment / "data").exists()


def test_native_json_flag_does_not_enable_wrapper_json_errors(environment: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "ytp", "status", "--", "--json"],
        cwd=environment,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert not result.stdout
    assert "arguments after --" in result.stderr
    assert "usage:" in result.stderr
    assert not (environment / "data").exists()


@pytest.mark.parametrize("option", ["--help", "--version"])
def test_json_mode_preserves_explicit_help_and_version_text(environment: Path, option: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "ytp", "--json", option],
        cwd=environment,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0
    assert "ytp" in result.stdout
    assert not result.stdout.startswith("{")
    assert not result.stderr
    assert not (environment / "data").exists()


def test_json_interruption_keeps_a_machine_readable_error_and_signal_exit(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(
        cli, "Application", lambda *args, **kwargs: SimpleNamespace(get=interrupted)
    )
    assert cli.main(["get", "https://example.test/item", "--json"]) == 130
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert payload["schema_version"] == 1
    assert "Interrupted" in payload["error"]
    assert not output.err


@pytest.mark.parametrize("damage", ["lock_directory", "corrupt_database"])
def test_retry_all_reports_damaged_archive_and_keeps_later_healthy_plan(
    environment: Path,
    capsys: pytest.CaptureFixture[str],
    damage: str,
) -> None:
    bad = Archive.create(environment / "bad", "https://example.test/bad", "video")
    good = Archive.create(environment / "good", "https://example.test/good", "video")
    app = Application(Settings(environment / "unused.toml", environment / "data"))
    app._register(bad)
    app._register(good)
    if damage == "lock_directory":
        lock = bad.meta / "archive.lock"
        lock.unlink(missing_ok=True)
        lock.mkdir()
    else:
        bad.database_path.write_bytes(b"not a database")
    preserved = bad.database_path.read_bytes()
    assert cli.main(["retry", "--all", "--plan", "--json"]) == 1
    output = capsys.readouterr()
    outcomes = json.loads(output.out)["result"]
    assert outcomes[0]["archive"] == str(bad.root)
    assert outcomes[0]["failed"] == 1
    assert outcomes[0]["error"]
    assert outcomes[1]["archive"] == str(good.root)
    assert outcomes[1]["plan"] is True
    assert outcomes[1]["known_work"] == []
    assert bad.database_path.read_bytes() == preserved
    assert not (environment / "data/engine").exists()
    assert not output.err


@pytest.mark.parametrize("command", ["sync", "retry"])
def test_all_archive_os_errors_are_redacted_and_do_not_stop_later_work(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    paths = [environment / "bad", environment / "good"]
    calls = []

    def sync(path, **kwargs):
        calls.append(path)
        if path == paths[0]:
            raise OSError("Cannot read file token=fixture-secret\x1b[31m")
        return {"archive": str(path), "planned": 0, "succeeded": 0, "failed": 0, "deferred": 0}

    monkeypatch.setattr(
        cli,
        "Application",
        lambda *args, **kwargs: SimpleNamespace(
            registered_archives=lambda: paths,
            sync=sync,
            circuit=SimpleNamespace(reason=None),
        ),
    )
    assert cli.main([command, "--all", "--json"]) == 1
    output = capsys.readouterr()
    outcomes = json.loads(output.out)["result"]
    assert calls == paths
    assert outcomes[0]["failed"] == 1
    assert "fixture-secret" not in outcomes[0]["error"]
    assert "\x1b" not in outcomes[0]["error"]
    assert outcomes[1]["failed"] == 0


def test_all_archive_does_not_suppress_unexpected_programming_errors(
    environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_sync(*args, **kwargs):
        raise RuntimeError("unexpected implementation failure")

    monkeypatch.setattr(
        cli,
        "Application",
        lambda *args, **kwargs: SimpleNamespace(
            registered_archives=lambda: [environment],
            sync=broken_sync,
            circuit=SimpleNamespace(reason=None),
        ),
    )
    with pytest.raises(RuntimeError, match="unexpected implementation failure"):
        cli.main(["sync", "--all", "--json"])


def test_status_all_redacts_per_archive_os_error(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def inaccessible_archive(path):
        raise OSError("Cannot read file token=fixture-secret\x1b[31m")

    monkeypatch.setattr(
        cli,
        "Application",
        lambda *args, **kwargs: SimpleNamespace(registered_archives=lambda: [environment]),
    )
    monkeypatch.setattr(cli.Archive, "open", inaccessible_archive)
    assert cli.main(["status", "--all", "--json"]) == 1
    outcome = json.loads(capsys.readouterr().out)["result"][0]
    assert "Cannot read file" in outcome["error"]
    assert "fixture-secret" not in outcome["error"]
    assert "\x1b" not in outcome["error"]
