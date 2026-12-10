# Retaining source revisions

Status: implementation design. The commands and catalog below are proposed;
ordinary sync currently acquires new or unfinished items and does not check
completed items for remote edits.

## The user problem

A downloaded video can remain locally intact after its publisher trims or edits
the remote video. The archive should be able to report evidence of that change
and acquire the current version separately while retaining the earlier files.
An output recipe describes the requested format. A local audit describes the
files already held. Neither represents a source revision.

The first implementation should answer three questions:

1. Which retained items have evidence of a changed remote version?
2. What evidence supports each suspected change, and what remains unknown?
3. Can the user acquire the current version without modifying earlier media,
   verification baselines, partial downloads, or acquisition history?

## Proposed interface

Keep ordinary `ytp` continuation unchanged. Revision checks require an explicit
network operation; acquiring another version requires an explicit selection.

```sh
# Proposed commands; not present in the current CLI.
ytp revisions status ./channel-archive
ytp revisions check ./channel-archive --limit 20
ytp revisions acquire REVISION_ID --path ./channel-archive
```

`status` is local and read-only. `check` records metadata observations without
downloading media. `acquire` attempts the selected currently available version.
It cannot retrieve a historical remote version which the provider no longer
serves. Before acquisition, recheck the candidate; if the source has changed
again, report that fact instead of silently substituting a different version.

The default check budget should be small and explicit. Select retained items
with no previous check first, then the least recently checked, with item key as
a deterministic tie-breaker. Repeated bounded checks must advance through the
collection. An explicit item selection should allow investigating one video.
Use the archive's saved authentication reference and the ordinary failure
circuit. Do not rotate credentials, retry a site block across every item, or
add a background service.

Human output should show the item, candidate ID, before/after signals, observed
times, retained versions, and the next applicable command. JSON should expose
those objects without calling a suspected edit a confirmed content difference.

## Evidence and comparison

Record an immutable observation with:

- Archive ID, item key, observation ID, and observed time.
- Origin: retained information sidecar, new remote check, or completed acquisition.
- Stable source URL and extractor/media identity.
- Available upload date, duration, modification timestamp/date, and live state.
- Engine version and the observation outcome.

Persist an allowlist of these fields. Do not persist request headers, cookies,
format URLs, or a complete metadata dump in the revision catalog.

Duration must be a finite nonnegative number; timestamps and dates must have
validated representations. Missing, malformed, and incomparable values remain
unknown. The provider's upload date is not a modification date. A changed title,
thumbnail, view count, or available format list does not by itself select another
media acquisition.

An initial policy can treat a duration difference of at least one second, or a
changed available modification timestamp/date, as a candidate signal. Preserve
the exact observations and comparison rule so the report explains the result.
The one-second tolerance reduces rounding noise; it deliberately misses smaller
duration changes and must be stated in help and structured output.

Equal duration does not prove equal content. A modification timestamp can change
for reasons other than edited media. These signals select candidates for a
fresh capture; they do not provide a remote content hash or exhaustive edit
detection. Metadata becoming available where it was previously absent establishes
new evidence, not proof of an intervening edit.

For an existing archive, a matching retained sidecar can provide the initial
comparison baseline. Record that provenance and its limitations. If no usable
baseline exists, the first successful check establishes a reference for future
checks; it must not claim to describe the version originally downloaded. A local
file hash remains a local-byte baseline and is not compared to these source signals.

An existing parent can contain recipes captured at different times. Every
sidecar-derived baseline must identify its owning acquisition, recipe/variant,
artifact path, and recorded capture time. It describes that capture only;
another variant is not presumed to contain the same source version.
An adopted file's original capture time can be unknown. Its adoption timestamp
or filesystem timestamp must not silently become the original capture time;
keep those events and their provenance separate.

## Storage decision

Use a parent-owned revision catalog and an ordinary nested YTP archive for each
explicitly acquired candidate. This keeps source revision identity separate from
recipe identity while reusing download, audit, partial-file, and repair behavior.
The parent archive's existing acquisition tables and paths remain unchanged.

Suggested locations:

| Path | Purpose |
| --- | --- |
| `.ytp/source-revisions.sqlite3` | Observation history, check scheduling, candidate state, and links to retained revisions |
| `revisions/ITEM_DIGEST/REVISION_ID/` | A revision's media and its own complete `.ytp` state |

Use a stable digest of the existing item key for the directory component. IDs
are opaque; directory names must not imply that every intervening remote version
was observed or captured. Each child archive records the parent archive ID,
source item key, and revision ID. The catalog records the child archive ID and
relative path. Validate all of these before any child operation.

Revision children require a new manifest schema with a mandatory
`source_revision` role, parent binding, and expected observation ID. The parent
keeps its existing schema. This is a compatibility boundary: current older YTP
versions reject an unsupported child manifest before writing, while continuing
to operate the unchanged parent. Extra optional fields in a schema-1 manifest
would not protect a child from an older writer and are insufficient.
Version the child manifest independently of its acquisition database: the new
writer guard does not require changing the existing acquisition-table schema.

The catalog needs four distinct records:

| Record | Required relationships |
| --- | --- |
| Catalog identity | Schema version and owning parent archive ID |
| Observation | Immutable metadata evidence for one item and observation time |
| Item check state | Latest check, comparison baseline, and scheduling timestamp |
| Revision candidate | Baseline and changed observation IDs, comparison reasons, state, child identity/path, and selected output intent |

Observation IDs must not be a raw hash of full metadata; volatile or private
fields should not become identity. A separate comparison fingerprint may dedupe
equivalent pending candidates, but equal fingerprints establish equivalent
observed signals only. Record a new observation time when checking again.

Use SQLite foreign keys, full synchronous writes, bounded records, and the
parent archive lock. Initialize the catalog exclusively and verify ownership on
every open. Read-only status must not create or migrate it. Reject symlinked,
nonregular, corrupt, unsupported, or differently owned catalog state before
writing files. An older YTP can continue using the parent because it does not
modify the separate catalog and already respects nested archive ownership.

### Why use a child archive

The existing schema keys acquisitions and artifacts by item and output variant.
Adding source revision to every acquisition, artifact, attempt, repair journal,
ownership query, and migration would expand the first implementation's recovery
surface substantially. Encoding the revision into the recipe would hide the
distinction the feature needs to expose.

A nested archive gives each revision independent acquisition state through an
existing tested boundary, with the additional manifest and controller guards
specified here. The cost is explicit aggregation: parent status and
audit must describe child revisions separately, and archive moves/backups must
preserve the whole directory. Do not call the parent healthy after checking only
its original acquisition. Do not register every child as an independent global
subscription or make `sync --all` rediscover every historical revision.

If later requirements demand cross-revision planning as one SQL transaction,
reconsider a versioned acquisition schema. That is not needed for explicit,
bounded checks and independently retained captures.

## Acquisition and recovery

Hold the parent lock while selecting or recording a candidate. Operations that
also access a child take locks in parent-then-child order. Direct mutating child
commands must reject the request and identify the parent revision command to
use. They must not acquire a child lock and then try to obtain the parent lock.
Read-only child status and audit can operate independently. Keep parent operations
bounded by the existing process ownership and failure-circuit rules.

Only the parent revision controller can supply the mutation capability for a
revision child. Validate that capability, the held parent lock, and every
catalog/manifest binding before changing its state. Ordinary sync, retry, adopt,
exclude/restore, repair, and audit recording must honor this boundary. Child
registration must be rejected by the ordinary archive registry as well as
omitted by the controller, so direct use cannot enroll it in `sync --all`.

Once a capture completes, a missing or damaged historical artifact cannot be
repaired by downloading today's URL under the old revision identity. Preserve
the original evidence and report the damage. Restoring matching bytes from a
backup is a separate recovery operation; acquiring the current source creates
another observation/capture. Recording additional local verification evidence
also requires the parent controller and cannot replace an existing failed
baseline with the damaged bytes.

1. Validate the catalog, selected item, candidate, output intent, and child path.
2. Recheck source metadata with the archive's selected authentication profile.
3. If it is no longer comparable to the selected candidate, record a new
   observation and report a superseded candidate. Do not download under an
   obsolete claim about the source version.
4. Durably record pending acquisition intent and an exclusively owned child
   destination before creating or writing its media.
5. Create or reopen the child with the recorded parent/revision binding. Refuse
   an unrelated existing directory or archive. An interrupted initialization
   must be recognized by durable ownership evidence; never remove an arbitrary
   incomplete directory to make a retry work.
6. Apply the parent's selected base recipe and exact saved output options without
   changing the parent's default or implicitly selecting every historical variant.
7. Run the existing acquisition workflow. A retry reuses that child and its
   partial files. The earlier revision remains untouched.
8. Record the metadata actually observed during acquisition and the resulting
   local evidence. If it differs from the selected check, retain the capture but
   report the changed observation instead of labelling it as the expected revision.
9. Advance the comparison baseline only after a successful capture is associated
   with its actual observation. A failed download or metadata-only result does
   not establish that a new media version was retained.

### Child initialization ownership

The existing `Archive.create()` sequence alone is not sufficient for resumable
revision initialization: interruption before its final manifest leaves an
unrecognized `.ytp` directory. The controller must add an explicit owner protocol:

1. Allocate immutable revision and child archive IDs plus a random ownership
   token, and commit them with the exact relative destination in the catalog.
2. Claim the previously absent destination with exclusive directory creation.
   Publish an owner marker exclusively before creating the child database.
   It contains the parent ID, revision ID, child ID, and ownership token.
3. Initialize the child with the preallocated ID, publish its revision manifest,
   and only then mark initialization acknowledged in the parent catalog. No
   downloader runs before that acknowledgement.
4. On retry, require both the catalog and matching owner marker to authorize
   recovery of an incomplete child. Preserve incomplete metadata in a uniquely
   named recovery directory before initializing replacement metadata. No media
   can exist from this operation before initialization completes.
5. If the process stopped after exclusive directory creation but before the
   marker was published, the unmarked directory is not safe to claim or remove
   automatically. Retain it and report that exact recovery boundary. A new
   explicitly selected destination can proceed without touching those bytes.

The owner marker must not be treated as a portable bearer authorization: its
token and IDs must agree with the locked parent catalog and intended path.
Refuse symlinked markers/state and existing unrelated directories. A completed
child found before catalog acknowledgement can be reconciled from the matching
bindings; a missing marker, conflicting ID, or unsupported schema stops the
operation. The failure tests must include every boundary in this sequence.

No step overwrites an earlier revision, automatically cleans its files, or
replaces its local verification baselines. A newer capture failing cannot make
an older healthy capture fail its own audit.

| Interruption or conflict | Required next-run behavior |
| --- | --- |
| Metadata check interrupted | Earlier observations and captures remain valid; no new media is claimed |
| Candidate saved, child not initialized | Resume only the durably owned destination |
| Directory created before owner marker | Preserve the unmarked directory and report the unresolved ownership boundary |
| Child initialized before catalog acknowledgement | Reconcile its parent/revision binding and child archive ID |
| Download interrupted | Reopen the same child and reuse its saved stem and partial files |
| Child acquisition completed before parent update | Reconcile actual child completion before starting another transfer |
| Another process created the destination | Stop without replacing or adopting unrelated files |
| Parent or child identity differs | Stop before mutation and identify the conflicting relationship |
| Check and download observe different signals | Retain bytes and both observations; report the mismatch accurately |

The catalog and child database are not one atomic transaction. These durable
states and reconciliation rules are therefore part of the implementation, not
optional cleanup after the first successful path.

## Integration requirements

- Parent status reports candidate and retained revision counts separately from
  its original acquisition counts. It shows failed/incomplete child captures.
- Parent audit either checks every catalogued retained revision under explicit
  scope or clearly reports that revision health was not checked. Expose the
  exact child path for a focused audit or repair.
- Excluding a parent item suppresses routine revision checks. Explicitly
  inspecting it does not remove the exclusion or authorize acquisition.
- Check/acquire honor offline mode, saved auth paths, system-certificate policy,
  engine pinning, stopping conditions, and the JSON stdout contract.
- Backups include the catalog and every revision's complete state. Parent moves
  work through relative child paths; stale global registrations stay a separate
  convenience issue.
- No raw cookie data, private format URL, or complete source response is emitted
  into normal progress, receipts, or public diagnostics.

## Acceptance evidence before enabling the commands

Use synthetic metadata and changing media served on localhost. The normal test
suite must not depend on public YouTube availability or personal cookies.

1. A duration/modification signal change produces an explainable candidate;
   unchanged signals, title-only changes, missing values, and rounding cases
   have distinct expected outcomes.
2. Bounded checks rotate through a collection and resume without repeatedly
   inspecting only its first items. A shared block stops further probes.
3. The original bytes, paths, hashes, probe evidence, and attempts survive a
   successful second capture and every failure/interruption boundary above.
4. Actual local yt-dlp/FFmpeg acquisition writes the second capture to its own
   archive, and retry reuses the same partial-file path.
5. Recipe selection and source revision stay distinct in storage, status, audit,
   and repair, including an original-video plus audio-variant case.
6. Symlink, nested archive, corrupt catalog, wrong owner, duplicate candidate,
   conflicting destination, and parent-death cases stop or recover without
   overwriting unrelated data. Direct child sync/repair/adoption/registration
   is rejected; an old YTP cannot write the new child manifest schema.
7. Read-only status remains offline and byte-preserving. JSON output is one
   document; progress contains no request credentials.
8. Native Windows and POSIX runs exercise child ownership and interrupted
   catalog/child reconciliation. Existing archive regression tests remain green.

This design does not qualify live-source detection. A later scoped public-source
check must report what was actually observed; local fixtures establish the
state and acquisition behavior, not a provider's completeness or timestamp quality.
