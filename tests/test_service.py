from __future__ import annotations

import functools
import http.server
import json
import sys
import threading
import wave
from dataclasses import replace

import pytest

from ytp.archive import Archive
from ytp.cli import main
from ytp.common import YTPError, atomic_json
from ytp.config import Settings
from ytp.engine import Engine, EngineManager
from ytp.runner import Discovery, Runner
from ytp.service import Application, Circuit


@pytest.fixture
def settings(tmp_path):
    return Settings(
        config_file=tmp_path / "config.toml", data_dir=tmp_path / "state", attempt_delay=0
    )


@pytest.fixture
def media(tmp_path):
    folder = tmp_path / "served"
    folder.mkdir()
    fixture = folder / "fixture.wav"
    with wave.open(str(fixture), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0\0" * 800)

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(folder))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/fixture.wav", fixture
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def real_engine(monkeypatch):
    pytest.importorskip("yt_dlp")
    engine = Engine(
        (sys.executable, "-m", "yt_dlp", "--no-plugin-dirs"), "integration", "local", "system"
    )
    monkeypatch.setattr(EngineManager, "resolve", lambda self, offline=False: engine)
    monkeypatch.setattr(EngineManager, "maybe_update_background", lambda self: False)
    return engine


@pytest.mark.integration
def test_archive_sync_audit_missing_repair_and_output_variant(
    settings, media, real_engine, tmp_path
):
    url, fixture = media
    app = Application(settings)
    target = tmp_path / "archive with spaces"
    created = app.archive(url, to=target)
    assert created["succeeded"] == 1, created
    archive = Archive.open(target)
    assert archive.status()["acquisitions"] == {"complete": 1}
    stored = next(target.rglob("*.wav"))
    assert stored.read_bytes() == fixture.read_bytes()
    timestamp = stored.stat().st_mtime_ns
    synced = app.sync(target)
    assert synced["planned"] == 0, synced
    assert stored.stat().st_mtime_ns == timestamp
    assert archive.audit(probe=True, hash_files=True, repair=True)["issues"] == []

    stored.unlink()
    assert archive.status()["missing"] == 1
    assert app.sync(target)["planned"] == 0  # Deletion may have been intentional.
    repaired = app.sync(target, repair=True)
    assert repaired["succeeded"] == 1, repaired
    assert stored.read_bytes() == fixture.read_bytes()
    assert archive.status()["missing"] == 0

    changed = app.sync(target, extra_args=("--format", "best"))
    assert changed["succeeded"] == 1, changed
    assert changed["variant"].startswith("original@")
    assert archive.status()["acquisitions"] == {"complete": 2}
    # The exact options persist, so a plain sync does not revert to another variant.
    repeated = Application(settings).sync(target)
    assert repeated["planned"] == 0
    assert repeated["variant"] == changed["variant"]


@pytest.mark.integration
def test_corruption_repair_retains_original_in_quarantine(settings, media, real_engine, tmp_path):
    url, fixture = media
    target = tmp_path / "archive"
    app = Application(settings)
    assert app.archive(url, to=target)["succeeded"] == 1
    archive = Archive.open(target)
    archive.audit(hash_files=True, repair=True)
    media_file = next(target.rglob("*.wav"))
    media_file.write_bytes(b"damaged but nonempty")
    findings = archive.audit(hash_files=True, repair=True)
    assert findings["issues"][0]["state"] == "hash_mismatch"
    repaired = app.sync(target, repair=True)
    assert repaired["succeeded"] == 1, repaired
    assert media_file.read_bytes() == fixture.read_bytes()
    quarantined = list((target / ".ytp/quarantine").rglob("*.wav"))
    assert len(quarantined) == 1
    assert quarantined[0].read_bytes() == b"damaged but nonempty"


@pytest.mark.integration
def test_cli_metadata_archive_status_and_nonmutating_preview(
    media, real_engine, tmp_path, monkeypatch, capsys
):
    url, _ = media
    target = tmp_path / "metadata archive"
    monkeypatch.setenv("YTP_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    assert main(["archive", url, "--recipe", "metadata", "--to", str(target), "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["result"]["succeeded"] == 1
    assert not list(target.rglob("*.wav"))
    archive = Archive.open(target)
    assert archive.status()["acquisitions"] == {"metadata_complete": 1}
    before = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    assert main(["sync", str(target), "--plan", "--json"]) == 0
    capsys.readouterr()
    after = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    assert before == after
    assert main(["status", str(target), "--offline", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["result"]["items"] == 1


@pytest.mark.integration
def test_adoption_indexes_actual_sidecar_and_media_without_rewriting(
    settings, media, real_engine, tmp_path
):
    url, _ = media
    target = tmp_path / "legacy"
    runner = Runner(real_engine.command, real_engine.version)
    result = runner.download(url, target, output_template="legacy [fixture].%(ext)s")
    assert result["status"] == "complete", result
    paths = [path for path in target.rglob("*") if path.is_file()]
    before = {path: path.read_bytes() for path in paths}
    adopted = Application(settings).adopt(target, url)
    assert adopted["adopted"] == 1, adopted
    assert all(path.read_bytes() == contents for path, contents in before.items())
    assert Application(settings).sync(target)["planned"] == 0


@pytest.mark.integration
def test_dated_archive_destination_with_actual_local_download(
    settings, media, real_engine, tmp_path, monkeypatch
):
    url, fixture = media
    app = Application(settings)
    inspect = app.inspect

    def dated_discovery(*args, **kwargs):
        discovery = inspect(*args, **kwargs)
        # The fixture controls the source date; extraction, transfer, sidecar
        # publication, and archive completion still use the real local engine.
        for item in discovery.items:
            item["upload_date"] = "20240302"
        return discovery

    monkeypatch.setattr(app, "inspect", dated_discovery)
    target = tmp_path / "dated archive"
    result = app.archive(url, to=target)
    assert result["succeeded"] == 1, result
    stored = next(target.rglob("*.wav"))
    assert stored.parent.name == "2024"
    assert stored.name.startswith("2024-03-02 - ")
    assert stored.read_bytes() == fixture.read_bytes()
    before = stored.stat().st_mtime_ns
    assert app.sync(target)["planned"] == 0
    assert stored.stat().st_mtime_ns == before
    assert Archive.open(target).audit(hash_files=True, probe=True)["issues"] == []


def test_interrupt_leaves_item_retryable_and_closes_run(settings, tmp_path):
    class InterruptedRunner:
        def discover(self, *args, **kwargs):
            return Discovery(
                items=[
                    {
                        "extractor_key": "Generic",
                        "id": "one",
                        "webpage_url": "https://example.test/one.mp4",
                    }
                ],
                source_url="https://example.test/one.mp4",
                source_kind="video",
            )

        def download(self, *args, **kwargs):
            raise KeyboardInterrupt

    app = Application(settings)
    app._runner = InterruptedRunner()
    target = tmp_path / "archive"
    with pytest.raises(KeyboardInterrupt):
        app.archive("https://example.test/one.mp4", to=target)
    archive = Archive.open(target)
    assert archive.status()["acquisitions"] == {"pending": 1}
    assert len(archive.plan(persist=False)) == 1


def test_site_circuit_stops_bot_immediately_and_does_not_make_member_permanent():
    circuit = Circuit(3)
    assert not circuit.observe({"status": "failed", "error_category": "members"})
    assert circuit.observe({"status": "failed", "error_category": "bot"})
    assert circuit.reason == "bot"
    circuit = Circuit(3)
    assert not circuit.observe({"status": "failed", "error_category": "network"})
    assert not circuit.observe({"status": "failed", "error_category": "network"})
    assert not circuit.observe({"status": "complete"})
    assert circuit.failures == 0


def test_invalid_managed_flags_fail_before_bootstrap(settings, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid intent must fail before engine installation")

    monkeypatch.setattr(EngineManager, "resolve", unexpected)
    with pytest.raises(YTPError):
        Application(settings).get("https://example.test/one.mp4", extra_args=("--exec", "bad"))


def test_local_operations_ignore_broken_engine_policy(settings, tmp_path):
    atomic_json(settings.engine_home / "policy.json", ["broken"])
    app = Application(settings, offline=True)
    assert app.registered_archives() == []
    with pytest.raises(YTPError, match="needs the network"):
        app.inspect("https://example.test/one.mp4")


def test_no_history_never_writes_receipts(settings):
    Application(settings, history=False)._receipt({"command": "get", "succeeded": 1})
    assert not settings.data_dir.exists()


def test_configured_archive_destination_uses_stable_identity(settings, tmp_path):
    settings = replace(settings, archive_root=tmp_path / "collections")
    app = Application(settings)
    archive = Archive.create(
        settings.archive_root / "old-handle",
        "https://www.youtube.com/@old",
        "channel",
        source_id="UCstable",
    )
    app._register(archive)
    discovery = Discovery(
        source_url="https://www.youtube.com/@new", source_kind="channel", source_id="UCstable"
    )
    assert app._destination(discovery) == archive.root


def test_separate_channel_sections_never_reuse_each_others_archive(settings, tmp_path):
    settings = replace(settings, archive_root=tmp_path / "collections")
    app = Application(settings)
    archive = Archive.create(
        settings.archive_root / "videos",
        "https://www.youtube.com/@channel/videos",
        "section",
        source_id="UCstable",
    )
    app._register(archive)
    shorts = Discovery(
        source_url="https://www.youtube.com/@channel/shorts",
        source_kind="section",
        source_id="UCstable",
    )
    assert app._destination(shorts) != archive.root
    videos = Discovery(
        source_url="https://www.youtube.com/@renamed/videos",
        source_kind="section",
        source_id="UCstable",
    )
    assert app._destination(videos) == archive.root


def test_explicit_destination_rejects_different_section(settings, tmp_path):
    target = tmp_path / "videos"
    Archive.create(
        target, "https://www.youtube.com/@channel/videos", "section", source_id="UCstable"
    )
    app = Application(settings)

    class DiscoveryOnly:
        def discover(self, *args, **kwargs):
            return Discovery(
                items=[{"id": "abcdefghijk", "extractor_key": "Youtube"}],
                source_url="https://www.youtube.com/@channel/shorts",
                source_kind="section",
                source_id="UCstable",
            )

    app._runner = DiscoveryOnly()
    with pytest.raises(YTPError, match="different source"):
        app.archive("https://www.youtube.com/@channel/shorts", to=target)


def test_first_sync_of_adopted_handle_binds_stable_channel_identity(settings, tmp_path):
    target = tmp_path / "archive"
    archive = Archive.create(target, "https://www.youtube.com/@old/shorts", "section")
    channel_id = "UC" + "a" * 22
    app = Application(settings)
    calls = []

    class DiscoveryOnly:
        def discover(self, source, **kwargs):
            calls.append(source)
            return Discovery(
                items=[],
                source_url=source,
                source_kind="section",
                source_id=channel_id,
            )

    app._runner = DiscoveryOnly()
    app.sync(archive.root)
    app.sync(archive.root)
    assert calls[1] == f"https://www.youtube.com/channel/{channel_id}/shorts"
    assert Archive.open(target).manifest["source_aliases"] == [
        "https://www.youtube.com/@old/shorts"
    ]


@pytest.mark.integration
@pytest.mark.parametrize("extra_args", [(), ("--format", "best")])
def test_bare_video_then_channel_in_nonempty_cwd_adopts_only_matching_baseline_media(
    extra_args, settings, media, real_engine, tmp_path, monkeypatch
):
    url, fixture = media
    target = tmp_path / "current folder"
    target.mkdir()
    monkeypatch.chdir(target)
    app = Application(settings)
    video = app.acquire(url)
    assert video["command"] == "get"
    assert video["succeeded"] == 1
    assert video["destination"] == str(target)
    assert not (target / ".ytp").exists()
    downloaded = next(target.glob("*.wav"))
    assert downloaded.read_bytes() == fixture.read_bytes()
    discovery = app.inspect(url)

    # A current directory can contain unrelated media and notes. Its matching
    # legacy pair may satisfy a baseline recipe, never arbitrary custom options.
    unrelated = target / "unrelated.info.json"
    unrelated.write_text(
        json.dumps(
            {
                "id": "unrelated",
                "extractor_key": "Generic",
                "webpage_url": "https://example.test/unrelated.wav",
            }
        )
    )
    (target / "unrelated.wav").write_bytes(fixture.read_bytes())
    (target / "notes.txt").write_text("unrelated notes")
    (target / "downloaded.txt").write_bytes(b"\xff unrelated non-UTF8 file")
    originals = {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in target.iterdir()
        if path.is_file()
    }
    channel = "https://www.youtube.com/@local-fixture"

    def discover_collection(source, *, kind, **kwargs):
        return Discovery(
            items=discovery.items,
            source_url=source,
            source_kind=kind,
            source_id="UC" + "c" * 22,
        )

    monkeypatch.setattr(app.runner(), "discover", discover_collection)
    archived = app.acquire(channel, extra_args=extra_args)
    assert archived["archive"] == str(target)
    assert archived["planned"] == (1 if extra_args else 0), archived
    assert archived["succeeded"] == (1 if extra_args else 0), archived
    archive = Archive.open(target)
    assert archive.status()["items"] == 1
    assert archive.status()["acquisitions"] == {"complete": 1}
    assert all(
        (path.read_bytes(), path.stat().st_mtime_ns) == saved for path, saved in originals.items()
    )
    repeated = app.acquire(channel)
    assert repeated["planned"] == 0
    assert repeated["variant"] == archived["variant"]
