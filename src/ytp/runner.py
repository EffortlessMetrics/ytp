"""The yt-dlp CLI boundary: explicit arguments, bounded logs, verified outputs."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

from .common import FileLock, YTPError, redact, safe_relative, sanitize_text
from .config import absolute_browser_spec
from .metadata import (
    MetadataError,
    MetadataIdentityError,
    sidecar_path,
    without_request_secrets,
    write_sidecar,
)
from .network import certificate_diagnostic, is_certificate_error, system_certificate_args
from .processes import ProcessOwner, spawn_owned
from .sources import SECTIONS, item_from_info, normalize_source


class RunnerError(YTPError):
    pass


# "compatible" prefers H.264/AAC but does not silently transcode to force them.
# Record the actual artifact: an MP4 container alone is no codec guarantee.
RECIPES: dict[str, tuple[str, ...]] = {
    "original": ("--format", "bv*+ba/b", "--merge-output-format", "mkv"),
    "mkv": ("--format", "bv*+ba/b", "--merge-output-format", "mkv", "--remux-video", "mkv"),
    "compatible": (
        "--merge-output-format",
        "mp4",
        "--remux-video",
        "mp4",
        "--format-sort",
        "vcodec:h264,lang,quality,res,fps,hdr:12,acodec:aac",
    ),
    "audio": ("--format", "ba/b", "--extract-audio", "--audio-format", "best"),
    "mp3": ("--format", "ba[acodec^=mp3]/ba/b", "--extract-audio", "--audio-format", "mp3"),
    "metadata": ("--skip-download", "--ignore-no-formats-error"),
}

_EXTRA_VALUES = {
    "--format",
    "-f",
    "--format-sort",
    "-S",
    "--sub-langs",
    "--sub-format",
    "--limit-rate",
    "-r",
    "--max-filesize",
    "--min-filesize",
}
_EXTRA_FLAGS = {
    "--write-description",
    "--no-write-description",
    "--write-subs",
    "--write-auto-subs",
    "--no-write-subs",
    "--no-write-auto-subs",
    "--write-thumbnail",
    "--no-write-thumbnail",
    "--embed-metadata",
    "--no-embed-metadata",
    "--embed-thumbnail",
    "--no-embed-thumbnail",
    "--embed-subs",
    "--no-embed-subs",
}
_AUTH_VALUES = {
    "--cookies",
    "--cookies-from-browser",
    "--username",
    "--password",
    "--video-password",
    "--netrc-location",
    "--proxy",
    "--user-agent",
    "--referer",
    "--add-header",
    "--extractor-args",
}
_AUTH_FLAGS = {"--netrc", "--geo-bypass"}
_MAX_LINE = 8 * 1024 * 1024
_MAX_TAIL = 64 * 1024
_INFO_PREFIX = "__YTP_INFO__"
_FILE_PREFIX = "__YTP_FILE__"
_DONE_PREFIX = "__YTP_DONE__"
_INFO_TEMPLATE = "%()j"
_FILE_TEMPLATE = "%(.{id,extractor_key,filepath,infojson_filename})j"


def validate_extra_args(arguments: Sequence[str], *, auth: bool = False) -> list[str]:
    """Managed commands have a small escape hatch; unrestricted options use run.

    An allowlist also rejects yt-dlp's abbreviated long options and compact short
    forms, which otherwise bypass a blacklist of output/configuration switches.
    """
    values = _AUTH_VALUES if auth else _EXTRA_VALUES
    flags = _AUTH_FLAGS if auth else _EXTRA_FLAGS
    result = list(arguments)
    index = 0
    while index < len(result):
        arg = result[index]
        option, separator, _ = arg.partition("=")
        if option in flags and not separator:
            index += 1
        elif option in values:
            if separator:
                index += 1
            elif index + 1 < len(result) and not result[index + 1].startswith("--"):
                index += 2
            else:
                raise RunnerError(f"{option} requires a value.")
        else:
            raise RunnerError(
                f"Option {sanitize_text(option)!r} is not supported in managed jobs; use `ytp run`."
            )
    return result


def _absolute_auth_paths(arguments: Sequence[str]) -> list[str]:
    """Anchor files and browser profile paths before a child changes directory."""
    result = validate_extra_args(arguments, auth=True)
    for index, argument in enumerate(result):
        option, separator, value = argument.partition("=")
        if option not in {"--cookies", "--netrc-location", "--cookies-from-browser"}:
            continue
        if not separator:
            value = result[index + 1]
        anchored = (
            absolute_browser_spec(value, Path.cwd())
            if option == "--cookies-from-browser"
            else str(Path(value).expanduser().resolve())
        )
        if separator:
            result[index] = f"{option}={anchored}"
        else:
            result[index + 1] = anchored
    return result


def classify_error(message: str) -> str:
    """A provisional diagnosis of upstream text, never an irreversible decision."""
    if is_certificate_error(message):
        return "tls"
    lower = message.lower().replace("’", "'")
    groups = (
        (
            "disk",
            (
                "no space left",
                "disk full",
                "permission denied",
                "read-only file system",
                "file name too long",
            ),
        ),
        ("rate_limit", ("http error 429", "too many requests", "rate limit")),
        (
            "bot",
            ("confirm you're not a bot", "confirm you are not a bot", "not a bot", "bot challenge"),
        ),
        ("members", ("members-only", "members only", "join this channel", "membership")),
        ("age", ("confirm your age", "age-restricted", "age restricted")),
        (
            "auth",
            (
                "login required",
                "sign in",
                "log in",
                "authentication",
                "cookies are no longer valid",
            ),
        ),
        (
            "unavailable",
            (
                "video unavailable",
                "private video",
                "has been removed",
                "video is unavailable",
                "not available in your country",
                "http error 404",
                "this video has been deleted",
            ),
        ),
        (
            "network",
            (
                "timed out",
                "timeout",
                "connection reset",
                "connection refused",
                "temporary failure",
                "unable to resolve",
                "name or service not known",
                "network is unreachable",
                "http error 5",
            ),
        ),
        (
            "extractor",
            (
                "unable to extract",
                "no video formats",
                "requested format is not available",
                "unsupported url",
                "signature extraction failed",
                "nsig extraction failed",
            ),
        ),
    )
    for category, phrases in groups:
        if any(phrase in lower for phrase in phrases):
            return category
    return "unknown"


@dataclass
class Discovery:
    items: list[dict] = field(default_factory=list)
    source_id: str | None = None
    source_kind: str = "video"
    source_url: str = ""
    complete: bool = True
    errors: list[dict] = field(default_factory=list)
    scopes: list[str] = field(default_factory=list)


@dataclass
class _ProcessResult:
    returncode: int
    stderr: str
    oversized: bool = False
    timed_out: bool = False


def _spawn_process(
    command: Sequence[str], options: dict[str, Any]
) -> tuple[subprocess.Popen, ProcessOwner]:
    """Establish process ownership before the external command can execute."""
    try:
        return spawn_owned(command, options)
    except OSError as error:
        raise RunnerError(f"Could not start yt-dlp safely: {redact(str(error))}") from error


def _stop_process(
    process: subprocess.Popen, *, job: ProcessOwner | None = None, grace: float = 3.0
) -> None:
    """Stop through the established owner, retaining leases until writers stop."""
    if job is None or job.process is not process:
        raise RunnerError("The download process has no established owner")
    job.stop(grace)


def run_raw(command: Sequence[str]) -> int:
    """Pass a native argument vector and terminal through, retaining cancellation."""
    process, job = _spawn_process(command, {})
    try:
        return job.wait()
    except KeyboardInterrupt:
        _stop_process(process, job=job)
        return 130
    finally:
        try:
            job.close()
        finally:
            job.dispose()


class Runner:
    def __init__(
        self,
        command: Sequence[str],
        version: str = "unknown",
        *,
        ffmpeg_location: str | None = None,
        system_certs: bool = False,
    ):
        if not command:
            raise RunnerError("An engine command is required.")
        self.command = tuple(str(part) for part in command)
        self.version = version
        self.ffmpeg_location = ffmpeg_location
        self.system_certs = system_certs

    def _base_args(self) -> list[str]:
        args = [
            "--ignore-config",
            *system_certificate_args(self.system_certs),
            "--no-colors",
            "--encoding",
            "utf-8",
            "--socket-timeout",
            "30",
            "--retries",
            "3",
            "--fragment-retries",
            "3",
            "--extractor-retries",
            "3",
            "--retry-sleep",
            "http:exp=5:60",
            "--retry-sleep",
            "fragment:exp=5:60",
            "--retry-sleep",
            "extractor:exp=5:60",
        ]
        if self.ffmpeg_location:
            args += ["--ffmpeg-location", self.ffmpeg_location]
        return args

    def _run(
        self,
        args: Sequence[str],
        *,
        on_stdout: Callable[[str], None],
        progress: Callable[[str], None] | None = None,
        timeout: float | None = None,
        cwd: Path | None = None,
    ) -> _ProcessResult:
        options: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "cwd": cwd,
        }
        process, job = _spawn_process([*self.command, *args], options)
        messages: queue.Queue = queue.Queue(maxsize=128)
        stop_readers = threading.Event()
        reader_claim = threading.Lock()
        unclaimed_pipes = {pipe for pipe in (process.stdout, process.stderr) if pipe is not None}

        def send_message(message: tuple) -> None:
            while not stop_readers.is_set():
                try:
                    messages.put(message, timeout=0.1)
                    return
                except queue.Full:
                    pass

        def read_pipe(pipe: Any, label: str) -> None:
            with reader_claim:
                if pipe not in unclaimed_pipes:
                    return  # Startup cleanup already closed this stream.
                unclaimed_pipes.remove(pipe)
            try:
                while not stop_readers.is_set() and (chunk := pipe.readline(_MAX_LINE + 1)):
                    oversized = len(chunk) > _MAX_LINE and not chunk.endswith("\n")
                    if oversized:
                        while chunk and not chunk.endswith("\n"):
                            chunk = pipe.readline(_MAX_LINE + 1)
                        send_message((label, "", True))
                    else:
                        send_message((label, chunk.rstrip("\r\n"), False))
            except OSError as error:
                if not stop_readers.is_set():
                    send_message(("err", f"Cannot read yt-dlp output: {redact(str(error))}", True))
            finally:
                pipe.close()
                send_message((label, None, False))

        threads: list[threading.Thread] = []
        ended = 0
        tail: deque[str] = deque()
        tail_size = 0
        oversized = False
        timed_out = False
        started = time.monotonic()
        drain_deadline = None
        try:
            for pipe, label in ((process.stdout, "out"), (process.stderr, "err")):
                thread = threading.Thread(target=read_pipe, args=(pipe, label), daemon=True)
                threads.append(thread)
                try:
                    thread.start()
                except RuntimeError as error:
                    raise RunnerError(
                        f"Could not start yt-dlp output reader: {redact(str(error))}"
                    ) from error
            # EOF only means the child released these pipes. It may still be
            # running, so keep enforcing its deadline until it has also exited.
            while True:
                returncode = job.poll()
                if returncode is not None and not job.closed:
                    job.close()
                    drain_deadline = time.monotonic() + 5
                if ended >= 2 and returncode is not None:
                    break
                if timeout is not None and time.monotonic() - started >= timeout:
                    timed_out = True
                    _stop_process(process, job=job)
                    timeout = None
                    drain_deadline = time.monotonic() + 5
                if drain_deadline is not None and time.monotonic() > drain_deadline:
                    raise RunnerError("yt-dlp exited but its output streams did not close")
                try:
                    label, line, too_big = messages.get(timeout=0.1)
                except queue.Empty:
                    continue
                if line is None:
                    ended += 1
                    continue
                if too_big:
                    oversized = True
                    continue
                if label == "out":
                    on_stdout(line)
                else:
                    safe = redact(line)
                    tail.append(safe)
                    tail_size += len(safe)
                    while tail_size > _MAX_TAIL and tail:
                        tail_size -= len(tail.popleft())
                    if progress:
                        progress(safe)
            return _ProcessResult(job.wait(), "\n".join(tail), oversized, timed_out)
        except BaseException:
            _stop_process(process, job=job)
            raise
        finally:
            try:
                job.close()
            except BaseException:
                # An unconfirmed supervisor can still own blocked pipes. Let
                # daemon readers finish later without filling their queue or
                # turning bounded process shutdown into a blocking pipe close.
                stop_readers.set()
                raise
            finally:
                job.dispose()
                # Claiming a stream and starting its first read are serialized
                # with this close. This also handles interruption after native
                # thread creation but before Thread.start returns to the caller.
                with reader_claim:
                    for pipe in unclaimed_pipes:
                        pipe.close()
                    unclaimed_pipes.clear()
            # Drain before joining: a producer may otherwise remain blocked on a
            # full queue when the consumer was interrupted.
            cleanup_deadline = time.monotonic() + 5
            while (
                any(thread.is_alive() for thread in threads) and time.monotonic() < cleanup_deadline
            ):
                try:
                    messages.get(timeout=0.1)
                except queue.Empty:
                    pass
                for thread in threads:
                    if thread.ident is not None:
                        thread.join(timeout=0.01)
            stop_readers.set()
            if job is not None:
                for thread in threads:
                    if thread.is_alive() and thread.native_id is not None:
                        job.cancel_reader_io(thread.native_id)
                for thread in threads:
                    if thread.ident is not None:
                        thread.join(timeout=1)
            if any(thread.is_alive() for thread in threads):
                raise RunnerError("Could not finish reading yt-dlp output during bounded shutdown")

    def discover(
        self,
        source: str,
        *,
        kind: str = "auto",
        auth_args: Sequence[str] = (),
        progress: Callable[[str], None] | None = None,
        timeout: float | None = None,
    ) -> Discovery:
        target = normalize_source(source, kind)
        result = Discovery(
            source_id=target.source_id, source_kind=target.kind, source_url=target.url
        )
        channel_ids: set[str] = set()
        for url in target.targets:
            section = url.rsplit("/", 1)[-1] if target.kind == "channel" else target.section
            if section not in SECTIONS:
                section = None
            result.scopes.append(url)
            malformed = 0
            count_before = len(result.items)

            def consume(
                line: str,
                section: str | None = section,
                url: str = url,
                count_before: int = count_before,
            ) -> None:
                nonlocal malformed
                try:
                    info = json.loads(line)
                except ValueError:
                    if line.strip():
                        malformed += 1
                    return
                if not isinstance(info, dict) or not info.get("id"):
                    malformed += 1
                    return
                item = item_from_info(
                    info,
                    section=section,
                    source_url=url,
                    position=len(result.items) - count_before + 1,
                )
                if not item["webpage_url"]:
                    malformed += 1
                    return
                result.items.append(item)
                if target.kind in {"channel", "section"} and item.get("channel_id"):
                    channel_ids.add(str(item["channel_id"]))
                elif target.kind == "playlist" and item.get("playlist_id"):
                    result.source_id = str(item["playlist_id"])

            args = [
                *self._base_args(),
                "--flat-playlist",
                "--dump-json",
                "--skip-download",
                "--no-abort-on-error",
                "--no-warnings",
                "--lazy-playlist",
                "--no-playlist" if target.kind == "video" else "--yes-playlist",
                *_absolute_auth_paths(auth_args),
                "--",
                url,
            ]
            process = self._run(args, on_stdout=consume, progress=progress, timeout=timeout)
            identity_conflict = len(channel_ids) > 1 or bool(
                target.source_id and channel_ids and target.source_id not in channel_ids
            )
            if identity_conflict:
                result.complete = False
                result.errors.append(
                    {
                        "scope": url,
                        "category": "identity",
                        "message": (
                            "Channel observations disagree about the source identity; "
                            "no source was rebound."
                        ),
                        "returncode": process.returncode,
                    }
                )
                break
            # Missing optional tabs are observations, not evidence of a broken
            # channel scan. Only the extractor's narrow tab-absence message is
            # tolerated; authentication/transport/format failures are not.
            missing_tab = (
                target.kind == "channel"
                and not result.items[count_before:]
                and "does not have a" in process.stderr.lower()
                and "tab" in process.stderr.lower()
            )
            if process.returncode or malformed or process.oversized or process.timed_out:
                category = "missing_section" if missing_tab else classify_error(process.stderr)
                result.errors.append(
                    {
                        "scope": url,
                        "category": category,
                        "message": certificate_diagnostic(
                            process.stderr or "Invalid discovery output",
                            system_certs=self.system_certs,
                            display_limit=4000,
                        ),
                        "returncode": process.returncode,
                    }
                )
                if not missing_tab:
                    result.complete = False
                if category in {"bot", "rate_limit", "disk", "tls"}:
                    # Further tabs use the same site/access context; probing
                    # them immediately would multiply a known block.
                    break
        if target.kind == "channel" and not result.items and result.errors:
            result.complete = False
        if len(channel_ids) == 1 and not any(
            error["category"] == "identity" for error in result.errors
        ):
            result.source_id = next(iter(channel_ids))
        return result

    def download(
        self,
        source: str,
        dest: Path,
        *,
        recipe: str = "original",
        output_template: str | None = None,
        archive_file: Path | None = None,
        auth_args: Sequence[str] = (),
        extra_args: Sequence[str] = (),
        progress: Callable[[str], None] | None = None,
        timeout: float | None = None,
    ) -> dict:
        """Serialize cooperating downloads that share a destination and partials."""
        dest = Path(dest).resolve()
        dest.mkdir(parents=True, exist_ok=True)
        lock_path = dest / ".ytp-download.lock"
        safe_relative(dest, lock_path)
        with FileLock(lock_path):
            return self._download_unlocked(
                source,
                dest,
                recipe=recipe,
                output_template=output_template,
                archive_file=archive_file,
                auth_args=auth_args,
                extra_args=extra_args,
                progress=progress,
                timeout=timeout,
            )

    def _download_unlocked(
        self,
        source: str,
        dest: Path,
        *,
        recipe: str = "original",
        output_template: str | None = None,
        archive_file: Path | None = None,
        auth_args: Sequence[str] = (),
        extra_args: Sequence[str] = (),
        progress: Callable[[str], None] | None = None,
        timeout: float | None = None,
    ) -> dict:
        if recipe not in RECIPES:
            raise RunnerError(f"Unknown recipe: {recipe}")
        normalized = normalize_source(source)
        if normalized.kind != "video":
            raise RunnerError("Resolve a collection with discover before downloading its items.")
        dest = Path(dest).resolve()
        dest.mkdir(parents=True, exist_ok=True)
        variant = ""
        if recipe != "original" or extra_args:
            digest = hashlib.sha256(
                json.dumps([1, recipe, list(extra_args)]).encode("utf-8")
            ).hexdigest()[:12]
            variant = f" [{recipe}-{digest}]"
        source_identity = ""
        if normalized.source_id is None:
            # Generic extractor IDs can be only a basename. Preserve distinct
            # HTTP sources even when both are reported as Generic/fixture.
            # Exact URLs are conservative: changing a signed URL may yield a
            # separate file rather than silently reusing unrelated bytes.
            source_digest = hashlib.sha256(normalized.url.encode("utf-8")).hexdigest()[:12]
            source_identity = f" [source-{source_digest}]"
        template = output_template or (
            f"%(extractor_key)s - %(title).120B [%(id)s]{source_identity}{variant}.%(ext)s"
        )
        if (
            template == "-"
            or Path(template).is_absolute()
            or PureWindowsPath(template).drive
            or PureWindowsPath(template).root
            or ".." in template.replace("\\", "/").split("/")
            or ":" in template
        ):
            raise RunnerError("Managed output templates must remain relative to the destination.")
        # Validate literal directory components and existing symlinks before the
        # child can write. Dynamic field values are sanitized by yt-dlp.
        safe_relative(dest, dest / template)
        safe_relative(dest, dest / ".ytp-partials")
        # yt-dlp expands environment variables before output-template fields.
        # Planned stems already contain literal titles, so "$VARIABLE" must
        # become a literal *after* that expansion. Doubling dollars is not an
        # escape in os.path.expandvars and can still expand the second dollar.
        template = template.replace("$", "%(__ytp_literal_dollar|$)s")
        events: dict[str, list[dict]] = {"info": [], "file": [], "done": []}
        diagnostics: deque[str] = deque(maxlen=100)
        malformed = False

        def consume(line: str) -> None:
            nonlocal malformed
            for prefix, category in (
                (_INFO_PREFIX, "info"),
                (_FILE_PREFIX, "file"),
                (_DONE_PREFIX, "done"),
            ):
                if line.startswith(prefix):
                    try:
                        value = json.loads(line[len(prefix) :])
                        if not isinstance(value, dict):
                            raise ValueError("Not an object")
                        # Full metadata is received only through this private
                        # pipe. Never route it into logs, progress, or receipts.
                        events[category].append(without_request_secrets(value))
                    except ValueError, RecursionError:
                        malformed = True
                    return
            if line:
                safe = redact(line)
                diagnostics.append(safe[-2000:])
                if progress:
                    progress(safe)

        args = [
            *self._base_args(),
            "--no-playlist",
            "--no-simulate",
            "--continue",
            "--part",
            "--no-overwrites",
            "--abort-on-unavailable-fragments",
            "--concurrent-fragments",
            "1",
            "--paths",
            "home:.",
            "--paths",
            "temp:.ytp-partials",
            "--output",
            template,
            "--windows-filenames",
            "--no-write-playlist-metafiles",
            "--no-write-info-json",
            "--write-description",
            "--write-thumbnail",
            "--write-subs",
            "--sub-langs",
            "en.*",
            "--sleep-requests",
            "1",
            "--sleep-subtitles",
            "2",
            "--match-filter",
            "live_status !=? is_live & live_status !=? is_upcoming & live_status !=? post_live",
            "--break-match-filters",
            "!playlist_index",
            "--newline",
            "--progress",
            "--progress-delta",
            "1",
            "--print",
            f"before_dl:{_INFO_PREFIX}{_INFO_TEMPLATE}",
            "--print",
            f"after_move:{_FILE_PREFIX}{_FILE_TEMPLATE}",
            "--print",
            f"after_video:{_DONE_PREFIX}" + "%(.{id,extractor_key})j",
            *RECIPES[recipe],
            *validate_extra_args(extra_args),
            *_absolute_auth_paths(auth_args),
            # --embed-metadata must not attach an existing credential-bearing
            # info.json or ask upstream to synthesize an unsanitized one.
            "--no-embed-info-json",
            "--no-quiet",
        ]
        if archive_file is not None and recipe != "metadata":
            ledger = Path(archive_file).resolve()
            try:
                ledger_argument = os.path.relpath(ledger, dest)
            except ValueError:
                # Different Windows drives cannot be represented relatively.
                ledger_argument = str(ledger)
            args += ["--download-archive", ledger_argument]
        args += ["--", normalized.url]
        process = self._run(args, on_stdout=consume, progress=progress, timeout=timeout, cwd=dest)
        diagnostic = "\n".join([*diagnostics, process.stderr])
        all_events = events["info"] + events["file"] + events["done"]
        reported_ids = {str(event["id"]) for event in all_events if event.get("id")}
        reported_extractors = {
            str(event["extractor_key"]).lower()
            for event in all_events
            if event.get("extractor_key")
        }
        identity_mismatch = (
            len(reported_ids) > 1
            or len(reported_extractors) > 1
            or (
                normalized.source_id is not None
                and reported_ids
                and reported_ids != {normalized.source_id}
            )
        )
        artifacts: list[dict] = []
        invalid_path = False
        sidecar_error = None
        sidecar_problem = None
        rejected_sidecars: list[str | None] = []
        seen: set[str] = set()
        missing_required = False

        if not (malformed or process.oversized or identity_mismatch):
            for event in events["info"]:
                try:
                    event["infojson_filename"] = write_sidecar(dest, event)
                except OSError as error:
                    sidecar_error = redact(str(error))
                except MetadataError as error:
                    sidecar_problem = error
                except YTPError:
                    invalid_path = True
                except ValueError, TypeError, RecursionError:
                    malformed = True
                else:
                    continue
                rejected_sidecars.append(sidecar_path(event))

        def artifact_path(value: object) -> Path | None:
            nonlocal invalid_path
            if not isinstance(value, str) or not value:
                return None
            if "\0" in value:
                invalid_path = True
                return None
            try:
                path = Path(value)
                if not path.is_absolute():
                    path = dest / path
                safe_relative(dest, path)
                return path.resolve()
            except YTPError, ValueError, OSError:
                invalid_path = True
                return None

        def add_artifact(value: object, role: str) -> None:
            path = artifact_path(value)
            if path is None or (role == "infojson" and path in rejected_paths):
                return
            if path.is_file() and path.stat().st_size > 0 and str(path) not in seen:
                artifacts.append({"path": str(path), "role": role, "size": path.stat().st_size})
                seen.add(str(path))

        rejected_paths = {
            path for value in rejected_sidecars if (path := artifact_path(value)) is not None
        }
        for event in events["file"]:
            add_artifact(event.get("filepath"), "media")
            path = artifact_path(event.get("filepath"))
            if path is None or str(path) not in seen:
                missing_required = True
        for event in events["info"] + events["file"]:
            info_path = sidecar_path(event)
            info_file = artifact_path(info_path)
            if info_file in rejected_paths:
                if recipe == "metadata":
                    missing_required = True
                continue
            add_artifact(info_path, "infojson")
            if recipe == "metadata":
                path = artifact_path(info_path)
                if path is None or str(path) not in seen:
                    missing_required = True
            if info_file is not None and info_file.name.endswith(".info.json"):
                prefix = info_file.name.removesuffix(".info.json")
                # Sidecars are optional companions, never the success marker for
                # a media recipe. No recursive directory scan per item.
                if info_file.parent.is_dir():
                    for candidate in info_file.parent.iterdir():
                        if not candidate.name.startswith(prefix + "."):
                            continue
                        if candidate.suffix.lower() in {".vtt", ".srt", ".ass", ".lrc", ".ttml"}:
                            add_artifact(str(candidate), "subtitle")
                        elif candidate.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                            add_artifact(str(candidate), "thumbnail")
                        elif candidate.suffix == ".description":
                            add_artifact(str(candidate), "description")

        required_role = "infojson" if recipe == "metadata" else "media"
        required = any(artifact["role"] == required_role for artifact in artifacts)
        protocol_ok = not (
            malformed
            or process.oversized
            or invalid_path
            or process.timed_out
            or sidecar_error
            or sidecar_problem
        )
        # yt-dlp does not emit a structured event for its HTTP size policy.
        # Recognize only the exact diagnostic for an explicitly supplied option
        # after a clean exit without completed media. Other failures stay failures.
        size_exclusion = re.search(
            r"\[download\] File is (?:smaller than min|larger than max)-filesize "
            r"\(\d+ bytes [<>] \d+ bytes\)\. Aborting\.",
            diagnostic,
        )
        size_policy = None
        if size_exclusion:
            size_policy = "min_filesize" if "min-filesize" in size_exclusion[0] else "max_filesize"
        explicit_options = {arg.partition("=")[0] for arg in extra_args}
        policy_excluded = (
            recipe != "metadata"
            and process.returncode == 0
            and protocol_ok
            and not required
            and not missing_required
            and size_policy is not None
            and f"--{size_policy.replace('_', '-')}" in explicit_options
        )
        success = (
            process.returncode == 0
            and required
            and events["done"]
            and protocol_ok
            and not missing_required
        )
        if identity_mismatch:
            status, category, message = (
                "failed",
                "identity_mismatch",
                "The engine reported conflicting media identities for one acquisition.",
            )
        elif isinstance(sidecar_problem, MetadataIdentityError):
            status, category, message = "failed", "identity_mismatch", str(sidecar_problem)
        elif success:
            status, category, message = (
                ("metadata" if recipe == "metadata" else "complete"),
                None,
                None,
            )
        elif any(
            re.fullmatch(
                r"\[download\] .+ does not pass filter \(!playlist_index\), skipping \.\.", line
            )
            for line in diagnostic.splitlines()
        ):
            status, category, message = (
                "failed",
                "identity",
                "The item URL resolved to a collection; managed acquisition cannot select "
                "one entry safely. Use an individual item URL or `ytp run`.",
            )
        elif policy_excluded:
            status, category, message = (
                "policy_excluded",
                size_policy,
                size_exclusion[0] if size_exclusion else None,
            )
        elif "does not pass filter" in diagnostic.lower() and not events["info"]:
            status, category, message = (
                "deferred",
                "live",
                "Live or processing media is deferred until a later sync.",
            )
        elif (
            process.returncode == 0
            and not events["info"]
            and archive_file
            and "already been recorded" in diagnostic.lower()
        ):
            status, category, message = (
                "skipped",
                "ledger",
                "The upstream ledger skipped this item; local media was not verified.",
            )
        else:
            status = "failed"
            category = "network" if process.timed_out else classify_error(diagnostic)
            message = diagnostic[-4000:] or "yt-dlp did not produce a verified completed artifact."
            if invalid_path:
                category, message = (
                    "protocol",
                    "The engine reported an invalid path or a path outside the destination.",
                )
            elif sidecar_error:
                category, message = "disk", f"Cannot save sanitized metadata: {sidecar_error}"
            elif sidecar_problem:
                category, message = "protocol", str(sidecar_problem)
            elif malformed or process.oversized:
                category, message = (
                    "protocol",
                    "The engine emitted an invalid or oversized structured event.",
                )
            elif process.timed_out:
                message = "The item exceeded its execution timeout; partial files are retained."
            if category == "tls":
                message = certificate_diagnostic(
                    diagnostic, system_certs=self.system_certs, display_limit=4000
                )
        item = (
            item_from_info(events["info"][0], source_url=normalized.url) if events["info"] else {}
        )
        return {
            "status": status,
            "returncode": process.returncode,
            "artifacts": artifacts,
            "error_category": category,
            "error_message": message,
            "engine_version": self.version,
            "item": item,
        }
