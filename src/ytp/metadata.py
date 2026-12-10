"""Sanitized metadata persistence at the managed subprocess boundary."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from .common import YTPError, atomic_json, safe_relative


class MetadataError(YTPError):
    """An existing sidecar cannot substantiate the current acquisition."""


class MetadataIdentityError(MetadataError):
    """An existing sidecar describes a different item."""


_MAX_EXISTING_SIDECAR_BYTES = 16 * 1024 * 1024

# Request state is not archival metadata. Remove entire header maps because an
# extractor can put credentials in a site-specific header, not just Authorization.
_REQUEST_FIELDS = {
    "cookie",
    "cookie2",
    "cookies",
    "cookiejar",
    "cookie-jar",
    "set-cookie",
    "set-cookie2",
    "headers",
    "http-headers",
    "request-headers",
    "response-headers",
    "authorization",
    "proxy-authorization",
    "password",
    "video-password",
}
_TRANSIENT_FIELDS = {
    "requested_downloads",
    "requested_formats",
    "requested_subtitles",
    "requested_entries",
    "entries",
    "filepath",
    "_filename",
    "filename",
    "infojson_filename",
    "original_url",
    "playlist_autonumber",
    "urls",
    "formats_table",
    "thumbnails_table",
    "subtitles_table",
    "automatic_captions_table",
}


def without_request_secrets(value: Any) -> Any:
    """Remove request credentials recursively, including nested format metadata."""
    if isinstance(value, dict):
        return {
            key: without_request_secrets(item)
            for key, item in value.items()
            if key.lower().replace("_", "-").strip("-") not in _REQUEST_FIELDS
            and not key.startswith("__")
        }
    if isinstance(value, list):
        return [without_request_secrets(item) for item in value]
    return value


def sidecar_path(event: dict) -> str | None:
    """Derive a sidecar name from the engine's reported media filename."""
    value = event.get("infojson_filename")
    if isinstance(value, str) and value:
        return value
    filename = event.get("filename")
    if not isinstance(filename, str) or not filename:
        return None
    # Literal/custom extensions are retained unless they match the media ext.
    # For example release.v1 + wav yields release.v1.info.json, not release.info.json.
    path = Path(filename)
    suffix = path.suffix
    extension = event.get("ext")
    if suffix and (not extension or suffix[1:] == extension):
        filename = str(path.with_suffix(""))
    return f"{filename}.info.json"


def _validate_existing_sidecar(path: Path, event: dict) -> dict[str, Any]:
    """Read bounded existing metadata and optionally check its item identity."""
    if not path.is_file():
        raise MetadataError("Existing information sidecar is not a regular file; preserved.")
    # A sidecar can be replaced after the path check. On POSIX, nonblocking
    # open prevents a replacement FIFO from waiting for a writer outside the
    # engine deadline; the descriptor check rejects it before any read.
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise MetadataError("Existing information sidecar is not a regular file; preserved.")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            content = stream.read(_MAX_EXISTING_SIDECAR_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(content) > _MAX_EXISTING_SIDECAR_BYTES:
        raise MetadataError("Existing information sidecar is too large to validate; preserved.")
    try:
        metadata = json.loads(content)
    except ValueError, UnicodeError, RecursionError:
        raise MetadataError("Existing information sidecar is not valid JSON; preserved.") from None
    if not isinstance(metadata, dict):
        raise MetadataError("Existing information sidecar is not a JSON object; preserved.")

    expected_id, recorded_id = event.get("id"), metadata.get("id")
    if expected_id is not None and not recorded_id:
        raise MetadataError("Existing information sidecar has no media identity; preserved.")

    def extractor(info: dict) -> str:
        return str(
            info.get("extractor_key") or info.get("ie_key") or info.get("extractor") or ""
        ).lower()

    expected_extractor, recorded_extractor = extractor(event), extractor(metadata)
    expected_url, recorded_url = event.get("webpage_url"), metadata.get("webpage_url")
    if (
        (
            expected_id is not None
            and recorded_id is not None
            and str(expected_id) != str(recorded_id)
        )
        or (expected_extractor and recorded_extractor and expected_extractor != recorded_extractor)
        or (
            expected_extractor == "generic"
            and expected_url
            and recorded_url
            and expected_url != recorded_url
        )
    ):
        raise MetadataIdentityError(
            "Existing information sidecar describes a different media identity; preserved."
        )
    return metadata


def write_sidecar(root: Path, event: dict) -> str | None:
    """Write sanitized metadata after the engine exits, under its destination lock.

    Existing sidecars belong to their owner and are not rewritten. Publication
    also refuses a competing file created after the initial existence check.
    """
    value = sidecar_path(event)
    if value is None:
        return None
    if "\0" in value:
        raise YTPError("The engine reported an invalid metadata sidecar path")
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    safe_relative(root, path)
    if not path.name.endswith(".info.json"):
        raise YTPError("The engine reported an invalid metadata sidecar path")
    if not path.exists() and not path.is_symlink():
        metadata = {
            key: value
            for key, value in without_request_secrets(event).items()
            if key not in _TRANSIENT_FIELDS and value is not None
        }
        metadata.setdefault("_type", "video")
        atomic_json(path, metadata, overwrite=False)
    else:
        _validate_existing_sidecar(path, event)
    return str(path)
