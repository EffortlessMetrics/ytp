"""Independent regressions from reviewing archive trust and verification boundaries."""

from __future__ import annotations

import json
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from ytp.archive import Archive, item_key
from ytp.common import YTPError


def completed_archive(tmp_path: Path) -> tuple[Archive, dict, Path]:
    archive = Archive.create(tmp_path / "archive", "https://example.test/item", "video")
    archive.record_discovery(
        [
            {
                "extractor_key": "Generic",
                "id": "item",
                "title": "Example",
                "webpage_url": "https://example.test/item",
            },
        ],
        complete=True,
    )
    item = archive.plan()[0]
    media = archive.root / (item["output_stem"] + ".mp4")
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(b"original media")
    archive.record_result(
        item,
        "original",
        {
            "status": "complete",
            "artifacts": [{"path": media, "role": "media"}],
        },
    )
    return archive, item, media


def symlink_or_skip(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except NotImplementedError, OSError:
        pytest.skip("This environment cannot create symlinks")


def test_archive_lock_cannot_write_through_a_symlink(tmp_path: Path) -> None:
    archive, item, _ = completed_archive(tmp_path)
    outside = tmp_path / "external-empty-file"
    outside.touch()
    lock = archive.meta / "archive.lock"
    lock.unlink()
    symlink_or_skip(lock, outside)
    with pytest.raises(YTPError):
        archive.exclude(item_key(item))
    assert outside.read_bytes() == b""


def test_database_symlink_inserted_after_open_is_rejected(tmp_path: Path) -> None:
    archive, item, _ = completed_archive(tmp_path)
    outside = tmp_path / "external.sqlite3"
    shutil.copyfile(archive.database_path, outside)
    original = outside.read_bytes()
    archive.database_path.unlink()
    symlink_or_skip(archive.database_path, outside)
    with pytest.raises(YTPError):
        archive.exclude(item_key(item))
    assert outside.read_bytes() == original


def test_metadata_directory_symlink_inserted_after_open_is_rejected(tmp_path: Path) -> None:
    archive, item, _ = completed_archive(tmp_path)
    outside = tmp_path / "external-state"
    archive.meta.rename(outside)
    original = (outside / "state.sqlite3").read_bytes()
    symlink_or_skip(archive.meta, outside, directory=True)
    with pytest.raises(YTPError):
        archive.exclude(item_key(item))
    assert (outside / "state.sqlite3").read_bytes() == original


def test_a_successful_probe_cannot_clear_known_hash_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive, _, media = completed_archive(tmp_path)
    archive.audit(hash_files=True, repair=True)
    media.write_bytes(b"modified media")  # Same length; isolate the checksum evidence.
    assert archive.audit(hash_files=True, repair=True)["issues"][0]["state"] == "hash_mismatch"
    monkeypatch.setattr("ytp.archive.shutil.which", lambda _: "/test/ffprobe")
    monkeypatch.setattr(
        "ytp.archive.subprocess.run",
        lambda *a, **k: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"streams": [{"codec_type": "video"}]}),
        ),
    )
    result = archive.audit(probe=True, repair=True)
    assert result["issues"], "probe readability cannot invalidate a known checksum mismatch"
    assert archive.plan(repair=True), "known-damaged media must remain eligible for explicit repair"


def test_basic_audit_reports_changed_size_without_rebaselining_it(tmp_path: Path) -> None:
    archive, _, media = completed_archive(tmp_path)
    media.write_bytes(b"truncated")
    result = archive.audit(repair=True)
    assert result["issues"][0]["state"] == "size_mismatch"
    assert archive.audit()["issues"], "recording an audit must preserve the acquired size baseline"
    assert archive.plan(repair=True)
    assert not archive.plan(), "damage must not silently authorize redownloading"


def test_unrecognized_repair_journal_cannot_move_unrelated_files(tmp_path: Path) -> None:
    archive, _, _ = completed_archive(tmp_path)
    unrelated = archive.root / "unrelated.txt"
    unrelated.write_bytes(b"this file is not a recorded archive artifact")
    repair_id = uuid.uuid4().hex
    journal_path = archive.meta / "repairs" / f"{repair_id}.json"
    journal_path.parent.mkdir()
    journal_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "archive_id": archive.manifest["archive_id"],
                "repair_id": repair_id,
                "item_key": "generic:unknown-acquisition",
                "recipe": "original",
                "started_at": datetime.now(UTC).isoformat(),
                "phase": "prepared",
                "paths": ["unrelated.txt"],
            }
        )
    )
    with pytest.raises(YTPError):
        archive.recover_interrupted()
    assert unrelated.read_bytes() == b"this file is not a recorded archive artifact"
