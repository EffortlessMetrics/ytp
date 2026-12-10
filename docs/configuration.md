# Configuration

YTP starts with defaults. `config path` reports the selected TOML path without
reading its contents, so it remains available when a file is missing or invalid.
`config init` creates a commented file without overwriting one, and `config show`
reports resolved settings. Commands that use settings reject explicitly requested
missing files, unknown settings, and invalid types.

For first-time setup, upgrades, and locating FFmpeg on Windows, use
[installation](installation.md). This page follows the development tree;
[the a5 version](https://github.com/EffortlessMetrics/ytp/blob/v0.1.0a5/docs/configuration.md)
matches the published `0.1.0a5` package.

```toml
schema_version = 1

[network]
system_certs = false

[engine]
provider = "managed"
channel = "stable"
auto_update = true
update_interval_hours = 24
# pin = "EXACT_VERSION"
# plugin_dirs = ["/path/to/explicit/plugin-root"]

[download]
recipe = "original"
# directory = "/path/to/downloads"
# ffmpeg_location = "/path/to/ffmpeg/bin"

[archive]
# root = "/path/to/archives"
attempt_delay = 2.0
failure_threshold = 3
subtitle_languages = ["en.*"]

[auth.personal]
browser = "firefox"
```

Relative TOML paths resolve against that file's directory. `--to` overrides
configured destinations. One-off jobs otherwise use the current directory;
archives use the current directory itself unless an archive root is explicitly
configured. That configured root contains source-specific directories. Continuing
an archive with `ytp` alone or `sync` requires an existing marker
and database and does not recreate an absent or unmounted archive.

`download.recipe` sets the default for one-off jobs and newly created archives.
An existing archive keeps the default recipe saved at creation. Passing
`--recipe` to a later run selects an output for that run without replacing the
archive's saved default. Extra output options persist separately for each recipe;
see [saved recipes and variants](archives.md#identity-occurrences-and-output-variants).

## Locations

| Setting | Default |
| --- | --- |
| Windows config | `%APPDATA%/ytp/config.toml` |
| Linux/macOS config | `$XDG_CONFIG_HOME/ytp/config.toml`, or `~/.config/ytp/config.toml` |
| Windows data | `%LOCALAPPDATA%/ytp` |
| macOS data | `~/Library/Application Support/ytp` |
| Linux data | `$XDG_DATA_HOME/ytp`, or `~/.local/share/ytp` |

`YTP_CONFIG` or `--config FILE` selects configuration. `YTP_DATA_DIR` or
`--data-dir DIR` selects local engine, policy, auth-reference, registry, and
receipt storage. Ancestor project configuration is not implicitly loaded.
Managed installation disables ambient uv configuration while retaining relevant
proxy/certificate environment settings.

## Certificate trust

`network.system_certs = false` keeps each upstream component's default trust
policy. Managed yt-dlp uses certifi's CA bundle; uv uses its bundled roots unless
an explicit certificate environment setting overrides them. The Python metadata
update check already uses its verified default certificate paths.

If a connection uses a CA trusted by your system, select that trust explicitly:

```sh
ytp --system-certs youtube.com/@CHANNEL
ytp engine install --system-certs
```

Set `[network] system_certs = true` to persist that choice. `--system-certs` and
`--no-system-certs` override it for one invocation. The choice applies to managed
discovery and acquisition, raw `run`, engine installation, and the detached
background updater. It does not change archive identity or acquisition variants.

The setting selects yt-dlp's
[`--compat-options no-certifi`](https://github.com/yt-dlp/yt-dlp#differences-in-default-behavior)
and uv's [system certificate trust](https://docs.astral.sh/uv/concepts/authentication/certificates/).
Certificate and hostname verification remain enabled. YTP does not automatically
change trust policy after a failure. An expired certificate or wrong hostname
still fails with system trust selected.

The verified default paths honor `SSL_CERT_FILE` and `SSL_CERT_DIR` where supported
by the selected runtime; uv also accepts those variables. Use absolute paths,
because managed subprocesses can run from different directories. `REQUESTS_CA_BUNDLE`
alone does not configure yt-dlp's own TLS context. System-provided engines retain
their upstream implementation of certificate trust.

Certificate verification failures have category `tls`. They stop further
channel-section probes and the current acquisition run while retaining the
underlying error and relevant trust guidance. `doctor` reports the configured
`network.system_certs` value without making a remote TLS request.

## Engine policy

Each run uses one fixed engine generation. After an online operation resolves
that engine, YTP can launch a bounded background update check, at most once per
configured interval. A validated replacement becomes current for later runs;
a failed update retains the working generation. There is no continuously running
service.

Choose the command for the policy change you intend:

| Command | Effect |
| --- | --- |
| `ytp engine status` | Read saved policy and generation information without probing executables. |
| `ytp doctor` | Probe the selected engine locally without installing, updating, or activating a fallback. |
| `ytp engine install` | Prepare an engine under the selected channel and pin policy. |
| `ytp engine update` | Refresh the managed engine and its dependencies under that policy. |
| `ytp engine pin VERSION` | Install/select an exact version and suppress automatic upgrades. |
| `ytp engine unpin` | Remove the active pin so ordinary channel updates can resume. |
| `ytp engine channel nightly` | Select nightly releases for subsequent updates; an existing pin still takes precedence. |
| `ytp engine channel stable` | Select stable releases for subsequent updates; an existing pin still takes precedence. |
| `ytp engine rollback` | Select the previous validated generation and pin its version. |

Replace `VERSION` with the desired exact version. Changing a channel does not
immediately install a generation; run `ytp engine update` when you want to apply
that selection. Explicit updates refresh the dependency stack, while automatic
checks avoid reinstalling an unchanged yt-dlp release. Updating the engine is
separate from [updating the YTP application](installation.md#update-ytp).

Engine commands persist explicit pin/channel choices together with the current
and previous generations in `engine/state.json` (schema 2). These explicit
choices override TOML defaults; an ordinary install does not freeze those
defaults. `engine unpin` removes the active pin. Legacy `policy.json` and schema-1
state are read without mutation and imported on the next successful state write.
Once schema-2 state exists, it is authoritative; editing the old policy file no
longer changes engine selection.
Qualified old generations are retained so active runs keep working. They are
not automatically garbage-collected in this release.

## System provider and plugins

```toml
[engine]
provider = "system"
executable = "/path/to/yt-dlp"
```

The system provider checks the executable without updating or replacing it.
`doctor` probes the selected engine locally and fails if an explicit selection
cannot run. It does not install, update, activate a fallback, or migrate state.
`engine status` is a passive inventory and does not claim the executable works.
Its runtime and JavaScript support remain the external installer's responsibility.
Explicit plugin directories follow [yt-dlp's plugin
layout](https://github.com/yt-dlp/yt-dlp#plugins). Ambient plugin discovery is
disabled. Plugins are executable code and require deliberate configuration;
YTP does not automatically install third-party plugin packages or their dependencies.
A missing configured plugin directory is reported before engine fallback or
installation; installing another generation cannot repair that path. Passive
`engine status` remains available, and `doctor` reports the configuration failure
without changing engine state.

## Authentication references

`auth set NAME --browser BROWSER` accepts yt-dlp's browser specification.
`auth set NAME --cookies FILE` references an existing Netscape cookies file.
A profile has exactly one method. `auth list` shows names/methods. `auth remove`
removes a local reference; if the same name also has a TOML definition, that
configured fallback becomes visible again.

Browser specifications use `BROWSER[+KEYRING][:PROFILE][::CONTAINER]`, for example
`firefox:./profiles/work::Work` or `chrome+gnomekeyring:Profile 1`. An explicit
profile path in TOML resolves against the configuration file's directory.
`auth set` resolves profile paths against its current directory before saving
the reference, so later discovery and downloads use the same profile from any
working directory. Bare profile names retain yt-dlp's browser-specific lookup.
An older saved reference containing a relative browser path must be re-saved
with `auth set` from the intended directory; its original base was not recorded.

`ytp CHANNEL_URL --auth NAME` and `archive --auth NAME` save the profile name in
the archive. `ytp --auth NAME` or `sync --auth NAME` overrides it for that run.
Browser extraction occurs through yt-dlp and can be
repeated by the current per-item execution model. A separately maintained
exported cookies file can avoid that overhead on large runs. yt-dlp reads and
rewrites that file with its resulting cookie jar, including cookies returned by
the source; use a dedicated export when the original must stay unchanged. Cookies do not
guarantee access through every age, membership, bot, or platform restriction.

Managed jobs receive rich metadata through a private pipe and remove cookie
fields and request-header maps recursively before writing new `.info.json`
sidecars. They disable upstream information-JSON writing and attachment, even
with `--embed-metadata`; ordinary title/artist/chapter embedding remains available.
Malformed or oversized structured events are not copied into logs.

New sidecars are published atomically without replacing another file, including
a file created by a different program while YTP prepares its write. If the
filesystem cannot support safe publication, the job reports a disk failure and
retains acquired media instead of overwriting a competing file.

Existing sidecars and media attachments are not rewritten. A file acquired by an
earlier version or raw `run` can therefore still contain cookies. This change does
not sanitize arbitrary source text, signed URLs, or an existing archive, and raw
`run` continues to follow the native options you supply.

Before reusing an existing information sidecar, YTP requires a regular file no
larger than 16 MiB containing a JSON object with the matching media ID. An existing
extractor identity, and an existing webpage URL for a generic extractor, must
also agree with the current extraction. Older sidecars containing only the
matching ID remain supported. Invalid or conflicting sidecars are preserved and
reported as failures, rather than counted as acquired metadata. Inspect the file
or choose a different destination before retrying.

## Extra options and variants

Managed arguments after `--` allow explicit format selection/sorting, subtitle
languages/formats, selected sidecar/embed flags, rate limits, and size limits.
The exact allowlist is in `runner.validate_extra_args`. Abbreviations and compact
short forms are rejected. Paths, configuration loading, execution hooks, source
expansion, archive files, and completion printing stay under YTP's control.

Archive output options persist per base recipe. Changed options create a
fingerprinted acquisition variant; files from unrelated intent cannot satisfy
it. A plain later sync keeps the saved options. Equivalent-but-different argument
vectors may conservatively create different variants. Storage is not deduplicated
across variants. One-off nondefault recipes/options also get distinct filenames.

## Output, exit status, and history

| Code | Meaning |
| --- | --- |
| `0` | Requested work, local read, or plan completed |
| `1` | Partial discovery, acquisition failure, circuit stop, or audit issues |
| `2` | Invalid input/configuration, missing dependency/state, or command error |
| `130` | User interruption |

Raw `run` preserves the child exit code. Managed `--json` emits one document with
`schema_version = 1` on stdout; progress goes to stderr. Argument errors and
user interruption use the same `error` envelope, with exit codes `2` and `130`
respectively. Explicit `--help` and `--version` keep their normal text output.
Only a wrapper `--json` selects this mode; a native argument after `--` does not.
Raw execution inherits yt-dlp's streams and rejects managed `--json`.

`adopt` returns `0` when its best-effort scan completes, including when inputs
were skipped. Automation using `--json` should check `invalid` for rejected
sidecar candidates, `ledger_invalid` for malformed ledger entries, and `errors`
for sidecar paths and diagnostics if every input must be accepted. A ledger that
is unreadable, nonregular, or not UTF-8 still produces exit code `2`, as do other
command errors.

Doctor also returns `1` for an unusable selected engine or an unusable media tool
at an explicit `download.ffmpeg_location`. Without an explicit media-tool
location, unavailable FFmpeg or ffprobe produces informational notes. A default
managed engine that has never been installed is also informational. Size-policy
exclusions have their own `policy_excluded` count and do not make an otherwise
successful download run fail.

`--offline` refuses network workflows. `retry PATH --plan --offline` previews
stored work without discovery or engine installation; ordinary `sync --plan`
combines fresh observations with stored state without saving them. Its JSON
`projected_work` is the selected work and `known_work` is the earlier saved-state
view. Pending adoption or repair produces a null projection with explanatory
`projection_warnings`. See [archive previews](archives.md#discovery-and-acquisition-are-separate)
for interruption and provisional-path behavior.

Status, audit, configuration, and local engine
status already operate offline. `sync --all` and `retry --all` report an
inaccessible or corrupt archive and continue with later registered archives;
expected local failures return exit code `1`, and shared circuit stops still
end the batch. `--no-history` disables that invocation's
optional receipt. The last 20 compact receipts are retained by default, without
raw stderr, cookie contents, full argument vectors, or format URLs. Redaction is
best-effort. Archives contain source URLs, metadata, titles, and local paths;
review them before sharing.
