"""Explicit TOML settings and local authentication references."""

from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from ytp.common import FileLock, YTPError, atomic_json, read_json


def data_directory() -> Path:
    if value := os.environ.get("YTP_DATA_DIR"):
        return Path(value).expanduser().resolve()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "ytp"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/ytp"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "ytp"


def config_path() -> Path:
    if value := os.environ.get("YTP_CONFIG"):
        return Path(value).expanduser().resolve()
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming")) / "ytp/config.toml"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "ytp/config.toml"


DEFAULT_CONFIG = """# YTP settings. See docs/configuration.md for the full contract.
schema_version = 1

[network]
system_certs = false

[engine]
provider = "managed"
channel = "stable"
auto_update = true
update_interval_hours = 24
# pin = "2026.12.6"
# executable = "/path/to/yt-dlp"  # used with provider = "system"
# plugin_dirs = ["/path/to/explicit/plugin-root"]

[download]
recipe = "original"
# directory = "/path/to/downloads"
# ffmpeg_location = "/path/to/ffmpeg/bin"

[archive]
# root = "/path/to/archives"  # otherwise use the current directory itself
attempt_delay = 2.0
failure_threshold = 3
subtitle_languages = ["en.*"]

# Store authentication references here or use `ytp auth set`.
# New managed information sidecars omit request cookies and headers.
# Existing files and raw yt-dlp output retain their original contents.
# [auth.personal]
# browser = "firefox"
# [auth.exported]
# cookies_file = "/private/path/cookies.txt"
"""


def _path(value: str, base: Path) -> Path:
    if not value.strip() or "\x00" in value:
        raise YTPError("Configuration paths must be nonempty strings without NUL characters")
    expanded = Path(os.path.expandvars(value)).expanduser()
    return (expanded if expanded.is_absolute() else base / expanded).resolve()


def absolute_browser_spec(value: str, base: Path | None) -> str:
    """Anchor a browser profile path without changing upstream profile names."""
    # Preserve yt-dlp's BROWSER[+KEYRING][:PROFILE][::CONTAINER] grammar.
    match = re.fullmatch(
        r"(?x)[^+:]+(?:\s*\+\s*[^:]+)?"
        r"(?:\s*:\s*(?!:)(?P<profile>.+?))?(?:\s*::\s*.+)?",
        value,
    )
    if match is None or match["profile"] is None:
        return value  # Browser/keyring validation belongs to the selected engine.
    expanded_value = os.path.expandvars(os.path.expanduser(match["profile"]))
    if not any(sep in expanded_value for sep in (os.path.sep, os.path.altsep) if sep):
        return value  # A bare profile name is resolved by the browser backend.
    path = Path(expanded_value)
    if not path.is_absolute():
        if base is None:
            raise YTPError(
                "Saved browser profile path is relative; re-save it with 'ytp auth set' "
                "from the intended working directory"
            )
        path = base / path
    path = path.resolve()
    start, end = match.span("profile")
    return f"{value[:start]}{path}{value[end:]}"


def _absolute_auth_profile(profile: dict[str, str], base: Path) -> dict[str, str]:
    if "cookies_file" in profile:
        return {"cookies_file": str(_path(profile["cookies_file"], base))}
    return {"browser": absolute_browser_spec(profile["browser"], base)}


def _table(data: dict, name: str, allowed: set[str]) -> dict:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise YTPError(f"[{name}] must be a TOML table")
    unknown = value.keys() - allowed
    if unknown:
        raise YTPError(f"Unknown [{name}] setting: {', '.join(sorted(unknown))}")
    return value


def _typed(value: Any, expected: type, label: str) -> Any:
    if not isinstance(value, expected) or (expected is not bool and isinstance(value, bool)):
        raise YTPError(f"{label} must be {expected.__name__}")
    return value


@dataclass(frozen=True)
class Settings:
    config_file: Path
    data_dir: Path
    engine_provider: str = "managed"
    engine_executable: str | None = None
    engine_channel: str = "stable"
    engine_pin: str | None = None
    auto_update: bool = True
    update_interval: float = 86400
    plugin_dirs: tuple[str, ...] = ()
    system_certs: bool = False
    recipe: str = "original"
    download_dir: Path | None = None
    archive_root: Path | None = None
    ffmpeg_location: str | None = None
    attempt_delay: float = 2
    failure_threshold: int = 3
    subtitle_languages: tuple[str, ...] = ("en.*",)
    auth: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def engine_home(self) -> Path:
        return self.data_dir / "engine"

    def auth_profiles(self) -> dict[str, dict[str, str]]:
        stored = read_json(self.data_dir / "auth.json", {})
        _validate_profiles(stored)
        return self.auth | stored

    def auth_args(self, name: str | None) -> tuple[str, ...]:
        if not name:
            return ()
        profile = self.auth_profiles().get(name)
        if profile is None:
            raise YTPError(f"Authentication profile {name!r} does not exist; use 'ytp auth set'")
        validate_auth(profile)
        if "cookies_file" in profile:
            path = Path(profile["cookies_file"])
            if not path.is_file():
                raise YTPError(f"Cookies file for profile {name!r} is missing")
            return ("--cookies", str(path))
        return ("--cookies-from-browser", absolute_browser_spec(profile["browser"], None))


def validate_auth(profile: Any) -> None:
    if not isinstance(profile, dict) or set(profile) not in ({"cookies_file"}, {"browser"}):
        raise YTPError("An auth profile needs exactly one of cookies_file or browser")
    value = next(iter(profile.values()))
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise YTPError("Authentication profile value must be a nonempty string")


def _validate_name(name: Any) -> None:
    if (
        not isinstance(name, str)
        or not name
        or any(
            char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
            for char in name
        )
    ):
        raise YTPError("Profile names use letters, numbers, underscores, and hyphens")


def _validate_profiles(profiles: Any) -> None:
    if not isinstance(profiles, dict):
        raise YTPError("Invalid local authentication profile file")
    for name, profile in profiles.items():
        _validate_name(name)
        validate_auth(profile)


def save_auth(settings: Settings, name: str, profile: dict[str, str] | None) -> None:
    _validate_name(name)
    with FileLock(settings.data_dir / "auth.lock"):
        profiles = read_json(settings.data_dir / "auth.json", {})
        _validate_profiles(profiles)
        if profile is None:
            if name not in profiles and name in settings.auth:
                raise YTPError(
                    f"Profile {name!r} is configured in {settings.config_file}; edit that file"
                )
            if name not in profiles:
                raise YTPError(f"Profile {name!r} does not exist")
            del profiles[name]
        else:
            validate_auth(profile)
            profiles[name] = _absolute_auth_profile(profile, Path.cwd())
        atomic_json(settings.data_dir / "auth.json", profiles)


def load_settings(path: Path | None = None, *, data_dir: Path | None = None) -> Settings:
    explicit = path is not None or bool(os.environ.get("YTP_CONFIG"))
    target = (path or config_path()).expanduser().resolve()
    try:
        with target.open("rb") as file:
            data = tomllib.load(file)
    except FileNotFoundError:
        if explicit:
            raise YTPError(f"Explicit configuration file does not exist: {target}") from None
        data = {}
    except (tomllib.TOMLDecodeError, UnicodeError) as error:
        raise YTPError(f"Invalid TOML in {target}: {error}") from error
    unknown = data.keys() - {"schema_version", "network", "engine", "download", "archive", "auth"}
    if unknown:
        raise YTPError(f"Unknown configuration section: {', '.join(sorted(unknown))}")
    if data.get("schema_version", 1) != 1 or isinstance(data.get("schema_version"), bool):
        raise YTPError("Unsupported configuration schema_version (expected 1)")
    engine = _table(
        data,
        "engine",
        {
            "provider",
            "executable",
            "channel",
            "pin",
            "auto_update",
            "update_interval_hours",
            "plugin_dirs",
        },
    )
    network = _table(data, "network", {"system_certs"})
    system_certs = _typed(network.get("system_certs", False), bool, "network.system_certs")
    download = _table(data, "download", {"recipe", "directory", "ffmpeg_location"})
    archive = _table(
        data, "archive", {"root", "attempt_delay", "failure_threshold", "subtitle_languages"}
    )
    provider = _typed(engine.get("provider", "managed"), str, "engine.provider")
    channel = _typed(engine.get("channel", "stable"), str, "engine.channel")
    if provider not in {"managed", "system"}:
        raise YTPError("engine.provider must be managed or system")
    if channel not in {"stable", "nightly"}:
        raise YTPError("engine.channel must be stable or nightly")
    recipe = _typed(download.get("recipe", "original"), str, "download.recipe")
    if recipe not in {"original", "mkv", "compatible", "audio", "mp3", "metadata"}:
        raise YTPError(f"Unknown download.recipe: {recipe}")
    auto = _typed(engine.get("auto_update", True), bool, "engine.auto_update")
    hours = engine.get("update_interval_hours", 24)
    delay = archive.get("attempt_delay", 2.0)
    threshold = archive.get("failure_threshold", 3)
    for value, label, minimum in [
        (hours, "engine.update_interval_hours", 1),
        (delay, "archive.attempt_delay", 0),
    ]:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not minimum <= value < 1000000
        ):
            raise YTPError(f"{label} must be a finite number >= {minimum}")
    if isinstance(threshold, bool) or not isinstance(threshold, int) or not 1 <= threshold <= 100:
        raise YTPError("archive.failure_threshold must be an integer from 1 to 100")
    plugins = engine.get("plugin_dirs", [])
    languages = archive.get("subtitle_languages", ["en.*"])
    for values, label in [
        (plugins, "engine.plugin_dirs"),
        (languages, "archive.subtitle_languages"),
    ]:
        if not isinstance(values, list) or not all(
            isinstance(v, str) and v.strip() and "\x00" not in v for v in values
        ):
            raise YTPError(f"{label} must be an array of nonempty strings")
    auth = data.get("auth", {})
    if not isinstance(auth, dict):
        raise YTPError("[auth] must be a TOML table")
    for name, profile in auth.items():
        _validate_name(name)
        validate_auth(profile)
        auth[name] = _absolute_auth_profile(profile, target.parent)
    for value, label in [
        (engine.get("pin"), "engine.pin"),
        (engine.get("executable"), "engine.executable"),
        (download.get("ffmpeg_location"), "download.ffmpeg_location"),
    ]:
        if value is not None and (
            not isinstance(value, str) or not value.strip() or "\x00" in value
        ):
            raise YTPError(f"{label} must be a nonempty string")
    if pin := engine.get("pin"):
        try:
            Version(pin)
        except InvalidVersion as error:
            raise YTPError("engine.pin must be an exact version, e.g. '2026.12.6'") from error

    executable = engine.get("executable")
    if executable and any(char in executable for char in ("/", "\\", "~", "$")):
        executable = str(_path(executable, target.parent))
    ffmpeg = download.get("ffmpeg_location")
    if ffmpeg:
        ffmpeg = str(_path(ffmpeg, target.parent))

    def optional_path(table: dict, key: str) -> Path | None:
        value = table.get(key)
        if value is None:
            return None
        return _path(_typed(value, str, key), target.parent)

    return Settings(
        config_file=target,
        data_dir=(data_dir or data_directory()).expanduser().resolve(),
        engine_provider=provider,
        engine_executable=executable,
        engine_channel=channel,
        engine_pin=engine.get("pin"),
        auto_update=auto,
        update_interval=float(hours) * 3600,
        plugin_dirs=tuple(str(_path(value, target.parent)) for value in plugins),
        system_certs=system_certs,
        recipe=recipe,
        download_dir=optional_path(download, "directory"),
        archive_root=optional_path(archive, "root"),
        ffmpeg_location=ffmpeg,
        attempt_delay=float(delay),
        failure_threshold=threshold,
        subtitle_languages=tuple(languages),
        auth=auth,
    )
