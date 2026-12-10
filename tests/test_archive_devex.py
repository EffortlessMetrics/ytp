"""Archive input failures must stay bounded, actionable, and non-destructive."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ytp import cli
from ytp.archive import Archive, ArchiveError
from ytp.common import LockError, atomic_json


def example_item() -> dict:
    return {
        "extractor_key": "Youtube",
        "id": "abcdefghijk",
        "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
        "title": "Synthetic fixture",
    }


def archive_fixture(tmp_path: Path) -> Archive:
    return Archive.create(tmp_path / "archive", example_item()["webpage_url"], "video")


def replacement_harness(path: Path, replace_after_check: bool) -> str:
    return f"""
import os
from pathlib import Path
target = Path({str(path)!r})
replaced = False
original_path_open, original_os_open = Path.open, os.open
def replace_once(path):
    global replaced
    if {replace_after_check!r} and Path(path) == target and not replaced:
        replaced = True
        target.unlink()
        os.mkfifo(target)
def path_open(path, *args, **kwargs):
    replace_once(path)
    return original_path_open(path, *args, **kwargs)
def os_open(path, flags, *args, **kwargs):
    replace_once(path)
    return original_os_open(path, flags, *args, **kwargs)
Path.open, os.open = path_open, os_open
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIX FIFO input boundary")
@pytest.mark.parametrize("replace_after_check", [False, True])
def test_adoption_skips_nonregular_sidecar_and_continues(tmp_path, replace_after_check):
    archive = archive_fixture(tmp_path)
    blocked = archive.root / "a-blocked.info.json"
    if replace_after_check:
        blocked.write_text(json.dumps(example_item()))
    else:
        os.mkfifo(blocked)
    sidecar = archive.root / "fixture.info.json"
    media = archive.root / "fixture.mp4"
    sidecar.write_text(json.dumps(example_item()))
    media.write_bytes(b"synthetic existing media")
    original = {path: path.read_bytes() for path in (sidecar, media)}
    harness = (
        replacement_harness(blocked, replace_after_check)
        + f"""
import json
from ytp.archive import Archive
result = Archive.open({str(archive.root)!r}).adopt(include_ledger=False)
print(json.dumps(result))
"""
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-c", harness],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    result = json.loads(completed.stdout)
    assert result["adopted"] == result["invalid"] == 1
    assert result["errors"] == [
        {
            "path": blocked.name,
            "error": "Existing information sidecar is not a regular file; preserved.",
        }
    ]
    assert blocked.is_fifo()
    assert {path: path.read_bytes() for path in original} == original
    assert Archive.open(archive.root).status()["acquisitions"] == {"complete": 1}


@pytest.mark.skipif(os.name == "nt", reason="POSIX FIFO input boundary")
@pytest.mark.parametrize("replace_after_check", [False, True])
def test_explicit_ledger_rejects_nonregular_file_before_archive_creation(
    tmp_path, replace_after_check
):
    root = tmp_path / "archive"
    root.mkdir()
    ledger = tmp_path / "selected-ledger.txt"
    if replace_after_check:
        ledger.write_text("youtube abcdefghijk\n")
    else:
        os.mkfifo(ledger)
    config = tmp_path / "config.toml"
    config.write_text("schema_version = 1\n")
    arguments = [
        "--config",
        str(config),
        "--data-dir",
        str(tmp_path / "data"),
        "--json",
        "adopt",
        str(root),
        "--source",
        example_item()["webpage_url"],
        "--ledger",
        str(ledger),
    ]
    harness = (
        replacement_harness(ledger, replace_after_check)
        + f"""
from ytp.cli import main
raise SystemExit(main({arguments!r}))
"""
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-c", harness],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert completed.returncode == 2
    assert "Cannot read adoption ledger" in json.loads(completed.stdout)["error"]
    assert not completed.stderr
    assert ledger.is_fifo()
    assert not (root / ".ytp").exists()
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize(
    "field,value",
    [
        ("archive_id", ["invalid"]),
        ("source_url", ["https://example.test/video"]),
        ("source_kind", []),
        ("recipe", ["original"]),
        ("recipe_options", []),
        ("recipe_options", {"original": "--format best"}),
        ("variants", []),
        ("source_aliases", "https://example.test/video"),
        ("pending_adoption", "false"),
        ("adoption_item_keys", "youtube:abcdefghijk"),
        ("auth_profile", ["browser"]),
    ],
)
@pytest.mark.parametrize("already_open", [False, True])
def test_malformed_manifest_fails_before_writes(tmp_path, field, value, already_open):
    archive = archive_fixture(tmp_path)
    manifest = {**archive.manifest, field: value}
    atomic_json(archive.manifest_path, manifest)
    original = {path: path.read_bytes() for path in (archive.manifest_path, archive.database_path)}
    with pytest.raises(ArchiveError):
        if already_open:
            archive.begin_run()
        else:
            Archive.open(archive.root)
    assert {path: path.read_bytes() for path in original} == original


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_url", ["https://example.test/video"]),
        ("source_kind", ["video"]),
        ("recipe", ["original"]),
    ],
)
def test_invalid_creation_intent_leaves_no_archive_state(tmp_path, field, value):
    root = tmp_path / "new-archive"
    arguments = {"source_url": example_item()["webpage_url"], "source_kind": "video"}
    arguments[field] = value
    with pytest.raises(ArchiveError):
        Archive.create(root, **arguments)
    assert not root.exists()


@pytest.mark.parametrize("field,value", [("source_kind", []), ("recipe_options", [])])
def test_malformed_manifest_produces_cli_error_without_traceback(tmp_path, capsys, field, value):
    archive = archive_fixture(tmp_path)
    atomic_json(archive.manifest_path, {**archive.manifest, field: value})
    before = archive.database_path.read_bytes()
    config = tmp_path / "config.toml"
    config.write_text("schema_version = 1\n")
    assert (
        cli.main(
            [
                "--config",
                str(config),
                "--data-dir",
                str(tmp_path / "data"),
                "--json",
                "retry",
                str(archive.root),
            ]
        )
        == 2
    )
    captured = capsys.readouterr()
    assert "manifest" in json.loads(captured.out)["error"]
    assert not captured.err
    assert archive.database_path.read_bytes() == before
    assert not (tmp_path / "data").exists()


def test_restore_rejects_unknown_item_and_preserves_known_exclusion(tmp_path, capsys):
    archive = archive_fixture(tmp_path)
    archive.record_discovery([example_item()], complete=True)
    archive.exclude("youtube:abcdefghijk")
    before = archive.database_path.read_bytes()
    config = tmp_path / "config.toml"
    config.write_text("schema_version = 1\n")
    assert (
        cli.main(
            [
                "--config",
                str(config),
                "--data-dir",
                str(tmp_path / "data"),
                "--json",
                "restore",
                "youtube:wrong-item",
                "--path",
                str(archive.root),
            ]
        )
        == 2
    )
    captured = capsys.readouterr()
    assert "Unknown archive item" in json.loads(captured.out)["error"]
    assert not captured.err
    assert archive.database_path.read_bytes() == before
    assert archive.status()["excluded"] == 1
    archive.restore("youtube:abcdefghijk")
    archive.restore("youtube:abcdefghijk")
    assert archive.status()["excluded"] == 0
    assert len(archive.plan(persist=False)) == 1


def test_adoption_reports_invalid_sidecar_without_echoing_private_contents(tmp_path):
    archive = archive_fixture(tmp_path)
    sidecar = archive.root / "broken.info.json"
    payload = b'{"cookies":"synthetic-secret",'
    sidecar.write_bytes(payload)
    report = archive.adopt(include_ledger=False)
    assert report["invalid"] == 1
    assert report["errors"] == [
        {
            "path": sidecar.name,
            "error": "Existing information sidecar is not valid JSON; preserved.",
        }
    ]
    assert "synthetic-secret" not in json.dumps(report)
    assert sidecar.read_bytes() == payload


@pytest.mark.parametrize("retry", [False, True])
def test_interrupted_preview_matches_real_recovery_without_changing_files(tmp_path, retry):
    archive = archive_fixture(tmp_path)
    items = [
        {**example_item(), "id": identity, "title": identity}
        for identity in ("abcdefghijk", "lmnopqrstuv", "123456789ab", "234567890ab")
    ]
    archive.record_discovery(items, complete=True)
    planned = archive.plan()
    archive.begin_run()
    for item in planned[:3]:
        archive.mark_started(item)
    archive.record_result(planned[2], "original", {"status": "failed", "artifacts": []})
    before = {path: path.read_bytes() for path in archive.root.rglob("*") if path.is_file()}
    with archive._connection() as db:
        history = {
            table: [dict(row) for row in db.execute(f"SELECT * FROM {table}")]
            for table in ("acquisitions", "attempts", "runs")
        }

    preview = archive.plan(persist=False, retry=retry, include_interrupted=True)

    expected = {item["item_key"] for item in planned[:2] + planned[3:]}
    if retry:
        expected.add(planned[2]["item_key"])
    assert {item["item_key"] for item in preview} == expected
    assert {path: path.read_bytes() for path in archive.root.rglob("*") if path.is_file()} == before
    with archive._connection() as db:
        assert {
            table: [dict(row) for row in db.execute(f"SELECT * FROM {table}")] for table in history
        } == history
    assert archive.recover_interrupted() == 2
    assert archive.plan(retry=retry) == preview


def test_interrupted_preview_needs_exclusive_archive_access(tmp_path):
    archive = archive_fixture(tmp_path)
    archive.record_discovery([example_item()], complete=True)
    archive.mark_started(archive.plan()[0])
    other = Archive.open(archive.root)
    before = archive.database_path.read_bytes()
    with archive.lock(), pytest.raises(LockError, match="Another YTP operation"):
        other.plan(persist=False, include_interrupted=True)
    assert archive.database_path.read_bytes() == before


def test_interrupted_preview_does_not_resume_repair_journals(tmp_path, monkeypatch):
    archive = archive_fixture(tmp_path)
    archive.record_discovery([example_item()], complete=True)
    item = archive.plan()[0]
    archive.mark_started(item)
    journal = archive.meta / "repairs" / "fixture.json"
    atomic_json(journal, {"phase": "prepared", "paths": []})
    before = {path: path.read_bytes() for path in archive.root.rglob("*") if path.is_file()}

    def unexpected_recovery():
        raise AssertionError("A read-only preview must not resume repair moves")

    monkeypatch.setattr(archive, "_recover_repairs", unexpected_recovery)
    assert archive.plan(persist=False, include_interrupted=True) == [item]
    assert {path: path.read_bytes() for path in archive.root.rglob("*") if path.is_file()} == before


def test_interrupted_preview_cannot_be_used_to_bypass_persistent_recovery(tmp_path):
    archive = archive_fixture(tmp_path)
    archive.record_discovery([example_item()], complete=True)
    archive.mark_started(archive.plan()[0])
    before = archive.database_path.read_bytes()
    with pytest.raises(ArchiveError, match="read-only"):
        archive.plan(include_interrupted=True)
    assert archive.database_path.read_bytes() == before


@pytest.mark.parametrize("payload", [[], None, "broken"])
def test_malformed_repair_journal_is_reported_before_recovery_writes(tmp_path, payload):
    archive = archive_fixture(tmp_path)
    archive.record_discovery([example_item()], complete=True)
    archive.mark_started(archive.plan()[0])
    journal = archive.meta / "repairs" / "fixture.json"
    journal.parent.mkdir()
    journal.write_text(json.dumps(payload))
    before = {path: path.read_bytes() for path in archive.root.rglob("*") if path.is_file()}

    with pytest.raises(ArchiveError, match="Invalid repair journal: fixture.json"):
        archive.recover_interrupted()

    assert {path: path.read_bytes() for path in archive.root.rglob("*") if path.is_file()} == before
