# Contributing

YTP is a Python application that makes yt-dlp jobs and archives easier to operate.
Contributions should improve a concrete user workflow while preserving the
state and recovery guarantees described in [the architecture](docs/architecture.md).

## Development setup

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then run:

```bash
git clone https://github.com/EffortlessMetrics/ytp.git
cd ytp
uv sync --locked
uv run ytp --help
```

The project uses Python 3.15, uv, Ruff, ty, and pytest. FFmpeg and ffprobe are
external tools; install them when working on media conversion, probing, or
integration tests that require them. `uv run ytp doctor` reports the local
configuration and dependency state without installing the managed engine.

For disposable manual work, initialize a separate configuration and select a
separate application data directory:

```bash
uv run ytp --config ./development-data/config.toml config init
uv run ytp --config ./development-data/config.toml --data-dir ./development-data/data doctor
```

Keep both options on subsequent development commands. `--data-dir` alone does
not change which TOML configuration is loaded. The `development-data/` directory
is ignored by Git; keep disposable archives and generated media there too.
Run `config init` only once for that configuration, since it preserves existing
files and reports an error instead of replacing them.

Use temporary destinations and synthetic media for experiments. Do not commit
cookies, authentication exports, private archive manifests, downloaded media,
raw private logs, or locally generated engine environments.

## Make a focused change

Read applicable repository instructions and the affected code before changing
behavior. Follow the existing component boundaries. Extractor-specific
functionality belongs upstream in yt-dlp unless YTP needs a concrete adaptation
at its process or workflow boundary.

Keep source identity, acquisition intent, and local artifact evidence separate.
Preserve existing paths and state unless the command explicitly requests a
change. For an engine update, cancellation, migration, or repair change, examine
what remains on disk if the process stops between each material write.

Add regression tests that fail for the defect being fixed. Prefer actual local
media/process fixtures for integration behavior and deterministic injected
failures for hard-to-reach recovery states. Public-service traffic should not
be necessary for the ordinary test suite. Avoid tests that only repeat the
implementation's own decision without challenging its observable result.

Changes to command output, defaults, stored state, or exit status need corresponding
documentation. JSON consumers use the documented schema version; preserve its
meaning or make a deliberate compatibility change. This alpha does not promise
a stable importable Python API.

## Check the candidate

Run focused tests while developing, then the repository checks before submitting:

```bash
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked ty check src
uv run --locked pytest
uv build
```

When changing dependencies, update `pyproject.toml` and `uv.lock` together using
uv, then repeat the affected checks. Do not replace the managed engine's
independent runtime policy with the development lockfile.

A pull request should explain the user-visible problem, resulting behavior,
tests run, and material remaining limitations. For a fix, include the regression
or a concise reproduction. State which platform and dependency versions were
actually exercised when that affects the claim. The [verification document](docs/verification.md)
describes the current evidence and release boundaries.

## CI scope

Every pull request and main-branch push runs workflow validation, Ruff, ty,
the CI-selection regressions, a package build, and installation of the wheel
outside the source environment. Main-branch pushes also check installation from
the public source archive. Workflow validation uses actionlint 1.7.12, with its
download verified against a pinned SHA-256 checksum; update both together.

The full test suite runs once per native platform, on Linux, Windows, and macOS,
after those quality checks pass. Documentation-only changes and changes confined
to the publishing workflow keep the quality checks and skip the platform matrix.
Publishing workflow edits therefore still receive workflow syntax and expression
validation. Runtime code, tests, dependencies, CI selection, the verification
workflow itself, and unknown paths all select the full matrix. Missing comparison
history or malformed event data also selects the full matrix.

Manual verification always runs all platforms. Reusable verification defaults to
the full matrix, including the publication workflow's call; an ordinary change
filter cannot weaken release verification. The workflow itself is never skipped
by path filters, so it continues to report its checks on documentation changes.

## License

The project is available under either the MIT license or Apache License 2.0,
at the recipient's option. See [LICENSE-MIT](LICENSE-MIT) and
[LICENSE-APACHE](LICENSE-APACHE). Contributions should be compatible with that
dual-license choice, with required third-party notices and attribution retained.
