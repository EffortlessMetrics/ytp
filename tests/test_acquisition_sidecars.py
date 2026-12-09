"""Existing information sidecars must remain evidence for the requested item."""

from __future__ import annotations

import functools
import http.server
import json
import os
import subprocess
import sys
import threading
import wave
from pathlib import Path

import pytest

from ytp.runner import Runner


@pytest.fixture
def local_audio(tmp_path):
    source = tmp_path / "served"
    source.mkdir()
    with wave.open(str(source / "fixture.wav"), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0\0" * 800)

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(source))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/fixture.wav"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.integration
@pytest.mark.parametrize("replacement", [b"not JSON\n", b"[]\n", b"{}\n"])
def test_metadata_recipe_does_not_complete_from_an_invalid_existing_sidecar(
    tmp_path, local_audio, replacement
):
    pytest.importorskip("yt_dlp")
    runner = Runner((sys.executable, "-I", "-m", "yt_dlp", "--no-plugin-dirs"))
    destination = tmp_path / "downloads"
    first = runner.download(local_audio, destination, recipe="metadata", timeout=15)
    assert first["status"] == "metadata", first
    sidecar = Path(next(item["path"] for item in first["artifacts"] if item["role"] == "infojson"))
    sidecar.write_bytes(replacement)

    repeated = runner.download(local_audio, destination, recipe="metadata", timeout=15)
    assert repeated["status"] == "failed", repeated
    assert repeated["error_category"] == "protocol"
    assert not repeated["artifacts"]
    assert sidecar.read_bytes() == replacement


@pytest.mark.integration
@pytest.mark.parametrize("field", ["id", "extractor_key", "webpage_url"])
def test_metadata_recipe_does_not_relabel_a_different_existing_identity(
    tmp_path, local_audio, field
):
    pytest.importorskip("yt_dlp")
    runner = Runner((sys.executable, "-I", "-m", "yt_dlp", "--no-plugin-dirs"))
    destination = tmp_path / "downloads"
    first = runner.download(local_audio, destination, recipe="metadata", timeout=15)
    assert first["status"] == "metadata", first
    sidecar = Path(next(item["path"] for item in first["artifacts"] if item["role"] == "infojson"))
    metadata = json.loads(sidecar.read_text())
    metadata[field] = {
        "id": "different-item",
        "extractor_key": "DifferentExtractor",
        "webpage_url": local_audio + "?different-resource=1",
    }[field]
    replacement = (json.dumps(metadata) + "\n").encode()
    sidecar.write_bytes(replacement)

    repeated = runner.download(local_audio, destination, recipe="metadata", timeout=15)
    assert repeated["status"] == "failed", repeated
    assert repeated["error_category"] == "identity_mismatch"
    assert not repeated["artifacts"]
    assert sidecar.read_bytes() == replacement


@pytest.mark.integration
def test_matching_legacy_id_only_sidecar_remains_unchanged(tmp_path, local_audio):
    pytest.importorskip("yt_dlp")
    runner = Runner((sys.executable, "-I", "-m", "yt_dlp", "--no-plugin-dirs"))
    destination = tmp_path / "downloads"
    first = runner.download(local_audio, destination, recipe="metadata", timeout=15)
    sidecar = Path(next(item["path"] for item in first["artifacts"] if item["role"] == "infojson"))
    original = b'{"id":"fixture", "cookies":"synthetic-legacy-value"}\n'
    sidecar.write_bytes(original)

    repeated = runner.download(local_audio, destination, recipe="metadata", timeout=15)
    assert repeated["status"] == "metadata", repeated
    assert sidecar.read_bytes() == original
    assert "synthetic-legacy-value" not in json.dumps(repeated)


@pytest.mark.integration
@pytest.mark.parametrize("invalid", ["oversized", "deeply_malformed"])
def test_existing_sidecar_validation_is_bounded_and_does_not_log_its_contents(
    tmp_path, local_audio, monkeypatch, invalid
):
    pytest.importorskip("yt_dlp")
    runner = Runner((sys.executable, "-I", "-m", "yt_dlp", "--no-plugin-dirs"))
    destination = tmp_path / "downloads"
    first = runner.download(local_audio, destination, recipe="metadata", timeout=15)
    sidecar = Path(next(item["path"] for item in first["artifacts"] if item["role"] == "infojson"))
    secret = "synthetic-existing-private-value"
    if invalid == "oversized":
        monkeypatch.setattr("ytp.metadata._MAX_EXISTING_SIDECAR_BYTES", 1024)
        replacement = json.dumps({"id": "fixture", "cookies": secret, "details": "x" * 2048})
    else:
        replacement = (
            '{"id":"fixture","cookies":"'
            + secret
            + '","details":'
            + "[" * 1500
            + "0"
            + "]" * 1499
            + "}"
        )
    original = replacement.encode()
    sidecar.write_bytes(original)
    messages = []

    repeated = runner.download(
        local_audio, destination, recipe="metadata", timeout=15, progress=messages.append
    )
    assert repeated["status"] == "failed", repeated
    assert repeated["error_category"] == "protocol"
    assert not repeated["artifacts"]
    assert sidecar.read_bytes() == original
    assert secret not in json.dumps(repeated) + "\n".join(messages)


@pytest.mark.integration
def test_existing_media_is_preserved_when_its_sidecar_reports_another_item(tmp_path, local_audio):
    pytest.importorskip("yt_dlp")
    runner = Runner((sys.executable, "-I", "-m", "yt_dlp", "--no-plugin-dirs"))
    destination = tmp_path / "downloads"
    first = runner.download(local_audio, destination, timeout=15)
    assert first["status"] == "complete", first
    media = Path(next(item["path"] for item in first["artifacts"] if item["role"] == "media"))
    original_media = media.read_bytes()
    sidecar = Path(next(item["path"] for item in first["artifacts"] if item["role"] == "infojson"))
    metadata = json.loads(sidecar.read_text())
    metadata["id"] = "another-item"
    replacement = (json.dumps(metadata) + "\n").encode()
    sidecar.write_bytes(replacement)

    repeated = runner.download(local_audio, destination, timeout=15)
    assert repeated["status"] == "failed", repeated
    assert repeated["error_category"] == "identity_mismatch"
    assert {item["role"] for item in repeated["artifacts"]} == {"media"}
    assert media.read_bytes() == original_media
    assert sidecar.read_bytes() == replacement


def _fake_metadata_engine(tmp_path):
    script = tmp_path / "metadata-engine.py"
    script.write_text(
        "import json\n"
        "print('__YTP_INFO__' + json.dumps({'id':'fixture','extractor_key':'Generic',"
        "'filename':'fixture.wav','ext':'wav'}))\n"
        "print('__YTP_DONE__' + json.dumps({'id':'fixture'}))\n"
    )
    return script


def test_existing_sidecar_directory_is_not_reported_as_metadata(tmp_path):
    destination = tmp_path / "downloads"
    destination.mkdir()
    sidecar = destination / "fixture.info.json"
    sidecar.mkdir()
    runner = Runner((sys.executable, str(_fake_metadata_engine(tmp_path))))

    result = runner.download("https://example.test/fixture.wav", destination, recipe="metadata")
    assert result["status"] == "failed"
    assert result["error_category"] == "protocol"
    assert "not a regular file" in result["error_message"]
    assert not result["artifacts"]
    assert sidecar.is_dir()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Requires POSIX FIFO support")
@pytest.mark.parametrize("replace_after_check", [False, True])
def test_existing_or_replacement_fifo_cannot_block_after_engine_completion(
    tmp_path, replace_after_check
):
    destination = tmp_path / "downloads"
    destination.mkdir()
    sidecar = destination / "fixture.info.json"
    if replace_after_check:
        sidecar.write_text('{"id":"fixture"}')
    else:
        os.mkfifo(sidecar)
    script = _fake_metadata_engine(tmp_path)
    harness = f"""
import json, os, sys
from pathlib import Path
from ytp import metadata
from ytp.runner import Runner
sidecar = Path({str(sidecar)!r})
original_open = metadata.os.open
def replace_and_open(path, flags, *args, **kwargs):
    if Path(path) == sidecar:
        sidecar.unlink()
        os.mkfifo(sidecar)
    return original_open(path, flags, *args, **kwargs)
if {replace_after_check!r}:
    metadata.os.open = replace_and_open
result = Runner((sys.executable, {str(script)!r})).download(
    'https://example.test/fixture.wav', Path({str(destination)!r}), recipe='metadata', timeout=2)
print(json.dumps(result))
"""
    completed = subprocess.run(
        [sys.executable, "-I", "-c", harness],
        capture_output=True,
        text=True,
        timeout=8,
        check=True,
    )
    result = json.loads(completed.stdout)
    assert result["status"] == "failed"
    assert result["error_category"] == "protocol"
    assert "not a regular file" in result["error_message"]
    assert not result["artifacts"]
    assert sidecar.is_fifo()
