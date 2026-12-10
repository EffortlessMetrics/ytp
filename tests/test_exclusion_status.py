"""Saved exclusions must remain discoverable and reversible through the CLI."""

from __future__ import annotations

import json

import pytest

from ytp import cli
from ytp.archive import Archive, item_key


@pytest.fixture
def excluded_archive(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("schema_version = 1\n", encoding="utf-8")
    archive = Archive.create(tmp_path / "archive", "https://example.test/media", "video")
    items = [
        {
            "id": "media",
            "extractor_key": "Generic",
            "webpage_url": f"https://example.test/{name}/media",
            "title": f"Fixture {name}",
        }
        for name in ("first", "second")
    ]
    archive.record_discovery(items, complete=True)
    keys = sorted(item_key(item) for item in items)
    for key in reversed(keys):
        archive.exclude(key)
    options = ["--config", str(config), "--data-dir", str(tmp_path / "state"), "--offline"]
    return archive, keys, options


def test_status_exposes_sorted_generic_keys_for_later_restoration(excluded_archive, capsys):
    archive, keys, options = excluded_archive
    before = {path: path.read_bytes() for path in archive.root.rglob("*") if path.is_file()}

    assert cli.main([*options, "status", str(archive.root), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["result"]
    assert result["excluded"] == 2
    assert [row["item_key"] for row in result["excluded_items"]] == keys
    assert all(row["reason"] == "user" and row["excluded_at"] for row in result["excluded_items"])
    assert {path: path.read_bytes() for path in archive.root.rglob("*") if path.is_file()} == before

    restored_key = result["excluded_items"][0]["item_key"]
    assert cli.main([*options, "restore", restored_key, "--path", str(archive.root), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["result"]["item"] == restored_key
    assert [item_key(item) for item in archive.plan(persist=False)] == [restored_key]
    assert archive.status()["excluded"] == 1


def test_status_retains_original_exclusion_time_when_reason_changes(excluded_archive, monkeypatch):
    archive, keys, _ = excluded_archive
    original = archive.status()["excluded_items"][0]["excluded_at"]
    monkeypatch.setattr("ytp.archive._now", lambda: "2099-01-01T00:00:00+00:00")

    archive.exclude(keys[0], "Review later")

    assert archive.status()["excluded_items"][0] == {
        "item_key": keys[0],
        "reason": "Review later",
        "excluded_at": original,
    }


def test_human_status_lists_excluded_keys_and_sanitized_reasons(excluded_archive, capsys):
    archive, keys, options = excluded_archive
    archive.exclude(keys[0], "Review token=fixture_secret\x1b[31m")

    assert cli.main([*options, "status", str(archive.root)]) == 0

    output = capsys.readouterr()
    assert "2 excluded." in output.out
    assert all(f"Excluded: {key}" in output.out for key in keys)
    assert "Review" in output.out
    assert "fixture_secret" not in output.out
    assert "\x1b" not in output.out
    assert not output.err


def test_status_has_empty_exclusion_list_after_restoration(excluded_archive):
    archive, keys, _ = excluded_archive
    for key in keys:
        archive.restore(key)

    result = archive.status()

    assert result["excluded"] == 0
    assert result["excluded_items"] == []
