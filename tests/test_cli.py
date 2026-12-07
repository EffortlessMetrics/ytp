from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ytp import cli
from ytp.archive import Archive
from ytp.engine import Engine


@pytest.fixture
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("YTP_CONFIG", raising=False)
    monkeypatch.setenv("YTP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config-home"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    "args", [["--help"], ["--version"], ["engine", "--help"], ["get", "--help"]]
)
def test_help_and_version_do_not_construct_application(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
) -> None:
    def forbidden(*args, **kwargs):
        pytest.fail("help must not construct the application")

    monkeypatch.setattr(cli, "Application", forbidden)
    with pytest.raises(SystemExit) as exit:
        cli.main(args)
    assert exit.value.code == 0
    assert not (environment / "data").exists()


@pytest.mark.parametrize(
    "args",
    [
        ["--json", "--offline", "engine", "status"],
        ["engine", "--json", "--offline", "status"],
        ["engine", "status", "--json", "--offline"],
        ["config", "show", "--json", "--offline"],
        ["auth", "list", "--json", "--offline"],
        ["doctor", "--json", "--offline"],
    ],
)
def test_read_only_commands_never_install_engine(
    environment: Path,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
) -> None:
    assert cli.main(args) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["schema_version"] == 1
    assert not (environment / "data").exists()


def test_status_survives_broken_engine_policy(
    environment: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    archive = Archive.create(environment / "archive", "https://example.test/item", "video")
    policy = environment / "data/engine/policy.json"
    policy.parent.mkdir(parents=True)
    policy.write_text("broken")
    assert cli.main(["status", str(archive.root), "--json", "--offline"]) == 0
    assert json.loads(capsys.readouterr().out)["result"]["items"] == 0


def test_explicit_missing_config_can_be_initialized_once(
    environment: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = environment / "nested/config.toml"
    args = ["--config", str(path), "config", "init", "--json"]
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["result"]["created"]
    assert cli.main(args) == 2
    assert "already exists" in json.loads(capsys.readouterr().out)["error"]


def test_invalid_config_returns_json_error_not_traceback(
    environment: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = environment / "config.toml"
    path.write_text("[engine]\nprovider=[]")
    assert cli.main(["--config", str(path), "doctor", "--json"]) == 2
    output = capsys.readouterr()
    assert "engine.provider" in json.loads(output.out)["error"]
    assert not output.err


def test_progress_stays_on_stderr_and_json_is_one_document(
    environment: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = {}

    def application(settings, **kwargs):
        observed.update(kwargs)

        def get(source, **options):
            observed["options"] = options
            kwargs["progress"]("\x1b[31mDownloading token=secret\x1b[0m")
            return {"planned": 1, "succeeded": 1, "failed": 0, "deferred": 0}

        return SimpleNamespace(get=get)

    monkeypatch.setattr(cli, "Application", application)
    assert (
        cli.main(["--no-history", "get", "https://example.test/item", "--json", "--", "-f", "ba"])
        == 0
    )
    output = capsys.readouterr()
    assert len(output.out.splitlines()) == 1
    assert json.loads(output.out)["result"]["succeeded"] == 1
    assert "Downloading" in output.err and "secret" not in output.err and "\x1b" not in output.err
    assert observed["history"] is False
    assert observed["options"]["extra_args"] == ("-f", "ba")


def test_partial_plan_returns_failure_exit_code(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli,
        "Application",
        lambda *a, **k: SimpleNamespace(
            get=lambda *a, **k: {"plan": True, "discovery": {"complete": False}}
        ),
    )
    assert cli.main(["get", "https://example.test/item", "--plan", "--json"]) == 1


def test_raw_argument_vector_is_preserved(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = environment / "native config.txt"
    native.write_text("--no-playlist\n")
    engine = Engine((sys.executable, "-m", "yt_dlp"), "2026.12.6", "fake", "system")
    manager = SimpleNamespace(resolve=lambda: engine, maybe_update_background=lambda: False)
    monkeypatch.setattr(cli, "Application", lambda *a, **k: SimpleNamespace(manager=manager))
    commands = []
    monkeypatch.setattr(cli, "run_raw", lambda command: commands.append(command) or 17)
    assert (
        cli.main(
            [
                "run",
                "--native-config",
                str(native),
                "--",
                "--output",
                "a b; $(literal).mp4",
                "https://example.test/?x=1&y=2",
            ]
        )
        == 17
    )
    assert commands[0] == [
        *engine.command,
        "--ignore-config",
        "--config-locations",
        str(native),
        "--output",
        "a b; $(literal).mp4",
        "https://example.test/?x=1&y=2",
    ]


def test_invalid_raw_config_is_rejected_before_engine_install(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Application:
        @property
        def manager(self):
            pytest.fail("invalid input must fail before resolving engine")

    monkeypatch.setattr(cli, "Application", lambda *a, **k: Application())
    assert cli.main(["run", "--native-config", "missing", "--", "--help"]) == 2


@pytest.mark.parametrize(
    "args", [["run", "--offline", "--", "--help"], ["run", "--json", "--", "--help"]]
)
def test_raw_run_rejects_incompatible_wrapper_modes(environment: Path, args: list[str]) -> None:
    assert cli.main(args) == 2
    assert not (environment / "data").exists()


def test_engine_pin_and_rollback_use_policy_aware_manager_methods(
    environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    engine = Engine(("yt-dlp",), "2026.12.6", "fake", "managed")
    manager = SimpleNamespace(
        pin_version=lambda version: calls.append(("pin", version)) or engine,
        rollback=lambda: calls.append(("rollback",)) or engine,
    )
    monkeypatch.setattr(cli, "Application", lambda *a, **k: SimpleNamespace(manager=manager))
    assert cli.main(["engine", "pin", "2026.12.6", "--json"]) == 0
    assert cli.main(["engine", "rollback", "--offline", "--json"]) == 0
    assert calls == [("pin", "2026.12.6"), ("rollback",)]


def test_cli_disallows_option_abbreviations(environment: Path) -> None:
    with pytest.raises(SystemExit) as exit:
        cli.main(["get", "https://example.test/item", "--rec", "mp3"])
    assert exit.value.code == 2


def test_status_all_reports_missing_archive_without_hiding_healthy_archive(
    environment: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = Archive.create(environment / "good", "https://example.test/item", "video")
    monkeypatch.setattr(
        cli,
        "Application",
        lambda *a, **k: SimpleNamespace(
            registered_archives=lambda: [environment / "missing", good.root]
        ),
    )
    assert cli.main(["status", "--all", "--offline", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)["result"]
    assert "error" in result[0]
    assert result[1]["items"] == 0
