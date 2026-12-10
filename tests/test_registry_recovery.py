from __future__ import annotations

import json
from dataclasses import replace

import pytest

from ytp import cli
from ytp.archive import Archive
from ytp.common import YTPError
from ytp.config import Settings
from ytp.service import Application
from ytp.sources import normalize_source

VIDEO = "https://www.youtube.com/watch?v=abcdefghijk"
OTHER_VIDEO = "https://www.youtube.com/watch?v=lmnopqrstuv"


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


@pytest.mark.parametrize("source_url", [VIDEO, OTHER_VIDEO], ids=["matching", "unrelated"])
@pytest.mark.parametrize("source_kind", [[], {}, None, 42], ids=["list", "dict", "null", "number"])
def test_invalid_candidate_identity_is_json_error_before_discovery(
    settings, tmp_path, monkeypatch, capsys, source_url, source_kind
):
    configured = replace(settings, archive_root=tmp_path / "collections")
    archive = Archive.create(configured.archive_root / "damaged", source_url, "video")
    archive.manifest_path.write_text(
        json.dumps({**archive.manifest, "source_kind": source_kind}), encoding="utf-8"
    )
    configured.data_dir.mkdir()
    (configured.data_dir / "archives.json").write_text("{\n", encoding="utf-8")
    configured.config_file.write_text(
        "schema_version = 1\n[archive]\nroot = " + json.dumps(str(configured.archive_root)) + "\n",
        encoding="utf-8",
    )
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

    def no_discovery(*args, **kwargs):
        pytest.fail("An invalid candidate must fail before discovery or new archive creation")

    monkeypatch.setattr(Application, "inspect", no_discovery)
    code = cli.main(
        [
            "--config",
            str(configured.config_file),
            "--data-dir",
            str(configured.data_dir),
            "--json",
            "archive",
            VIDEO,
        ]
    )

    assert code == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "schema_version": 1,
        "error": "Archive source identity is invalid",
    }
    assert "Traceback" not in captured.err
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before
    assert list(configured.archive_root.iterdir()) == [archive.root]
    assert not configured.engine_home.exists()


@pytest.mark.parametrize("registry_state", ["missing", "stale", "broken"])
def test_configured_root_finds_healthy_archive_after_stale_and_unrelated_candidates(
    settings, tmp_path, registry_state
):
    configured = replace(settings, archive_root=tmp_path / "collections")
    unrelated = Archive.create(configured.archive_root / "unrelated", OTHER_VIDEO, "video")
    stale = configured.archive_root / "stale"
    stale.mkdir()
    healthy = Archive.create(configured.archive_root / "healthy", VIDEO, "video")
    outside = Archive.create(tmp_path / "outside", VIDEO, "video")
    if registry_state != "missing":
        configured.data_dir.mkdir()
        registry = configured.data_dir / "archives.json"
        registry.write_text(
            "{\n"
            if registry_state == "broken"
            else json.dumps(
                {
                    str(configured.archive_root / "missing"): {},
                    str(stale): {},
                    str(unrelated.root): {},
                    str(outside.root): {},
                }
            ),
            encoding="utf-8",
        )
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

    found = Application(configured)._registered_archive(normalize_source(VIDEO))

    assert found is not None and found.root == healthy.root
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before
    assert not configured.engine_home.exists()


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
