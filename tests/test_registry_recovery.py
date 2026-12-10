from __future__ import annotations

import json
from dataclasses import replace

import pytest

from ytp.archive import Archive
from ytp.common import YTPError
from ytp.config import Settings
from ytp.service import Application
from ytp.sources import normalize_source

VIDEO = "https://www.youtube.com/watch?v=abcdefghijk"


@pytest.fixture
def settings(tmp_path):
    return Settings(config_file=tmp_path / "config.toml", data_dir=tmp_path / "state")


def existing_media(root):
    root.mkdir()
    media = root / "saved.mp4"
    media.write_bytes(b"existing media remains unchanged")
    sidecar = root / "saved.info.json"
    sidecar.write_text(
        json.dumps(
            {
                "id": "abcdefghijk",
                "extractor_key": "Youtube",
                "webpage_url": VIDEO,
                "title": "Saved video",
                "ext": "mp4",
                "vcodec": "avc1",
            }
        ),
        encoding="utf-8",
    )
    return {path: path.read_bytes() for path in (media, sidecar)}


@pytest.mark.parametrize("contents", ["[]\n", "null\n", "42\n", '{"relative-path": {}}\n', "{\n"])
def test_invalid_registry_does_not_undo_adoption_or_replace_registry(settings, tmp_path, contents):
    settings.data_dir.mkdir()
    registry = settings.data_dir / "archives.json"
    registry.write_text(contents, encoding="utf-8")
    root = tmp_path / "archive"
    files = existing_media(root)
    messages = []
    result = Application(settings, progress=messages.append).adopt(root, VIDEO)
    assert result["adopted"] == 1
    assert Archive.open(root).status()["acquisitions"] == {"complete": 1}
    assert registry.read_text(encoding="utf-8") == contents
    assert {path: path.read_bytes() for path in files} == files
    assert any("register" in message.lower() and str(root) in message for message in messages)


@pytest.mark.parametrize("contents", ["[]", "null", "42", '{"relative-path": {}}'])
def test_explicit_registered_inventory_rejects_invalid_registry_shapes(settings, contents):
    settings.data_dir.mkdir()
    (settings.data_dir / "archives.json").write_text(contents, encoding="utf-8")
    with pytest.raises(YTPError, match="[Rr]egistry"):
        Application(settings).registered_archives()


def test_configured_root_uses_manifest_when_advisory_registry_is_broken(settings, tmp_path):
    configured = replace(settings, archive_root=tmp_path / "collections")
    archive = Archive.create(configured.archive_root / "channel", VIDEO, "video")
    configured.data_dir.mkdir()
    registry = configured.data_dir / "archives.json"
    registry.write_text("{\n", encoding="utf-8")
    messages = []
    found = Application(configured, progress=messages.append)._registered_archive(
        normalize_source(VIDEO)
    )
    assert found is not None and found.root == archive.root
    assert registry.read_text(encoding="utf-8") == "{\n"
    assert messages


def test_registration_io_failure_keeps_successful_result_and_existing_registry(
    settings, tmp_path, monkeypatch
):
    settings.data_dir.mkdir()
    registry = settings.data_dir / "archives.json"
    registry.write_text("{}\n", encoding="utf-8")
    root = tmp_path / "archive"
    existing_media(root)
    messages = []

    def cannot_save(path, value):
        assert path == registry
        raise OSError("No space left on registry volume")

    monkeypatch.setattr("ytp.service.atomic_json", cannot_save)
    result = Application(settings, progress=messages.append).adopt(root, VIDEO)
    assert result["adopted"] == 1
    assert Archive.open(root).status()["acquisitions"] == {"complete": 1}
    assert registry.read_text(encoding="utf-8") == "{}\n"
    assert any("register" in message.lower() for message in messages)


def test_successful_registration_preserves_other_archives(settings, tmp_path):
    first = Archive.create(tmp_path / "first", VIDEO, "video")
    second = Archive.create(tmp_path / "second", VIDEO, "video")
    app = Application(settings)
    app._register(first)
    app._register(second)
    assert app.registered_archives() == [first.root, second.root]
