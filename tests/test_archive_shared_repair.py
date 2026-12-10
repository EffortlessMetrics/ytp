from __future__ import annotations

import functools
import http.server
import json
import os
import sys
import threading
import wave
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ytp.archive import Archive, ArchiveError, item_key
from ytp.common import atomic_json
from ytp.config import Settings
from ytp.engine import Engine, EngineManager
from ytp.service import Application


def shared_archive(tmp_path: Path) -> tuple[Archive, dict, Path, Path]:
    archive = Archive.create(tmp_path / "archive", "https://example.test/fixture.wav", "video")
    item = {
        "id": "fixture",
        "extractor_key": "Generic",
        "webpage_url": "https://example.test/fixture.wav",
        "title": "Legacy recording",
    }
    media = archive.root / "legacy.wav"
    sidecar = archive.root / "legacy.info.json"
    media.write_bytes(b"synthetic nonempty audio")
    sidecar.write_text(json.dumps(item))
    assert archive.adopt(include_ledger=False)["adopted"] == 1
    assert archive.adopt(recipe="metadata", include_ledger=False)["adopted"] == 1
    return archive, item, media, sidecar


def test_metadata_repair_preserves_shared_media_and_uses_independent_stem(tmp_path):
    archive, _, media, sidecar = shared_archive(tmp_path)
    before = media.read_bytes()
    sidecar.write_text("damaged metadata")
    assert archive.plan("original", repair=True) == []
    planned = archive.plan("metadata", repair=True)[0]

    result = archive.prepare_repair(planned, "metadata")

    assert media.is_file(), "repairing metadata must preserve another variant's media"
    assert media.read_bytes() == before
    assert sidecar.read_text() == "damaged metadata"
    assert archive.plan("original", repair=True) == []
    assert result["output_stem"] != planned["output_stem"]
    assert archive.plan("metadata", repair=True)[0]["output_stem"] == result["output_stem"]
    assert result["quarantined"] == 0


def test_shared_required_artifacts_remain_repairable_at_an_independent_stem(tmp_path):
    archive, _, media, _ = shared_archive(tmp_path)
    assert archive.adopt(recipe="audio", include_ledger=False)["adopted"] == 1
    archive.audit(hash_files=True, repair=True)
    media.write_bytes(b"damaged but retained shared audio")
    archive.audit(hash_files=True, repair=True)
    planned = archive.plan("audio", repair=True)[0]
    original_before = archive.plan("original", repair=True)

    result = archive.prepare_repair(planned, "audio")

    assert media.read_bytes() == b"damaged but retained shared audio"
    assert result["output_stem"] != planned["output_stem"]
    replacement = archive.root / f"{result['output_stem']}.wav"
    replacement.parent.mkdir(parents=True)
    replacement.write_bytes(b"new independently acquired audio")
    assert (
        archive.record_result(
            planned, "audio", {"status": "complete", "artifacts": [str(replacement)]}
        )["status"]
        == "complete"
    )
    assert archive.plan("audio", repair=True) == []
    assert archive.plan("original", repair=True) == original_before
    assert media.read_bytes() == b"damaged but retained shared audio"


def test_shared_repair_resumes_the_same_stem_after_an_exclusive_move(tmp_path, monkeypatch):
    archive, item, media, sidecar = shared_archive(tmp_path)
    exclusive = archive.root / "metadata.description"
    exclusive.write_text("Only the metadata acquisition records this file")
    archive.record_result(
        item,
        "metadata",
        {
            "status": "complete",
            "artifacts": [
                {"path": str(sidecar), "role": "metadata", "required": True},
                {"path": str(exclusive), "role": "metadata", "required": False},
            ],
        },
    )
    sidecar.write_text("damaged metadata")
    planned = archive.plan("metadata", repair=True)[0]
    replace = os.replace

    def interrupt_after_move(source, destination):
        replace(source, destination)
        if Path(source) == exclusive:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("ytp.archive.os.replace", interrupt_after_move)
        with pytest.raises(KeyboardInterrupt):
            archive.prepare_repair(planned, "metadata")

    journal_path = next((archive.meta / "repairs").glob("*.json"))
    interrupted = json.loads(journal_path.read_text())
    assert interrupted["paths"] == [exclusive.name]
    assert interrupted["output_stem"] != planned["output_stem"]
    assert media.is_file() and sidecar.is_file()

    reopened = Archive.open(archive.root)
    reopened.recover_interrupted()
    assert reopened.plan("metadata", repair=True)[0]["output_stem"] == interrupted["output_stem"]
    assert reopened.plan("original", repair=True) == []
    assert json.loads(journal_path.read_text())["phase"] == "committed"
    assert media.is_file() and sidecar.is_file()
    assert not exclusive.exists()
    assert (archive.meta / "quarantine" / interrupted["repair_id"] / exclusive.name).is_file()
    reopened.recover_interrupted()
    assert reopened.plan("metadata", repair=True)[0]["output_stem"] == interrupted["output_stem"]


def test_isolated_stem_survives_interruption_after_database_commit(tmp_path, monkeypatch):
    archive, _, media, sidecar = shared_archive(tmp_path)
    sidecar.write_text("damaged metadata")
    planned = archive.plan("metadata", repair=True)[0]

    def interrupt_commit(path, payload, **kwargs):
        if Path(path).parent.name == "repairs" and payload.get("phase") == "committed":
            raise KeyboardInterrupt
        return atomic_json(path, payload, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("ytp.archive.atomic_json", interrupt_commit)
        with pytest.raises(KeyboardInterrupt):
            archive.prepare_repair(planned, "metadata")

    interrupted_stem = archive.plan("metadata", repair=True)[0]["output_stem"]
    assert interrupted_stem != planned["output_stem"]
    archive.recover_interrupted()
    assert archive.plan("metadata", repair=True)[0]["output_stem"] == interrupted_stem
    prepared = archive.prepare_repair(archive.plan("metadata", repair=True)[0], "metadata")
    assert prepared["output_stem"] == interrupted_stem
    assert len(list((archive.meta / "repairs").glob("*.json"))) == 1
    assert archive.plan("original", repair=True) == []
    assert media.is_file() and sidecar.is_file()


@pytest.mark.parametrize("already_moved", [False, True])
def test_older_shared_repair_journals_get_an_independent_destination(tmp_path, already_moved):
    archive, item, media, sidecar = shared_archive(tmp_path)
    sidecar.write_text("damaged metadata")
    repair_id = "1" * 32
    journal_path = archive.meta / "repairs" / f"{repair_id}.json"
    journal = {
        "schema_version": 1,
        "archive_id": archive.manifest["archive_id"],
        "repair_id": repair_id,
        "item_key": item_key(item),
        "recipe": "metadata",
        "started_at": datetime.now(UTC).isoformat(),
        "phase": "prepared",
        "paths": [media.name, sidecar.name],
    }
    atomic_json(journal_path, journal)
    if already_moved:
        quarantine = archive.meta / "quarantine" / repair_id / sidecar.name
        quarantine.parent.mkdir(parents=True)
        sidecar.replace(quarantine)

    archive.recover_interrupted()

    stored = json.loads(journal_path.read_text())
    assert stored["phase"] == "committed"
    assert stored["paths"] == []
    assert stored["preserved_paths"] == sorted([media.name, sidecar.name])
    assert archive.plan("metadata", repair=True)[0]["output_stem"] == stored["output_stem"]
    assert stored["output_stem"] != "legacy"
    assert archive.plan("original", repair=True) == []
    assert media.is_file()
    if already_moved:
        assert quarantine.read_text() == "damaged metadata"
        assert not sidecar.exists()
    else:
        assert sidecar.read_text() == "damaged metadata"


@pytest.mark.parametrize("first_outcome", ["interrupted", "failed"])
def test_next_sync_reuses_the_unfinished_isolated_download(tmp_path, first_outcome):
    archive, item, media, sidecar = shared_archive(tmp_path)
    sidecar.write_text("damaged metadata")
    templates = []
    partials = []

    class RetryRunner:
        def download(self, source, destination, *, output_template, **kwargs):
            templates.append(output_template)
            partial = destination / output_template.replace("%(ext)s", "info.json.part")
            partials.append(partial)
            if len(templates) == 1:
                partial.parent.mkdir(parents=True)
                partial.write_bytes(b"interrupted replacement")
                if first_outcome == "interrupted":
                    raise KeyboardInterrupt
                return {"status": "failed", "error_category": "network", "artifacts": []}
            assert templates[-1] == templates[0]
            assert partial.read_bytes() == b"interrupted replacement"
            output = destination / output_template.replace("%(ext)s", "info.json")
            output.write_text(json.dumps(item))
            return {
                "status": "metadata",
                "item": item,
                "artifacts": [{"path": str(output), "role": "infojson"}],
            }

    runner = RetryRunner()
    settings = Settings(
        config_file=tmp_path / "config.toml", data_dir=tmp_path / "state", attempt_delay=0
    )
    first = Application(settings)
    first._runner = runner
    if first_outcome == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            first.sync(archive.root, discover=False, recipe="metadata", repair=True)
    else:
        assert (
            first.sync(archive.root, discover=False, recipe="metadata", repair=True)["failed"] == 1
        )
    second = Application(settings)
    second._runner = runner

    result = second.sync(archive.root, discover=False, recipe="metadata", repair=True)

    assert result["succeeded"] == 1
    assert templates[0] == templates[1]
    assert partials[0] == partials[1]
    assert len(list((archive.meta / "repairs").glob("*.json"))) == 1
    assert archive.plan("metadata", repair=True) == []
    assert archive.plan("original", repair=True) == []
    assert media.is_file()


def test_successful_replacement_ends_preparation_reuse(tmp_path):
    archive, item, media, sidecar = shared_archive(tmp_path)
    sidecar.write_text("damaged metadata")
    first = archive.prepare_repair(archive.plan("metadata", repair=True)[0], "metadata")
    replacement = archive.root / f"{first['output_stem']}.info.json"
    replacement.parent.mkdir(parents=True)
    replacement.write_text(json.dumps(item))
    archive.record_result(
        item,
        "metadata",
        {
            "status": "metadata",
            "artifacts": [{"path": str(replacement), "role": "infojson"}],
        },
    )
    replacement.write_text("newly damaged replacement")

    second = archive.prepare_repair(archive.plan("metadata", repair=True)[0], "metadata")

    assert second["repair_id"] != first["repair_id"]
    assert second["output_stem"] == first["output_stem"]
    assert second["quarantined"] == 1
    assert not replacement.exists()
    assert media.is_file() and sidecar.is_file()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("preserved_paths", "not a list"),
        ("previous_output_stem", {}),
        ("paths", ["unrecorded.wav"]),
        ("started_at", None),
    ],
)
def test_reused_committed_isolation_is_validated_before_use(tmp_path, field, value):
    archive, _, media, sidecar = shared_archive(tmp_path)
    sidecar.write_text("damaged metadata")
    archive.prepare_repair(archive.plan("metadata", repair=True)[0], "metadata")
    journal_path = next((archive.meta / "repairs").glob("*.json"))
    journal = json.loads(journal_path.read_text())
    journal[field] = value
    atomic_json(journal_path, journal)
    before = {
        path: path.read_bytes() for path in (archive.database_path, journal_path, media, sidecar)
    }

    with pytest.raises(ArchiveError):
        archive.prepare_repair(archive.plan("metadata", repair=True)[0], "metadata")

    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.integration
def test_metadata_repair_finishes_without_rewriting_the_shared_original(tmp_path, monkeypatch):
    pytest.importorskip("yt_dlp")
    served = tmp_path / "served"
    served.mkdir()
    with wave.open(str(served / "fixture.wav"), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0\0" * 800)

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(served))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    engine = Engine(
        (sys.executable, "-m", "yt_dlp", "--no-plugin-dirs"), "integration", "local", "system"
    )
    monkeypatch.setattr(EngineManager, "resolve", lambda self, offline=False: engine)
    monkeypatch.setattr(EngineManager, "maybe_update_background", lambda self: False)
    settings = Settings(
        config_file=tmp_path / "config.toml", data_dir=tmp_path / "state", attempt_delay=0
    )
    app = Application(settings)
    url = f"http://127.0.0.1:{server.server_port}/fixture.wav"
    target = tmp_path / "archive"
    try:
        assert app.archive(url, to=target)["succeeded"] == 1
        archive = Archive.open(target)
        assert archive.adopt(recipe="metadata", include_ledger=False)["adopted"] == 1
        media = next(target.rglob("*.wav"))
        sidecar = next(target.rglob("*.info.json"))
        original = media.read_bytes(), media.stat().st_mtime_ns
        sidecar.write_text("damaged metadata")

        result = app.sync(target, discover=False, recipe="metadata", repair=True)

        assert result["succeeded"] == 1, result
        assert media.is_file(), "a successful metadata repair must not remove original media"
        assert (media.read_bytes(), media.stat().st_mtime_ns) == original
        assert archive.plan("original", repair=True) == []
        assert archive.plan("metadata", repair=True) == []
        with archive._connection() as db:
            stem = db.execute(
                "SELECT output_stem FROM acquisitions WHERE recipe='metadata'"
            ).fetchone()[0]
            required = db.execute(
                "SELECT path FROM artifacts WHERE item_key=? AND recipe='metadata' AND required=1",
                (item_key(result["results"][0]["item"]),),
            ).fetchone()[0]
        assert required == f"{stem}.info.json"
        assert (target / required).is_file()
        assert target / required != sidecar
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
