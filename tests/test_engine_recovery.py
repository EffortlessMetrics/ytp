"""Configuration failures must not trigger unrelated managed installations."""

from __future__ import annotations

import os
import shutil

import pytest

from ytp.common import atomic_json
from ytp.engine import EngineError, EngineManager


@pytest.mark.parametrize("operation", ["resolve", "offline", "bootstrap", "update", "pin"])
@pytest.mark.parametrize("plugin_kind", ["missing", "file"])
def test_invalid_plugin_directory_fails_before_installation_or_state_changes(
    tmp_path, monkeypatch, operation, plugin_kind
):
    home = tmp_path / "engine"
    plugin = tmp_path / "plugins"
    if plugin_kind == "file":
        plugin.write_text("A plugin directory was expected here.")
    manager = EngineManager(home, plugins=(str(plugin),))
    if operation != "bootstrap":
        generation = "a" * 32
        directory = manager._generation_dir(generation)
        python = directory / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir(parents=True)
        python.touch()
        (directory / "deno").touch()
        atomic_json(
            directory / "ready.json",
            {
                "schema": 1,
                "generation": generation,
                "version": "2026.12.6",
                "deno_relative_path": "deno",
            },
        )
        atomic_json(manager.state_path, {"schema": 1, "current": generation})
    before = {
        path.relative_to(home): path.read_bytes() for path in home.rglob("*") if path.is_file()
    }
    installation_attempts = []

    def build(version, channel):
        installation_attempts.append((version, channel))
        raise EngineError("fixture stopped an unnecessary installation")

    monkeypatch.setattr(manager, "_build", build)
    with pytest.raises(EngineError, match="^Configured plugin directory does not exist:"):
        if operation in {"resolve", "offline", "bootstrap"}:
            manager.resolve(offline=operation == "offline")
        elif operation == "update":
            manager.update()
        else:
            manager.pin_version("2026.12.7")
    assert not installation_attempts
    after = {
        path.relative_to(home): path.read_bytes() for path in home.rglob("*") if path.is_file()
    }
    assert after == before
    # Passive inventory remains available to diagnose and correct the setting.
    assert manager.status()["provider"] == "managed"

    def unexpected_probe(*_args, **_kwargs):
        pytest.fail("Invalid plugin configuration must not start an engine probe")

    monkeypatch.setattr("ytp.engine._run", unexpected_probe)
    health = manager.health()["health"]
    assert health["status"] == "broken"
    assert health["error"].startswith("Configured plugin directory does not exist:")
    assert {
        path.relative_to(home): path.read_bytes() for path in home.rglob("*") if path.is_file()
    } == before
    if operation == "bootstrap":
        assert not home.exists()
    else:
        assert manager.status()["current"] == generation


@pytest.mark.integration
def test_valid_plugin_directory_keeps_external_engine_resolvable_offline(tmp_path):
    executable = shutil.which("yt-dlp")
    if executable is None:
        pytest.skip("yt-dlp is unavailable")
    plugin = tmp_path / "plugins"
    plugin.mkdir()
    home = tmp_path / "unused-managed-home"
    manager = EngineManager(home, provider="system", executable=executable, plugins=(str(plugin),))
    selected = manager.resolve(offline=True)
    assert selected.provider == "system"
    assert selected.version != "unknown"
    assert str(plugin) in selected.command
    assert manager.health()["health"]["status"] == "healthy"
    assert not home.exists()
