from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Generator
from contextlib import closing
from pathlib import Path

import pytest

from ytp.archive import Archive, ArchiveError, item_key


@pytest.fixture
def archive(tmp_path: Path) -> Archive:
    return Archive.create(tmp_path / "archive", "https://example.test/channel", "channel")


def media(identity: str = "alpha", **updates: object) -> dict:
    return {
        "id": identity,
        "extractor_key": "Youtube",
        "webpage_url": f"https://example.test/watch?v={identity}",
        "title": "An example title",
        "upload_date": "20240102",
        **updates,
    }


def complete(archive: Archive, item: dict, recipe: str = "original") -> Path:
    archive.record_discovery([item], complete=True)
    planned = archive.plan(recipe)[0]
    path = archive.root / (planned["output_stem"] + ".mkv")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"synthetic nonempty local presence fixture")
    archive.mark_started(planned, recipe)
    archive.record_result(
        planned,
        recipe,
        {
            "status": "success",
            "artifacts": [{"path": str(path), "role": "media"}],
            "engine_version": "test-engine",
        },
    )
    return path


def db_rows(archive: Archive, query: str) -> list[tuple]:
    with closing(sqlite3.connect(archive.database_path)) as db:
        return db.execute(query).fetchall()


@pytest.fixture
def tracked_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[list[sqlite3.Connection]]:
    """Keep connections alive so garbage collection cannot hide a leaked handle."""
    connect = sqlite3.connect
    retained: list[sqlite3.Connection] = []

    def track(*args, **kwargs):
        connection = connect(*args, **kwargs)
        retained.append(connection)
        return connection

    monkeypatch.setattr("ytp.archive.sqlite3.connect", track)
    yield retained
    for connection in retained:
        connection.close()


def assert_connections_closed(connections: list[sqlite3.Connection]) -> None:
    assert connections, "The test must exercise an actual SQLite connection"
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


def test_create_closes_retained_database_connections(tmp_path: Path, tracked_connections):
    archive = Archive.create(tmp_path / "archive", "https://example.test/channel", "channel")
    assert_connections_closed(tracked_connections)
    # Windows rejects these operations while an open SQLite handle remains.
    archive.database_path.unlink()
    archive.meta.rename(archive.root / "renamed-state")


def test_failed_create_closes_retained_database_connection(
    tmp_path: Path,
    tracked_connections,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("ytp.archive._SCHEMA", "THIS IS NOT SQL;")
    with pytest.raises(ArchiveError) as failure:
        Archive.create(tmp_path / "archive", "https://example.test/channel", "channel")
    assert isinstance(failure.value.__cause__, sqlite3.DatabaseError)
    assert_connections_closed(tracked_connections)
    (tmp_path / "archive" / ".ytp" / "state.sqlite3").unlink()


def test_failed_connection_setup_closes_retained_handle(archive: Archive, tracked_connections):
    archive.database_path.write_bytes(b"This is not a SQLite database.\n" * 100)
    with pytest.raises(ArchiveError) as failure:
        Archive.open(archive.root)
    assert isinstance(failure.value.__cause__, sqlite3.DatabaseError)
    assert_connections_closed(tracked_connections)
    archive.database_path.unlink()


def test_create_open_idempotence_and_distinct_source(archive: Archive):
    same = Archive.create(archive.root, archive.manifest["source_url"], "channel")
    assert same.manifest["archive_id"] == archive.manifest["archive_id"]
    with pytest.raises(ArchiveError, match="different source"):
        Archive.create(archive.root, "https://example.test/another", "channel")
    with pytest.raises(ArchiveError, match="different default recipe"):
        Archive.create(archive.root, archive.manifest["source_url"], recipe="mp3")


def test_missing_archive_never_created(tmp_path: Path):
    root = tmp_path / "unmounted" / "archive"
    with pytest.raises(ArchiveError, match="mounted drive"):
        Archive.open(root)
    assert not root.exists()


def test_unrecognized_metadata_not_overwritten(tmp_path: Path):
    root = tmp_path / "legacy"
    (root / ".ytp").mkdir(parents=True)
    (root / ".ytp" / "existing").write_text("leave intact")
    with pytest.raises(ArchiveError, match="refusing to overwrite"):
        Archive.create(root, "https://example.test/video")
    assert (root / ".ytp" / "existing").read_text() == "leave intact"


def test_readonly_commands_do_not_recover_or_write(archive: Archive):
    archive.record_discovery([media()], complete=True)
    item = archive.plan()[0]
    archive.mark_started(item)
    before = hashlib.sha256(archive.database_path.read_bytes()).digest()
    reopened = Archive.open(archive.root)
    assert reopened.status()["acquisitions"] == {"running": 1}
    assert reopened.audit()["checked"] == 0
    assert reopened.plan(persist=False) == []
    assert hashlib.sha256(archive.database_path.read_bytes()).digest() == before
    assert reopened.recover_interrupted() == 1
    assert reopened.status()["acquisitions"] == {"pending": 1}
    assert len(reopened.plan()) == 1


def test_preview_plan_does_not_create_acquisitions(archive: Archive):
    archive.record_discovery([media()], complete=True)
    before = archive.database_path.read_bytes()
    preview = archive.plan(persist=False)
    assert len(preview) == 1
    assert archive.status()["acquisitions"] == {}
    assert archive.database_path.read_bytes() == before
    assert archive.plan()[0]["output_stem"] == preview[0]["output_stem"]


def test_duplicate_playlist_occurrences_preserved_but_work_deduplicated(archive: Archive):
    result = archive.record_discovery(
        [media(playlist_index=1), media("bravo", playlist_index=2), media(playlist_index=3)],
        complete=True,
    )
    assert result["count"] == 3
    assert result["unique"] == 2
    assert len(archive.plan()) == 2
    assert db_rows(archive, "SELECT playlist_index FROM occurrences ORDER BY position") == [
        (1,),
        (2,),
        (3,),
    ]


def test_disappearance_never_deletes_old_items(archive: Archive):
    archive.record_discovery([media(), media("bravo")], complete=True)
    archive.record_discovery([media()], complete=True)
    assert archive.status()["items"] == 2
    archive.record_discovery([], complete=False)
    assert archive.status()["last_scan"]["complete"] == 0
    assert len(archive.plan()) == 2


def test_source_identity_change_rejected(archive: Archive):
    archive.record_discovery([media()], complete=True, source_id="channel-A")
    with pytest.raises(ArchiveError, match="Source identity changed"):
        archive.record_discovery([media("bravo")], complete=True, source_id="channel-B")
    assert archive.status()["items"] == 1
    assert Archive.open(archive.root).manifest["source_id"] == "channel-A"


def test_destination_stable_after_title_section_and_date_change(archive: Archive):
    archive.record_discovery([media(section="videos")], complete=True)
    first = archive.plan()[0]["output_stem"]
    archive.record_discovery(
        [media(title="A new title", section="shorts", upload_date="20250101")], complete=True
    )
    assert archive.plan()[0]["output_stem"] == first


def test_extractor_is_part_of_identity(archive: Archive):
    archive.record_discovery([media(), media(extractor_key="Vimeo")], complete=True)
    planned = archive.plan()
    assert len(planned) == 2
    assert planned[0]["output_stem"] != planned[1]["output_stem"]


def test_completion_requires_nonempty_actual_media(archive: Archive):
    archive.record_discovery([media()], complete=True)
    item = archive.plan()[0]
    sidecar = archive.root / "only.info.json"
    sidecar.write_text(json.dumps(item))
    archive.record_result(item, "original", {"status": "success", "artifacts": [str(sidecar)]})
    assert archive.status()["acquisitions"] == {"failed": 1}
    assert archive.status()["failures"][0]["error_category"] == "missing_artifact"
    zero = archive.root / "empty.mkv"
    zero.touch()
    archive.record_result(item, "original", {"status": "success", "artifacts": [str(zero)]})
    assert archive.status()["acquisitions"] == {"failed": 1}
    assert archive.plan() == []
    assert len(archive.plan(retry=True)) == 1


def test_completed_video_not_requeued_and_audio_is_separate(archive: Archive):
    complete(archive, media())
    assert archive.plan() == []
    assert archive.status()["acquisitions"] == {"complete": 1}
    audio = archive.plan("audio")
    assert len(audio) == 1
    assert audio[0]["output_stem"].startswith("audio/")


def test_metadata_success_does_not_satisfy_media_recipe(archive: Archive):
    archive.record_discovery([media()], complete=True)
    sidecar = archive.root / "item.info.json"
    sidecar.write_text(json.dumps(media()))
    archive.record_result(
        media(),
        "metadata",
        {"status": "metadata", "artifacts": [{"path": sidecar, "role": "metadata"}]},
    )
    assert archive.status()["acquisitions"] == {"metadata_complete": 1}
    assert archive.plan("metadata") == []
    assert len(archive.plan("original")) == 1
    archive.record_result(
        media(),
        "original",
        {"status": "metadata", "artifacts": [{"path": sidecar, "role": "metadata"}]},
    )
    assert archive.status()["acquisitions"]["failed"] == 1


def test_invalid_metadata_never_completes(archive: Archive):
    archive.record_discovery([media()], complete=True)
    path = archive.root / "item.info.json"
    path.write_text("not valid JSON")
    archive.record_result(media(), "metadata", {"status": "metadata", "artifacts": [str(path)]})
    assert archive.status()["acquisitions"] == {"failed": 1}


def test_runner_infojson_role_and_optional_sidecars(archive: Archive):
    archive.record_discovery([media()], complete=True)
    sidecar = archive.root / "item.info.json"
    sidecar.write_text(json.dumps(media()))
    archive.record_result(
        media(),
        "metadata",
        {
            "status": "metadata",
            "artifacts": [
                {"path": sidecar, "role": "infojson"},
                {"path": archive.root / "missing.webp", "role": "thumbnail"},
            ],
        },
    )
    assert archive.status()["acquisitions"] == {"metadata_complete": 1}
    assert archive.plan("metadata") == []


def test_wrong_recipe_format_not_adopted_as_complete(archive: Archive):
    (archive.root / "item.info.json").write_text(json.dumps(media()))
    (archive.root / "item.mkv").write_bytes(b"local mkv presence fixture")
    archive.adopt(recipe="mp3")
    assert archive.status()["acquisitions"] == {"failed": 1}
    assert archive.status()["failures"][0]["error_category"] == "recipe_mismatch"


def test_custom_recipe_variant_keeps_metadata_semantics(archive: Archive):
    archive.record_discovery([media()], complete=True)
    path = archive.root / "item.info.json"
    path.write_text(json.dumps(media()))
    variant = "metadata@123456789abc"
    outcome = archive.record_result(
        media(),
        variant,
        {
            "status": "metadata",
            "artifacts": [{"path": path, "role": "infojson"}],
        },
    )
    assert outcome["status"] == "metadata"
    assert archive.status()["acquisitions"] == {"metadata_complete": 1}
    assert archive.plan(variant) == []
    assert len(archive.plan("metadata")) == 1


def test_custom_recipe_variant_keeps_container_semantics(archive: Archive):
    archive.record_discovery([media()], complete=True)
    path = archive.root / "item.mkv"
    path.write_bytes(b"fixture")
    outcome = archive.record_result(
        media(),
        "mp3@123456789abc",
        {
            "status": "complete",
            "artifacts": [{"path": path, "role": "media"}],
        },
    )
    assert outcome["status"] == "failed"
    assert outcome["error_category"] == "recipe_mismatch"


def test_repair_quarantines_existing_bytes_before_download(archive: Archive):
    path = complete(archive, media())
    archive.audit(hash_files=True, repair=True)
    path.write_bytes(b"changed but still nonempty")
    archive.audit(hash_files=True, repair=True)
    item = archive.plan(repair=True)[0]
    assert item["repair_needed"] is True
    outcome = archive.prepare_repair(item)
    assert outcome["prepared"] is True
    assert outcome["quarantined"] == 1
    quarantined = Path(outcome["quarantine"]) / path.relative_to(archive.root)
    assert quarantined.read_bytes() == b"changed but still nonempty"
    assert not path.exists()
    assert archive.status()["acquisitions"] == {"pending": 1}
    archive.mark_started(item)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"replacement bytes")
    archive.record_result(item, "original", {"status": "complete", "artifacts": [str(path)]})
    archive.recover_interrupted()
    assert archive.plan(repair=True) == []
    assert quarantined.read_bytes() == b"changed but still nonempty"


def test_repair_crash_after_move_resumes_without_overwrite(archive: Archive, monkeypatch):
    path = complete(archive, media())
    sidecar = path.with_suffix(".info.json")
    sidecar.write_text(json.dumps(media()))
    archive.record_result(
        media(), "original", {"status": "complete", "artifacts": [str(path), str(sidecar)]}
    )
    archive.audit(hash_files=True, repair=True)
    path.write_bytes(b"damaged bytes")
    archive.audit(hash_files=True, repair=True)
    item = archive.plan(repair=True)[0]
    replace = os.replace

    def interrupt_after_move(source, destination):
        replace(source, destination)
        if Path(source) in {path, sidecar}:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("ytp.archive.os.replace", interrupt_after_move)
        with pytest.raises(KeyboardInterrupt):
            archive.prepare_repair(item)
    assert archive.status()["acquisitions"] == {"repairing": 1}
    reopened = Archive.open(archive.root)
    reopened.recover_interrupted()
    assert reopened.status()["acquisitions"] == {"pending": 1}
    assert not path.exists()
    assert not sidecar.exists()
    preserved = list((archive.meta / "quarantine").rglob("*.mkv"))
    assert len(preserved) == 1
    assert preserved[0].read_bytes() == b"damaged bytes"
    journal = json.loads(next((archive.meta / "repairs").glob("*.json")).read_text())
    assert journal["phase"] == "committed"


def test_missing_file_repair_does_not_need_quarantine(archive: Archive):
    path = complete(archive, media())
    path.unlink()
    item = archive.plan(repair=True)[0]
    outcome = archive.prepare_repair(item)
    assert outcome["quarantined"] == 0
    assert archive.status()["acquisitions"] == {"pending": 1}


def test_good_file_never_quarantined_by_prepare(archive: Archive):
    path = complete(archive, media())
    assert archive.prepare_repair(media()) == {"prepared": False, "quarantined": 0}
    assert path.is_file()


def test_deleted_media_requires_explicit_repair(archive: Archive):
    path = complete(archive, media())
    path.unlink()
    assert archive.status()["missing"] == 1
    assert archive.plan() == []
    assert len(archive.plan(repair=True)) == 1
    assert archive.audit()["issues"][0]["state"] == "missing"


def test_hash_baseline_and_mismatch_repair(archive: Archive):
    path = complete(archive, media())
    baseline = archive.audit(hash_files=True, repair=True)
    assert baseline["artifacts"][0]["verification"] == "hash_baseline"
    path.write_bytes(b"changed bytes, still nonempty")
    audit = archive.audit(hash_files=True, repair=True)
    assert audit["issues"][0]["state"] == "hash_mismatch"
    assert len(archive.plan(repair=True)) == 1
    # A failed audit must preserve the original baseline, not bless new bytes.
    repeated = archive.audit(hash_files=True)
    assert repeated["issues"][0]["state"] == "hash_mismatch"


def test_traversal_and_state_paths_rejected(archive: Archive, tmp_path: Path):
    archive.record_discovery([media()], complete=True)
    outside = tmp_path / "outside.mkv"
    outside.write_bytes(b"outside")
    for path in (outside, "../outside.mkv", ".ytp/state.sqlite3"):
        with pytest.raises(ArchiveError):
            archive.record_result(
                media(),
                "original",
                {"status": "success", "artifacts": [{"path": path, "role": "media"}]},
            )
    assert outside.read_bytes() == b"outside"


def test_symlink_escape_rejected(archive: Archive, tmp_path: Path):
    archive.record_discovery([media()], complete=True)
    outside = tmp_path / "external.mkv"
    outside.write_bytes(b"outside")
    linked = archive.root / "linked.mkv"
    try:
        linked.symlink_to(outside)
    except OSError:
        pytest.skip("OS account cannot create symlinks")
    with pytest.raises(ArchiveError, match="escapes"):
        archive.record_result(
            media(), "original", {"status": "success", "artifacts": [str(linked)]}
        )


def test_exclusion_retained_across_discovery(archive: Archive):
    archive.record_discovery([media()], complete=True)
    archive.exclude(item_key(media()), "deliberately not archived")
    archive.record_discovery([media()], complete=True)
    assert archive.plan() == []
    assert archive.status()["excluded"] == 1
    archive.restore(item_key(media()))
    assert len(archive.plan()) == 1


def test_live_deferred_until_later_observation(archive: Archive):
    live = media(live_status="is_live")
    archive.record_discovery([live], complete=True)
    archive.record_result(live, "original", {"status": "deferred", "error_category": "live"})
    assert archive.plan() == []
    archive.record_discovery([media(live_status="was_live")], complete=True)
    assert len(archive.plan()) == 1


def test_adoption_preserves_media_sidecars_and_ledger(archive: Archive):
    path = archive.root / "2024" / "A title [alpha]"
    path.parent.mkdir()
    info = Path(str(path) + ".info.json")
    info.write_text(json.dumps(media()))
    video = Path(str(path) + ".mkv")
    video.write_bytes(b"legacy video fixture")
    original = video.read_bytes()
    ledger = archive.root / "downloaded.txt"
    ledger.write_text("youtube alpha\nyoutube alpha\nyoutube missing\nmalformed\n")
    ledger_before = ledger.read_bytes()
    result = archive.adopt()
    assert result["adopted"] == 1
    assert result["ledger_invalid"] == 1
    assert result["legacy_ledger"] == {"entries": 2, "unverified": 1}
    assert archive.plan() == []
    assert video.read_bytes() == original
    assert ledger.read_bytes() == ledger_before
    assert archive.adopt()["adopted"] == 0


def test_adoption_ignores_sidecars_only_and_fragment_files(archive: Archive):
    (archive.root / "item.info.json").write_text(json.dumps(media()))
    (archive.root / "item.f137.mp4").write_bytes(b"incomplete video component")
    (archive.root / "item.webp").write_bytes(b"thumbnail")
    result = archive.adopt()
    assert result["adopted"] == 0
    assert result["metadata_only"] == 1
    assert archive.status()["acquisitions"] == {}
    assert len(archive.plan()) == 1


def test_ledger_alone_does_not_count_as_media(archive: Archive):
    (archive.root / "downloaded.txt").write_text("youtube alpha\n")
    result = archive.adopt()
    assert result["adopted"] == 0
    assert result["legacy_ledger"] == {"entries": 1, "unverified": 1}
    archive.record_discovery([media()], complete=True)
    assert len(archive.plan()) == 1


def test_adoption_metadata_recipe_is_explicit(archive: Archive):
    (archive.root / "item.info.json").write_text(json.dumps(media()))
    assert archive.adopt(recipe="metadata")["adopted"] == 1
    assert archive.status()["acquisitions"] == {"metadata_complete": 1}
    assert len(archive.plan("original")) == 1


def test_failure_diagnostics_redacted(archive: Archive):
    archive.record_discovery([media()], complete=True)
    archive.mark_started(media())
    archive.record_result(
        media(),
        "original",
        {
            "status": "failed",
            "error_category": "access",
            "error_message": "\x1b[31mfailed https://user:password@example.test/media?token=secret\x1b[0m",
        },
    )
    message = archive.status()["failures"][0]["error_message"]
    assert "password" not in message
    assert "secret" not in message
    assert "\x1b" not in message


def test_nested_workflow_lock_and_run_recovery(archive: Archive):
    with archive.lock():
        run = archive.begin_run()
        archive.record_discovery([media()], complete=True)
        item = archive.plan()[0]
        archive.mark_started(item)
    assert archive.recover_interrupted() == 1
    assert db_rows(archive, "SELECT status FROM runs") == [("interrupted",)]
    archive.end_run(run, "interrupted", {"reason": "test"})


def test_archive_removed_after_open_is_not_recreated(archive: Archive):
    archive.database_path.unlink()
    with pytest.raises(ArchiveError, match="disappeared"):
        archive.recover_interrupted()
    assert not archive.database_path.exists()


def test_reported_media_identity_must_match_planned_item(archive: Archive):
    archive.record_discovery([media()], complete=True)
    path = archive.root / "item.mkv"
    path.write_bytes(b"fixture")
    outcome = archive.record_result(
        media(),
        "original",
        {
            "status": "complete",
            "artifacts": [str(path)],
            "item": media("different"),
        },
    )
    assert outcome["status"] == "failed"
    assert outcome["error_category"] == "identity_mismatch"
    assert path.read_bytes() == b"fixture"


def test_unicode_names_are_bounded_by_bytes(archive: Archive):
    archive.record_discovery([media(title="😀" * 100)], complete=True)
    planned = archive.plan()[0]
    assert len((Path(planned["output_stem"]).name + ".mkv").encode("utf-8")) <= 255


def test_missing_adopted_media_is_unverified_in_ledger(archive: Archive):
    path = archive.root / "item.mkv"
    path.write_bytes(b"fixture")
    (archive.root / "item.info.json").write_text(json.dumps(media()))
    (archive.root / "downloaded.txt").write_text("youtube alpha\n")
    assert archive.adopt()["legacy_ledger"]["unverified"] == 0
    path.unlink()
    assert archive.status()["legacy_ledger"]["unverified"] == 1


def test_adoption_does_not_reset_failed_retry_of_acquired_media(archive: Archive):
    path = archive.root / "item.mkv"
    path.write_bytes(b"fixture")
    (archive.root / "item.info.json").write_text(json.dumps(media()))
    archive.adopt()
    archive.audit(hash_files=True, repair=True)
    original = archive.audit()["artifacts"][0]["sha256"]
    path.write_bytes(b"damaged")
    archive.audit(hash_files=True, repair=True)
    archive.record_result(media(), "original", {"status": "failed", "error_category": "network"})
    assert archive.adopt()["adopted"] == 0
    assert archive.audit()["artifacts"][0]["sha256"] == original
    assert archive.plan(retry=True) == []
    assert len(archive.plan(repair=True)) == 1


def test_generic_legacy_without_source_url_is_not_merged(archive: Archive):
    info = {"id": "ambiguous", "extractor_key": "Generic", "title": "same name"}
    (archive.root / "ambiguous.info.json").write_text(json.dumps(info))
    (archive.root / "ambiguous.mp4").write_bytes(b"fixture")
    (archive.root / "downloaded.txt").write_text("generic ambiguous\n")
    adopted = archive.adopt()
    assert adopted["adopted"] == 0
    assert adopted["invalid"] == 1
    assert adopted["legacy_ledger"]["unverified"] == 1
