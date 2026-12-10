# Architecture

YTP manages yt-dlp jobs and local archives. yt-dlp owns extraction, format
selection, transfer, and post-processing. YTP owns explicit user intent, engine
selection, persistent work state, and the evidence needed to resume or repair an
archive.

This document describes the current development tree. The published alpha's
qualification record is in [verification](verification.md). The Python package
is an application; its internal classes are not a stable public Python API.

## Components and ownership

| Component | Responsibility |
| --- | --- |
| [`cli.py`](../src/ytp/cli.py) | Commands, exit status, human output, and versioned JSON envelopes. Progress goes to stderr. |
| [`config.py`](../src/ytp/config.py) | Typed TOML validation, application paths, and named authentication references. |
| [`network.py`](../src/ytp/network.py) | Explicit verified certificate trust selection and certificate-failure guidance. |
| [`sources.py`](../src/ytp/sources.py) | URL normalization and explicit video, playlist, channel, or section intent. |
| [`engine.py`](../src/ytp/engine.py), [`_update.py`](../src/ytp/_update.py) | Managed engine generations, local version policy, activation, rollback, and a bounded background updater. |
| [`runner.py`](../src/ytp/runner.py) | The yt-dlp subprocess boundary, recipes, structured output parsing, and provisional error classification. |
| [`metadata.py`](../src/ytp/metadata.py) | Recursive removal of request credentials before writing new managed information sidecars, and bounded identity validation before reusing existing sidecars. |
| [`processes.py`](../src/ytp/processes.py), [`_supervise.py`](../src/ytp/_supervise.py), [`windows_job.py`](../src/ytp/windows_job.py) | Process ownership, inherited POSIX lock leases, cancellation, and bounded shutdown. |
| [`service.py`](../src/ytp/service.py) | Discovery, acquisition planning, archive synchronization, retries, receipts, and stopping after shared failures. |
| [`archive.py`](../src/ytp/archive.py) | Archive identity, SQLite state, artifact evidence, adoption, audit, exclusions, and recoverable repair. |
| [`dependencies.py`](../src/ytp/dependencies.py) | Local FFmpeg and ffprobe resolution and bounded version checks. |
| [`common.py`](../src/ytp/common.py) | Advisory locks, atomic JSON replacement and exclusive publication, path containment, and diagnostic redaction. |

The application uses Python 3.15 or newer. uv installs dependencies and builds
the package through `uv_build`; Ruff and ty check the code. yt-dlp runs in a
separate process and, for the managed provider, a separate environment. The YTP
application does not import yt-dlp's internal extraction API.

## Intent is explicit

A YouTube watch URL containing both a video ID and a playlist ID selects the
video by default. `--as playlist` changes that request. A channel root discovers
the videos, shorts, and streams tabs; a section URL selects that section. The
observed section comes from the requested surface, not a duration or title
heuristic.

Channel identity can use the stable channel ID after discovery. Section identity
also includes the section, so one channel's videos and shorts archives remain
distinct. Playlist occurrences are recorded separately from media identity: a
repeated entry can have several positions while referring to one acquisition.

`ytp URL` selects a one-off download for a video and persistent archiving for a
channel, section, or playlist. A collection starts in the current directory by
default and reuses its saved state on the same invocation. `ytp` alone continues
the archive in the current directory. Pending and failed acquisitions are
eligible on ordinary runs; `--no-retry` leaves failures alone for that invocation.

Explicit `get` runs a job without creating an archive. `archive` creates or
synchronizes persistent state. `sync` discovers again; `retry` uses known work.
`status` and `audit` inspect local state without network access. A plan can perform
discovery and initialize a needed engine, but does not download media or commit
archive observations.

Managed commands accept a bounded set of additional yt-dlp options. Output,
state, configuration, and execution controls remain owned by YTP. `run -- ...`
provides direct argument forwarding when the caller needs the wider yt-dlp CLI.
Explicit native configuration files are supported there; ambient yt-dlp
configuration does not silently change a managed job.

On POSIX systems, a private supervisor inherits copies of the caller's held
archive, destination, and engine lock descriptors before starting an external
command in its own process group. Only the caller owns the write end of a
lifetime pipe. If the caller dies, including by SIGKILL, the supervisor stops the
group before closing its lock leases. A second cooperating writer cannot start
while that group is still writing. The supervisor also stops descendants when
their original command exits, so inherited output pipes cannot leave an
otherwise finished command waiting indefinitely.

On Windows, the process starts suspended, joins a private Job Object, and then
resumes. Closing that job terminates its descendants even if the original
process has already exited. If ownership cannot be established, the suspended
child is terminated before it executes. Downloads, raw execution, managed
installation, and version probes share the process-ownership implementation.

POSIX process groups contain ordinary subprocesses; they do not sandbox code
that deliberately detaches with a new session. Separately killing the supervisor
is outside the parent-death guarantee. If a kernel wait prevents a process from
stopping, the caller reports a bounded shutdown error while the supervisor keeps
its lock leases. Releasing exclusivity is conditional on the writer stopping.

## Engine generations

The managed provider creates each virtual environment at its permanent path.
It installs yt-dlp, its default dependency set including EJS, and Deno, then
checks local startup and required CLI capabilities. A ready manifest records
the observed versions and interpreter location. Only then does an atomic state
replacement select the generation for new jobs.

Package installation and the subsequent metadata, capability, and runtime probes
share one installation deadline. A probe cannot start after that budget is
exhausted; a validation timeout preserves the previous selection and cleans only
an unfinished candidate after owned subprocess shutdown has been confirmed.

Python installations used by these environments live under YTP's engine home.
Their lifetime does not depend on the application's own uv tool environment.
Virtual environments are not renamed after installation, consistent with
[Python's documented environment portability limits](https://docs.python.org/3.15/library/venv.html).

A running job keeps one immutable engine command. The background worker runs
Python in isolated mode so an archive-local module cannot shadow its entry
point. It checks official PyPI metadata after the configured interval and prepares a new
generation when yt-dlp changes. An update never replaces the files of the active
generation. A failed check or installation preserves the current engine and
records the failure for local inspection. An explicit update can also refresh
the dependency stack at the selected yt-dlp version.

The metadata check has a 15-second overall process deadline, followed by bounded
owned-process shutdown. A slow response cannot extend that deadline by continuing
to deliver bytes. The background reaper is started before its worker; if a thread
or process cannot be created, the foreground operation continues without an
update check.

Pins suppress automatic upgrades. Manual rollback selects and pins a previously
validated generation. Automatic fallback is limited to a current generation's
local startup failure; an extractor or network failure does not trigger a
speculative version change. A background worker checks policy and generation
state before activation so it cannot overwrite a newer manual decision.

Engine state schema 2 commits explicit policy overrides, current and previous
generation pointers, and a monotonic decision revision in one atomic JSON
replacement. An interrupted pin or rollback therefore leaves the complete old
or new decision. Fallback and background activation compare the revision and
effective policy as well as both pointers. This catches an intervening manual
change even when the selected generation ends up unchanged. Diagnostic writes
preserve that revision, so a timestamp or update error cannot suppress a valid
fallback. Background errors are recorded only if the observed decision still
matches.

Legacy schema-1 state and its separate policy file are imported on the first
successful mutation. Read-only commands do not migrate them. Only explicit CLI
policy choices are persisted as overrides; installing an engine does not turn
current TOML defaults into permanent policy. Doctor probes the selected engine
without fallback, installation, state migration, or network access.

Qualified generations are retained. There is no automatic garbage collector
that could remove an environment still used by another process. Unpublished,
unfinished candidates from a failed installation are removed only after owned
subprocess shutdown is confirmed. An unconfirmed shutdown retains the candidate;
on POSIX, its supervisor also retains the relevant lock leases until writers stop.

The system provider resolves an externally installed yt-dlp executable. YTP
does not update or replace that installation. FFmpeg remains an external tool
for both providers; an explicit configured bundle takes precedence over PATH.

Managed engine installation ignores ambient uv project and resolver settings
while retaining network proxy and certificate environment settings. It uses
official PyPI as the package index. The supported options are documented by
[uv](https://docs.astral.sh/uv/reference/cli/) and the dependency requirements by
[yt-dlp](https://github.com/yt-dlp/yt-dlp#dependencies).

The explicit `network.system_certs` policy reaches the shared discovery/download
arguments, raw execution, managed installers, and detached update workers.
Installer isolation restores only the selected `UV_SYSTEM_CERTS` value after
discarding ambient uv configuration. Trust selection does not change engine
generations, archive identity, acquisition variants, or certificate verification.

## Acquisitions and evidence

The database separates these objects:

- **Media:** the extractor and media identity, with observed metadata. Generic
  extractor identities also include a URL digest because a filename-derived ID
  can recur on different URLs.
- **Occurrences:** where and at which position an item appeared in a scan.
- **Acquisitions:** the requested recipe or persisted option variant for an item.
- **Artifacts:** output paths, required roles, acquired sizes, and verification
  evidence.
- **Attempts and runs:** what was started, what finished, and what remains
  eligible for later work.

The output stem is recorded before acquisition and retained across retries.
An explicit repair isolates replacement output when another acquired variant
shares the existing artifacts; its new stem is journalled before any move and
saved with the pending acquisition. Titles changing upstream do not rename
existing acquisitions. Different recipe options create distinct archive variants
instead of allowing one media ID to hide a missing audio or container variant.

Success requires the expected structured completion evidence, a successful
process outcome, and the required nonempty local artifacts. Metadata-only work
has its own outcome; a thumbnail or information JSON file is not proof that
media was acquired. Upstream text errors are classified provisionally for
retry and stopping decisions, not used as proof that an item is permanently
unavailable.

A successful discovery describes an enumeration of specified surfaces at that
time and access context. It does not prove that every remote item was visible.
Missing entries are retained locally. YTP does not infer remote deletion from
absence in a later scan.

Live, upcoming, and still-processing media are deferred. Bot challenges, rate
limits, disk failures, and certificate verification failures stop further related work.
Repeated transient failures
also stop a run at the configured threshold. The application does not switch
accounts, rotate proxies, or acquire new credentials automatically.

An explicit size limit can exclude an otherwise valid item. A recognized yt-dlp
HTTP size-limit diagnostic, with a clean process exit and no completed media,
is stored as `policy_excluded` with its reason and counted separately from
acquired, deferred, or failed work. Unrecognized or inconsistent outcomes remain
failures. An exclusion does not advance or reset the failure circuit and is not
retried under the unchanged variant. Changed size options create a different
variant through the existing option fingerprint.

Persistent collection archives currently require YouTube. A generic single-item
URL remains supported, while ambiguous shared collection locators are rejected
before managed acquisition. Each download additionally guards against a locator
expanding into a playlist and validates the complete set of completion-event
identities rather than accepting the first matching item.

## Storage and recovery

Each archive has an explicit `.ytp/archive.json` identity marker and a SQLite
database. Mutating workflows hold an OS advisory lock. Connections use foreign
keys and full synchronous writes; state files are checked for unsafe symlink
substitution. The lock coordinates YTP processes, not arbitrary external writers.

The database, downloaded files, and JSON manifests are not one filesystem
transaction. Recovery therefore works from recorded intent and observed files.
Interrupted acquisitions return to pending work on a later mutating operation.
Read-only status does not perform recovery.

Repair is explicit. Before replacing a known damaged artifact, YTP records a
repair journal and moves exclusively owned artifacts into quarantine. Paths
also recorded by another acquired variant stay in place; the selected acquisition
receives an independent output stem so the subsequent download and postprocessing
cannot overwrite the shared files. Recovery checks every pending journal's
archive, acquisition, paths, and any output-stem change before resuming interrupted
moves. Journal reads are bounded and reject nonregular files. Recovery refuses
to overwrite conflicting originals or quarantine files and retains older shared
artifacts already quarantined before an interruption.

Audit distinguishes current file presence and size, checksum evidence, and
ffprobe evidence. A successful weaker check cannot erase a known failure from
another check. A newly calculated checksum is a local baseline, not independent
proof of the original download. ffprobe checks readable media structure, not
every decoded frame.

Adoption indexes existing information sidecars and media without reorganizing
the user's files. Initial automatic adoption is restricted to discovered item
identities and baseline output intent. Its pending phase, eligible identities,
authentication reference, and effective recipe options are saved when the
archive is created. An interrupted first pass can resume without treating the
remaining legacy files as new downloads. Existing nested archives retain their
own files and state.

Explicit adoption can preserve a legacy yt-dlp download ledger as historical
evidence; its entries alone do not mark local acquisitions complete. Database
loss is reported explicitly. YTP does not silently reconstruct exclusions,
attempt history, or verification state from filenames.

## Configuration and private data

TOML settings reject unknown keys, unsupported schemas, invalid types, and
invalid paths. Relative configured paths are resolved against the configuration
file, not whichever directory a command happens to run from.

Authentication profiles hold browser specifications or paths to exported cookie
files. Archive manifests can hold a profile name; cookie contents do not belong
in archive state. Explicit plugin directories are opt-in executable code.
Python's isolated mode and disabled ambient plugin discovery reduce unintended
imports; they do not sandbox deliberately enabled plugins.

Managed acquisition disables upstream information-JSON writing and attachment.
The `before_dl` event carries rich metadata over the bounded subprocess pipe;
cookie fields and request-header maps are removed recursively at ingestion.
After the child exits, YTP writes sanitized sidecars atomically under the
destination lock. Metadata-only recipes use the same boundary. A sidecar may
accompany a failed acquisition but cannot satisfy a media recipe. Invalid,
oversized, or conflicting-identity events are not persisted as new sidecars.

The no-overwrite policy preserves existing sidecars and attachments. It does
not retroactively sanitize earlier files. Destination locks coordinate YTP
writers. New sidecars also use atomic publication without replacement, so a
competing file created by another program is preserved. A publication collision
or unsupported filesystem produces a disk failure and retains acquired media;
there is no fallback to an overwriting or partially written destination.
Raw `run` retains the upstream persistence behavior selected by its native
arguments.

Optional receipts keep a bounded, redacted operational summary. Raw process
output and complete argument vectors are not persisted by default.
`--no-history` disables these receipts. Archives and downloaded sidecars remain
user data and can contain source metadata or URLs; diagnostic redaction does not
make the archive itself suitable for public sharing.

See [verification](verification.md) for the evidence that supports these
behaviors and the remaining qualification boundaries.

Remote-edit detection and retained source revisions are not implemented.
The [source-revision design](source-revisions.md) specifies their observation,
ownership, compatibility, and recovery boundaries separately from output variants
and local artifact checks.
