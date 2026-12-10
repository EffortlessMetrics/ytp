from __future__ import annotations

import json

import pytest

from ytp.archive import Archive
from ytp.cli import main
from ytp.config import Settings
from ytp.runner import Discovery
from ytp.service import Application


@pytest.mark.parametrize("interrupted", [False, True])
def test_offline_retry_plan_reads_known_work_without_discovery_or_engine(
    tmp_path, monkeypatch, capsys, interrupted
):
    config = tmp_path / "config.toml"
    config.write_text("schema_version = 1\n", encoding="utf-8")
    archive = Archive.create(tmp_path / "archive", "https://www.youtube.com/@example", "channel")
    archive.record_discovery(
        [
            {
                "id": identity,
                "extractor_key": "Youtube",
                "webpage_url": f"https://www.youtube.com/watch?v={identity}",
                "title": f"Known {identity}",
            }
            for identity in ("abcdefghijk", "bcdefghijkl")
        ],
        complete=True,
    )
    if interrupted:
        for item in archive.plan():
            archive.mark_started(item)
    before = {path: path.read_bytes() for path in archive.root.rglob("*") if path.is_file()}

    def unexpected(*args, **kwargs):
        raise AssertionError("A local retry preview must not discover or construct the engine")

    monkeypatch.setattr(Application, "inspect", unexpected)
    monkeypatch.setattr(Application, "runner", unexpected)
    code = main(
        [
            "--config",
            str(config),
            "--data-dir",
            str(tmp_path / "unused-state"),
            "retry",
            str(archive.root),
            "--plan",
            "--offline",
            "--json",
            "--limit",
            "1",
        ]
    )
    assert code == 0
    result = json.loads(capsys.readouterr().out)["result"]
    assert result["plan"] is True
    assert result["discovery"] is None
    assert len(result["known_work"]) == 1
    assert {path: path.read_bytes() for path in archive.root.rglob("*") if path.is_file()} == before
    assert not (tmp_path / "unused-state").exists()


@pytest.mark.parametrize("command", ["sync", "archive"])
def test_saved_archive_preview_includes_interrupted_work_without_recovering(
    tmp_path, monkeypatch, command
):
    source = "https://www.youtube.com/@example"
    archive = Archive.create(tmp_path / "archive", source, "channel")
    items = [
        {
            "id": "abcdefghijk",
            "extractor_key": "Youtube",
            "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
            "title": "Interrupted item",
        }
    ]
    archive.record_discovery(items, complete=True)
    archive.mark_started(archive.plan()[0])
    before = {path: path.read_bytes() for path in archive.root.rglob("*") if path.is_file()}
    settings = Settings(config_file=tmp_path / "config.toml", data_dir=tmp_path / "unused-state")
    app = Application(settings)

    def unexpected(*args, **kwargs):
        raise AssertionError("Preview must not recover interrupted work or construct the engine")

    monkeypatch.setattr(Archive, "recover_interrupted", unexpected)
    monkeypatch.setattr(Application, "runner", unexpected)
    monkeypatch.setattr(
        Application,
        "inspect",
        lambda *_: Discovery(items=items, source_url=source, source_kind="channel"),
    )
    if command == "sync":
        result = app.sync(archive.root, plan=True, retry=False)
    else:
        result = app.archive(source, to=archive.root, plan=True, retry=False)
    assert len(result["known_work"]) == 1
    assert result["known_work"][0]["id"] == "abcdefghijk"
    assert result["retry"] is False
    assert {path: path.read_bytes() for path in archive.root.rglob("*") if path.is_file()} == before
    assert not settings.data_dir.exists()


@pytest.mark.parametrize("arguments", [["sync", "--plan"], ["retry"]])
def test_offline_network_workflows_still_refuse_execution(tmp_path, arguments, capsys):
    config = tmp_path / "config.toml"
    config.write_text("schema_version = 1\n", encoding="utf-8")
    archive = Archive.create(tmp_path / "archive", "https://www.youtube.com/@example", "channel")
    code = main(
        [
            "--config",
            str(config),
            "--data-dir",
            str(tmp_path / "unused-state"),
            *arguments,
            str(archive.root),
            "--offline",
            "--json",
        ]
    )
    assert code == 2
    assert "network" in json.loads(capsys.readouterr().out)["error"].lower()
    assert not (tmp_path / "unused-state").exists()
