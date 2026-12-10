from __future__ import annotations

import json

import pytest

from ytp.archive import Archive, _default_stem
from ytp.config import Settings
from ytp.runner import Discovery
from ytp.service import Application

URL = "https://www.youtube.com/watch?v=abcdefghijk"
CHANNEL = "https://www.youtube.com/@example"


def item(**changes):
    return {
        "id": "abcdefghijk",
        "extractor_key": "Youtube",
        "webpage_url": URL,
        "title": "An episode",
        "live_status": "not_live",
        **changes,
    }


class NamingRunner:
    def __init__(self):
        self.flat = item()
        self.full = item(upload_date="20240302")
        self.lookups = 0
        self.downloads = []
        self.fail_metadata = False
        self.fail_download = False

    def discover(self, source, *, kind="auto", **kwargs):
        if kind == "video":
            self.lookups += 1
            if self.fail_metadata:
                return Discovery(
                    source_url=URL,
                    source_kind="video",
                    complete=False,
                    errors=[{"category": "network", "message": "Temporary metadata failure"}],
                )
            return Discovery(items=[self.full.copy()], source_url=URL, source_kind="video")
        return Discovery(items=[self.flat.copy()], source_url=CHANNEL, source_kind="channel")

    def download(self, source, destination, *, output_template, **kwargs):
        self.downloads.append(output_template)
        path = destination / output_template.replace("%(ext)s", "mkv")
        path.parent.mkdir(parents=True, exist_ok=True)
        if self.fail_download:
            path.with_suffix(".mkv.part").write_bytes(b"partial")
            return {"status": "failed", "error_category": "network", "artifacts": []}
        path.write_bytes(b"nonempty synthetic presence evidence")
        return {"status": "complete", "artifacts": [{"path": path, "role": "media"}]}


@pytest.fixture
def application(tmp_path):
    settings = Settings(
        config_file=tmp_path / "config.toml", data_dir=tmp_path / "data", attempt_delay=0
    )
    app = Application(settings)
    runner = NamingRunner()
    app._runner = runner
    return app, runner, tmp_path / "archive"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("20240229", "2024-02-29"),
        ("20230229", None),
        ("20241301", None),
        ("2024", None),
        (20240302, None),
        ("２０２４０３０２", None),
        (None, None),
    ],
)
def test_upload_date_is_a_full_calendar_date(raw, expected):
    from ytp.archive import upload_date

    assert upload_date(item(upload_date=raw)) == expected


def test_dated_stem_keeps_identity_and_recipe():
    first = _default_stem(item(upload_date="20240302"), "original")
    assert first.startswith("2024/2024-03-02 - An episode [abcdefghijk-")
    assert _default_stem(item(upload_date="20240302"), "audio") == f"audio/{first}"
    assert _default_stem(item(upload_date="20241302"), "original").startswith("undated/")


def test_flat_listing_date_resolved_before_first_destination(application):
    app, runner, target = application
    result = app.archive(CHANNEL, to=target)
    assert result["succeeded"] == 1
    assert runner.lookups == 1
    assert runner.downloads[0].startswith("2024/2024-03-02 - An episode ")
    assert not (target / "undated").exists()
    assert app.sync(target)["planned"] == 0
    assert runner.lookups == 1


def test_known_date_does_not_trigger_another_metadata_request(application):
    app, runner, target = application
    runner.flat["upload_date"] = "20231215"
    assert app.archive(CHANNEL, to=target)["succeeded"] == 1
    assert runner.lookups == 0
    assert runner.downloads[0].startswith("2023/2023-12-15 - ")


def test_first_failed_download_binds_name_and_retry_preserves_partial(application):
    app, runner, target = application
    runner.fail_download = True
    assert app.archive(CHANNEL, to=target)["failed"] == 1
    partial = next(target.rglob("*.part"))
    runner.full.update(title="Changed title", upload_date="20250101")
    runner.fail_download = False
    assert app.sync(target)["succeeded"] == 1
    assert runner.lookups == 1
    assert runner.downloads[0] == runner.downloads[1]
    assert partial.read_bytes() == b"partial"


def test_failed_metadata_does_not_freeze_unknown_date(application):
    app, runner, target = application
    runner.fail_metadata = True
    assert app.archive(CHANNEL, to=target)["failed"] == 1
    assert runner.downloads == []
    archive = Archive.open(target)
    assert archive.status()["acquisitions"] == {}
    with archive._connection() as db:
        summary = json.loads(db.execute("SELECT summary_json FROM runs").fetchone()[0])
    assert summary["preparation_failures"] == [
        {
            "item_key": "youtube:abcdefghijk",
            "recipe": "original",
            "error_category": "network",
            "error_message": "Temporary metadata failure",
        }
    ]
    runner.fail_metadata = False
    assert app.sync(target)["succeeded"] == 1
    assert runner.lookups == 2
    assert runner.downloads[0].startswith("2024/2024-03-02 - ")


def test_unavailable_date_retains_honest_fallback(application):
    app, runner, target = application
    runner.full.pop("upload_date")
    assert app.archive(CHANNEL, to=target)["succeeded"] == 1
    assert runner.lookups == 1
    assert runner.downloads[0].startswith("undated/")


def test_live_item_does_not_bind_name_until_ready(application):
    app, runner, target = application
    runner.flat["live_status"] = "is_live"
    result = app.archive(CHANNEL, to=target)
    assert result["planned"] == 0
    assert runner.lookups == 0
    assert Archive.open(target).status()["acquisitions"] == {}
    assert Archive.open(target).status()["unacquired"]["deferred"] == 1
    runner.flat["live_status"] = "was_live"
    assert app.sync(target)["succeeded"] == 1
    assert runner.downloads[0].startswith("2024/2024-03-02 - ")


def test_wrong_metadata_identity_does_not_bind_or_download(application):
    app, runner, target = application
    runner.full["id"] = "lmnopqrstuv"
    runner.full["webpage_url"] = "https://www.youtube.com/watch?v=lmnopqrstuv"
    result = app.archive(CHANNEL, to=target)
    assert result["failed"] == 1
    assert result["stopped"] == "identity"
    assert runner.downloads == []
    assert Archive.open(target).status()["acquisitions"] == {}


def test_existing_pending_destination_survives_new_naming_policy(application):
    app, runner, target = application
    archive = Archive.create(target, CHANNEL, "channel")
    archive.record_discovery([item()], complete=True)
    planned = archive.plan()[0]
    with archive.lock(), archive._connection(write=True) as db:
        db.execute("UPDATE acquisitions SET output_stem='undated/old saved path'")
    path = target / "undated/old saved path.mkv.part"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old partial")
    result = app.sync(target)
    assert result["succeeded"] == 1
    assert runner.lookups == 0
    assert runner.downloads == ["undated/old saved path.%(ext)s"]
    assert path.read_bytes() == b"old partial"
    assert planned["item_key"] == "youtube:abcdefghijk"


def test_interrupt_after_binding_reuses_name_before_first_download(application, monkeypatch):
    app, runner, target = application
    started = Archive.mark_started

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(Archive, "mark_started", interrupt)
    with pytest.raises(KeyboardInterrupt):
        app.archive(CHANNEL, to=target)
    assert runner.downloads == []
    assert runner.lookups == 1
    monkeypatch.setattr(Archive, "mark_started", started)
    runner.full.update(upload_date="20250101", title="Later metadata")
    assert app.sync(target)["succeeded"] == 1
    assert runner.lookups == 1
    assert runner.downloads[0].startswith("2024/2024-03-02 - An episode ")


@pytest.mark.parametrize("live_in_listing", [True, False])
def test_live_item_cannot_starve_ready_work_under_limit(application, live_in_listing):
    app, _, target = application
    live_id, ready_id = "aaaaaaaaaaa", "bbbbbbbbbbb"
    live = item(
        id=live_id,
        webpage_url=f"https://www.youtube.com/watch?v={live_id}",
        live_status="is_live" if live_in_listing else "not_live",
    )
    ready = item(
        id=ready_id,
        webpage_url=f"https://www.youtube.com/watch?v={ready_id}",
        upload_date="20240302",
    )

    class QueueRunner(NamingRunner):
        ended = False

        def discover(self, source, *, kind="auto", **kwargs):
            if kind == "video":
                self.lookups += 1
                return Discovery(
                    source_url=source,
                    source_kind="video",
                    items=[
                        {
                            **live,
                            "live_status": "was_live" if self.ended else "is_live",
                            "upload_date": "20240303",
                        }
                    ],
                )
            return Discovery(
                source_url=CHANNEL,
                source_kind="channel",
                items=[
                    {**live, "live_status": "was_live" if self.ended else live["live_status"]},
                    ready,
                ],
            )

    runner = QueueRunner()
    app._runner = runner
    first = app.archive(CHANNEL, to=target, limit=1)
    assert first["succeeded"] == 1
    assert len(runner.downloads) == 1
    assert ready_id in runner.downloads[0]
    archive = Archive.open(target)
    assert archive.status()["unacquired"] == {"pending": 0, "deferred": 1}
    lookups = runner.lookups
    assert app.sync(target, discover=False, plan=True)["projected_work"] == []
    assert app.sync(target, discover=False, limit=1)["planned"] == 0
    assert runner.lookups == lookups

    runner.ended = True
    resumed = app.sync(target, limit=1)
    assert resumed["succeeded"] == 1
    assert len(runner.downloads) == 2
    assert live_id in runner.downloads[1]
    assert runner.downloads[1].startswith("2024/2024-03-03 - ")
