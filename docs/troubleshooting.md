# Troubleshooting

Start with the problem you can observe. `ytp doctor` checks local configuration
and dependencies without contacting a media source. `ytp status PATH` checks a
saved archive without downloading anything.

## The shell cannot find `ytp`, or runs another installation

Follow [command lookup](installation.md#make-the-ytp-command-available) or
[existing-command conflicts](installation.md#resolve-an-existing-command-conflict).
The package name is `ytpx`, while the executable is `ytp`.

## Doctor says the engine is not installed

For a fresh default installation, this is expected. The first operation that
needs yt-dlp installs the managed engine. To prepare it separately, run:

```sh
ytp engine install
```

Doctor itself does not install an engine, download media, change a pin, or
activate a fallback. FFmpeg and ffprobe are separate tools; follow
[media-tool setup](installation.md#make-ffmpeg-and-ffprobe-available) if they are
missing.

## Doctor reports a broken selection

Use the reported path or policy to choose the fix:

| Reported problem | What to correct |
| --- | --- |
| Configured FFmpeg location is missing or unusable | Point `download.ffmpeg_location` at the actual executable directory; it overrides PATH. |
| System yt-dlp executable cannot run | Correct `engine.executable` or repair that external installation. YTP does not replace it. |
| Configured plugin directory is missing | Correct or remove that entry in `engine.plugin_dirs`. Installing another engine cannot repair the path. |
| Managed generation is missing | Run `ytp engine install` under the intended channel and pin policy. |
| An explicit pin cannot be satisfied | Install that exact available version, or deliberately select a different pin or unpin. |

`ytp engine status` shows saved policy and generations; it is not an execution
health check. Use `ytp doctor` again after correcting the reported problem.
See [engine policy](configuration.md#engine-policy) and
[system engines](configuration.md#system-provider-and-plugins).

## The configuration file is invalid

Locate the selected file even when its contents cannot be loaded:

```sh
ytp config path
```

When using an explicit file, keep it on the command:

```sh
ytp --config ./settings.toml config path
```

Edit the reported field, then run `ytp config show` with the same selection.
`config init` creates a new file; it does not overwrite or repair an existing
one. Windows backslash paths need TOML literal strings or escaped backslashes;
the [Windows FFmpeg example](installation.md#windows-example) shows a literal
string. Relative configured paths resolve against the TOML file's directory.

## Downloads started failing at extraction

First distinguish an extraction error from a missing local tool or an access
restriction. For a managed engine, refresh yt-dlp and its dependencies with:

```sh
ytp engine update
```

This updates the engine, not the `ytpx` application. A configured pin remains
authoritative; see [engine policy](configuration.md#engine-policy) before changing
it. A system-provided engine must be updated through its external installer.

Bot challenges, membership requirements, unavailable content, and server-side
blocks require their own resolution. They do not establish that the installed
engine is broken. YTP stops after shared failures rather than retrying indefinitely.
After resolving the cause, repeat the original archive command to continue its
unfinished work. For account access, use an explicit
[authentication profile](configuration.md#authentication-references).

## The connection fails certificate verification

If the connection uses a CA trusted by the selected runtime's system certificate
paths, select that trust for the command:

```sh
ytp --system-certs youtube.com/@CHANNEL
```

Replace the example source with your own. To use the same trust choice for an
engine installation, the separate command is:

```sh
ytp engine install --system-certs
```

To persist the choice, set `system_certs = true` in the configuration's
`[network]` table. Certificate and hostname verification remain enabled; an
expired certificate or wrong hostname still fails. See
[certificate trust](configuration.md#certificate-trust) for explicit CA paths.

## The destination belongs to another source

Each archive owns its source and directory. Continue that archive from its
directory, or choose another directory for a different channel or playlist:

```sh
ytp youtube.com/@OTHER_CHANNEL --to ./other-channel
```

A missing archive marker or database can also mean the wrong path or an
unmounted drive. Check the location before creating a new archive. The complete
`.ytp` directory is part of an archive's state and backup.

## An interrupted download needs to continue

Run the same normal command again, or run `ytp` from the archive directory.
Pending work and previous failures are eligible by default. `--no-retry` leaves
failed attempts for another run. Live, upcoming, and still-processing items need
a later source scan to observe that they have finished.

To inspect only stored work without contacting the source, use:

```sh
ytp retry ./channel-archive --plan --offline
```

That preview does not discover new source items. Use `ytp sync ./channel-archive`
when you want discovery and acquisition to continue.

## A completed file is missing or damaged

Ordinary sync preserves the completion history instead of treating removal as
permission to download again. Request repair from the archive directory:

```sh
ytp --repair
```

For content problems that file presence and size do not establish, inspect the
files with `ytp audit --hash --probe`. Add `--record` when you intend to save those
findings for repair planning. A first hash describes the current bytes; it cannot
prove that they matched the original source. See
[local evidence](archives.md#check-what-is-on-disk) and
[repair preservation](archives.md#interrupted-runs-and-repair-preservation).

## Adoption finished, but new source items were not downloaded

`adopt` indexes local files and optional ledger evidence. It does not scan the
remote source or acquire its missing items. Inspect the adoption result, then
run `ytp sync PATH` to continue the archive. The
[adoption guide](archives.md#adopt-an-existing-archive) walks through that sequence.

A completed best-effort import can return `0` while skipping inputs. For strict
automation, inspect the JSON `invalid`, `ledger_invalid`, and `errors` fields.

## A later run selected the original recipe again

An existing archive uses its saved default recipe when `--recipe` is omitted.
Requesting `--recipe audio`, for example, adds an acquisition for that run; it does
not replace the archive's default. Keep `--recipe audio` on commands intended to
continue that output. Changing the global default affects one-off jobs and new
archives. See [saved recipes](archives.md#identity-occurrences-and-output-variants).

## The source changed, but the completed media did not

YTP currently reuses completed acquisitions by identity and output intent. It
does not detect or retain new revisions when a source edits media under the same
identity. Local hashes and ffprobe checks assess your saved artifact; they do
not compare it with a current remote rendition. A source title changing also
does not rename an established archive path.

## Collect useful information for a report

Include the YTP version, the command and error, your operating system, and the
relevant doctor or engine-status result. A development installation should also
identify its source commit or installation URL, since its version string may
match the published alpha.

`ytp doctor --json` and `ytp engine status --json` provide structured local
diagnostics. Review anything you share for private paths, source URLs, signed
parameters, and credentials. Keep cookies and raw private extraction logs out of
public reports.
