from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ytp.archive import Archive, ArchiveError, item_key
from ytp.common import atomic_json


def pending_repair(tmp_path: Path) -> tuple[Archive, Path, Path]:
    archive = Archive.create(tmp_path / "archive", "https://example.test/item", "video")
    item = {
        "id": "fixture",
        "extractor_key": "Generic",
        "webpage_url": "https://example.test/item",
    }
    archive.record_discovery([item], complete=True)
    planned = archive.plan()[0]
    media = archive.root / f"{planned['output_stem']}.wav"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"original synthetic audio")
    archive.record_result(item, "original", {"status": "complete", "artifacts": [str(media)]})
    media.write_bytes(b"damaged audio")
    repair_id = "1" * 32
    journal = archive.meta / "repairs" / f"{repair_id}.json"
    atomic_json(
        journal,
        {
            "schema_version": 1,
            "archive_id": archive.manifest["archive_id"],
            "repair_id": repair_id,
            "item_key": item_key(item),
            "recipe": "original",
            "started_at": datetime.now(UTC).isoformat(),
            "phase": "prepared",
            "paths": [media.relative_to(archive.root).as_posix()],
        },
    )
    return archive, media, journal


@pytest.mark.parametrize("problem", ["invalid_json", "unknown_acquisition", "oversized", "deep"])
def test_all_journals_validate_before_any_repair_changes(tmp_path, problem):
    archive, media, valid = pending_repair(tmp_path)
    bad = valid.with_name("f" * 32 + ".json")
    if problem == "invalid_json":
        bad.write_text("{invalid")
    elif problem == "deep":
        bad.write_text("[" * 2000 + "0" + "]" * 2000)
    else:
        journal = json.loads(valid.read_text())
        journal["repair_id"] = bad.stem
        if problem == "unknown_acquisition":
            journal["item_key"] = "generic:unknown"
        else:
            journal["padding"] = "x" * (16 * 1024 * 1024)
        bad.write_text(json.dumps(journal))
    before = {
        path: path.read_bytes()
        for path in (archive.database_path, archive.manifest_path, valid, bad, media)
    }

    message = (
        "unknown acquisition" if problem == "unknown_acquisition" else "Invalid repair journal"
    )
    with pytest.raises(ArchiveError, match=message):
        archive.recover_interrupted()

    assert {path: path.read_bytes() for path in before} == before
    assert not (archive.meta / "quarantine").exists()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO fixtures require POSIX")
@pytest.mark.parametrize("replace_after_check", [False, True])
def test_fifo_journal_fails_promptly_before_resuming_other_repairs(tmp_path, replace_after_check):
    archive, media, valid = pending_repair(tmp_path)
    fifo = valid.with_name("f" * 32 + ".json")
    if replace_after_check:
        fifo.write_text("{}")
    else:
        os.mkfifo(fifo)
    before = {path: path.read_bytes() for path in (archive.database_path, valid, media)}
    script = f"""
import json
import os
from pathlib import Path
from ytp.archive import Archive, ArchiveError

target = Path({str(fifo)!r})
if {replace_after_check!r}:
    original_is_file = Path.is_file
    def replace_checked_file(path, *args, **kwargs):
        result = original_is_file(path, *args, **kwargs)
        if path == target and result:
            path.unlink()
            os.mkfifo(path)
        return result
    Path.is_file = replace_checked_file
try:
    Archive.open({str(archive.root)!r}).recover_interrupted()
except ArchiveError as error:
    print(json.dumps({{"error": str(error)}}))
else:
    raise AssertionError("A FIFO journal must not be accepted")
"""

    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=5, check=True
    )

    assert "Invalid repair journal" in json.loads(completed.stdout)["error"]
    assert {path: path.read_bytes() for path in before} == before
    assert fifo.is_fifo()
    assert not (archive.meta / "quarantine").exists()
