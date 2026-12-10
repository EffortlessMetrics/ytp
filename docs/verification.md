# Verification

YTP `0.1.0a5` is an alpha. Its tests cover local behavior,
failure recovery, and actual yt-dlp integration against controlled media.
Successful local tests do not establish that a particular remote service,
account, browser profile, or filesystem will behave identically.

## Workflow and archive naming, December 10, 2026

The unreleased workflow improvements in
[PR #11](https://github.com/EffortlessMetrics/ytp/pull/11) were merged as
[`407e20d`](https://github.com/EffortlessMetrics/ytp/commit/407e20d8d82f0e2be1063ca74a300fad1a61a965a9508ec02d947d09f5465741),
with the identical tree to the reviewed candidate
[`dbff557`](https://github.com/EffortlessMetrics/ytp/commit/dbff55745462f4d208d5f1d454cd039971c50a22d54d704ec4c1e5cf920d5136).
These changes are not part of the published `0.1.0a5` package.

The [candidate's native Verify run](https://github.com/EffortlessMetrics/ytp/actions/runs/48568026226)
passed with Python 3.15.2:

| Platform | Passed | Skipped |
| --- | ---: | ---: |
| Linux | 844 | 6 |
| macOS | 844 | 6 |
| Windows | 813 | 37 |

Skips are platform-specific. All six native Windows process-ownership tests ran.
Actual managed-engine bootstrap and package builds passed on every platform;
the quality job passed workflow validation, Ruff, formatting, ty, CI selection,
and isolated wheel installation.

The additional regressions establish these behaviors:

- New YouTube archive acquisitions resolve a missing upload date before binding
  their destination. Existing, adopted, and interrupted paths remain stable.
  Failed metadata preparation leaves a new item unbound and retryable; a
  conflicting item identity stops preparation. An actual yt-dlp acquisition
  against generated localhost media, with controlled date metadata, verified
  the dated output, repeat-sync reuse, and local audit.
- Known live, upcoming, and still-processing observations do not occupy the
  acquisition limit. A later metadata check can defer an item, retain that
  observation, and advance to ready work. Independent review caught and corrected
  an initial path where an unbound live item repeatedly blocked the first slot.
- Existing-archive plans combine saved state and fresh observations without
  writing archive state or binding destinations. Selection agrees with the
  equivalent import/recovery path. Pending adoption or repair recovery remains
  explicitly unknown; a stopped source circuit prevents projected attempts.
- Status separates enumeration from acquisition runs, and acquired variants from
  pending or deferred items without acquisition records. Missing or damaged
  artifact details retain their recipe identity. Large or malformed historical
  summaries cannot hide current counts; invalid preparation diagnostics are
  reported without crashing the human renderer.
- Human doctor, engine status, and plan output describe readiness and next steps.
  Foreground engine phases appear on stderr; JSON stdout remains a single
  envelope and background installation stays silent.

A fresh wheel installed outside the checkout also passed human and JSON doctor,
engine status, archive status, offline projection, and installed-supervisor
execution. Those read-only checks preserved archive bytes and created no managed
engine or application data. Documentation review parsed 54 command examples and
four TOML examples and checked 49 repository links without executing source
operations.

The [source-revision document](source-revisions.md) is a reviewed design, not an
implemented capture or remote-edit detection feature. Its ownership, old-writer,
interruption, and source-change cases remain implementation acceptance criteria.
The tests above use synthetic state and controlled local media; they add no live
channel or personal-account qualification.

## Recovery and CI follow-up, December 10, 2026

The unreleased development tree includes the recovery and developer-workflow
fixes in [PR #9](https://github.com/EffortlessMetrics/ytp/pull/9). They are not part
of the published `0.1.0a5` package. The PR was merged as
[`f501214`](https://github.com/EffortlessMetrics/ytp/commit/f501214356dcdcd4dc67cd91b5173e0f3664e5295eb25ebc59b461dccc8e1e14),
with the same tree as the reviewed and tested candidate.

The [final candidate's Verify run](https://github.com/EffortlessMetrics/ytp/actions/runs/48529670121)
passed with Python 3.15.2 on each native platform:

| Platform | Passed | Skipped |
| --- | ---: | ---: |
| Linux | 790 | 6 |
| macOS | 790 | 6 |
| Windows | 759 | 37 |

Skips reflect platform-specific fixtures. All six native Windows process-ownership
cases ran. Managed-engine bootstrap, package construction, and the quality job
also passed. A fresh wheel installed outside the checkout passed status exclusion
listing, doctor, private updater entry-point loading, installed-supervisor
execution, and structured rejection of a FIFO engine-state file on Linux.

The new regressions establish these boundaries:

- A metadata repair using actual yt-dlp and generated localhost media preserves
  files shared with the original acquisition and records an independent output
  path. A later sync reuses that path and its partial files after interruption or
  failure. Successful replacement ends reuse of the pending repair journal; the
  output path remains stable.
- Invalid or nonregular repair journals, oversized files, and JSON decoder
  failures stop recovery before any pending journal moves files. Existing
  journals and shared files already quarantined by an older run remain supported.
- Engine state and other shared JSON reads reject named pipes, including a file
  replaced after its pathname check. Missing defaults and ordinary symlinks remain
  supported. Decoder failures retain structured diagnostics and close descriptors.
- A continuing slow metadata response cannot evade the updater's overall process
  deadline. Failure to create its reaper or worker does not abort foreground work.
- Status exposes exact exclusion keys for later restoration without changing the
  existing exclusion count or timestamp semantics.

Independent review found and corrected an initial repair-retry path that selected
a second destination instead of reusing the first. Hosted CI also caught a test
that assumed every runtime rejects the same JSON nesting depth; the corrected
test injects the decoder failure and checks error handling and descriptor cleanup.
Application code did not change for that test correction.

These checks used synthetic state, disposable paths, and controlled local media.
They add no complete live-channel or personal-cookie qualification to the dated
release evidence below. [CI scope](../CONTRIBUTING.md#ci-scope) describes when
ordinary changes use quality checks and when full platform verification runs.

## Reproduce the local checks

From the repository root, with [uv installed](https://docs.astral.sh/uv/getting-started/installation/):

```bash
uv sync --locked
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked ty check src
uv run --locked pytest
uv build
```

The project selects Python 3.15. uv can provision that interpreter. The lockfile
defines the development environment; it is separate from the runtime engine's
independently managed dependencies.

Ruff checks style and common correctness issues. ty checks application types.
pytest exercises behavior, including adversarial state transitions. Building
checks the package metadata and source/wheel construction through
[uv's build backend](https://docs.astral.sh/uv/concepts/build-backend/).

## What the tests exercise

| Area | Evidence exercised |
| --- | --- |
| Source intent | Video/playlist ambiguity, channel sections, normalization, and invalid inputs. |
| Normal workflow | Bare URL dispatch, current-directory archives, no-source continuation, saved authentication and output options, default failure retries, and nonmutating plans. |
| Managed engine | Activation after validation, immutable running commands, atomic policy/pointer changes, process death at the commit boundary, legacy migration, revision-aware fallback/update races, bounded metadata checks, background-launch failure containment, and nonmutating health checks. |
| Subprocess boundary | Argument vectors, structured events, bounded output, interruption, return status, artifact checks, POSIX caller SIGTERM/SIGKILL with inherited lock leases, descendant-held pipes after leader exit, and installer/probe timeout cleanup; native Windows Job Object tests exercise descendant cleanup and failed assignment. |
| Actual yt-dlp | Local HTTP media fixtures, acquisition and sidecars, recipes, metadata-only behavior, repeat runs, and end-to-end archive work. |
| Authentication and private metadata | Disposable Firefox profiles with distinct containers, stable relative profile paths, exported-cookie write-back, recursive cookie/header removal, metadata-only and MKV jobs, interruption before sidecar persistence, and competing files during final publication. |
| Certificate trust | Explicit trust selection through discovery, acquisition, raw execution, installers, and background workers; local HTTPS acquisition with a trusted test CA; rejection of untrusted roots and wrong hostnames. |
| Durable state | Duplicate occurrences, separate acquisition variants, user and size-policy exclusions, ambiguous collection rejection, interrupted attempts, alias-aware adoption, explicit-ledger validation before mutation, nested archive ownership, shared-file repair isolation, repair journals, nonblocking JSON reads, changed symlink boundaries, and structured database errors. |
| Verification | Changed-size evidence, checksum baselines and mismatches, independent probe findings, and weaker checks preserving known failures. |
| CLI and configuration | Typed TOML errors, explicit-path behavior, nested command flags, read-only commands, excluded-item listing and restoration, JSON/progress separation, authentication references, and dependency diagnostics. |

Fixtures are synthetic. Tests do not need a personal YouTube account or private
archive. Network access is needed to provision the development environment;
controlled local HTTP servers are used for downloader integration rather than
depending on an unrelated public video remaining available.

Some tests use simulated installers or process outputs to reach failure points
deterministically. Those establish the wrapper's behavior at those boundaries.
The actual managed installation and real yt-dlp checks provide separate evidence
that the integration can execute successfully.

## Observed managed-engine smoke check

A Linux smoke check on December 7, 2026 installed and exercised:

| Component | Observed version |
| --- | --- |
| Python | 3.15.2 |
| yt-dlp | 2026.12.06 |
| yt-dlp-ejs | 0.9.0 |
| Deno | 2.9.8 |

The interpreter was installed beneath YTP's engine home. The candidate passed
local startup and required-option checks before activation. Offline resolution
then executed that installed engine. An online update check found the same
yt-dlp release and retained the existing generation instead of building a
duplicate environment.

This is an observation of a specific dependency set, not a declaration that
these versions are permanently current. The managed updater is designed to
track later yt-dlp releases independently of YTP application releases.

The integration follows the upstream interfaces documented by
[yt-dlp](https://github.com/yt-dlp/yt-dlp#readme),
[its EJS guide](https://github.com/yt-dlp/yt-dlp/wiki/EJS), and
[the official Deno Python package](https://github.com/denoland/deno_pypi).

## Observed live qualification, December 9, 2026

A separate Linux qualification used runtime commit
[`d0f2390`](https://github.com/EffortlessMetrics/ytp/commit/d0f23900652190013e7986860cfdcf958b019a5c58158307abb3831f880105de)
with a fresh managed engine. Installation and offline doctor passed with Python
3.15.2, yt-dlp 2026.12.06, EJS 0.9.0, Deno 2.9.9, and FFmpeg/ffprobe 7.1.6.

The public sources were Blender's `YE7VzlLtp-4` video and the one-entry playlist
`PLt5yu3-wZAlQLfIN0MMgp0wVV6MP3bM4_` used by upstream yt-dlp tests. Video attempts
were time- and size-bounded; playlist discovery had an explicit entry cap. No
personal credentials were used.

| Route | Observation |
| --- | --- |
| Managed `archive`, default certificate policy | Certificate-chain validation failed. The command returned 2 before creating the destination or archive state. |
| Raw `run` with `--compat-options no-certifi` | System trust passed TLS verification; video metadata extraction and Deno challenge execution ran. Media delivery returned HTTP 403, including a corrected request for advertised 144p video and AAC audio. Only an information sidecar remained. |
| Raw bounded playlist discovery with the same explicit trust option | Returned 0 with the one expected item, `aqz-KE-bpKQ`, and no stderr. |

The explicit system-trust option retained certificate and hostname verification.
At that commit it was available only through raw upstream arguments. Those
observations qualified engine health and the stated raw metadata paths; they
did not establish acquired media, successful default managed archiving, channel
completeness, or browser-cookie access. An information sidecar alone remains
insufficient evidence of acquisition.

## Trust and authentication follow-up, December 9, 2026

The subsequent investigation distinguished three separate problems:

- The execution environment's additional CA was present in Python's verified
  default certificate paths but absent from certifi's selected bundle. The same
  bounded metadata-endpoint request failed under certifi and returned HTTP 204
  under default-path trust, with certificate and hostname checks enabled in both.
- A bounded diagnostic of a previously advertised media URL returned HTTP 403
  before its advertised expiration. TLS verification succeeded. An
  environment-specific site-block header and a generic unavailable body identify
  an execution-environment access denial. Earlier yt-dlp logs lacked headers, so
  attributing those earlier failures to the same restriction remains an inference.
  No further requests to the blocked media host were made.
- Actual yt-dlp against a cookie-gated localhost fixture reproduced two YTP
  defects: relative browser profile paths changed meaning after the download's
  working-directory change, and upstream information sidecars contained the
  synthetic request and response cookie values.

The `0.1.0a3` candidate adds explicit `--system-certs` / `network.system_certs`
selection. A managed `inspect` of the same public one-entry playlist returned
0 in 7.08 seconds with complete discovery, the expected `aqz-KE-bpKQ` item,
no errors, and no stderr. This qualifies that managed metadata route. Actual
local HTTPS archives also succeed with a selected test CA; untrusted-root and
wrong-hostname cases still fail before archive creation.

Browser-path regressions use disposable Firefox SQLite profiles with two
containers. They cover saving a path then changing directories, config-relative
paths, discovery/acquisition consistency, missing profiles, wrong containers,
and unchanged source profile files. Exported Netscape cookie files are exercised
separately, including upstream's documented write-back behavior. No personal
profiles or credentials were accessed.

New managed sidecars are written by YTP after recursive removal of cookie fields
and request-header maps. Actual metadata-only and MKV downloads with synthetic
cookies verify that the new sidecars and media contain neither request nor
response cookie values. MKV metadata embedding does not attach information JSON.
An interrupted acquisition leaves no unsanitized new metadata. Existing sidecars
remain byte-identical; the fix is prospective and does not sanitize old files or
raw `run` output. A competing file created during final sidecar publication is
preserved. Unsupported safe-publication operations fail closed with acquired
media retained.

System trust follows the selected runtime's implementation of Python/OpenSSL
default certificate paths; these observations do not prove automatic import of
every native trust store. Successful live YouTube media acquisition, full-channel
completeness, personal-account access, and Chromium keychain decryption remain
unqualified. The captured media denial does not establish a PO-token,
authentication, or extractor defect.

## Adoption and reuse follow-up, December 9, 2026

The `0.1.0a4` review reproduced incorrect completion and ownership through explicit
adoption. Local fixtures showed audio-only output satisfying a known video
original, and a parent archive claiming a child archive's files before moving
them during repair. The fixes apply the existing adoption boundaries to explicit
commands and reject nested ownership before repair moves, including recovery of
older prepared journals. Tests cover direct paths and aliases, unchanged child
state, and legitimate original audio.

Historical false-completion fixtures also exercise the supported recovery path.
Explicit probing requires actual video for baseline YouTube originals, across
the required media collectively, and rejects cover art as video evidence. It
validates required metadata-only sidecars against the recorded item. Read-only
audits leave state unchanged; `--record` retains failed probe evidence, and
explicit repair preserves the old files in quarantine. Independent hash and size
evidence, historical completion status, generic audio, and deliberate audio
variants retain their meanings. The video check does not infer missing historical
format intent for generic extractors or custom variants.

Actual yt-dlp against a generated localhost audio file reproduced metadata-only
success from malformed JSON and a sidecar for another item. Reuse now validates
the existing file without rewriting it. Malformed, oversized, deeply nested, and
conflicting inputs fail without exposing their contents; a matching legacy
ID-only sidecar remains accepted. Nonregular files are rejected before reading,
and rejected metadata is not reported as an acquired artifact.

Engine tests separately reproduce missing plugin directories being mistaken for
broken managed generations. Resolution and explicit installation operations now
report the configuration error before installing or changing state. Passive
inventory and read-only health checks remain available.

These checks use local files, synthetic state, and localhost integration. They do
not add live-media or personal-account qualification to the observations above.

## CLI and recovery follow-up, December 9, 2026

The `0.1.0a5` review reproduced configuration lookup failing on the very files
that needed repair, and managed argument errors escaping the documented JSON
contract. CLI subprocess tests check missing arguments, invalid options, nested
commands, passthrough separation, and preserved help/version behavior. Additional
fixtures check interruption output and batch continuation after filesystem or
database failures, without suppressing unexpected programming errors.

Offline retry previews use stored observations without discovery or engine
startup. They preserve archive bytes and application state, including when
projecting interrupted acquisitions under the archive lock. Registry failures
retain completed archive results and the damaged registry's bytes; configured
archive roots can find existing manifests, while explicit `--all` reports an
invalid inventory.

Adoption tests cover both existing and replacement FIFOs at sidecar and ledger
read boundaries. Manifest validation rejects malformed stored intent before
workflow code can mutate it or produce an uncaught type error. Restoring an
unknown item reports an error and preserves archive state. Malformed repair
journal objects report the expected archive error before recovery writes.

The engine installation budget tests use production build/update paths with a
deterministic subprocess clock. Exhausted-budget cases preserve the previous
selection; the adequate-budget control activates a validated candidate. This
checks deadline propagation separately from actual platform engine bootstrap.
Contributor setup was also exercised with a synthetic ambient configuration:
selecting only a data directory inherited that configuration, while the revised
explicit configuration and data paths remained isolated and ignored by Git.

These fixtures add local recovery and developer-workflow evidence. They do not
extend the live-service or personal-account qualification above.

## Qualification boundaries

Check the repository's current CI results for the exact candidate being reviewed.
Windows and macOS support should be assessed from their own jobs; a Linux pass
does not substitute for native execution. Platform jobs also do not establish
that every browser-cookie backend, removable drive, network share, or console
host has been exercised.

Verify retains quality checks on pull requests and main, selecting the native
matrix for runtime-related or unrecognized changes. Documentation and publishing
workflow changes can use the smaller ordinary path. Manual verification and the
publication workflow's reusable call always run all native platforms on the
selected source; publication also requires the configured release environment.

Live YouTube discovery and acquisition, account-specific access, and
browser-cookie extraction require their own qualification. Record those as
pending unless the exact workflow has been run and its result retained. Native
Windows tests cover process ownership, interruption, and local filesystem
behavior; consult that candidate's Windows job for their result. Do not turn a
successful metadata request into a claim that a full channel archive was
acquired or independently verified.

Before publishing a package release:

1. Run the applicable checks on the intended release candidate, and inspect
   current CI results for supported platforms.
2. Build distributions and smoke-test the installed wheel's `ytp` entry point
   outside the source tree.
3. Confirm the trusted publisher for distribution `ytpx` matches the repository,
   workflow, and environment in [the release procedure](releases.md). The command
   remains `ytp`. Inspect the successful upload of the exact version before
   describing that version as published.
4. Keep the README's implemented behavior and qualification claims consistent
   with the candidate and its evidence.

There is no automatic PyPI publication trigger. A source contribution, successful
CI run, or GitHub release does not by itself publish a package. The explicit
tag, reviewed-SHA, and publisher setup are documented in
[publishing the alpha](releases.md).
