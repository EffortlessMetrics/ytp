"""Sanitized metadata persistence at the managed subprocess boundary."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .common import YTPError, atomic_json, safe_relative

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
    return str(path)
