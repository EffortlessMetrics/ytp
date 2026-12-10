"""Archive state, local evidence, and recovery.

The database records observations and work, not a claim that a remote collection
is complete. Every writer cooperates through ``Archive.lock()``; yt-dlp or other
programs invoked outside YTP cannot participate in that lock. Read-only commands
never recover interrupted work or rewrite the database.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import uuid
from collections import Counter
from collections.abc import Generator
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .common import FileLock, YTPError, atomic_json, redact
from .metadata import MetadataError, _validate_existing_sidecar

SCHEMA_VERSION = 1
_MAX_REPAIR_JOURNAL_BYTES = 16 * 1024 * 1024
_MAX_RUN_SUMMARY_BYTES = 2 * 1024 * 1024
_PREPARATION_FAILURES_LIMIT = 20
MEDIA_EXTENSIONS = frozenset(
    {
        ".mp4",
        ".mkv",
        ".webm",
        ".m4a",
        ".mp3",
        ".opus",
        ".ogg",
        ".flac",
        ".wav",
        ".mov",
        ".avi",
        ".ts",
        ".m4v",
        ".aac",
        ".wma",
        ".flv",
        ".mpeg",
        ".mpg",
        ".mka",
        ".m4b",
        ".aiff",
        ".aif",
        ".alac",
        ".caf",
        ".weba",
    }
)
AUDIO_EXTENSIONS = frozenset(
    {
        ".m4a",
        ".mp3",
        ".opus",
        ".ogg",
        ".flac",
        ".wav",
        ".aac",
        ".wma",
        ".mka",
        ".m4b",
        ".aiff",
        ".aif",
        ".alac",
        ".caf",
        ".weba",
    }
)
_ITEM_FIELDS = frozenset(
    {
        "extractor_key",
        "id",
        "webpage_url",
        "title",
        "live_status",
        "section",
        "playlist_index",
        "upload_date",
        "duration",
        "channel_id",
        "uploader_id",
    }
)
_SCHEMA = """
CREATE TABLE media (
    item_key TEXT PRIMARY KEY,
    extractor TEXT NOT NULL,
    media_id TEXT NOT NULL,
    item_json TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
CREATE TABLE scans (
    id TEXT PRIMARY KEY,
    observed_at TEXT NOT NULL,
    source_id TEXT,
    origin TEXT NOT NULL,
    complete INTEGER NOT NULL,
    item_count INTEGER NOT NULL
);
CREATE TABLE occurrences (
    scan_id TEXT NOT NULL REFERENCES scans(id),
    position INTEGER NOT NULL,
    item_key TEXT NOT NULL REFERENCES media(item_key),
    playlist_index INTEGER,
    section TEXT,
    PRIMARY KEY(scan_id, position)
);
CREATE INDEX occurrence_item ON occurrences(item_key);
CREATE TABLE acquisitions (
    item_key TEXT NOT NULL REFERENCES media(item_key),
    recipe TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    local_state TEXT NOT NULL DEFAULT 'unknown',
    output_stem TEXT NOT NULL,
    error_category TEXT,
    error_message TEXT,
    engine_version TEXT,
    acquired_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(item_key, recipe),
    UNIQUE(recipe, output_stem)
);
CREATE TABLE artifacts (
    item_key TEXT NOT NULL,
    recipe TEXT NOT NULL,
    path TEXT NOT NULL,
    role TEXT NOT NULL,
    required INTEGER NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT,
    verification TEXT NOT NULL DEFAULT 'present',
    hash_state TEXT NOT NULL DEFAULT 'unchecked',
    probe_state TEXT NOT NULL DEFAULT 'unchecked',
    PRIMARY KEY(item_key, recipe, path),
    FOREIGN KEY(item_key, recipe) REFERENCES acquisitions(item_key, recipe)
);
CREATE TABLE attempts (
    id TEXT PRIMARY KEY,
    item_key TEXT NOT NULL,
    recipe TEXT NOT NULL,
    run_id TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    error_category TEXT,
    error_message TEXT,
    engine_version TEXT,
    FOREIGN KEY(item_key, recipe) REFERENCES acquisitions(item_key, recipe)
);
CREATE TABLE exclusions (
    item_key TEXT PRIMARY KEY REFERENCES media(item_key),
    reason TEXT NOT NULL,
    excluded_at TEXT NOT NULL
);
CREATE TABLE legacy_ledger (
    item_key TEXT PRIMARY KEY,
    extractor TEXT NOT NULL,
    media_id TEXT NOT NULL
);
CREATE TABLE runs (
    id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    summary_json TEXT
);
PRAGMA user_version = 1;
"""


class ArchiveError(YTPError):
    """An archive could not be used without risking its existing state."""


def _validate_manifest(manifest: Any) -> dict[str, Any]:
    """Reject unusable saved intent before any workflow can mutate the archive."""
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
        raise ArchiveError("Unsupported archive manifest schema; use a compatible YTP version")
    for field in ("archive_id", "source_url", "recipe"):
        if not isinstance(manifest.get(field), str) or not manifest[field]:
            raise ArchiveError(f"Archive manifest {field} must be a nonempty string")
    source_kind = manifest.get("source_kind")
    if not isinstance(source_kind, str) or source_kind not in {
        "auto",
        "video",
        "playlist",
        "channel",
        "section",
    }:
        raise ArchiveError("Archive manifest source_kind is invalid")
    if manifest.get("source_id") is not None and not isinstance(manifest["source_id"], str):
        raise ArchiveError("Archive manifest source_id must be a string or null")
    if manifest.get("auth_profile") is not None and (
        not isinstance(manifest["auth_profile"], str) or not manifest["auth_profile"]
    ):
        raise ArchiveError("Archive manifest auth_profile must be a nonempty string or null")
    if "pending_adoption" in manifest and not isinstance(manifest["pending_adoption"], bool):
        raise ArchiveError("Archive manifest pending_adoption must be a boolean")
    for field in ("source_aliases", "adoption_item_keys"):
        value = manifest.get(field)
        if (
            field in manifest
            and not (field == "adoption_item_keys" and value is None)
            and (
                not isinstance(value, list)
                or not all(isinstance(item, str) and item for item in value)
            )
        ):
            raise ArchiveError(f"Archive manifest {field} must be a list of nonempty strings")
    if "recipe_options" in manifest:
        options = manifest["recipe_options"]
        if not isinstance(options, dict) or not all(
            isinstance(recipe, str)
            and recipe
            and isinstance(arguments, list)
            and all(isinstance(argument, str) for argument in arguments)
            for recipe, arguments in options.items()
        ):
            raise ArchiveError("Archive manifest recipe_options must map recipes to argument lists")
    if "variants" in manifest and not isinstance(manifest["variants"], dict):
        raise ArchiveError("Archive manifest variants must be an object")
    return manifest


@dataclass(frozen=True)
class AdoptionLedger:
    """A completely read ledger, prepared before an application creates state."""

    entries: tuple[tuple[str, str, str], ...]
    invalid: int = 0

    @classmethod
    def read(cls, path: Path | str) -> AdoptionLedger:
        ledger_path = Path(path).expanduser()
        entries: list[tuple[str, str, str]] = []
        invalid = 0
        try:
            ledger_path = ledger_path.resolve()
            if not ledger_path.is_file():
                raise OSError("Adoption ledger is not a regular file")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
            descriptor = os.open(ledger_path, flags)
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise OSError("Adoption ledger is not a regular file")
                with os.fdopen(descriptor, encoding="utf-8-sig", closefd=False) as stream:
                    for line in stream:
                        line = line.strip()
                        if not line:
                            continue
                        parts = line.split(maxsplit=1)
                        if len(parts) != 2 or not parts[0] or not parts[1]:
                            invalid += 1
                            continue
                        extractor, media_id = parts[0].lower(), parts[1]
                        entries.append((f"{extractor}:{media_id}", extractor, media_id))
            finally:
                os.close(descriptor)
        except (OSError, UnicodeError) as exc:
            raise ArchiveError(f"Cannot read adoption ledger: {ledger_path}") from exc
        return cls(tuple(entries), invalid)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def recipe_base(recipe: str) -> str:
    """Return the behavior label while retaining the complete variant in state."""
    return recipe.partition("@")[0]


def item_key(item: dict[str, Any]) -> str:
    """A media identity is independent of its source, title, or section."""
    extractor = str(item.get("extractor_key") or item.get("ie_key") or "generic").lower()
    media_id = str(item.get("id") or "")
    if not media_id or len(media_id) > 2048 or len(extractor) > 256:
        raise ArchiveError("Discovered item has no usable extractor/media identity")
    if extractor == "generic":
        url = item.get("webpage_url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ArchiveError("Generic media needs its webpage URL for an unambiguous identity")
        return f"{extractor}:{media_id}:{hashlib.sha256(url.encode()).hexdigest()[:32]}"
    return f"{extractor}:{media_id}"


def _clean_item(item: dict[str, Any]) -> dict[str, Any]:
    clean = {key: value for key, value in item.items() if key in _ITEM_FIELDS}
    clean["extractor_key"] = str(item.get("extractor_key") or item.get("ie_key") or "generic")
    clean["id"] = str(item.get("id") or "")
    item_key(clean)
    return clean


def _has_video_evidence(info: dict[str, Any]) -> bool:
    """Recognize known video sources without claiming to probe the local media."""
    if str(info.get("extractor_key") or info.get("ie_key") or "").lower() == "youtube":
        return True
    candidates = [info]
    for field in ("formats", "requested_formats", "requested_downloads"):
        formats = info.get(field)
        if isinstance(formats, list):
            candidates.extend(format for format in formats if isinstance(format, dict))
    return any(
        isinstance(format.get("vcodec"), str)
        and format["vcodec"].lower() not in {"", "none", "unknown"}
        for format in candidates
    )


def _has_audio_only_evidence(info: dict[str, Any], path: Path) -> bool:
    extension = path.suffix.lower()
    if extension in AUDIO_EXTENSIONS and extension != ".ogg":
        return True
    if info.get("vcodec") == "none":
        # A sidecar for an audio WebM/MP4 does not establish video completion.
        # Its format fields do not describe a different container with the same stem.
        described_extension = info.get("ext")
        return not described_extension or extension == f".{described_extension}".lower()
    return False


def _component(text: str, limit: int = 80) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", text).strip(" .")
    text = text.encode("utf-8")[:limit].decode("utf-8", errors="ignore").rstrip(" .")
    return text or "untitled"


def _default_stem(item: dict[str, Any], recipe: str) -> str:
    key = item_key(item)
    published = upload_date(item)
    year = published[:4] if published else "undated"
    date_prefix = f"{published} - " if published else ""
    title = _component(str(item.get("title") or item["id"]))
    identity = _component(str(item["id"]), 48)
    digest = hashlib.sha256(key.encode()).hexdigest()[:8]
    prefix = "" if recipe == "original" else f"{_component(recipe, 40)}/"
    return f"{prefix}{year}/{date_prefix}{title} [{identity}-{digest}]"


def upload_date(item: dict[str, Any]) -> str | None:
    """Use an actual source upload date, never a capture date or partial guess."""
    value = item.get("upload_date")
    if not isinstance(value, str) or not re.fullmatch(r"\d{8}", value, flags=re.ASCII):
        return None
    try:
        return datetime.strptime(value, "%Y%m%d").date().isoformat()
    except ValueError:
        return None


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class Archive:
    """An archive rooted in an existing, explicitly marked directory."""

    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser().resolve()
        self.meta = self.root / ".ytp"
        self.manifest_path = self.meta / "archive.json"
        self.database_path = self.meta / "state.sqlite3"
        self._lock_depth = 0
        self._active_run: str | None = None
        if not self.root.is_dir() or not self.manifest_path.is_file():
            raise ArchiveError(f"No YTP archive at {self.root}; check the path or mounted drive")
        if (
            self.meta.is_symlink()
            or self.manifest_path.is_symlink()
            or self.database_path.is_symlink()
        ):
            raise ArchiveError("Archive state files must not be symbolic links")
        try:
            self.manifest: dict[str, Any] = json.loads(self.manifest_path.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            raise ArchiveError(f"Cannot read archive manifest: {exc}") from exc
        _validate_manifest(self.manifest)
        if not self.database_path.is_file():
            raise ArchiveError(
                "Archive state database is missing; existing files were left unchanged"
            )
        with self._connection() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise ArchiveError("Unsupported archive database schema")

    @classmethod
    def open(cls, root: Path | str) -> Archive:
        return cls(root)

    @classmethod
    def create(
        cls,
        root: Path | str,
        source_url: str,
        source_kind: str = "auto",
        recipe: str = "original",
        source_id: str | None = None,
        *,
        pending_adoption: bool = False,
        auth_profile: str | None = None,
        recipe_options: tuple[str, ...] | None = None,
        adoption_item_keys: set[str] | None = None,
    ) -> Archive:
        root = Path(root).expanduser().resolve()
        if (
            not isinstance(source_url, str)
            or not source_url
            or not isinstance(recipe, str)
            or not recipe
        ):
            raise ArchiveError("An archive requires a source URL and recipe")
        if not isinstance(pending_adoption, bool):
            raise ArchiveError("Pending adoption must be a boolean")
        if auth_profile is not None and (not isinstance(auth_profile, str) or not auth_profile):
            raise ArchiveError("An authentication profile must be a nonempty name")
        if recipe_options is not None and (
            not isinstance(recipe_options, tuple)
            or not all(isinstance(option, str) for option in recipe_options)
        ):
            raise ArchiveError("Initial recipe options must be a tuple of strings")
        if adoption_item_keys is not None and (
            not isinstance(adoption_item_keys, set)
            or not all(isinstance(key, str) and key for key in adoption_item_keys)
        ):
            raise ArchiveError("Initial adoption identities must be a set of nonempty strings")
        manifest: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "archive_id": str(uuid.uuid4()),
            "created_at": _now(),
            "source_url": source_url,
            "source_kind": source_kind,
            "source_id": source_id,
            "recipe": recipe,
            "layout": "year",
        }
        if pending_adoption:
            manifest["pending_adoption"] = True
        if adoption_item_keys is not None:
            manifest["adoption_item_keys"] = sorted(adoption_item_keys)
        if auth_profile is not None:
            manifest["auth_profile"] = auth_profile
        if recipe_options is not None:
            manifest["recipe_options"] = {recipe_base(recipe): list(recipe_options)}
        _validate_manifest(manifest)
        marker = root / ".ytp" / "archive.json"
        if marker.exists():
            archive = cls(root)
            if source_url != archive.manifest["source_url"]:
                raise ArchiveError("This directory already belongs to a different source")
            if recipe != archive.manifest["recipe"]:
                raise ArchiveError("This archive already has a different default recipe")
            return archive
        root.mkdir(parents=True, exist_ok=True)
        meta = root / ".ytp"
        if meta.exists():
            raise ArchiveError(
                "Unfinished or unrecognized .ytp directory; refusing to overwrite it"
            )
        meta.mkdir()
        with FileLock(meta / "archive.lock"):
            try:
                with closing(sqlite3.connect(meta / "state.sqlite3")) as db, db:
                    db.execute("PRAGMA journal_mode=DELETE")
                    db.execute("PRAGMA synchronous=FULL")
                    db.executescript(_SCHEMA)
            except sqlite3.DatabaseError as exc:
                raise ArchiveError("Cannot initialize the archive database") from exc
            # The first recognizable marker includes the intent needed to resume
            # an interruption before adoption or the first acquisition begins.
            atomic_json(marker, manifest)
        return cls(root)

    @contextmanager
    def lock(self) -> Generator[Archive]:
        """Serialize a whole workflow; nested methods use the same held lock."""
        if self._lock_depth:
            self._lock_depth += 1
            try:
                yield self
            finally:
                self._lock_depth -= 1
            return
        self._validate_state_paths()
        with FileLock(self.meta / "archive.lock"):
            self._refresh_manifest()
            self._lock_depth = 1
            try:
                yield self
            finally:
                self._lock_depth = 0

    def _refresh_manifest(self) -> None:
        self._validate_state_paths()
        try:
            current = json.loads(self.manifest_path.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            raise ArchiveError("Cannot refresh the archive manifest") from exc
        _validate_manifest(current)
        if current.get("archive_id") != self.manifest["archive_id"]:
            raise ArchiveError("Archive identity changed after it was opened")
        self.manifest = current

    @contextmanager
    def _connection(self, *, write: bool = False) -> Generator[sqlite3.Connection]:
        self._validate_state_paths()
        uri = self.database_path.as_uri() + ("?mode=rw" if write else "?mode=ro")
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
                try:
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA synchronous=FULL")
                    yield db
                    if write:
                        db.commit()
                except BaseException:
                    if write:
                        # Retain the original failure if even rollback is unavailable.
                        with suppress(sqlite3.DatabaseError):
                            db.rollback()
                    raise
        except sqlite3.DatabaseError as exc:
            raise ArchiveError(
                "Cannot access the archive database; check its integrity and access permissions"
            ) from exc

    def _validate_state_paths(self) -> None:
        if not self.manifest_path.is_file() or not self.database_path.is_file():
            raise ArchiveError("Archive state disappeared; check the path or mounted drive")
        for path in (self.meta, self.manifest_path, self.database_path, self.meta / "archive.lock"):
            if path.is_symlink() or not path.resolve().is_relative_to(self.root):
                raise ArchiveError(
                    "Archive state paths must not be symbolic links or escape its root"
                )

    def _relative(self, path: Path | str) -> str:
        candidate = Path(path)
        candidate = candidate if candidate.is_absolute() else self.root / candidate
        try:
            relative = candidate.resolve().relative_to(self.root)
        except (OSError, ValueError) as exc:
            raise ArchiveError("Artifact path escapes the archive") from exc
        if not relative.parts or relative.parts[0] == ".ytp":
            raise ArchiveError("An archive artifact cannot replace archive state")
        return relative.as_posix()

    def _belongs_to_nested_archive(self, directory: Path) -> bool:
        return any(
            (parent / ".ytp" / "archive.json").exists()
            for parent in (directory, *directory.parents)
            if parent != self.root and parent.is_relative_to(self.root)
        )

    def _file_state(self, path: str) -> tuple[str, int]:
        try:
            relative = self._relative(path)
            file = self.root / relative
            if not file.is_file():
                return "missing", 0
            size = file.stat().st_size
            return ("present" if size else "empty"), size
        except ArchiveError:
            return "outside_archive", 0
        except OSError:
            return "unreadable", 0

    def _validate_observation_identity(self, db: sqlite3.Connection, source_id: str | None) -> None:
        previous = self.manifest.get("source_id")
        if source_id and previous and source_id != previous:
            raise ArchiveError("Source identity changed; refusing to mix different sources")
        known = db.execute(
            "SELECT source_id FROM scans WHERE source_id IS NOT NULL AND origin='remote' LIMIT 1"
        ).fetchone()
        if source_id and known and source_id != known[0]:
            raise ArchiveError("Source identity changed; refusing to mix different sources")

    def record_discovery(
        self,
        items: list[dict[str, Any]],
        *,
        complete: bool,
        source_id: str | None = None,
        origin: str = "remote",
    ) -> dict[str, Any]:
        """Persist every occurrence, including repeated entries in a playlist.

        ``complete`` describes this enumeration only. Unseen items are retained;
        this flag never proves deletion or global remote completeness.
        """
        cleaned = [_clean_item(item) for item in items]
        scan_id, observed_at = str(uuid.uuid4()), _now()
        with self.lock():
            previous = self.manifest.get("source_id")
            with self._connection(write=True) as db:
                self._validate_observation_identity(db, source_id)
                db.execute(
                    "INSERT INTO scans VALUES (?, ?, ?, ?, ?, ?)",
                    (scan_id, observed_at, source_id, origin, int(complete), len(cleaned)),
                )
                for position, item in enumerate(cleaned, 1):
                    key = item_key(item)
                    db.execute(
                        "INSERT INTO media VALUES (?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(item_key) DO UPDATE SET item_json=excluded.item_json, "
                        "last_seen=excluded.last_seen",
                        (
                            key,
                            item["extractor_key"].lower(),
                            item["id"],
                            json.dumps(item),
                            observed_at,
                            observed_at,
                        ),
                    )
                    db.execute(
                        "INSERT INTO occurrences VALUES (?, ?, ?, ?, ?)",
                        (scan_id, position, key, item.get("playlist_index"), item.get("section")),
                    )
            if source_id and not previous:
                self.manifest["source_id"] = source_id
                atomic_json(self.manifest_path, self.manifest)
        return {
            "scan_id": scan_id,
            "count": len(cleaned),
            "unique": len({item_key(item) for item in cleaned}),
            "complete": complete,
        }

    def _ensure_acquisition(
        self,
        db: sqlite3.Connection,
        item: dict[str, Any],
        recipe: str,
    ) -> sqlite3.Row:
        key = item_key(item)
        stem = self._relative(item.get("output_stem") or _default_stem(item, recipe))
        db.execute(
            "INSERT INTO acquisitions(item_key, recipe, output_stem, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(item_key, recipe) DO NOTHING",
            (key, recipe, stem, _now()),
        )
        row = db.execute(
            "SELECT * FROM acquisitions WHERE item_key=? AND recipe=?", (key, recipe)
        ).fetchone()
        assert row is not None
        return row

    def _required_findings(
        self, db: sqlite3.Connection, key: str, recipe: str
    ) -> list[dict[str, Any]]:
        artifacts = db.execute(
            "SELECT path,size,verification,hash_state,probe_state FROM artifacts "
            "WHERE item_key=? AND recipe=? AND required=1 ORDER BY path",
            (key, recipe),
        ).fetchall()
        invalid = {
            "hash_mismatch",
            "probe_failed",
            "outside_archive",
            "empty",
            "missing",
            "unreadable",
            "size_mismatch",
        }
        findings = []
        for row in artifacts:
            presence, size = self._file_state(row["path"])
            problems = []
            if presence != "present":
                problems.append(presence)
            elif size != row["size"]:
                problems.append("size_mismatch")
            if row["hash_state"] == "mismatch":
                problems.append("hash_mismatch")
            if row["probe_state"] == "failed":
                problems.append("probe_failed")
            if row["verification"] in invalid:
                problems.append(row["verification"])
            findings.append(
                {
                    "path": row["path"],
                    "state": problems[0] if problems else "present",
                    "problems": list(dict.fromkeys(problems)),
                    "expected_size": row["size"],
                    "observed_size": size,
                }
            )
        return findings

    def _required_present(self, db: sqlite3.Connection, key: str, recipe: str) -> bool:
        findings = self._required_findings(db, key, recipe)
        return bool(findings) and not any(finding["problems"] for finding in findings)

    def bind_destination(self, item: dict[str, Any], recipe: str) -> dict[str, Any]:
        """Bind a new destination after metadata resolution; retain every existing one.

        A read-only plan's provisional stem is deliberately ignored. The row is
        durable before the downloader starts, including when that first attempt
        is interrupted or produces only partial files.
        """
        with self.lock(), self._connection(write=True) as db:
            naming = {key: value for key, value in item.items() if key != "output_stem"}
            row = self._ensure_acquisition(db, naming, recipe)
            return {**item, "output_stem": row["output_stem"], "output_bound": True}

    def record_item_metadata(self, item: dict[str, Any]) -> None:
        """Retain a newer per-item observation without inventing another enumeration."""
        cleaned = _clean_item(item)
        with self.lock(), self._connection(write=True) as db:
            cursor = db.execute(
                "UPDATE media SET item_json=?,last_seen=? WHERE item_key=?",
                (json.dumps(cleaned), _now(), item_key(cleaned)),
            )
            if cursor.rowcount != 1:
                raise ArchiveError("Cannot update metadata for an unknown archive item")

    def plan(
        self,
        recipe: str | None = None,
        *,
        retry: bool = False,
        repair: bool = False,
        persist: bool = True,
        include_interrupted: bool = False,
        observed_items: list[dict[str, Any]] | None = None,
        observed_source_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Select work and persist stable destinations before any downloader runs.

        Deleted files are not silently downloaded again: restoring a completed
        acquisition requires ``repair=True``. Failed attempts require ``retry``.
        Read-only previews can include running rows as interrupted work after
        taking the archive lock, without rewriting their history or repair journals.
        """
        if include_interrupted and persist:
            raise ArchiveError("Including interrupted work requires a read-only plan")
        if observed_items is not None and persist:
            raise ArchiveError("Projecting fresh observations requires a read-only plan")
        recipe = recipe or self.manifest["recipe"]
        planned = []
        with (
            self.lock()
            if persist or include_interrupted or observed_items is not None
            else nullcontext(),
            self._connection(write=persist) as db,
        ):
            media = [
                dict(row)
                for row in db.execute(
                    "SELECT item_key,item_json,first_seen FROM media "
                    "WHERE item_key NOT IN (SELECT item_key FROM exclusions) "
                    "ORDER BY first_seen, item_key"
                )
            ]
            if observed_items is not None:
                self._validate_observation_identity(db, observed_source_id)
                observed = {}
                for item in observed_items:
                    cleaned = _clean_item(item)
                    observed[item_key(cleaned)] = cleaned
                excluded = {row[0] for row in db.execute("SELECT item_key FROM exclusions")}
                for row in media:
                    fresh = observed.pop(row["item_key"], None)
                    if fresh is not None:
                        row["item_json"] = json.dumps(fresh)
                observed_at = _now()
                media.extend(
                    {"item_key": key, "item_json": json.dumps(item), "first_seen": observed_at}
                    for key, item in observed.items()
                    if key not in excluded
                )
                media.sort(key=lambda row: (row["first_seen"], row["item_key"]))
            for row in media:
                item = json.loads(row["item_json"])
                # Deferral belongs to the observation, independently of whether
                # an acquisition has a bound filename. A live item must not
                # occupy a limited acquisition slot ahead of ready work.
                if item.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
                    continue
                if persist:
                    acquisition = self._ensure_acquisition(db, item, recipe)
                    output_bound = True
                else:
                    acquisition = db.execute(
                        "SELECT * FROM acquisitions WHERE item_key=? AND recipe=?",
                        (row["item_key"], recipe),
                    ).fetchone()
                    output_bound = acquisition is not None
                    if acquisition is None:
                        acquisition = {
                            "status": "pending",
                            "output_stem": _default_stem(item, recipe),
                            "acquired_at": None,
                        }
                state = acquisition["status"]
                if include_interrupted and state == "running":
                    state = "pending"
                repair_needed = bool(acquisition["acquired_at"]) and not self._required_present(
                    db, row["item_key"], recipe
                )
                if state in {"running", "repairing", "policy_excluded"}:
                    continue
                if state in {"complete", "metadata_complete"}:
                    if not repair or self._required_present(db, row["item_key"], recipe):
                        continue
                elif state == "failed" and not retry and not (repair and repair_needed):
                    continue
                elif state == "failed" and repair_needed and not repair:
                    continue
                elif state == "deferred" and item.get("live_status") in {
                    "is_live",
                    "is_upcoming",
                    "post_live",
                }:
                    continue
                item.update(
                    item_key=row["item_key"],
                    output_stem=acquisition["output_stem"],
                    recipe=recipe,
                    repair_needed=repair_needed,
                    output_bound=output_bound,
                )
                planned.append(item)
        return planned

    def mark_started(self, item: dict[str, Any], recipe: str | None = None) -> str:
        recipe = recipe or self.manifest["recipe"]
        key, attempt_id, now = item_key(item), str(uuid.uuid4()), _now()
        with self.lock(), self._connection(write=True) as db:
            self._ensure_acquisition(db, item, recipe)
            if db.execute(
                "SELECT 1 FROM attempts WHERE item_key=? AND recipe=? AND status='running'",
                (key, recipe),
            ).fetchone():
                raise ArchiveError(
                    "This item already has a running attempt; recover it before retrying"
                )
            db.execute(
                "UPDATE acquisitions SET status='running', updated_at=? "
                "WHERE item_key=? AND recipe=?",
                (now, key, recipe),
            )
            db.execute(
                "INSERT INTO attempts(id,item_key,recipe,run_id,started_at,status) "
                "VALUES(?,?,?,?,?,'running')",
                (attempt_id, key, recipe, self._active_run, now),
            )
        return attempt_id

    def record_result(
        self, item: dict[str, Any], recipe: str, result: dict[str, Any]
    ) -> dict[str, Any]:
        key, now = item_key(item), _now()
        base_recipe = recipe_base(recipe)
        state = result.get("status", "failed")
        if state == "metadata":
            state = "complete" if base_recipe == "metadata" else "failed"
        state = (
            "complete"
            if state in {"success", "complete", "downloaded", "metadata_complete"}
            else state
        )
        state = "pending" if state in {"interrupted", "cancelled"} else state
        if state not in {"complete", "failed", "pending", "deferred", "policy_excluded"}:
            state = "failed"
        artifacts = []
        category, message = result.get("error_category"), result.get("error_message")
        reported = result.get("item")
        if (
            state in {"complete", "policy_excluded"}
            and isinstance(reported, dict)
            and reported.get("id")
        ):
            if item_key(reported) != key:
                state, category, message = (
                    "failed",
                    "identity_mismatch",
                    "Reported media identity differs from the planned item",
                )
        if state == "complete":
            for artifact in result.get("artifacts", []):
                artifact = {"path": artifact} if isinstance(artifact, (str, Path)) else artifact
                relative = self._relative(artifact["path"])
                role = artifact.get("role") or (
                    "media" if Path(relative).suffix.lower() in MEDIA_EXTENSIONS else "metadata"
                )
                required = bool(
                    artifact.get(
                        "required",
                        role == "media"
                        if base_recipe != "metadata"
                        else role in {"metadata", "infojson"} and relative.endswith(".info.json"),
                    )
                )
                local_state, size = self._file_state(relative)
                if local_state != "present":
                    if required:
                        state, category, message = (
                            "failed",
                            "missing_artifact",
                            f"Expected artifact is {local_state}: {relative}",
                        )
                    continue
                artifacts.append(
                    (
                        relative,
                        role,
                        int(required),
                        size,
                        artifact.get("sha256"),
                        artifact.get("verification", "present"),
                    )
                )
            expected_role = "metadata" if base_recipe == "metadata" else "media"
            expected_roles = {"metadata", "infojson"} if base_recipe == "metadata" else {"media"}
            if not any(a[1] in expected_roles and a[2] for a in artifacts):
                state, category, message = (
                    "failed",
                    "missing_artifact",
                    f"No verified {expected_role} artifact was produced",
                )
            extensions = {
                "mp3": {".mp3"},
                "mkv": {".mkv"},
                "compatible": {".mp4"},
                "audio": AUDIO_EXTENSIONS,
            }.get(base_recipe)
            if (
                state == "complete"
                and extensions
                and any(
                    artifact[1] == "media" and Path(artifact[0]).suffix.lower() not in extensions
                    for artifact in artifacts
                )
            ):
                state, category, message = (
                    "failed",
                    "recipe_mismatch",
                    "The local media does not match this recipe's format",
                )
            if state == "complete" and base_recipe == "metadata":
                valid_info = False
                for artifact in artifacts:
                    if artifact[0].endswith(".info.json"):
                        try:
                            valid_info = isinstance(
                                json.loads((self.root / artifact[0]).read_text("utf-8")), dict
                            )
                        except OSError, ValueError, UnicodeError:
                            pass
                        if valid_info:
                            break
                if not valid_info:
                    state, category, message = (
                        "failed",
                        "missing_artifact",
                        "No valid information JSON was produced",
                    )
                else:
                    state = "metadata_complete"
        with self.lock(), self._connection(write=True) as db:
            self._ensure_acquisition(db, item, recipe)
            if state in {"complete", "metadata_complete"}:
                db.execute("DELETE FROM artifacts WHERE item_key=? AND recipe=?", (key, recipe))
                db.executemany(
                    "INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?,?,?)",
                    [
                        (
                            key,
                            recipe,
                            *artifact,
                            "baseline" if artifact[4] else "unchecked",
                            "unchecked",
                        )
                        for artifact in artifacts
                    ],
                )
            local = "present" if self._required_present(db, key, recipe) else "unknown"
            db.execute(
                "UPDATE acquisitions SET status=?, local_state=?, "
                "error_category=?, error_message=?, engine_version=?, "
                "acquired_at=CASE WHEN ? IN ('complete','metadata_complete') "
                "THEN ? ELSE acquired_at END, "
                "updated_at=? WHERE item_key=? AND recipe=?",
                (
                    state,
                    local,
                    category,
                    redact(str(message))[:4096] if message else None,
                    result.get("engine_version"),
                    state,
                    now,
                    now,
                    key,
                    recipe,
                ),
            )
            db.execute(
                "UPDATE attempts SET status=?,finished_at=?,error_category=?,"
                "error_message=?,engine_version=? "
                "WHERE item_key=? AND recipe=? AND status='running'",
                (
                    state,
                    now,
                    category,
                    redact(str(message))[:4096] if message else None,
                    result.get("engine_version"),
                    key,
                    recipe,
                ),
            )
        return {
            "status": "metadata" if state == "metadata_complete" else state,
            "error_category": category,
            "error_message": redact(str(message)) if message else None,
        }

    def recover_interrupted(self) -> int:
        with self.lock(), self._connection(write=True) as db:
            self._recover_repairs()
            count = db.execute(
                "SELECT COUNT(*) FROM acquisitions WHERE status='running'"
            ).fetchone()[0]
            db.execute(
                "UPDATE acquisitions SET status='pending',updated_at=? WHERE status='running'",
                (_now(),),
            )
            db.execute(
                "UPDATE attempts SET status='interrupted',finished_at=? WHERE status='running'",
                (_now(),),
            )
            db.execute(
                "UPDATE runs SET status='interrupted',finished_at=? WHERE status='running'",
                (_now(),),
            )
        return count

    @staticmethod
    def _repair_literal_path(root: Path, relative: str) -> Path:
        """Use the recorded pathname; never resolve a new alias into a move target."""
        path = Path(relative)
        if path.anchor or not path.parts or ".." in path.parts:
            raise ArchiveError("Invalid relative repair artifact path")
        literal = root
        for part in path.parts:
            literal /= part
            if literal.is_symlink() or literal.is_junction():
                raise ArchiveError("Repair paths must not contain symbolic links or junctions")
        return literal

    def _repair_source(self, relative: str) -> Path:
        if Path(relative).parts[:1] == (".ytp",):
            raise ArchiveError("An archive artifact cannot replace archive state")
        source = self._repair_literal_path(self.root, relative)
        if self._belongs_to_nested_archive(source.parent):
            raise ArchiveError("Cannot repair an artifact owned by a nested archive")
        return source

    def _repair_destination(self, repair_id: str, relative: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", repair_id):
            raise ArchiveError("Invalid repair journal identity")
        source = self._repair_source(relative).relative_to(self.root)
        return self._repair_literal_path(
            self.meta, (Path("quarantine") / repair_id / source).as_posix()
        )

    def _repair_move_paths(self, repair_id: str, relative: str) -> tuple[Path, Path]:
        source = self._repair_source(relative)
        destination = self._repair_destination(repair_id, relative)
        if source.exists():
            if not source.is_file():
                raise ArchiveError("A repair artifact is no longer a regular file")
            if destination.exists():
                raise ArchiveError(
                    "Both original and quarantine file exist; refusing to overwrite either"
                )
        elif not destination.is_file():
            raise ArchiveError("A repair artifact is missing from both original and quarantine")
        return source, destination

    @staticmethod
    def _shared_repair_paths(db: sqlite3.Connection, key: str, recipe: str) -> set[str]:
        return {
            row[0]
            for row in db.execute(
                "SELECT DISTINCT artifact.path FROM artifacts AS artifact "
                "JOIN artifacts AS other ON other.path=artifact.path "
                "JOIN acquisitions AS owner "
                "ON owner.item_key=other.item_key AND owner.recipe=other.recipe "
                "WHERE artifact.item_key=? AND artifact.recipe=? "
                "AND (other.item_key<>? OR other.recipe<>?) AND owner.acquired_at IS NOT NULL",
                (key, recipe, key, recipe),
            )
        }

    def _unfinished_isolated_repair(self, journal_path: Path, journal: dict[str, Any]) -> bool:
        if journal.get("phase") != "committed" or not isinstance(journal.get("output_stem"), str):
            return False
        with self._connection() as db:
            row = db.execute(
                "SELECT output_stem,acquired_at FROM acquisitions WHERE item_key=? AND recipe=?",
                (journal["item_key"], journal["recipe"]),
            ).fetchone()
        if row is None or journal["output_stem"] != row["output_stem"]:
            return False
        if not isinstance(journal.get("started_at"), str):
            raise ArchiveError("Repair journal has an invalid start time")
        if row["acquired_at"] and row["acquired_at"] > journal["started_at"]:
            return False
        return self._validate_repair(journal_path, journal, include_committed=True)

    def _validate_repair(
        self, journal_path: Path, journal: dict[str, Any], *, include_committed: bool = False
    ) -> bool:
        """Preflight a journal without moving files or changing durable state.

        Sharing discovered after an interrupted older repair also gets an
        independent destination. Any shared bytes already quarantined by that
        repair stay there; recovery never moves a replacement over them.
        """
        if journal.get("schema_version") != 1:
            raise ArchiveError("Unsupported repair journal schema")
        if journal.get("archive_id") != self.manifest["archive_id"]:
            raise ArchiveError("Repair journal belongs to a different archive")
        if journal_path.stem != journal.get("repair_id"):
            raise ArchiveError("Repair journal filename does not match its identity")
        if not re.fullmatch(r"[0-9a-f]{32}", journal["repair_id"]):
            raise ArchiveError("Invalid repair journal identity")
        for field in ("item_key", "recipe", "started_at"):
            if not isinstance(journal.get(field), str) or not journal[field]:
                raise ArchiveError(f"Repair journal has an invalid {field}")
        committed = journal.get("phase") == "committed"
        isolation_fields = {"previous_output_stem", "output_stem", "preserved_paths"}
        if committed and not include_committed:
            if isolation_fields.intersection(journal):
                if not isolation_fields.issubset(journal):
                    raise ArchiveError("Repair journal has incomplete output isolation")
                if not isinstance(journal["output_stem"], str) or not journal["output_stem"]:
                    raise ArchiveError("Repair journal has an invalid output stem")
                self._unfinished_isolated_repair(journal_path, journal)
            return False
        if not committed and journal.get("phase") not in {"prepared", "quarantined"}:
            raise ArchiveError("Unknown repair journal phase")
        with self._connection() as db:
            row = db.execute(
                "SELECT acquired_at,output_stem FROM acquisitions WHERE item_key=? AND recipe=?",
                (journal["item_key"], journal["recipe"]),
            ).fetchone()
            if row is None:
                raise ArchiveError("Repair journal refers to an unknown acquisition")
            if row and row["acquired_at"] and row["acquired_at"] > journal["started_at"]:
                return False
            recorded = {
                artifact["path"]
                for artifact in db.execute(
                    "SELECT path FROM artifacts WHERE item_key=? AND recipe=?",
                    (journal["item_key"], journal["recipe"]),
                )
            }
            paths = journal["paths"]
            if (
                not isinstance(paths, list)
                or not all(isinstance(path, str) and path in recorded for path in paths)
                or len(paths) != len(set(paths))
            ):
                raise ArchiveError("Repair journal contains unrecorded or duplicate artifact paths")
            shared = self._shared_repair_paths(db, journal["item_key"], journal["recipe"])
            isolated = bool(isolation_fields.intersection(journal))
            if isolated:
                if not isolation_fields.issubset(journal):
                    raise ArchiveError("Repair journal has incomplete output isolation")
                preserved = journal["preserved_paths"]
                if (
                    not isinstance(preserved, list)
                    or not all(isinstance(path, str) and path in recorded for path in preserved)
                    or len(preserved) != len(set(preserved))
                    or set(preserved).intersection(paths)
                ):
                    raise ArchiveError("Repair journal contains invalid preserved artifact paths")
                previous = journal["previous_output_stem"]
                if not isinstance(previous, str) or not previous:
                    raise ArchiveError("Repair journal has an invalid previous output stem")
            elif shared:
                previous = row["output_stem"]
                journal.update(
                    previous_output_stem=previous,
                    output_stem=f"repaired/{journal['repair_id']}/{Path(previous).name}",
                    preserved_paths=[],
                )
                isolated = True
            if isolated:
                expected = f"repaired/{journal['repair_id']}/{Path(previous).name}"
                if journal["output_stem"] != expected or row["output_stem"] not in {
                    previous,
                    expected,
                }:
                    raise ArchiveError("Repair journal output stem does not match its acquisition")
                output = self._repair_source(expected)
                if output.parent.exists() and not output.parent.is_dir():
                    raise ArchiveError("Repair output directory is not a directory")
                other = db.execute(
                    "SELECT 1 FROM acquisitions WHERE output_stem=? AND (item_key<>? OR recipe<>?)",
                    (expected, journal["item_key"], journal["recipe"]),
                ).fetchone()
                if other:
                    raise ArchiveError("Repair output stem belongs to another acquisition")
                journal["preserved_paths"] = sorted(set(journal["preserved_paths"]) | shared)
                journal["paths"] = paths = [
                    path for path in paths if path not in journal["preserved_paths"]
                ]
            # Reject every changed boundary before moving even the first artifact.
            # Repeat the checks at each move when resuming an interrupted journal.
            if not committed:
                for relative in paths:
                    self._repair_move_paths(journal["repair_id"], relative)
        return True

    def _resume_repair(self, journal_path: Path, journal: dict[str, Any]) -> None:
        if not self._validate_repair(journal_path, journal):
            if journal["phase"] != "committed":
                journal["phase"] = "committed"
                atomic_json(journal_path, journal)
            return
        # Publish a newly isolated destination before moving any exclusive file.
        # Older journals are upgraded here after all recovery journals validate.
        if "output_stem" in journal:
            atomic_json(journal_path, journal)
        with self._connection(write=True) as db:
            db.execute(
                "UPDATE acquisitions SET status='repairing',local_state='damaged',updated_at=? "
                "WHERE item_key=? AND recipe=?",
                (_now(), journal["item_key"], journal["recipe"]),
            )
        for relative in journal["paths"]:
            source, destination = self._repair_move_paths(journal["repair_id"], relative)
            if source.exists():
                destination.parent.mkdir(parents=True, exist_ok=True)
                source, destination = self._repair_move_paths(journal["repair_id"], relative)
                os.replace(source, destination)
                if os.name != "nt":
                    for directory in (source.parent, destination.parent):
                        descriptor = os.open(directory, os.O_RDONLY)
                        try:
                            os.fsync(descriptor)
                        finally:
                            os.close(descriptor)
        journal["phase"] = "quarantined"
        atomic_json(journal_path, journal)
        with self._connection(write=True) as db:
            db.execute(
                "UPDATE acquisitions SET status='pending',local_state='missing',updated_at=?, "
                "output_stem=COALESCE(?,output_stem) "
                "WHERE item_key=? AND recipe=? AND (acquired_at IS NULL OR acquired_at<=?)",
                (
                    _now(),
                    journal.get("output_stem"),
                    journal["item_key"],
                    journal["recipe"],
                    journal["started_at"],
                ),
            )
        journal["phase"] = "committed"
        atomic_json(journal_path, journal)

    def _repair_journal_paths(self) -> list[Path]:
        if not (self.meta / "repairs").resolve().is_relative_to(self.meta.resolve()):
            raise ArchiveError("Repair journals escape archive state")
        return sorted((self.meta / "repairs").glob("*.json"))

    @staticmethod
    def _read_repair_journal(path: Path) -> dict[str, Any]:
        if path.is_symlink() or path.is_junction():
            raise ArchiveError("Repair journal must not be a symbolic link")
        try:
            if not path.is_file():
                raise ValueError("Repair journal is not a regular file")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
            descriptor = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0))
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise ValueError("Repair journal is not a regular file")
                with os.fdopen(descriptor, "rb", closefd=False) as stream:
                    content = stream.read(_MAX_REPAIR_JOURNAL_BYTES + 1)
            finally:
                os.close(descriptor)
            if len(content) > _MAX_REPAIR_JOURNAL_BYTES:
                raise ValueError("Repair journal is too large to validate")
            journal = json.loads(content)
            if not isinstance(journal, dict):
                raise ValueError("Repair journal is not an object")
            return journal
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise ArchiveError(f"Invalid repair journal: {path.name}") from exc

    def preview_warnings(self) -> list[str]:
        """Identify recovery work whose effects a read-only plan cannot perform."""
        warnings = []
        with self.lock():
            if self.manifest.get("pending_adoption"):
                warnings.append(
                    "Initial adoption is unfinished; resume it before projecting downloads."
                )
            try:
                for path in self._repair_journal_paths():
                    journal = self._read_repair_journal(path)
                    if self._validate_repair(path, journal):
                        warnings.append(
                            "An interrupted repair must finish before downloads can be projected."
                        )
                        break
                else:
                    with self._connection() as db:
                        repairing = db.execute(
                            "SELECT 1 FROM acquisitions WHERE status='repairing' LIMIT 1"
                        ).fetchone()
                    if repairing:
                        warnings.append(
                            "Repair recovery is unfinished; resume it before projecting downloads."
                        )
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                RecursionError,
                ArchiveError,
            ) as error:
                warnings.append(f"Repair recovery needs attention: {redact(str(error))}")
        return warnings

    def _recover_repairs(self) -> list[dict[str, Any]]:
        journals = []
        pending = set()
        for path in self._repair_journal_paths():
            try:
                journal = self._read_repair_journal(path)
                if self._validate_repair(path, journal):
                    acquisition = journal["item_key"], journal["recipe"]
                    if acquisition in pending:
                        raise ArchiveError(
                            "Multiple pending repair journals refer to one acquisition"
                        )
                    pending.add(acquisition)
                journals.append((path, journal))
            except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
                raise ArchiveError(f"Invalid repair journal: {path.name}") from exc
        for path, journal in journals:
            self._resume_repair(path, journal)
        return [journal for _, journal in journals]

    def prepare_repair(self, item: dict[str, Any], recipe: str | None = None) -> dict[str, Any]:
        """Preserve existing artifacts before an explicitly requested repair.

        The intent is durable before the first move. Interrupted moves resume on
        the next mutating run; there is no destructive cleanup or overwrite.
        """
        recipe = recipe or self.manifest["recipe"]
        key = item_key(item)
        with self.lock():
            recovered = self._recover_repairs()
            with self._connection() as db:
                row = db.execute(
                    "SELECT status,output_stem,acquired_at FROM acquisitions "
                    "WHERE item_key=? AND recipe=?",
                    (key, recipe),
                ).fetchone()
                if row is None or self._required_present(db, key, recipe):
                    return {"prepared": False, "quarantined": 0}
                if row["status"] == "running":
                    raise ArchiveError("Cannot prepare a repair while this item is running")
                for journal in recovered:
                    if (
                        journal.get("item_key") != key
                        or journal.get("recipe") != recipe
                        or journal.get("output_stem") != row["output_stem"]
                    ):
                        continue
                    journal_path = self.meta / "repairs" / f"{journal['repair_id']}.json"
                    try:
                        current = self._unfinished_isolated_repair(journal_path, journal)
                    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
                        raise ArchiveError(f"Invalid repair journal: {journal_path.name}") from exc
                    if not current:
                        continue
                    # Preparation may have committed before the download was
                    # interrupted. Reuse its destination and partial files until
                    # a successful replacement advances acquired_at.
                    return {
                        "prepared": True,
                        "repair_id": journal["repair_id"],
                        "quarantined": 0,
                        "quarantine": str(self.meta / "quarantine" / journal["repair_id"]),
                        "output_stem": row["output_stem"],
                    }
                paths = [
                    artifact["path"]
                    for artifact in db.execute(
                        "SELECT path FROM artifacts WHERE item_key=? AND recipe=?", (key, recipe)
                    )
                    if self._repair_source(artifact["path"]).is_file()
                ]
            repair_id = uuid.uuid4().hex
            journal = {
                "schema_version": 1,
                "archive_id": self.manifest["archive_id"],
                "repair_id": repair_id,
                "item_key": key,
                "recipe": recipe,
                "started_at": _now(),
                "phase": "prepared",
                "paths": paths,
            }
            for path in paths:
                self._repair_destination(repair_id, path)
            journal_path = self.meta / "repairs" / f"{repair_id}.json"
            atomic_json(journal_path, journal)
            self._resume_repair(journal_path, journal)
        return {
            "prepared": True,
            "repair_id": repair_id,
            "quarantined": len(journal["paths"]),
            "quarantine": str(self.meta / "quarantine" / repair_id),
            "output_stem": journal.get("output_stem", row["output_stem"]),
        }

    def begin_run(self) -> str:
        run_id = str(uuid.uuid4())
        with self.lock(), self._connection(write=True) as db:
            db.execute(
                "INSERT INTO runs(id,started_at,status) VALUES(?,?,'running')", (run_id, _now())
            )
        self._active_run = run_id
        return run_id

    def end_run(self, run_id: str, status: str, summary: dict[str, Any] | None = None) -> None:
        with self.lock(), self._connection(write=True) as db:
            db.execute(
                "UPDATE runs SET finished_at=?,status=?,summary_json=? WHERE id=?",
                (_now(), status, json.dumps(summary or {}), run_id),
            )
        if self._active_run == run_id:
            self._active_run = None

    def exclude(self, key: str, reason: str = "user") -> None:
        with self.lock(), self._connection(write=True) as db:
            if not db.execute("SELECT 1 FROM media WHERE item_key=?", (key,)).fetchone():
                raise ArchiveError(f"Unknown archive item: {key}")
            db.execute(
                "INSERT INTO exclusions VALUES(?,?,?) "
                "ON CONFLICT(item_key) DO UPDATE SET reason=excluded.reason",
                (key, reason, _now()),
            )

    def restore(self, key: str) -> None:
        with self.lock(), self._connection(write=True) as db:
            if not db.execute("SELECT 1 FROM media WHERE item_key=?", (key,)).fetchone():
                raise ArchiveError(f"Unknown archive item: {key}")
            db.execute("DELETE FROM exclusions WHERE item_key=?", (key,))

    @staticmethod
    def _last_run(db: sqlite3.Connection) -> dict[str, Any] | None:
        fields = (
            "recipe",
            "variant",
            "engine_version",
            "planned",
            "succeeded",
            "failed",
            "deferred",
            "policy_excluded",
            "stopped",
            "recovered",
            "discovery_complete",
        )
        paths = [f"$.{field}" for field in fields] + [
            f"$.preparation_failures[{index}]" for index in range(_PREPARATION_FAILURES_LIMIT)
        ]
        extraction = f"json_extract(summary_json,{','.join('?' for _ in paths)})"
        projected = True
        try:
            # Extract only compact values, even when an interrupted historical
            # run retained a large results array. Never copy that array to Python.
            row = db.execute(
                "SELECT id,started_at,finished_at,status,summary_json IS NOT NULL AS has_summary, "
                "CASE WHEN json_valid(summary_json) THEN "
                "CASE WHEN json_type(summary_json)='object' THEN "
                f"substr({extraction},1,?) END END AS summary_json, "
                "CASE WHEN json_valid(summary_json) THEN "
                "CASE WHEN json_type(summary_json,'$.preparation_failures')='array' THEN "
                "json_array_length(summary_json,'$.preparation_failures') "
                "END END AS failures_total "
                "FROM runs ORDER BY started_at DESC,id DESC LIMIT 1",
                (*paths, _MAX_RUN_SUMMARY_BYTES + 1),
            ).fetchone()
        except sqlite3.OperationalError as error:
            if "no such function" not in str(error).lower():
                raise
            # Custom SQLite builds without JSON support retain a bounded reader.
            projected = False
            row = db.execute(
                "SELECT id,started_at,finished_at,status, "
                "summary_json IS NOT NULL AS has_summary, "
                "CASE WHEN length(CAST(summary_json AS BLOB))<=? "
                "THEN summary_json END AS summary_json "
                "FROM runs ORDER BY started_at DESC,id DESC LIMIT 1",
                (_MAX_RUN_SUMMARY_BYTES,),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        has_summary = result.pop("has_summary")
        failures_total = result.pop("failures_total", None)
        payload = result.pop("summary_json")
        result["summary"] = {}
        if not has_summary:
            return result
        try:
            if payload is None or len(payload.encode("utf-8")) > _MAX_RUN_SUMMARY_BYTES:
                raise ValueError("Run summary is invalid or too large")
            decoded = json.loads(payload)
            if projected:
                summary = dict(zip(fields, decoded[: len(fields)], strict=True))
                failures = decoded[len(fields) :]
            else:
                if not isinstance(decoded, dict):
                    raise ValueError("Run summary is not an object")
                summary = decoded
                failures = summary.get("preparation_failures", [])
                failures_total = (
                    len(failures)
                    if "preparation_failures" in summary and isinstance(failures, list)
                    else None
                )
        except ValueError, TypeError, RecursionError:
            result["summary_error"] = (
                "Saved run summary is invalid or too large; current state is still available."
            )
            return result
        compact: dict[str, Any] = {
            key: value
            for key, value in summary.items()
            if key in fields and isinstance(value, (str, int, float, bool))
        }
        if failures_total is not None:
            diagnostic_fields = {"item_key", "recipe", "error_category", "error_message"}
            compact["preparation_failures"] = [
                {
                    key: redact(value)[:4096] if key == "error_message" else value
                    for key, value in failure.items()
                    if key in diagnostic_fields
                }
                for failure in failures[:_PREPARATION_FAILURES_LIMIT]
                if isinstance(failure, dict)
                and all(isinstance(failure.get(key), str) for key in diagnostic_fields)
            ]
            compact["preparation_failures_total"] = failures_total
            if len(compact["preparation_failures"]) < min(
                failures_total, _PREPARATION_FAILURES_LIMIT
            ):
                result["summary_error"] = (
                    "Some saved preparation diagnostics are invalid; "
                    "current state is still available."
                )
        result["summary"] = compact
        return result

    def status(self) -> dict[str, Any]:
        with self._connection() as db:
            counts = dict(
                db.execute("SELECT status,COUNT(*) FROM acquisitions GROUP BY status").fetchall()
            )
            by_recipe = {}
            for row in db.execute(
                "SELECT recipe,status,COUNT(*) FROM acquisitions GROUP BY recipe,status "
                "ORDER BY recipe,status"
            ):
                by_recipe.setdefault(row[0], {})[row[1]] = row[2]
            media_count = db.execute("SELECT COUNT(*) FROM media").fetchone()[0]
            latest = db.execute(
                "SELECT * FROM scans WHERE origin='remote' ORDER BY observed_at DESC LIMIT 1"
            ).fetchone()
            missing_items = []
            present_media = set()
            for row in db.execute(
                "SELECT item_key,recipe,status FROM acquisitions "
                "WHERE status IN ('complete','metadata_complete') ORDER BY item_key,recipe"
            ):
                findings = self._required_findings(db, row["item_key"], row["recipe"])
                damaged = [finding for finding in findings if finding["problems"]]
                if damaged or not findings:
                    missing_items.append(
                        {
                            **dict(row),
                            "artifacts": damaged,
                            "problems": list(
                                dict.fromkeys(
                                    problem
                                    for finding in damaged
                                    for problem in finding["problems"]
                                )
                            )
                            if findings
                            else ["no_required_artifacts"],
                        }
                    )
                elif row["status"] == "complete":
                    present_media.add(row["item_key"])
            unacquired = {"pending": 0, "deferred": 0}
            for row in db.execute(
                "SELECT item_json FROM media WHERE "
                "NOT EXISTS(SELECT 1 FROM acquisitions WHERE acquisitions.item_key=media.item_key) "
                "AND NOT EXISTS(SELECT 1 FROM exclusions WHERE exclusions.item_key=media.item_key)"
            ):
                try:
                    item = json.loads(row[0])
                    live = item.get("live_status")
                except ValueError, TypeError, AttributeError, RecursionError:
                    raise ArchiveError("Archive item metadata is invalid") from None
                deferred = isinstance(live, str) and live in {"is_live", "is_upcoming", "post_live"}
                unacquired["deferred" if deferred else "pending"] += 1
            last_run = self._last_run(db)
            failures = [
                dict(row)
                for row in db.execute(
                    "SELECT item_key,recipe,error_category,error_message FROM acquisitions "
                    "WHERE status='failed' ORDER BY item_key"
                )
            ]
            policy_exclusions = [
                dict(row)
                for row in db.execute(
                    "SELECT item_key,recipe,error_category,error_message FROM acquisitions "
                    "WHERE status='policy_excluded' ORDER BY item_key"
                )
            ]
            excluded_items = [
                dict(row)
                for row in db.execute(
                    "SELECT item_key,reason,excluded_at FROM exclusions ORDER BY item_key"
                )
            ]
            ledger_count = db.execute("SELECT COUNT(*) FROM legacy_ledger").fetchone()[0]
            unresolved = sum(
                row["item_key"] not in present_media
                for row in db.execute("SELECT item_key FROM legacy_ledger")
            )
        return {
            "archive": str(self.root),
            "source": self.manifest["source_url"],
            "source_id": self.manifest.get("source_id"),
            "recipe": self.manifest["recipe"],
            "default_recipe": self.manifest["recipe"],
            "items": media_count,
            "acquisitions": counts,
            "acquisitions_by_recipe": by_recipe,
            "unacquired": unacquired,
            "missing": len(missing_items),
            "missing_items": missing_items,
            "excluded": len(excluded_items),
            "excluded_items": excluded_items,
            "failures": failures,
            "policy_exclusions": policy_exclusions,
            "last_scan": dict(latest) if latest else None,
            "last_run": last_run,
            "legacy_ledger": {"entries": ledger_count, "unverified": unresolved},
        }

    def audit(
        self,
        *,
        hash_files: bool = False,
        probe: bool = False,
        repair: bool = False,
        ffprobe_location: Path | str | None = None,
    ) -> dict[str, Any]:
        """Check local evidence, optionally recording it under the archive lock."""
        with self.lock() if repair else nullcontext():
            return self._audit(
                hash_files=hash_files, probe=probe, repair=repair, ffprobe_location=ffprobe_location
            )

    def _audit(
        self,
        *,
        hash_files: bool = False,
        probe: bool = False,
        repair: bool = False,
        ffprobe_location: Path | str | None = None,
    ) -> dict[str, Any]:
        """Check local evidence. ``repair`` records findings; it never downloads.

        A new hash is a baseline, not independent proof of the original bytes.
        ffprobe validates readable structure, not every decoded media frame.
        """
        probe_executable = shutil.which("ffprobe") if probe else None
        if probe and ffprobe_location is not None:
            explicit = Path(ffprobe_location).expanduser().resolve()
            if not explicit.is_file() or not os.access(explicit, os.X_OK):
                raise ArchiveError("Configured ffprobe executable is missing or not executable")
            probe_executable = str(explicit)
        if probe and not probe_executable:
            raise ArchiveError("ffprobe is required for --probe; install FFmpeg or omit the option")
        with self._connection() as db:
            rows = [
                dict(row)
                for row in db.execute("SELECT * FROM artifacts ORDER BY item_key,recipe,path")
            ]
            stored_items = (
                {
                    row["item_key"]: dict(row)
                    for row in db.execute("SELECT item_key,extractor,media_id,item_json FROM media")
                }
                if probe
                else {}
            )
        youtube_items = {
            key for key, stored in stored_items.items() if stored["extractor"] == "youtube"
        }
        findings = []
        required_video: dict[tuple[str, str], list[dict[str, Any]]] = {}
        probed_video: dict[tuple[str, str, str], bool] = {}
        for artifact in rows:
            presence, size = self._file_state(artifact["path"])
            finding = {
                **artifact,
                "state": presence,
                "size": size,
                "expected_size": artifact["size"],
                "sha256": artifact["sha256"],
                "observed_sha256": None,
            }
            path = self.root / artifact["path"]
            if presence == "present" and hash_files:
                try:
                    digest = _hash_file(path)
                    finding["observed_sha256"] = digest
                    if artifact["sha256"]:
                        finding["hash_state"] = (
                            "verified" if artifact["sha256"] == digest else "mismatch"
                        )
                    elif size == artifact["size"]:
                        finding["sha256"] = digest
                        finding["hash_state"] = "baseline"
                except OSError:
                    presence = "unreadable"
            if presence == "present" and probe and artifact["role"] == "media":
                try:
                    result = subprocess.run(
                        [
                            str(probe_executable),
                            "-v",
                            "error",
                            "-show_entries",
                            "stream=codec_type:stream_disposition=attached_pic",
                            "-of",
                            "json",
                            str(path),
                        ],
                        capture_output=True,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    streams = (
                        json.loads(result.stdout).get("streams", [])
                        if result.returncode == 0
                        else []
                    )
                    if not any(
                        stream.get("codec_type") in {"audio", "video"} for stream in streams
                    ):
                        finding["probe_state"] = "failed"
                    else:
                        finding["probe_state"] = "valid"
                        probed_video[
                            (artifact["item_key"], artifact["recipe"], artifact["path"])
                        ] = any(
                            stream.get("codec_type") == "video"
                            and not stream.get("disposition", {}).get("attached_pic", 0)
                            for stream in streams
                        )
                except OSError, subprocess.TimeoutExpired, ValueError:
                    finding["probe_state"] = "failed"
            elif (
                presence == "present"
                and probe
                and artifact["required"]
                and recipe_base(artifact["recipe"]) == "metadata"
                and artifact["role"] in {"metadata", "infojson"}
                and artifact["path"].endswith(".info.json")
            ):
                stored = stored_items[artifact["item_key"]]
                expected = json.loads(stored["item_json"])
                expected.update(extractor_key=stored["extractor"], id=stored["media_id"])
                try:
                    _validate_existing_sidecar(path, expected)
                except MetadataError, OSError:
                    finding["probe_state"] = "failed"
                    finding["probe_error"] = (
                        "Required information sidecar is invalid or does not match "
                        "the stored media identity"
                    )
                else:
                    finding["probe_state"] = "valid"
            finding["state"] = presence
            findings.append(finding)
            if (
                artifact["item_key"] in youtube_items
                and artifact["recipe"] == "original"
                and artifact["role"] == "media"
                and artifact["required"]
            ):
                required_video.setdefault((artifact["item_key"], artifact["recipe"]), []).append(
                    finding
                )
        # Bare original denotes the default video request; custom format choices
        # have their own variants. Audio copies beside a required video are fine.
        # Missing/unreadable media already has its own failure, so do not infer
        # absent video from a partial probe of an acquisition.
        for acquisition, media in required_video.items():
            observed = [probed_video.get((*acquisition, finding["path"])) for finding in media]
            if all(has_video is False for has_video in observed):
                for finding in media:
                    finding["probe_state"] = "failed"
                    finding["probe_error"] = (
                        "Known YouTube original has no video stream across required media"
                    )
        for finding in findings:
            presence = finding["state"]
            problems = []
            if presence != "present":
                problems.append(presence)
            if finding["hash_state"] == "mismatch":
                problems.append("hash_mismatch")
            if finding["probe_state"] == "failed":
                problems.append("probe_failed")
            if presence == "present" and finding["size"] != finding["expected_size"]:
                problems.append("size_mismatch")
            finding["problems"] = problems
            finding["state"] = problems[0] if problems else "present"
            if problems:
                finding["verification"] = problems[0]
            elif finding["probe_state"] == "valid":
                finding["verification"] = "probe_valid"
            elif finding["hash_state"] in {"baseline", "verified"}:
                finding["verification"] = (
                    "hash_baseline" if finding["hash_state"] == "baseline" else "hash_checked"
                )
            else:
                finding["verification"] = "present"
        if repair:
            with self.lock(), self._connection(write=True) as db:
                for finding in findings:
                    db.execute(
                        "UPDATE artifacts SET verification=?,sha256=COALESCE(sha256,?),"
                        "hash_state=?,probe_state=? "
                        "WHERE item_key=? AND recipe=? AND path=?",
                        (
                            finding["verification"],
                            finding["sha256"],
                            finding["hash_state"],
                            finding["probe_state"],
                            finding["item_key"],
                            finding["recipe"],
                            finding["path"],
                        ),
                    )
                for key, recipe in {(row["item_key"], row["recipe"]) for row in findings}:
                    relevant = [
                        f
                        for f in findings
                        if f["item_key"] == key and f["recipe"] == recipe and f["required"]
                    ]
                    local = (
                        "present"
                        if relevant and all(f["state"] == "present" for f in relevant)
                        else "damaged"
                    )
                    db.execute(
                        "UPDATE acquisitions SET local_state=? WHERE item_key=? AND recipe=?",
                        (local, key, recipe),
                    )
        issues = [finding for finding in findings if finding["state"] != "present"]
        return {
            "checked": len(findings),
            "issues": issues,
            "artifacts": findings,
            "counts": dict(Counter(f["state"] for f in findings)),
            "recorded": repair,
        }

    def adopt(
        self,
        *,
        recipe: str | None = None,
        ledger: Path | str | AdoptionLedger | None = None,
        item_keys: set[str] | None = None,
        include_ledger: bool = True,
    ) -> dict[str, Any]:
        """Index legacy files without moving them, optionally limited to discovered identities.

        Adoption leaves nested managed archives under their existing ownership.
        """
        recipe = recipe or self.manifest["recipe"]
        if not include_ledger and ledger is not None:
            raise ArchiveError(
                "An explicit ledger cannot be supplied when ledger import is disabled"
            )
        adopted, metadata_only, invalid, ledger_invalid = 0, 0, 0, 0
        errors: list[dict[str, str]] = []
        eligible = frozenset(item_keys) if item_keys is not None else None
        ledger_entries: list[tuple[str, str, str]] = []
        if include_ledger:
            if isinstance(ledger, AdoptionLedger):
                prepared = ledger
            else:
                ledger_path = ledger if ledger is not None else self.root / "downloaded.txt"
                prepared = (
                    AdoptionLedger.read(ledger_path)
                    if ledger is not None or Path(ledger_path).exists()
                    else AdoptionLedger(())
                )
            ledger_invalid = prepared.invalid
            ledger_entries = [
                row for row in prepared.entries if eligible is None or row[0] in eligible
            ]
        media_directories: dict[Path, dict[str, list[Path]]] = {}
        nested_archives: dict[Path, bool] = {}

        def belongs_to_nested_archive(directory: Path) -> bool:
            if directory not in nested_archives:
                nested_archives[directory] = self._belongs_to_nested_archive(directory)
            return nested_archives[directory]

        with self.lock():
            for sidecar in sorted(self.root.rglob("*.info.json")):
                if self.meta in sidecar.parents:
                    continue
                if belongs_to_nested_archive(sidecar.parent):
                    continue
                try:
                    relative = self._relative(sidecar)
                    if belongs_to_nested_archive((self.root / relative).parent):
                        continue
                    info = _validate_existing_sidecar(sidecar, {})
                    item = _clean_item(info)
                    if eligible is not None and item_key(item) not in eligible:
                        continue
                    needs_video = recipe_base(recipe) == "original" and _has_video_evidence(info)
                    stem = relative.removesuffix(".info.json")
                    if sidecar.parent not in media_directories:
                        by_stem: dict[str, list[Path]] = {}
                        for path in sidecar.parent.iterdir():
                            if path.suffix.lower() in MEDIA_EXTENSIONS:
                                by_stem.setdefault(path.stem, []).append(path)
                        media_directories[sidecar.parent] = by_stem
                    media = [
                        path
                        for path in media_directories[sidecar.parent].get(Path(stem).name, [])
                        if self._file_state(str(path))[0] == "present"
                        and not (needs_video and _has_audio_only_evidence(info, path))
                        and not belongs_to_nested_archive((self.root / self._relative(path)).parent)
                    ]
                    self.record_discovery([item], complete=False, origin="adoption")
                    item["output_stem"] = stem
                    if not media and recipe_base(recipe) != "metadata":
                        metadata_only += 1
                        continue
                    result = {
                        "status": "complete",
                        "artifacts": [
                            {"path": str(path), "role": "media", "verification": "adopted_present"}
                            for path in media
                        ]
                        + [
                            {
                                "path": relative,
                                "role": "metadata",
                                "required": recipe_base(recipe) == "metadata",
                            }
                        ],
                    }
                    with self._connection() as db:
                        row = db.execute(
                            "SELECT status,acquired_at FROM acquisitions "
                            "WHERE item_key=? AND recipe=?",
                            (item_key(item), recipe),
                        ).fetchone()
                        if row and row["acquired_at"]:
                            continue
                    recorded = self.record_result(item, recipe, result)
                    if recorded["status"] in {"complete", "metadata"}:
                        adopted += 1
                    else:
                        invalid += 1
                        errors.append(
                            {
                                "path": sidecar.relative_to(self.root).as_posix(),
                                "error": (
                                    recorded["error_message"]
                                    or "Could not satisfy the selected recipe"
                                )[:4096],
                            }
                        )
                except (OSError, ValueError, TypeError, ArchiveError, MetadataError) as exc:
                    invalid += 1
                    errors.append(
                        {
                            "path": sidecar.relative_to(self.root).as_posix(),
                            "error": redact(str(exc))[:4096],
                        }
                    )
            if ledger_entries:
                with self._connection(write=True) as db:
                    db.executemany(
                        "INSERT OR IGNORE INTO legacy_ledger VALUES(?,?,?)", ledger_entries
                    )
        return {
            "adopted": adopted,
            "metadata_only": metadata_only,
            "invalid": invalid,
            "errors": errors,
            "ledger_invalid": ledger_invalid,
            "legacy_ledger": self.status()["legacy_ledger"],
        }
