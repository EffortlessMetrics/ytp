"""The public command-line interface; stdout JSON is kept separate from progress."""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Never

from ytp import __version__
from ytp.archive import Archive
from ytp.common import YTPError, redact, sanitize_text
from ytp.config import DEFAULT_CONFIG, config_path, load_settings, save_auth
from ytp.dependencies import media_tools
from ytp.network import system_certificate_args
from ytp.runner import run_raw
from ytp.service import Application
from ytp.sources import SourceError, normalize_source

RECIPES = ("original", "mkv", "compatible", "audio", "mp3", "metadata")
KINDS = ("auto", "video", "playlist", "channel", "section")
COMMANDS = {
    "get",
    "archive",
    "inspect",
    "sync",
    "retry",
    "status",
    "audit",
    "adopt",
    "exclude",
    "restore",
    "engine",
    "doctor",
    "config",
    "auth",
    "run",
}
_VALUE_OPTIONS = {"--config", "--data-dir", "--as", "--auth", "--to", "--recipe", "--limit"}


def _positive(value: str) -> int:
    try:
        result = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error
    if result < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return result


def _common(parser: argparse.ArgumentParser, *, child: bool = False) -> None:
    default = argparse.SUPPRESS if child else None
    parser.add_argument("--config", type=Path, default=default, help="explicit TOML configuration")
    parser.add_argument(
        "--data-dir", type=Path, default=default, help="engine and local settings directory"
    )
    parser.add_argument(
        "--json", action="store_true", default=default, help="machine-readable result on stdout"
    )
    parser.add_argument(
        "--offline", action="store_true", default=default, help="refuse network operations"
    )
    parser.add_argument(
        "--no-history", action="store_true", default=default, help="do not save a run receipt"
    )
    parser.add_argument(
        "--system-certs",
        action=argparse.BooleanOptionalAction,
        default=default,
        help="use system certificate trust while retaining TLS verification",
    )


def _positionals(arguments: list[str]) -> list[str]:
    """Find positional tokens for routing; argparse still validates the invocation."""
    values = []
    value_pending = False
    for index, argument in enumerate(arguments):
        if value_pending:
            value_pending = False
            continue
        if argument == "--":
            values.extend(arguments[index + 1 :])
            break
        if argument.startswith("-"):
            option, equals, _ = argument.partition("=")
            value_pending = option in _VALUE_OPTIONS and not equals
            continue
        values.append(argument)
    return values


def _automatic_invocation(arguments: list[str]) -> bool:
    """Do not treat an option's value as an explicit command."""
    values = _positionals(arguments)
    return not values or values[0] not in COMMANDS


def _split_passthrough(arguments: list[str]) -> tuple[list[str], tuple[str, ...]]:
    """Let -- escape a missing source while retaining native-option passthrough."""
    if "--" not in arguments:
        return arguments, ()
    split = arguments.index("--")
    managed, native = arguments[:split], arguments[split + 1 :]
    values = _positionals(managed)
    missing_source = not values or (len(values) == 1 and values[0] in {"get", "archive", "inspect"})
    if missing_source and native:
        candidate = native[0]
        # Long options still mean no-source continuation with native arguments.
        # In particular, an eleven-character option typo must not become a video.
        escaped_source = not candidate.startswith("-")
        if candidate.startswith("-") and not candidate.startswith("--"):
            try:
                escaped_source = normalize_source(candidate).kind == "video"
            except SourceError:
                pass
        if escaped_source:
            return [*managed, "--", candidate], tuple(native[1:])
    return managed, tuple(native)


def _continuation_options(child: argparse.ArgumentParser) -> None:
    retry = child.add_mutually_exclusive_group()
    retry.add_argument(
        "--retry",
        action="store_true",
        default=True,
        help="include previous failed attempts (the default)",
    )
    retry.add_argument(
        "--no-retry",
        action="store_false",
        dest="retry",
        help="leave previous archive failures for a later run",
    )
    child.add_argument(
        "--repair", action="store_true", help="restore missing or recorded-damaged acquisitions"
    )


def parser(*, automatic: bool = False, json_errors: bool = False) -> argparse.ArgumentParser:
    parser_class = _JsonParser if json_errors else _Parser
    root = parser_class(
        prog="ytp",
        allow_abbrev=False,
        usage="ytp [OPTIONS] URL\n       ytp [OPTIONS]\n       ytp COMMAND [OPTIONS]",
        description="Manage yt-dlp downloads, engines, and resumable local archives.",
        epilog=(
            "Start with: ytp URL. Repeat the same command to continue. "
            "Inside an archive, ytp alone continues its saved source. "
            "Explicit controls: get, archive, inspect, sync, retry, status, audit, adopt, "
            "exclude, restore, engine, doctor, config, auth, run. "
            "Use ytp COMMAND --help for details."
        ),
    )
    root.add_argument("--version", action="version", version=f"ytp {__version__}")
    _common(root)

    def source_options(
        child: argparse.ArgumentParser, *, output: bool = True, optional: bool = False
    ) -> None:
        child.add_argument(
            "source",
            nargs="?" if optional else None,
            help="video, playlist, channel, or supported media URL",
        )
        child.add_argument(
            "--as", dest="kind", choices=KINDS, default="auto", help="explicit source intent"
        )
        child.add_argument("--auth", help="named local authentication profile")
        if output:
            child.add_argument("--to", type=Path, help="destination directory")
            child.add_argument("--recipe", choices=RECIPES, help="explicit output recipe")
            child.add_argument(
                "--plan", action="store_true", help="discover and show intent without downloading"
            )
            child.add_argument(
                "--limit", type=_positive, help="limit acquisitions after complete discovery"
            )

    if automatic:
        source_options(root, optional=True)
        _continuation_options(root)
        root.set_defaults(command="auto")
        return root

    commands = root.add_subparsers(dest="command", required=True, parser_class=parser_class)

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        child = commands.add_parser(name, help=help_text, description=help_text)
        _common(child, child=True)
        return child

    source_options(command("get", "Download media without creating an archive"))
    archive = command("archive", "Create or continue a persistent archive for a source")
    source_options(archive)
    _continuation_options(archive)
    source_options(command("inspect", "Discover source items without downloading"), output=False)
    for name in ("sync", "retry"):
        child = command(
            name,
            "Synchronize an existing archive"
            if name == "sync"
            else "Retry known archive failures without rescanning",
        )
        child.add_argument("path", type=Path, nargs="?", default=Path("."))
        child.add_argument("--all", action="store_true", help="synchronize registered archives")
        child.add_argument("--recipe", choices=RECIPES, help="acquire a separate output variant")
        child.add_argument("--auth", help="override the archive's named auth profile for this run")
        _continuation_options(child)
        child.add_argument(
            "--plan", action="store_true", help="show proposed work without modifying the archive"
        )
        child.add_argument("--limit", type=_positive)

    child = command("status", "Read archive status without network access")
    child.add_argument("path", type=Path, nargs="?", default=Path("."))
    child.add_argument("--all", action="store_true")
    child = command("audit", "Check local artifact evidence without downloading")
    child.add_argument("path", type=Path, nargs="?", default=Path("."))
    child.add_argument(
        "--hash", dest="hash_files", action="store_true", help="compute or compare SHA-256 hashes"
    )
    child.add_argument("--probe", action="store_true", help="check media structure with ffprobe")
    child.add_argument(
        "--record", action="store_true", help="record findings and new hash baselines"
    )
    child = command("adopt", "Index an existing archive without moving its media")
    child.add_argument("path", type=Path)
    child.add_argument("--source", required=True, help="source URL for future syncs")
    child.add_argument("--as", dest="kind", choices=KINDS, default="auto")
    child.add_argument("--recipe", choices=RECIPES)
    child.add_argument("--ledger", type=Path, help="legacy yt-dlp download archive file")
    child.add_argument("--auth")
    for name in ("exclude", "restore"):
        child = command(
            name,
            "Exclude an item from future work"
            if name == "exclude"
            else "Restore an excluded item to planning",
        )
        child.add_argument("item", help="extractor:id, as shown in status or JSON results")
        child.add_argument("--path", type=Path, default=Path("."))

    child = command("engine", "Install, update, pin, or roll back the yt-dlp engine")
    child.epilog = (
        "These commands manage yt-dlp. To upgrade YTP itself, update the ytpx package "
        "with its installer."
    )
    sub = child.add_subparsers(dest="action", required=True, parser_class=parser_class)
    actions = {
        "status": "Show saved selection and policy without checking executables",
        "install": "Prepare an engine if needed; reuse a usable selected generation",
        "update": "Install a fresh engine generation under the selected version policy",
        "rollback": "Select the previous generation and pin its version",
        "pin": "Install an exact yt-dlp version and hold it against automatic updates",
        "unpin": "Remove the pin so automatic updates can resume when enabled",
        "channel": "Choose the channel for future updates; does not update immediately",
    }
    for action, description in actions.items():
        action_parser = sub.add_parser(action, help=description, description=description)
        _common(action_parser, child=True)
        if action == "pin":
            action_parser.add_argument("version", help="exact yt-dlp release version")
        elif action == "channel":
            action_parser.add_argument("channel", choices=("stable", "nightly"))

    command("doctor", "Check local engine and media tools without network access or installation")
    child = command("config", "Locate, initialize, or inspect YTP configuration")
    child.add_argument("action", choices=("path", "init", "show"), default="show", nargs="?")

    child = command("auth", "Manage references to browser or exported cookies")
    sub = child.add_subparsers(dest="action", required=True, parser_class=parser_class)
    for action in ("list", "set", "remove"):
        action_parser = sub.add_parser(action)
        _common(action_parser, child=True)
        if action != "list":
            action_parser.add_argument("name")
        if action == "set":
            group = action_parser.add_mutually_exclusive_group(required=True)
            group.add_argument("--browser", help="yt-dlp browser specification, e.g. firefox")
            group.add_argument(
                "--cookies", type=Path, help="Netscape cookies file outside the archive"
            )
    child = command("run", "Pass arguments directly to the selected yt-dlp engine")
    child.add_argument(
        "--native-config",
        type=Path,
        action="append",
        default=[],
        help="explicit native yt-dlp config file",
    )
    child.add_argument("--auth", help="named local authentication profile")
    return root


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)


class _JsonParser(_Parser):
    def error(self, message: str) -> Never:
        raise YTPError(message)


def _human(message: object) -> None:
    print(redact(str(message)))


def _print_doctor(result: dict[str, Any]) -> None:
    _human(f"YTP {result['ytp']} (Python {result['python']})")
    engine = result["engine"]
    health = engine["health"]
    if health["status"] == "healthy":
        _human(f"Engine: {engine['provider']} yt-dlp {health['version']}; local checks passed.")
    elif health["status"] == "uninstalled":
        _human("Engine: not installed yet.")
    else:
        _human(f"Engine: unavailable. {health['error']}")
    for name, label in (("ffmpeg", "FFmpeg"), ("ffprobe", "ffprobe")):
        tool = result["dependencies"][name]
        if tool["available"]:
            _human(f"{label}: {tool['version'] or 'available'} ({tool['path']})")
        else:
            _human(f"{label}: unavailable. {tool['error']}")
    if result.get("uv_module_available"):
        _human("Installer: uv is available in YTP's Python environment.")
    elif result.get("uv"):
        _human(f"Installer: uv is available at {result['uv']}.")
    elif engine["provider"] == "managed":
        _human("Installer: uv is unavailable; reinstall the ytpx package.")
    config = result["config"]
    _human(
        f"Config: {config}"
        if result["config_exists"]
        else f"Config: defaults; optional file {config}"
    )
    _human(f"Data: {result['data_dir']}")
    notes = [note for note in result["notes"] if note != health.get("error")]
    if notes:
        _human("Next steps:")
        for note in notes:
            _human(f"  {note}")


def _print_engine_status(result: dict[str, Any]) -> None:
    if result["provider"] == "system":
        _human("Engine: system installation, managed by its external installer.")
        _human(f"Executable: {result['executable']}")
        _human("Executable health is not checked here; use 'ytp doctor'.")
        return
    current = result.get("current_manifest")
    if result.get("current_error"):
        _human(f"Current engine: unavailable. {result['current_error']}")
    elif current:
        _human(f"Current engine: managed yt-dlp {current['version']}.")
    else:
        _human("Engine: no managed engine selected; 'ytp engine install' prepares one.")
    _human(f"Channel: {result['channel']}")
    pin = result.get("pin")
    _human(f"Pin: {pin}" if pin else "Pin: none")
    if pin:
        _human("Automatic updates: paused by the pin.")
    elif result["auto_update"]:
        hours = result["update_interval"] / 3600
        _human(f"Automatic update checks: every {hours:g} hours during network operations.")
    else:
        _human("Automatic updates: disabled in configuration.")
    previous = result.get("previous_manifest")
    if previous:
        _human(f"Previous selection: yt-dlp {previous['version']}.")
    elif result.get("previous_error"):
        _human(f"Previous selection: unavailable. {result['previous_error']}")
    if result.get("last_error"):
        _human(f"Last engine operation: {result['last_error']}")
    _human(f"Engine storage: {result['home']}")
    _human("Executable health is not checked here; use 'ytp doctor'.")


def _print_locations(result: dict[str, Any]) -> None:
    if "archive" in result:
        _human(f"Archive: {result['archive']}")
    if "destination" in result and result["destination"] != result.get("archive"):
        _human(f"Destination: {result['destination']}")


def _print_plan(result: dict[str, Any]) -> None:
    _human("Plan only; no media downloaded or archive changes saved.")
    _print_locations(result)
    if result.get("recipe"):
        _human(f"Selected recipe: {result['recipe']}")
    if result.get("variant") and result["variant"] != result.get("recipe"):
        _human(f"Selected variant: {result['variant']}")
    if result.get("default_recipe"):
        _human(f"Archive default recipe: {result['default_recipe']}")
    discovery = result.get("discovery")
    if discovery is not None:
        completeness = "complete" if discovery.get("complete") else "partial"
        _human(f"Fresh discovery: {len(discovery.get('items', []))} observations; {completeness}.")
    else:
        _human("Fresh discovery: not run; using stored work.")
    if "projected_work" in result:
        selected = result["projected_work"]
        if selected is None:
            _human("The next selection cannot be determined before adoption or repair recovery.")
            selected = result.get("known_work", [])
            label = "Stored work before recovery"
        else:
            label = "Selected items"
    elif "known_work" in result:
        selected, label = result["known_work"], "Stored selection"
    elif "items" in result:
        selected, label = result["items"], "Selected items"
    else:
        selected, label = (discovery or {}).get("items", []), "Observed items"
    _human(f"{label}: {len(selected)}")
    if result.get("stopped"):
        _human(f"This run would stop: {result['stopped']}.")
    for warning in result.get("projection_warnings", []):
        _human(f"Preview limitation: {warning}")
    for item in selected[:20]:
        title = item.get("title") or item.get("id") or item.get("item_key") or "Untitled item"
        key = item.get("item_key") or item.get("id")
        detail = f" [{key}]" if key and key != title else ""
        if item.get("repair_needed"):
            detail += "; repair"
        live = {"is_live": "live", "is_upcoming": "upcoming", "post_live": "still processing"}
        if item.get("live_status") in live:
            detail += f"; {live[item['live_status']]}; deferred"
        _human(f"  {title}{detail}")
        if item.get("output_stem"):
            provisional = " (provisional)" if item.get("output_bound") is False else ""
            _human(f"    Output stem: {item['output_stem']}{provisional}")
    if len(selected) > 20:
        _human(f"Showing 20 of {len(selected)} items; use --json for the full plan.")
    if discovery:
        for error in discovery.get("errors", []):
            _human(f"Discovery: {error.get('message') or error.get('error_message') or error}")


def _print_archive_status(result: dict[str, Any]) -> None:
    counts = (
        ", ".join(f"{count} {state}" for state, count in result["acquisitions"].items())
        or "none yet"
    )
    _human(f"{result['items']} known items; acquisitions: {counts}.")
    default_recipe = result.get("default_recipe", result.get("recipe"))
    if default_recipe:
        _human(f"Archive default recipe: {default_recipe}")
    for recipe, states in result.get("acquisitions_by_recipe", {}).items():
        description = ", ".join(f"{count} {state}" for state, count in states.items())
        _human(f"  {recipe}: {description}")
    unacquired = result.get("unacquired", {})
    if any(unacquired.values()):
        _human(
            "Known items without an acquisition record: "
            f"{unacquired.get('pending', 0)} pending; {unacquired.get('deferred', 0)} deferred."
        )
    _human(
        f"{result['missing']} acquisitions with missing or damaged artifacts; "
        f"{result['excluded']} excluded."
    )
    scan = result.get("last_scan")
    if scan:
        _human(
            f"Last enumeration: {scan['observed_at']} "
            f"({'finished' if scan['complete'] else 'partial'})."
        )
    last_run = result.get("last_run")
    if last_run:
        _human(
            f"Last run: {last_run['status']} "
            f"({last_run.get('finished_at') or last_run['started_at']})."
        )
        summary = last_run.get("summary") or {}
        if summary.get("recipe"):
            _human(f"  Recipe: {summary['recipe']}")
        if summary.get("variant") and summary["variant"] != summary.get("recipe"):
            _human(f"  Variant: {summary['variant']}")
        if "planned" in summary:
            _human(
                f"  {summary.get('succeeded', 0)} acquired, {summary.get('failed', 0)} failed, "
                f"{summary.get('deferred', 0)} deferred, "
                f"{summary.get('policy_excluded', 0)} excluded by policy; "
                f"{summary['planned']} planned."
            )
        if summary.get("stopped"):
            _human(f"  Stopped: {summary['stopped']}.")
        if last_run.get("summary_error"):
            _human(f"  {last_run['summary_error']}")
        for failure in summary.get("preparation_failures", []):
            _human(
                f"Preparation failed: {failure['item_key']} [{failure['recipe']}]; "
                f"{failure['error_category']}; {failure['error_message']}"
            )
        preparation_total = summary.get("preparation_failures_total", 0)
        if preparation_total > len(summary.get("preparation_failures", [])):
            _human(
                f"Showing {len(summary['preparation_failures'])} of "
                f"{preparation_total} preparation failures from the last run."
            )
        if summary.get("preparation_failures"):
            _human("Run 'ytp' from this archive to retry preparation during the next normal sync.")
    for item in result.get("missing_items", []):
        _human(f"Needs repair: {item['item_key']} [{item['recipe']}]")
        artifacts = item.get("artifacts", [])
        if not artifacts:
            for problem in item.get("problems", []):
                _human(f"  {problem}")
        for artifact in artifacts:
            problems = ", ".join(artifact.get("problems", [])) or artifact["state"]
            _human(f"  {artifact['path']}: {problems}")
    for exclusion in result.get("excluded_items", []):
        _human(
            f"Excluded: {exclusion['item_key']}; {exclusion['reason']} "
            f"(since {exclusion['excluded_at']})"
        )
    for failure in result.get("failures", []):
        recipe = f" [{failure['recipe']}]" if failure.get("recipe") else ""
        _human(
            f"{failure['item_key']}{recipe}: {failure['error_category']}; "
            f"{failure['error_message']}"
        )


def _print_result(result: Any, machine: bool) -> None:
    if machine:
        print(json.dumps({"schema_version": 1, "result": result}, ensure_ascii=False, default=str))
        return
    if isinstance(result, list):
        for item in result:
            _print_result(item, False)
        return
    if not isinstance(result, dict):
        print(sanitize_text(str(result)))
        return
    if "ytp" in result and "dependencies" in result and "engine" in result:
        _print_doctor(result)
        return
    if "provider" in result and "home" in result:
        _print_engine_status(result)
        return
    if "provider" in result and "version" in result and "generation" in result:
        _human(f"Using {result['provider']} yt-dlp {result['version']}.")
        return
    if result.get("plan"):
        _print_plan(result)
        return
    _print_locations(result)
    if "error" in result:
        _human(f"Error: {result['error']}")
        return
    if "planned" in result:
        print(
            f"{result['succeeded']} acquired, {result['failed']} failed, "
            f"{result['deferred']} deferred, "
            f"{result.get('policy_excluded', 0)} excluded by policy; {result['planned']} planned."
        )
        if result.get("stopped"):
            print(
                f"Stopped: {sanitize_text(result['stopped'])}. "
                "Remaining work is available for a later run."
            )
        for item in result.get("results", []):
            if item.get("error_message"):
                print(redact(str(item["error_message"])))
        if result.get("preparation_failures"):
            _human("Run 'ytp' from this archive to retry preparation during the next normal sync.")
        for error in result.get("discovery_errors", []):
            print(
                "Discovery: "
                + redact(str(error.get("message") or error.get("error_message") or error))
            )
        return
    if "acquisitions" in result:
        _print_archive_status(result)
        return
    print(redact(json.dumps(result, ensure_ascii=False, indent=2, default=str)))


def _has_failure(result: dict) -> bool:
    discovery = result.get("discovery")
    return bool(
        result.get("failed")
        or result.get("stopped")
        or result.get("discovery_complete") is False
        or (isinstance(discovery, dict) and discovery.get("complete") is False)
    )


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments and not (Path.cwd() / ".ytp/archive.json").is_file():
        parser(automatic=True).print_help()
        return 0
    arguments, passthrough = _split_passthrough(arguments)
    # The native argument vector cannot enable the wrapper's output mode.
    cli = parser(automatic=_automatic_invocation(arguments), json_errors="--json" in arguments)
    try:
        args = cli.parse_args(arguments)
        if passthrough and args.command not in {"auto", "get", "archive", "sync", "retry", "run"}:
            cli.error(
                "arguments after -- are supported with a source, get, archive, sync, retry, and run"
            )
    except YTPError as error:
        print(json.dumps({"schema_version": 1, "error": redact(str(error))}, ensure_ascii=False))
        return 2
    try:
        # Locating or initializing a config must remain available while its
        # contents are missing or invalid. Consumers still validate settings.
        if args.command == "config" and args.action in {"path", "init"}:
            path = (args.config or config_path()).expanduser().resolve()
            if args.action == "path":
                _print_result(str(path), bool(args.json))
                return 0
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with path.open("x", encoding="utf-8", newline="\n") as file:
                    file.write(DEFAULT_CONFIG)
            except FileExistsError:
                raise YTPError(f"Configuration already exists: {path}") from None
            _print_result({"config": str(path), "created": True}, bool(args.json))
            return 0
        settings = load_settings(args.config, data_dir=args.data_dir)
        if args.system_certs is not None:
            settings = replace(settings, system_certs=args.system_certs)
        app = Application(
            settings,
            offline=bool(args.offline),
            history=not args.no_history,
            progress=lambda text: print(redact(text), file=sys.stderr, flush=True),
        )
        result: Any
        code = 0
        match args.command:
            case "auto" | "get" | "archive":
                method = (
                    app.acquire
                    if args.command == "auto"
                    else app.get
                    if args.command == "get"
                    else app.archive
                )
                continuation = (
                    {"retry": args.retry, "repair": args.repair} if args.command != "get" else {}
                )
                result = method(
                    args.source,
                    kind=args.kind,
                    to=args.to,
                    recipe=args.recipe,
                    auth=args.auth,
                    plan=args.plan,
                    limit=args.limit,
                    extra_args=passthrough,
                    **continuation,
                )
                code = int(_has_failure(result))
            case "inspect":
                discovery = app.inspect(args.source, args.kind, args.auth)
                result = asdict(discovery)
                code = int(not discovery.complete)
            case "sync" | "retry":
                if args.all and args.path != Path("."):
                    raise YTPError("Choose a path or --all, not both")
                paths = app.registered_archives() if args.all else [args.path]
                if not paths:
                    raise YTPError("No registered archives; create or adopt one first")
                outcomes = []
                for path in paths:
                    try:
                        outcome = app.sync(
                            path,
                            retry=args.retry,
                            repair=args.repair,
                            plan=args.plan,
                            auth=args.auth,
                            recipe=args.recipe,
                            limit=args.limit,
                            discover=args.command != "retry",
                            extra_args=passthrough,
                        )
                    except (YTPError, OSError) as error:
                        if not args.all:
                            raise
                        outcome = {"archive": str(path), "failed": 1, "error": redact(str(error))}
                    outcomes.append(outcome)
                    if _has_failure(outcome):
                        code = 1
                    if app.circuit.reason:
                        break
                result = outcomes if args.all else outcomes[0]
            case "status":
                if args.all and args.path != Path("."):
                    raise YTPError("Choose a path or --all, not both")
                paths = app.registered_archives() if args.all else [args.path]
                result = []
                for path in paths:
                    try:
                        result.append(Archive.open(path).status())
                    except (YTPError, OSError) as error:
                        if not args.all:
                            raise
                        result.append({"archive": str(path), "error": redact(str(error))})
                        code = 1
                if not args.all:
                    result = result[0]
            case "audit":
                ffprobe = None
                if args.probe:
                    selected = media_tools(settings.ffmpeg_location)["ffprobe"]
                    if not selected.available:
                        raise YTPError(
                            f"{selected.error}. Install FFmpeg or correct download.ffmpeg_location."
                        )
                    ffprobe = selected.path
                result = Archive.open(args.path).audit(
                    hash_files=args.hash_files,
                    probe=args.probe,
                    repair=args.record,
                    ffprobe_location=ffprobe,
                )
                code = int(bool(result["issues"]))
            case "adopt":
                result = app.adopt(
                    args.path,
                    args.source,
                    kind=args.kind,
                    recipe=args.recipe,
                    ledger=args.ledger,
                    auth=args.auth,
                )
            case "exclude" | "restore":
                archive = Archive.open(args.path)
                if args.command == "exclude":
                    archive.exclude(args.item)
                else:
                    archive.restore(args.item)
                result = {"archive": str(archive.root), "item": args.item, "action": args.command}
            case "engine":
                if args.offline and args.action in {"install", "update", "pin"}:
                    raise YTPError("Engine installation needs the network; omit --offline")
                match args.action:
                    case "status":
                        result = app.manager.status()
                    case "install":
                        result = asdict(app.manager.resolve())
                    case "update":
                        result = asdict(app.manager.update())
                    case "rollback":
                        result = asdict(app.manager.rollback())
                    case "pin":
                        result = asdict(app.manager.pin_version(args.version))
                    case "unpin":
                        app.manager.unpin()
                        result = app.manager.status()
                    case "channel":
                        app.manager.set_policy(channel=args.channel)
                        result = app.manager.status()
            case "doctor":
                engine = app.manager.health()
                dependencies = media_tools(settings.ffmpeg_location, probe=True)
                result = {
                    "ytp": __version__,
                    "python": sys.version.split()[0],
                    "config": str(settings.config_file),
                    "config_exists": settings.config_file.is_file(),
                    "data_dir": str(settings.data_dir),
                    "network": {"system_certs": settings.system_certs},
                    "engine": engine,
                    "ffmpeg": dependencies["ffmpeg"].path
                    if dependencies["ffmpeg"].available
                    else None,
                    "ffprobe": dependencies["ffprobe"].path
                    if dependencies["ffprobe"].available
                    else None,
                    "dependencies": {name: asdict(tool) for name, tool in dependencies.items()},
                    "uv": shutil.which("uv"),
                    "uv_module_available": importlib.util.find_spec("uv") is not None,
                    "authentication_profiles": sorted(settings.auth_profiles()),
                    "notes": [],
                }
                if not result["ffmpeg"]:
                    result["notes"].append(
                        "Install FFmpeg to merge streams, remux containers, or convert audio."
                    )
                if not result["ffprobe"]:
                    result["notes"].append("Install ffprobe to run 'ytp audit --probe'.")
                if settings.ffmpeg_location and any(
                    not tool.available for tool in dependencies.values()
                ):
                    result["notes"].append("Correct the explicit download.ffmpeg_location setting.")
                    code = 1
                health = engine["health"]
                if health["status"] == "uninstalled":
                    result["notes"].append(
                        "The first download installs the managed engine; "
                        "'ytp engine install' does it now."
                    )
                elif health["status"] == "broken":
                    code = 1
                    result["notes"].append(health["error"])
                if engine.get("last_error"):
                    result["notes"].append(
                        "The last engine operation reported an error; inspect 'ytp engine status'."
                    )
            case "config":
                result = {
                    **asdict(settings),
                    "auth": {
                        name: list(profile) for name, profile in settings.auth_profiles().items()
                    },
                }
            case "auth":
                match args.action:
                    case "list":
                        result = {
                            name: list(profile)
                            for name, profile in settings.auth_profiles().items()
                        }
                    case "set":
                        if args.cookies:
                            path = args.cookies.expanduser().resolve()
                            if not path.is_file():
                                raise YTPError("Cookies file does not exist")
                            profile = {"cookies_file": str(path)}
                        else:
                            profile = {"browser": args.browser}
                        save_auth(settings, args.name, profile)
                        result = {
                            "profile": args.name,
                            "saved": True,
                            "method": next(iter(profile)),
                        }
                    case "remove":
                        save_auth(settings, args.name, None)
                        result = {"profile": args.name, "removed": True}
            case "run":
                if args.json:
                    raise YTPError(
                        "Raw run inherits yt-dlp output; --json is available on managed commands"
                    )
                if args.offline:
                    raise YTPError(
                        "Raw run can access the network and is unavailable with --offline"
                    )
                if not passthrough:
                    raise YTPError("Use 'ytp run -- YT_DLP_ARGUMENTS', e.g. 'ytp run -- --help'")
                native_args = []
                for native in args.native_config:
                    native = native.expanduser()
                    if not native.is_file():
                        raise YTPError(f"Explicit native config does not exist: {native}")
                    native_args.extend(("--config-locations", str(native.resolve())))
                auth_args = settings.auth_args(args.auth)
                engine = app.manager.resolve()
                app.manager.maybe_update_background()
                command = [
                    *engine.command,
                    "--ignore-config",
                    *system_certificate_args(settings.system_certs),
                    *native_args,
                    *auth_args,
                ]
                command.extend(passthrough)
                return run_raw(command)
            case _:
                raise YTPError("Unknown command")
        _print_result(result, bool(args.json))
        return code
    except KeyboardInterrupt:
        message = "Interrupted. Partial files and archive work are retained for the next run."
        if args.json:
            print(json.dumps({"schema_version": 1, "error": message}, ensure_ascii=False))
        else:
            print(message, file=sys.stderr)
        return 130
    except (YTPError, OSError) as error:
        message = redact(str(error))
        if args.json:
            print(json.dumps({"schema_version": 1, "error": message}, ensure_ascii=False))
        else:
            print(f"ytp: {message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
