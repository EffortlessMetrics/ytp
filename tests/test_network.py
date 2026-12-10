"""Verified trust selection crosses the CLI, process, and updater boundaries."""

from __future__ import annotations

import functools
import http.server
import json
import shutil
import ssl
import subprocess
import sys
import threading
import urllib.error
import wave
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from ytp import _update, cli
from ytp.common import YTPError
from ytp.config import Settings, load_settings
from ytp.engine import Engine, EngineError, EngineManager, _fetch_latest_version
from ytp.network import certificate_diagnostic
from ytp.runner import Runner, classify_error
from ytp.service import Application, Circuit


@pytest.mark.parametrize("value", ['"true"', "1", "[]", "{}"])
def test_system_certificate_setting_requires_a_boolean(tmp_path: Path, value: str) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f"[network]\nsystem_certs = {value}\n")
    with pytest.raises(YTPError, match="network.system_certs must be bool"):
        load_settings(config)


@pytest.mark.parametrize("enabled", [False, True])
def test_system_certificate_setting_round_trip(tmp_path: Path, enabled: bool) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f"[network]\nsystem_certs = {str(enabled).lower()}\n")
    assert load_settings(config).system_certs is enabled


@pytest.mark.parametrize(
    ("before", "after", "enabled"),
    [
        ([], [], True),
        (["--no-system-certs"], [], False),
        ([], ["--no-system-certs"], False),
        (["--no-system-certs"], ["--system-certs"], True),
    ],
)
def test_one_run_override_reaches_configuration_without_persisting(
    tmp_path: Path, capsys, before: list[str], after: list[str], enabled: bool
) -> None:
    config = tmp_path / "config.toml"
    content = "[network]\nsystem_certs = true\n"
    config.write_text(content)
    assert cli.main([*before, "config", "show", *after, "--config", str(config), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["result"]["system_certs"] is enabled
    assert config.read_text() == content


def test_doctor_reports_trust_without_a_remote_probe(tmp_path: Path, monkeypatch, capsys) -> None:
    config = tmp_path / "config.toml"
    config.write_text("schema_version = 1\n")

    def forbidden(*args, **kwargs):
        pytest.fail("doctor must not access the network")

    monkeypatch.setattr("urllib.request.urlopen", forbidden)
    monkeypatch.setattr(EngineManager, "_uv", forbidden)
    data = tmp_path / "data"
    assert (
        cli.main(
            ["doctor", "--config", str(config), "--data-dir", str(data), "--system-certs", "--json"]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)["result"]
    assert result["network"] == {"system_certs": True}
    assert not data.exists()


@pytest.mark.parametrize("enabled", [False, True])
def test_raw_run_and_installer_receive_the_same_explicit_policy(
    tmp_path: Path, monkeypatch, enabled: bool
) -> None:
    config = tmp_path / "config.toml"
    config.write_text("schema_version = 1\n")
    observed = []

    def resolve(manager, offline=False):
        assert manager.system_certs is enabled
        return Engine(("fixture-engine",), "fixture", "fixture", "system")

    monkeypatch.setattr(EngineManager, "resolve", resolve)
    monkeypatch.setattr(EngineManager, "maybe_update_background", lambda self: False)
    monkeypatch.setattr(cli, "run_raw", lambda command: observed.append(command) or 0)
    flag = "--system-certs" if enabled else "--no-system-certs"
    assert cli.main(["run", "--config", str(config), flag, "--", "--help"]) == 0
    assert ("no-certifi" in observed[0]) is enabled
    assert "--no-check-certificates" not in observed[0]


@pytest.mark.parametrize("enabled", [False, True])
def test_installer_restores_only_explicit_system_trust_after_sanitization(
    tmp_path: Path, monkeypatch, enabled: bool
) -> None:
    for key in (
        "UV_SYSTEM_CERTS",
        "UV_NATIVE_TLS",
        "UV_INSECURE_HOST",
        "UV_INDEX",
        "PIP_INDEX_URL",
    ):
        monkeypatch.setenv(key, "ambient-setting")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "explicit-ca.pem"))
    manager = EngineManager(tmp_path / "engine", system_certs=enabled)
    env = manager._installer_env()
    assert env.get("UV_SYSTEM_CERTS") == ("true" if enabled else None)
    assert not {"UV_NATIVE_TLS", "UV_INSECURE_HOST", "UV_INDEX", "PIP_INDEX_URL"} & env.keys()
    assert env["SSL_CERT_FILE"] == str(tmp_path / "explicit-ca.pem")


@pytest.mark.parametrize("enabled", [False, True])
def test_detached_worker_receives_and_reconstructs_trust_policy(
    tmp_path: Path, monkeypatch, enabled: bool
) -> None:
    manager = EngineManager(tmp_path / "engine", system_certs=enabled)
    monkeypatch.setattr(manager, "_state", lambda: {"policy": {}, "current": "a" * 32})
    calls = []
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda command, **kwargs: calls.append(command) or SimpleNamespace(wait=lambda: 0),
    )
    assert manager.maybe_update_background()
    command = calls[0]
    assert ("--system-certs" in command) is enabled
    reconstructed = []
    monkeypatch.setattr(
        _update,
        "EngineManager",
        lambda *args, **kwargs: (
            reconstructed.append(kwargs) or SimpleNamespace(background_update=lambda: None)
        ),
    )
    monkeypatch.setattr(sys, "argv", command[3:])
    assert _update.main() == 0
    assert reconstructed[0]["system_certs"] is enabled


def test_update_check_diagnosis_recognizes_its_existing_system_trust(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed"))

    monkeypatch.setattr("urllib.request.urlopen", fail)
    with pytest.raises(EngineError, match="System certificate trust is selected") as error:
        _fetch_latest_version("stable")
    assert "certificate verify failed" in str(error.value)
    assert "retry with --system-certs" not in str(error.value)


@pytest.mark.parametrize(
    "error",
    [
        "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
        "self-signed certificate in certificate chain",
        "CertificateVerifyError: certificate has expired",
        "SSL certificate problem: unable to get local issuer certificate",
        "invalid peer certificate: UnknownIssuer",
    ],
)
def test_certificate_errors_stop_the_run_and_preserve_the_cause(error: str) -> None:
    assert classify_error(error) == "tls"
    circuit = Circuit(3)
    assert circuit.observe({"status": "failed", "error_category": "tls"})
    assert circuit.reason == "tls"
    message = certificate_diagnostic(error, system_certs=False)
    assert message.startswith(error)
    assert "--system-certs" in message
    assert "hostname verification remain enabled" in message


def test_http_403_does_not_claim_a_certificate_or_authentication_cause() -> None:
    error = "HTTP Error 403: Forbidden"
    assert classify_error(error) == "unknown"
    assert certificate_diagnostic(error, system_certs=False) == error


@pytest.mark.parametrize("operation", ["discover", "download"])
@pytest.mark.parametrize("layout", ["separate-lines", "same-line-prefix"])
@pytest.mark.parametrize("system_certs", [False, True])
def test_tls_diagnostic_retains_cause_after_long_noise(
    tmp_path: Path, operation: str, layout: str, system_certs: bool
) -> None:
    cause = (
        "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: synthetic test CA is untrusted"
    )
    secret = "synthetic-diagnostic-cookie"
    prefix = "P" * 6000
    separator = "\n" if layout == "separate-lines" else " "
    stderr = (
        f"{prefix}{separator}{cause}{separator}"
        + "N" * 6000
        + f"\nCookie: {secret}\nretained diagnostic tail"
    )
    script = tmp_path / "engine.py"
    script.write_text(f"import sys\nsys.stderr.write({stderr!r})\nsys.exit(1)\n")
    runner = Runner((sys.executable, str(script)), system_certs=system_certs)
    if operation == "discover":
        result = runner.discover("https://example.test/fixture.wav")
        assert result.errors[0]["category"] == "tls"
        message = result.errors[0]["message"]
    else:
        result = runner.download("https://example.test/fixture.wav", tmp_path / "output")
        assert result["error_category"] == "tls"
        message = result["error_message"]
    assert cause in message
    assert "retained diagnostic tail" in message
    assert secret not in message
    assert len(message) <= 4000
    if system_certs:
        assert "System certificate trust is selected" in message
    else:
        assert "retry with --system-certs" in message
    assert message.endswith("Certificate and hostname verification remain enabled.")


@pytest.mark.parametrize("operation", ["discover", "download"])
def test_non_tls_diagnostic_noise_keeps_the_existing_tail(tmp_path: Path, operation: str) -> None:
    stderr = "ordinary engine failure " + "N" * 5000 + " retained diagnostic tail"
    script = tmp_path / "engine.py"
    script.write_text(f"import sys\nsys.stderr.write({stderr!r})\nsys.exit(1)\n")
    runner = Runner((sys.executable, str(script)))
    if operation == "discover":
        result = runner.discover("https://example.test/fixture.wav")
        assert result.errors[0]["category"] == "unknown"
        message = result.errors[0]["message"]
    else:
        result = runner.download("https://example.test/fixture.wav", tmp_path / "output")
        assert result["error_category"] == "unknown"
        message = result["error_message"]
    assert message == stderr[-4000:]


def test_channel_certificate_failure_stops_before_probing_more_tabs(tmp_path: Path) -> None:
    script = tmp_path / "engine.py"
    script.write_text(
        "import sys\n"
        "print('CERTIFICATE_VERIFY_FAILED: hostname mismatch', file=sys.stderr)\n"
        "sys.exit(1)\n"
    )
    discovery = Runner((sys.executable, str(script))).discover("https://www.youtube.com/@fixture")
    assert len(discovery.scopes) == 1
    assert len(discovery.errors) == 1
    assert discovery.errors[0]["category"] == "tls"
    assert not discovery.complete


@pytest.fixture
def secure_media(tmp_path: Path, monkeypatch):
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("OpenSSL is needed to generate the disposable HTTPS fixture")
    folder = tmp_path / "https"
    folder.mkdir()

    def openssl_run(*arguments: str) -> None:
        subprocess.run(
            [openssl, *arguments], cwd=folder, check=True, capture_output=True, timeout=15
        )

    openssl_run(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "2",
        "-keyout",
        "ca.key",
        "-out",
        "ca.pem",
        "-subj",
        "/CN=YTP disposable test CA",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
    )
    openssl_run(
        "req",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        "server.key",
        "-out",
        "server.csr",
        "-subj",
        "/CN=localhost",
    )
    (folder / "extensions.cnf").write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost\n"
    )
    openssl_run(
        "x509",
        "-req",
        "-in",
        "server.csr",
        "-CA",
        "ca.pem",
        "-CAkey",
        "ca.key",
        "-CAcreateserial",
        "-days",
        "2",
        "-out",
        "server.pem",
        "-extfile",
        "extensions.cnf",
    )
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
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "server.pem", folder / "server.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("SSL_CERT_FILE", str(folder / "ca.pem"))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    try:
        yield f"https://localhost:{server.server_port}/fixture.wav", fixture
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def local_application(tmp_path: Path, monkeypatch) -> Application:
    pytest.importorskip("yt_dlp")
    engine = Engine(
        (sys.executable, "-I", "-m", "yt_dlp", "--no-plugin-dirs"),
        "integration",
        "local",
        "system",
    )
    monkeypatch.setattr(EngineManager, "resolve", lambda self, offline=False: engine)
    monkeypatch.setattr(EngineManager, "maybe_update_background", lambda self: False)
    settings = Settings(tmp_path / "config", tmp_path / "data", system_certs=True)
    return Application(settings)


@pytest.mark.integration
def test_verified_system_trust_covers_discovery_and_acquisition(
    secure_media, local_application: Application, tmp_path: Path
) -> None:
    url, fixture = secure_media
    result = local_application.archive(url, to=tmp_path / "archive")
    assert result["discovery_complete"]
    assert result["succeeded"] == 1, result
    media = [a for a in result["results"][0]["artifacts"] if a["role"] == "media"]
    assert len(media) == 1
    assert Path(media[0]["path"]).read_bytes() == fixture.read_bytes()


@pytest.mark.integration
@pytest.mark.parametrize("case", ["default", "untrusted", "wrong-hostname"])
def test_certificate_failures_do_not_create_an_archive_or_disable_verification(
    secure_media, local_application: Application, tmp_path: Path, monkeypatch, case: str
) -> None:
    url, _ = secure_media
    if case == "default":
        local_application.settings = replace(local_application.settings, system_certs=False)
    elif case == "untrusted":
        import certifi

        monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    else:
        url = url.replace("localhost", "127.0.0.1")
    target = tmp_path / "archive"
    with pytest.raises(YTPError, match="no archive was created") as error:
        local_application.archive(url, to=target)
    assert "certificate verify failed" in str(error.value).lower()
    assert local_application.circuit.reason == "tls"
    assert not target.exists()
    if case == "default":
        assert "retry with --system-certs" in str(error.value)
    else:
        assert "System certificate trust is selected" in str(error.value)
