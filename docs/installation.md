# Install, update, and locate YTP

The Python package is `ytpx`; it installs the `ytp` command. uv supplies the
requested Python version, and YTP manages its own yt-dlp engine. Install FFmpeg
and ffprobe separately for media conversion, merging, and stream inspection.

## Install the published alpha

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) using the
instructions for your operating system, then run:

```sh
uv tool install --upgrade --python 3.15 ytpx==0.1.0a5
ytp doctor
```

This installs the published `0.1.0a5` package. Its matching documentation is in
the [release tag](https://github.com/EffortlessMetrics/ytp/tree/v0.1.0a5/docs).
Documentation on `main` includes unreleased changes; a successful source build
does not mean those changes have been published to PyPI.

Doctor checks local configuration and executable health. A fresh managed engine
that has not been installed is informational: the first online operation will
install it. To prepare the engine before giving YTP a source, run:

```sh
ytp engine install
```

The managed engine includes yt-dlp, Deno, and yt-dlp's JavaScript support
package. It does not install FFmpeg or ffprobe. See the next section if doctor
cannot find those tools.

On current `main`, foreground engine setup reports its preparation, installation,
and validation phases on stderr. JSON command results remain on stdout. The
doctor report distinguishes an engine that has not been installed from a broken
one and recognizes uv installed inside YTP's Python environment. `engine status`
reports the saved selection; use `doctor` to check executable health.

## Make FFmpeg and ffprobe available

Choose a compiled build for your operating system from the links on
[FFmpeg's download page](https://ffmpeg.org/download.html). The tools YTP needs
are the `ffmpeg` and `ffprobe` executables. On Windows their filenames end in
`.exe`.

If both executables are on PATH, YTP finds them automatically. Otherwise, point
YTP at the directory containing both files. Find the selected configuration:

```sh
ytp config path
```

If that file does not exist, create it once:

```sh
ytp config init
```

If it already exists, edit it instead. `config init` preserves an existing file
and reports that it cannot overwrite it.

### Windows example

After extracting a build, locate the directory containing `ffmpeg.exe` and
`ffprobe.exe`, such as `C:\Tools\ffmpeg\bin`. In the configuration file's existing
`[download]` table, add or replace `ffmpeg_location`:

```toml
[download]
ffmpeg_location = 'C:\Tools\ffmpeg\bin'
```

Replace the example path with the actual directory. TOML single-quoted strings
keep backslashes literal. A forward-slash path such as
`"C:/Tools/ffmpeg/bin"` also works on Windows. Do not add a second `[download]`
table to a file that already contains one.

The explicit location takes precedence over PATH. A missing executable in that
directory is reported rather than silently replaced by another installation.
Check the saved setting and both tools:

```sh
ytp doctor
```

### Linux and macOS

Use the appropriate executable build or your operating system's package source.
If the tools are not on PATH, set the same `download.ffmpeg_location` field to
their directory, for example:

```toml
[download]
ffmpeg_location = "/opt/ffmpeg/bin"
```

The location can also be the FFmpeg executable itself; YTP then looks beside it
for ffprobe. Relative paths resolve against the configuration file's directory.
See [configuration locations](configuration.md#locations) for selecting a
different configuration file or application data directory.

## Install current development code

Choose this when you need changes on `main` that are not in the published alpha:

```sh
uv tool install --upgrade --python 3.15 https://github.com/EffortlessMetrics/ytp/archive/refs/heads/main.tar.gz
ytp doctor
```

This is an alternative installation of `ytpx`, with the same `ytp` command. It
tracks source code that may change between installations. To reproduce a reviewed
snapshot, replace `refs/heads/main` in the URL with its full commit SHA.

The development version string can remain the same until a release is prepared;
`ytp --version` alone does not identify which source commit was installed. Keep
the source URL or commit when reporting a development-version problem.

## Update YTP

Upgrade the application by its distribution name, `ytpx`. uv respects the version
constraint used at installation, so `uv tool upgrade ytpx` does not advance an
installation pinned to `ytpx==0.1.0a5` to another release. Select a published
version explicitly, replacing `VERSION` with that version:

```sh
uv tool install --upgrade --python 3.15 ytpx==VERSION
```

For an installation from the moving `main` archive, refresh the source with:

```sh
uv tool upgrade ytpx --reinstall
```

A commit-pinned source installation stays on that commit. Supply a different
source URL to select another revision. See [uv's tool guide](https://docs.astral.sh/uv/guides/tools/)
for how installation constraints and upgrades work.

Updating the application is separate from updating its download engine.
`ytp engine update` refreshes the managed yt-dlp environment; it does not update
the YTP application. Engine policy and rollback are described in
[configuration](configuration.md#engine-policy).

## Make the `ytp` command available

If installation succeeds but the shell cannot find `ytp`, run:

```sh
uv tool update-shell
```

Reopen the terminal so it receives the updated PATH. In PowerShell, check which
command will run:

```powershell
Get-Command ytp
```

In a POSIX shell, use:

```sh
command -v ytp
```

If another installation appears first, remove it through the installer that
owns it, or correct PATH so the intended command is selected. Then check
`ytp --version` and `ytp doctor`.

## Resolve an existing-command conflict

If uv reports that the `ytp` executable already exists, inspect its tool
registrations:

```sh
uv tool list
```

An older installation of this project may be registered as `ytp` or
`effortless-ytp`. Remove the registration that actually belongs to that older
installation before installing `ytpx`. For an old `ytp` registration:

```sh
uv tool uninstall ytp
```

For an old `effortless-ytp` registration, use this instead:

```sh
uv tool uninstall effortless-ytp
```

Choose the command matching the old registration you identified. Tool
registrations for other projects should remain installed. An older non-uv
executable, including a Rust installation, needs its original installer's
removal procedure.

Archives and managed engines are stored separately from the uv tool environment.
Replacing that tool installation does not require deleting your archive's
`.ytp` directory or its media.
