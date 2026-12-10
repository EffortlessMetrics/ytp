from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from ytp import cli
from ytp.archive import Archive, ArchiveError, item_key
from ytp.common import atomic_json
from ytp.config import Settings
from ytp.runner import Discovery
from ytp.service import Application

CHANNEL_ID = "UC" + "a" * 22
CHANNEL = f"https://www.youtube.com/channel/{CHANNEL_ID}"


def entry(identity: str, **updates) -> dict:
    return {
        "id": identity,
        "extractor_key": "Generic",
        "webpage_url": f"https://example.test/{identity}.wav",
        "title": identity,
        **updates,
    }


def snapshot(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def complete(archive: Archive, item: dict, recipe="original") -> Path:
    output = archive.root / f"{recipe}-{item['id']}.wav"
    output.write_bytes(b"synthetic local audio")
    assert (
        archive.record_result(item, recipe, {"status": "complete", "artifacts": [str(output)]})[
            "status"
        ]
        == "complete"
    )
    return output


@pytest.fixture
def archive(tmp_path):
    return Archive.create(tmp_path / "archive", CHANNEL, "channel", source_id=CHANNEL_ID)


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("repair", [False, True])
def test_projection_matches_import_then_recovery_without_writing(archive, retry, repair):
    items = [
        entry(name)
        for name in ("complete", "deferred", "excluded", "failed", "missing", "old", "running")
    ]
    archive.record_discovery(items, complete=True, source_id=CHANNEL_ID)
    planned = {item["id"]: item for item in archive.plan()}
    complete(archive, planned["complete"])
    complete(archive, planned["missing"]).unlink()
    archive.record_result(planned["failed"], "original", {"status": "failed"})
    archive.record_result(planned["deferred"], "original", {"status": "deferred"})
    archive.record_discovery([entry("deferred", live_status="is_live")], complete=False)
    archive.exclude(item_key(planned["excluded"]))
    archive.mark_started(planned["running"])
    fresh = [
        entry("deferred", live_status="not_live", title="Finished stream"),
        entry("excluded"),
        entry("new", title="First occurrence"),
        entry("new", title="Last occurrence"),
    ]
    before = snapshot(archive.root)

    projected = archive.plan(
        retry=retry,
        repair=repair,
        persist=False,
        include_interrupted=True,
        observed_items=fresh,
        observed_source_id=CHANNEL_ID,
    )

    assert snapshot(archive.root) == before
    expected = {"deferred", "new", "old", "running"}
    if retry:
        expected.add("failed")
    if repair:
        expected.add("missing")
    assert {item["id"] for item in projected} == expected
    assert next(item for item in projected if item["id"] == "new")["title"] == "Last occurrence"
    assert next(item for item in projected if item["id"] == "new")["output_bound"] is False
    assert all(item["output_bound"] for item in projected if item["id"] != "new")
    archive.recover_interrupted()
    archive.record_discovery(fresh, complete=True, source_id=CHANNEL_ID)
    assert archive.plan(retry=retry, repair=repair, persist=False) == projected


def test_projection_rejects_source_rebinding_and_persistent_use(archive):
    archive.record_discovery([entry("saved")], complete=True)
    before = snapshot(archive.root)
    with pytest.raises(ArchiveError, match="identity changed"):
        archive.plan(persist=False, observed_items=[entry("new")], observed_source_id="different")
    with pytest.raises(ArchiveError, match="read-only"):
        archive.plan(observed_items=[entry("new")])
    assert snapshot(archive.root) == before


class ObservedRunner:
    def __init__(self, items, *, errors=None, complete=True):
        self.items = items
        self.errors = errors or []
        self.complete = complete
        self.downloaded = []

    def discover(self, source, *, kind, **kwargs):
        return Discovery(
            items=self.items,
            source_url=CHANNEL,
            source_kind="channel",
            source_id=CHANNEL_ID,
            errors=self.errors,
            complete=self.complete,
        )

    def download(self, source, destination, **kwargs):
        self.downloaded.append(source)
        return {"status": "failed", "error_category": "fixture", "artifacts": []}


@pytest.mark.parametrize("command", ["sync", "archive"])
def test_service_plan_projects_new_items_and_applies_limit_after_merging(
    archive, tmp_path, command
):
    archive.record_discovery([entry("old")], complete=True)
    complete(archive, entry("old"))
    runner = ObservedRunner([entry("new-b"), entry("new-a")])
    settings = Settings(
        config_file=tmp_path / "config.toml", data_dir=tmp_path / "data", attempt_delay=0
    )
    app = Application(settings)
    app._runner = runner
    before = snapshot(archive.root)
    if command == "sync":
        preview = app.sync(archive.root, plan=True, limit=1)
    else:
        preview = app.archive(CHANNEL, to=archive.root, plan=True, limit=1)
    assert preview["known_work"] == []
    assert [item["id"] for item in preview["projected_work"]] == ["new-a"]
    assert preview["default_recipe"] == preview["recipe"] == "original"
    assert preview["projection_warnings"] == []
    assert snapshot(archive.root) == before
    assert runner.downloaded == []
    assert not settings.data_dir.exists()

    result = app.sync(archive.root, limit=1)
    assert [item["item_key"] for item in result["results"]] == [
        item["item_key"] for item in preview["projected_work"]
    ]


def test_offline_retry_projection_never_resolves_a_runner(archive, tmp_path, monkeypatch):
    archive.record_discovery([entry("new")], complete=True)
    settings = Settings(config_file=tmp_path / "config.toml", data_dir=tmp_path / "data")
    app = Application(settings, offline=True)
    monkeypatch.setattr(
        app, "runner", lambda: pytest.fail("Offline preview must not resolve an engine")
    )
    before = snapshot(archive.root)

    result = app.sync(archive.root, discover=False, plan=True)

    assert result["projected_work"] == result["known_work"]
    assert result["projected_work"][0]["output_bound"] is False
    assert snapshot(archive.root) == before
    assert not settings.data_dir.exists()


@pytest.mark.parametrize("recovery", ["adoption", "repair", "invalid_journal"])
def test_preview_reports_recovery_boundaries_without_resuming(
    archive, tmp_path, monkeypatch, recovery
):
    item = entry("saved")
    archive.record_discovery([item], complete=True)
    if recovery == "adoption":
        archive.manifest["pending_adoption"] = True
        atomic_json(archive.manifest_path, archive.manifest)
    elif recovery == "repair":
        complete(archive, item).unlink()
        archive.prepare_repair(archive.plan(repair=True)[0])
        journal = next((archive.meta / "repairs").glob("*.json"))
        payload = json.loads(journal.read_text())
        payload["phase"] = "quarantined"
        atomic_json(journal, payload)
    else:
        journal = archive.meta / "repairs" / "invalid.json"
        journal.parent.mkdir()
        journal.write_text("{invalid")
    before = snapshot(archive.root)
    monkeypatch.setattr(
        Archive, "_recover_repairs", lambda self: pytest.fail("Preview must never run recovery")
    )
    settings = Settings(config_file=tmp_path / "config.toml", data_dir=tmp_path / "data")
    app = Application(settings, offline=True)

    preview = app.sync(archive.root, discover=False, plan=True, repair=True)

    assert preview["projected_work"] is None
    assert preview["projection_warnings"]
    assert snapshot(archive.root) == before
    assert not settings.data_dir.exists()


@pytest.mark.parametrize("category", ["bot", "network"])
def test_discovery_circuit_stop_is_distinct_from_partial_discovery(archive, tmp_path, category):
    runner = ObservedRunner([entry("new")], errors=[{"category": category}], complete=False)
    settings = Settings(config_file=tmp_path / "config.toml", data_dir=tmp_path / "data")
    app = Application(settings)
    app._runner = runner
    before = snapshot(archive.root)

    preview = app.sync(archive.root, plan=True)

    assert preview["discovery"]["complete"] is False
    if category == "bot":
        assert preview["projected_work"] == []
        assert preview["stopped"] == "bot"
        assert preview["projection_warnings"]
    else:
        assert [item["id"] for item in preview["projected_work"]] == ["new"]
        assert preview["stopped"] is None
    assert snapshot(archive.root) == before


def test_status_separates_latest_run_damage_and_unbound_work(archive):
    items = [entry(name) for name in ("healthy", "missing", "damaged", "new", "live", "excluded")]
    items[4]["live_status"] = "is_live"
    archive.record_discovery(items, complete=True)
    complete(archive, items[0])
    complete(archive, items[1]).unlink()
    damaged = complete(archive, items[2], "audio")
    archive.audit(hash_files=True, repair=True)
    damaged.write_bytes(b"changed--local audio!")
    archive.audit(hash_files=True, repair=True)
    archive.exclude(item_key(items[-1]))
    run = archive.begin_run()
    archive.end_run(
        run,
        "partial",
        {
            "recipe": "audio",
            "variant": "audio",
            "planned": 3,
            "failed": 1,
            "results": [{"private": "not a compact summary"}],
        },
    )
    before = snapshot(archive.root)

    status = archive.status()

    assert status["missing"] == len(status["missing_items"]) == 2
    issues = {item["item_key"]: item for item in status["missing_items"]}
    assert issues[item_key(items[1])]["recipe"] == "original"
    assert issues[item_key(items[1])]["artifacts"][0]["state"] == "missing"
    assert "hash_mismatch" in issues[item_key(items[2])]["artifacts"][0]["problems"]
    assert status["acquisitions_by_recipe"] == {
        "audio": {"complete": 1},
        "original": {"complete": 2},
    }
    assert status["unacquired"] == {"pending": 1, "deferred": 1}
    assert status["last_run"]["id"] == run
    assert status["last_run"]["status"] == "partial"
    assert status["last_run"]["summary"] == {
        "recipe": "audio",
        "variant": "audio",
        "planned": 3,
        "failed": 1,
    }
    assert status["last_scan"]["complete"] == 1
    assert status["default_recipe"] == status["recipe"] == "original"
    assert snapshot(archive.root) == before


def test_empty_archive_status_has_no_run_or_damage(archive):
    status = archive.status()
    assert status["last_run"] is None
    assert status["missing_items"] == []
    assert status["unacquired"] == {"pending": 0, "deferred": 0}
    assert status["acquisitions_by_recipe"] == {}


@pytest.mark.parametrize(
    "summary", ["[invalid", "[]", json.dumps({"engine_version": "x" * (3 * 1024 * 1024)})]
)
def test_status_keeps_counts_when_old_run_summary_cannot_be_displayed(archive, summary):
    run = archive.begin_run()
    with archive._connection(write=True) as db:
        db.execute("UPDATE runs SET summary_json=? WHERE id=?", (summary, run))
    before = snapshot(archive.root)

    result = archive.status()

    assert result["acquisitions"] == {}
    assert result["last_run"]["status"] == "running"
    assert result["last_run"]["summary"] == {}
    assert result["last_run"]["summary_error"]
    assert snapshot(archive.root) == before


def test_large_run_keeps_compact_counts_and_bounded_preparation_failures(archive):
    failures = [
        {
            "item_key": item_key(entry(str(index))),
            "recipe": "original",
            "error_category": "network",
            "error_message": "metadata failed " + "x" * 4000,
        }
        for index in range(25)
    ]
    run = archive.begin_run()
    archive.end_run(
        run,
        "partial",
        {
            "recipe": "original",
            "planned": 25,
            "failed": 25,
            "preparation_failures": failures,
            "results": ["private large historical payload " + "x" * (3 * 1024 * 1024)],
        },
    )
    before = snapshot(archive.root)

    status = archive.status()

    summary = status["last_run"]["summary"]
    assert summary["failed"] == summary["planned"] == 25
    assert summary["preparation_failures"] == failures[:20]
    assert summary["preparation_failures_total"] == 25
    assert "results" not in summary
    assert "summary_error" not in status["last_run"]
    assert snapshot(archive.root) == before


def test_compact_run_reader_supports_sqlite_without_json_functions(archive):
    run = archive.begin_run()
    archive.end_run(run, "complete", {"recipe": "audio", "succeeded": 1})
    with archive._connection() as db:

        class WithoutJson:
            def execute(self, query, arguments=()):
                if "json_valid" in query:
                    raise sqlite3.OperationalError("no such function: json_valid")
                return db.execute(query, arguments)

        result = Archive._last_run(WithoutJson())
    assert result["summary"] == {"recipe": "audio", "succeeded": 1}


@pytest.mark.parametrize("json_functions", [True, False])
def test_status_displays_valid_diagnostics_when_saved_entries_are_malformed(
    archive, json_functions, capsys
):
    item = entry("healthy")
    archive.record_discovery([item], complete=True)
    complete(archive, item)
    valid = {
        "item_key": "generic:unbound",
        "recipe": "original",
        "error_category": "network",
        "error_message": "Metadata lookup failed",
    }
    failures = [{}, None, "invalid", {**valid, "error_message": None}, valid]
    run = archive.begin_run()
    archive.end_run(
        run,
        "partial",
        {"planned": 5, "failed": 5, "preparation_failures": failures},
    )
    before = snapshot(archive.root)

    status = archive.status()
    if not json_functions:
        with archive._connection() as db:

            class WithoutJson:
                def execute(self, query, arguments=()):
                    if "json_valid" in query:
                        raise sqlite3.OperationalError("no such function: json_valid")
                    return db.execute(query, arguments)

            status["last_run"] = Archive._last_run(WithoutJson())
    cli._print_result(status, False)

    summary = status["last_run"]["summary"]
    assert status["acquisitions"] == {"complete": 1}
    assert summary["planned"] == summary["failed"] == 5
    assert summary["preparation_failures"] == [valid]
    assert summary["preparation_failures_total"] == 5
    assert status["last_run"]["summary_error"]
    output = capsys.readouterr().out
    assert "1 known items; acquisitions: 1 complete." in output
    assert "Some saved preparation diagnostics are invalid" in output
    assert "Preparation failed: generic:unbound [original]; network" in output
    assert "Showing 1 of 5 preparation failures" in output
    assert snapshot(archive.root) == before


def test_preexisting_batch_circuit_also_stops_known_work_projection(archive, tmp_path):
    archive.record_discovery([entry("new")], complete=True)
    settings = Settings(config_file=tmp_path / "config.toml", data_dir=tmp_path / "data")
    app = Application(settings, offline=True)
    app.circuit.reason = "tls"
    before = snapshot(archive.root)

    preview = app.sync(archive.root, discover=False, plan=True)

    assert len(preview["known_work"]) == 1
    assert preview["projected_work"] == []
    assert preview["stopped"] == "tls"
    assert snapshot(archive.root) == before
