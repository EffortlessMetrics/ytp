# Changelog

## Unreleased

- Lead with unquoted channel URLs and query-free short video links. Document
  shell-specific quoting, PowerShell handle syntax, and paths with spaces, and
  keep everyday examples on one line for cross-shell use.
- Accept an explicitly escaped source after `--`, including a single-hyphen
  video ID, while preserving native-option passthrough and no-source continuation.
- Mark the development distribution name as temporary while retaining the `ytp`
  command and source-install instructions.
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
