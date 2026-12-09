from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ytp import cli
from ytp.archive import Archive
from ytp.dependencies import media_tools
from ytp.processes import ProcessError


def tool_bundle(tmp_path: Path) -> dict[str, Path]:
    directory = tmp_path / "media tools"
    directory.mkdir()
    paths = {}
    for name in ("ffmpeg", "ffprobe"):
        path = directory / (name + (".exe" if os.name == "nt" else ""))
        path.write_text("local tool fixture")
        path.chmod(0o755)
        paths[name] = path
    return paths


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("YTP_CONFIG", raising=False)
    monkeypatch.setenv("YTP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config-home"))
    return tmp_path


def test_configured_directory_and_executable_resolve_same_bundle(tmp_path: Path) -> None:
    bundle = tool_bundle(tmp_path)
    from_directory = media_tools(bundle["ffmpeg"].parent)
    from_file = media_tools(bundle["ffmpeg"])
    assert from_directory == from_file
    assert all(tool.available for tool in from_directory.values())
    assert from_file["ffprobe"].path == str(bundle["ffprobe"])


def test_missing_explicit_location_never_falls_back_to_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ytp.dependencies.shutil.which", lambda _: pytest.fail("unexpected fallback")
    )
    tools = media_tools(tmp_path / "missing")
    assert not any(tool.available for tool in tools.values())
    assert "does not exist" in tools["ffmpeg"].error


def test_missing_sibling_is_reported_even_if_path_has_ffprobe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = tool_bundle(tmp_path)
    bundle["ffprobe"].unlink()
    monkeypatch.setattr(
        "ytp.dependencies.shutil.which", lambda _: pytest.fail("unexpected fallback")
    )
    tools = media_tools(bundle["ffmpeg"])
    assert tools["ffmpeg"].available
    assert not tools["ffprobe"].available


def test_version_probes_are_local_bounded_and_use_explicit_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = tool_bundle(tmp_path)
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout=f"{Path(command[0]).stem} version fixture\n")

    monkeypatch.setattr("ytp.dependencies.run_capture", run)
    tools = media_tools(bundle["ffmpeg"], probe=True)
    assert len(calls) == 2
    assert tools["ffmpeg"].version == "ffmpeg version fixture"
    assert tools["ffprobe"].version == "ffprobe version fixture"
    for command, kwargs in calls:
        assert command[1:] == ["-version"]
        assert kwargs["timeout"] == 5
        assert not kwargs.get("shell")


@pytest.mark.parametrize("failure", ["timeout", "unconfirmed_shutdown", "nonzero", "wrong_program"])
def test_unusable_program_is_not_reported_available(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    bundle = tool_bundle(tmp_path)

    def run(command, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 5)
        if failure == "unconfirmed_shutdown":
            raise ProcessError("The writer supervisor is still stopping its process group")
        return SimpleNamespace(returncode=1 if failure == "nonzero" else 0, stdout="unrelated tool")

    monkeypatch.setattr("ytp.dependencies.run_capture", run)
    tools = media_tools(bundle["ffmpeg"], probe=True)
    assert not any(tool.available for tool in tools.values())
    assert all(tool.error for tool in tools.values())


def test_doctor_invalid_explicit_location_is_nonzero_without_engine_install(
    isolated: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = isolated / "ytp.toml"
    config.write_text('[download]\nffmpeg_location="missing-bundle"\n')
    assert cli.main(["doctor", "--config", str(config), "--offline", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)["result"]
    assert result["ffmpeg"] is None
    assert result["ffprobe"] is None
    assert not result["dependencies"]["ffmpeg"]["available"]
    assert any("ffmpeg_location" in note for note in result["notes"])
    assert not (isolated / "data").exists()


def test_audit_passes_configured_ffprobe_without_using_path(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = tool_bundle(isolated)
    config = isolated / "ytp.toml"
    config.write_text('[download]\nffmpeg_location="media tools"\n')
    archive = Archive.create(isolated / "archive", "https://example.test/item", "video")
    options = {}

    def audit(self, **kwargs):
        options.update(kwargs)
        return {"issues": []}

    monkeypatch.setattr(Archive, "audit", audit)
    monkeypatch.setattr(
        "ytp.dependencies.shutil.which", lambda _: pytest.fail("unexpected fallback")
    )
    assert (
        cli.main(
            ["audit", str(archive.root), "--config", str(config), "--probe", "--offline", "--json"]
        )
        == 0
    )
    assert options["ffprobe_location"] == str(bundle["ffprobe"])
    assert options["probe"] is True
    assert not (isolated / "data").exists()


def test_audit_without_probe_does_not_require_ffmpeg(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = Archive.create(isolated / "archive", "https://example.test/item", "video")
    monkeypatch.setattr(
        cli, "media_tools", lambda *a, **k: pytest.fail("unneeded media tool lookup")
    )
    assert cli.main(["audit", str(archive.root), "--offline", "--json"]) == 0
