"""Optional update maintenance must not stall or abort the foreground command."""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading
import time
import urllib.request

import pytest
from test_engine import CandidateInstaller

from ytp import engine as engine_module
from ytp.common import FileLock, read_json
from ytp.engine import EngineManager


@pytest.fixture
def metadata_server():
    stopped = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            releases = {"2026.12.9": [{"yanked": False}]}
            slow = self.path == "/slow"
            if not slow:
                releases.update(
                    {
                        "2026.12.10.dev1": [{"yanked": False}],
                        "2026.12.11": [{"yanked": True}],
                    }
                )
            payload = json.dumps({"releases": releases}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                for byte in payload:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    if slow and stopped.wait(0.05):
                        break
            except BrokenPipeError, ConnectionResetError:
                pass

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        stopped.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def local_metadata_check(monkeypatch, url):
    """Keep production supervision while redirecting only the test HTTP request."""
    original_run = engine_module._run
    original_urlopen = urllib.request.urlopen

    def run_check(command, **kwargs):
        assert command[:4] == (sys.executable, "-I", "-m", "ytp._update")
        program = f"""
import sys, urllib.request
from ytp import _update
original = urllib.request.urlopen
def local_request(request, **options):
    return original({url!r}, **options)
urllib.request.urlopen = local_request
sys.argv = {list(command[3:])!r}
raise SystemExit(_update.main())
"""
        return original_run((sys.executable, "-I", "-c", program), **kwargs)

    # This also keeps the pre-fix in-process implementation on loopback when
    # demonstrating that a slow response used to evade its socket timeout.
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda request, **kwargs: original_urlopen(url, **kwargs)
    )
    monkeypatch.setattr(engine_module, "_run", run_check)


@pytest.mark.parametrize(
    ("channel", "version"), [("stable", "2026.12.9"), ("nightly", "2026.12.10.dev1")]
)
def test_owned_metadata_check_preserves_channel_and_yanked_release_selection(
    tmp_path, monkeypatch, metadata_server, channel, version
):
    local_metadata_check(monkeypatch, metadata_server)
    manager = EngineManager(tmp_path / "engine", channel=channel)
    assert manager._latest_version() == version
    assert not manager.home.exists()


def test_slow_metadata_response_is_bounded_and_preserves_current_engine(
    tmp_path, monkeypatch, metadata_server
):
    manager = CandidateInstaller(tmp_path / "engine", update_interval=0)
    selected = manager.update(version="2026.11.1")
    before = read_json(manager.state_path)
    local_metadata_check(monkeypatch, f"{metadata_server}/slow")
    monkeypatch.setattr(engine_module, "_CHECK_TIMEOUT", 0.3, raising=False)

    started = time.monotonic()
    manager.background_update()
    assert time.monotonic() - started < 9
    after = read_json(manager.state_path)
    assert after["current"] == selected.generation
    assert after["revision"] == before["revision"]
    assert "timed out" in after["last_error"]
    assert manager.installs == 1
    # Timeout cleanup must release the worker lock, including its guardian lease.
    with FileLock(manager.home / "update-worker.lock"):
        pass


def test_failed_reaper_start_does_not_launch_worker_or_abort_foreground(tmp_path, monkeypatch):
    manager = CandidateInstaller(tmp_path / "engine", update_interval=0)
    selected = manager.update(version="2026.11.1")
    before = manager.state_path.read_bytes()
    original_popen = subprocess.Popen
    workers = []

    def local_worker(command, **kwargs):
        worker = original_popen([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)
        workers.append(worker)
        return worker

    def unavailable_reaper(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(subprocess, "Popen", local_worker)
    monkeypatch.setattr(threading.Thread, "start", unavailable_reaper)
    try:
        assert not manager.maybe_update_background()
        assert not workers
        assert manager.resolve(offline=True) == selected
        assert manager.state_path.read_bytes() == before
    finally:
        # Reproducing the old launch order must not leak its already-started child.
        for worker in workers:
            worker.terminate()
            worker.wait(timeout=5)


def test_failed_worker_spawn_releases_waiting_reaper(tmp_path, monkeypatch):
    manager = CandidateInstaller(tmp_path / "engine", update_interval=0)
    manager.update(version="2026.11.1")
    original_start = threading.Thread.start
    reapers = []

    def start_reaper(self):
        reapers.append(self)
        original_start(self)

    def unavailable_worker(*args, **kwargs):
        raise OSError("process creation unavailable")

    monkeypatch.setattr(threading.Thread, "start", start_reaper)
    monkeypatch.setattr(subprocess, "Popen", unavailable_worker)
    assert not manager.maybe_update_background()
    assert len(reapers) == 1
    reapers[0].join(timeout=5)
    assert not reapers[0].is_alive()
