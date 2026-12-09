"""Interruptions and competing manual choices must leave a usable whole decision."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_engine import CandidateInstaller

from ytp import cli
from ytp import engine as engine_module
from ytp.common import atomic_json, read_json
from ytp.engine import Engine, EngineError, EngineManager
from ytp.processes import ProcessError


@pytest.mark.parametrize("operation", ["pin", "rollback"])
def test_failed_state_commit_preserves_policy_and_usable_engine(tmp_path, monkeypatch, operation):
    manager = CandidateInstaller(tmp_path / "engine")
    original = manager.pin_version("2026.11.1")
    if operation == "rollback":
        original = manager.pin_version("2026.12.6")
    before = manager.status()
    replace = engine_module.atomic_json

    def fail_state(path, data):
        if path == manager.state_path:
            raise OSError("injected state replacement failure")
        replace(path, data)

    monkeypatch.setattr(engine_module, "atomic_json", fail_state)
    with pytest.raises((EngineError, OSError), match="replacement failure"):
        if operation == "pin":
            manager.pin_version("2026.12.7")
        else:
            manager.rollback()
    fresh = CandidateInstaller(manager.home)
    assert fresh.resolve(offline=True) == original
    for field in ("revision", "current", "previous", "channel", "pin", "policy"):
        assert fresh.status().get(field) == before.get(field)


@pytest.mark.parametrize("boundary", ["before", "after"])
@pytest.mark.parametrize("operation", ["pin", "rollback"])
def test_process_death_at_commit_leaves_complete_old_or_new_decision(tmp_path, boundary, operation):
    manager = CandidateInstaller(tmp_path / "engine")
    previous = manager.pin_version("2026.10.1")
    current = manager.pin_version("2026.11.1")
    program = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from test_engine import CandidateInstaller
import ytp.common as common
manager = CandidateInstaller(Path(sys.argv[2]))
original = common.os.replace
def replace(source, target):
    if Path(target) == manager.state_path:
        if sys.argv[3] == 'before':
            os._exit(41)
        original(source, target)
        os._exit(42)
    return original(source, target)
common.os.replace = replace
if sys.argv[4] == 'pin':
    manager.pin_version('2026.12.6')
else:
    manager.rollback()
"""
    outcome = subprocess.run(
        [
            sys.executable,
            "-c",
            program,
            str(Path(__file__).parent),
            str(manager.home),
            boundary,
            operation,
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert outcome.returncode == (41 if boundary == "before" else 42), outcome.stderr
    fresh = CandidateInstaller(manager.home)
    selected = fresh.resolve(offline=True)
    if boundary == "before":
        assert selected == current
    elif operation == "pin":
        assert selected.version == "2026.12.6"
    else:
        assert selected == previous
    assert fresh.status()["pin"] == selected.version
    assert fresh.status()["current"] == selected.generation


def test_error_after_replace_cannot_restore_half_of_the_old_decision(tmp_path, monkeypatch):
    manager = CandidateInstaller(tmp_path / "engine")
    manager.pin_version("2026.11.1")
    write = engine_module.atomic_json
    failed = False

    def fail_after_replace(path, data):
        nonlocal failed
        write(path, data)
        if path == manager.state_path and not failed:
            failed = True
            raise OSError("directory fsync failed after replacement")

    monkeypatch.setattr(engine_module, "atomic_json", fail_after_replace)
    with pytest.raises(EngineError, match="fsync failed"):
        manager.pin_version("2026.12.6")
    fresh = CandidateInstaller(manager.home)
    assert fresh.resolve(offline=True).version == fresh.status()["pin"] == "2026.12.6"


def test_unconfirmed_installer_shutdown_keeps_candidate_and_prior_selection(tmp_path, monkeypatch):
    manager = CandidateInstaller(tmp_path / "engine")
    current = manager.pin_version("2026.11.1")
    candidate = manager._generation_dir("b" * 32)

    def build(version, channel):
        manager._candidate_generation = "b" * 32
        candidate.mkdir(parents=True)
        (candidate / "partial").write_text("a writer may still hold this file")
        engine_module._run((sys.executable, "-c", "pass"))
        raise AssertionError("unreachable")

    def unconfirmed_shutdown(*args, **kwargs):
        raise ProcessError("The writer supervisor is still stopping its process group")

    monkeypatch.setattr(manager, "_build", build)
    monkeypatch.setattr(engine_module, "run_capture", unconfirmed_shutdown)
    with pytest.raises(EngineError, match="still stopping"):
        manager.pin_version("2026.12.6")
    assert (candidate / "partial").read_text() == "a writer may still hold this file"
    fresh = CandidateInstaller(manager.home)
    assert fresh.resolve(offline=True) == current
    assert fresh.status()["pin"] == current.version


@pytest.mark.parametrize("change", ["channel", "same_channel", "pin", "unpin", "generation", "aba"])
def test_fallback_cannot_overwrite_a_later_manual_decision(tmp_path, monkeypatch, change):
    manager = CandidateInstaller(tmp_path / "engine")
    manager.update(version="2026.11.1")
    current = manager.update(version="2026.12.6")
    if change == "same_channel":
        manager.set_policy(channel="stable")
    (manager._generation_dir(current.generation) / "broken").touch()
    load = manager._load
    later = None

    def interleaved_load(generation, *, probe=True):
        nonlocal later
        if generation == current.generation and later is None:
            writer = CandidateInstaller(manager.home)
            if change in {"channel", "same_channel"}:
                writer.set_policy(channel="nightly" if change == "channel" else "stable")
            elif change == "pin":
                writer.pin_version("2026.12.7")
            elif change == "unpin":
                writer.unpin()
            elif change == "aba":
                writer.set_policy(channel="nightly")
                writer.set_policy(channel="stable")
            else:
                writer.update(version="2026.12.8")
            later = writer.status()
        return load(generation, probe=probe)

    monkeypatch.setattr(manager, "_load", interleaved_load)
    if change in {"pin", "generation"}:
        selected = manager.resolve(offline=True)
        assert selected.generation == later["current"]
    else:
        with pytest.raises(EngineError, match="offline"):
            manager.resolve(offline=True)
    observed = CandidateInstaller(manager.home).status()
    for field in ("revision", "current", "previous", "policy", "pin", "channel"):
        assert observed.get(field) == later.get(field)


def test_malformed_startup_version_falls_back_and_pins_valid_previous(tmp_path, monkeypatch):
    prepared = CandidateInstaller(tmp_path / "engine")
    previous = prepared.update(version="2026.11.1")
    current = prepared.update(version="2026.12.6")
    for installed in (previous, current):
        directory = prepared._generation_dir(installed.generation)
        python = directory / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir()
        python.touch()
        (directory / "deno").touch()

    def observed_version(command, **kwargs):
        generation = Path(command[0]).parent.parent.name
        return "corrupt startup output" if generation == current.generation else previous.version

    monkeypatch.setattr(engine_module, "_run", observed_version)
    manager = EngineManager(prepared.home)
    restored = manager.resolve(offline=True)
    assert restored.generation == previous.generation
    assert restored.version == previous.version
    assert manager.status()["pin"] == previous.version
    assert "Invalid yt-dlp version" in manager.status()["last_error"]


@pytest.mark.parametrize("latest", ["2026.11.1", "2026.12.6"])
def test_background_check_respects_policy_revision_even_when_generation_is_unchanged(
    tmp_path, monkeypatch, latest
):
    manager = CandidateInstaller(tmp_path / "engine", auto_update=True, update_interval=0)
    manager.update(version="2026.11.1")

    def concurrent_decision():
        writer = CandidateInstaller(manager.home)
        writer.set_policy(channel="nightly")
        writer.set_policy(channel="stable")
        return latest

    monkeypatch.setattr(manager, "_latest_version", concurrent_decision)
    manager.background_update()
    assert manager.installs == 1
    assert manager.status()["revision"] == 3
    assert manager.resolve(offline=True).version == "2026.11.1"


def test_legacy_policy_migrates_only_on_mutation_and_cannot_override_v2(tmp_path):
    manager = CandidateInstaller(tmp_path / "engine")
    old = manager.update(version="2026.11.1")
    atomic_json(manager.state_path, {"schema": 1, "current": old.generation})
    policy = {"schema_version": 1, "pin": old.version, "channel": "nightly"}
    atomic_json(manager.home / "policy.json", policy)
    before = {path.name: path.read_bytes() for path in manager.home.glob("*.json")}
    migrated = CandidateInstaller(manager.home)
    assert migrated.status()["pin"] == old.version
    assert migrated.resolve(offline=True) == old
    assert {path.name: path.read_bytes() for path in manager.home.glob("*.json")} == before
    migrated.unpin()
    state = read_json(manager.state_path)
    assert state["schema"] == 2
    assert state["policy"] == {"pin": None, "channel": "nightly"}
    # Leftover v1 policy cannot undo an explicit v2 decision, even if damaged.
    (manager.home / "policy.json").write_text("damaged stale legacy policy")
    assert CandidateInstaller(manager.home).resolve(offline=True) == old
    assert CandidateInstaller(manager.home).status()["pin"] is None


def test_normal_install_does_not_turn_toml_defaults_into_cli_overrides(tmp_path):
    manager = CandidateInstaller(tmp_path / "engine")
    manager.update(version="2026.11.1")
    changed = CandidateInstaller(manager.home, channel="nightly", pin="2026.12.6")
    assert changed.status()["channel"] == "nightly"
    assert changed.status()["pin"] == "2026.12.6"
    with pytest.raises(EngineError, match="configured pin"):
        changed.resolve(offline=True)
    changed.unpin()
    assert changed.resolve(offline=True).version == "2026.11.1"
    assert CandidateInstaller(manager.home, channel="nightly", pin="2026.12.6").pin is None


def test_policy_only_legacy_state_can_migrate_without_losing_override(tmp_path):
    home = tmp_path / "engine"
    atomic_json(home / "policy.json", {"schema_version": 1, "channel": "nightly", "pin": None})
    manager = CandidateInstaller(home, pin="2026.11.1")
    manager.update()
    assert manager.status()["channel"] == "nightly"
    assert manager.status()["pin"] is None
    assert json.loads(manager.state_path.read_text())["policy"]["pin"] is None


@pytest.mark.parametrize("pin", [None, "2026.12.6"])
def test_health_does_not_install_missing_engine(tmp_path, pin):
    home = tmp_path / "engine"
    result = EngineManager(home, pin=pin).health()
    assert result["health"]["status"] == ("broken" if pin else "uninstalled")
    assert not home.exists()


def test_health_reports_missing_selected_system_engine_without_writes(tmp_path):
    manager = EngineManager(
        tmp_path / "engine", provider="system", executable=str(tmp_path / "gone")
    )
    result = manager.health()
    assert result["health"]["status"] == "broken"
    assert "Cannot find" in result["health"]["error"]
    assert not manager.home.exists()


def test_health_never_activates_a_fallback(tmp_path):
    manager = CandidateInstaller(tmp_path / "engine")
    manager.update(version="2026.11.1")
    current = manager.update(version="2026.12.6")
    (manager._generation_dir(current.generation) / "broken").touch()
    before = manager.state_path.read_bytes()
    health = manager.health()
    assert health["health"]["status"] == "broken"
    assert manager.state_path.read_bytes() == before
    assert read_json(manager.state_path)["current"] == current.generation


@pytest.mark.parametrize("capabilities", [True, False])
def test_health_runs_actual_system_startup_and_required_capabilities(
    tmp_path, monkeypatch, capabilities
):
    manager = EngineManager(tmp_path / "engine", provider="system")
    script = tmp_path / "engine.py"
    help_output = " ".join(engine_module._REQUIRED_OPTIONS) if capabilities else "--unrelated"
    script.write_text(
        f"import sys\nprint('2026.12.6' if '--version' in sys.argv else {help_output!r})\n"
    )
    command = (sys.executable, str(script))
    monkeypatch.setattr(
        manager, "_system", lambda *, probe=True: Engine(command, "unknown", "system", "system")
    )
    result = manager.health()
    assert result["health"]["status"] == ("healthy" if capabilities else "broken")
    if capabilities:
        assert result["health"]["version"] == "2026.12.6"
    else:
        assert "lacks required options" in result["health"]["error"]
    assert not manager.home.exists()


def test_health_reports_selected_manifest_version_mismatch_without_changing_policy(tmp_path):
    manager = CandidateInstaller(tmp_path / "engine")
    current = manager.update(version="2026.12.6")
    manifest = manager._generation_dir(current.generation) / "ready.json"
    value = read_json(manifest)
    # Use production health's version check while the controlled loader reports
    # the manifest version and an independently observed executable version.
    original_load = manager._load

    def mismatched_load(generation, *, probe=True):
        loaded = original_load(generation, probe=probe)
        return Engine(
            (sys.executable, "-c", "print('2026.11.1')"), loaded.version, generation, "managed"
        )

    manager._load = mismatched_load
    before = manager.state_path.read_bytes()
    assert manager.health()["health"]["status"] == "broken"
    assert manager.state_path.read_bytes() == before
    assert read_json(manifest) == value


def test_health_bounds_a_hung_startup_without_installing_or_changing_state(tmp_path, monkeypatch):
    manager = EngineManager(tmp_path / "engine", provider="system")
    command = (sys.executable, "-c", "import time; time.sleep(60)")
    monkeypatch.setattr(engine_module, "_PROBE_TIMEOUT", 0.2)
    monkeypatch.setattr(
        manager, "_system", lambda *, probe=True: Engine(command, "unknown", "system", "system")
    )
    started = time.monotonic()
    result = manager.health()
    assert time.monotonic() - started < 8
    assert result["health"]["status"] == "broken"
    assert "timed out" in result["health"]["error"]
    assert not manager.home.exists()


@pytest.mark.parametrize("schema", [[], {}, True, False, 1.0, "1", None, 3])
def test_invalid_engine_state_schema_is_a_structured_cli_error(tmp_path, capsys, schema):
    data = tmp_path / "data"
    state_path = data / "engine" / "state.json"
    atomic_json(state_path, {"schema": schema})
    before = state_path.read_bytes()
    config = tmp_path / "config.toml"
    config.write_text("")
    code = cli.main(
        [
            "engine",
            "status",
            "--config",
            str(config),
            "--data-dir",
            str(data),
            "--offline",
            "--json",
        ]
    )
    output = capsys.readouterr()
    assert code == 2
    assert len(output.out.splitlines()) == 1
    assert "engine state schema" in json.loads(output.out)["error"]
    assert not output.err
    assert state_path.read_bytes() == before


@pytest.mark.parametrize("schema", ["omitted", 1])
def test_legacy_state_schema_remains_readable_without_migration(tmp_path, schema):
    prepared = CandidateInstaller(tmp_path / "engine")
    selected = prepared.update(version="2026.11.1")
    state = {"current": selected.generation}
    if schema != "omitted":
        state["schema"] = schema
    atomic_json(prepared.state_path, state)
    before = prepared.state_path.read_bytes()
    manager = CandidateInstaller(prepared.home)
    assert manager.resolve(offline=True) == selected
    assert manager.state_path.read_bytes() == before


@pytest.mark.parametrize("uncertain_probe", ["current", "previous"])
@pytest.mark.parametrize("offline", [False, True])
def test_unconfirmed_probe_shutdown_cannot_select_or_install_another_engine(
    tmp_path, monkeypatch, uncertain_probe, offline
):
    manager = CandidateInstaller(tmp_path / "engine")
    previous = manager.update(version="2026.11.1")
    current = manager.update(version="2026.12.6")
    target = current if uncertain_probe == "current" else previous
    if uncertain_probe == "previous":
        (manager._generation_dir(current.generation) / "broken").touch()
    before = manager.state_path.read_bytes()
    probes = []
    original_load = manager._load

    def unconfirmed_shutdown(*args, **kwargs):
        raise ProcessError("fixture writer shutdown remains unconfirmed")

    def load(generation, *, probe=True):
        probes.append(generation)
        if generation == target.generation:
            engine_module._run(("fixture-probe",))
        return original_load(generation, probe=probe)

    monkeypatch.setattr(engine_module, "run_capture", unconfirmed_shutdown)
    monkeypatch.setattr(manager, "_load", load)
    monkeypatch.setattr(manager, "update", lambda: pytest.fail("Unexpected replacement install"))
    with pytest.raises(engine_module._EngineProcessError, match="shutdown remains unconfirmed"):
        manager.resolve(offline=offline)
    assert probes == (
        [current.generation]
        if uncertain_probe == "current"
        else [current.generation, previous.generation]
    )
    assert manager.state_path.read_bytes() == before


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("check", ["unchanged", "failed"])
def test_background_diagnostics_cannot_suppress_offline_startup_fallback(
    tmp_path, monkeypatch, legacy, check
):
    manager = CandidateInstaller(tmp_path / "engine")
    previous = manager.update(version="2026.11.1")
    current = manager.update(version="2026.12.6")
    (manager._generation_dir(current.generation) / "broken").touch()
    if legacy:
        atomic_json(
            manager.state_path,
            {"current": current.generation, "previous": previous.generation, "checked_at": 0},
        )
    revision = manager.status()["revision"]
    original_load = manager._load
    diagnostic_state = None

    def checked_version():
        if check == "failed":
            raise EngineError("fixture update check failed")
        return current.version

    def interleaved_load(generation, *, probe=True):
        nonlocal diagnostic_state
        if diagnostic_state is None and generation == current.generation:
            worker = CandidateInstaller(manager.home, update_interval=0)
            monkeypatch.setattr(worker, "_latest_version", checked_version)
            worker.background_update()
            diagnostic_state = read_json(manager.state_path)
        return original_load(generation, probe=probe)

    monkeypatch.setattr(manager, "_load", interleaved_load)
    restored = manager.resolve(offline=True)
    assert restored == previous
    assert diagnostic_state["schema"] == 2
    assert diagnostic_state["revision"] == revision
    assert manager.status()["revision"] == revision + 1
    assert manager.status()["pin"] == previous.version


@pytest.mark.parametrize("choice", ["channel", "unpin", "aba", "pin"])
def test_failed_background_check_cannot_write_diagnostics_into_later_manual_choice(
    tmp_path, monkeypatch, choice
):
    manager = CandidateInstaller(tmp_path / "engine", update_interval=0)
    manager.update(version="2026.11.1")
    later_bytes = None

    def failed_check():
        nonlocal later_bytes
        writer = CandidateInstaller(manager.home)
        if choice == "channel":
            writer.set_policy(channel="nightly")
        elif choice == "unpin":
            writer.unpin()
        elif choice == "aba":
            writer.set_policy(channel="nightly")
            writer.set_policy(channel="stable")
        else:
            writer.pin_version("2026.12.6")
        later_bytes = manager.state_path.read_bytes()
        raise EngineError("failure from the superseded stable update check")

    monkeypatch.setattr(manager, "_latest_version", failed_check)
    manager.background_update()
    assert manager.state_path.read_bytes() == later_bytes


def test_background_installer_records_failure_once_without_changing_decision(tmp_path, monkeypatch):
    manager = CandidateInstaller(tmp_path / "engine", update_interval=0)
    current = manager.update(version="2026.11.1")
    revision = manager.status()["revision"]
    manager.fail_install = True
    monkeypatch.setattr(manager, "_latest_version", lambda: "2026.12.6")
    writes = []
    write = engine_module.atomic_json

    def record_write(path, data):
        if path == manager.state_path:
            writes.append(dict(data))
        return write(path, data)

    monkeypatch.setattr(engine_module, "atomic_json", record_write)
    manager.background_update()
    assert len(writes) == 1
    assert manager.status()["revision"] == revision
    assert "simulated installer interruption" in manager.status()["last_error"]
    assert manager.resolve(offline=True) == current
