"""Explicit audit and repair can recover metadata completion recorded by a3."""

from __future__ import annotations

import hashlib
import json
import shutil
import wave
from pathlib import Path

import pytest

from ytp.archive import Archive

pytestmark = pytest.mark.skipif(
    not shutil.which("ffprobe"), reason="The existing audit --probe contract requires FFprobe"
)

SOURCE = "https://www.youtube.com/watch?v=abcdefghijk"
ITEM = {
    "id": "abcdefghijk",
    "extractor_key": "Youtube",
    "webpage_url": SOURCE,
    "title": "Historical metadata fixture",
}
BAD_SIDECARS = (
    b"{}\n",
    b'{"id":"lmnopqrstuv","extractor_key":"Youtube","cookies":"synthetic-historical-secret"}\n',
)


def snapshot(archive):
    with archive._connection() as db:
        return {
            "acquisitions": [dict(row) for row in db.execute("SELECT * FROM acquisitions")],
            "artifacts": [dict(row) for row in db.execute("SELECT * FROM artifacts")],
        }


def historical_metadata_archive(tmp_path, payload, recipe="metadata"):
    archive = Archive.create(tmp_path / "archive", SOURCE, "video", "metadata")
    archive.record_discovery([ITEM], complete=True)
    sidecar = archive.root / "fixture.info.json"
    sidecar.write_bytes(payload)
    # a3 accepted any JSON object here. Retain that historical completion and
    # its hash baseline to test an upgrade, rather than a new Runner attempt.
    result = archive.record_result(
        ITEM,
        recipe,
        {
            "status": "metadata",
            "item": ITEM,
            "artifacts": [{"path": str(sidecar), "role": "infojson"}],
        },
    )
    assert result["status"] == "metadata"
    archive.audit(hash_files=True, repair=True)
    return archive, sidecar


@pytest.mark.parametrize("payload", BAD_SIDECARS, ids=["empty-object", "foreign-id"])
def test_historical_metadata_probe_detects_invalid_identity_without_recording(tmp_path, payload):
    archive, sidecar = historical_metadata_archive(tmp_path, payload)
    before = snapshot(archive)

    report = archive.audit(probe=True)
    assert len(report["issues"]) == 1, report
    assert report["issues"][0]["probe_state"] == "failed"
    assert report["recorded"] is False
    assert snapshot(archive) == before
    assert archive.plan("metadata", repair=True, persist=False) == []
    assert sidecar.read_bytes() == payload
    assert "synthetic-historical-secret" not in json.dumps(report)


@pytest.mark.parametrize("payload", BAD_SIDECARS, ids=["empty-object", "foreign-id"])
@pytest.mark.parametrize("recipe", ["metadata", "metadata@abc123def456"])
def test_recorded_metadata_probe_requires_explicit_repair_and_preserves_history(
    tmp_path, payload, recipe
):
    archive, sidecar = historical_metadata_archive(tmp_path, payload, recipe)
    before = snapshot(archive)
    artifact_before = before["artifacts"][0]
    acquisition_before = before["acquisitions"][0]

    report = archive.audit(probe=True, repair=True)
    assert report["recorded"] is True
    assert len(report["issues"]) == 1, report
    recorded = snapshot(archive)
    artifact = recorded["artifacts"][0]
    acquisition = recorded["acquisitions"][0]
    assert artifact["probe_state"] == "failed"
    for field in ("sha256", "size", "hash_state"):
        assert artifact[field] == artifact_before[field]
    for field in ("status", "acquired_at", "updated_at"):
        assert acquisition[field] == acquisition_before[field]
    assert acquisition["status"] == "metadata_complete"
    assert acquisition["local_state"] == "damaged"
    assert sidecar.read_bytes() == payload

    # Matching the known bytes cannot clear the independently failed metadata
    # probe, and neither audit nor ordinary retry may move those bytes.
    archive.audit(hash_files=True, repair=True)
    after_hash = snapshot(archive)["artifacts"][0]
    assert after_hash["sha256"] == hashlib.sha256(payload).hexdigest()
    assert after_hash["hash_state"] == "verified"
    assert after_hash["probe_state"] == "failed"
    assert archive.plan(recipe, persist=False) == []
    plan = archive.plan(recipe, repair=True, persist=False)
    assert len(plan) == 1 and plan[0]["repair_needed"]
    assert sidecar.read_bytes() == payload

    prepared = archive.prepare_repair(ITEM, recipe)
    assert prepared["prepared"] is True
    assert prepared["quarantined"] == 1
    quarantined = Path(prepared["quarantine"]) / "fixture.info.json"
    assert quarantined.read_bytes() == payload
    assert not sidecar.exists()


def test_historical_matching_id_only_metadata_remains_healthy(tmp_path):
    payload = b'{"id":"abcdefghijk"}\n'
    archive, sidecar = historical_metadata_archive(tmp_path, payload)
    before = snapshot(archive)

    preview = archive.audit(probe=True)
    assert preview["issues"] == []
    assert preview["artifacts"][0]["probe_state"] == "valid"
    assert snapshot(archive) == before
    recorded = archive.audit(probe=True, repair=True)
    assert recorded["issues"] == []
    assert archive.status()["acquisitions"] == {"metadata_complete": 1}
    assert archive.plan("metadata", repair=True, persist=False) == []
    assert sidecar.read_bytes() == payload


def test_optional_information_sidecar_does_not_invalidate_required_metadata(tmp_path):
    archive, sidecar = historical_metadata_archive(tmp_path, b'{"id":"abcdefghijk"}\n')
    optional = archive.root / "optional.info.json"
    optional.write_bytes(b"{}\n")
    archive.record_result(
        ITEM,
        "metadata",
        {
            "status": "metadata",
            "item": ITEM,
            "artifacts": [
                {"path": str(sidecar), "role": "infojson"},
                {"path": str(optional), "role": "infojson", "required": False},
            ],
        },
    )

    report = archive.audit(probe=True, repair=True)
    assert report["issues"] == []
    optional_finding = next(row for row in report["artifacts"] if row["path"] == optional.name)
    assert optional_finding["probe_state"] == "unchecked"
    assert optional.read_bytes() == b"{}\n"


def test_media_recipe_optional_sidecar_is_not_a_required_metadata_probe(tmp_path):
    source = "https://example.test/fixture.wav"
    item = {**ITEM, "id": "fixture", "extractor_key": "Generic", "webpage_url": source}
    archive = Archive.create(tmp_path / "archive", source, "video")
    archive.record_discovery([item], complete=True)
    media = archive.root / "fixture.wav"
    with wave.open(str(media), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0\0" * 800)
    sidecar = archive.root / "fixture.info.json"
    sidecar.write_bytes(b"{}\n")
    archive.record_result(
        item,
        "original",
        {
            "status": "complete",
            "item": item,
            "artifacts": [
                {"path": str(media), "role": "media"},
                {"path": str(sidecar), "role": "infojson"},
            ],
        },
    )

    report = archive.audit(probe=True, repair=True)
    assert report["issues"] == []
    metadata = next(row for row in report["artifacts"] if row["role"] == "infojson")
    assert metadata["probe_state"] == "unchecked"
    assert archive.status()["acquisitions"] == {"complete": 1}
    assert sidecar.read_bytes() == b"{}\n"
