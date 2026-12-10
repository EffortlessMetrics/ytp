# YTP

**Use yt-dlp without maintaining a collection of scripts.** YTP manages the
download engine, provides explicit output recipes, and keeps local state to
resume and repair archives of videos, playlists, and channels.

This is the **0.1.0a5 alpha** of the Python rewrite. It uses Python 3.15
and Astral's uv, Ruff, and ty. The project began with shell and Rust implementations
in 2024; this repository contains the new implementation.

## Install

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
[FFmpeg](https://ffmpeg.org/download.html). The package installation command for
this alpha is:

```sh
uv tool install --upgrade --python 3.15 ytpx==0.1.0a5
ytp doctor
```

Source installation:

```sh
uv tool install --python 3.15 https://github.com/EffortlessMetrics/ytp/archive/refs/heads/main.tar.gz
ytp doctor
```

uv supplies the requested Python version. The first operation that needs yt-dlp
installs a separate managed engine, including Deno and yt-dlp's JavaScript
support package. `ytp engine install` prepares it ahead of time. FFmpeg remains
an external dependency; doctor reports executable paths, versions, and problems.

The Python distribution is **`ytpx`**. The installed command and Python module
are **`ytp`**.

Earlier source installations of this project may be registered with uv as `ytp`
or `effortless-ytp`. Check `uv tool list` and remove the old registration with
`uv tool uninstall ytp` or `uv tool uninstall effortless-ytp`, as appropriate,
before installing `ytpx`. These installations provide the same `ytp` command,
so the old executable can prevent the new installation. Archives and managed
engines live separately from the tool installation.

If needed, run `uv tool update-shell` and reopen the terminal. An older Rust
`ytp` can also appear earlier on PATH. Check which executable your shell resolves
with `Get-Command ytp` in PowerShell or `command -v ytp` in a POSIX shell, then
remove the older installation through its original installer.

## Start here

```sh
# One video, saved in the current directory.
ytp youtu.be/VIDEO_ID

# An explicit audio conversion.
ytp youtu.be/VIDEO_ID --recipe mp3

# Start or continue a channel archive in the current directory.
ytp youtube.com/@CHANNEL

# Inside that archive, the saved source and settings are enough.
ytp
ytp status
```

Replace the example identifiers with your channel or video. YouTube links work
with or without `https://`. Simple channel URLs and query-free short links do
not need quotes. Quote query-string URLs and paths containing spaces; the shell
interprets characters such as `?` and `&` before YTP receives them. For a handle
alone, use `ytp "@CHANNEL"` in PowerShell, where a leading `@` means splatting.
Bash and zsh also accept `ytp @CHANNEL`. See [shell arguments](https://github.com/EffortlessMetrics/ytp/blob/main/docs/cli.md).

YTP recognizes the source: a video is a one-off download; a channel, section, or
playlist creates or continues a persistent archive. A channel includes videos,
Shorts, and streams.

Repeat the same command to discover new items, resume unfinished work, and retry
failed acquisitions. Completed archive acquisitions are reused. There is no
separate start or resume mode to select. Each invocation makes a bounded attempt;
site blocks and repeated shared failures still stop the run.

Archives use the current directory by default. `--to PATH` selects another one;
an explicitly configured archive root retains its source-specific directories.
Each collection archive owns its directory, so a different collection needs a
different directory. Existing matching media with information sidecars can be
indexed during initial creation; unrelated files and nested YTP archives are left
alone. Custom output-option variants require their own acquisitions.

### Source intent

| Input | Default behavior | Explicit control |
| --- | --- | --- |
| Watch URL, including one containing `list=` | One video | `--as playlist` selects the linked playlist |
| Playlist URL | Playlist | `--as playlist` |
| Channel root or `@handle` | Videos, Shorts, and streams | `--as channel` |
| Channel `/videos`, `/shorts`, or `/streams` | Only that section | `--as channel` expands to the channel |
| Other supported HTTP(S) URL | One item | `ytp run` for unrestricted upstream collection behavior |

`get` explicitly runs a one-off job, including for a collection. `archive`
explicitly creates durable local state, including for a single video. `sync PATH`
continues an archive at another path; `retry PATH` uses known work without
refreshing discovery. These are optional controls. Duplicate playlist positions
remain observations of one item, while acquisition deduplication uses the actual
media identity.

Persistent collection archives currently require YouTube. A generic URL that
resolves to one item can still be archived. Generic collection locators are
rejected because multiple entries can share a webpage URL without providing
an unambiguous way to reacquire each item.
Explicit one-off `get --as playlist` can process a generic collection when its
entries have independent item URLs. A shared collection locator is rejected
before managed downloads begin.

```sh
ytp inspect youtube.com/@CHANNEL --json
ytp youtube.com/@CHANNEL/streams --to ./streams
ytp "https://www.youtube.com/watch?v=VIDEO_ID&list=PLAYLIST_ID" --as playlist
ytp youtube.com/@CHANNEL --plan
```

`--plan` may contact the source and bootstrap a missing engine. It does not
download media or modify an archive. Existing archive previews show known work
and fresh observations separately. An enumeration describes visible items in
the requested scopes, not proof that every remote item is accessible.

### Output recipes

| Recipe | Behavior |
| --- | --- |
| `original` | Best selected video/audio; merge separate streams into MKV when needed |
| `mkv` | Download and remux into MKV |
| `compatible` | Prefer H.264/AAC and produce MP4; no hidden codec conversion |
| `audio` | Extract selected audio without forcing MP3 |
| `mp3` | Extract and convert audio to MP3 |
| `metadata` | Information and available sidecars, without media |

`compatible` is a codec preference, not a guarantee. Conversion and container
operations need FFmpeg. Metadata completion never counts as acquired media.
Live, upcoming, and still-processing streams are deferred until a later sync.
Confirmed yt-dlp skips under an explicit minimum or maximum size policy are
reported separately as `policy_excluded`. They neither count as failures nor
stop later downloads.

## Engine updates

Each run uses one fixed engine generation. At most once per configured interval,
a network operation can launch a bounded background worker. It checks PyPI and
stages a new environment when yt-dlp has a newer release. A validated generation
becomes current for later runs; failed updates retain the working engine. There
is no continuously running service.

```sh
ytp engine status
ytp engine update
ytp engine pin VERSION
ytp engine unpin
ytp engine channel nightly
ytp engine update
ytp engine rollback
```

Rollback also pins the restored version. Explicit `engine update` refreshes the
dependency stack; automatic checks avoid reinstalling the same yt-dlp release.
Upgrade YTP itself by its distribution name, `ytpx`. Package upgrades with
`uv tool upgrade ytpx` respect the version constraint used at installation.
The example above pins `0.1.0a5`; to select another release, repeat
`uv tool install --upgrade --python 3.15 ytpx==VERSION` with the desired version.
Refresh source installations with `uv tool upgrade ytpx --reinstall`.

`engine status` reports saved configuration and generations. `doctor` also
checks the selected engine locally, without installing, updating, or falling
back. A fresh managed installation is informational; a missing explicitly
selected engine or pin makes doctor fail.

If your network uses a CA trusted by the selected runtime's system certificate
paths, use `ytp --system-certs URL` or set `[network] system_certs = true` in
configuration. This keeps certificate and hostname verification enabled.
See [certificate trust](https://github.com/EffortlessMetrics/ytp/blob/main/docs/configuration.md#certificate-trust) for the scope
and per-run override.

## Existing files and authentication

```sh
# Index media beside yt-dlp .info.json files without moving it.
ytp adopt ./existing-files --source youtube.com/@CHANNEL

# Preserve a legacy ledger as historical evidence.
ytp adopt ./existing-files --source youtube.com/@CHANNEL --ledger ./existing-files/downloaded.txt

# Store a reference to a browser or an exported Netscape cookies file.
ytp auth set personal --browser firefox
ytp auth set exported --cookies /private/path/cookies.txt
ytp youtube.com/@CHANNEL --auth personal --to ./channel-archive
```

A ledger entry or sidecar alone is not proof of acquired media. An archive stores
the auth profile name. New managed information sidecars omit cookie fields and
request headers before writing, and managed metadata embedding does not attach
raw information JSON. Existing sidecars and attachments are preserved, so files
from earlier releases or raw yt-dlp can still contain cookies. Source metadata
and URLs can also be private; review an archive before sharing it.

Explicit browser profile paths keep the same meaning during discovery and
acquisition. TOML paths resolve against the config directory; `auth set` anchors
paths before saving them. yt-dlp reads and rewrites an exported cookies file, so
use a dedicated export if its original contents must stay unchanged. YTP does
not rotate accounts or retry bot challenges with another identity on its own.

## Recovery and advanced use

```sh
ytp audit --hash --probe --record
ytp --repair
ytp --no-retry
ytp exclude youtube:VIDEO_ID --path ./channel-archive
ytp restore youtube:VIDEO_ID --path ./channel-archive
ytp sync --all

# Managed jobs allow selected format, subtitle, and rate options.
ytp youtu.be/VIDEO_ID -- --format "bv*[height<=1080]+ba/b"

# Use the upstream escape hatch for unrestricted yt-dlp behavior.
ytp run -- --list-formats https://youtu.be/VIDEO_ID
ytp run --native-config /path/to/yt-dlp.conf -- https://youtu.be/VIDEO_ID
```

Repair preserves recorded existing files in quarantine before reacquiring them.
Removing a local file does not silently trigger a download; `--repair` makes
restoration explicit. Exclusions suppress future work without deleting media.
Ordinary interrupted or failed acquisitions are retried by the normal command;
`--no-retry` temporarily leaves previous failures alone. One-off video downloads
use yt-dlp's partial-file continuation; use `archive VIDEO_URL` when you want
persistent acquisition identity and stable archive paths for a single video.

Managed commands ignore ambient yt-dlp configuration and own output paths,
completion events, and archive accounting. `run` delegates raw behavior and does
not update YTP archive state.

## Documentation and development

- [Configuration and authentication](https://github.com/EffortlessMetrics/ytp/blob/main/docs/configuration.md)
- [Shell arguments and source shortcuts](https://github.com/EffortlessMetrics/ytp/blob/main/docs/cli.md)
- [Archive state and recovery](https://github.com/EffortlessMetrics/ytp/blob/main/docs/archives.md)
- [Architecture](https://github.com/EffortlessMetrics/ytp/blob/main/docs/architecture.md)
- [Verification and release requirements](https://github.com/EffortlessMetrics/ytp/blob/main/docs/verification.md)
- [Publishing the alpha](https://github.com/EffortlessMetrics/ytp/blob/main/docs/releases.md)
- [Contributing](https://github.com/EffortlessMetrics/ytp/blob/main/CONTRIBUTING.md)

```sh
uv sync --locked
uv run ytp --help
uv run ruff check .
uv run ruff format --check .
uv run ty check src
uv run pytest
uv build
```

Tests use synthetic cases and generated localhost media, including actual
yt-dlp and FFmpeg integration. Normal checks do not archive public channels.

## License

Copyright **2024 Steven Zimmerman**. Choose either the [MIT License](https://github.com/EffortlessMetrics/ytp/blob/main/LICENSE-MIT)
or [Apache License 2.0](https://github.com/EffortlessMetrics/ytp/blob/main/LICENSE-APACHE). Dependencies retain their own licenses.
