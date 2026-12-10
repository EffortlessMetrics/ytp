# YTP

**Use yt-dlp without maintaining a collection of scripts.** YTP manages the
download engine, provides output recipes, and keeps local state to resume and
repair archives of videos, playlists, and channels.

## Install

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
[FFmpeg with ffprobe](https://ffmpeg.org/download.html), then install the published
alpha:

```sh
uv tool install --upgrade --python 3.15 ytpx==0.1.0a5
ytp doctor
```

The package is **`ytpx`**; the command is **`ytp`**. uv supplies Python 3.15.
YTP installs its own download engine when needed and checks for updates
automatically. FFmpeg remains an external dependency.

The published package is `0.1.0a5`; `main` includes unreleased changes. Use the
[release documentation](https://github.com/EffortlessMetrics/ytp/tree/v0.1.0a5/docs)
for that package. Links below follow the development tree. For Windows setup,
upgrades, or a development installation, see
[installation](https://github.com/EffortlessMetrics/ytp/blob/main/docs/installation.md).

## Download a video or keep a channel current

Run YTP in the directory where you want the files. For one video:

```sh
ytp youtu.be/VIDEO_ID
```

For a channel, run this in the directory you want to use as its archive:

```sh
ytp youtube.com/@CHANNEL
```

Later, from that same directory:

```sh
ytp
ytp status
```

Repeating the source command works too. YTP discovers new items, resumes
unfinished work, retries previous failures, and reuses completed acquisitions.
A channel includes its videos, Shorts, and streams. Each collection owns its
archive directory; use another directory or `--to PATH` for a different one.
An archive's `.ytp/` directory holds its bookkeeping; keep it with the media
when moving or backing up the archive.

An archive run reports its result in the terminal. For example, a successful
one-item run ends with:

```text
1 acquired, 0 failed, 0 deferred, 0 excluded by policy; 1 planned.
```

Use `ytp status` to see the saved archive's current state after the run.

Replace the uppercase placeholders with the real video ID or channel handle.
YouTube links accept an omitted `https://`. Quote query-string URLs and paths
with spaces; see [shell arguments](https://github.com/EffortlessMetrics/ytp/blob/main/docs/cli.md).

| Source | Default behavior |
| --- | --- |
| Video URL, including a watch URL with `list=` | Download that video |
| Playlist URL | Start or continue a playlist archive |
| Channel root | Archive videos, Shorts, and streams |
| Channel `/videos`, `/shorts`, or `/streams` | Archive only that section |
| Another supported HTTP(S) URL | Download one item |

To try a channel with at most three acquisitions:

```sh
ytp youtube.com/@CHANNEL --limit 3
```

The limit applies after discovery; it does not shorten the channel enumeration.
Remove it on a later run to continue. `--plan` previews work without downloading
media, but can contact the source and install a missing engine. See
[discovery and planning](https://github.com/EffortlessMetrics/ytp/blob/main/docs/archives.md#discovery-and-acquisition-are-separate).

## Choose the output

The default recipe is `original`. Choose another when you want a different
container or audio output:

```sh
ytp youtu.be/VIDEO_ID --recipe mp3
```

| Recipe | Files requested |
| --- | --- |
| `original` | Best selected video/audio; merge separate streams into MKV when needed |
| `mkv` | Video remuxed into MKV |
| `compatible` | MP4 with a preference for H.264/AAC, without automatic codec conversion |
| `audio` | Selected audio without forcing MP3 |
| `mp3` | Audio converted to MP3 |
| `metadata` | Information and available sidecars, without media |

Conversion and container operations need FFmpeg. `compatible` prefers codecs;
it does not guarantee that every player can decode the result. Metadata alone
does not count as acquired media.

A new archive saves the recipe chosen at creation. Requesting another recipe on
an existing archive acquires that output for the current run; it does not change
the saved default. See [recipes and saved options](https://github.com/EffortlessMetrics/ytp/blob/main/docs/archives.md#identity-occurrences-and-output-variants).

## Check and recover an archive

Inside an archive, these commands read local state and files without downloading:

```sh
ytp status
ytp audit
```

After an interruption, repeat the normal command. To restore a previously
acquired file that is missing or recorded as damaged, request repair explicitly:

```sh
ytp --repair
```

Repair on current `main` preserves files shared with another acquired
variant in place and gives the repair an independent output path. Files owned
only by the repaired acquisition are retained in quarantine. See
[repair and verification](https://github.com/EffortlessMetrics/ytp/blob/main/docs/archives.md#continue-repair-and-exclude)
for hash/probe checks, recording damage, exclusions, and recovery after interruption.

## Other tasks

| What you need | Where to start |
| --- | --- |
| Continue downloads made before adopting YTP | [Adopt existing files, then sync](https://github.com/EffortlessMetrics/ytp/blob/main/docs/archives.md#adopt-an-existing-archive) |
| Use a browser session or exported cookies | [Authentication references](https://github.com/EffortlessMetrics/ytp/blob/main/docs/configuration.md#authentication-references) |
| Keep archive state for one video, or download a collection once | [Explicit `archive` and `get` controls](https://github.com/EffortlessMetrics/ytp/blob/main/docs/archives.md#choose-the-source) |
| Choose destinations or save defaults | [Configuration](https://github.com/EffortlessMetrics/ytp/blob/main/docs/configuration.md) |
| Use YTP from a script | [JSON output and exit codes](https://github.com/EffortlessMetrics/ytp/blob/main/docs/configuration.md#output-exit-status-and-history) |
| Pass format options or use raw yt-dlp behavior | [Native options and `ytp run`](https://github.com/EffortlessMetrics/ytp/blob/main/docs/cli.md#sources-and-native-options) |
| Diagnose installation, access, or archive problems | [Troubleshooting](https://github.com/EffortlessMetrics/ytp/blob/main/docs/troubleshooting.md) |

Persistent channel and playlist archives currently require YouTube. Individual
URLs from other yt-dlp-supported sites are supported when they identify one item
unambiguously. A completed enumeration describes the items the source exposed;
it does not prove that every private, deleted, or restricted item was available.
Live, upcoming, and still-processing streams are deferred until a later sync.

Completed acquisitions are reused by identity and output intent. YTP does not
currently detect and retain revisions of media edited remotely under the same
identity. Local hash and probe checks assess the saved files, not later source
revisions. See [verified behavior and limits](https://github.com/EffortlessMetrics/ytp/blob/main/docs/verification.md).

## Help and development

```sh
ytp --help
ytp sync --help
```

Use `ytp COMMAND --help` for individual commands. The
[architecture](https://github.com/EffortlessMetrics/ytp/blob/main/docs/architecture.md)
explains state and process ownership; [contributing](https://github.com/EffortlessMetrics/ytp/blob/main/CONTRIBUTING.md)
contains the development setup and verification checklist.

## License

Copyright **2024 Steven Zimmerman**. Choose either the [MIT License](https://github.com/EffortlessMetrics/ytp/blob/main/LICENSE-MIT)
or [Apache License 2.0](https://github.com/EffortlessMetrics/ytp/blob/main/LICENSE-APACHE). Dependencies retain their own licenses.
