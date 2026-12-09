"""Explicit source intent; no title, duration, or listening-history guesses."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from .common import YTPError


class SourceError(YTPError):
    pass


@dataclass(frozen=True)
class Source:
    url: str
    kind: str
    section: str | None = None
    source_id: str | None = None
    targets: tuple[str, ...] = ()


YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
    "youtu.be",
    "www.youtu.be",
}
SECTIONS = ("videos", "shorts", "streams")
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")


def normalize_source(value: str, kind: str = "auto") -> Source:
    """Normalize YouTube's ambiguous links without changing generic signed URLs.

    A watch URL with a playlist parameter means one video unless the caller asks
    for the playlist. Channel scans have three explicit observation scopes. This
    describes the surfaces scanned, not a claim that YouTube exposes every item.
    """
    if kind not in {"auto", "video", "playlist", "channel", "section"}:
        raise SourceError(f"Unknown source kind: {kind}")
    value = value.strip()
    if not value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise SourceError("Supply a nonempty HTTP(S) URL without control characters.")
    if value.startswith("@"):
        value = f"https://www.youtube.com/{value}"
    elif _VIDEO_ID.fullmatch(value):
        value = f"https://www.youtube.com/watch?v={value}"
    elif value.split("/", 1)[0].lower() in YOUTUBE_HOSTS:
        value = f"https://{value}"
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        _ = parsed.port  # Validate the port before handing it to another process.
    except ValueError as error:
        raise SourceError("The source URL is malformed.") from error
    if parsed.scheme not in {"http", "https"} or not host:
        raise SourceError("YTP accepts HTTP(S) URLs. Use `ytp run` for other yt-dlp inputs.")
    if parsed.username is not None or parsed.password is not None:
        raise SourceError("Put credentials in an authentication profile, not in the URL.")
    if host not in YOUTUBE_HOSTS:
        if kind in {"channel", "section"}:
            raise SourceError("Channel and section intent currently applies to YouTube URLs.")
        clean = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
        return Source(clean, "video" if kind == "auto" else kind, targets=(clean,))

    parts = [part for part in parsed.path.split("/") if part]
    query = parse_qs(parsed.query)
    playlist_id = query.get("list", [None])[0]
    video_id: str | None = None
    section: str | None = None
    if host.endswith("youtu.be") and parts:
        video_id = parts[0]
    elif parts and parts[0] == "watch":
        video_id = query.get("v", [None])[0]
    elif len(parts) >= 2 and parts[0] in {"shorts", "live", "embed", "v"}:
        video_id = parts[1]
        section = {"shorts": "shorts", "live": "streams"}.get(parts[0])

    if kind == "playlist" or (kind == "auto" and not video_id and playlist_id):
        if not playlist_id:
            raise SourceError("Playlist intent requires a YouTube URL with a list parameter.")
        url = "https://www.youtube.com/playlist?" + urlencode({"list": playlist_id})
        return Source(url, "playlist", source_id=playlist_id, targets=(url,))
    if video_id:
        if kind in {"channel", "section"}:
            raise SourceError("A video URL cannot identify a channel. Supply the channel URL.")
        if not _VIDEO_ID.fullmatch(video_id):
            raise SourceError("The YouTube video ID is malformed.")
        url = "https://www.youtube.com/watch?" + urlencode({"v": video_id})
        return Source(url, "video", section, video_id, (url,))

    channel_parts: list[str] = []
    source_id = None
    if parts and parts[0].startswith("@") and len(parts[0]) > 1:
        channel_parts = parts[:1]
    elif len(parts) >= 2 and parts[0] in {"channel", "user", "c"}:
        channel_parts = parts[:2]
        if parts[0] == "channel":
            source_id = parts[1]
    if channel_parts:
        if kind == "video":
            raise SourceError("This is a channel URL. Supply a video URL or change --as.")
        remaining = parts[len(channel_parts) :]
        if remaining and remaining[0] in SECTIONS:
            section = remaining[0]
        elif remaining and remaining[0] not in {"featured", "about"}:
            raise SourceError("Use a channel root, videos, shorts, or streams URL.")
        base = "https://www.youtube.com/" + "/".join(channel_parts)
        if section and kind != "channel":
            url = f"{base}/{section}"
            return Source(url, "section", section, source_id, (url,))
        if kind == "section":
            raise SourceError("Section intent requires a videos, shorts, or streams URL.")
        return Source(
            base,
            "channel",
            source_id=source_id,
            targets=tuple(f"{base}/{name}" for name in SECTIONS),
        )
    raise SourceError("Supply a YouTube video, playlist, channel, or section URL.")


def item_from_info(
    info: dict,
    *,
    section: str | None = None,
    source_url: str | None = None,
    position: int | None = None,
) -> dict:
    """Keep useful archival identity, without signed format URLs or cookie data."""
    extractor = (
        info.get("extractor_key") or info.get("ie_key") or info.get("extractor") or "generic"
    )
    media_id = str(info.get("id") or "")
    url = info.get("webpage_url") or info.get("original_url")
    if not url:
        # A flat URL entry names an extraction target. A full media record's
        # `url` instead names a format and may expire; re-extract the original
        # source rather than turning that temporary URL into archive identity.
        url = info.get("url") if info.get("_type") in {"url", "url_transparent"} else source_url
    if str(extractor).lower() == "youtube" and _VIDEO_ID.fullmatch(media_id):
        url = "https://www.youtube.com/watch?" + urlencode({"v": media_id})
    return {
        "id": media_id,
        "extractor_key": str(extractor),
        "webpage_url": url,
        "title": info.get("title") or media_id,
        "live_status": info.get("live_status"),
        "section": section,
        "playlist_index": info.get("playlist_index") or position,
        "source_url": source_url,
        "channel_id": info.get("channel_id"),
        "playlist_id": info.get("playlist_id"),
        "upload_date": info.get("upload_date"),
        "availability": info.get("availability"),
    }
