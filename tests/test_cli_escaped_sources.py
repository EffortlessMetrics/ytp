from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from ytp import cli
from ytp.runner import Discovery


@pytest.fixture
def environment(tmp_path, monkeypatch):
    monkeypatch.delenv("YTP_CONFIG", raising=False)
    monkeypatch.setenv("YTP_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config-home"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def calls(monkeypatch):
    captured = []

    def method(name):
        def call(source, **options):
            captured.append((name, source, options))
            return {"command": name, "planned": 0, "succeeded": 0, "failed": 0, "deferred": 0}

        return call

    def inspect(source, kind, auth):
        captured.append(("inspect", source, {"kind": kind, "auth": auth}))
        return Discovery(source_url=source, source_kind=kind)

    manager = SimpleNamespace(
        resolve=lambda: SimpleNamespace(command=("controlled-yt-dlp",)),
        maybe_update_background=lambda: False,
    )
    monkeypatch.setattr(
        cli,
        "Application",
        lambda *a, **k: SimpleNamespace(
            acquire=method("acquire"),
            get=method("get"),
            archive=method("archive"),
            inspect=inspect,
            sync=method("sync"),
            manager=manager,
            circuit=SimpleNamespace(reason=None),
        ),
    )
    return captured


@pytest.mark.parametrize("command", [None, "get", "archive", "inspect"])
@pytest.mark.parametrize("source", ["-abcdefghij", "youtube.com/@fixture", "youtu.be/abcdefghijk"])
def test_separator_can_escape_a_missing_source(environment, calls, command, source):
    prefix = [command] if command else []
    assert cli.main([*prefix, "--json", "--", source]) == 0
    name, received, _ = calls[0]
    assert name == (command or "acquire")
    assert received == source


@pytest.mark.parametrize("command", [None, "get", "archive", "inspect"])
def test_command_names_used_as_option_values_do_not_hide_an_escaped_source(
    environment, calls, command
):
    (environment / "archive").write_text("schema_version = 1\n")
    prefix = [command] if command else []
    assert cli.main(["--config", "archive", *prefix, "--auth", "get", "--", "-abcdefghij"]) == 0
    name, source, options = calls[0]
    assert name == (command or "acquire")
    assert source == "-abcdefghij"
    assert options["auth"] == "get"


@pytest.mark.parametrize("command", [None, "get", "archive"])
def test_escaped_source_can_be_followed_by_managed_native_options(environment, calls, command):
    prefix = [command] if command else []
    assert cli.main([*prefix, "--recipe", "mp3", "--", "-abcdefghij", "--format", "best"]) == 0
    assert calls[0][1] == "-abcdefghij"
    assert calls[0][2]["recipe"] == "mp3"
    assert calls[0][2]["extra_args"] == ("--format", "best")


@pytest.mark.parametrize("command", [None, "get", "archive"])
def test_existing_source_keeps_all_following_native_arguments(environment, calls, command):
    prefix = [command] if command else []
    source = "youtube.com/@fixture"
    native = ["--format", "best", "--sub-langs", "en.*"]
    assert cli.main([*prefix, source, "--", *native]) == 0
    assert calls[0][1] == source
    assert calls[0][2]["extra_args"] == tuple(native)


@pytest.mark.parametrize("native", [["--format", "best"], ["-f", "best"], ["--no-verify"]])
def test_no_source_native_options_are_not_promoted_to_a_source(environment, calls, native):
    assert cli.main(["--", *native]) == 0
    assert calls[0][0:2] == ("acquire", None)
    assert calls[0][2]["extra_args"] == tuple(native)


@pytest.mark.parametrize("command", ["sync", "retry"])
def test_explicit_archive_path_preserves_native_arguments(environment, calls, command):
    path = environment / "another archive"
    assert cli.main([command, str(path), "--", "--format", "best"]) == 0
    assert calls[0][0:2] == ("sync", path)
    assert calls[0][2]["extra_args"] == ("--format", "best")
    assert calls[0][2]["discover"] is (command == "sync")


@pytest.mark.parametrize(
    "native", [["-abcdefghij"], ["youtube.com/@fixture"], ["--format", "best"]]
)
def test_raw_run_keeps_its_entire_argument_vector(environment, calls, monkeypatch, native):
    commands = []
    monkeypatch.setattr(cli, "run_raw", lambda command: commands.append(command) or 0)
    assert cli.main(["run", "--", *native]) == 0
    assert commands == [["controlled-yt-dlp", "--ignore-config", *native]]
    assert calls == []


@pytest.mark.parametrize("source", ["-abcdefghij", "--no-verify"])
def test_unescaped_option_like_tokens_fail_before_application_construction(
    environment, monkeypatch, source
):
    def forbidden(*args, **kwargs):
        pytest.fail("an unescaped option-like token must not start acquisition")

    monkeypatch.setattr(cli, "Application", forbidden)
    with pytest.raises(SystemExit) as result:
        cli.main([source])
    assert result.value.code == 2


def test_long_native_option_typo_is_rejected_instead_of_downloading_a_video(
    environment, monkeypatch, capsys
):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid managed arguments must fail before engine installation")

    monkeypatch.setattr("ytp.engine.EngineManager.resolve", forbidden)
    assert cli.main(["--json", "--", "--no-verify"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert "--no-verify" in result["error"]
    assert not (environment / "state").exists()
