"""Resolve external media tools without installing or changing them."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .common import sanitize_text


@dataclass(frozen=True)
class ToolCheck:
    name: str
    path: str | None
    available: bool
    version: str | None = None
    error: str | None = None


def _check(name: str, path: Path | None, *, probe: bool) -> ToolCheck:
    if path is None:
        return ToolCheck(name, None, False, error=f"{name} was not found on PATH")
    executable = str(path)
    if not path.is_file():
        return ToolCheck(name, executable, False, error=f"{name} executable is missing: {path}")
    if not os.access(path, os.X_OK):
        return ToolCheck(name, executable, False, error=f"{name} is not executable: {path}")
    if not probe:
        return ToolCheck(name, executable, True)
    try:
        result = subprocess.run(
            [executable, "-version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ToolCheck(name, executable, False, error=f"{name} version check timed out")
    except OSError as error:
        return ToolCheck(name, executable, False, error=f"Cannot execute {name}: {error}")
    if result.returncode:
        return ToolCheck(
            name,
            executable,
            False,
            error=f"{name} version check failed with exit status {result.returncode}",
        )
    version = next(
        (
            sanitize_text(line)[:240]
            for line in result.stdout.splitlines()
            if line.lower().startswith(f"{name} version ")
        ),
        None,
    )
    if version is None:
        return ToolCheck(
            name, executable, False, error=f"Executable did not identify itself as {name}"
        )
    return ToolCheck(name, executable, True, version=version)


def media_tools(location: str | Path | None = None, *, probe: bool = False) -> dict[str, ToolCheck]:
    """Resolve a configured FFmpeg file/directory, or use PATH when unconfigured.

    An explicit location is authoritative: a missing tool in that bundle is not
    silently replaced with an unrelated PATH installation. Probes are local,
    bounded version requests and never install an engine or download media.
    """
    names = ("ffmpeg", "ffprobe")
    if location is None:
        return {
            name: _check(name, Path(found) if (found := shutil.which(name)) else None, probe=probe)
            for name in names
        }
    configured = Path(location).expanduser().resolve()
    if not configured.exists():
        return {
            name: ToolCheck(
                name,
                None,
                False,
                error=f"Configured FFmpeg location does not exist: {configured}",
            )
            for name in names
        }
    suffix = ".exe" if os.name == "nt" else ""
    if configured.is_dir():
        paths = {name: configured / f"{name}{suffix}" for name in names}
    else:
        paths = {"ffmpeg": configured, "ffprobe": configured.parent / f"ffprobe{suffix}"}
    return {name: _check(name, paths[name], probe=probe) for name in names}
