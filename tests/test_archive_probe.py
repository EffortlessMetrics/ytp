"""Probe evidence for historical baseline video acquisitions and intentional audio."""

from __future__ import annotations

import json
import shutil
import subprocess
import wave
from pathlib import Path

import pytest

from ytp.archive import Archive
from ytp.common import atomic_json


@pytest.fixture(scope="module")
def probe_media(tmp_path_factory: pytest.TempPathFactory) -> Path:
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("Requires actual FFmpeg and FFprobe")
    root = tmp_path_factory.mktemp("probe-media")
    audio = root / "audio.wav"
    with wave.open(str(audio), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b"\0\0" * 800)
    commands = [
        [
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=16x16:r=5",
            "-t",
            "0.4",
            "-c:v",
            "mpeg4",
            str(root / "video.mp4"),
        ],
        [
            "-i",
            str(audio),
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=16x16:r=1",
            "-map",
            "0:a",
            "-map",
            "1:v",
            "-c:a",
            "aac",
            "-c:v",
            "mjpeg",
            "-frames:v",
            "1",
            "-disposition:v",
            "attached_pic",
            str(root / "cover.m4a"),
        ],
        ["-i", str(audio), str(root / "audio.mp3")],
    ]
    for command in commands:
        subprocess.run(
            [ffmpeg, "-v", "error", "-nostdin", "-y", *command],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    cover = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type:stream_disposition=attached_pic",
            "-of",
            "json",
            str(root / "cover.m4a"),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    streams = json.loads(cover.stdout)["streams"]
    assert any(stream["codec_type"] == "audio" for stream in streams)
    assert any(
        stream["codec_type"] == "video" and stream["disposition"]["attached_pic"] == 1
        for stream in streams
    ), "The regression must contain a real attached picture, not merely an audio file"
    return root


def historical_archive(
    tmp_path: Path,
    probe_media: Path,
    *,
    extractor: str = "Youtube",
    recipe: str = "original",
    names: tuple[str, ...] = ("audio.wav",),
    optional_media: frozenset[str] = frozenset(),
) -> tuple[Archive, list[Path]]:
    archive = Archive.create(tmp_path / "archive", "https://example.test/item", "video")
    item = {
        "extractor_key": extractor,
        "id": "fixture",
        "title": "Historical acquisition",
        "webpage_url": "https://example.test/item",
        "output_stem": "fixture",
    }
    archive.record_discovery([item], complete=False, origin="adoption")
    paths = [archive.root / name for name in names]
    for path in paths:
        shutil.copyfile(probe_media / path.name, path)
    sidecar = archive.root / "fixture.info.json"
    sidecar.write_text(json.dumps(item), encoding="utf-8")
    # Seed the state older explicit adoption could write. The new adoption guard
    # must not be bypassed in normal workflows to recreate historical evidence.
    result = archive.record_result(
        item,
        recipe,
        {
            "status": "complete",
            "artifacts": [
                {"path": path, "role": "media", "required": path.name not in optional_media}
                for path in paths
            ]
            + [{"path": sidecar, "role": "infojson", "required": False}],
        },
    )
    assert result["status"] == "complete"
    if "@" in recipe:
        archive.manifest["variants"] = {
            recipe: {"recipe": "original", "args": ["--format", "bestaudio"], "contract_version": 1}
        }
        atomic_json(archive.manifest_path, archive.manifest)
    return archive, [*paths, sidecar]


@pytest.mark.parametrize("name", ["audio.wav", "cover.m4a"])
def test_recorded_probe_enables_explicit_repair_of_historical_audio_original(
    tmp_path: Path, probe_media: Path, name: str
) -> None:
    archive, paths = historical_archive(tmp_path, probe_media, names=(name,))
    archive.audit(hash_files=True, repair=True)
    with archive._connection() as db:
        acquired = dict(db.execute("SELECT * FROM acquisitions").fetchone())
        evidence = [dict(row) for row in db.execute("SELECT * FROM artifacts ORDER BY path")]
    before = {
        path: path.read_bytes() for path in (*paths, archive.database_path, archive.manifest_path)
    }

    preview = archive.audit(probe=True)

    assert len(preview["issues"]) == 1
    issue = preview["issues"][0]
    assert issue["state"] == "probe_failed"
    assert (
        issue["probe_error"] == "Known YouTube original has no video stream across required media"
    )
    assert {path: path.read_bytes() for path in before} == before
    assert archive.plan(repair=True, persist=False) == []
    assert archive.status()["missing"] == 0

    recorded = archive.audit(probe=True, repair=True)

    assert recorded["issues"] == preview["issues"]
    assert archive.status()["acquisitions"] == {"complete": 1}
    assert archive.status()["missing"] == 1
    with archive._connection() as db:
        after_acquired = dict(db.execute("SELECT * FROM acquisitions").fetchone())
        after_evidence = [dict(row) for row in db.execute("SELECT * FROM artifacts ORDER BY path")]
    assert after_acquired == {**acquired, "local_state": "damaged"}
    for previous, current in zip(evidence, after_evidence, strict=True):
        for key in ("size", "sha256", "hash_state"):
            assert current[key] == previous[key]
    assert archive.plan(retry=True, persist=False) == []
    planned = archive.plan(repair=True, persist=False)
    assert len(planned) == 1

    repair = archive.prepare_repair(planned[0])

    assert repair["quarantined"] == len(paths)
    for path in paths:
        assert not path.exists()
        preserved = Path(repair["quarantine"]) / path.relative_to(archive.root)
        assert preserved.read_bytes() == before[path]
    replacement = archive.root / "replacement.mp4"
    shutil.copyfile(probe_media / "video.mp4", replacement)
    archive.mark_started(planned[0])
    archive.record_result(
        planned[0], "original", {"status": "complete", "artifacts": [str(replacement)]}
    )
    assert archive.audit(probe=True, repair=True)["issues"] == []
    assert archive.status()["missing"] == 0


def test_original_video_requirement_is_collective_across_required_media(
    tmp_path: Path, probe_media: Path
) -> None:
    archive, _ = historical_archive(tmp_path, probe_media, names=("audio.wav", "video.mp4"))

    result = archive.audit(probe=True, repair=True)

    assert result["issues"] == []
    assert all(
        artifact["probe_state"] == "valid" and "probe_error" not in artifact
        for artifact in result["artifacts"]
        if artifact["role"] == "media"
    )
    assert archive.plan(repair=True, persist=False) == []


@pytest.mark.parametrize(
    ("extractor", "recipe", "name"),
    [
        ("Generic", "original", "audio.wav"),
        ("Generic", "original", "cover.m4a"),
        ("Youtube", "audio", "audio.wav"),
        ("Youtube", "mp3", "audio.mp3"),
        ("Youtube", "original@123456789abc", "audio.wav"),
        ("Youtube", "original@123456789abc", "cover.m4a"),
    ],
)
def test_probe_preserves_original_audio_and_explicit_audio_intent(
    tmp_path: Path, probe_media: Path, extractor: str, recipe: str, name: str
) -> None:
    archive, _ = historical_archive(
        tmp_path, probe_media, extractor=extractor, recipe=recipe, names=(name,)
    )

    result = archive.audit(probe=True, repair=True)

    assert result["issues"] == []
    assert archive.status()["missing"] == 0
    assert archive.plan(recipe, repair=True, persist=False) == []


def test_probe_failure_does_not_replace_independent_hash_mismatch(
    tmp_path: Path, probe_media: Path
) -> None:
    archive, paths = historical_archive(tmp_path, probe_media)
    baseline = archive.audit(hash_files=True, repair=True)
    expected = next(artifact for artifact in baseline["artifacts"] if artifact["role"] == "media")
    paths[0].write_bytes(paths[0].read_bytes()[:-2] + b"\x01\x00")

    result = archive.audit(hash_files=True, probe=True, repair=True)

    issue = result["issues"][0]
    assert issue["state"] == "hash_mismatch"
    assert issue["problems"] == ["hash_mismatch", "probe_failed"]
    assert issue["sha256"] == expected["sha256"]
    assert issue["expected_size"] == expected["expected_size"]
    assert (
        issue["probe_error"] == "Known YouTube original has no video stream across required media"
    )


def test_optional_video_cannot_satisfy_required_original_media(
    tmp_path: Path, probe_media: Path
) -> None:
    archive, _ = historical_archive(
        tmp_path,
        probe_media,
        names=("audio.wav", "video.mp4"),
        optional_media=frozenset({"video.mp4"}),
    )

    result = archive.audit(probe=True, repair=True)

    assert len(result["issues"]) == 1
    assert result["issues"][0]["path"] == "audio.wav"
    video = next(artifact for artifact in result["artifacts"] if artifact["path"] == "video.mp4")
    assert video["probe_state"] == "valid"
    assert "probe_error" not in video


def test_unreadable_required_media_does_not_reclassify_readable_audio(
    tmp_path: Path, probe_media: Path
) -> None:
    archive, paths = historical_archive(tmp_path, probe_media, names=("audio.wav", "video.mp4"))
    paths[1].write_bytes(b"unreadable media")

    result = archive.audit(probe=True, repair=True)

    assert len(result["issues"]) == 1
    assert result["issues"][0]["path"] == "video.mp4"
    audio = next(artifact for artifact in result["artifacts"] if artifact["path"] == "audio.wav")
    assert audio["probe_state"] == "valid"
    assert "probe_error" not in audio
