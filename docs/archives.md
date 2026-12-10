# Archives, evidence, and recovery

An archive records what YTP discovered, what it attempted, and which local files
those attempts produced. It also keeps the decisions needed for later runs:
source identity, output variants, exclusions, failures, and verification results.

`ytp URL` chooses the workflow from the source. A video downloads without
creating archive state. A channel, section, or playlist starts or continues an
archive. Repeat that command to discover new items and resume pending or failed
work. Inside an archive, `ytp` alone uses its saved source and settings.

Explicit `get` and `archive` select either workflow when needed. `sync PATH`
continues an existing archive at another path, and `retry PATH` processes known
work without refreshing discovery. They are optional controls.

This guide follows the current development tree. For the published `0.1.0a5`
package, use the [matching release guide](https://github.com/EffortlessMetrics/ytp/blob/v0.1.0a5/docs/archives.md).

## Choose the source

Replace the example handle and uppercase IDs below with the source you want.
Simple channel URLs and query-free short links can be unquoted. Quote URLs with
query strings and paths with spaces; see [shell arguments](cli.md) for the
PowerShell handle shorthand and other shell-specific cases.

| Input | Default scope |
| --- | --- |
| A video, Shorts, or live-video URL | That one media item |
| A watch URL containing both `v` and `list` | That one video |
| A playlist URL containing `list` | The playlist |
| A channel root or `@handle` | The channel's `videos`, `shorts`, and `streams` tabs |
| A channel URL ending in `/videos`, `/shorts`, or `/streams` | That section only |
| Another supported HTTP(S) URL | One item; persistent generic collections are unsupported |

To keep archive state for one video:

```sh
ytp archive youtu.be/VIDEO_ID --to ./archives/one-video
```

To select all three channel tabs:

```sh
ytp youtube.com/@examplechannel --to ./archives/channel
```

To select only the channel's stream recordings instead:

```sh
ytp youtube.com/@examplechannel/streams --to ./archives/streams
```

To select a playlist from a link that also names one video:

```sh
ytp "https://www.youtube.com/watch?v=VIDEO_ID&list=PLAYLIST_ID" --as playlist --to ./archives/playlist
```

`--as channel` expands a channel-section URL to the whole channel. `--as section`
requires an explicit section URL. Channel and section intent currently apply to
YouTube; extraction and ordinary downloads otherwise use yt-dlp's supported
sites.

Persistent collection archives currently require YouTube. Generic single-item
URLs can be archived if their extraction is unambiguous. A generic collection
can give several entries the same webpage URL, which is not enough to reacquire
each entry independently. YTP rejects those locators before managed downloads;
use `ytp run` for unrestricted upstream collection behavior. One-off
`get --as playlist` can process entries with independent item URLs.

Without `--to`, a new archive uses the current directory itself. An explicitly
configured `[archive].root` instead creates source-specific directories below
that root, using the resolved identity when available. Once a YouTube channel ID
has been resolved, later runs use that stable channel URL. Repeating a remembered
handle still selects the same archive. A different source cannot silently take
over an existing archive.

The current directory can already contain files. On initial creation, YTP indexes
matching information sidecars and nonempty media for the discovered identities.
Unrelated files and nested YTP archives are left alone. This adoption can satisfy
a baseline recipe; it cannot prove that existing files meet arbitrary custom
output options. File types and sidecar metadata exclude known audio-only outputs
from satisfying an original-video request. Initial indexing keeps a pending
phase until it finishes, so an interruption does not make the next run skip the
remaining existing files.
Automatic indexing uses sidecars and media; explicit `adopt`, described below,
also supports importing historical ledger evidence.

Continuing without a source, or with `sync`, requires an existing marker and
database. It never creates a replacement archive when either is missing. Check
the path or mounted drive when that happens.

Invalid saved manifest fields are reported before a mutating workflow changes
the archive. The diagnostic names the field to inspect; the original manifest
and database remain available for correction or restoration from a backup.

## Discovery and acquisition are separate

A sync enumerates its configured source scopes before selecting downloads. It
does not stop discovery at the first previously acquired item. `--limit` limits
the subsequent acquisitions, so it is useful for a trial run without changing
the discovery scope:

```sh
ytp youtube.com/@examplechannel --to ./archives/channel --limit 3
ytp youtube.com/@examplechannel --to ./archives/channel
```

Each enumeration records its timestamp, source, returned occurrences, and whether
it finished without an unresolved extraction failure. A narrowly identified
missing optional channel tab is recorded separately. Authentication, transport,
and malformed-output failures leave discovery partial. A site block stops
additional requests in the affected run rather than probing each remaining tab.

**A finished enumeration describes that observation.** It does not establish that
YouTube exposed every historical, private, deleted, restricted, or otherwise
unavailable item. An item disappearing from a later listing does not delete its
files or erase its earlier observations.

Live, upcoming, and still-processing items are deferred. A later sync can observe
their changed status and acquire them then. A retry without discovery cannot
learn that a previously observed live item has finished.

On current `main`, known live observations do not occupy an acquisition-limit
slot. If a new item's full metadata reveals live status later, the run saves
that observation and advances to ready work. Such deferrals can add metadata
lookups and increase the reported planned count; `--limit` still bounds the
nondeferred attempts. Unbound deferred items are visible in status.

When yt-dlp confirms a skip under explicitly selected `--min-filesize` or
`--max-filesize` limits, YTP records `policy_excluded`, with the reason visible
in `status --json`. These exclusions do not count as failures or acquired media
and do not trip the failure circuit. The same acquisition variant stays excluded
on later runs; changing the size options creates a new variant that can be attempted.

```sh
# Network discovery, without creating an archive or downloading media.
ytp youtube.com/@examplechannel --plan

# Preview an existing archive without modifying its archive state.
ytp --json sync ./archives/channel --plan
```

For an existing archive, a plan combines fresh observations with its saved state
and applies the same selection rules as a run: completed acquisitions, exclusions,
retry and repair choices, changed live status, and the acquisition limit. Items
absent from the latest listing retain their earlier observations. The preview
does not commit discovery or create acquisition records. It can use the network
and initialize the managed engine, but it does not download media. `status` and
`audit` need neither network discovery nor an engine installation.

In JSON, `projected_work` is the selected work after fresh discovery, while
`known_work` retains the saved-state view from before that discovery. Both lists
respect `--limit`. `recipe` and `variant` identify the selected output;
`default_recipe` identifies the archive's saved default. Each item's
`output_bound` says whether its destination is already stored. An unbound path is
provisional until the new acquisition resolves its metadata and binds a destination.
Selection does not guarantee a successful download: live items can be deferred,
and extraction or acquisition can still fail.

The projection uses the available observations without resolving every item's
full metadata. A later per-item check can change availability and advance the
run to another item within its acquisition limit.

To preview only already known work without discovery, network access, or engine
installation, use:

```sh
ytp retry ./archives/channel --plan --offline
```

Existing-archive previews take the archive lock and include interrupted running
acquisitions that an actual retry would recover. They leave attempt history,
files, and repair journals unchanged. With offline retry, `projected_work` and
`known_work` use the same stored observations.

Unfinished initial adoption or interrupted repair can change which files satisfy
the next run. Those operations require mutating recovery, so the preview reports
`projected_work: null` and explains the boundary in `projection_warnings` instead
of presenting an incomplete selection as final. `known_work` remains available
for inspection. A source circuit stop reports an empty projection and its
`stopped` reason because acquisition would not begin.

## Identity, occurrences, and output variants

For extractors with their own media IDs, acquisition identity combines the
extractor and media ID. YouTube identity therefore survives a title, handle, or
section change. The Generic extractor can produce the same ID for unrelated
URLs, so its identity also includes a hash of the webpage URL, including its
query string. Generic URLs are scoped conservatively rather than merged by
filename.

Completed acquisitions are reused when that identity and output intent match.
YTP does not currently detect or retain revisions of media edited remotely
under the same identity. A later source scan can update observations, but it
does not establish that previously acquired bytes match the current remote
rendition. Local hash and probe checks assess the saved artifacts.

Playlist occurrences remain separate from media identity. If a playlist repeats
the same video at several positions, YTP records those occurrences and plans one
acquisition of that media for each requested output variant within the archive.
Deduplication does not depend on an assumption that a video normally occupies
multiple YouTube tabs. Separate archive directories keep separate state and can
contain separate copies.

Recipes express the requested output: `original`, `mkv`, `compatible`, `audio`,
`mp3`, or `metadata`. An audio acquisition does not satisfy a request for the
original video.

The recipe selected when an archive is created becomes its saved default.
Without an explicit recipe, a new archive uses `download.recipe` from the
configuration, which defaults to `original`. For example, to create an archive
whose normal continuation keeps MP3 audio current:

```sh
ytp youtube.com/@examplechannel --recipe mp3 --to ./archives/audio-channel
```

A later `ytp sync ./archives/audio-channel`, or `ytp` from inside that directory,
uses its saved `mp3` recipe. Changing the global `download.recipe` does not change
an existing archive's default.

On an existing archive, `--recipe` selects an output for that run without changing
the saved default. To add audio to an archive that normally acquires `original`:

```sh
ytp sync ./archives/channel --recipe audio
```

Keep `--recipe audio` on later commands intended to continue that audio output.
Omitting it returns to the archive's saved default. `status --json` reports that
default in its `recipe` field.

Explicit managed arguments that affect the output are persisted and
fingerprinted into a separate variant, such as `original@<fingerprint>`.
Equivalent-looking argument vectors can therefore produce separate variants;
the fingerprint identifies the recorded request, not a content hash.

For example, to limit an archive's original-video format selection:

```sh
ytp sync ./archives/channel --recipe original -- --format "bv*[height<=1080]+ba/b"
```

Saved options are reused for subsequent runs of that recipe when no new explicit
arguments are supplied. Managed commands accept a restricted set of yt-dlp
options so a native argument cannot take over archive paths, completion events,
or subprocess execution. Use `ytp run` for direct native control; those runs do
not become YTP-managed acquisitions automatically.

## File layout and completion

On current `main`, newly bound archive destinations include the source's full
upload date, readable title, media ID, and an identity-derived suffix:

```text
2024/2024-03-15 - Example title [VIDEO_ID-a1b2c3d4]
```

The extension depends on the actual output. Other variants have their own
prefix directory. If a flat YouTube listing lacks a valid upload date, YTP
fetches item metadata for selected new items before binding their destination.
An item still lacking a valid full date uses `undated/` without a date prefix.
A plan can show a provisional name; newly selected live media remains unbound
until it is ready to acquire.

Existing destinations remain stable, including acquired, pending, partially
downloaded, and adopted paths. A later title or date does not rename them, and
ordinary sync does not move old files from `undated/`. This naming change does
not apply to one-off downloads. An explicit repair uses an independent
replacement path when the existing artifacts are shared with another acquired
variant, as described below.

Archive completion requires the final engine outcome and actual, nonempty files
inside the destination. An information JSON file, thumbnail, ledger entry, or
successful subprocess start alone cannot establish media completion. Reported
download identity must also match the planned item.

The metadata recipe has a separate `metadata_complete` acquisition state and
requires a valid information JSON file. It does not count as downloaded media.
For media recipes with a required container or audio format, the recorded output
must match that recipe. An MP4 container still does not by itself establish a
particular codec or universal player compatibility.

Acquisition status is historical evidence of the attempt. Current file health is
checked separately: a previously completed acquisition can subsequently have
missing or damaged artifacts.

## Check what is on disk

```sh
ytp status ./archives/channel
ytp --json status ./archives/channel
ytp audit ./archives/channel
ytp audit ./archives/channel --hash --probe
```

`status` separates the latest acquisition run from the latest remote enumeration.
It reports the saved default recipe, acquisition counts by output variant, and
the item keys, recipes, and required-file problems behind the missing-or-damaged
count. This makes it possible to choose the affected recipe when requesting
repair. The last run includes its outcome and compact counts; a finished
enumeration alone does not establish that acquisition finished.

In JSON, `last_scan` keeps its enumeration meaning, while `last_run` contains
`id`, `started_at`, `finished_at`, `status`, and a compact `summary`. It is `null`
before the first run. Malformed or oversized historical summaries produce a
`summary_error` while current archive counts remain available. Full per-item run
results are not repeated in this summary.

Metadata preparation can fail before a new item has an acquisition record.
`last_run.summary.preparation_failures` retains the first 20 such item keys,
recipes, and diagnostics; `preparation_failures_total` reports the full count.
These items remain unbound and eligible for ordinary continuation. Their failures
are separate from the missing-or-damaged count for previously completed work.

`acquisitions` remains the aggregate of stored acquisition rows;
`acquisitions_by_recipe` separates those counts by variant. `missing_items`
identifies the completed acquisitions counted by `missing`, including their
required artifact paths and current or retained problems. Failed acquisitions
remain in `failures`. `unacquired` separately counts non-excluded known items
without any acquisition record as `pending` or `deferred`; it does not count
every additional recipe that could be requested. `default_recipe` has the same
saved-default meaning as the existing `recipe` field.

`status` lists items suppressed with `exclude`, including their exact item keys,
reasons, and original exclusion times. Copy a listed key into
`ytp restore ITEM_KEY --path PATH` to make that item eligible under the normal
planning rules again. No earlier run output is needed, including for Generic
items whose keys contain a URL-derived suffix.

In JSON, `excluded` remains the count, and `excluded_items` contains records with
`item_key`, `reason`, and `excluded_at`, sorted by item key. `excluded_at` is the
time that the current exclusion was first recorded; excluding an already
excluded item can update its reason without resetting that time. Size-policy
exclusions remain separate under `policy_exclusions`.

These commands are read-only by default. An ordinary audit checks file presence
and compares its current size with the size recorded when acquired. Optional
checks add distinct evidence:

| Evidence | What it establishes |
| --- | --- |
| Presence and acquired size | A recorded file exists, is nonempty, and retains its recorded byte count |
| SHA-256 baseline | The bytes observed when that baseline was recorded |
| SHA-256 comparison | Whether the current bytes match the retained baseline |
| FFprobe result | Whether FFprobe can read audio or video stream structure |

A first hash baseline does not independently prove the original download was
correct. FFprobe does not decode and validate every media frame. Neither check
establishes that a remote source was exhaustively archived.

Use `--record` when the results should become persistent evidence for future
status and repair planning:

```sh
ytp audit ./archives/channel --hash --record
ytp audit ./archives/channel --probe --record
```

Hash and probe results are retained independently. A successful probe cannot
clear a known hash mismatch, and a matching hash cannot clear a known probe
failure. A failed comparison preserves the expected hash; it never replaces it
with the changed bytes. Recording an audit also preserves the acquired-size
baseline. Only a successful corresponding check, where applicable, or a new
successful acquisition can replace that evidence.

For metadata recipes, `--probe` also checks required `.info.json` files for valid
JSON up to 16 MiB and a matching media ID. Conflicting extractor fields or Generic
webpage URLs fail that check; matching legacy files containing only an ID remain
valid. Empty objects and files describing another item produce a probe failure.
Recording that failure makes older, incorrectly completed metadata acquisitions
eligible for explicit repair while preserving their bytes and verification
baselines until repair is requested.

For a YouTube acquisition with the exact baseline recipe `original`, `--probe`
also requires an actual video stream across its required media files. Attached
cover art does not satisfy that requirement. A readable audio-only acquisition
reports a probe failure explaining the missing video. An audio copy beside a
required video remains valid; missing or unreadable media retains its own
failure instead of making the audit infer absent video from incomplete evidence.

This check provides recovery for older releases that could explicitly adopt an
audio conversion as an original YouTube video. A read-only probe leaves the
acquisition unchanged. Recording the failure with `--probe --record` makes it
eligible for a subsequent `sync PATH --repair`, which preserves the recorded
files in quarantine before reacquisition.

Generic sources, `audio`/`mp3` recipes, and custom `original@...` variants retain
their audio-or-video structural check. Custom format choices can intentionally
request audio, and older generic acquisition records do not retain enough
source-format evidence to infer an original-video requirement. Those historical
generic cases require review of the source and requested output.

`audit --record` updates state; it does not download or quarantine anything.
`--probe` requires FFprobe and honors the configured FFmpeg tool location.

## Continue, repair, and exclude

| Action | Effect |
| --- | --- |
| `ytp URL`, or `ytp` inside its archive | Rescan and acquire new, pending, and previously failed work |
| `sync PATH` | Continue the same workflow at the named archive path |
| `retry PATH` | Process known pending and failed work without rescanning |
| `ytp --no-retry` | Leave previous failures alone during this run |
| `ytp --repair` | Also restore previously acquired items whose required artifacts are missing or known damaged |
| `exclude ITEM_KEY --path PATH` | Suppress future acquisition of that item across variants |
| `restore ITEM_KEY --path PATH` | Remove that suppression so ordinary planning rules apply again |

Each ordinary run makes a bounded attempt at its eligible work. Site blocks and
repeated shared failures can stop the run; rerunning does not mean retrying
forever within one invocation. `--retry` remains accepted as an explicit form of
the default, while `--no-retry` opts out for that invocation.

Deleting a previously acquired file does not silently authorize another
download. Use `--repair` on the same command to restore it. Retrying an unfinished
acquisition cannot bypass the explicit repair required for known-damaged,
previously acquired media.

Inside an archive, `ytp` continues its normal work. Use `ytp --repair` when you
also intend to restore missing or known-damaged acquisitions. From elsewhere,
name the archive path:

```sh
ytp sync ./archives/channel --repair
```

To suppress a known item from future work:

```sh
ytp exclude youtube:VIDEO_ID --path ./archives/channel
```

To remove that suppression later:

```sh
ytp restore youtube:VIDEO_ID --path ./archives/channel
```

Use the complete `item_key` from a JSON sync result or a reported failure.
For an existing exclusion, `status` also lists the key needed by `restore`.
Generic item keys include their URL-derived suffix. Exclusion preserves existing
files and observations. Restoring an exclusion does not erase a failed attempt;
ordinary runs can retry it. Restoration does not authorize repair of previously
acquired media, which still requires `--repair`.
Both `exclude` and `restore` reject unknown item keys. Restoring an already
restored, known item is harmless.

### Interrupted runs and repair preservation

Interrupting a run leaves its known work and partial files available for a later
run. The next mutating workflow recovers interrupted attempts before planning.
Read-only status does not quietly rewrite them as pending.

Before repairing existing artifacts, YTP writes a durable intent journal, marks
the acquisition as repairing, and moves files owned only by that acquisition into
a unique `.ytp/quarantine/` directory. It then marks the acquisition pending. The
originals are retained; repair does not delete them or overwrite an existing
quarantine file.

Adoption can associate the same file with several variants. When a repair finds
such shared artifacts, it leaves those files in place and gives the selected
acquisition a new output stem under `repaired/<repair-id>/`. For example, repairing
an adopted metadata variant preserves the original variant's media and sidecar.
The replacement is downloaded independently, including any postprocessing; other
variants keep their paths and verification evidence. The new stem is saved in
the repair journal and reused after interruption. Continue with the same
`retry PATH --recipe RECIPE --repair` or `sync` command; no manual file moves or
new recipe are needed.

If interruption occurs between moves, the journal identifies which original
and quarantine paths belong to the acquisition. Recovery finishes the remaining
moves before another download begins. A malformed journal, unknown acquisition,
unrecorded path, or conflicting original and quarantine file stops recovery
rather than moving unrelated data. Every pending journal is checked before any
recovery move. Journals must be regular JSON files of at most 16 MiB; malformed
or nonregular files remain untouched and produce an error instead of an
unbounded read. Older journals remain supported. Shared bytes already moved by
an interrupted older repair remain in their recorded quarantine location; the
selected acquisition still receives an independent replacement path. Quarantine
has no automatic deletion policy.

Repair also stops before moving files owned by a nested YTP archive. This check
applies to older acquisition records and interrupted repair journals as well as
new work. Those records remain available for ownership review; YTP does not
silently discard them or transfer the nested archive's files to its parent.

## Adopt an existing archive

Use adoption to bring an existing directory of yt-dlp downloads under YTP's
state and recovery rules. It is a local indexing operation: it does not contact
the source or download missing items.

First select the directory and the source it should follow:

```sh
ytp adopt ./existing-channel --source youtube.com/@examplechannel
ytp status ./existing-channel
```

Review the adoption result for skipped files, then continue the archive when
you are ready to discover and acquire source items:

```sh
ytp sync ./existing-channel
```

Later, `ytp` from inside `./existing-channel` performs the same continuation.
To inspect only the work already known from local indexing before that source
scan, use `ytp retry ./existing-channel --plan --offline`. A plain `sync --plan`
can contact the source; it reports fresh discovery separately from stored work.

When adoption creates a new archive, `--recipe` chooses its saved default just
as it does for a new source archive. Without it, adoption uses the configured
default recipe. Adding another recipe to an existing archive does not replace
its saved default; see [recipes and saved options](#identity-occurrences-and-output-variants).

Adoption reads information JSON sidecars and looks for matching, nonempty final
media files beside them. It leaves their names, locations, bytes, and the legacy
ledger unchanged. Thumbnails, sidecars without media, and intermediate fragment
files do not establish an original-media acquisition. `--recipe metadata` makes
metadata-only adoption explicit.

Information sidecars must be regular files containing a JSON object of at most
16 MiB. Invalid or nonregular sidecars are skipped while other matching files
continue to be indexed. The adoption result includes relative paths and error
messages in `errors`, alongside the total `invalid` count; malformed JSON contents
are not echoed in those diagnostics. A ledger must be a readable regular UTF-8
file, optionally with a byte-order mark. An explicit ledger that cannot be read
in that form fails before archive creation. Malformed nonblank entries in an
otherwise readable ledger are skipped and counted in `ledger_invalid`.
Named pipes cannot leave either read waiting for a writer.

A completed `adopt` scan returns exit code `0` even when it skips inputs. Use
`--json` and inspect `invalid`, `ledger_invalid`, and the sidecar diagnostics in
`errors` when automation requires every input to be accepted.

Both initial indexing and explicit `adopt` leave nested YTP archives under their
own ownership, including files reached through an alias. For a known video
source, files identified as audio-only by their extension or sidecar fields
cannot satisfy `original`. Adoption uses those records and file presence;
`audit --probe` inspects the actual streams. Original audio from an audio-only
source remains eligible for adoption.

By default, adoption reads `downloaded.txt` inside the archive if present. An
explicit `--ledger` path is relative to the working directory; a missing or
unreadable explicit ledger is an error. To select a ledger stored elsewhere,
use this form when adopting:

```sh
ytp adopt ./existing-channel --source youtube.com/@examplechannel --ledger ./legacy-downloads.txt
```

Duplicate ledger IDs are deduplicated as historical evidence. A ledger entry
without suitable local media remains
unverified and does not suppress a future acquisition. Generic legacy sidecars
without a usable webpage URL cannot establish an unambiguous remote identity and
are not automatically adopted as completed media.

An explicit ledger is validated before creating archive state or saving an auth
reference. Adoption into an existing archive accepts its recorded source aliases
after a channel handle has been resolved to a stable channel ID.

Previously acquired variants retain their verification evidence. Running adopt
again cannot bless altered bytes, replace an expected hash, or rehabilitate a
failed retry through file presence alone. Use audit and explicit repair for
those cases.

## State, storage, and backups

| Path inside the archive | Purpose |
| --- | --- |
| `.ytp/archive.json` | Archive identity, source, default recipe, and persisted variant options |
| `.ytp/state.sqlite3` | Observations, acquisitions, artifacts, attempts, runs, exclusions, and ledger evidence |
| `.ytp/archive.lock` | Cooperating-writer lock; its presence alone does not mean a run is active |
| `.ytp/repairs/` | Durable repair journals |
| `.ytp/quarantine/` | Files retained before explicit repair |

YTP serializes cooperating archive writers and uses SQLite's rollback journal.
Files and database changes are reconciled through recorded intent and recovery;
they are not one atomic transaction. Programs invoked outside YTP do not honor
its locks or update its state.

The application's archive registry is a convenience for finding saved archives.
A registration failure reports a warning without undoing a saved archive or
discarding the command's result. Commands that name the archive path remain
usable; `--all` requires a readable, valid registry.

On POSIX, a private supervisor retains the archive and destination lock leases
until the downloader's process group stops, including when the YTP caller is
killed. Interrupted work becomes available to a later run only after those
leases are released. Windows uses an owned Job Object for process cleanup. See
[process ownership](architecture.md#intent-is-explicit) for the containment limits.

The implementation relies on ordinary local filesystem locking and atomic
renames. Network shares and cloud-synchronized folders are not qualified for
these guarantees. Do not infer that a mapped drive has local filesystem
semantics merely because it has a familiar path.

Back up both media and the complete `.ytp` directory while archive writers are
stopped. Sidecars can recover some file identity, but they cannot reconstruct
exclusions, observation history, failed attempts, original verification
baselines, or every variant decision. Keep the database and repair journals as
part of the archive, including during a restore.

The implementation lives in [archive.py](../src/ytp/archive.py), with source
selection in [sources.py](../src/ytp/sources.py) and execution in
[service.py](../src/ytp/service.py). The storage and recovery checks are covered
by [archive tests](../tests/test_archive.py),
[filesystem boundary tests](../tests/test_archive_boundaries.py), and
[independent integration regressions](../tests/test_regressions_runner_review.py).
