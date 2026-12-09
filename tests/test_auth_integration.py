"""Real yt-dlp authentication against disposable profiles and localhost media."""

from __future__ import annotations

import http.server
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import pytest

from ytp.cli import main
from ytp.config import Settings, load_settings, save_auth
from ytp.engine import Engine, EngineManager
from ytp.runner import Runner
from ytp.service import Application

COOKIE_VALUE = "synthetic-fixture-value"
RESPONSE_COOKIE = "synthetic-response-cookie"


def assert_no_cookie_values(directory):
    for path in directory.rglob("*"):
        if path.is_file():
            assert COOKIE_VALUE.encode() not in path.read_bytes(), path
            assert RESPONSE_COOKIE.encode() not in path.read_bytes(), path


@pytest.fixture
def cookie_media(monkeypatch):
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0\0" * 800)
    media = output.getvalue()
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            authorized = f"ytp_fixture={COOKIE_VALUE}" in self.headers.get("Cookie", "")
            requests.append(authorized)
            if not authorized:
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(media)))
            self.send_header("Set-Cookie", f"ytp_response={RESPONSE_COOKIE}; Path=/; Max-Age=3600")
            self.end_headers()
            self.wfile.write(media)

        def log_message(self, *_):
            pass

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/fixture.wav", media, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def firefox_profile(tmp_path):
    profile = tmp_path / "profiles/fixture"
    profile.mkdir(parents=True)
    with sqlite3.connect(profile / "cookies.sqlite") as database:
        database.execute("PRAGMA user_version = 17")
        database.execute(
            "CREATE TABLE moz_cookies "
            "(host TEXT, name TEXT, value TEXT, path TEXT, expiry INTEGER, "
            "isSecure INTEGER, originAttributes TEXT)"
        )
        database.executemany(
            "INSERT INTO moz_cookies VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("127.0.0.1", "ytp_fixture", value, "/", (int(time.time()) + 3600) * 1000, 0, attrs)
                for value, attrs in (
                    (COOKIE_VALUE, "^userContextId=1"),
                    ("synthetic-wrong-container", "^userContextId=2"),
                )
            ],
        )
    (profile / "containers.json").write_text(
        json.dumps(
            {
                "identities": [
                    {"name": "Fixture", "userContextId": 1},
                    {"name": "Decoy", "userContextId": 2},
                ]
            }
        )
    )
    return profile


@pytest.fixture
def auth_engine(monkeypatch):
    pytest.importorskip("yt_dlp")
    engine = Engine(
        (sys.executable, "-m", "yt_dlp", "--no-plugin-dirs"), "integration", "local", "system"
    )
    monkeypatch.setattr(EngineManager, "resolve", lambda self, offline=False: engine)
    monkeypatch.setattr(EngineManager, "maybe_update_background", lambda self: False)
    return engine


@pytest.mark.integration
def test_auth_set_preserves_profile_and_container_after_cwd_change(
    tmp_path, monkeypatch, capsys, cookie_media, firefox_profile, auth_engine
):
    url, media, requests = cookie_media
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text("")
    state = tmp_path / "state"
    options = ["--config", str(config), "--data-dir", str(state)]
    original = {p.name: p.read_bytes() for p in firefox_profile.iterdir()}
    assert (
        main([*options, "auth", "set", "fixture", "--browser", "firefox:profiles/fixture::Fixture"])
        == 0
    )
    unrelated = tmp_path / "other"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    destination = tmp_path / "downloads"
    assert (
        main([*options, "get", url, "--auth", "fixture", "--to", str(destination), "--json"]) == 0
    )
    assert len(requests) >= 2 and all(requests)
    assert next(destination.glob("*.wav")).read_bytes() == media
    assert {p.name: p.read_bytes() for p in firefox_profile.iterdir()} == original
    captured = capsys.readouterr()
    assert COOKIE_VALUE not in captured.out + captured.err
    assert RESPONSE_COOKIE not in captured.out + captured.err
    assert_no_cookie_values(state)
    assert_no_cookie_values(destination)


@pytest.mark.integration
def test_toml_browser_profile_is_relative_to_config(
    tmp_path, monkeypatch, cookie_media, firefox_profile, auth_engine
):
    url, media, requests = cookie_media
    config = tmp_path / "config.toml"
    config.write_text('[auth.fixture]\nbrowser = "firefox:./profiles/fixture::Fixture"\n')
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    settings = load_settings(config, data_dir=tmp_path / "state")
    result = Application(settings).get(url, to=tmp_path / "download", auth="fixture")
    assert result["succeeded"] == 1, result
    assert len(requests) >= 2 and all(requests)
    assert next((tmp_path / "download").glob("*.wav")).read_bytes() == media
    assert_no_cookie_values(tmp_path / "download")


@pytest.mark.integration
def test_direct_runner_keeps_relative_profile_across_discovery_and_download(
    tmp_path, monkeypatch, cookie_media, firefox_profile, auth_engine
):
    url, media, requests = cookie_media
    monkeypatch.chdir(tmp_path)
    runner = Runner(auth_engine.command)
    auth_args = ("--cookies-from-browser", "firefox:profiles/fixture::Fixture")
    found = runner.discover(url, auth_args=auth_args)
    assert found.complete and len(found.items) == 1, found
    result = runner.download(url, tmp_path / "downloads", auth_args=auth_args)
    assert result["status"] == "complete", result
    assert len(requests) >= 2 and all(requests)
    assert next((tmp_path / "downloads").glob("*.wav")).read_bytes() == media
    assert_no_cookie_values(tmp_path / "downloads")


@pytest.mark.integration
@pytest.mark.parametrize("failure", ["missing-profile", "wrong-container"])
def test_browser_auth_failure_does_not_fall_back_to_other_cookies(
    tmp_path, cookie_media, firefox_profile, auth_engine, failure
):
    url, _, requests = cookie_media
    profile = tmp_path / "missing-profile" if failure == "missing-profile" else firefox_profile
    container = "Fixture" if failure == "missing-profile" else "Decoy"
    settings = Settings(tmp_path / "config", tmp_path / "state")
    save_auth(settings, "fixture", {"browser": f"firefox:{profile}::{container}"})
    result = Application(settings).get(url, to=tmp_path / "download", auth="fixture")
    assert not result["discovery_complete"], result
    assert result["succeeded"] == 0
    assert not list((tmp_path / "download").glob("*.wav"))
    assert not any(requests)
    assert bool(requests) == (failure == "wrong-container")


@pytest.mark.integration
def test_exported_cookie_reference_uses_upstream_read_write_contract(
    tmp_path, cookie_media, auth_engine
):
    url, media, requests = cookie_media
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(
        "# Netscape HTTP Cookie File\n"
        f"127.0.0.1\tFALSE\t/\tFALSE\t{int(time.time()) + 3600}\tytp_fixture\t{COOKIE_VALUE}\n"
    )
    original = cookies.read_bytes()
    settings = Settings(tmp_path / "config", tmp_path / "state")
    save_auth(settings, "fixture", {"cookies_file": str(cookies)})
    result = Application(settings).get(url, to=tmp_path / "download", auth="fixture")
    assert result["succeeded"] == 1, result
    assert len(requests) >= 2 and all(requests)
    assert next((tmp_path / "download").glob("*.wav")).read_bytes() == media
    assert cookies.read_bytes() != original
    assert RESPONSE_COOKIE in cookies.read_text()
    assert COOKIE_VALUE not in (settings.data_dir / "auth.json").read_text()
    assert_no_cookie_values(tmp_path / "download")


@pytest.mark.integration
@pytest.mark.parametrize("recipe", ["metadata", "mkv"])
def test_cookie_metadata_is_sanitized_before_sidecars_or_embedding(
    tmp_path, cookie_media, firefox_profile, auth_engine, recipe
):
    if recipe == "mkv" and not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("FFmpeg and ffprobe are needed for the MKV attachment check")
    url, _, requests = cookie_media
    destination = tmp_path / "download"
    runner = Runner(auth_engine.command)
    progress = []
    result = runner.download(
        url,
        destination,
        recipe=recipe,
        output_template="fixture.%(ext)s",
        auth_args=("--cookies-from-browser", f"firefox:{firefox_profile}::Fixture"),
        extra_args=("--embed-metadata",),
        progress=progress.append,
    )
    assert result["status"] == ("metadata" if recipe == "metadata" else "complete"), result
    assert requests and all(requests)
    sidecar = json.loads((destination / "fixture.info.json").read_text())
    assert sidecar["id"] == "fixture"
    assert sidecar["title"] == "fixture"
    assert sidecar["formats"]  # Rich extraction data survives credential removal.
    assert_no_cookie_values(destination)
    output = json.dumps(result) + "\n".join(progress)
    assert COOKIE_VALUE not in output and RESPONSE_COOKIE not in output
    if recipe == "mkv":
        media = next(Path(a["path"]) for a in result["artifacts"] if a["role"] == "media")
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(media)],
            capture_output=True,
            check=True,
            timeout=15,
        )
        assert all(
            stream["codec_type"] != "attachment" for stream in json.loads(probe.stdout)["streams"]
        )


@pytest.mark.integration
def test_interrupted_cookie_download_does_not_leave_unsanitized_metadata(
    tmp_path, cookie_media, firefox_profile, auth_engine
):
    url, _, _ = cookie_media
    destination = tmp_path / "interrupted"

    def interrupt(line):
        if "[download] Destination:" in line:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        Runner(auth_engine.command).download(
            url,
            destination,
            auth_args=("--cookies-from-browser", f"firefox:{firefox_profile}::Fixture"),
            progress=interrupt,
        )
    assert not list(destination.rglob("*.info.json"))
    assert_no_cookie_values(destination)
