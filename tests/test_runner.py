from __future__ import annotations

import functools
import http.server
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import wave
from pathlib import Path

import pytest

from ytp.runner import Runner, RunnerError, classify_error, validate_extra_args


def fake_runner(tmp_path: Path, program: str) -> Runner:
    script = tmp_path / "fake engine.py"
    script.write_text(textwrap.dedent(program), encoding="utf-8")
    return Runner((sys.executable, str(script)), "fixture")


def test_timeout_remains_active_after_child_closes_both_output_pipes(tmp_path):
    runner = fake_runner(
        tmp_path,
        """
        import os,time
        os.close(1)
        os.close(2)
        time.sleep(10)
        """,
    )
    harness = textwrap.dedent(f"""
        import json,time
        from ytp.runner import Runner
        started = time.monotonic()
        result = Runner({runner.command!r})._run([], on_stdout=lambda _: None, timeout=0.1)
        print(json.dumps({{'timed_out': result.timed_out, 'elapsed': time.monotonic() - started}}))
    """)
    # Bound the test itself as well as the downloader's requested timeout.
    completed = subprocess.run(
        [sys.executable, "-c", harness],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    result = json.loads(completed.stdout)
    assert result["timed_out"]
    # Include the Windows console-break grace and bounded job teardown, while
    # distinguishing the former unbounded wait for the child's natural exit.
    assert result["elapsed"] < 8


def test_postprocess_error_after_move_is_not_success(tmp_path):
    output = tmp_path / "media.bin"
    output.write_bytes(b"media exists")
    runner = fake_runner(
        tmp_path,
        f"""
        import json,sys
        print('__YTP_INFO__' + json.dumps({{'id':'one','extractor_key':'Generic'}}))
        print('__YTP_FILE__' + json.dumps({{'filepath':{str(output)!r}}}))
        print('__YTP_DONE__' + json.dumps({{'id':'one'}}))
        print('ERROR: postprocessing failed', file=sys.stderr)
        sys.exit(1)
    """,
    )
    result = runner.download("https://example.test/one.mp4", tmp_path)
    assert result["status"] == "failed"
    assert result["returncode"] == 1
    assert result["artifacts"][0]["path"] == str(output)


def test_sidecar_alone_cannot_satisfy_media_recipe(tmp_path):
    info = tmp_path / "one.info.json"
    info.write_text('{"id":"one"}')
    runner = fake_runner(
        tmp_path,
        f"""
        import json
        print('__YTP_INFO__' + json.dumps({{'id':'one','infojson_filename':{str(info)!r}}}))
        print('__YTP_DONE__' + json.dumps({{'id':'one'}}))
    """,
    )
    result = runner.download("https://example.test/one.mp4", tmp_path)
    assert result["status"] == "failed"
    assert {artifact["role"] for artifact in result["artifacts"]} == {"infojson"}
    metadata = runner.download("https://example.test/one.mp4", tmp_path, recipe="metadata")
    assert metadata["status"] == "metadata"


def test_nonexistent_event_path_and_empty_output_fail(tmp_path):
    runner = fake_runner(
        tmp_path,
        f"""
        import json
        print('__YTP_FILE__' + json.dumps({{'filepath':{str(tmp_path / "missing.mp4")!r}}}))
        print('__YTP_DONE__' + json.dumps({{'id':'one'}}))
    """,
    )
    assert runner.download("https://example.test/one.mp4", tmp_path)["status"] == "failed"
    runner = fake_runner(tmp_path, "pass")
    assert runner.download("https://example.test/one.mp4", tmp_path)["status"] == "failed"


def test_output_event_cannot_escape_destination(tmp_path):
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside")
    runner = fake_runner(
        tmp_path,
        f"""
        import json
        print('__YTP_FILE__' + json.dumps({{'filepath':{str(outside)!r}}}))
        print('__YTP_DONE__' + json.dumps({{'id':'one'}}))
    """,
    )
    result = runner.download("https://example.test/one.mp4", tmp_path / "dest")
    assert result["status"] == "failed"
    assert result["error_category"] == "protocol"


@pytest.mark.parametrize(
    "arguments",
    [
        ["-o", "outside"],
        ["-ooutside"],
        ["--output=outside"],
        ["--outp", "outside"],
        ["-Poutside"],
        ["--paths", "outside"],
        ["--print", "filepath"],
        ["--exec", "something"],
        ["--config-locations", "other.conf"],
        ["--download-archive=other.txt"],
        ["--", "https://other.test/video"],
    ],
)
def test_managed_extra_argument_ownership(arguments):
    with pytest.raises(RunnerError):
        validate_extra_args(arguments)


def test_safe_extra_arguments_are_exact_not_abbreviated():
    assert validate_extra_args(["-f", "best", "--sub-langs=en.*", "--write-description"])
    assert validate_extra_args(["--cookies", "file with spaces.txt"], auth=True)


@pytest.mark.parametrize(
    "template",
    [
        "../other.%(ext)s",
        "/tmp/other.%(ext)s",
        "C:\\other.%(ext)s",
        "..\\other.%(ext)s",
        "-",
        "thumbnail:outside.%(ext)s",
    ],
)
def test_destination_traversal_is_rejected_before_start(tmp_path, template):
    runner = Runner(("nonexistent-engine",))
    with pytest.raises(RunnerError):
        runner.download("https://example.test/one.mp4", tmp_path, output_template=template)


def test_classification_does_not_call_bot_challenge_permanent():
    assert classify_error("Sign in to confirm you’re not a bot") == "bot"
    assert classify_error("Sign in to confirm your age") == "age"
    assert classify_error("Join this channel to access members-only content") == "members"
    assert classify_error("HTTP Error 429: Too Many Requests") == "rate_limit"
    assert classify_error("A new and unknown error") == "unknown"


def test_partial_discovery_preserves_occurrences_and_error(tmp_path):
    runner = fake_runner(
        tmp_path,
        """
        import json,sys
        for index in [1,2]:
            print(json.dumps({'id':'abcdefghijk','ie_key':'Youtube','playlist_index':index}))
        print('ERROR: HTTP Error 429: Too Many Requests', file=sys.stderr)
        sys.exit(1)
    """,
    )
    result = runner.discover("https://youtube.com/playlist?list=PLexample")
    assert [item["playlist_index"] for item in result.items] == [1, 2]
    assert result.complete is False
    assert result.errors[0]["category"] == "rate_limit"


def test_channel_missing_optional_tab_and_transport_failure_are_distinct(tmp_path):
    runner = fake_runner(
        tmp_path,
        """
        import json,sys
        if sys.argv[-1].endswith('/shorts'):
            print('ERROR: This channel does not have a shorts tab', file=sys.stderr)
            sys.exit(1)
        print(json.dumps({'id':'abcdefghijk','ie_key':'Youtube','channel_id':'UCfixture'}))
    """,
    )
    result = runner.discover("https://youtube.com/@example")
    assert result.complete
    assert result.source_id == "UCfixture"
    assert {item["section"] for item in result.items} == {"videos", "streams"}
    assert result.errors[0]["category"] == "missing_section"


def test_channel_discovery_stops_after_access_block(tmp_path):
    calls = tmp_path / "calls.txt"
    runner = fake_runner(
        tmp_path,
        f"""
        import pathlib,sys
        with pathlib.Path({str(calls)!r}).open('a') as log:
            log.write(sys.argv[-1] + '\\n')
        print("ERROR: Sign in to confirm you're not a bot", file=sys.stderr)
        sys.exit(1)
        """,
    )
    result = runner.discover("https://youtube.com/@example")
    assert not result.complete
    assert result.errors[0]["category"] == "bot"
    assert len(calls.read_text().splitlines()) == 1
    assert len(result.scopes) == 1


def test_discovery_rejects_inconsistent_channel_identity(tmp_path):
    runner = fake_runner(
        tmp_path,
        """
        import json,sys
        channel = 'UCfirst' if sys.argv[-1].endswith('/videos') else 'UCsecond'
        print(json.dumps({'id':'abcdefghijk','ie_key':'Youtube','channel_id':channel}))
        """,
    )
    discovery = runner.discover("https://youtube.com/@example")
    assert discovery.complete is False
    assert discovery.source_id is None
    assert discovery.errors[-1]["category"] == "identity"
    assert len(discovery.scopes) == 2
    explicit = runner.discover("https://youtube.com/channel/UCexpected")
    assert explicit.complete is False
    assert explicit.source_id == "UCexpected"
    assert explicit.errors[-1]["category"] == "identity"
    assert len(explicit.scopes) == 1


def test_every_reported_media_artifact_must_exist(tmp_path):
    present = tmp_path / "present.mp4"
    present.write_bytes(b"media")
    missing = tmp_path / "missing.mp4"
    runner = fake_runner(
        tmp_path,
        f"""
        import json
        for filename in [{str(present)!r}, {str(missing)!r}]:
            print('__YTP_FILE__' + json.dumps({{'filepath':filename}}))
        print('__YTP_DONE__' + json.dumps({{'id':'one'}}))
        """,
    )
    result = runner.download("https://example.test/one.mp4", tmp_path)
    assert result["status"] == "failed"
    assert len(result["artifacts"]) == 1


def test_diagnostics_redact_query_and_remove_terminal_controls(tmp_path):
    runner = fake_runner(
        tmp_path,
        """
        import sys
        print('ERROR: https://example.test/clip?token=secret\\x1b[31m', file=sys.stderr)
        sys.exit(1)
    """,
    )
    messages = []
    result = runner.download("https://example.test/clip.mp4", tmp_path, progress=messages.append)
    assert "secret" not in str(result)
    assert "\\x1b" not in str(messages)


@pytest.mark.skipif(os.name == "nt", reason="POSIX group check; Windows needs native qualification")
def test_leader_exit_kills_descendant_before_execution_timeout(tmp_path):
    pid_file = tmp_path / "child.pid"
    child_program = (
        "import signal,time,os,pathlib; "
        "signal.signal(signal.SIGINT,signal.SIG_IGN); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(60)"
    )
    runner = fake_runner(
        tmp_path,
        f"""
        import subprocess,sys,time
        subprocess.Popen([sys.executable,'-c',{child_program!r}])
        time.sleep(0.2)
    """,
    )
    started = time.monotonic()
    result = runner.download("https://example.test/clip.mp4", tmp_path, timeout=10)
    assert time.monotonic() - started < 8
    assert result["status"] == "failed"
    # Ownership cleanup now happens on leader exit, before the execution limit.
    assert result["error_category"] != "network"
    child_pid = int(pid_file.read_text())
    # A reparented process may briefly be a zombie; it cannot keep writing media.
    stat = Path(f"/proc/{child_pid}/stat")
    if stat.exists():
        assert stat.read_text().split()[2] == "Z"
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)


@pytest.fixture
def media_server(tmp_path):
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
        yield f"http://127.0.0.1:{server.server_port}/fixture.wav", source / "fixture.wav"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.integration
def test_real_yt_dlp_download_resume_metadata_and_ledger(tmp_path, media_server):
    pytest.importorskip("yt_dlp")
    url, fixture = media_server
    runner = Runner((sys.executable, "-m", "yt_dlp", "--no-plugin-dirs"), "integration")
    dest = tmp_path / "archive with spaces"
    ledger = tmp_path / "downloaded.txt"
    result = runner.download(url, dest, output_template="fixed.%(ext)s", archive_file=ledger)
    assert result["status"] == "complete", result
    media = next(artifact for artifact in result["artifacts"] if artifact["role"] == "media")
    assert Path(media["path"]).read_bytes() == fixture.read_bytes()
    assert ledger.read_text().strip() == "generic fixture"
    repeated = runner.download(url, dest, output_template="fixed.%(ext)s")
    assert repeated["status"] == "complete", repeated
    skipped = runner.download(url, dest, output_template="fixed.%(ext)s", archive_file=ledger)
    assert skipped["status"] == "skipped", skipped
    metadata_ledger = tmp_path / "metadata-ledger.txt"
    metadata = runner.download(
        url, tmp_path / "metadata", recipe="metadata", archive_file=metadata_ledger
    )
    assert metadata["status"] == "metadata", metadata
    assert all(artifact["role"] != "media" for artifact in metadata["artifacts"])
    assert not metadata_ledger.exists()
    repeated_metadata = runner.download(url, tmp_path / "metadata", recipe="metadata")
    assert repeated_metadata["status"] == "metadata", repeated_metadata


@pytest.mark.integration
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is needed for conversion")
def test_real_yt_dlp_mp3_and_mkv_record_final_postprocessed_paths(tmp_path, media_server):
    pytest.importorskip("yt_dlp")
    url, _ = media_server
    runner = Runner((sys.executable, "-m", "yt_dlp", "--no-plugin-dirs"), "integration")
    for recipe, extension in [("mp3", ".mp3"), ("mkv", ".mkv")]:
        result = runner.download(
            url, tmp_path / recipe, recipe=recipe, output_template="converted.%(ext)s"
        )
        assert result["status"] == "complete", result
        media = next(artifact for artifact in result["artifacts"] if artifact["role"] == "media")
        assert Path(media["path"]).suffix == extension
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "json",
                media["path"],
            ],
            capture_output=True,
            check=True,
        )
        assert json.loads(probe.stdout)["streams"]
