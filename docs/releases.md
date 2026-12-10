# Publishing the alpha

This procedure covers `ytpx==0.1.0a5`. The project, Python module, and installed
command are YTP / `ytp`; the Python distribution is `ytpx`.

On December 9, 2026, PyPI rejected pending-publisher setup for `ytp` with
"This project already exists." The approved fallback `ytpx` was accepted as a
pending publisher. The first successful upload published `0.1.0a2` and created
the [PyPI project](https://pypi.org/project/ytpx/0.1.0a2/) on that date. Later
versions use the established publisher. No merge, tag push, or GitHub release
publishes automatically.

## One-time publisher setup

The established GitHub trusted publisher uses these exact values. For a new
project, its owner would configure these as a pending publisher before the
first upload:

| Field | Value |
| --- | --- |
| PyPI project | `ytpx` |
| Repository owner | `EffortlessMetrics` |
| Repository | `ytp` |
| Workflow | `publish.yml` |
| GitHub environment | `pypi` |

Configure the GitHub `pypi` environment to allow selected tags matching `v*`,
with no deployment branches. Preserve any existing release-approval rules.
The publisher uses short-lived OIDC credentials rather than a stored API token.
Pending-publisher configuration does not reserve the name;
the first successful upload creates the project. See the official
[PyPI project-creation guide](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/).

The source metadata, lockfile, and install/upgrade instructions must use `ytpx`.
The module, console entry point, archive paths, and repository remain `ytp`.
Do not silently switch the package name inside a publishing job.

## Candidate checks and publication

1. Prepare the release metadata, README, and changelog before building or tagging.
   Confirm the distribution name and version, document the exact package install
   command, and remove candidate-only publication status from the README. The
   README is included in the uploaded package's long description; an edit made
   only after upload does not change those built distributions. Keep the alpha
   status and known qualification limits accurate.
2. Review the candidate and run the full Verify workflow on its exact commit. It
   checks lint, formatting, types, package construction, isolated wheel execution,
   and Linux, macOS, and Windows behavior with the real managed engine.
   Manual verification and the publication workflow's reusable call always run
   all three platforms, even for a candidate containing only documentation or
   publishing-workflow changes. An ordinary PR's quality-only result is not full
   release verification.
3. Retain the qualification limits in [verification](verification.md). Local
   integration and platform checks do not establish a complete live YouTube
   archive or qualify a user's browser-cookie profile.
4. Create the version tag, such as `v0.1.0a5`, on the reviewed commit. Confirm the
   executable version and `pyproject.toml` version agree.
5. Dispatch **Publish alpha** from that tag and supply its full reviewed commit
   SHA in `expected_sha`. The workflow rejects branches, mismatched tags, version
   mismatches, and a different commit. It builds the distributions, reruns Verify
   on the selected source, and then requests the `pypi` environment.
6. After the environment's deployment rules pass, the publish job downloads the
   build artifacts and runs `uv publish --trusted-publishing always`. Only that job can
   request an OIDC token. Inspect the upload result before describing the name
   as claimed or the version as published.
7. Install the exact published version in a fresh tool environment and verify
   `ytp --version`, `ytp doctor`, and the managed-engine bootstrap. Check that the
   published package description and installation instructions match the release.

Package versions cannot be replaced after upload. A failed verification stays a
candidate; repair it before publication. The publishing implementation follows
[uv's publishing guide](https://docs.astral.sh/uv/guides/publish/).
