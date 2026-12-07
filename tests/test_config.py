from __future__ import annotations

import json
from pathlib import Path

import pytest

from ytp.common import YTPError
from ytp.config import DEFAULT_CONFIG, Settings, load_settings, save_auth


@pytest.fixture
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("YTP_CONFIG", raising=False)
    monkeypatch.setenv("YTP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config-home"))
    return tmp_path / "config.toml"


def test_missing_default_is_zero_configuration(isolated_config: Path) -> None:
    settings = load_settings()
    assert settings.engine_provider == "managed"
    assert settings.auto_update
    assert not settings.data_dir.exists()


def test_explicit_missing_config_is_an_error(isolated_config: Path) -> None:
    with pytest.raises(YTPError, match="Explicit configuration"):
        load_settings(isolated_config)


def test_environment_config_is_explicit(
    isolated_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YTP_CONFIG", str(isolated_config))
    with pytest.raises(YTPError, match="Explicit configuration"):
        load_settings()


def test_default_template_is_loadable(isolated_config: Path) -> None:
    isolated_config.write_text(DEFAULT_CONFIG)
    settings = load_settings(isolated_config)
    assert settings.update_interval == 86400
    assert settings.subtitle_languages == ("en.*",)


@pytest.mark.parametrize(
    "content",
    [
        "[engine\nprovider=",
        "unknown = true",
        "schema_version = true",
        "schema_version = 2",
        "engine = []",
        "[engine]\nprovider = []",
        "[engine]\nprovider = 5",
        "[engine]\nchannel = []",
        '[engine]\nchannel = "surprise"',
        '[engine]\nauto_update = "yes"',
        "[engine]\nupdate_interval_hours = true",
        "[engine]\nupdate_interval_hours = inf",
        "[engine]\nupdate_interval_hours = nan",
        "[engine]\nupdate_interval_hours = 0",
        '[engine]\nplugin_dirs = "plugins"',
        '[engine]\nplugin_dirs = [" "]',
        '[engine]\nplugin_dirs = ["\\u0000"]',
        "[engine]\npin = []",
        '[engine]\npin = ">=2026"',
        "[engine]\nexecutable = false",
        "[engine]\nunknown = true",
        "[download]\nrecipe = []",
        '[download]\ndirectory = ""',
        "[download]\ndirectory = true",
        "[download]\nffmpeg_location = []",
        "[archive]\nattempt_delay = -1",
        "[archive]\nfailure_threshold = 0",
        "[archive]\nfailure_threshold = 1.5",
        "[archive]\nsubtitle_languages = [1]",
        '[auth.bad]\nbrowser = "firefox"\ncookies_file = "cookies"',
        "[auth.bad]\nbrowser = []",
        '[auth."bad name"]\nbrowser = "firefox"',
    ],
)
def test_invalid_config_has_actionable_error(isolated_config: Path, content: str) -> None:
    isolated_config.write_text(content)
    with pytest.raises(YTPError):
        load_settings(isolated_config)


def test_paths_are_relative_to_config_not_working_directory(
    isolated_config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated_config.write_text("""
[engine]
executable = "./tools/yt-dlp"
plugin_dirs = ["plugins"]
[download]
directory = "downloads"
ffmpeg_location = "tools/ffmpeg"
[archive]
root = "archives"
[auth.exported]
cookies_file = "private/cookies.txt"
""")
    unrelated = tmp_path / "other"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    settings = load_settings(isolated_config)
    base = isolated_config.parent
    assert settings.download_dir == base / "downloads"
    assert settings.archive_root == base / "archives"
    assert settings.plugin_dirs == (str(base / "plugins"),)
    assert settings.ffmpeg_location == str(base / "tools/ffmpeg")
    assert settings.engine_executable == str(base / "tools/yt-dlp")
    assert settings.auth["exported"]["cookies_file"] == str(base / "private/cookies.txt")


def test_bare_executable_preserves_path_search(isolated_config: Path) -> None:
    isolated_config.write_text('[engine]\nprovider="system"\nexecutable="yt-dlp"')
    assert load_settings(isolated_config).engine_executable == "yt-dlp"


@pytest.mark.parametrize("stored", [[], {"bad": []}, {"bad": {"browser": 1}}])
def test_invalid_local_auth_file_fails_closed(tmp_path: Path, stored: object) -> None:
    settings = Settings(tmp_path / "config", tmp_path / "data")
    settings.data_dir.mkdir()
    (settings.data_dir / "auth.json").write_text(json.dumps(stored))
    with pytest.raises(YTPError):
        settings.auth_profiles()
    with pytest.raises(YTPError):
        save_auth(settings, "new", {"browser": "firefox"})


def test_auth_profile_round_trip_stores_reference_only(tmp_path: Path) -> None:
    settings = Settings(tmp_path / "config", tmp_path / "data")
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("actual-private-cookie-value")
    save_auth(settings, "personal", {"cookies_file": str(cookies)})
    assert settings.auth_args("personal") == ("--cookies", str(cookies))
    assert "actual-private-cookie-value" not in (settings.data_dir / "auth.json").read_text()
    save_auth(settings, "personal", None)
    assert settings.auth_profiles() == {}


def test_auth_cookie_file_is_checked_when_used(tmp_path: Path) -> None:
    settings = Settings(tmp_path / "config", tmp_path / "data")
    save_auth(settings, "personal", {"cookies_file": str(tmp_path / "absent")})
    with pytest.raises(YTPError, match="missing"):
        settings.auth_args("personal")
