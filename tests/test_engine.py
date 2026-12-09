"""Engine state transitions use a deterministic installer and real processes.

The network bootstrap itself is an opt-in release check; these tests deliberately
exercise failures between preparing a candidate and selecting it for later runs.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from ytp.common import FileLock, LockError, atomic_json, read_json
from ytp.engine import Engine, EngineError, EngineManager, _safe_error


class CandidateInstaller(EngineManager):
    """Replace package installation, retaining production pointer/policy logic."""

    fail_install = False
    installs = 0

    def _build(self, version: str | None, channel: str) -> str:
        self.installs += 1
        generation = uuid.uuid4().hex
        directory = self._generation_dir(generation)
        directory.mkdir(parents=True)
        if self.fail_install:
            raise EngineError("simulated installer interruption")
        manifest = {
            "schema": 1,
            "generation": generation,
            "version": version or "2026.12.6",
            "channel": channel,
            "deno_relative_path": "deno",
        }
        atomic_json(directory / "ready.json", manifest)
        return generation

    def _load(self, generation: str, *, probe: bool = True) -> Engine:
        manifest = self._manifest(generation)
        command = (sys.executable, "-c", f"print({manifest['version']!r})")
        if (self._generation_dir(generation) / "broken").exists():
            raise EngineError("engine startup failed")
        return Engine(command, manifest["version"], generation, "managed")


@pytest.fixture
def manager(tmp_path: Path) -> CandidateInstaller:
    return CandidateInstaller(tmp_path / "engines", auto_update=False)


def test_bootstrap_selects_only_ready_candidate(manager: CandidateInstaller) -> None:
    installed = manager.resolve()
    assert installed.version == "2026.12.6"
    assert read_json(manager.state_path)["current"] == installed.generation
    assert manager.resolve(offline=True) == installed
    assert manager.installs == 1


def test_install_failure_preserves_current_and_process_snapshot(
    manager: CandidateInstaller,
) -> None:
    original = manager.update(version="2026.11.1")
    manager.fail_install = True
    with pytest.raises(EngineError, match="interruption"):
        manager.update(version="2026.12.6")
    assert read_json(manager.state_path)["current"] == original.generation
    assert manager.resolve(offline=True) == original
    assert subprocess.check_output(original.command, text=True).strip() == "2026.11.1"
    assert "interruption" in manager.status()["last_error"]


def test_update_keeps_old_generation_usable_and_rollback_pins_it(
    manager: CandidateInstaller,
) -> None:
    original = manager.update(version="2026.11.1")
    newer = manager.update(version="2026.12.6")
    assert original.command != newer.command
    assert subprocess.check_output(original.command, text=True).strip() == "2026.11.1"
    restored = manager.rollback()
    assert restored == original
    assert manager.status()["pin"] == "2026.11.1"
    fresh = CandidateInstaller(manager.home)
    assert fresh.resolve(offline=True) == original
    assert not fresh.maybe_update_background()


def test_exact_pin_overrides_an_existing_pin_and_survives_new_process(
    manager: CandidateInstaller,
) -> None:
    manager.pin_version("2026.11.1")
    newest = manager.pin_version("2026.12.6")
    fresh = CandidateInstaller(manager.home, pin="2026.10.1")
    assert fresh.pin == "2026.12.6"
    assert fresh.resolve(offline=True) == newest
    with pytest.raises(EngineError, match="conflicts"):
        fresh.update(version="2026.10.1")
    fresh.unpin()
    assert CandidateInstaller(manager.home, pin="2026.10.1").pin is None


def test_failed_pin_does_not_change_policy(manager: CandidateInstaller) -> None:
    old = manager.pin_version("2026.11.1")
    manager.fail_install = True
    with pytest.raises(EngineError):
        manager.pin_version("2026.12.6")
    assert manager.status()["pin"] == "2026.11.1"
    assert manager.resolve(offline=True) == old


def test_offline_without_install_does_not_create_state(tmp_path: Path) -> None:
    manager = CandidateInstaller(tmp_path / "engines")
    with pytest.raises(EngineError, match="offline"):
        manager.resolve(offline=True)
    assert not manager.home.exists()
    assert manager.installs == 0


def test_status_is_offline_and_side_effect_free(tmp_path: Path) -> None:
    manager = EngineManager(tmp_path / "missing")
    assert manager.status()["provider"] == "managed"
    assert not manager.home.exists()


def test_system_provider_is_independent_of_managed_policy(tmp_path: Path) -> None:
    home = tmp_path / "engines"
    home.mkdir()
    (home / "policy.json").write_text("broken managed configuration")
    manager = EngineManager(home, provider="system")
    assert manager.status()["provider"] == "system"


def test_broken_current_rolls_back_only_startup_failure(manager: CandidateInstaller) -> None:
    old = manager.update(version="2026.11.1")
    new = manager.update(version="2026.12.6")
    (manager._generation_dir(new.generation) / "broken").touch()
    assert manager.resolve(offline=True) == old
    assert manager.status()["pin"] == "2026.11.1"
    assert "startup" in manager.status()["last_error"]


def test_pinned_policy_prevents_unrequested_fallback(manager: CandidateInstaller) -> None:
    manager.update(version="2026.11.1")
    new = manager.pin_version("2026.12.6")
    (manager._generation_dir(new.generation) / "broken").touch()
    with pytest.raises(EngineError, match="offline"):
        manager.resolve(offline=True)


def test_update_worker_skips_unchanged_version_and_records_check(
    manager: CandidateInstaller,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager.auto_update = True
    manager.update_interval = 0
    current = manager.update()
    monkeypatch.setattr(manager, "_latest_version", lambda: "2026.12.06")
    manager.background_update()
    assert manager.installs == 1
    assert read_json(manager.state_path)["current"] == current.generation


def test_update_worker_cannot_undo_new_pin(
    manager: CandidateInstaller,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager.auto_update = True
    manager.update_interval = 0
    manager.update(version="2026.11.1")

    def fetch_after_user_pin() -> str:
        manager.pin_version("2026.10.1")
        return "2026.12.6"

    monkeypatch.setattr(manager, "_latest_version", fetch_after_user_pin)
    manager.background_update()
    assert manager.resolve(offline=True).version == "2026.10.1"
    assert manager.installs == 2


def test_update_worker_cannot_replace_concurrent_manual_update(
    manager: CandidateInstaller,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager.auto_update = True
    manager.update_interval = 0
    manager.update(version="2026.11.1")

    def fetch_after_manual_update() -> str:
        manager.update(version="2026.12.7")
        return "2026.12.6"

    monkeypatch.setattr(manager, "_latest_version", fetch_after_manual_update)
    manager.background_update()
    assert manager.resolve(offline=True).version == "2026.12.7"


def test_failed_background_check_preserves_available_engine(
    manager: CandidateInstaller,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager.auto_update = True
    manager.update_interval = 0
    current = manager.update()

    def offline() -> str:
        raise EngineError("network unavailable")

    monkeypatch.setattr(manager, "_latest_version", offline)
    manager.background_update()
    assert manager.resolve(offline=True) == current
    assert manager.status()["last_error"] == "network unavailable"


def test_simultaneous_updater_is_excluded(manager: CandidateInstaller) -> None:
    manager.auto_update = True
    manager.update_interval = 0
    manager.update()
    with FileLock(manager.home / "update-worker.lock"):
        with pytest.raises(LockError):
            manager.background_update()
    assert manager.installs == 1


def test_ambient_installer_configuration_cannot_redirect_engine(
    manager: CandidateInstaller,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in ("UV_INDEX", "UV_CONFIG_FILE", "PIP_INDEX_URL", "PYTHONPATH", "VIRTUAL_ENV"):
        monkeypatch.setenv(key, "untrusted")
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.example.test:1234")
    env = manager._installer_env()
    assert not any(
        key in env
        for key in ("UV_INDEX", "UV_CONFIG_FILE", "PIP_INDEX_URL", "PYTHONPATH", "VIRTUAL_ENV")
    )
    assert env["HTTPS_PROXY"] == "https://proxy.example.test:1234"
    assert env["UV_PYTHON_INSTALL_DIR"] == str(manager.home / "python")


def test_invalid_generation_and_newer_schema_fail_without_network(tmp_path: Path) -> None:
    manager = EngineManager(tmp_path / "engines")
    atomic_json(manager.state_path, {"schema": 1, "current": "../outside"})
    with pytest.raises(EngineError, match="offline"):
        manager.resolve(offline=True)
    atomic_json(manager.state_path, {"schema": 999})
    with pytest.raises(EngineError, match="schema"):
        manager.status()


def test_error_evidence_redacts_credentials() -> None:
    error = _safe_error("failed https://person:secret@example.test/file?token=secret token=abcd")
    assert "secret" not in error
    assert "abcd" not in error


def test_worker_launch_is_bounded_module_not_shell(
    manager: CandidateInstaller,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager.auto_update = True
    manager.update_interval = 0
    manager.update()
    calls: list[tuple[list[str], dict]] = []

    def launch(command: list[str], **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(wait=lambda: 0)

    monkeypatch.setattr(subprocess, "Popen", launch)
    assert manager.maybe_update_background()
    command, kwargs = calls[0]
    assert command[:4] == [sys.executable, "-I", "-m", "ytp._update"]
    assert not kwargs.get("shell")
    assert kwargs["stdin"] == subprocess.DEVNULL


def test_update_timestamp_throttles_workers(
    manager: CandidateInstaller,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager.auto_update = True
    manager.update_interval = 86400
    manager.update()
    assert not manager.maybe_update_background()
    assert abs(manager.status()["checked_at"] - time.time()) < 10


def test_policy_is_part_of_the_generation_decision(manager: CandidateInstaller) -> None:
    manager.set_policy(channel="nightly", pin="2026.12.6.dev1")
    state = json.loads(manager.state_path.read_text())
    assert state["schema"] == 2
    assert state["policy"] == {"channel": "nightly", "pin": "2026.12.6.dev1"}
    assert not (manager.home / "policy.json").exists()


def test_isolated_worker_cannot_import_an_archive_local_ytp_package(tmp_path: Path) -> None:
    shadow = tmp_path / "ytp"
    shadow.mkdir()
    (shadow / "__init__.py").write_text("raise RuntimeError('unexpected local package')\n")
    result = subprocess.run(
        [sys.executable, "-I", "-m", "ytp._update", "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "--home" in result.stdout
    assert "unexpected local package" not in result.stderr
