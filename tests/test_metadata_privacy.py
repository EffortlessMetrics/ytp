"""Managed metadata must not persist the subprocess's request credentials."""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

import pytest

from ytp import common
from ytp.runner import Runner

SOURCE = "https://example.test/fixture.wav"


def scripted_runner(tmp_path: Path, program: str) -> Runner:
    script = tmp_path / "metadata engine.py"
    script.write_text(textwrap.dedent(program), encoding="utf-8")
    return Runner((sys.executable, str(script)), "metadata-privacy-fixture")


def info_event(**overrides):
    return {
        "id": "fixture",
        "extractor_key": "Generic",
        "webpage_url": SOURCE,
        "title": "Fixture with useful archival metadata",
        "filename": "fixture.wav",
        "ext": "wav",
        **overrides,
    }


def event_program(info: dict, *, media: bool = False, returncode: int = 0) -> str:
    return f"""
        import json, pathlib, sys
        info = json.loads({json.dumps(info)!r})
        print('__YTP_INFO__' + json.dumps(info))
        if {media!r}:
            path = pathlib.Path('fixture.wav')
            path.write_bytes(b'nonempty media fixture')
            print('__YTP_FILE__' + json.dumps({{'id': 'fixture', 'filepath': str(path)}}))
        print('__YTP_DONE__' + json.dumps({{'id': 'fixture'}}))
        sys.exit({returncode})
    """


def test_nested_request_credentials_never_reach_sidecar_result_or_progress(tmp_path, capsys):
    secrets = [f"synthetic-private-marker-{index}" for index in range(10)]
    info = info_event(
        cookies=secrets[0],
        HTTP_HEADERS={"X-Private-Header": secrets[1], "User-Agent": "fixture"},
        formats=[
            {
                "format_id": "pcm",
                "url": SOURCE,
                "vcodec": "none",
                "acodec": "pcm_s16le",
                "cookies": secrets[2],
                "http_headers": {"Cookie": secrets[3], "X-Custom-Token": secrets[4]},
                "details": {"Cookie_Jar": secrets[5], "sample_rate": 8000},
            }
        ],
        subtitles={
            "en": [
                {
                    "name": "English",
                    "ext": "vtt",
                    "headers": {"Authorization": secrets[6]},
                }
            ]
        },
        chapters=[{"title": "Opening", "start_time": 0, "end_time": 1}],
        description="Keep the description and codec evidence used by adoption.",
        __private_request={"opaque": secrets[7]},
        auth_details={"Proxy_Authorization": secrets[8], "Video_Password": secrets[9]},
    )
    program = event_program(info, media=True).replace(
        "sys.exit(0)",
        f"print('Cookie: {secrets[0]}; other={secrets[1]}', file=sys.stderr)\n"
        f"        print('Authorization: Bearer {secrets[2]}')\n"
        "        sys.exit(0)",
    )
    messages = []
    result = scripted_runner(tmp_path, program).download(
        SOURCE, tmp_path / "destination", progress=messages.append
    )
    assert result["status"] == "complete", result
    sidecar = tmp_path / "destination" / "fixture.info.json"
    metadata = json.loads(sidecar.read_text())
    assert metadata["webpage_url"] == SOURCE
    assert metadata["title"] == info["title"]
    assert metadata["description"] == info["description"]
    assert metadata["chapters"] == info["chapters"]
    assert metadata["formats"] == [
        {
            "format_id": "pcm",
            "url": SOURCE,
            "vcodec": "none",
            "acodec": "pcm_s16le",
            "details": {"sample_rate": 8000},
        }
    ]
    assert metadata["subtitles"] == {"en": [{"name": "English", "ext": "vtt"}]}
    assert "filename" not in metadata and "infojson_filename" not in metadata
    captured = capsys.readouterr()
    visible = sidecar.read_text() + json.dumps(result) + "\n".join(messages)
    visible += captured.out + captured.err
    assert all(secret not in visible for secret in secrets)
    assert all(
        secret.encode() not in path.read_bytes()
        for path in sidecar.parent.rglob("*")
        if path.is_file()
        for secret in secrets
    )


def test_failed_download_preserves_only_sanitized_metadata_without_media_success(tmp_path):
    secret = "synthetic-failure-cookie"
    info = info_event(cookies=secret, formats=[{"cookies": secret, "vcodec": "none"}])
    result = scripted_runner(tmp_path, event_program(info, returncode=1)).download(
        SOURCE, tmp_path / "destination"
    )
    assert result["status"] == "failed"
    assert result["returncode"] == 1
    assert {artifact["role"] for artifact in result["artifacts"]} == {"infojson"}
    sidecar = tmp_path / "destination" / "fixture.info.json"
    assert json.loads(sidecar.read_text())["formats"] == [{"vcodec": "none"}]
    assert secret not in sidecar.read_text() + json.dumps(result)


def test_response_cookies_and_alternative_header_maps_do_not_reach_sidecars(tmp_path):
    secrets = [f"synthetic-response-credential-{index}" for index in range(6)]
    info = info_event(
        request_headers={"X-Custom-Session": secrets[0]},
        response_headers={"Set-Cookie": secrets[1], "X-Session": secrets[2]},
        formats=[
            {
                "format_id": "pcm",
                "details": {"Set-Cookie": secrets[3], "set_cookie": secrets[4]},
                "RESPONSE_HEADERS": {"Set-Cookie": secrets[5]},
            }
        ],
    )
    destination = tmp_path / "destination"
    result = scripted_runner(tmp_path, event_program(info, media=True)).download(
        SOURCE, destination
    )
    assert result["status"] == "complete", result
    metadata = json.loads((destination / "fixture.info.json").read_text())
    assert metadata["formats"] == [{"format_id": "pcm", "details": {}}]
    visible = json.dumps(result) + json.dumps(metadata)
    assert all(secret not in visible for secret in secrets)
    assert all(
        secret.encode() not in path.read_bytes()
        for path in destination.rglob("*")
        if path.is_file()
        for secret in secrets
    )


@pytest.mark.parametrize("field", ["filename", "infojson_filename", "filepath"])
def test_embedded_nul_in_metadata_paths_is_a_protocol_failure(tmp_path, field):
    destination = tmp_path / "destination"
    destination.mkdir()
    preserved = destination / "existing-media.wav"
    preserved.write_bytes(b"existing user media must not change")
    invalid = "invalid\x00.wav"
    info = info_event(**({field: invalid} if field != "filepath" else {}))
    program = event_program(info)
    if field == "filepath":
        file_event = {"id": "fixture", "extractor_key": "Generic", "filepath": invalid}
        program = program.replace(
            "sys.exit(0)",
            "print(" + repr("__YTP_FILE__" + json.dumps(file_event)) + ")\n        sys.exit(0)",
        )
    result = scripted_runner(tmp_path, program).download(SOURCE, destination, recipe="metadata")
    assert result["status"] == "failed", result
    assert result["error_category"] == "protocol"
    assert preserved.read_bytes() == b"existing user media must not change"
    assert not any(artifact["role"] == "media" for artifact in result["artifacts"])


@pytest.mark.parametrize("invalid", ["malformed", "oversized", "too_deep"])
def test_invalid_rich_event_is_not_logged_or_persisted(tmp_path, monkeypatch, capsys, invalid):
    secret = "synthetic-invalid-event-cookie"
    if invalid == "malformed":
        line = '__YTP_INFO__{"cookies": "' + secret + '", "filename": '
    elif invalid == "oversized":
        monkeypatch.setattr("ytp.runner._MAX_LINE", 1024)
        line = "__YTP_INFO__" + json.dumps(info_event(cookies=secret, description="x" * 2048))
    else:
        line = (
            '__YTP_INFO__{"cookies":"'
            + secret
            + '","nested":'
            + "[" * 1500
            + "0"
            + "]" * 1500
            + "}"
        )
    program = f"""
        print({line!r})
        print('__YTP_DONE__{{"id":"fixture"}}')
    """
    messages = []
    dest = tmp_path / "destination"
    result = scripted_runner(tmp_path, program).download(
        SOURCE, dest, recipe="metadata", progress=messages.append
    )
    assert result["status"] == "failed"
    assert result["error_category"] == "protocol"
    assert not list(dest.rglob("*.info.json"))
    captured = capsys.readouterr()
    assert secret not in json.dumps(result) + "\n".join(messages) + captured.out + captured.err


def test_existing_sidecar_is_unchanged_and_cannot_be_reembedded_by_managed_flags(tmp_path):
    dest = tmp_path / "destination"
    dest.mkdir()
    sidecar = dest / "fixture.info.json"
    original = b'{"id":"fixture", "cookies":"synthetic-legacy-cookie"}\n'
    sidecar.write_bytes(original)
    program = textwrap.dedent("""
        import sys
        assert '--no-write-info-json' in sys.argv
        assert '--write-info-json' not in sys.argv
        assert '--embed-info-json' not in sys.argv
        assert sys.argv.index('--no-embed-info-json') > sys.argv.index('--embed-metadata')
    """) + textwrap.dedent(event_program(info_event(cookies="synthetic-new-cookie")))
    result = scripted_runner(tmp_path, textwrap.dedent(program)).download(
        SOURCE, dest, recipe="metadata", extra_args=("--embed-metadata",)
    )
    assert result["status"] == "metadata", result
    assert sidecar.read_bytes() == original
    assert "synthetic-new-cookie" not in sidecar.read_text() + json.dumps(result)


@pytest.mark.parametrize("recipe", ["original", "metadata"])
def test_competing_sidecar_at_publication_is_preserved_and_acquisition_fails(
    tmp_path, monkeypatch, recipe
):
    destination = tmp_path / "destination"
    sidecar = destination / "fixture.info.json"
    original = b'{"id":"competing-owner","title":"Existing file must survive"}\n'
    fsync = common.os.fsync
    attempts = []

    def competing_publication(descriptor):
        fsync(descriptor)
        # The other tool wins after YTP's existence check and JSON serialization,
        # immediately before the actual native or hardlink publication.
        staged = list(destination.glob(".fixture.info.json.*"))
        if not attempts and staged:
            assert len(staged) == 1 and not sidecar.exists()
            assert json.loads(staged[0].read_text())["id"] == "fixture"
            sidecar.write_bytes(original)
            attempts.append(sidecar)

    monkeypatch.setattr(common.os, "fsync", competing_publication)
    result = scripted_runner(
        tmp_path, event_program(info_event(), media=recipe == "original")
    ).download(SOURCE, destination, recipe=recipe)
    assert attempts == [sidecar]
    assert sidecar.read_bytes() == original
    assert result["status"] == "failed", result
    assert result["error_category"] == "disk"
    assert "Cannot save sanitized metadata" in result["error_message"]
    assert not list(destination.glob(".fixture.info.json.*"))
    if recipe == "original":
        assert (destination / "fixture.wav").read_bytes() == b"nonempty media fixture"


@pytest.mark.parametrize(
    "filename,extension,expected",
    [
        ("fixture.wav", "wav", "fixture.info.json"),
        ("release.v1", "wav", "release.v1.info.json"),
        ("fixed.mp3", "wav", "fixed.mp3.info.json"),
        ("noextension", "wav", "noextension.info.json"),
        ("folder.v1/noextension", None, "folder.v1/noextension.info.json"),
        (".hidden", None, ".hidden.info.json"),
    ],
)
def test_sidecar_names_preserve_upstream_literal_extension_semantics(
    tmp_path, filename, extension, expected
):
    info = info_event(filename=filename, ext=extension)
    dest = tmp_path / "destination"
    result = scripted_runner(tmp_path, event_program(info)).download(
        SOURCE, dest, recipe="metadata"
    )
    assert result["status"] == "metadata", result
    paths = {Path(artifact["path"]).relative_to(dest) for artifact in result["artifacts"]}
    assert paths == {Path(expected)}
    assert json.loads((dest / expected).read_text())["id"] == "fixture"


@pytest.mark.parametrize("unsafe", ["parent", "absolute", "wrong_suffix"])
def test_engine_cannot_write_metadata_outside_its_destination_or_to_another_type(tmp_path, unsafe):
    fields = {
        "parent": {"filename": "../escape.wav"},
        "absolute": {"infojson_filename": str(tmp_path / "escape.info.json")},
        "wrong_suffix": {"infojson_filename": "not-a-sidecar.bin"},
    }[unsafe]
    dest = tmp_path / "destination"
    result = scripted_runner(tmp_path, event_program(info_event(**fields))).download(
        SOURCE, dest, recipe="metadata"
    )
    assert result["status"] == "failed"
    assert result["error_category"] == "protocol"
    assert not list(dest.rglob("*.info.json"))
    assert not (tmp_path / "escape.info.json").exists()
    assert not (dest / "not-a-sidecar.bin").exists()


def test_metadata_path_cannot_follow_an_existing_directory_symlink_outside_destination(tmp_path):
    dest, outside = tmp_path / "destination", tmp_path / "outside"
    dest.mkdir()
    outside.mkdir()
    try:
        (dest / "linked").symlink_to(outside, target_is_directory=True)
    except OSError, NotImplementedError:
        pytest.skip("Directory symlinks are not available")
    result = scripted_runner(
        tmp_path, event_program(info_event(filename="linked/fixture.wav"))
    ).download(SOURCE, dest, recipe="metadata")
    assert result["status"] == "failed"
    assert result["error_category"] == "protocol"
    assert not list(outside.iterdir())


def test_metadata_write_failure_prevents_success_and_preserves_completed_media(
    tmp_path, monkeypatch
):
    secret = "synthetic-write-failure-cookie"
    writes = []

    def cannot_save(path, data, *, overwrite=True):
        writes.append((path, data))
        raise OSError("No space left on device")

    monkeypatch.setattr("ytp.metadata.atomic_json", cannot_save)
    dest = tmp_path / "destination"
    result = scripted_runner(
        tmp_path, event_program(info_event(cookies=secret), media=True)
    ).download(SOURCE, dest)
    assert writes and secret not in json.dumps(writes[0][1])
    assert result["status"] == "failed"
    assert result["error_category"] == "disk"
    assert "Cannot save sanitized metadata" in result["error_message"]
    assert (dest / "fixture.wav").read_bytes() == b"nonempty media fixture"
    assert not (dest / "fixture.info.json").exists()
    assert {artifact["role"] for artifact in result["artifacts"]} == {"media"}


def test_conflicting_event_identities_cannot_persist_a_new_sidecar(tmp_path):
    program = event_program(info_event(cookies="synthetic-conflicting-cookie")).replace(
        "sys.exit(0)", 'print(\'__YTP_DONE__{"id":"another-item"}\')'
    )
    dest = tmp_path / "destination"
    result = scripted_runner(tmp_path, program).download(SOURCE, dest, recipe="metadata")
    assert result["status"] == "failed"
    assert result["error_category"] == "identity_mismatch"
    assert not list(dest.rglob("*.info.json"))
