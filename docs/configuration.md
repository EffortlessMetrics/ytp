# Configuration

YTP starts with defaults. `config path` reports the TOML path, `config init`
creates a commented file without overwriting one, and `config show` reports
resolved settings. Explicitly requested missing files, unknown settings, and
invalid types are errors.

```toml
schema_version = 1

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

## Authentication references

`auth set NAME --browser BROWSER` accepts yt-dlp's browser specification.
`auth set NAME --cookies FILE` references an existing Netscape cookies file.
A profile has exactly one method. `auth list` shows names/methods. `auth remove`
removes a local reference; if the same name also has a TOML definition, that
configured fallback becomes visible again.

`ytp CHANNEL_URL --auth NAME` and `archive --auth NAME` save the profile name in
the archive. `ytp --auth NAME` or `sync --auth NAME` overrides it for that run.
Browser extraction occurs through yt-dlp and can be
repeated by the current per-item execution model. A separately maintained
exported cookies file can avoid that overhead on large runs. Cookies do not
guarantee access through every age, membership, bot, or platform restriction.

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
`schema_version = 1` on stdout; progress goes to stderr. Raw execution inherits
yt-dlp's streams and rejects managed `--json`.

Doctor also returns `1` for an unusable selected engine or an unusable media tool
at an explicit `download.ffmpeg_location`. Without an explicit media-tool
location, unavailable FFmpeg or ffprobe produces informational notes. A default
managed engine that has never been installed is also informational. Size-policy
exclusions have their own `policy_excluded` count and do not make an otherwise
successful download run fail.

`--offline` refuses network workflows. Status, audit, configuration, and local
engine status already operate offline. `--no-history` disables that invocation's
optional receipt. The last 20 compact receipts are retained by default, without
raw stderr, cookie contents, full argument vectors, or format URLs. Redaction is
best-effort. Archives contain source URLs, metadata, titles, and local paths;
review them before sharing.
