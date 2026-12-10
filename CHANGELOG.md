# Changelog

## 0.1.0a5 (alpha)

- Keep `config path` usable when the selected configuration is missing or invalid.
- Return schema-1 JSON error documents for managed argument errors and user
  interruption, preserving exit codes 2 and 130 and normal help/version output.
- Continue batch sync/retry after an expected per-archive filesystem failure,
  retaining failed outcomes and redacting their diagnostics.
- Allow `retry PATH --plan --offline` to preview saved work without discovery,
  engine startup, or archive-state changes. Include interrupted acquisitions in
  saved-archive previews without mutating their recorded status.
- Treat the archive registry as an advisory inventory. Preserve completed work
  and report registration failures without replacing malformed registry files;
  configured-root lookup can recover from manifests. Explicit `--all` rejects
  an invalid inventory instead of silently returning no archives.
- Reject nonregular sidecars and ledgers during adoption without blocking,
  including files replaced at the read boundary. Preserve existing file bytes.
- Validate persisted archive intent and repair-journal shape before recovery
  writes, and reject restoring an unknown item instead of reporting success.
- Share the engine installation deadline with subsequent metadata, capability,
  and runtime probes. Preserve the previous selection on validation timeout.
- Isolate disposable contributor configuration as well as application data, and
  ignore the documented development directory in Git.

## 0.1.0a4 (alpha)

- Apply the original-video evidence and nested-archive ownership checks to
  explicit adoption as well as automatic indexing. Known audio-only files cannot
  complete an original-video acquisition; generic audio sources remain supported.
- Refuse to move files owned by a nested archive during repair, including recovery
  from an older prepared repair journal. Preserve the child archive and existing
  parent records for inspection.
- Let explicit probing expose historical false completion. A baseline YouTube
  `original` needs actual video across its required media; cover art does not
  satisfy it. Required metadata-only sidecars must match their recorded item.
  `audit --probe --record` retains failed evidence for explicit `--repair`, while
  preserving existing hashes, acquired sizes, and historical status. Generic
  audio and deliberate audio variants retain their existing checks.
- Validate existing metadata sidecars before reusing them. Reject malformed or
  oversized JSON, missing media IDs, and conflicting identities without rewriting
  the existing file or counting it as successful metadata acquisition. Exclude
  rejected metadata from returned artifacts and reject nonregular files before
  reading, including a replacement FIFO at the read boundary.
- Reject invalid configured plugin directories before engine fallback, bootstrap,
  update, or pin can install a generation or change engine state.
- Refresh package resolution in the documented exact-version install and upgrade
  command so a cached package index does not hide a newly published alpha.

## 0.1.0a3 (alpha)

- Remove cookie fields and request headers recursively before writing new
  managed information sidecars. Disable upstream information-JSON persistence
  and attachment, including with `--embed-metadata`, so failed or interrupted
  jobs cannot leave an unsanitized new sidecar. Preserve existing files.
- Publish new sidecars without replacement, including when another program
  creates the destination during the write. Preserve competing files and report
  a disk failure if the filesystem cannot provide safe publication.
- Anchor explicit browser profile paths consistently for discovery and
  acquisition. Resolve TOML references against the config directory and save
  absolute paths with `auth set`; preserve profile names, keyrings, and containers.
  Report ambiguous older saved relative paths with a repair instruction.
- Document yt-dlp's read/write contract for exported cookie files and qualify
  synthetic Firefox-container authentication against actual local media.

- Add explicit system certificate trust through `[network] system_certs` and
  `--system-certs` / `--no-system-certs`. Apply it to discovery, downloads, raw
  execution, managed installers, and background updates while retaining TLS
  certificate and hostname verification.
- Classify certificate verification failures as `tls`, preserve their cause and
  trust guidance, and stop repeated channel probes and acquisitions after that
  shared failure. Preserve the certificate cause and guidance when later output
  exceeds the displayed diagnostic limit. Doctor reports the selected trust
  policy without a network probe.

## 0.1.0a2 (alpha)

- Retain POSIX archive, destination, and installer locks through a supervisor
  until owned writers stop, including after caller SIGTERM or SIGKILL. Bound
  cleanup after a leader exits with descendants holding its output pipes.
- Apply owned-process cleanup to managed engine installers and local probes.
  Preserve an incomplete candidate if writer shutdown cannot yet be confirmed.
- Commit engine policy and generation pointers together in schema-2 state.
  Migrate legacy policy on mutation and prevent fallback or background activation
  from overwriting a later manual decision, including a change back to the same
  generation or policy.
- Reject ambiguous generic collection locators before managed acquisition while
  preserving single-item URLs. Validate all completion-event identities.
- Record confirmed size-policy exclusions separately, preserve their reasons, skip retries
  of unchanged variants, and continue unrelated work without a failure stop.
- Accept recorded source aliases during adoption and validate an explicit
  ledger before creating state or changing an authentication reference.
- Make doctor probe the selected engine locally without installing, updating,
  activating a fallback, or migrating state.
- Select the `ytpx` distribution after PyPI rejected `ytp` during publisher
  setup. Keep the `ytp` command and module, run native platform checks on pull
  requests, and add an explicit workflow for publishing reviewed version tags
  through a trusted publisher.

- Lead with unquoted channel URLs and query-free short video links. Document
  shell-specific quoting, PowerShell handle syntax, and paths with spaces, and
  keep everyday examples on one line for cross-shell use.
- Accept an explicitly escaped source after `--`, including a single-hyphen
  video ID, while preserving native-option passthrough and no-source continuation.
- Make `ytp URL` the normal workflow: videos download directly, while channels,
  sections, and playlists create or continue an archive in the current directory.
- Continue a saved archive with `ytp` alone. Reuse saved source identity,
  authentication, recipe, and output options; retry previous failures by default.
  Keep explicit commands and add `--no-retry` for a deliberate opt-out.
- Index existing matching sidecars and media when creating an archive, leaving
  unrelated files and nested managed archives alone. Resume interrupted indexing
  from saved initial intent. Keep custom output variants and identified audio
  conversions separate from original-video acquisitions, and keep repair of
  previously acquired media explicit.
- Resolve an explicitly selected adoption ledger relative to the working
  directory and reject missing or unreadable ledgers before importing evidence.
- Reject substituted symlinks or junctions during repair, including recovery from
  an interrupted repair journal. Report SQLite failures through the normal
  archive error contract.

## 0.1.0a1 — 2026-12-07

Initial Python 3.15 rewrite: uv-managed yt-dlp generations, background update
checks, pinning and rollback; one-off and archive commands; video, playlist,
channel and section discovery; explicit recipes; SQLite acquisition/artifact
state; adoption, audit, exclusions, retry and non-destructive repair; named auth
references; local diagnostics and JSON output; synthetic and real-engine tests.

This starts the Python implementation's version history. It does not reuse the
version numbers or delivery claims of predecessor implementations.
