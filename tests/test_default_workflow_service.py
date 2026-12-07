from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from ytp.archive import Archive, item_key
from ytp.common import YTPError
from ytp.config import Settings
from ytp.engine import EngineManager
from ytp.runner import Discovery
from ytp.service import Application

CHANNEL = "https://www.youtube.com/@fixture"
CHANNEL_ID = "UC" + "a" * 22
CANONICAL = f"https://www.youtube.com/channel/{CHANNEL_ID}"


def item(identity: str = "alpha") -> dict:
    return {
        "id": identity,
        "extractor_key": "Generic",
        "webpage_url": f"https://example.test/{identity}.mkv",
        "title": identity,
    }


class ControlledRunner:
    """Local presence fixtures exercise service/state decisions without a live site."""

    def __init__(self):
        self.items = [item()]
        self.known = {entry["webpage_url"]: entry for entry in self.items}
        self.source_id = CHANNEL_ID
        self.complete = True
        self.errors: list[dict] = []
        self.fail_next = 0
        self.discoveries: list[dict] = []
        self.downloads: list[dict] = []

    def discover(self, source, *, kind, auth_args=(), **kwargs):
        self.discoveries.append({"source": source, "kind": kind, "auth_args": auth_args})
        self.known.update({entry["webpage_url"]: entry for entry in self.items})
        return Discovery(
            items=list(self.items),
            source_url=source,
            source_kind=kind,
            source_id=self.source_id,
            complete=self.complete,
            errors=list(self.errors),
        )

    def download(self, url, destination, *, recipe, output_template=None, **kwargs):
        self.downloads.append({"url": url, "recipe": recipe, **kwargs})
        if self.fail_next:
            self.fail_next -= 1
            return {
                "status": "failed",
                "error_category": "network",
                "error_message": "Controlled temporary failure",
                "artifacts": [],
            }
        entry = self.known[url]
        extension = {"metadata": "info.json", "mp3": "mp3", "audio": "wav"}.get(recipe, "mkv")
        template = output_template or f"{entry['id']}.%(ext)s"
        path = Path(destination) / template.replace("%(ext)s", extension).replace("%%", "%")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            json.dumps(entry).encode() if recipe == "metadata" else b"local presence fixture"
        )
        return {
            "status": "complete",
            "item": entry,
            "engine_version": "controlled",
            "artifacts": [
                {"path": str(path), "role": "infojson" if recipe == "metadata" else "media"}
            ],
        }


@pytest.fixture
def working(tmp_path, monkeypatch):
    path = tmp_path / "working"
    path.mkdir()
    monkeypatch.chdir(path)
    return path


@pytest.fixture
def settings(tmp_path):
    return Settings(
        config_file=tmp_path / "config.toml", data_dir=tmp_path / "state", attempt_delay=0
    )


def application(settings, runner):
    app = Application(settings)
    app._runner = runner
    return app


def contents(path):
    return {p.relative_to(path): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def legacy_pair(path, entry, extension="mkv"):
    media = path / f"legacy-{entry['id']}.{extension}"
    media.write_bytes(b"existing local fixture")
    media.with_suffix(".info.json").write_text(json.dumps(entry))
    return media


@pytest.mark.parametrize(
    ("source", "kind", "command", "resolved_kind"),
    [
        ("https://www.youtube.com/watch?v=abcdefghijk&list=PLfixture", "auto", "get", "video"),
        (
            "https://www.youtube.com/watch?v=abcdefghijk&list=PLfixture",
            "playlist",
            "archive",
            "playlist",
        ),
        ("@fixture", "auto", "archive", "channel"),
        (f"{CHANNEL}/shorts", "auto", "archive", "section"),
        ("https://www.youtube.com/playlist?list=PLfixture", "auto", "archive", "playlist"),
    ],
)
def test_source_selects_the_default_workflow_without_initializing_a_plan(
    source, kind, command, resolved_kind, settings, working
):
    runner = ControlledRunner()
    result = application(settings, runner).acquire(source, kind=kind, plan=True)
    assert result["command"] == command
    assert result["destination"] == str(working)
    assert runner.discoveries[0]["kind"] == resolved_kind
    assert not (working / ".ytp").exists()
    assert not settings.data_dir.exists()


def test_repeating_channel_starts_retries_refreshes_and_reuses_success(settings, working):
    runner = ControlledRunner()
    runner.fail_next = 1
    first = application(settings, runner).acquire(CHANNEL)
    assert first["failed"] == 1
    assert first["archive"] == str(working)
    assert Archive.open(working).status()["acquisitions"] == {"failed": 1}

    paused = application(settings, runner).acquire(CHANNEL, retry=False)
    assert paused["planned"] == 0
    resumed = application(settings, runner).acquire(CHANNEL)
    assert resumed["succeeded"] == 1
    stored = next(working.rglob("*.mkv"))
    original_time = stored.stat().st_mtime_ns

    runner.items.append(item("beta"))
    refreshed = application(settings, runner).acquire(CHANNEL)
    assert refreshed["planned"] == refreshed["succeeded"] == 1
    assert application(settings, runner).acquire(CHANNEL)["planned"] == 0
    assert stored.stat().st_mtime_ns == original_time
    assert len(runner.downloads) == 3
    assert Archive.open(working).status()["acquisitions"] == {"complete": 2}
    assert all(call["source"] == CANONICAL for call in runner.discoveries[1:])


def test_saved_auth_recipe_and_options_survive_new_global_defaults(settings, working):
    settings = replace(settings, auth={"private": {"browser": "firefox"}})
    runner = ControlledRunner()
    first = application(settings, runner).acquire(
        CHANNEL, recipe="metadata", auth="private", extra_args=("--write-auto-subs",)
    )
    assert first["succeeded"] == 1
    assert first["variant"].startswith("metadata@")

    changed = replace(settings, recipe="mp3", subtitle_languages=("fr",))
    repeated = application(changed, runner).acquire(CHANNEL)
    resumed = application(changed, runner).acquire()
    for result in (repeated, resumed):
        assert result["planned"] == 0
        assert result["recipe"] == "metadata"
        assert result["variant"] == first["variant"]
    assert len(runner.downloads) == 1
    assert (
        runner.discoveries[-2:]
        == [
            {
                "source": CANONICAL,
                "kind": "channel",
                "auth_args": ("--cookies-from-browser", "firefox"),
            }
        ]
        * 2
    )


@pytest.mark.parametrize(("category", "attempts"), [("network", 1), ("bot", 0)])
def test_empty_rediscovery_preserves_known_work_and_reports_the_failure(
    category, attempts, settings, working
):
    runner = ControlledRunner()
    runner.fail_next = 1
    assert application(settings, runner).acquire(CHANNEL)["failed"] == 1
    runner.items = []
    runner.complete = False
    runner.errors = [{"category": category, "message": "Controlled discovery failure"}]
    resumed = application(settings, runner).acquire(CHANNEL)
    assert resumed["planned"] == 1
    assert resumed["succeeded"] == attempts
    assert resumed["discovery_complete"] is False
    assert resumed["discovery_errors"] == runner.errors
    assert resumed["stopped"] == ("bot" if category == "bot" else None)


def test_new_empty_collection_does_not_initialize_the_current_folder(settings, working):
    runner = ControlledRunner()
    runner.items = []
    notes = working / "notes.txt"
    notes.write_text("keep this file")
    with pytest.raises(YTPError, match="no archive was created"):
        application(settings, runner).acquire(CHANNEL)
    assert contents(working) == {Path("notes.txt"): b"keep this file"}


@pytest.mark.parametrize("source", ["https://www.youtube.com/@other", f"{CHANNEL}/shorts"])
def test_current_archive_rejects_a_different_collection_without_mutation(source, settings, working):
    runner = ControlledRunner()
    application(settings, runner).acquire(CHANNEL)
    before = contents(working)
    previous_calls = len(runner.discoveries)
    runner.source_id = "UC" + "b" * 22
    with pytest.raises(YTPError, match="different source"):
        application(settings, runner).acquire(source)
    assert contents(working) == before
    if source.endswith("/shorts"):
        assert len(runner.discoveries) == previous_calls


@pytest.mark.parametrize("explicit_video_archive", [False, True])
def test_same_command_preserves_intentional_deletion_until_explicit_repair(
    explicit_video_archive, settings, working
):
    runner = ControlledRunner()
    source = item()["webpage_url"] if explicit_video_archive else CHANNEL

    def run(**kwargs):
        app = application(settings, runner)
        method = app.archive if explicit_video_archive else app.acquire
        return method(source, **kwargs)

    assert run()["succeeded"] == 1
    stored = next(working.rglob("*.mkv"))
    stored.unlink()
    assert run()["planned"] == 0
    assert not stored.exists()
    assert run(repair=True)["succeeded"] == 1
    assert stored.read_bytes() == b"local presence fixture"


def test_plans_match_destination_retry_and_repair_without_archive_mutation(settings, working):
    runner = ControlledRunner()
    new = application(settings, runner).acquire(CHANNEL, retry=False, repair=True, plan=True)
    assert new["destination"] == str(working)
    assert new["retry"] is False
    assert new["repair"] is True
    assert not (working / ".ytp").exists()

    runner.fail_next = 1
    application(settings, runner).acquire(CHANNEL)
    before = contents(working)
    skipped = application(settings, runner).acquire(CHANNEL, retry=False, plan=True)
    retry = application(settings, runner).acquire(CHANNEL, repair=True, plan=True)
    resume = application(settings, runner).acquire(plan=True)
    assert skipped["known_work"] == []
    for result in (retry, resume):
        assert result["destination"] == str(working)
        assert result["retry"] is True
        assert len(result["known_work"]) == 1
    assert retry["repair"] is True
    assert resume["repair"] is False
    assert contents(working) == before


def test_configured_archive_root_remains_explicit_while_no_source_uses_current_folder(
    settings, working, tmp_path
):
    runner = ControlledRunner()
    application(settings, runner).acquire(CHANNEL)
    configured = replace(settings, archive_root=tmp_path / "collections")
    resumed = application(configured, runner).acquire()
    assert resumed["archive"] == str(working)
    assert resumed["planned"] == 0

    new = application(configured, runner).acquire(CHANNEL, plan=True)
    assert Path(new["destination"]).parent == configured.archive_root
    created = application(configured, runner).acquire(CHANNEL)
    assert created["archive"] == new["destination"]
    assert created["succeeded"] == 1


def test_registered_private_archive_reuses_auth_and_canonical_identity_before_discovery(
    settings, working, tmp_path
):
    configured = replace(
        settings,
        archive_root=tmp_path / "collections",
        auth={"private": {"browser": "firefox"}},
    )
    runner = ControlledRunner()
    first = application(configured, runner).acquire(
        CHANNEL, auth="private", recipe="audio", extra_args=("--format", "bestaudio")
    )
    changed = replace(configured, recipe="mp3", subtitle_languages=("fr",))
    repeated = application(changed, runner).acquire(CHANNEL)
    assert repeated["archive"] == first["archive"]
    assert repeated["planned"] == 0
    assert repeated["recipe"] == "audio"
    assert repeated["variant"] == first["variant"]
    assert runner.discoveries[-1] == {
        "source": CANONICAL,
        "kind": "channel",
        "auth_args": ("--cookies-from-browser", "firefox"),
    }
    assert not (working / ".ytp").exists()


def test_a_verified_new_channel_handle_becomes_a_saved_local_alias(settings, working):
    runner = ControlledRunner()
    first = application(settings, runner).acquire(CHANNEL)
    renamed = "https://www.youtube.com/@renamed"
    rebound = application(settings, runner).acquire(renamed)
    assert rebound["archive"] == first["archive"]
    assert rebound["planned"] == 0
    assert runner.discoveries[-1]["source"] == renamed
    assert Archive.open(working).manifest["source_aliases"] == [CHANNEL, renamed]
    application(settings, runner).acquire(renamed)
    assert runner.discoveries[-1]["source"] == CANONICAL


@pytest.mark.parametrize(
    ("continuation", "recipe"),
    [("url", None), ("no_source", None), ("no_discovery", None), ("no_source", "mp3")],
)
def test_interrupted_partial_initial_adoption_resumes_without_duplicate_media(
    continuation, recipe, settings, working, monkeypatch
):
    settings = replace(settings, auth={"private": {"browser": "firefox"}})
    runner = ControlledRunner()
    runner.items.append(item("beta"))
    originals = [legacy_pair(working, entry) for entry in runner.items]
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in originals}
    adopt = Archive.adopt

    def adopt_one_then_interrupt(archive, **kwargs):
        adopt(archive, **{**kwargs, "item_keys": {item_key(item())}})
        raise KeyboardInterrupt

    monkeypatch.setattr(Archive, "adopt", adopt_one_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        application(settings, runner).acquire(CHANNEL, auth="private")
    pending = Archive.open(working)
    assert pending.manifest["pending_adoption"] is True
    assert pending.manifest["adoption_item_keys"] == sorted(
        item_key(entry) for entry in runner.items
    )
    assert pending.manifest["auth_profile"] == "private"
    assert pending.manifest["recipe_options"]["original"][-2:] == ["--sub-langs", "en.*"]
    assert pending.status()["acquisitions"] == {"complete": 1}

    monkeypatch.setattr(Archive, "adopt", adopt)
    app = application(settings, runner)
    if continuation == "no_discovery":
        resumed = app.sync(working, discover=False)
    else:
        resumed = app.acquire(CHANNEL if continuation == "url" else None, recipe=recipe)
    assert resumed["planned"] == (2 if recipe else 0)
    assert resumed["succeeded"] == (2 if recipe else 0)
    assert len(runner.downloads) == (2 if recipe else 0)
    complete = Archive.open(working)
    assert "pending_adoption" not in complete.manifest
    assert "adoption_item_keys" not in complete.manifest
    assert complete.plan("original", persist=False) == []
    assert all(
        (path.read_bytes(), path.stat().st_mtime_ns) == saved for path, saved in before.items()
    )


@pytest.mark.parametrize("extra_args", [(), ("--format", "bestaudio")])
def test_private_configured_archive_survives_interruption_before_first_workflow_lock(
    extra_args, settings, working, tmp_path, monkeypatch
):
    configured = replace(
        settings,
        archive_root=tmp_path / "collections",
        auth={"private": {"browser": "firefox"}},
    )
    runner = ControlledRunner()
    create = Archive.create

    def create_then_interrupt(*args, **kwargs):
        create(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(Archive, "create", create_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        application(configured, runner).acquire(
            CHANNEL, recipe="audio", auth="private", extra_args=extra_args
        )
    assert not (configured.data_dir / "archives.json").exists()
    target = next(configured.archive_root.iterdir())
    archive = Archive.open(target)
    assert archive.manifest["auth_profile"] == "private"
    assert archive.manifest["recipe"] == "audio"
    assert "en.*" in archive.manifest["recipe_options"]["audio"]
    if extra_args:
        assert archive.manifest["recipe_options"]["audio"][-2:] == list(extra_args)
        assert not archive.manifest.get("pending_adoption")
    else:
        assert archive.manifest["pending_adoption"] is True
    original = legacy_pair(target, item(), "wav")
    original_time = original.stat().st_mtime_ns

    monkeypatch.setattr(Archive, "create", create)
    changed = replace(configured, recipe="mp3", subtitle_languages=("fr",))
    resumed = application(changed, runner).acquire(CHANNEL)
    assert resumed["archive"] == str(target)
    assert resumed["recipe"] == "audio"
    assert resumed["planned"] == resumed["succeeded"] == (1 if extra_args else 0)
    assert runner.discoveries[-1] == {
        "source": CANONICAL,
        "kind": "channel",
        "auth_args": ("--cookies-from-browser", "firefox"),
    }
    assert original.stat().st_mtime_ns == original_time
    assert not Archive.open(target).manifest.get("pending_adoption")
    assert len(list(configured.archive_root.iterdir())) == 1


def test_pending_adoption_without_saved_keys_waits_for_discovery(settings, working):
    Archive.create(working, CHANNEL, "channel", pending_adoption=True)
    legacy_pair(working, item())
    runner = ControlledRunner()
    assert application(settings, runner).sync(working, discover=False)["planned"] == 0
    assert runner.discoveries == []
    assert Archive.open(working).manifest["pending_adoption"] is True
    resumed = application(settings, runner).acquire()
    assert resumed["planned"] == 0
    assert Archive.open(working).status()["acquisitions"] == {"complete": 1}
    assert not Archive.open(working).manifest.get("pending_adoption")


def test_unrelated_corrupt_registered_database_does_not_block_a_valid_archive(
    settings, working, tmp_path
):
    configured = replace(settings, archive_root=tmp_path / "collections")
    damaged = Archive.create(
        configured.archive_root / "000-damaged",
        "https://www.youtube.com/@damaged",
        "channel",
        source_id="UC" + "b" * 22,
    )
    app = Application(configured)
    app._register(damaged)
    runner = ControlledRunner()
    good = application(configured, runner).acquire(CHANNEL)
    damaged.database_path.write_bytes(b"corrupt unrelated database")
    resumed = application(configured, runner).acquire(CHANNEL)
    assert resumed["archive"] == good["archive"]
    assert resumed["planned"] == 0
    before = contents(configured.archive_root)
    with pytest.raises(YTPError, match="database"):
        application(configured, runner).acquire("https://www.youtube.com/@damaged")
    assert contents(configured.archive_root) == before


def test_no_source_auth_override_is_only_for_that_run(settings, working):
    settings = replace(
        settings,
        auth={"private": {"browser": "firefox"}, "temporary": {"browser": "chrome"}},
    )
    runner = ControlledRunner()
    application(settings, runner).acquire(CHANNEL, auth="private")
    application(settings, runner).acquire(auth="temporary")
    assert runner.discoveries[-1]["auth_args"] == ("--cookies-from-browser", "chrome")
    assert Archive.open(working).manifest["auth_profile"] == "private"
    application(settings, runner).acquire()
    assert runner.discoveries[-1]["auth_args"] == ("--cookies-from-browser", "firefox")


def test_converted_single_youtube_video_does_not_satisfy_channel_original_recipe(settings, working):
    runner = ControlledRunner()
    video = {
        "id": "abcdefghijk",
        "extractor_key": "Youtube",
        "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
        "title": "video with audio conversion",
        "ext": "mp3",
        "vcodec": "none",
        "formats": [{"ext": "mp4", "vcodec": "avc1", "acodec": "mp4a"}],
    }
    runner.items = [video]
    app = application(settings, runner)
    assert app.acquire(video["webpage_url"], recipe="mp3")["succeeded"] == 1
    converted = next(working.glob("*.mp3"))
    converted.with_suffix(".info.json").write_text(json.dumps(video))
    before = converted.stat().st_mtime_ns
    archived = application(settings, runner).acquire(CHANNEL)
    assert archived["recipe"] == "original"
    assert archived["planned"] == archived["succeeded"] == 1
    assert converted.stat().st_mtime_ns == before
    assert len(list(working.rglob("*.mkv"))) == 1


def test_invalid_repair_and_scope_intents_fail_before_engine_bootstrap(
    settings, working, monkeypatch
):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid intent must fail before engine installation")

    monkeypatch.setattr(EngineManager, "resolve", unexpected)
    with pytest.raises(YTPError, match="Repair requires a saved archive"):
        Application(settings).acquire("https://www.youtube.com/watch?v=abcdefghijk", repair=True)
    with pytest.raises(YTPError, match="Supply a source URL with --as"):
        Application(settings).acquire(kind="channel")
