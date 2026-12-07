# YTP

**Use yt-dlp without maintaining a collection of scripts.** YTP manages the
download engine, provides explicit output recipes, and keeps local state to
resume and repair archives of videos, playlists, and channels.

This is **0.1.0a1**, the first alpha of the Python rewrite. It uses Python 3.15
and Astral's uv, Ruff, and ty. The project began with shell and Rust implementations
in 2024; this repository contains the new implementation.

## Install

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
[FFmpeg](https://ffmpeg.org/download.html), then:

```sh
uv tool install --python 3.15 https://github.com/EffortlessMetrics/ytp/archive/refs/heads/main.tar.gz
ytp doctor
```

uv supplies the requested Python version. The first operation that needs yt-dlp
installs a separate managed engine, including Deno and yt-dlp's JavaScript
support package. `ytp engine install` prepares it ahead of time. FFmpeg remains
an external dependency; doctor reports executable paths, versions, and problems.

The executable is **`ytp`**; the Python distribution is `effortless-ytp`. These
instructions install from a GitHub source archive, and do not imply a PyPI
release. If needed, run `uv tool update-shell` and reopen the terminal. If an old
Rust `ytp` is still on PATH, check which executable your shell resolves and remove
the older install through its original installer.

## Start here

```sh
# One video, saved in the current directory.
ytp get "https://www.youtube.com/watch?v=VIDEO_ID"

# An explicit audio conversion.
ytp get "https://www.youtube.com/watch?v=VIDEO_ID" --recipe mp3

# Create an archive of videos, Shorts, and streams.
ytp archive "https://www.youtube.com/@CHANNEL" --to "./channel-archive"

# Later: discover new/missed items and reuse successful acquisitions.
ytp sync "./channel-archive"
ytp status "./channel-archive"

# Retry known failures or explicitly restore missing/damaged files.
ytp retry "./channel-archive"
ytp sync "./channel-archive" --repair
```

Replace the example identifiers with real URLs. Quote URLs in your shell,
especially those containing `&`. `ytp URL` is shorthand for `ytp get URL`.

### Source intent

| Input | Default behavior | Explicit control |
| --- | --- | --- |
| Watch URL, including one containing `list=` | One video | `--as playlist` selects the linked playlist |
| Playlist URL | Playlist | `--as playlist` |
| Channel root or `@handle` | Videos, Shorts, and streams | `--as channel` |
| Channel `/videos`, `/shorts`, or `/streams` | Only that section | `--as channel` expands to the channel |
| Other supported HTTP(S) URL | One item | `--as playlist` for a generic collection |

`get` runs a one-off job. `archive` creates durable local state. Both accept a
single video or collection. Duplicate playlist positions remain observations of
one item, while acquisition deduplication uses the actual media identity.

```sh
ytp inspect "https://www.youtube.com/@CHANNEL" --json
ytp archive "https://www.youtube.com/@CHANNEL/streams" --to "./streams"
ytp get "https://www.youtube.com/watch?v=VIDEO_ID&list=PLAYLIST_ID" --as playlist
ytp archive "https://www.youtube.com/@CHANNEL" --plan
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
YTP itself is upgraded separately with `uv tool upgrade effortless-ytp --reinstall`.

## Existing files and authentication

```sh
# Index media beside yt-dlp .info.json files without moving it.
ytp adopt "./existing-files" --source "https://www.youtube.com/@CHANNEL"

# Preserve a legacy ledger as historical evidence.
ytp adopt "./existing-files" --source "https://www.youtube.com/@CHANNEL" \
  --ledger "./existing-files/downloaded.txt"

# Store a reference to a browser or an exported Netscape cookies file.
ytp auth set personal --browser firefox
ytp auth set exported --cookies "/private/path/cookies.txt"
ytp archive "https://www.youtube.com/@CHANNEL" --auth personal --to "./channel-archive"
```

A ledger entry or sidecar alone is not proof of acquired media. An archive stores
the auth profile name; cookie contents stay outside it. YTP does not rotate
accounts or retry bot challenges with another identity on its own.

## Recovery and advanced use

```sh
ytp audit "./channel-archive" --hash --probe --record
ytp sync "./channel-archive" --repair
ytp exclude "youtube:VIDEO_ID" --path "./channel-archive"
ytp restore "youtube:VIDEO_ID" --path "./channel-archive"
ytp sync --all

# Managed jobs allow selected format, subtitle, and rate options.
ytp get "URL" -- --format "bv*[height<=1080]+ba/b"

# Use the upstream escape hatch for unrestricted yt-dlp behavior.
ytp run -- --list-formats "URL"
ytp run --native-config "/path/to/yt-dlp.conf" -- "URL"
```

Repair preserves recorded existing files in quarantine before reacquiring them.
Removing a local file does not silently trigger a download; `--repair` makes
restoration explicit. Exclusions suppress future work without deleting media.

Managed commands ignore ambient yt-dlp configuration and own output paths,
completion events, and archive accounting. `run` delegates raw behavior and does
not update YTP archive state.

## Documentation and development

- [Configuration and authentication](docs/configuration.md)
- [Archive state and recovery](docs/archives.md)
- [Architecture](docs/architecture.md)
- [Verification and release requirements](docs/verification.md)
- [Contributing](CONTRIBUTING.md)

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

Copyright **2024 Steven Zimmerman**. Choose either the [MIT License](LICENSE-MIT)
or [Apache License 2.0](LICENSE-APACHE). Dependencies retain their own licenses.
