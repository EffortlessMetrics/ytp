"""Adversarial integration regressions found while reviewing the first candidate."""

from __future__ import annotations

import functools
import http.server
import json
import shutil
import sys
import threading
import wave
from pathlib import Path

import pytest

from ytp.archive import Archive
from ytp.common import FileLock, LockError, YTPError, atomic_json
from ytp.config import Settings
from ytp.engine import EngineManager
from ytp.runner import Runner
from ytp.service import Application


def sample_archive(tmp_path):
    archive = Archive.create(tmp_path / "archive", "https://example.test/alpha.wav", "video")
    item = {
        "extractor_key": "Generic",
        "id": "alpha",
        "title": "alpha",
        "webpage_url": "https://example.test/alpha.wav",
    }
    archive.record_discovery([item], complete=True)
    path = archive.root / "alpha.wav"
    write_wave(path)
    sidecar = archive.root / "alpha.info.json"
    sidecar.write_text(json.dumps(item))
    archive.record_result(
        item,
        "original",
        {
            "status": "complete",
            "artifacts": [
                {"path": str(path), "role": "media"},
                {"path": str(sidecar), "role": "infojson"},
            ],
        },
    )
    return archive, path


def write_wave(path, sample=b"\0\0"):
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(sample * 800)


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="Requires actual ffprobe")
def test_probe_success_cannot_clear_known_hash_failure(tmp_path):
    archive, path = sample_archive(tmp_path)
    archive.audit(hash_files=True, repair=True)
    write_wave(path, b"\x01\x00")  # Valid WAV, different bytes from the recorded baseline.
    assert archive.audit(hash_files=True, repair=True)["issues"]
    archive.audit(probe=True, repair=True)
    assert len(archive.plan(repair=True, persist=False)) == 1
    assert archive.status()["missing"] == 1


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="Requires actual ffprobe")
def test_matching_hash_cannot_clear_known_probe_failure(tmp_path):
    archive, path = sample_archive(tmp_path)
    path.write_bytes(b"not a media file, but these are the baselined bytes")
    archive.audit(hash_files=True, repair=True)
    assert archive.audit(probe=True, repair=True)["issues"]
    archive.audit(hash_files=True, repair=True)
    assert len(archive.plan(repair=True, persist=False)) == 1
    assert archive.status()["missing"] == 1


def test_adoption_cannot_erase_stronger_failed_verification(tmp_path):
    archive, path = sample_archive(tmp_path)
    archive.audit(hash_files=True, repair=True)
    original = next(a for a in archive.audit()["artifacts"] if a["role"] == "media")["sha256"]
    write_wave(path, b"\x01\x00")
    archive.audit(hash_files=True, repair=True)
    archive.adopt()
    artifacts = archive.audit()["artifacts"]
    retained = next(a for a in artifacts if a["role"] == "media")
    assert retained["sha256"] == original
    assert len(archive.plan(repair=True, persist=False)) == 1


def test_shared_destination_rejects_second_download_before_engine_start(tmp_path):
    dest = tmp_path / "downloads"
    dest.mkdir()
    with FileLock(dest / ".ytp-download.lock"):
        runner = Runner(("nonexistent-engine-that-must-not-start",))
        with pytest.raises(LockError):
            runner.download("https://example.test/alpha.wav", dest)


def test_default_output_template_distinguishes_extractors(tmp_path):
    captured = tmp_path / "arguments.json"
    fake = tmp_path / "capture.py"
    fake.write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(captured)!r}).write_text(json.dumps(sys.argv[1:]))\n"
    )
    runner = Runner((sys.executable, str(fake)))
    runner.download("https://example.test/alpha.wav", tmp_path / "downloads")
    arguments = json.loads(captured.read_text())
    template = arguments[arguments.index("--output") + 1]
    assert "%(extractor_key)s" in template
    assert "%(id)s" in template


def test_default_output_template_separates_requested_variants(tmp_path):
    captured = tmp_path / "arguments.json"
    fake = tmp_path / "capture.py"
    fake.write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(captured)!r}).write_text(json.dumps(sys.argv[1:]))\n"
    )
    runner = Runner((sys.executable, str(fake)))
    templates = []
    for options in ({}, {"recipe": "mp3"}, {"extra_args": ("-f", "best")}):
        runner.download("https://example.test/alpha.wav", tmp_path / "downloads", **options)
        arguments = json.loads(captured.read_text())
        templates.append(arguments[arguments.index("--output") + 1])
    assert len(set(templates)) == 3
    assert "original-" not in templates[0]
    assert "mp3-" in templates[1]
    assert "original-" in templates[2]


def test_stale_archive_object_cannot_drop_new_manifest_fields(tmp_path):
    archive, _ = sample_archive(tmp_path)
    stale = Archive.open(archive.root)
    with archive.lock():
        archive.manifest["variants"] = {"original@new": {"args": ["--format", "best"]}}
        atomic_json(archive.manifest_path, archive.manifest)
    stale.record_discovery([], complete=True, source_id="source-id")
    assert "original@new" in Archive.open(archive.root).manifest["variants"]


@pytest.mark.parametrize(
    "source,options",
    [
        ("file:///tmp/video.mp4", {}),
        ("https://youtube.com/@example", {"kind": "video"}),
        ("https://example.test/clip.mp4", {"auth": "missing-profile"}),
    ],
)
def test_invalid_source_or_auth_fails_before_engine_install(tmp_path, monkeypatch, source, options):
    def unexpected_bootstrap(*_, **__):
        pytest.fail("invalid input must fail before engine installation")

    monkeypatch.setattr(EngineManager, "resolve", unexpected_bootstrap)
    settings = Settings(config_file=tmp_path / "config.toml", data_dir=tmp_path / "data")
    with pytest.raises(YTPError):
        Application(settings).inspect(source, **options)


@pytest.fixture
def same_name_media_sources(tmp_path):
    folder = tmp_path / "served"
    for name, sample in (("a", b"\x01\0"), ("b", b"\x02\0")):
        (folder / name).mkdir(parents=True)
        write_wave(folder / name / "fixture.wav", sample)

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(folder))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield (
            f"http://127.0.0.1:{server.server_port}/a/fixture.wav",
            f"http://127.0.0.1:{server.server_port}/b/fixture.wav",
            folder,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.integration
def test_generic_extractor_same_basename_does_not_collapse_distinct_items(
    tmp_path, same_name_media_sources
):
    pytest.importorskip("yt_dlp")
    first, second, _ = same_name_media_sources
    runner = Runner((sys.executable, "-m", "yt_dlp", "--no-plugin-dirs"))
    one = runner.discover(first).items[0]
    two = runner.discover(second).items[0]
    assert one["id"] == two["id"] == "fixture"
    archive = Archive.create(tmp_path / "archive", "https://example.test/collection", "playlist")
    archive.record_discovery([one, two], complete=True)
    assert len(archive.plan(persist=False)) == 2


@pytest.mark.integration
def test_generic_get_same_basename_keeps_distinct_source_bytes(tmp_path, same_name_media_sources):
    pytest.importorskip("yt_dlp")
    first, second, folder = same_name_media_sources
    runner = Runner((sys.executable, "-m", "yt_dlp", "--no-plugin-dirs"))
    dest = tmp_path / "get"
    one = runner.download(first, dest)
    two = runner.download(second, dest)
    assert one["status"] == two["status"] == "complete"
    first_media = next(artifact for artifact in one["artifacts"] if artifact["role"] == "media")
    second_media = next(artifact for artifact in two["artifacts"] if artifact["role"] == "media")
    assert Path(first_media["path"]).read_bytes() == (folder / "a/fixture.wav").read_bytes()
    assert Path(second_media["path"]).read_bytes() == (folder / "b/fixture.wav").read_bytes()
    assert first_media["path"] != second_media["path"]


@pytest.mark.integration
def test_literal_title_cannot_expand_environment_into_output_traversal(
    tmp_path, same_name_media_sources, monkeypatch
):
    pytest.importorskip("yt_dlp")
    first, _, _ = same_name_media_sources
    monkeypatch.setenv("YTP_TEST_ESCAPE", "../../escaped")
    runner = Runner((sys.executable, "-m", "yt_dlp", "--no-plugin-dirs"))
    dest = tmp_path / "get"
    result = runner.download(first, dest, output_template="undated/$YTP_TEST_ESCAPE.%(ext)s")
    assert result["status"] == "complete", result
    media = next(artifact for artifact in result["artifacts"] if artifact["role"] == "media")
    assert Path(media["path"]) == dest / "undated/$YTP_TEST_ESCAPE.wav"
    assert not list(tmp_path.glob("escaped*"))


@pytest.mark.integration
def test_destination_dollar_is_a_literal_directory_name(
    tmp_path, same_name_media_sources, monkeypatch
):
    pytest.importorskip("yt_dlp")
    first, _, _ = same_name_media_sources
    monkeypatch.setenv("YTP_TEST_DIRECTORY", "wrong-location")
    runner = Runner((sys.executable, "-m", "yt_dlp", "--no-plugin-dirs"))
    dest = tmp_path / "$YTP_TEST_DIRECTORY"
    result = runner.download(first, dest, output_template="fixture.%(ext)s")
    assert result["status"] == "complete", result
    media = next(artifact for artifact in result["artifacts"] if artifact["role"] == "media")
    assert Path(media["path"]) == dest / "fixture.wav"
    assert not (tmp_path / "wrong-location").exists()


def test_authentication_file_paths_are_anchored_before_child_cwd_change(tmp_path, monkeypatch):
    captured = tmp_path / "arguments.json"
    fake = tmp_path / "capture.py"
    fake.write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(captured)!r}).write_text(json.dumps(sys.argv[1:]))\n"
    )
    monkeypatch.chdir(tmp_path)
    runner = Runner((sys.executable, str(fake)))
    runner.download(
        "https://example.test/alpha.wav",
        tmp_path / "downloads",
        auth_args=(
            "--cookies",
            "cookies.txt",
            "--netrc-location=netrc.txt",
            "--cookies-from-browser=firefox:./profile::Work",
        ),
    )
    arguments = json.loads(captured.read_text())
    assert arguments[arguments.index("--cookies") + 1] == str(tmp_path / "cookies.txt")
    assert f"--netrc-location={tmp_path / 'netrc.txt'}" in arguments
    assert f"--cookies-from-browser=firefox:{tmp_path / 'profile'}::Work" in arguments
