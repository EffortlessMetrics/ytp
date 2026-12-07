from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ytp import cli
from ytp.archive import Archive


@pytest.fixture
def environment(tmp_path, monkeypatch):
    monkeypatch.delenv("YTP_CONFIG", raising=False)
    monkeypatch.setenv("YTP_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config-home"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def capture_application(monkeypatch):
    calls = []

    def method(name):
        def call(*args, **kwargs):
            calls.append((name, args, kwargs))
            return {"command": name, "planned": 0, "succeeded": 0, "failed": 0, "deferred": 0}

        return call

    monkeypatch.setattr(
        cli,
        "Application",
        lambda *a, **k: SimpleNamespace(
            acquire=method("acquire"),
            get=method("get"),
            archive=method("archive"),
            sync=method("sync"),
            circuit=SimpleNamespace(reason=None),
        ),
    )
    return calls


@pytest.mark.parametrize(
    "source",
    [
        "https://www.youtube.com/watch?v=abcdefghijk",
        "https://www.youtube.com/@channel",
        "@channel",
        "youtube.com/@channel",
        "abcdefghijk",
        "https://example.test/video.mp4",
    ],
)
def test_bare_source_uses_automatic_workflow(environment, monkeypatch, capsys, source):
    calls = capture_application(monkeypatch)
    assert cli.main([source, "--json"]) == 0
    assert calls[0][0:2] == ("acquire", (source,))
    assert calls[0][2]["retry"] is True
    assert calls[0][2]["to"] is None
    assert json.loads(capsys.readouterr().out)["result"]["command"] == "acquire"


@pytest.mark.parametrize("options_first", [True, False])
def test_options_on_either_side_of_source_preserve_values(environment, monkeypatch, options_first):
    calls = capture_application(monkeypatch)
    # These values are also command names and must not select an explicit command.
    config = environment / "get"
    config.write_text("schema_version = 1\n")
    options = [
        "--config",
        str(config),
        "--data-dir",
        str(environment / "retry"),
        "--to",
        "archive",
        "--recipe",
        "mp3",
        "--as",
        "playlist",
        "--no-retry",
    ]
    source = "https://www.youtube.com/watch?v=abcdefghijk&list=PLfixture"
    arguments = options + [source] if options_first else [source] + options
    assert cli.main([*arguments, "--", "--format", "best"]) == 0
    name, positional, selected = calls[0]
    assert name == "acquire" and positional == (source,)
    assert selected["to"] == Path("archive")
    assert selected["recipe"] == "mp3" and selected["kind"] == "playlist"
    assert selected["retry"] is False
    assert selected["extra_args"] == ("--format", "best")


def test_equals_options_before_source_are_accepted(environment, monkeypatch):
    calls = capture_application(monkeypatch)
    assert cli.main(["--to=archive", "--recipe=audio", "@channel"]) == 0
    assert calls[0][2]["to"] == Path("archive")
    assert calls[0][2]["recipe"] == "audio"


@pytest.mark.parametrize("arguments", [[], ["--json"], ["--recipe", "audio", "--plan"]])
def test_no_source_inside_archive_continues_saved_intent(environment, monkeypatch, arguments):
    Archive.create(environment, "https://www.youtube.com/@channel", "channel")
    calls = capture_application(monkeypatch)
    assert cli.main(arguments) == 0
    assert calls[0][0:2] == ("acquire", (None,))
    assert calls[0][2]["retry"] is True


def test_no_arguments_outside_archive_show_help_without_state(environment, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("no-source help must not construct an application")

    monkeypatch.setattr(cli, "Application", forbidden)
    assert cli.main([]) == 0
    assert "ytp URL" in capsys.readouterr().out
    assert not (environment / "state").exists()
    assert not (environment / ".ytp").exists()


def test_primary_help_explains_normal_url_controls(environment, capsys):
    with pytest.raises(SystemExit) as result:
        cli.main(["--help"])
    assert result.value.code == 0
    output = capsys.readouterr().out
    for option in ("--to", "--recipe", "--as", "--plan", "--repair", "--no-retry"):
        assert option in output
    assert "ytp COMMAND --help" in output


@pytest.mark.parametrize("command", ["archive", "sync", "retry"])
@pytest.mark.parametrize("no_retry", [False, True])
def test_explicit_archive_commands_share_default_retry_policy(
    environment, monkeypatch, command, no_retry
):
    calls = capture_application(monkeypatch)
    arguments = [command]
    if command == "archive":
        arguments.append("@channel")
    if no_retry:
        arguments.append("--no-retry")
    assert cli.main(arguments) == 0
    assert calls[0][2]["retry"] is not no_retry
    if command == "retry":
        assert calls[0][2]["discover"] is False


def test_explicit_get_keeps_one_off_control(environment, monkeypatch):
    calls = capture_application(monkeypatch)
    assert cli.main(["get", "@channel", "--to", "downloads"]) == 0
    assert calls[0][0] == "get"
    assert "retry" not in calls[0][2]


def test_same_bare_command_accepts_explicit_repair(environment, monkeypatch):
    calls = capture_application(monkeypatch)
    assert cli.main(["@channel", "--repair"]) == 0
    assert calls[0][0] == "acquire" and calls[0][2]["repair"] is True
