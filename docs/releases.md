# Publishing the alpha

The next candidate is `0.1.0a2`. The project, Python module, and installed command
are YTP / `ytp`. The candidate distribution name is `ytp`; `ytpx` is the fallback
only if actual PyPI registration rejects `ytp`. A missing public project page
does not establish ownership or availability.

Source installation remains usable while publication is pending. No merge,
tag push, or GitHub release publishes automatically.

## One-time publisher setup

Use the PyPI account that will own the project to configure a pending GitHub
trusted publisher with these exact values:

| Field | Value |
| --- | --- |
| PyPI project | `ytp` |
| Repository owner | `EffortlessMetrics` |
| Repository | `ytp` |
| Workflow | `publish.yml` |
| GitHub environment | `pypi` |

Create the corresponding GitHub `pypi` environment with the intended release
approval policy. The publisher uses short-lived OIDC credentials rather than a
stored API token. Pending-publisher configuration does not reserve the name;
the first successful upload creates the project. See the official
[PyPI project-creation guide](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/).

If PyPI refuses `ytp`, retain the command and module names, change only the
distribution metadata and install/upgrade documentation to `ytpx`, regenerate
`uv.lock`, and rerun verification before configuring the fallback publisher.
Do not silently switch the package name inside a publishing job.

## Candidate checks and publication

1. Review the candidate and run the Verify workflow on its exact commit. It
   checks lint, formatting, types, package construction, isolated wheel execution,
   and Linux, macOS, and Windows behavior with the real managed engine.
2. Retain the qualification limits in [verification](verification.md). Local
   integration and platform checks do not establish a complete live YouTube
   archive or qualify a user's browser-cookie profile.
3. Create the version tag, such as `v0.1.0a2`, on the reviewed commit. Confirm the
   executable version and `pyproject.toml` version agree.
4. Dispatch **Publish alpha** from that tag and supply its full reviewed commit
   SHA in `expected_sha`. The workflow rejects branches, mismatched tags, version
   mismatches, and a different commit. It builds the distributions, reruns Verify
   on the selected source, and then requests the `pypi` environment.
5. After the configured release approval, the publish job downloads those build
   artifacts and runs `uv publish --trusted-publishing always`. Only that job can
   request an OIDC token. Inspect the upload result before describing the name
   as claimed or the version as published.
6. Install the exact published version in a fresh tool environment and verify
   `ytp --version`, `ytp doctor`, and the managed-engine bootstrap. Then update
   the README from source-candidate instructions to the verified package install.

Package versions cannot be replaced after upload. A failed verification stays a
candidate; repair it before publication. The publishing implementation follows
[uv's publishing guide](https://docs.astral.sh/uv/guides/publish/).
