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
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from .common import FileLock, LockError, YTPError, atomic_json, read_json, redact
from .network import certificate_diagnostic, is_certificate_error
from .processes import ProcessError, run_capture

_UNSET = object()
_SCHEMA = 1
_STATE_SCHEMA = 2
_UPDATE_TIMEOUT = 600
_CHECK_TIMEOUT = 15
_PROBE_TIMEOUT = 30
_MIN_COMMAND_TIMEOUT = 0.1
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


class _EngineProcessError(EngineError):
    """Shutdown has not yet proved that an engine command's writers stopped."""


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
        result = run_capture(
            command,
            timeout=max(_MIN_COMMAND_TIMEOUT, timeout),
            env=env,
            cwd=cwd,
        )
    except ProcessError as exc:
        raise _EngineProcessError(_safe_error(exc)) from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EngineError(_safe_error(exc)) from exc
    if result.returncode:
        detail = _safe_error(result.stderr or result.stdout)
        raise EngineError(f"Engine command failed ({result.returncode}): {detail}")
    return result.stdout.strip()


def _fetch_latest_version(channel: str) -> str:
    """Fetch PyPI metadata inside the separately owned update-check process."""
    request = urllib.request.Request(
        "https://pypi.org/pypi/yt-dlp/json", headers={"User-Agent": "ytp-engine-updater"}
    )
    try:
        with urllib.request.urlopen(request, timeout=_CHECK_TIMEOUT) as response:
            payload = response.read(4 * 1024 * 1024 + 1)
        if len(payload) > 4 * 1024 * 1024:
            raise EngineError("PyPI update response exceeds the allowed size.")
        data = json.loads(payload)
        versions = [
            Version(name)
            for name, files in data["releases"].items()
            if files
            and any(not file.get("yanked", False) for file in files)
            and (channel == "nightly" or not Version(name).is_prerelease)
        ]
        if not versions:
            raise EngineError("PyPI returned no usable yt-dlp releases.")
        return str(max(versions))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # urllib already uses Python's verified default certificate paths.
        detail = certificate_diagnostic(_safe_error(exc), system_certs=True)
        raise EngineError(f"Could not check for yt-dlp updates: {detail}") from exc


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
        system_certs: bool = False,
        progress: Callable[[str], None] | None = None,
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
        self._configured_channel = channel
        self._configured_pin = _valid_version(pin) if pin else None
        self.channel = self._configured_channel
        self.pin = self._configured_pin
        self.auto_update = auto_update
        self.update_interval = update_interval
        self.python = python
        self.plugins = tuple(str(Path(p).expanduser().resolve()) for p in plugins)
        self.system_certs = system_certs
        self._progress = progress or (lambda _: None)
        self._background = False
        self._deadline: float | None = None
        self._candidate_generation: str | None = None
        self._lock = FileLock(self.home / "engine.lock", timeout=5)
        self._refresh_policy()

    @property
    def state_path(self) -> Path:
        return self.home / "state.json"

    def _state(self) -> dict[str, Any]:
        """Read a complete decision, importing legacy policy without writing it.

        Only explicit CLI overrides are persisted as policy. TOML defaults remain
        effective when no CLI override exists, including after ordinary installs.
        After the first v2 commit, the old policy file is no longer authoritative.
        """
        try:
            state = read_json(self.state_path, {})
        except (OSError, ValueError, YTPError) as exc:
            raise EngineError(f"Cannot read engine state: {_safe_error(exc)}") from exc
        if not isinstance(state, dict):
            raise EngineError("Unsupported engine state schema; update YTP before using it.")
        schema = state.get("schema", 1)
        if (
            not isinstance(schema, int)
            or isinstance(schema, bool)
            or schema not in {1, _STATE_SCHEMA}
        ):
            raise EngineError("Unsupported engine state schema; update YTP before using it.")
        if not isinstance(state.get("checked_at", 0), (int, float)):
            raise EngineError("Invalid update timestamp in engine state.")
        if schema == 1:
            try:
                legacy = read_json(self.home / "policy.json", None)
            except (OSError, YTPError) as exc:
                raise EngineError(f"Cannot read engine policy: {_safe_error(exc)}") from exc
            if legacy is not None and (
                not isinstance(legacy, dict) or legacy.get("schema_version") != 1
            ):
                raise EngineError("Unsupported engine policy schema.")
            policy = (
                {key: legacy[key] for key in ("pin", "channel") if key in legacy}
                if legacy is not None
                else {}
            )
            revision = 0
        else:
            policy = state.get("policy")
            revision = state.get("revision")
            if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
                raise EngineError("Invalid engine state revision.")
        channel, pin = self._effective_policy(policy)
        return {**state, "policy": policy, "revision": revision, "channel": channel, "pin": pin}

    def _effective_policy(self, policy: object) -> tuple[str, str | None]:
        if not isinstance(policy, dict) or set(policy) - {"pin", "channel"}:
            raise EngineError("Invalid engine policy in state.")
        channel = policy.get("channel", self._configured_channel)
        if not isinstance(channel, str) or channel not in _CHANNELS:
            raise EngineError("Invalid channel in engine policy.")
        pin = policy.get("pin", self._configured_pin)
        if pin is not None:
            pin = _valid_version(pin)
        return channel, pin

    def _apply_policy(self, state: dict[str, Any]) -> None:
        self.channel, self.pin = self._effective_policy(state["policy"])

    def _write_state(self, state: dict[str, Any], *, decision: bool = True) -> None:
        """Commit policy and generation selection at one replacement boundary.

        Callers hold the engine lock and pass the state they just read. A failed
        write never changes the manager's in-memory policy before persistence.
        Only a policy/selection action advances the decision revision. Diagnostic
        writes retain it, including revision zero when importing legacy state.
        """
        channel, pin = self._effective_policy(state["policy"])
        committed = {
            **state,
            "schema": _STATE_SCHEMA,
            "revision": state.get("revision", 0) + int(decision),
            "channel": channel,
            "pin": pin,
        }
        atomic_json(self.state_path, committed)
        self._apply_policy(committed)

    @staticmethod
    def _decision(state: dict[str, Any]) -> tuple:
        # Include policy as well as revision for a not-yet-migrated v1 state.
        return tuple(
            state.get(key) for key in ("revision", "current", "previous", "channel", "pin")
        )

    def _refresh_policy(self) -> None:
        if self.provider == "managed":
            self._apply_policy(self._state())

    def set_policy(
        self, *, pin: str | None | object = _UNSET, channel: str | None = None
    ) -> dict[str, Any]:
        """Persist an explicit override of TOML pin/channel settings."""
        if self.provider != "managed":
            raise EngineError("Version policy is available only for managed engines.")
        with self._lock:
            state = self._state()
            policy = dict(state["policy"])
            if pin is not _UNSET:
                if pin is not None and not isinstance(pin, str):
                    raise EngineError("Engine pin must be a version string or null.")
                policy["pin"] = _valid_version(pin) if pin is not None else None
            if channel is not None:
                if channel not in _CHANNELS:
                    raise EngineError("Engine channel must be 'stable' or 'nightly'.")
                policy["channel"] = channel
            state["policy"] = policy
            self._write_state(state)
            return {"schema_version": 1, "pin": self.pin, "channel": self.channel}

    def unpin(self) -> dict[str, Any]:
        return self.set_policy(pin=None)

    def pin_version(self, version: str) -> Engine:
        """Prepare an exact version and atomically hold it for future runs."""
        return self._update(version=_valid_version(version), pin_after=True)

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
            observed = _valid_version(self._probe((*command, "--version")))
            if Version(observed) != Version(manifest["version"]):
                raise EngineError("Engine version differs from the installed generation manifest.")
        return Engine(command, manifest["version"], generation, "managed")

    def _system(self, *, probe: bool = True) -> Engine:
        executable = self.executable or "yt-dlp"
        found = shutil.which(executable)
        if found is None:
            raise EngineError(f"Cannot find system yt-dlp executable: {executable}")
        command = (str(Path(found).absolute()), "--ignore-config", *self._plugin_args())
        version = _valid_version(_run((*command, "--version"))) if probe else "unknown"
        return Engine(command, version, "system", "system")

    def resolve(self, offline: bool = False) -> Engine:
        """Resolve one immutable command snapshot for the entire requested run."""
        # A missing user plugin directory is a configuration error shared by
        # every generation. Reinstalling or falling back cannot repair it.
        self._plugin_args()
        if self.provider == "system":
            return self._system()
        allow_fallback = True
        failure: EngineError | None = None
        for _ in range(4):
            state = self._state()
            self._apply_policy(state)
            generation = state.get("current")
            if generation:
                try:
                    engine = self._load(generation)
                    if self.pin is None or Version(engine.version) == Version(self.pin):
                        return engine
                    failure = EngineError(
                        f"Installed engine does not match configured pin {self.pin}."
                    )
                except _EngineProcessError:
                    # Another engine must not start while this probe's writers
                    # may still be running, even if an older engine is usable.
                    raise
                except EngineError as exc:
                    failure = exc
                    # Only a local startup failure permits fallback. Recheck the
                    # complete decision after probing, before committing anything.
                    previous = state.get("previous")
                    if previous and allow_fallback:
                        try:
                            restored = self._load(previous)
                            if self.pin and Version(restored.version) != Version(self.pin):
                                raise EngineError("Previous engine does not match configured pin.")
                            with self._lock:
                                current_state = self._state()
                                if self._decision(current_state) != self._decision(state):
                                    # Respect a later manual choice, even unpin or
                                    # channel changes that leave the pointer alone.
                                    # Re-resolve it without automatically rewriting it.
                                    allow_fallback = False
                                    continue
                                current_state["policy"] = {
                                    **current_state["policy"],
                                    "pin": _valid_version(restored.version),
                                }
                                current_state.update(
                                    current=previous,
                                    previous=generation,
                                    last_error=_safe_error(exc),
                                )
                                self._write_state(current_state)
                            return restored
                        except _EngineProcessError:
                            raise
                        except (EngineError, LockError, OSError) as fallback_error:
                            failure = EngineError(_safe_error(fallback_error))
            if offline:
                raise EngineError(
                    "No usable managed engine is available offline. "
                    f"{failure or 'Run ytp engine update online first.'}"
                )
            return self.update()
        raise EngineError("Engine selection changed repeatedly; retry the operation.")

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
        if self.system_certs:
            env["UV_SYSTEM_CERTS"] = "true"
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
        if remaining < _MIN_COMMAND_TIMEOUT:
            raise EngineError("Engine installation has insufficient time budget remaining.")
        try:
            return _run(
                (*self._uv_command(), "--no-config", "--no-progress", "--color", "never", *args),
                timeout=remaining,
                env=self._installer_env(),
                cwd=self.home,
            )
        except EngineError as error:
            if isinstance(error, _EngineProcessError) or not is_certificate_error(str(error)):
                raise
            raise EngineError(
                certificate_diagnostic(str(error), system_certs=self.system_certs)
            ) from error

    def _report_progress(self, message: str) -> None:
        if not self._background:
            self._progress(message)

    def _probe(self, command: tuple[str, ...]) -> str:
        """Keep validation inside an active installation's remaining budget."""
        timeout = _PROBE_TIMEOUT
        if self._deadline is not None:
            remaining = self._deadline - time.monotonic()
            if remaining < _MIN_COMMAND_TIMEOUT:
                raise EngineError("Engine installation has insufficient time budget remaining.")
            timeout = min(timeout, remaining)
        return _run(command, timeout=timeout)

    def _build(self, version: str | None, channel: str) -> str:
        self._report_progress(f"Preparing Python {self.python} for the managed download engine...")
        generation = uuid.uuid4().hex
        self._candidate_generation = generation
        directory = self._generation_dir(generation)
        # Do not pre-create the venv itself and do not rename it after creation.
        directory.parent.mkdir(parents=True, exist_ok=True)
        self._uv(
            "venv", "--no-project", "--managed-python", "--python", self.python, str(directory)
        )
        self._report_progress("Installing yt-dlp, JavaScript support, and Deno...")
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
        self._report_progress("Checking the new download engine...")
        metadata = json.loads(
            self._probe(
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
        help_output = self._probe((*base, "--help"))
        missing = [option for option in _REQUIRED_OPTIONS if option not in help_output]
        if missing:
            raise EngineError(f"yt-dlp lacks required options: {', '.join(missing)}")
        self._probe((str(deno), "--version"))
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
        expected_decision: tuple | None = None,
    ) -> Engine:
        if self.provider != "managed":
            raise EngineError(
                "The system engine is externally managed; update it with its installer."
            )
        self._plugin_args()
        self.home.mkdir(parents=True, exist_ok=True)
        with self._lock:
            state = self._state()
            self._apply_policy(state)
            if background and (self.pin or self._decision(state) != expected_decision):
                current = state.get("current")
                if not current:
                    raise EngineError("The engine decision changed during the update check.")
                return self._load(current)
            selected_channel = channel or self.channel
            if selected_channel not in _CHANNELS:
                raise EngineError("Engine channel must be 'stable' or 'nightly'.")
            version = _valid_version(version) if version else self.pin
            if self.pin and version != self.pin and not pin_after:
                raise EngineError(
                    "Requested version conflicts with the configured pin; unpin it first."
                )
            self._deadline = time.monotonic() + _UPDATE_TIMEOUT
            self._candidate_generation = None
            cleanup_candidate = True
            previous_background = self._background
            self._background = background
            try:
                generation = self._build(version, selected_channel)
                engine = self._load(generation)
                if pin_after:
                    state["policy"] = {**state["policy"], "pin": version}
                state.update(
                    current=generation,
                    previous=state.get("current"),
                    checked_at=time.time(),
                    last_error=None,
                )
                self._write_state(state)
                self._report_progress(f"Managed download engine ready: yt-dlp {engine.version}.")
                return engine
            except (EngineError, OSError, ValueError) as exc:
                if isinstance(exc, _EngineProcessError):
                    # Its supervisor retains the engine lock while stopping
                    # writers. Leave their files in place until that is proven.
                    cleanup_candidate = False
                # Preserve the original error if saving diagnostic evidence also
                # fails. Read back first: an error after replace may have committed
                # the complete new decision already, which must not be undone.
                with suppress(EngineError, OSError, ValueError):
                    observed = self._state()
                    self._apply_policy(observed)
                    observed.update(checked_at=time.time(), last_error=_safe_error(exc))
                    self._write_state(observed, decision=False)
                if isinstance(exc, _EngineProcessError):
                    raise
                raise EngineError(_safe_error(exc)) from exc
            finally:
                self._background = previous_background
                self._deadline = None
                if self._candidate_generation is not None:
                    unfinished = self._generation_dir(self._candidate_generation)
                    if cleanup_candidate and not (unfinished / "ready.json").exists():
                        # Owned installer processes have stopped before _build
                        # returns an error. Ready generations are always retained.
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
            state["policy"] = {**state["policy"], "pin": _valid_version(engine.version)}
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
        state = self._state() if self.provider == "managed" else {}
        if state:
            self._apply_policy(state)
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

    def health(self) -> dict[str, Any]:
        """Probe the selected engine offline without install, fallback, or writes."""
        result: dict[str, Any] = {"provider": self.provider, "home": str(self.home)}
        deadline = time.monotonic() + _PROBE_TIMEOUT

        def probe(command: tuple[str, ...]) -> str:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise EngineError("Engine health check exceeded its time budget.")
            return _run(command, timeout=remaining)

        try:
            result = self.status()
            self._plugin_args()
            if self.provider == "managed":
                generation = result.get("current")
                if not generation:
                    if self.pin or result.get("previous"):
                        raise EngineError(
                            "No selected managed engine satisfies the explicit policy."
                        )
                    result["health"] = {"status": "uninstalled"}
                    return result
                engine = self._load(generation, probe=False)
            else:
                engine = self._system(probe=False)
            version = _valid_version(probe((*engine.command, "--version")))
            if engine.provider == "managed":
                if Version(version) != Version(engine.version):
                    raise EngineError(
                        "Engine version differs from the installed generation manifest."
                    )
                if self.pin and Version(version) != Version(self.pin):
                    raise EngineError(f"Installed engine does not match configured pin {self.pin}.")
            help_output = probe((*engine.command, "--help"))
            missing = [option for option in _REQUIRED_OPTIONS if option not in help_output]
            if missing:
                raise EngineError(f"yt-dlp lacks required options: {', '.join(missing)}")
            if engine.provider == "managed":
                manifest = self._manifest(engine.generation)
                deno = self._generation_dir(engine.generation) / manifest["deno_relative_path"]
                probe((str(deno), "--version"))
            result["health"] = {
                "status": "healthy",
                "version": version,
                "generation": engine.generation,
            }
        except (EngineError, OSError, ValueError) as exc:
            result["health"] = {"status": "broken", "error": _safe_error(exc)}
        return result

    def _latest_version(self) -> str:
        # urllib's timeout bounds socket inactivity, not DNS resolution or a
        # response that keeps supplying bytes. Give the whole request an owned
        # process deadline so those cases cannot retain the worker lock forever.
        return _valid_version(
            _run(
                (
                    sys.executable,
                    "-I",
                    "-m",
                    "ytp._update",
                    "--check-version",
                    "--channel",
                    self.channel,
                ),
                timeout=_CHECK_TIMEOUT,
            )
        )

    def background_update(self) -> None:
        """Worker entry point. A lock prevents duplicate network checks/installers."""
        self._refresh_policy()
        if self.provider != "managed" or self.pin or not self.auto_update:
            return
        self.home.mkdir(parents=True, exist_ok=True)
        with FileLock(self.home / "update-worker.lock", timeout=0):
            state = self._state()
            self._apply_policy(state)
            if self.pin:
                return
            if time.time() - state.get("checked_at", 0) < self.update_interval:
                return
            channel = self.channel
            decision = self._decision(state)
            try:
                latest = self._latest_version()
                current = state.get("current")
                if current and Version(self._manifest(current)["version"]) == Version(latest):
                    with FileLock(self.home / "engine.lock", timeout=0):
                        state = self._state()
                        if self._decision(state) != decision:
                            return
                        state.update(checked_at=time.time(), last_error=None)
                        self._write_state(state, decision=False)
                    return
            except (EngineError, OSError, ValueError, LockError) as exc:
                # A completed check belongs only to the decision it observed.
                # An old failure must not throttle a later channel/pin choice.
                with FileLock(self.home / "engine.lock", timeout=0):
                    state = self._state()
                    if self._decision(state) != decision:
                        return
                    state.update(checked_at=time.time(), last_error=_safe_error(exc))
                    self._write_state(state, decision=False)
                return
            # Installation records its own error while holding the engine lock.
            # Do not duplicate that write after a later manual choice can commit.
            with suppress(EngineError, OSError, ValueError, LockError):
                self._update(
                    version=latest,
                    channel=channel,
                    background=True,
                    expected_decision=decision,
                )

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
        if self.system_certs:
            command.append("--system-certs")
        kwargs: dict[str, Any] = (
            {"start_new_session": True}
            if os.name != "nt"
            else {
                "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS,
            }
        )
        worker = None
        launched = threading.Event()

        def reap() -> None:
            launched.wait()
            if worker is not None:
                worker.wait()

        try:
            # Establish the reaper before launching. Thread exhaustion must not
            # abort the foreground command or leave a started child unreaped.
            threading.Thread(target=reap, daemon=True).start()
            worker = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                **kwargs,
            )
        except OSError, RuntimeError:
            # Never turn a successful user operation into an updater failure.
            return False
        finally:
            # Release the waiter after either launch or failed process creation.
            launched.set()
        return True
