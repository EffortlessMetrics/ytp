"""Command workflows. Engine, discovery, and archive ownership meet here."""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ytp.archive import AdoptionLedger, Archive, item_key, recipe_base, upload_date
from ytp.common import FileLock, YTPError, atomic_json, read_json, redact
from ytp.config import Settings
from ytp.engine import Engine, EngineManager
from ytp.runner import Discovery, Runner, validate_extra_args
from ytp.sources import YOUTUBE_HOSTS, Source, normalize_source

SUCCESS = {"success", "complete", "downloaded", "metadata"}
BLOCKING = {"bot", "rate_limit", "rate-limit", "disk", "disk_full", "identity", "tls"}
TRANSIENT = {"network", "extractor", "unknown", "protocol", "identity_mismatch", "recipe_mismatch"}
LIVE = {"is_live", "is_upcoming", "post_live"}


def _unique(items: list[dict]) -> list[dict]:
    found: dict[str, dict] = {}
    for item in items:
        found.setdefault(item_key(item), item)
    return list(found.values())


def _url(item: dict) -> str:
    url = item.get("webpage_url") or item.get("url")
    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
        raise YTPError(f"No usable URL for discovered item {item_key(item)}")
    return url


class Circuit:
    """Stop a run after site-wide trouble instead of repeating the same failure."""

    def __init__(self, threshold: int):
        self.threshold = threshold
        self.failures = 0
        self.reason: str | None = None

    def observe(self, result: dict) -> bool:
        category = result.get("error_category")
        if result.get("status") in SUCCESS:
            self.failures = 0
        elif result.get("status") == "policy_excluded":
            # An intentional exclusion neither fails nor establishes recovery
            # from a preceding transport or extractor failure.
            pass
        elif category in BLOCKING:
            self.reason = str(category)
        elif category in TRANSIENT:
            self.failures += 1
            if self.failures >= self.threshold:
                self.reason = f"{self.failures} consecutive {category} failures"
        else:
            self.failures = 0
        return self.reason is not None


class Application:
    def __init__(
        self,
        settings: Settings,
        *,
        offline: bool = False,
        progress: Callable[[str], None] | None = None,
        history: bool = True,
    ):
        self.settings = settings
        self.offline = offline
        self.progress = progress or (lambda _: None)
        self.history = history
        self._manager: EngineManager | None = None
        self._engine: Engine | None = None
        self._runner: Runner | None = None
        self.circuit = Circuit(settings.failure_threshold)

    @property
    def manager(self) -> EngineManager:
        if self._manager is None:
            settings = self.settings
            self._manager = EngineManager(
                settings.engine_home,
                provider=settings.engine_provider,
                executable=settings.engine_executable,
                channel=settings.engine_channel,
                pin=settings.engine_pin,
                auto_update=settings.auto_update,
                update_interval=settings.update_interval,
                plugins=settings.plugin_dirs,
                system_certs=settings.system_certs,
                progress=self.progress,
            )
        return self._manager

    def runner(self) -> Runner:
        if self._runner is None:
            self._engine = self.manager.resolve(offline=self.offline)
            self._runner = Runner(
                self._engine.command,
                self._engine.version,
                ffmpeg_location=self.settings.ffmpeg_location,
                system_certs=self.settings.system_certs,
            )
            if not self.offline:
                self.manager.maybe_update_background()
        return self._runner

    def _online(self) -> None:
        if self.offline:
            raise YTPError(
                "This command needs the network; omit --offline. Status and audit work offline."
            )

    def inspect(self, source: str, kind: str = "auto", auth: str | None = None) -> Discovery:
        self._online()
        normalized = normalize_source(source, kind)
        auth_args = self.settings.auth_args(auth)
        return self.runner().discover(
            normalized.url,
            kind=normalized.kind,
            auth_args=auth_args,
            progress=self.progress,
        )

    def _receipt(self, result: dict) -> None:
        if not self.history:
            return
        # No raw stderr, browser cookie contents, format URLs, or argument vectors.
        allowed = {
            key: value
            for key, value in result.items()
            if key
            in {
                "command",
                "run_id",
                "source",
                "archive",
                "recipe",
                "engine_version",
                "planned",
                "succeeded",
                "failed",
                "deferred",
                "policy_excluded",
                "stopped",
                "discovery_complete",
            }
        }
        allowed = {
            key: redact(value) if isinstance(value, str) else value
            for key, value in allowed.items()
        }
        directory = self.settings.data_dir / "receipts"
        try:
            with FileLock(self.settings.data_dir / "receipts.lock", timeout=2):
                atomic_json(directory / f"{time.time_ns()}-{uuid.uuid4().hex[:8]}.json", allowed)
                for old in sorted(directory.glob("*.json"))[:-20]:
                    old.unlink(missing_ok=True)
        except (OSError, YTPError) as error:
            self.progress(
                f"The download result is retained; saving its optional receipt failed: {error}"
            )

    def acquire(
        self,
        source: str | None = None,
        *,
        kind: str = "auto",
        to: Path | None = None,
        recipe: str | None = None,
        auth: str | None = None,
        plan: bool = False,
        limit: int | None = None,
        retry: bool = True,
        repair: bool = False,
        extra_args: tuple[str, ...] = (),
    ) -> dict:
        """Choose the normal workflow from the source and existing local state."""
        validate_extra_args(extra_args)
        if source is None:
            if kind != "auto":
                raise YTPError(
                    "Supply a source URL with --as; continuing an archive uses its saved scope."
                )
            return self.sync(
                to or Path.cwd(),
                recipe=recipe,
                auth=auth,
                plan=plan,
                limit=limit,
                retry=retry,
                repair=repair,
                extra_args=extra_args,
            )
        selected = normalize_source(source, kind)
        if selected.kind == "video":
            if repair:
                raise YTPError(
                    "Repair requires a saved archive. Run 'ytp --repair' in its folder, "
                    "or use 'ytp archive URL --repair' for an explicitly archived video."
                )
            return self.get(
                selected.url,
                kind=selected.kind,
                to=to,
                recipe=recipe,
                auth=auth,
                plan=plan,
                limit=limit,
                extra_args=extra_args,
            )
        return self.archive(
            selected.url,
            kind=selected.kind,
            to=to,
            recipe=recipe,
            auth=auth,
            plan=plan,
            limit=limit,
            retry=retry,
            repair=repair,
            extra_args=extra_args,
        )

    def get(
        self,
        source: str,
        *,
        kind: str = "auto",
        to: Path | None = None,
        recipe: str | None = None,
        auth: str | None = None,
        plan: bool = False,
        limit: int | None = None,
        extra_args: tuple[str, ...] = (),
    ) -> dict:
        validate_extra_args(extra_args)
        self._online()
        recipe = recipe or self.settings.recipe
        destination = (to or self.settings.download_dir or Path.cwd()).expanduser().resolve()
        discovery = self.inspect(source, kind, auth)
        self._validate_discovery(discovery)
        items = _unique(discovery.items)
        selected = items[:limit] if limit is not None else items
        if plan:
            return {
                "command": "get",
                "plan": True,
                "destination": str(destination),
                "recipe": recipe,
                "items": selected,
                "discovery": asdict(discovery),
            }
        result: dict[str, Any] = {
            "command": "get",
            "run_id": str(uuid.uuid4()),
            "source": discovery.source_url,
            "destination": str(destination),
            "recipe": recipe,
            "engine_version": self._engine.version if self._engine else None,
            "planned": len(selected),
            "succeeded": 0,
            "failed": 0,
            "deferred": 0,
            "policy_excluded": 0,
            "stopped": None,
            "results": [],
            "discovery_complete": discovery.complete,
            "discovery_errors": discovery.errors,
        }
        if self._discovery_blocked(discovery):
            result["stopped"] = self.circuit.reason
        else:
            for index, item in enumerate(selected):
                if index:
                    time.sleep(self.settings.attempt_delay)
                if item.get("live_status") in LIVE:
                    result["deferred"] += 1
                    continue
                self.progress(f"[{index + 1}/{len(selected)}] {item.get('title') or item['id']}")
                outcome = self.runner().download(
                    _url(item),
                    destination,
                    recipe=recipe,
                    auth_args=self.settings.auth_args(auth),
                    extra_args=extra_args,
                    progress=self.progress,
                )
                result["results"].append(outcome)
                if outcome["status"] in SUCCESS:
                    result["succeeded"] += 1
                elif outcome["status"] == "deferred":
                    result["deferred"] += 1
                elif outcome["status"] == "policy_excluded":
                    result["policy_excluded"] += 1
                else:
                    result["failed"] += 1
                if self.circuit.observe(outcome):
                    result["stopped"] = self.circuit.reason
                    break
        self._receipt(result)
        return result

    def _discovery_blocked(self, discovery: Discovery) -> bool:
        for error in discovery.errors:
            category = error.get("error_category") or error.get("category")
            if category in BLOCKING:
                self.circuit.reason = str(category)
        return self.circuit.reason is not None

    def _validate_discovery(self, discovery: Discovery) -> None:
        if any(error.get("category") == "identity" for error in discovery.errors):
            self.circuit.reason = "identity"
            raise YTPError(
                "The source returned conflicting channel identities; no observations were imported"
            )
        items = _unique(discovery.items)
        if discovery.source_kind == "video" and len(items) > 1:
            raise YTPError(
                "Video intent resolved to multiple media items; no media or archive state was "
                "written. Use individual item URLs, or `ytp run` for the upstream collection."
            )
        locators: dict[str, str] = {}
        for item in items:
            url, identity = _url(item), item_key(item)
            previous = locators.setdefault(url, identity)
            if previous != identity:
                raise YTPError(
                    "Multiple collection entries share one webpage URL; managed acquisition "
                    "cannot select them safely. Use individual item URLs or `ytp run`."
                )

    @staticmethod
    def _validate_archive_source(source: Source) -> None:
        if source.kind != "video" and urlsplit(source.url).hostname not in YOUTUBE_HOSTS:
            raise YTPError(
                "Persistent collection archives currently require a YouTube source. "
                "Use individual item URLs for other sites, or `ytp run` for the collection."
            )

    def _read_registry(self) -> dict:
        path = self.settings.data_dir / "archives.json"
        registry = read_json(path, {})
        if not isinstance(registry, dict) or any(
            not isinstance(key, str) or not key or "\0" in key or not Path(key).is_absolute()
            for key in registry
        ):
            raise YTPError(f"Invalid archive registry in {path}: expected absolute archive paths")
        return registry

    def _register(self, archive: Archive) -> None:
        # The archive owns its state. Failure to update the advisory inventory
        # must not replace a completed result or overwrite a damaged registry.
        try:
            with FileLock(self.settings.data_dir / "archives.lock"):
                registry = self._read_registry()
                registry[str(archive.root)] = {
                    "source_id": archive.manifest.get("source_id"),
                    "source_url": archive.manifest["source_url"],
                }
                atomic_json(self.settings.data_dir / "archives.json", registry)
        except (OSError, YTPError) as error:
            self.progress(
                f"Archive work is saved at {archive.root}, but it could not be registered "
                f"for --all: {error}. Use 'ytp sync PATH' to continue this archive."
            )

    def registered_archives(self) -> list[Path]:
        return [Path(path) for path in self._read_registry()]

    def _destination(self, discovery: Discovery) -> Path:
        if self.settings.archive_root is None:
            return Path.cwd().resolve()
        base = self.settings.archive_root.expanduser().resolve()
        requested = normalize_source(discovery.source_url, discovery.source_kind)
        existing = self._registered_archive(requested, discovery.source_id)
        if existing is not None:
            return existing.root
        path = urlsplit(discovery.source_url).path.rstrip("/").split("/")[-1]
        title = path or discovery.source_kind
        title = re.sub(r"[^\w@.-]+", "_", title)[:48].strip(". ") or "archive"
        identity = (
            discovery.source_id or hashlib.sha256(discovery.source_url.encode()).hexdigest()[:12]
        )
        identity = re.sub(r"[^\w.-]+", "_", identity)[:64]
        return base / f"{title}--{identity}"

    @staticmethod
    def _same_source(manifest: dict, source: Source, source_id: str | None = None) -> bool:
        if (
            not isinstance(manifest, dict)
            or not isinstance(manifest.get("source_url"), str)
            or not isinstance(manifest.get("source_kind"), str)
            or manifest.get("source_kind")
            not in {"auto", "video", "playlist", "channel", "section"}
        ):
            raise YTPError("Archive source identity is invalid")
        existing = normalize_source(manifest["source_url"], manifest["source_kind"])
        if existing.kind != source.kind or (
            existing.kind == "section" and existing.section != source.section
        ):
            return False
        identity = source_id or source.source_id
        previous = manifest.get("source_id")
        if identity and previous:
            return identity == previous
        aliases = manifest.get("source_aliases", [])
        if not isinstance(aliases, list) or not all(isinstance(alias, str) for alias in aliases):
            raise YTPError("Archive source aliases are invalid")
        return any(
            source.url == normalize_source(url, existing.kind).url
            for url in [existing.url, *aliases]
        )

    @staticmethod
    def _saved_source(archive: Archive) -> Source:
        source = normalize_source(archive.manifest["source_url"], archive.manifest["source_kind"])
        identity = archive.manifest.get("source_id")
        if (
            source.kind in {"channel", "section"}
            and isinstance(identity, str)
            and re.fullmatch(r"UC[A-Za-z0-9_-]{22}", identity)
        ):
            url = f"https://www.youtube.com/channel/{identity}"
            if source.section:
                url += f"/{source.section}"
            return normalize_source(url, source.kind)
        return source

    def _registered_archive(self, source: Source, source_id: str | None = None) -> Archive | None:
        """Resolve configured-root archives before discovery when identity is known."""
        if self.settings.archive_root is None:
            return None
        base = self.settings.archive_root.expanduser().resolve()
        # Registration is only a hint: an interrupted first run can have a valid
        # archive manifest before its registry entry was written.
        try:
            registered = self.registered_archives()
        except (OSError, YTPError) as error:
            self.progress(
                f"Cannot read the archive registry; checking manifests in {base}: {error}"
            )
            registered = []
        candidates = registered + [
            marker.parent.parent for marker in base.glob("*/.ytp/archive.json")
        ]
        for candidate in dict.fromkeys(candidates):
            if candidate.parent != base or not (candidate / ".ytp/archive.json").is_file():
                continue
            manifest = read_json(candidate / ".ytp/archive.json", {})
            if self._same_source(manifest, source, source_id):
                return Archive.open(candidate)
        return None

    def archive(
        self,
        source: str,
        *,
        kind: str = "auto",
        to: Path | None = None,
        recipe: str | None = None,
        auth: str | None = None,
        plan: bool = False,
        limit: int | None = None,
        retry: bool = True,
        repair: bool = False,
        extra_args: tuple[str, ...] = (),
    ) -> dict:
        validate_extra_args(extra_args)
        self._online()
        requested = normalize_source(source, kind)
        self._validate_archive_source(requested)
        destination = (
            to.expanduser().resolve()
            if to
            else Path.cwd().resolve()
            if self.settings.archive_root is None
            else None
        )
        archive = self._registered_archive(requested) if destination is None else None
        if archive is not None:
            destination = archive.root
        elif destination is not None and (destination / ".ytp/archive.json").exists():
            archive = Archive.open(destination)
        if archive is not None:
            saved = self._saved_source(archive)
            if (
                saved.kind != requested.kind
                or (saved.kind == "section" and saved.section != requested.section)
                or (
                    requested.source_id
                    and archive.manifest.get("source_id")
                    and requested.source_id != archive.manifest["source_id"]
                )
            ):
                raise YTPError(
                    "Destination belongs to a different source; choose another --to directory"
                )
            auth = auth or archive.manifest.get("auth_profile")
            if self._same_source(archive.manifest, requested):
                # A remembered handle is a local reference to this archive's
                # stable source, even if the remote handle is later renamed.
                requested = saved
        discovery = self.inspect(requested.url, requested.kind, auth)
        destination = destination or self._destination(discovery)
        if archive is None and (destination / ".ytp/archive.json").exists():
            archive = Archive.open(destination)
            auth = auth or archive.manifest.get("auth_profile")
        if archive is not None and not self._same_source(
            archive.manifest,
            normalize_source(discovery.source_url, discovery.source_kind),
            discovery.source_id,
        ):
            raise YTPError(
                "Destination belongs to a different source; choose another --to directory"
            )
        self._validate_discovery(discovery)
        if plan:
            result = {
                "command": "archive",
                "plan": True,
                "destination": str(destination),
                "recipe": recipe
                or (archive.manifest["recipe"] if archive is not None else self.settings.recipe),
                "retry": retry,
                "repair": repair,
                "discovery": asdict(discovery),
            }
            if archive is not None:
                with archive.lock():
                    result.update(
                        archive=str(archive.root),
                        **self._preview_archive(
                            archive,
                            discovery,
                            recipe=recipe,
                            retry=retry,
                            repair=repair,
                            limit=limit,
                            extra_args=extra_args,
                        ),
                    )
            return result
        if archive is None:
            if not discovery.items:
                tls_error = next(
                    (error for error in discovery.errors if error.get("category") == "tls"),
                    None,
                )
                if tls_error:
                    self.circuit.reason = "tls"
                raise YTPError(
                    "No accessible items were discovered; no archive was created. "
                    + (str(tls_error["message"]) if tls_error else "Use inspect for details.")
                )
            base, variant, effective_args = self._archive_recipe(
                None, recipe, extra_args, persist=False
            )
            initial_adoption = variant == base
            archive = Archive.create(
                destination,
                discovery.source_url,
                discovery.source_kind,
                recipe=base,
                source_id=discovery.source_id,
                pending_adoption=initial_adoption,
                adoption_item_keys=(
                    {item_key(item) for item in discovery.items} if initial_adoption else None
                ),
                auth_profile=auth,
                recipe_options=effective_args,
            )
        with archive.lock():
            if auth and archive.manifest.get("auth_profile") != auth:
                archive.manifest["auth_profile"] = auth
                atomic_json(archive.manifest_path, archive.manifest)
            result = self._sync_archive(
                archive,
                discovery=discovery,
                retry=retry,
                repair=repair,
                recipe=recipe,
                auth=auth,
                limit=limit,
                extra_args=extra_args,
            )
        self._register(archive)
        return result

    def _preview_archive(
        self,
        archive: Archive,
        discovery: Discovery | None,
        *,
        recipe: str | None,
        retry: bool,
        repair: bool,
        limit: int | None,
        extra_args: tuple[str, ...],
    ) -> dict[str, Any]:
        base, variant, _ = self._archive_recipe(archive, recipe, extra_args, persist=False)
        known = archive.plan(
            variant, retry=retry, repair=repair, persist=False, include_interrupted=True
        )
        projected = (
            archive.plan(
                variant,
                retry=retry,
                repair=repair,
                persist=False,
                include_interrupted=True,
                observed_items=discovery.items,
                observed_source_id=discovery.source_id,
            )
            if discovery is not None
            else known
        )
        warnings = archive.preview_warnings()
        projected_work = None if warnings else projected[:limit]
        if discovery is not None:
            self._discovery_blocked(discovery)
        if self.circuit.reason:
            projected_work = []
            warnings.append(f"The run would stop before acquisition: {self.circuit.reason}.")
        return {
            "recipe": base,
            "variant": variant,
            "default_recipe": archive.manifest["recipe"],
            "known_work": known[:limit],
            "projected_work": projected_work,
            "projection_warnings": warnings,
            "stopped": self.circuit.reason,
        }

    def _archive_recipe(
        self,
        archive: Archive | None,
        recipe: str | None,
        extra_args: tuple[str, ...],
        *,
        persist: bool,
    ) -> tuple[str, str, tuple[str, ...]]:
        """Persist exact acquisition options; changed output intent gets a new variant."""
        base = recipe_base(
            recipe or (archive.manifest["recipe"] if archive is not None else self.settings.recipe)
        )
        defaults = (
            "--write-description",
            "--write-thumbnail",
            "--write-subs",
            "--sub-langs",
            "en.*",
        )
        selected_defaults = ("--write-description", "--write-thumbnail")
        if self.settings.subtitle_languages:
            selected_defaults += (
                "--write-subs",
                "--sub-langs",
                ",".join(self.settings.subtitle_languages),
            )
        else:
            selected_defaults += ("--no-write-subs",)
        saved = archive.manifest.get("recipe_options", {}).get(base) if archive else None
        if extra_args:
            effective = selected_defaults + tuple(validate_extra_args(extra_args))
        elif saved is not None:
            if not isinstance(saved, list) or not all(isinstance(value, str) for value in saved):
                raise YTPError("Archive recipe options are invalid")
            effective = tuple(validate_extra_args(saved))
        else:
            effective = selected_defaults
        # Preserve the base variant for the documented v1 defaults. Non-default
        # output arguments are fingerprinted, so an audio/format/sidecar change
        # cannot be falsely satisfied by an unrelated acquisition.
        fingerprint = hashlib.sha256(json.dumps([1, base, effective]).encode()).hexdigest()[:12]
        variant = base if effective == defaults else f"{base}@{fingerprint}"
        if persist:
            if archive is None:
                raise ValueError("Persisting recipe options requires an archive")
            archive.manifest.setdefault("recipe_options", {})[base] = list(effective)
            archive.manifest.setdefault("variants", {})[variant] = {
                "recipe": base,
                "args": list(effective),
                "contract_version": 1,
            }
            atomic_json(archive.manifest_path, archive.manifest)
        return base, variant, effective

    def _resume_adoption(self, archive: Archive, discovery: Discovery | None) -> None:
        """Finish initial matching-file adoption after any interrupted setup step."""
        if not archive.manifest.get("pending_adoption"):
            return
        saved_keys = archive.manifest.get("adoption_item_keys")
        if saved_keys is not None and (
            not isinstance(saved_keys, list)
            or not all(isinstance(key, str) and key for key in saved_keys)
        ):
            raise YTPError("Archive initial adoption identities are invalid")
        if saved_keys is None and discovery is None:
            return
        keys = (
            set(saved_keys)
            if saved_keys is not None
            else {item_key(item) for item in discovery.items}
            if discovery is not None
            else set()
        )
        # The phase is created only for a baseline variant. Its original recipe
        # remains authoritative if a continuation requests another output variant.
        recipe = recipe_base(archive.manifest["recipe"])
        archive.adopt(recipe=recipe, item_keys=keys, include_ledger=False)
        archive.manifest.pop("pending_adoption", None)
        archive.manifest.pop("adoption_item_keys", None)
        atomic_json(archive.manifest_path, archive.manifest)

    def sync(
        self,
        path: Path,
        *,
        retry: bool = True,
        repair: bool = False,
        plan: bool = False,
        auth: str | None = None,
        recipe: str | None = None,
        limit: int | None = None,
        discover: bool = True,
        extra_args: tuple[str, ...] = (),
    ) -> dict:
        validate_extra_args(extra_args)
        if discover or not plan:
            self._online()
        archive = Archive.open(path)
        self._validate_archive_source(self._saved_source(archive))
        with archive.lock():
            profile = auth or archive.manifest.get("auth_profile")
            source = self._saved_source(archive)
            self._validate_archive_source(source)
            discovery = self.inspect(source.url, source.kind, profile) if discover else None
            if discovery is not None:
                self._validate_discovery(discovery)
            if plan:
                return {
                    "command": "sync",
                    "plan": True,
                    "archive": str(archive.root),
                    "destination": str(archive.root),
                    "retry": retry,
                    "repair": repair,
                    **self._preview_archive(
                        archive,
                        discovery,
                        recipe=recipe,
                        retry=retry,
                        repair=repair,
                        limit=limit,
                        extra_args=extra_args,
                    ),
                    "discovery": asdict(discovery) if discovery else None,
                }
            result = self._sync_archive(
                archive,
                discovery=discovery,
                retry=retry,
                repair=repair,
                recipe=recipe,
                auth=profile,
                limit=limit,
                extra_args=extra_args,
            )
        self._register(archive)
        return result

    def _prepare_destination(
        self, archive: Archive, item: dict, variant: str, auth: str | None
    ) -> tuple[dict, dict | None]:
        """Resolve naming metadata only before a new item's first destination.

        Metadata failures leave the acquisition unbound and eligible on the next
        run. They cannot strand partial media because no downloader has started.
        Existing acquisitions, including old pending rows, always keep their path.
        """
        if item.get("output_bound", True):
            return item, None
        if str(item.get("extractor_key", "")).lower() == "youtube" and not upload_date(item):
            self.progress(f"Resolving upload date: {item.get('title') or item['id']}")
            details = self.inspect(_url(item), "video", auth)
            self._validate_discovery(details)
            if not details.complete or len(details.items) != 1:
                error = details.errors[0] if details.errors else {}
                return item, {
                    "status": "failed",
                    "error_category": error.get("category") or "extractor",
                    "error_message": error.get("message")
                    or "Could not resolve one item before choosing its archive filename.",
                    "artifacts": [],
                }
            observed = details.items[0]
            if item_key(observed) != item_key(item):
                return item, {
                    "status": "failed",
                    "error_category": "identity",
                    "error_message": (
                        "Naming metadata belongs to a different item; no file was written."
                    ),
                    "artifacts": [],
                }
            # A per-item probe has no collection position or section of its
            # own. Preserve that context while retaining its fresher metadata.
            item = {
                **item,
                **{
                    key: value
                    for key, value in observed.items()
                    if value is not None and key not in {"section", "playlist_index", "source_url"}
                },
            }
            archive.record_item_metadata(item)
        if item.get("live_status") in LIVE:
            return item, None
        return archive.bind_destination(item, variant), None

    def _sync_archive(
        self,
        archive: Archive,
        *,
        discovery: Discovery | None,
        recipe: str | None = None,
        auth: str | None = None,
        retry: bool = True,
        repair: bool = False,
        limit: int | None = None,
        extra_args: tuple[str, ...] = (),
    ) -> dict:
        self.settings.auth_args(auth)
        self._validate_archive_source(self._saved_source(archive))
        if discovery is not None:
            self._validate_discovery(discovery)
        recipe, variant, effective_args = self._archive_recipe(
            archive,
            recipe,
            extra_args,
            persist=True,
        )
        self._resume_adoption(archive, discovery)
        recovered = archive.recover_interrupted()
        if discovery is not None:
            archive.record_discovery(
                discovery.items, complete=discovery.complete, source_id=discovery.source_id
            )
            canonical = discovery.source_url
            if (
                discovery.source_kind in {"channel", "section"}
                and discovery.source_id
                and re.fullmatch(r"UC[A-Za-z0-9_-]{22}", discovery.source_id)
            ):
                canonical = f"https://www.youtube.com/channel/{discovery.source_id}"
                section = normalize_source(discovery.source_url, discovery.source_kind).section
                if section:
                    canonical += f"/{section}"
            if archive.manifest["source_url"] != canonical or discovery.source_url != canonical:
                aliases = archive.manifest.setdefault("source_aliases", [])
                for observed in (archive.manifest["source_url"], discovery.source_url):
                    if observed != canonical and observed not in aliases:
                        aliases.append(observed)
                archive.manifest["source_url"] = canonical
                atomic_json(archive.manifest_path, archive.manifest)
        # Bind new filenames only after the selected item's naming metadata is
        # available. Unselected work remains represented by its source record.
        items = archive.plan(variant, retry=retry, repair=repair, persist=False)
        run_id = archive.begin_run()
        result: dict[str, Any] = {
            "command": "sync",
            "run_id": run_id,
            "archive": str(archive.root),
            "recipe": recipe,
            "variant": variant,
            "planned": min(len(items), limit) if limit is not None else len(items),
            "succeeded": 0,
            "failed": 0,
            "deferred": 0,
            "policy_excluded": 0,
            "stopped": None,
            "recovered": recovered,
            "preparation_failures": [],
            "discovery_complete": discovery.complete if discovery else None,
            "discovery_errors": discovery.errors if discovery else [],
            "results": [],
        }
        if discovery and self._discovery_blocked(discovery):
            result["stopped"] = self.circuit.reason
        attempted = 0
        try:
            for index, item in enumerate(items):
                if limit is not None and attempted >= limit:
                    break
                if self.circuit.reason:
                    result["stopped"] = self.circuit.reason
                    break
                if index:
                    time.sleep(self.settings.attempt_delay)
                outcome = None
                if item.get("live_status") not in LIVE:
                    item, outcome = self._prepare_destination(archive, item, variant, auth)
                    if outcome is not None:
                        result["preparation_failures"].append(
                            {
                                "item_key": item_key(item),
                                "recipe": variant,
                                "error_category": outcome["error_category"],
                                "error_message": redact(str(outcome["error_message"]))[:4096],
                            }
                        )
                if outcome is None and item.get("live_status") in LIVE:
                    # A deferred observation does not bind its final filename.
                    outcome = {"status": "deferred", "error_category": "live", "artifacts": []}
                    if item.get("output_bound", True):
                        archive.mark_started(item, variant)
                        outcome.update(archive.record_result(item, variant, outcome))
                elif outcome is None:
                    if repair and item.get("repair_needed"):
                        prepared = archive.prepare_repair(item, variant)
                        item["output_stem"] = prepared.get("output_stem", item["output_stem"])
                    archive.mark_started(item, variant)
                    self.progress(
                        f"[{index + 1}/{result['planned']}] {item.get('title') or item['id']}"
                    )
                    outcome = self.runner().download(
                        _url(item),
                        archive.root,
                        recipe=recipe,
                        output_template=f"{item['output_stem'].replace('%', '%%')}.%(ext)s",
                        auth_args=self.settings.auth_args(auth),
                        extra_args=effective_args,
                        progress=self.progress,
                    )
                    result["engine_version"] = outcome.get("engine_version")
                    outcome.update(archive.record_result(item, variant, outcome))
                result["results"].append({"item_key": item_key(item), **outcome})
                if outcome["status"] in SUCCESS:
                    result["succeeded"] += 1
                elif outcome["status"] == "deferred":
                    result["deferred"] += 1
                    if limit is not None:
                        result["planned"] = min(len(items), limit + result["deferred"])
                elif outcome["status"] == "policy_excluded":
                    result["policy_excluded"] += 1
                else:
                    result["failed"] += 1
                if outcome["status"] != "deferred":
                    attempted += 1
                if self.circuit.observe(outcome):
                    result["stopped"] = self.circuit.reason
                    break
        except KeyboardInterrupt:
            archive.recover_interrupted()
            archive.end_run(run_id, "interrupted", result)
            raise
        except Exception:
            archive.recover_interrupted()
            archive.end_run(run_id, "failed", result)
            raise
        state = (
            "partial"
            if result["failed"] or result["stopped"] or (discovery and not discovery.complete)
            else "complete"
        )
        archive.end_run(
            run_id, state, {key: value for key, value in result.items() if key != "results"}
        )
        self._receipt(result)
        return result

    def adopt(
        self,
        path: Path,
        source: str,
        *,
        kind: str = "auto",
        recipe: str | None = None,
        ledger: Path | None = None,
        auth: str | None = None,
    ) -> dict:
        normalized = normalize_source(source, kind)
        self._validate_archive_source(normalized)
        path = path.expanduser().resolve()
        if not path.is_dir():
            raise YTPError("Adoption requires an existing directory")
        # Validate explicit input before creating the archive or saving auth.
        # Pass the parsed snapshot on so a changed ledger cannot cause a second
        # read failure after those writes.
        selected_ledger = AdoptionLedger.read(ledger) if ledger is not None else None
        if auth:
            self.settings.auth_args(auth)
        marker = path / ".ytp/archive.json"
        archive = (
            Archive.open(path)
            if marker.exists()
            else Archive.create(
                path,
                normalized.url,
                normalized.kind,
                recipe=recipe or self.settings.recipe,
                source_id=normalized.source_id,
            )
        )
        with archive.lock():
            if not self._same_source(archive.manifest, normalized):
                raise YTPError("Existing archive belongs to a different source")
            result = archive.adopt(recipe=recipe, ledger=selected_ledger)
            if auth:
                archive.manifest["auth_profile"] = auth
                atomic_json(archive.manifest_path, archive.manifest)
        self._register(archive)
        return {"command": "adopt", "archive": str(archive.root), **result}
