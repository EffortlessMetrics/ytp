"""Versioned yt-dlp environments with atomic activation and bounded updates.

Each generation is created at its final path. Virtual environments are never
moved, modified after activation, or collected while another run could use them.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from .common import FileLock, LockError, YTPError, atomic_json, read_json, redact

_UNSET = object()
_SCHEMA = 1
_UPDATE_TIMEOUT = 600
_PROBE_TIMEOUT = 30
_GENERATION = re.compile(r"[0-9a-f]{32}\Z")
_CHANNELS = {"stable", "nightly"}
_REQUIRED_OPTIONS = (
    "--ignore-config",
    "--no-plugin-dirs",
    "--no-js-runtimes",
    "--js-runtimes",
    "--no-remote-components",
    "--print-to-file",
    "--dump-single-json",
)


class EngineError(YTPError):
    """The requested engine is unavailable or could not be safely installed."""


@dataclass(frozen=True)
class Engine:
    command: tuple[str, ...]
    version: str
    generation: str
    provider: str


def _safe_error(value: object) -> str:
    """Keep useful installer diagnostics without persisting URL credentials."""
    text = redact(str(value))
    text = re.sub(r"https?://\S+", "<redacted-url>", text)
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)
    return text[-2000:]


def _valid_version(value: str) -> str:
    if not isinstance(value, str):
        raise EngineError("Engine version must be a string.")
    try:
        return str(Version(value))
    except InvalidVersion as exc:
        raise EngineError(f"Invalid yt-dlp version: {value!r}") from exc


def _run(
    command: tuple[str, ...] | list[str],
    *,
    timeout: float = _PROBE_TIMEOUT,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> str:
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.1, timeout),
            check=False,
            env=env,
            cwd=cwd,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EngineError(_safe_error(exc)) from exc
    if result.returncode:
        detail = _safe_error(result.stderr or result.stdout)
        raise EngineError(f"Engine command failed ({result.returncode}): {detail}")
    return result.stdout.strip()


class EngineManager:
    """Own engine state without taking ownership of system installations.

    ``pin`` is an explicit version policy supplied by YTP configuration. An
    individual ``update(version=...)`` selects a version for this installation;
    it does not silently alter that configuration policy.
    """

    def __init__(
        self,
        home: Path,
        *,
        provider: str = "managed",
        executable: str | None = None,
        channel: str = "stable",
        pin: str | None = None,
        auto_update: bool = True,
        update_interval: float = 86400,
        python: str = "3.15",
        plugins: tuple[str, ...] = (),
    ) -> None:
        if provider not in {"managed", "system"}:
            raise EngineError("Engine provider must be 'managed' or 'system'.")
        if not isinstance(channel, str) or channel not in _CHANNELS:
            raise EngineError("Engine channel must be 'stable' or 'nightly'.")
        if update_interval < 0:
            raise EngineError("Engine update interval cannot be negative.")
        self.home = Path(home).expanduser().resolve()
        self.provider = provider
        self.executable = executable
        self.channel = channel
        self.pin = _valid_version(pin) if pin else None
        self.auto_update = auto_update
        self.update_interval = update_interval
        self.python = python
        self.plugins = tuple(str(Path(p).expanduser().resolve()) for p in plugins)
        self._deadline: float | None = None
        self._candidate_generation: str | None = None
        self._lock = FileLock(self.home / "engine.lock", timeout=5)
        self._refresh_policy()

    @property
    def state_path(self) -> Path:
        return self.home / "state.json"

    def _state(self) -> dict[str, Any]:
        try:
            state = read_json(self.state_path, {})
        except (OSError, ValueError, YTPError) as exc:
            raise EngineError(f"Cannot read engine state: {_safe_error(exc)}") from exc
        if not isinstance(state, dict) or state.get("schema", _SCHEMA) != _SCHEMA:
            raise EngineError("Unsupported engine state schema; update YTP before using it.")
        if not isinstance(state.get("checked_at", 0), (int, float)):
            raise EngineError("Invalid update timestamp in engine state.")
        return state

    def _write_state(self, state: dict[str, Any]) -> None:
        state["schema"] = _SCHEMA
        atomic_json(self.state_path, state)

    def _refresh_policy(self) -> None:
        if self.provider != "managed":
            return
        try:
            policy = read_json(self.home / "policy.json", None)
        except (OSError, YTPError) as exc:
            raise EngineError(f"Cannot read engine policy: {exc}") from exc
        if policy is None:
            return
        if not isinstance(policy, dict) or policy.get("schema_version") != 1:
            raise EngineError("Unsupported engine policy schema.")
        channel = policy.get("channel", self.channel)
        if not isinstance(channel, str) or channel not in _CHANNELS:
            raise EngineError("Invalid channel in engine policy.")
        self.channel = channel
        self.pin = _valid_version(policy["pin"]) if policy.get("pin") else None

    def _persist_policy(self) -> dict[str, Any]:
        policy = {"schema_version": 1, "pin": self.pin, "channel": self.channel}
        atomic_json(self.home / "policy.json", policy)
        return policy

    def set_policy(
        self, *, pin: str | None | object = _UNSET, channel: str | None = None
    ) -> dict[str, Any]:
        """Persist an explicit override of TOML pin/channel settings."""
        if self.provider != "managed":
            raise EngineError("Version policy is available only for managed engines.")
        with self._lock:
            self._refresh_policy()
            if pin is not _UNSET:
                if pin is not None and not isinstance(pin, str):
                    raise EngineError("Engine pin must be a version string or null.")
                self.pin = _valid_version(pin) if pin else None
            if channel is not None:
                if channel not in _CHANNELS:
                    raise EngineError("Engine channel must be 'stable' or 'nightly'.")
                self.channel = channel
            return self._persist_policy()

    def unpin(self) -> dict[str, Any]:
        return self.set_policy(pin=None)

    def pin_version(self, version: str) -> Engine:
        """Prepare an exact version and atomically hold it for future runs."""
        return self._update(version=version, pin_after=True)

    def _plugin_args(self) -> tuple[str, ...]:
        args: list[str] = ["--no-plugin-dirs"]
        for plugin in self.plugins:
            if not Path(plugin).is_dir():
                raise EngineError(f"Configured plugin directory does not exist: {plugin}")
            args.extend(("--plugin-dirs", plugin))
        return tuple(args)

    def _generation_dir(self, generation: str) -> Path:
        if not isinstance(generation, str) or not _GENERATION.fullmatch(generation):
            raise EngineError("Invalid engine generation in state.")
        return self.home / "generations" / generation

    def _manifest(self, generation: str) -> dict[str, Any]:
        directory = self._generation_dir(generation)
        try:
            manifest = read_json(directory / "ready.json", None)
        except (OSError, ValueError, YTPError) as exc:
            raise EngineError(f"Cannot read engine generation {generation}: {exc}") from exc
        if not isinstance(manifest, dict) or manifest.get("schema") != _SCHEMA:
            raise EngineError(f"Engine generation {generation} is not ready.")
        if manifest.get("generation") != generation:
            raise EngineError("Engine generation metadata does not match its directory.")
        if not isinstance(manifest.get("version"), str) or not isinstance(
            manifest.get("deno_relative_path"), str
        ):
            raise EngineError("Engine generation metadata is incomplete.")
        _valid_version(manifest["version"])
        return manifest

    def _load(self, generation: str, *, probe: bool = True) -> Engine:
        manifest = self._manifest(generation)
        directory = self._generation_dir(generation)
        python = directory / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        deno = directory / manifest["deno_relative_path"]
        if (
            not python.is_file()
            or not deno.is_file()
            or not deno.resolve().is_relative_to(directory)
        ):
            raise EngineError(f"Engine generation {generation} has missing or invalid executables.")
        command = (
            str(python),
            "-I",
            "-m",
            "yt_dlp",
            "--ignore-config",
            *self._plugin_args(),
            "--no-js-runtimes",
            "--js-runtimes",
            f"deno:{deno}",
            "--no-remote-components",
        )
        if probe:
            observed = _run((*command, "--version"))
            if Version(observed) != Version(manifest["version"]):
                raise EngineError("Engine version differs from the installed generation manifest.")
        return Engine(command, manifest["version"], generation, "managed")

    def _system(self) -> Engine:
        executable = self.executable or "yt-dlp"
        found = shutil.which(executable)
        if found is None:
            raise EngineError(f"Cannot find system yt-dlp executable: {executable}")
        command = (str(Path(found).absolute()), "--ignore-config", *self._plugin_args())
        version = _run((*command, "--version"))
        _valid_version(version)
        return Engine(command, version, "system", "system")

    def resolve(self, offline: bool = False) -> Engine:
        """Resolve one immutable command snapshot for the entire requested run."""
        self._refresh_policy()
        if self.provider == "system":
            return self._system()
        state = self._state()
        generation = state.get("current")
        failure: EngineError | None = None
        if generation:
            try:
                engine = self._load(generation)
                if self.pin is None or Version(engine.version) == Version(self.pin):
                    return engine
                failure = EngineError(f"Installed engine does not match configured pin {self.pin}.")
            except EngineError as exc:
                failure = exc
                # Only a structural/startup failure permits automatic rollback.
                # Network and extractor failures are handled by the caller.
                previous = state.get("previous")
                if previous:
                    try:
                        restored = self._load(previous)
                        if self.pin and Version(restored.version) != Version(self.pin):
                            raise EngineError("Previous engine does not match configured pin.")
                        with self._lock:
                            current_state = self._state()
                            if current_state.get("current") == generation:
                                self.pin = _valid_version(restored.version)
                                self._persist_policy()
                                current_state.update(
                                    current=previous,
                                    previous=generation,
                                    last_error=_safe_error(exc),
                                )
                                self._write_state(current_state)
                        return restored
                    except EngineError, LockError:
                        pass
        if offline:
            raise EngineError(
                "No usable managed engine is available offline. "
                f"{failure or 'Run ytp engine update online first.'}"
            )
        return self.update()

    def _installer_env(self) -> dict[str, str]:
        # Project configuration and ambient resolver settings must not redirect
        # or weaken a managed installation. Network proxy/CA settings survive.
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("UV_", "PIP_", "PYTHON", "CONDA_"))
            and key not in {"VIRTUAL_ENV", "__PYVENV_LAUNCHER__"}
        }
        env.update(
            {
                "UV_PYTHON_INSTALL_DIR": str(self.home / "python"),
                "UV_CACHE_DIR": str(self.home / "cache"),
                "UV_HTTP_TIMEOUT": "30",
                "UV_HTTP_RETRIES": "2",
                "UV_CONCURRENT_DOWNLOADS": "2",
                "UV_NO_CONFIG": "1",
                "UV_NO_PROGRESS": "1",
            }
        )
        return env

    def _uv_command(self) -> tuple[str, ...]:
        if importlib.util.find_spec("uv") is not None:
            return (sys.executable, "-I", "-m", "uv")
        # Useful for source checkouts; packaged YTP declares uv as a dependency.
        executable = shutil.which("uv")
        if executable:
            return (executable,)
        raise EngineError(
            "uv is required to manage the engine. Reinstall YTP with uv tool install."
        )

    def _uv(self, *args: str) -> str:
        remaining = _UPDATE_TIMEOUT if self._deadline is None else self._deadline - time.monotonic()
        if remaining <= 0:
            raise EngineError("Engine installation exceeded its time budget.")
        return _run(
            (*self._uv_command(), "--no-config", "--no-progress", "--color", "never", *args),
            timeout=remaining,
            env=self._installer_env(),
            cwd=self.home,
        )

    def _build(self, version: str | None, channel: str) -> str:
        generation = uuid.uuid4().hex
        self._candidate_generation = generation
        directory = self._generation_dir(generation)
        # Do not pre-create the venv itself and do not rename it after creation.
        directory.parent.mkdir(parents=True, exist_ok=True)
        self._uv(
            "venv", "--no-project", "--managed-python", "--python", self.python, str(directory)
        )
        python = directory / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        package = "yt-dlp[default]" + (f"=={version}" if version else "")
        args = [
            "pip",
            "install",
            "--python",
            str(python),
            "--no-sources",
            "--strict",
            "--link-mode",
            "copy",
            "--default-index",
            "https://pypi.org/simple",
            "--prerelease",
            "disallow",
            "--refresh-package",
            "yt-dlp",
            package,
            "deno",
        ]
        if channel == "nightly" or (version and Version(version).is_prerelease):
            args.extend(("--prerelease-package", "yt-dlp=allow"))
        self._uv(*args)
        metadata = json.loads(
            _run(
                (
                    str(python),
                    "-I",
                    "-c",
                    (
                        "import deno, importlib.metadata as m, json, sys; "
                        "print(json.dumps({'version':m.version('yt-dlp'), "
                        "'deno':str(deno.find_deno_bin()), "
                        "'base_prefix':sys.base_prefix, 'python':sys.version.split()[0], "
                        "'packages':{d.metadata['Name']: d.version for d in m.distributions()}}))"
                    ),
                )
            )
        )
        deno = Path(metadata.pop("deno")).resolve()
        if not deno.is_file() or not deno.is_relative_to(directory):
            raise EngineError(
                "Installed Deno executable is not contained in its engine generation."
            )
        base_prefix = Path(metadata["base_prefix"]).resolve()
        if not base_prefix.is_relative_to(self.home / "python"):
            raise EngineError("Engine Python is not owned by YTP; refusing activation.")
        base = (str(python), "-I", "-m", "yt_dlp", "--ignore-config", "--no-plugin-dirs")
        help_output = _run((*base, "--help"))
        missing = [option for option in _REQUIRED_OPTIONS if option not in help_output]
        if missing:
            raise EngineError(f"yt-dlp lacks required options: {', '.join(missing)}")
        _run((str(deno), "--version"))
        manifest = {
            "schema": _SCHEMA,
            "generation": generation,
            "version": metadata["version"],
            "channel": channel,
            "installed_at": time.time(),
            "deno_relative_path": str(deno.relative_to(directory)),
            **metadata,
        }
        atomic_json(directory / "ready.json", manifest)
        self._load(generation)
        return generation

    def update(self, version: str | None = None, channel: str | None = None) -> Engine:
        """Install and validate a candidate, then atomically select it for new runs."""
        return self._update(version=version, channel=channel)

    def _update(
        self,
        *,
        version: str | None = None,
        channel: str | None = None,
        pin_after: bool = False,
        background: bool = False,
        expected_generation: str | None = None,
    ) -> Engine:
        if self.provider != "managed":
            raise EngineError(
                "The system engine is externally managed; update it with its installer."
            )
        self.home.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._refresh_policy()
            if background:
                if (
                    self.pin
                    or (channel is not None and self.channel != channel)
                    or self._state().get("current") != expected_generation
                ):
                    return self.resolve(offline=True)
            channel = channel or self.channel
            if channel not in _CHANNELS:
                raise EngineError("Engine channel must be 'stable' or 'nightly'.")
            version = _valid_version(version) if version else self.pin
            if self.pin and version != self.pin and not pin_after:
                raise EngineError(
                    "Requested version conflicts with the configured pin; unpin it first."
                )
            self._deadline = time.monotonic() + _UPDATE_TIMEOUT
            self._candidate_generation = None
            try:
                generation = self._build(version, channel)
                engine = self._load(generation)
                state = self._state()
                if pin_after:
                    self.pin = version
                    self._persist_policy()
                state.update(
                    current=generation,
                    previous=state.get("current"),
                    checked_at=time.time(),
                    last_error=None,
                    channel=channel,
                )
                self._write_state(state)
                return engine
            except (EngineError, OSError, ValueError) as exc:
                state = self._state()
                state.update(checked_at=time.time(), last_error=_safe_error(exc))
                self._write_state(state)
                raise EngineError(_safe_error(exc)) from exc
            finally:
                self._deadline = None
                if self._candidate_generation is not None:
                    unfinished = self._generation_dir(self._candidate_generation)
                    if not (unfinished / "ready.json").exists():
                        # This process's unpublished candidate cannot be in use.
                        shutil.rmtree(unfinished, ignore_errors=True)
                    self._candidate_generation = None

    def rollback(self) -> Engine:
        if self.provider != "managed":
            raise EngineError("Rollback is available only for managed engines.")
        with self._lock:
            state = self._state()
            previous = state.get("previous")
            if not previous:
                raise EngineError("No previous managed engine is available.")
            engine = self._load(previous)
            self._refresh_policy()
            self.pin = _valid_version(engine.version)
            self._persist_policy()
            state.update(
                current=previous,
                previous=state.get("current"),
                checked_at=time.time(),
                last_error=None,
            )
            self._write_state(state)
            return engine

    def status(self) -> dict[str, Any]:
        """Return local evidence only, without probing, installing, or networking."""
        self._refresh_policy()
        state = self._state() if self.provider == "managed" else {}
        result: dict[str, Any] = {
            **state,
            "provider": self.provider,
            "home": str(self.home),
            "channel": self.channel,
            "pin": self.pin,
            "auto_update": self.auto_update,
            "update_interval": self.update_interval,
        }
        if self.provider == "system":
            result["executable"] = self.executable or "yt-dlp"
        for key in ("current", "previous"):
            if state.get(key):
                try:
                    result[f"{key}_manifest"] = self._manifest(state[key])
                except EngineError as exc:
                    result[f"{key}_error"] = str(exc)
        return result

    def _latest_version(self) -> str:
        request = urllib.request.Request(
            "https://pypi.org/pypi/yt-dlp/json", headers={"User-Agent": "ytp-engine-updater"}
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                payload = response.read(4 * 1024 * 1024 + 1)
            if len(payload) > 4 * 1024 * 1024:
                raise EngineError("PyPI update response exceeds the allowed size.")
            data = json.loads(payload)
            versions = [
                Version(name)
                for name, files in data["releases"].items()
                if files
                and any(not file.get("yanked", False) for file in files)
                and (self.channel == "nightly" or not Version(name).is_prerelease)
            ]
            if not versions:
                raise EngineError("PyPI returned no usable yt-dlp releases.")
            return str(max(versions))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise EngineError(f"Could not check for yt-dlp updates: {_safe_error(exc)}") from exc

    def background_update(self) -> None:
        """Worker entry point. A lock prevents duplicate network checks/installers."""
        self._refresh_policy()
        if self.provider != "managed" or self.pin or not self.auto_update:
            return
        self.home.mkdir(parents=True, exist_ok=True)
        with FileLock(self.home / "update-worker.lock", timeout=0):
            state = self._state()
            if time.time() - state.get("checked_at", 0) < self.update_interval:
                return
            try:
                channel = self.channel
                latest = self._latest_version()
                current = state.get("current")
                if current and Version(self._manifest(current)["version"]) == Version(latest):
                    with FileLock(self.home / "engine.lock", timeout=0):
                        state = self._state()
                        if state.get("current") != current:
                            return
                        state.update(checked_at=time.time(), last_error=None)
                        self._write_state(state)
                    return
                self._update(
                    version=latest,
                    channel=channel,
                    background=True,
                    expected_generation=current,
                )
            except (EngineError, OSError, ValueError, LockError) as exc:
                # Update errors are evidence for doctor/status, not a failed
                # media job. The current generation pointer remains unchanged.
                with FileLock(self.home / "engine.lock", timeout=0):
                    state = self._state()
                    state.update(checked_at=time.time(), last_error=_safe_error(exc))
                    self._write_state(state)

    def maybe_update_background(self) -> bool:
        """Launch a bounded updater after resolving the current run's engine."""
        self._refresh_policy()
        if self.provider != "managed" or self.pin or not self.auto_update:
            return False
        state = self._state()
        if (
            not state.get("current")
            or time.time() - state.get("checked_at", 0) < self.update_interval
        ):
            return False
        command = [
            sys.executable,
            "-I",
            "-m",
            "ytp._update",
            "--home",
            str(self.home),
            "--channel",
            self.channel,
            "--python",
            self.python,
            "--interval",
            str(self.update_interval),
        ]
        for plugin in self.plugins:
            command.extend(("--plugin", plugin))
        kwargs: dict[str, Any] = (
            {"start_new_session": True}
            if os.name != "nt"
            else {
                "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS,
            }
        )
        try:
            worker = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                **kwargs,
            )
            # A detached process is still our child on POSIX. Reap it while a
            # long archive is running; the reaper never delays application exit.
            threading.Thread(target=worker.wait, daemon=True).start()
        except OSError:
            # Never turn a successful user operation into an updater failure.
            return False
        return True
