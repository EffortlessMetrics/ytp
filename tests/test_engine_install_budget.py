"""Installer validation shares the installation budget and preserves selection."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from ytp import engine as engine_module
from ytp.common import atomic_json, read_json
from ytp.engine import EngineError, EngineManager


@pytest.mark.parametrize(
    "budget, venv_time, pip_time, expected_steps",
    [
        pytest.param(1.0, 0.25, 0.5, ["venv", "pip", "metadata", "help"], id="probe-times-out"),
        pytest.param(1.0, 0.25, 0.75, ["venv", "pip"], id="budget-exhausted"),
        pytest.param(1.0, 0.99, 0.05, ["venv"], id="too-late-for-uv"),
        pytest.param(1.0, 0.25, 0.74, ["venv", "pip"], id="too-late-for-probe"),
        pytest.param(3.0, 0.25, 0.5, None, id="successful-install"),
    ],
)
def test_install_validation_uses_remaining_budget(
    tmp_path, monkeypatch, budget, venv_time, pip_time, expected_steps
):
    home = tmp_path / "engine"
    manager = EngineManager(home)
    previous = "a" * 32
    directory = manager._generation_dir(previous)
    python_relative = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    python = directory / python_relative
    python.parent.mkdir(parents=True)
    python.touch()
    (directory / "deno").touch()
    atomic_json(
        directory / "ready.json",
        {
            "schema": 1,
            "generation": previous,
            "version": "2026.11.1",
            "deno_relative_path": "deno",
        },
    )
    atomic_json(
        manager.state_path,
        {
            "schema": 2,
            "revision": 4,
            "current": previous,
            "policy": {"pin": "2026.11.1", "channel": "nightly"},
        },
    )
    before = manager.status()
    clock = [0.0]
    calls = []
    candidate = None
    monkeypatch.setattr(engine_module, "_UPDATE_TIMEOUT", budget)
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: clock[0])

    def capture(command, *, timeout, **_kwargs):
        nonlocal candidate
        if "venv" in command:
            step, duration, output = "venv", venv_time, ""
            candidate = Path(command[-1])
            executable = candidate / python_relative
            executable.parent.mkdir(parents=True)
            executable.touch()
            (candidate / "deno").touch()
        elif "pip" in command:
            step, duration, output = "pip", pip_time, ""
        elif "-c" in command:
            step, duration = "metadata", 0.125
            output = json.dumps(
                {
                    "version": "2026.12.6",
                    "deno": str(candidate / "deno"),
                    "base_prefix": str(home / "python" / "fixture"),
                    "python": "3.15.2",
                    "packages": {"yt-dlp": "2026.12.6", "deno": "2.9.9"},
                }
            )
        elif "--help" in command:
            step, duration, output = "help", 0.5, "\n".join(engine_module._REQUIRED_OPTIONS)
        elif Path(command[0]).name == "deno":
            step, duration, output = "deno", 0.125, "deno 2.9.9"
        else:
            step, duration = "version", 0.125
            output = "2026.11.1" if previous in command[0] else "2026.12.6"
        calls.append((step, timeout))
        if duration > timeout:
            clock[0] += timeout
            raise subprocess.TimeoutExpired(command, timeout)
        clock[0] += duration
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    monkeypatch.setattr(engine_module, "run_capture", capture)
    if expected_steps is not None:
        with pytest.raises(EngineError, match="time budget|timed out"):
            manager.pin_version("2026.12.6")
        after = manager.status()
        for field in ("revision", "current", "previous", "channel", "pin", "policy"):
            assert after.get(field) == before.get(field)
        assert candidate is not None and not candidate.exists()
        assert manager._deadline is None
        assert clock[0] <= budget
        assert [step for step, _ in calls] == expected_steps
        fresh = EngineManager(home)
        assert fresh.pin == "2026.11.1"
        assert fresh.resolve(offline=True).generation == previous
    else:
        installed = manager.pin_version("2026.12.6")
        assert installed.generation != previous
        assert read_json(manager.state_path)["current"] == installed.generation
        assert manager._deadline is None
        fresh = EngineManager(home)
        assert fresh.pin == installed.version == "2026.12.6"
        assert fresh.resolve(offline=True) == installed
