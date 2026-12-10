"""Human summaries explain readiness and intent without changing JSON receipts."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_engine import CandidateInstaller

from ytp import cli
from ytp import engine as engine_module
from ytp.common import read_json
from ytp.dependencies import ToolCheck
from ytp.engine import EngineManager


@pytest.fixture
def options(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("")
    return ["--config", str(config), "--data-dir", str(tmp_path / "data")]


def no_media_tools():
    return {
        name: ToolCheck(name, None, False, error=f"{name} was not found on PATH")
        for name in ("ffmpeg", "ffprobe")
    }


def test_doctor_explains_fresh_setup_and_module_installer_without_path(
    tmp_path, options, monkeypatch, capsys
):
    monkeypatch.setattr(cli, "media_tools", lambda *args, **kwargs: no_media_tools())
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: SimpleNamespace())

    assert cli.main(["doctor", *options, "--offline"]) == 0
    human = capsys.readouterr()
    assert "Engine: not installed yet." in human.out
    assert "FFmpeg: unavailable" in human.out
    assert "merge streams, remux containers, or convert audio" in human.out
    assert "ffprobe: unavailable" in human.out
    assert "Installer: uv is available in YTP's Python environment." in human.out
    assert "first download" in human.out and "ytp engine install" in human.out
    assert '"revision"' not in human.out and not human.out.startswith("{")
    assert not human.err
    assert not (tmp_path / "data").exists()

    assert cli.main(["doctor", *options, "--offline", "--json"]) == 0
    machine = capsys.readouterr()
    assert len(machine.out.splitlines()) == 1
    result = json.loads(machine.out)["result"]
    assert result["uv"] is None
    assert result["uv_module_available"] is True
    assert result["engine"]["health"]["status"] == "uninstalled"
    assert result["dependencies"]["ffmpeg"]["available"] is False
    assert not machine.err


def test_doctor_reports_unusable_selection_as_error_without_installing(
    tmp_path, options, monkeypatch, capsys
):
    config = Path(options[1])
    config.write_text('[engine]\nprovider="system"\nexecutable="fixture-missing-yt-dlp"')
    monkeypatch.setattr(cli, "media_tools", lambda *args, **kwargs: no_media_tools())
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)

    assert cli.main(["doctor", *options, "--offline"]) == 1

    output = capsys.readouterr()
    assert "Engine: unavailable." in output.out
    assert "fixture-missing-yt-dlp" in output.out
    assert not output.err
    assert not (tmp_path / "data").exists()


def test_engine_status_is_passive_and_explains_pin_and_previous_selection(
    tmp_path, options, monkeypatch, capsys
):
    manager = CandidateInstaller(tmp_path / "data" / "engine")
    manager.update(version="2026.11.1")
    manager.pin_version("2026.12.6")
    before = manager.state_path.read_bytes()

    def no_probe(*args, **kwargs):
        pytest.fail("passive engine status must not execute a command")

    monkeypatch.setattr(engine_module, "run_capture", no_probe)
    assert cli.main(["engine", "status", *options, "--offline"]) == 0

    output = capsys.readouterr()
    assert "Current engine: managed yt-dlp 2026.12.6." in output.out
    assert "Previous selection: yt-dlp 2026.11.1." in output.out
    assert "Pin: 2026.12.6" in output.out
    assert "Automatic updates: paused by the pin." in output.out
    assert "health is not checked here" in output.out
    assert "ytp doctor" in output.out
    assert not output.err
    assert manager.state_path.read_bytes() == before


def test_engine_help_explains_action_consequences_without_application(monkeypatch, capsys):
    def no_application(*args, **kwargs):
        pytest.fail("help must not load settings or an engine")

    monkeypatch.setattr(cli, "Application", no_application)
    for arguments, expected in (
        (["engine", "--help"], "update the ytpx package"),
        (["engine", "install", "--help"], "reuse a usable selected generation"),
        (["engine", "rollback", "--help"], "pin its version"),
        (["engine", "channel", "--help"], "does not update immediately"),
    ):
        with pytest.raises(SystemExit) as exit:
            cli.main(arguments)
        assert exit.value.code == 0
        assert expected in capsys.readouterr().out


def simulate_installer(monkeypatch, *, fail_packages=False):
    """Exercise real build, readiness, and pointer commits with a local installer fixture."""
    candidate = None
    version = "2026.12.6"
    calls = []

    def capture(command, **kwargs):
        nonlocal candidate, version
        if "venv" in command:
            calls.append("runtime")
            candidate = Path(command[-1])
            python = candidate / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            python.parent.mkdir(parents=True)
            python.touch()
            (candidate / "deno").touch()
            output = ""
        elif "pip" in command:
            calls.append("packages")
            if fail_packages:
                return subprocess.CompletedProcess(
                    command, 1, stdout="", stderr="Installer fixture failed token=fixture_secret"
                )
            for argument in command:
                if argument.startswith("yt-dlp[default]=="):
                    version = argument.partition("==")[2]
            output = ""
        elif "-c" in command:
            calls.append("validation")
            output = json.dumps(
                {
                    "version": version,
                    "deno": str(candidate / "deno"),
                    "base_prefix": str(candidate.parent.parent / "python" / "fixture"),
                    "python": "3.15.2",
                    "packages": {"yt-dlp": version, "deno": "2.9.9"},
                }
            )
        elif "--help" in command:
            output = "\n".join(engine_module._REQUIRED_OPTIONS)
        elif Path(command[0]).name == "deno":
            output = "deno 2.9.9"
        else:
            output = version
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    monkeypatch.setattr(engine_module, "run_capture", capture)
    return calls


def test_install_reports_phases_on_stderr_and_keeps_json_stdout_clean(
    tmp_path, options, monkeypatch, capsys
):
    calls = simulate_installer(monkeypatch)

    assert cli.main(["engine", "install", *options, "--json"]) == 0

    output = capsys.readouterr()
    assert len(output.out.splitlines()) == 1
    selected = json.loads(output.out)["result"]
    assert calls == ["runtime", "packages", "validation"]
    assert output.err.splitlines() == [
        "Preparing Python 3.15 for the managed download engine...",
        "Installing yt-dlp, JavaScript support, and Deno...",
        "Checking the new download engine...",
        "Managed download engine ready: yt-dlp 2026.12.6.",
    ]
    state = read_json(tmp_path / "data" / "engine" / "state.json")
    assert state["current"] == selected["generation"]

    assert cli.main(["engine", "install", *options, "--json"]) == 0
    reused = capsys.readouterr()
    assert json.loads(reused.out)["result"] == selected
    assert not reused.err
    assert calls == ["runtime", "packages", "validation"]


def test_failed_install_never_reports_ready_or_leaks_installer_secret(options, monkeypatch, capsys):
    simulate_installer(monkeypatch, fail_packages=True)

    assert cli.main(["engine", "install", *options, "--json"]) == 2

    output = capsys.readouterr()
    assert len(output.out.splitlines()) == 1
    assert "Installer fixture failed" in json.loads(output.out)["error"]
    assert "Installing yt-dlp" in output.err
    assert "ready" not in output.err.lower()
    assert "fixture_secret" not in output.out + output.err


def test_background_install_is_silent_and_foreground_progress_resumes(tmp_path, monkeypatch):
    simulate_installer(monkeypatch)
    messages = []
    manager = EngineManager(tmp_path / "engine", progress=messages.append, update_interval=0)
    manager.update()
    messages.clear()
    monkeypatch.setattr(manager, "_latest_version", lambda: "2026.12.7")

    manager.background_update()

    assert not messages
    assert manager.resolve(offline=True).version == "2026.12.7"
    manager.update(version="2026.12.8")
    assert messages[-1] == "Managed download engine ready: yt-dlp 2026.12.8."


def test_plan_reports_projected_selection_and_limits_detail_without_truncating_json(capsys):
    items = [
        {
            "id": f"item-{index}",
            "title": f"Recording {index}",
            "output_stem": f"audio/recording-{index}",
            "output_bound": index > 0,
            "repair_needed": index == 1,
        }
        for index in range(21)
    ]
    items[0]["live_status"] = "is_live"
    result = {
        "plan": True,
        "archive": "/fixture/archive",
        "destination": "/fixture/archive",
        "recipe": "audio",
        "variant": "audio@fixture",
        "default_recipe": "original",
        "projected_work": items,
        "known_work": items[:1],
        "projection_warnings": [],
        "discovery": {"items": items, "complete": True, "errors": []},
    }

    cli._print_result(result, False)

    output = capsys.readouterr().out
    assert "Selected items: 21" in output
    assert "Selected recipe: audio" in output
    assert "Selected variant: audio@fixture" in output
    assert "Archive default recipe: original" in output
    assert "Showing 20 of 21 items; use --json for the full plan." in output
    assert "Recording 20" not in output
    assert "audio/recording-0 (provisional)" in output
    assert "live; deferred" in output
    assert "Recording 1 [item-1]; repair" in output
    assert output.count("/fixture/archive") == 1

    cli._print_result(result, True)
    machine = capsys.readouterr().out
    assert len(machine.splitlines()) == 1
    assert json.loads(machine)["result"] == result


def test_unresolved_projection_labels_saved_work_and_keeps_uncertainty_visible(capsys):
    result = {
        "plan": True,
        "projected_work": None,
        "known_work": [{"id": "stored", "title": "Previously observed"}],
        "projection_warnings": ["Initial adoption is pending; selection can change."],
        "discovery": {"items": [{"id": "new"}], "complete": True, "errors": []},
    }

    cli._print_result(result, False)

    output = capsys.readouterr().out
    assert "cannot be determined before adoption or repair recovery" in output
    assert "Stored work before recovery: 1" in output
    assert "Initial adoption is pending; selection can change." in output
    assert "Selected items:" not in output


def test_archive_status_shows_last_run_recipe_damage_and_unbound_items(capsys):
    result = {
        "archive": "/fixture/archive",
        "items": 4,
        "acquisitions": {"complete": 1, "failed": 1},
        "acquisitions_by_recipe": {"original": {"complete": 1}, "audio@fixture": {"failed": 1}},
        "default_recipe": "original",
        "unacquired": {"pending": 1, "deferred": 1},
        "missing": 1,
        "excluded": 0,
        "last_run": {
            "status": "stopped",
            "started_at": "2026-12-10T10:00:00+00:00",
            "finished_at": "2026-12-10T10:01:00+00:00",
            "summary": {
                "recipe": "audio",
                "variant": "audio@fixture",
                "planned": 1,
                "failed": 1,
                "stopped": "tls",
                "preparation_failures": [
                    {
                        "item_key": "youtube:unbound",
                        "recipe": "audio@fixture",
                        "error_category": "tls",
                        "error_message": "Metadata lookup failed token=fixture_secret",
                    }
                ],
                "preparation_failures_total": 24,
            },
        },
        "missing_items": [
            {
                "item_key": "youtube:fixture",
                "recipe": "original",
                "problems": ["size_mismatch"],
                "artifacts": [
                    {
                        "path": "recording.mkv",
                        "state": "size_mismatch",
                        "problems": ["size_mismatch"],
                    }
                ],
            }
        ],
        "failures": [
            {
                "item_key": "youtube:fixture",
                "recipe": "audio@fixture",
                "error_category": "tls",
                "error_message": "token=fixture_secret\x1b[31m",
            }
        ],
    }

    cli._print_result(result, False)

    output = capsys.readouterr().out
    assert "Archive default recipe: original" in output
    assert "audio@fixture: 1 failed" in output
    assert "Known items without an acquisition record: 1 pending; 1 deferred." in output
    assert "Last run: stopped" in output and "Recipe: audio" in output
    assert "Variant: audio@fixture" in output and "Stopped: tls." in output
    assert "Needs repair: youtube:fixture [original]" in output
    assert "recording.mkv: size_mismatch" in output
    assert output.count("size_mismatch") == 1
    assert "Preparation failed: youtube:unbound [audio@fixture]; tls" in output
    assert "Run 'ytp' from this archive to retry preparation" in output
    assert "Showing 1 of 24 preparation failures" in output
    assert "youtube:fixture [audio@fixture]: tls;" in output
    assert "fixture_secret" not in output and "\x1b" not in output


def test_archive_status_explains_unavailable_last_run_summary(capsys):
    cli._print_result(
        {
            "items": 0,
            "acquisitions": {},
            "missing": 0,
            "excluded": 0,
            "last_run": {
                "status": "complete",
                "started_at": "2026-12-10T10:00:00+00:00",
                "summary": {},
                "summary_error": "Saved run summary is invalid; current state is still available.",
            },
        },
        False,
    )

    output = capsys.readouterr().out
    assert "0 known items; acquisitions: none yet." in output
    assert "Saved run summary is invalid; current state is still available." in output
