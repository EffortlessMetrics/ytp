from __future__ import annotations

import functools
import http.server
import json
import sys
import threading
import wave
from pathlib import Path

import pytest

from ytp.archive import Archive
from ytp.common import YTPError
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
def local_sources(tmp_path, monkeypatch):
    pytest.importorskip("yt_dlp")
    folder = tmp_path / "served"
    folder.mkdir()
    for name, samples in (("first", 80), ("second", 160), ("third", 240), ("tiny", 8)):
        with wave.open(str(folder / f"{name}.wav"), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\0\0" * samples)
    for name, media in (("single", ["first"]), ("multiple", ["first", "second"])):
        (folder / f"{name}.html").write_text(
            "<html><title>Local fixture</title>"
            + "".join(f'<video controls src="/{item}.wav"></video>' for item in media)
            + "</html>",
            encoding="utf-8",
        )

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(folder))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    engine = Engine(
        (sys.executable, "-m", "yt_dlp", "--no-plugin-dirs"), "integration", "local", "system"
    )
    monkeypatch.setattr(EngineManager, "resolve", lambda self, offline=False: engine)
    monkeypatch.setattr(EngineManager, "maybe_update_background", lambda self: False)
    try:
        yield f"http://127.0.0.1:{server.server_port}", Runner(engine.command, engine.version)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.integration
@pytest.mark.parametrize("workflow", ["get", "archive"])
@pytest.mark.parametrize("limit", [None, 1])
def test_multiple_generic_videos_are_rejected_before_destination_writes(
    settings, local_sources, tmp_path, workflow, limit
):
    base, _ = local_sources
    destination = tmp_path / "destination"
    with pytest.raises(YTPError, match="multiple|collection"):
        getattr(Application(settings), workflow)(
            f"{base}/multiple.html", to=destination, limit=limit
        )
    assert not destination.exists()


def test_generic_collection_archive_is_rejected_before_engine_resolution(settings, tmp_path):
    app = Application(settings)

    def unexpected_engine():
        pytest.fail("Unsupported collection must be rejected before engine resolution")

    app.runner = unexpected_engine
    destination = tmp_path / "destination"
    with pytest.raises(YTPError, match="collection.*YouTube|YouTube.*collection"):
        app.archive("https://example.test/collection", kind="playlist", to=destination)
    assert not destination.exists()


@pytest.mark.integration
def test_runner_rejects_collection_locator_before_media_and_accepts_single_embed(
    local_sources, tmp_path
):
    base, runner = local_sources
    rejected = tmp_path / "rejected"
    result = runner.download(f"{base}/multiple.html", rejected)
    assert result["status"] == "failed", result
    assert result["error_category"] == "identity", result
    assert "collection" in result["error_message"].lower()
    assert not list(rejected.rglob("*.wav"))
    assert not list(rejected.rglob("*.info.json"))
    accepted = runner.download(f"{base}/single.html", tmp_path / "accepted")
    assert accepted["status"] == "complete", accepted


@pytest.mark.integration
def test_filter_notice_text_in_a_completed_filename_is_not_a_collection_rejection(
    local_sources, tmp_path
):
    base, runner = local_sources
    destination = tmp_path / "download"
    result = runner.download(
        f"{base}/first.wav",
        destination,
        output_template="does not pass filter (!playlist_index).%(ext)s",
    )
    assert result["status"] == "complete", result
    assert result["error_category"] is None
    assert (destination / "does not pass filter (!playlist_index).wav").stat().st_size > 0


@pytest.mark.integration
@pytest.mark.parametrize("option,value", [("--max-filesize", "1"), ("--min-filesize", "1M")])
def test_size_exclusion_is_persisted_and_reconsidered_when_policy_changes(
    settings, local_sources, tmp_path, option, value
):
    base, _ = local_sources
    destination = tmp_path / "archive"
    result = Application(settings).archive(
        f"{base}/first.wav", to=destination, extra_args=(option, value)
    )
    assert result["policy_excluded"] == 1, result
    assert result["failed"] == result["succeeded"] == 0
    assert result["stopped"] is None
    assert result["results"][0]["error_category"] == option.removeprefix("--").replace("-", "_")
    archive = Archive.open(destination)
    status = archive.status()
    assert status["acquisitions"] == {"policy_excluded": 1}
    assert status["missing"] == 0
    assert status["failures"] == []
    assert status["policy_exclusions"][0]["error_message"]
    assert not list(destination.rglob("*.wav"))
    assert Application(settings).sync(destination)["planned"] == 0
    changed = Application(settings).sync(destination, extra_args=("--max-filesize", "1M"))
    assert changed["succeeded"] == 1, changed
    assert changed["variant"] != result["variant"]
    assert archive.status()["acquisitions"] == {"policy_excluded": 1, "complete": 1}


def test_policy_exclusions_do_not_increment_or_reset_shared_failure_streak():
    circuit = Circuit(3)
    assert not circuit.observe({"status": "failed", "error_category": "network"})
    for _ in range(4):
        assert not circuit.observe({"status": "policy_excluded", "error_category": "max_filesize"})
    assert circuit.failures == 1
    assert not circuit.observe({"status": "failed", "error_category": "network"})
    assert circuit.observe({"status": "failed", "error_category": "network"})


@pytest.mark.integration
def test_three_real_policy_exclusions_do_not_stop_later_eligible_media(
    settings, local_sources, tmp_path
):
    base, runner = local_sources

    class LocalChannelRunner(Runner):
        def discover(self, source, **kwargs):
            return Discovery(
                items=[
                    super(LocalChannelRunner, self).discover(f"{base}/{name}.wav").items[0]
                    for name in ("first", "second", "third", "tiny")
                ],
                source_url=source,
                source_kind="channel",
                source_id="UC" + "a" * 22,
            )

    app = Application(settings)
    app._runner = LocalChannelRunner(runner.command, runner.version)
    destination = tmp_path / "archive"
    result = app.archive(
        "https://www.youtube.com/@local-fixture",
        to=destination,
        extra_args=("--max-filesize=100",),
    )
    assert result["planned"] == 4
    assert result["policy_excluded"] == 3
    assert result["succeeded"] == 1
    assert result["failed"] == 0
    assert result["stopped"] is None
    assert Archive.open(destination).status()["acquisitions"] == {
        "policy_excluded": 3,
        "complete": 1,
    }
    assert len(list(destination.rglob("*.wav"))) == 1


@pytest.mark.parametrize(
    "returncode,options,malformed",
    [(1, ("--max-filesize", "1"), False), (0, (), False), (0, ("--max-filesize", "1"), True)],
)
def test_size_diagnostic_does_not_hide_failed_or_invalid_execution(
    tmp_path, returncode, options, malformed
):
    script = tmp_path / "engine.py"
    script.write_text(
        "import sys\n"
        "print('[download] File is larger than max-filesize (204 bytes > 1 bytes). Aborting.')\n"
        + ("print('__YTP_DONE__not-json')\n" if malformed else "")
        + f"sys.exit({returncode})\n",
        encoding="utf-8",
    )
    result = Runner((sys.executable, str(script))).download(
        "https://example.test/one", tmp_path, extra_args=options
    )
    assert result["status"] == "failed", result


def test_size_skip_with_missing_moved_media_remains_a_retryable_failure(settings, tmp_path):
    source = "https://example.test/first.wav"
    item = {"id": "first", "extractor_key": "Generic", "webpage_url": source}
    script = tmp_path / "engine.py"
    script.write_text(
        "import json\n"
        f"print('__YTP_INFO__' + json.dumps({item!r}))\n"
        "print('[download] File is larger than max-filesize (204 bytes > 1 bytes). Aborting.')\n"
        "print('__YTP_FILE__' + json.dumps({'id':'first','extractor_key':'Generic',"
        "'filepath':'missing.wav'}))\n"
        "print('__YTP_DONE__' + json.dumps({'id':'first','extractor_key':'Generic'}))\n",
        encoding="utf-8",
    )

    class InconsistentRunner(Runner):
        def discover(self, source, **kwargs):
            return Discovery(items=[item], source_kind="video", source_url=source)

    app = Application(settings)
    app._runner = InconsistentRunner((sys.executable, str(script)))
    destination = tmp_path / "archive"
    result = app.archive(source, to=destination, extra_args=("--max-filesize", "1"))
    assert result["failed"] == 1, result
    assert result["policy_excluded"] == 0
    archive = Archive.open(destination)
    assert archive.status()["acquisitions"] == {"failed": 1}
    assert len(archive.plan(result["variant"], retry=True, persist=False)) == 1


def test_every_completion_event_must_have_the_same_identity(tmp_path):
    media = tmp_path / "media.wav"
    media.write_bytes(b"fixture")
    script = tmp_path / "engine.py"
    script.write_text(
        "import json\n"
        "print('__YTP_INFO__' + json.dumps({'id':'first','extractor_key':'Generic'}))\n"
        "print('__YTP_FILE__' + json.dumps({'id':'second','extractor_key':'Generic',"
        f"'filepath':{str(media)!r}}}))\n"
        "print('__YTP_DONE__' + json.dumps({'id':'first','extractor_key':'Generic'}))\n",
        encoding="utf-8",
    )
    result = Runner((sys.executable, str(script))).download("https://example.test/one", tmp_path)
    assert result["status"] == "failed", result
    assert result["error_category"] == "identity_mismatch"


def test_policy_exclusion_of_another_identity_remains_a_failure(tmp_path):
    source = "https://www.youtube.com/watch?v=abcdefghijk"
    archive = Archive.create(tmp_path / "archive", source, "video")
    item = {"extractor_key": "Youtube", "id": "abcdefghijk", "webpage_url": source}
    archive.record_discovery([item], complete=True)
    planned = archive.plan()[0]
    archive.mark_started(planned)
    result = archive.record_result(
        planned,
        "original",
        {
            "status": "policy_excluded",
            "error_category": "max_filesize",
            "item": {"extractor_key": "Youtube", "id": "0123456789a"},
        },
    )
    assert result["status"] == "failed"
    assert result["error_category"] == "identity_mismatch"
    assert archive.status()["acquisitions"] == {"failed": 1}


def test_adoption_accepts_recorded_alias_after_canonicalization_and_rejects_unknown(
    settings, tmp_path
):
    destination = tmp_path / "archive"
    original = "https://www.youtube.com/@old/shorts"
    archive = Archive.create(destination, original, "section")
    channel_id = "UC" + "a" * 22

    class DiscoveryOnly:
        def discover(self, source, **kwargs):
            return Discovery(
                items=[], source_url=source, source_kind="section", source_id=channel_id
            )

    app = Application(settings)
    app._runner = DiscoveryOnly()
    app.sync(destination)
    assert app.adopt(destination, original)["adopted"] == 0
    assert (
        app.adopt(destination, f"https://www.youtube.com/channel/{channel_id}/shorts")["adopted"]
        == 0
    )
    before = archive.manifest_path.read_bytes()
    for source in (
        "https://www.youtube.com/@unrecorded/shorts",
        "https://www.youtube.com/channel/UC" + "b" * 22 + "/shorts",
        "https://www.youtube.com/@old/videos",
    ):
        with pytest.raises(YTPError, match="different source"):
            app.adopt(destination, source)
        assert archive.manifest_path.read_bytes() == before


@pytest.mark.parametrize("presentation", ["shorts", "live"])
def test_video_adoption_and_continuation_accept_presentation_urls(settings, tmp_path, presentation):
    source = f"https://www.youtube.com/{presentation}/abcdefghijk"
    canonical = "https://www.youtube.com/watch?v=abcdefghijk"
    destination = tmp_path / "legacy"
    destination.mkdir()
    item = {"id": "abcdefghijk", "extractor_key": "Youtube", "webpage_url": canonical}
    (destination / "first.info.json").write_text(json.dumps(item), encoding="utf-8")
    media = destination / "first.mkv"
    media.write_bytes(b"existing local media")

    class DiscoveryOnly:
        def discover(self, source, **kwargs):
            return Discovery(
                items=[item], source_kind="video", source_url=source, source_id=item["id"]
            )

    app = Application(settings)
    app._runner = DiscoveryOnly()
    assert app.adopt(destination, source)["adopted"] == 1
    assert Archive.open(destination).manifest["source_url"] == canonical
    assert app.adopt(destination, canonical)["adopted"] == 0
    assert app.archive(source, to=destination, plan=True)["known_work"] == []
    with pytest.raises(YTPError, match="different source"):
        app.adopt(destination, f"https://www.youtube.com/{presentation}/0123456789a")
    assert media.read_bytes() == b"existing local media"


@pytest.mark.parametrize("ledger_state", ["missing", "invalid_encoding", "directory"])
def test_invalid_explicit_adoption_ledger_does_not_create_archive(
    settings, tmp_path, monkeypatch, ledger_state
):
    destination = tmp_path / "legacy"
    destination.mkdir()
    sidecar = destination / "first.info.json"
    sidecar.write_text(json.dumps({"id": "first", "extractor_key": "Generic"}))
    ledger = tmp_path / "external-ledger"
    if ledger_state == "invalid_encoding":
        ledger.write_bytes(b"\xff\xff")
    elif ledger_state == "directory":
        ledger.mkdir()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(YTPError, match="Cannot read adoption ledger"):
        Application(settings).adopt(
            destination, "https://example.test/first", ledger=Path(ledger.name)
        )
    assert not (destination / ".ytp").exists()
    assert json.loads(sidecar.read_text()) == {"id": "first", "extractor_key": "Generic"}


def test_invalid_explicit_ledger_does_not_change_existing_archive_auth(
    settings, tmp_path, monkeypatch
):
    archive = Archive.create(
        tmp_path / "archive", "https://example.test/first", "video", auth_profile="saved"
    )
    before = archive.manifest_path.read_bytes()
    monkeypatch.setattr(Settings, "auth_args", lambda self, auth: ())
    with pytest.raises(YTPError, match="Cannot read adoption ledger"):
        Application(settings).adopt(
            archive.root,
            archive.manifest["source_url"],
            ledger=tmp_path / "missing-ledger",
            auth="replacement",
        )
    assert archive.manifest_path.read_bytes() == before
