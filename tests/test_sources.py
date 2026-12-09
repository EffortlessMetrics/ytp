import pytest

from ytp.sources import SourceError, item_from_info, normalize_source


def test_watch_playlist_context_defaults_to_one_video():
    source = normalize_source("https://www.youtube.com/watch?v=abcdefghijk&list=PLexample&index=4")
    assert source.kind == "video"
    assert source.url == "https://www.youtube.com/watch?v=abcdefghijk"
    playlist = normalize_source(source.url + "&list=PLexample", "playlist")
    assert playlist.kind == "playlist"
    assert playlist.source_id == "PLexample"
    assert playlist.url == "https://www.youtube.com/playlist?list=PLexample"


def test_channel_and_section_intent():
    channel = normalize_source("@example")
    assert channel.targets == (
        "https://www.youtube.com/@example/videos",
        "https://www.youtube.com/@example/shorts",
        "https://www.youtube.com/@example/streams",
    )
    section = normalize_source("https://youtube.com/channel/UCexample/streams")
    assert section.kind == "section"
    assert section.section == "streams"
    assert section.source_id == "UCexample"
    assert len(normalize_source(section.url, "channel").targets) == 3


def test_shorts_evidence_is_not_duration_inference():
    source = normalize_source("https://youtube.com/shorts/abcdefghijk")
    assert source.kind == "video"
    assert source.section == "shorts"
    item = item_from_info({"id": "abcdefghijk", "ie_key": "Youtube", "duration": 20})
    assert item["section"] is None
    assert item["webpage_url"] == "https://www.youtube.com/watch?v=abcdefghijk"


def test_generic_signed_url_is_preserved_for_execution():
    url = "https://media.example.test/clip.mp4?signature=abc&expires=123"
    assert normalize_source(url).url == url


@pytest.mark.parametrize(
    "source",
    [
        "file:///etc/passwd",
        "ftp://example.test/movie",
        "--exec=something",
        "https://user:secret@example.test/movie",
        "https://example.test:wrong/movie",
        "https://example.test/a\n--exec",
    ],
)
def test_invalid_sources_fail_before_execution(source):
    with pytest.raises(SourceError):
        normalize_source(source)


@pytest.mark.parametrize(
    "source,kind",
    [
        ("https://youtube.com/watch?v=abcdefghijk", "channel"),
        ("https://youtube.com/@example", "video"),
        ("https://youtube.com/watch?v=abcdefghijk", "playlist"),
        ("https://youtube.com/@example", "section"),
    ],
)
def test_conflicting_intent_is_an_error(source, kind):
    with pytest.raises(SourceError):
        normalize_source(source, kind)


def test_item_projection_drops_temporary_format_urls_and_keeps_occurrence():
    result = item_from_info(
        {
            "id": "abcdefghijk",
            "ie_key": "Youtube",
            "playlist_index": 7,
            "url": "https://signed.example.test/media?token=secret",
            "formats": [{"url": "https://signed.example.test/media?token=secret"}],
        },
        section="videos",
        source_url="https://youtube.com/@example/videos",
    )
    assert result["playlist_index"] == 7
    assert result["section"] == "videos"
    assert "formats" not in result
    assert "token" not in str(result)


def test_generic_projection_does_not_promote_a_format_url_into_an_item_locator():
    source = "https://example.test/collection"
    item = item_from_info(
        {
            "id": "first",
            "extractor_key": "HTML5MediaEmbed",
            "url": "https://cdn.example.test/media?token=temporary",
        },
        source_url=source,
    )
    assert item["webpage_url"] == source
    assert "token" not in str(item)


def test_typed_flat_url_entry_preserves_its_individual_locator():
    url = "https://example.test/items/first"
    item = item_from_info(
        {"_type": "url", "id": "first", "ie_key": "Example", "url": url},
        source_url="https://example.test/collection",
    )
    assert item["webpage_url"] == url
