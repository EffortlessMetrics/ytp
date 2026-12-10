"""Archive boundaries for initial and explicitly requested adoption of existing files."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ytp import cli
from ytp.archive import Archive, ArchiveError, item_key
from ytp.common import atomic_json


@pytest.fixture
def archive(tmp_path: Path) -> Archive:
    return Archive.create(tmp_path / "archive", "https://example.test/channel", "channel")


def item(identity: str = "alpha", **updates: object) -> dict:
    return {
        "extractor_key": "Youtube",
        "id": identity,
        "title": identity,
        "webpage_url": f"https://example.test/watch?v={identity}",
        **updates,
    }


def legacy_files(directory: Path, media_item: dict) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    sidecar = directory / f"{media_item['id']}.info.json"
    media = directory / f"{media_item['id']}.mp4"
    sidecar.write_text(json.dumps(media_item), encoding="utf-8")
    media.write_bytes(b"legacy media bytes")
    return sidecar, media


def symlink_or_skip(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError, NotImplementedError:
        pytest.skip("This environment cannot create symlinks")


def test_initial_marker_durably_includes_pending_adoption_and_acquisition_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "interrupted"
    options = ("--write-description", "--write-thumbnail", "--no-write-subs")

    def interrupt_after_marker(path, data):
        atomic_json(path, data)
        raise KeyboardInterrupt

    monkeypatch.setattr("ytp.archive.atomic_json", interrupt_after_marker)
    with pytest.raises(KeyboardInterrupt):
        Archive.create(
            root,
            "https://example.test/channel",
            "channel",
            recipe="audio",
            pending_adoption=True,
            auth_profile="browser-profile",
            recipe_options=options,
            adoption_item_keys={"youtube:beta", "youtube:alpha"},
        )

    reopened = Archive.open(root)
    assert reopened.manifest["pending_adoption"] is True
    assert reopened.manifest["adoption_item_keys"] == ["youtube:alpha", "youtube:beta"]
    assert reopened.manifest["auth_profile"] == "browser-profile"
    assert reopened.manifest["recipe_options"] == {"audio": list(options)}
    assert reopened.status()["items"] == 0


@pytest.mark.parametrize("selected", [{"youtube:alpha"}, set()])
def test_filtered_adoption_records_only_selected_items(
    archive: Archive, selected: set[str]
) -> None:
    paths = [*legacy_files(archive.root, item()), *legacy_files(archive.root, item("beta"))]
    unrelated_metadata = archive.root / "gamma.info.json"
    unrelated_metadata.write_text(json.dumps(item("gamma")), encoding="utf-8")
    ledger = archive.root / "downloaded.txt"
    ledger.write_text("youtube alpha\nyoutube beta\nyoutube gamma\n", encoding="utf-8")
    paths.extend([unrelated_metadata, ledger])
    before = {path: path.read_bytes() for path in paths}

    result = archive.adopt(item_keys=selected)

    assert result["adopted"] == len(selected)
    assert result["metadata_only"] == result["invalid"] == result["ledger_invalid"] == 0
    assert result["legacy_ledger"] == {"entries": len(selected), "unverified": 0}
    assert archive.status()["items"] == len(selected)
    with archive._connection() as db:
        assert {row[0] for row in db.execute("SELECT item_key FROM occurrences")} == selected
        assert {row[0] for row in db.execute("SELECT item_key FROM acquisitions")} == selected
    assert {path: path.read_bytes() for path in paths} == before


def test_filtered_adoption_does_not_guess_generic_ledger_identity(archive: Archive) -> None:
    generic = item(extractor_key="Generic", webpage_url="https://example.test/alpha")
    legacy_files(archive.root, generic)
    (archive.root / "downloaded.txt").write_text("generic alpha\n", encoding="utf-8")

    result = archive.adopt(item_keys={item_key(generic)})

    assert result["adopted"] == 1
    assert result["legacy_ledger"] == {"entries": 0, "unverified": 0}


@pytest.mark.parametrize("extractor", ["Youtube", "Generic"])
@pytest.mark.parametrize("extension", ["mp3", "m4a", "webm", "mp4"])
@pytest.mark.parametrize("filtered", [False, True])
def test_audio_conversion_cannot_satisfy_a_known_video_original(
    archive: Archive, extractor: str, extension: str, filtered: bool
) -> None:
    metadata = item(
        extractor_key=extractor,
        webpage_url="https://www.youtube.com/watch?v=alpha"
        if extractor == "Youtube"
        else "https://example.test/video/alpha",
        vcodec="none",
        acodec={"mp3": "mp3", "webm": "opus"}.get(extension, "aac"),
        ext=extension,
        formats=[
            {"format_id": "video", "vcodec": "avc1.640028", "acodec": "none", "ext": "mp4"},
            {"format_id": "audio", "vcodec": "none", "acodec": "aac", "ext": "m4a"},
        ],
    )
    sidecar = archive.root / "alpha.info.json"
    sidecar.write_text(json.dumps(metadata), encoding="utf-8")
    audio = archive.root / f"alpha.{extension}"
    audio.write_bytes(b"the existing explicit audio conversion")
    before = {path: path.read_bytes() for path in (sidecar, audio)}

    result = archive.adopt(
        item_keys={item_key(metadata)} if filtered else None, include_ledger=False
    )

    assert result["adopted"] == 0
    assert result["metadata_only"] == 1
    assert archive.status()["acquisitions"] == {}
    assert len(archive.plan()) == 1
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("filtered", [False, True])
def test_original_generic_audio_remains_eligible_for_adoption(
    archive: Archive, filtered: bool
) -> None:
    metadata = item(
        extractor_key="Generic",
        webpage_url="https://example.test/alpha.wav",
        vcodec="none",
        acodec="pcm_s16le",
        ext="wav",
        formats=[{"format_id": "audio", "vcodec": "none", "ext": "wav"}],
    )
    (archive.root / "alpha.info.json").write_text(json.dumps(metadata), encoding="utf-8")
    (archive.root / "alpha.wav").write_bytes(b"original audio fixture")

    result = archive.adopt(
        item_keys={item_key(metadata)} if filtered else None, include_ledger=False
    )

    assert result["adopted"] == 1
    assert archive.status()["acquisitions"] == {"complete": 1}
    assert archive.plan() == []


@pytest.mark.parametrize("filtered", [False, True])
def test_audio_sidecar_does_not_describe_a_separate_video_container(
    archive: Archive, filtered: bool
) -> None:
    metadata = item(vcodec="none", acodec="opus", ext="webm")
    (archive.root / "alpha.info.json").write_text(json.dumps(metadata), encoding="utf-8")
    audio = archive.root / "alpha.webm"
    audio.write_bytes(b"audio-only WebM fixture")
    video = archive.root / "alpha.mkv"
    video.write_bytes(b"separate original-video presence fixture")

    result = archive.adopt(
        item_keys={item_key(metadata)} if filtered else None, include_ledger=False
    )

    assert result["adopted"] == 1
    with archive._connection() as db:
        paths = {row[0] for row in db.execute("SELECT path FROM artifacts WHERE role='media'")}
    assert paths == {video.name}
    assert audio.read_bytes() == b"audio-only WebM fixture"


@pytest.mark.parametrize("alias", [False, True])
@pytest.mark.parametrize("filtered", [False, True])
def test_adoption_leaves_nested_managed_archive_ownership_alone(
    archive: Archive, alias: bool, filtered: bool
) -> None:
    nested = Archive.create(archive.root / "prior-channel", archive.manifest["source_url"])
    sidecar, media = legacy_files(nested.root / "2024", item())
    assert nested.adopt()["adopted"] == 1
    nested_before = nested.database_path.read_bytes()
    if alias:
        symlink_or_skip(archive.root / sidecar.name, sidecar)
        symlink_or_skip(archive.root / media.name, media)

    result = archive.adopt(item_keys={item_key(item())} if filtered else None)

    assert result["adopted"] == result["invalid"] == result["metadata_only"] == 0
    assert archive.status()["items"] == 0
    assert archive.plan(repair=True) == []
    assert nested.status()["acquisitions"] == {"complete": 1}
    assert nested.database_path.read_bytes() == nested_before
    assert media.read_bytes() == b"legacy media bytes"


@pytest.mark.parametrize("filtered", [False, True])
def test_adoption_cannot_share_nested_media_through_an_alias(
    archive: Archive, filtered: bool
) -> None:
    nested = Archive.create(archive.root / "prior-channel", archive.manifest["source_url"])
    _, media = legacy_files(nested.root, item())
    assert nested.adopt()["adopted"] == 1
    nested_before = nested.database_path.read_bytes()
    (archive.root / "alpha.info.json").write_text(json.dumps(item()), encoding="utf-8")
    symlink_or_skip(archive.root / "alpha.mp4", media)

    result = archive.adopt(item_keys={item_key(item())} if filtered else None)

    assert result["adopted"] == result["invalid"] == 0
    assert result["metadata_only"] == 1
    assert archive.status()["acquisitions"] == {}
    assert nested.database_path.read_bytes() == nested_before
    assert media.read_bytes() == b"legacy media bytes"


@pytest.mark.parametrize("alias", ["none", "file", "directory"])
@pytest.mark.parametrize("resume", [False, True])
def test_legacy_parent_ownership_cannot_quarantine_nested_archive_files(
    archive: Archive, alias: str, resume: bool
) -> None:
    nested = Archive.create(archive.root / "prior-channel", archive.manifest["source_url"])
    media_item = item()
    sidecar, media = legacy_files(nested.root, media_item)
    nested.adopt()
    owned_metadata = archive.root / "a-local-description.txt"
    owned_metadata.write_bytes(b"unrelated parent artifact that sorts first")
    if alias == "file":
        parent_media = archive.root / media.name
        symlink_or_skip(parent_media, media)
    elif alias == "directory":
        directory_alias = archive.root / "child-alias"
        symlink_or_skip(directory_alias, nested.root, directory=True)
        parent_media = directory_alias / media.name
    else:
        parent_media = media

    # Recreate the parent acquisition that older explicit adoption could record,
    # including its canonicalized path when the input was an alias.
    archive.record_discovery([media_item], complete=False, origin="adoption")
    archive.record_result(
        media_item,
        "original",
        {
            "status": "complete",
            "artifacts": [
                {"path": owned_metadata, "role": "metadata", "required": False},
                {"path": sidecar, "role": "metadata", "required": False},
                {"path": parent_media, "role": "media"},
            ],
        },
    )
    # The child acquires a replacement. Its evidence is current; the parent's
    # erroneous old acquisition now sees a size mismatch and requests repair.
    media.write_bytes(b"replacement media acquired by the child archive")
    nested.record_result(
        media_item,
        "original",
        {"status": "complete", "artifacts": [str(media), str(sidecar)]},
    )
    planned = archive.plan(repair=True)[0]
    if resume:
        repair_id = uuid.uuid4().hex
        with archive._connection(write=True) as db:
            paths = [row[0] for row in db.execute("SELECT path FROM artifacts ORDER BY path")]
            db.execute("UPDATE acquisitions SET status='repairing'")
        atomic_json(
            archive.meta / "repairs" / f"{repair_id}.json",
            {
                "schema_version": 1,
                "archive_id": archive.manifest["archive_id"],
                "repair_id": repair_id,
                "item_key": item_key(media_item),
                "recipe": "original",
                "started_at": datetime.now(UTC).isoformat(),
                "phase": "prepared",
                "paths": paths,
            },
        )
    child_status = nested.status()
    before = {
        path: path.read_bytes()
        for path in (owned_metadata, sidecar, media, nested.database_path, archive.database_path)
    }

    with pytest.raises(ArchiveError, match="nested archive"):
        if resume:
            Archive.open(archive.root).recover_interrupted()
        else:
            archive.prepare_repair(planned)

    assert {path: path.read_bytes() for path in before} == before
    assert nested.status() == child_status
    assert child_status["acquisitions"] == {"complete": 1}
    assert child_status["missing"] == 0
    assert not [path for path in (archive.meta / "quarantine").rglob("*") if path.is_file()]


def test_explicit_relative_ledger_is_relative_to_invocation_directory(
    archive: Archive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    legacy_files(archive.root, item())
    ledger = archive.root / "downloaded.txt"
    ledger.write_text("youtube alpha\nyoutube missing\n", encoding="utf-8")

    result = archive.adopt(ledger=Path("archive") / "downloaded.txt")

    assert result["adopted"] == 1
    assert result["legacy_ledger"] == {"entries": 2, "unverified": 1}


@pytest.mark.parametrize("failure", ["missing", "directory", "encoding", "permission"])
def test_explicit_unreadable_ledger_fails_before_adopting_sidecars(
    archive: Archive, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sidecar, media = legacy_files(archive.root, item())
    before = {path: path.read_bytes() for path in (sidecar, media, archive.database_path)}
    ledger = archive.root / "explicit-ledger.txt"
    if failure == "directory":
        ledger.mkdir()
    elif failure == "encoding":
        ledger.write_bytes(b"youtube alpha\n\xff")
    elif failure == "permission":
        ledger.write_text("youtube alpha\n", encoding="utf-8")
        original_open = os.open

        def denied(path, *args, **kwargs):
            if Path(path) == ledger:
                raise PermissionError("permission fixture")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr("ytp.archive.os.open", denied)

    with pytest.raises(ArchiveError, match="Cannot read adoption ledger") as error:
        archive.adopt(ledger=ledger)

    assert isinstance(error.value.__cause__, OSError | UnicodeError)
    assert {path: path.read_bytes() for path in before} == before
    assert archive.status()["items"] == 0


def test_omitted_ledger_uses_optional_archive_default(
    archive: Archive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloaded.txt").write_text("youtube unrelated\n", encoding="utf-8")
    legacy_files(archive.root, item())
    assert archive.adopt()["legacy_ledger"] == {"entries": 0, "unverified": 0}
    (archive.root / "downloaded.txt").write_text("youtube alpha\n", encoding="utf-8")
    assert archive.adopt()["legacy_ledger"] == {"entries": 1, "unverified": 0}


@pytest.mark.parametrize("ledger_kind", ["invalid-encoding", "unreadable"])
def test_ledger_free_adoption_ignores_unrelated_default_ledger(
    archive: Archive, ledger_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_files(archive.root, item())
    ledger = archive.root / "downloaded.txt"
    ledger.write_bytes(b"\xffnot this archive's ledger\n")
    before = ledger.read_bytes()
    if ledger_kind == "unreadable":
        original_open = Path.open

        def denied(path, *args, **kwargs):
            if path == ledger:
                raise PermissionError("This default ledger must not be opened")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", denied)

    result = archive.adopt(item_keys={item_key(item())}, include_ledger=False)

    assert result["adopted"] == 1
    assert result["ledger_invalid"] == 0
    assert result["legacy_ledger"] == {"entries": 0, "unverified": 0}
    if ledger_kind == "invalid-encoding":
        assert ledger.read_bytes() == before


def test_disabled_ledger_import_rejects_an_explicit_ledger_before_mutation(
    archive: Archive,
) -> None:
    legacy_files(archive.root, item())
    with pytest.raises(ArchiveError, match="ledger import is disabled"):
        archive.adopt(ledger="downloaded.txt", include_ledger=False)
    assert archive.status()["items"] == 0


def completed(archive: Archive) -> tuple[dict, Path, Path]:
    media_item = item()
    archive.record_discovery([media_item], complete=True)
    media = archive.root / "media" / "alpha.mp4"
    media.parent.mkdir()
    media.write_bytes(b"original media")
    metadata = archive.root / "alpha.info.json"
    metadata.write_text(json.dumps(media_item), encoding="utf-8")
    archive.record_result(
        media_item,
        "original",
        {
            "status": "complete",
            # The ordinary file sorts before the alias tested below. Preflighting
            # the whole journal must preserve it as well as the wrong alias target.
            "artifacts": [
                {"path": str(metadata), "role": "metadata", "required": False},
                {"path": str(media), "role": "media"},
            ],
        },
    )
    archive.audit(hash_files=True, repair=True)
    return media_item, media, metadata


def replace_with_alias(archive: Archive, media: Path, alias: str) -> Path:
    if alias == "file":
        unrelated = archive.root / "unrelated.mp4"
        unrelated.write_bytes(b"modified media")
        media.unlink()
        symlink_or_skip(media, unrelated)
    else:
        unrelated_directory = archive.root / "unrelated"
        unrelated_directory.mkdir()
        unrelated = unrelated_directory / media.name
        unrelated.write_bytes(b"modified media")
        media.parent.rename(archive.root / "preserved-originals")
        symlink_or_skip(media.parent, unrelated_directory, directory=True)
    return unrelated


@pytest.mark.parametrize("alias", ["file", "directory"])
@pytest.mark.parametrize("resume", [False, True])
def test_repair_refuses_changed_literal_alias_before_moving_any_artifact(
    archive: Archive, alias: str, resume: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    media_item, media, metadata = completed(archive)
    metadata_before = metadata.read_bytes()
    if resume:
        media.write_bytes(b"modified media")
        archive.audit(hash_files=True, repair=True)
        original_replace = os.replace

        def interrupt_before_move(source, destination):
            if Path(source) in {media, metadata}:
                raise KeyboardInterrupt
            return original_replace(source, destination)

        with monkeypatch.context() as patch:
            patch.setattr("ytp.archive.os.replace", interrupt_before_move)
            with pytest.raises(KeyboardInterrupt):
                archive.prepare_repair(media_item)
    unrelated = replace_with_alias(archive, media, alias)
    if not resume:
        archive.audit(hash_files=True, repair=True)

    with pytest.raises(ArchiveError, match="symbolic links or junctions"):
        if resume:
            Archive.open(archive.root).recover_interrupted()
        else:
            archive.prepare_repair(media_item)

    assert unrelated.read_bytes() == b"modified media"
    assert metadata.read_bytes() == metadata_before
    assert not [path for path in (archive.meta / "quarantine").rglob("*") if path.is_file()]
    assert media.is_symlink() if alias == "file" else media.parent.is_symlink()


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_initial_alias_is_canonicalized_before_recording(archive: Archive, kind: str) -> None:
    media_item = item()
    archive.record_discovery([media_item], complete=True)
    directory = archive.root / "canonical"
    directory.mkdir()
    canonical = directory / "alpha.mp4"
    canonical.write_bytes(b"original media")
    if kind == "file":
        alias = archive.root / "initial-alias.mp4"
        symlink_or_skip(alias, canonical)
    else:
        directory_alias = archive.root / "initial-alias"
        symlink_or_skip(directory_alias, directory, directory=True)
        alias = directory_alias / canonical.name
    archive.record_result(media_item, "original", {"status": "complete", "artifacts": [str(alias)]})
    with archive._connection() as db:
        assert [row[0] for row in db.execute("SELECT path FROM artifacts")] == [
            "canonical/alpha.mp4"
        ]
    archive.audit(hash_files=True, repair=True)
    canonical.write_bytes(b"modified media")
    archive.audit(hash_files=True, repair=True)

    result = archive.prepare_repair(media_item)

    assert result["quarantined"] == 1
    quarantined = Path(result["quarantine"]) / canonical.relative_to(archive.root)
    assert quarantined.read_bytes() == b"modified media"
    assert alias.is_symlink() if kind == "file" else alias.parent.is_symlink()


def test_database_statement_errors_are_normalized_and_rolled_back(archive: Archive) -> None:
    with pytest.raises(ArchiveError, match="archive database") as error:
        with archive._connection(write=True) as db:
            db.execute("INSERT INTO legacy_ledger VALUES('youtube:alpha','youtube','alpha')")
            db.execute("SELECT * FROM missing_table")
    assert isinstance(error.value.__cause__, sqlite3.OperationalError)
    assert archive.status()["legacy_ledger"] == {"entries": 0, "unverified": 0}


def test_corrupt_database_status_is_structured_and_preserves_existing_state(
    archive: Archive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.delenv("YTP_CONFIG", raising=False)
    monkeypatch.setenv("YTP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config"))
    archive.database_path.write_bytes(b"not a SQLite database\n" * 100)
    before = {path: path.read_bytes() for path in (archive.manifest_path, archive.database_path)}

    assert cli.main(["status", str(archive.root), "--json", "--offline"]) == 2

    output = capsys.readouterr()
    assert "archive database" in json.loads(output.out)["error"]
    assert not output.err
    assert {path: path.read_bytes() for path in before} == before
