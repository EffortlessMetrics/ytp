"""Select expensive platform checks conservatively from a complete Git diff."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

_FAST_PATHS = frozenset(
    {
        "README.md",
        "CONTRIBUTING.md",
        "AGENTS.md",
        "LICENSE-APACHE",
        "LICENSE-MIT",
        ".github/workflows/publish.yml",
    }
)
_OBJECT_ID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")


def select_scope(
    event_name: str, event: dict, head: str, *, full_suite: bool = False
) -> tuple[bool, str]:
    """Return whether all native platforms are needed, with a fixed safe reason."""
    if full_suite or event_name not in {"pull_request", "push"}:
        return True, "Manual, reusable, or unrecognized invocation: run all platforms."
    try:
        base = (
            event["pull_request"]["base"]["sha"]
            if event_name == "pull_request"
            else event["before"]
        )
    except KeyError, TypeError:
        return True, "Comparison base is unavailable: run all platforms."
    if any(
        not isinstance(sha, str) or not _OBJECT_ID.fullmatch(sha) or not sha.strip("0")
        for sha in (base, head)
    ):
        return True, "Comparison identity is invalid: run all platforms."
    try:
        result = subprocess.run(
            ["git", "diff", "--no-ext-diff", "--name-only", "--no-renames", "-z", base, head, "--"],
            capture_output=True,
            check=True,
            timeout=30,
        )
        paths = result.stdout.decode("utf-8").rstrip("\0").split("\0")
    except OSError, subprocess.SubprocessError, UnicodeError:
        return True, "Complete changed paths are unavailable: run all platforms."
    if not all(
        path in _FAST_PATHS or (path.startswith("docs/") and path.endswith(".md")) for path in paths
    ):
        return True, "Runtime, tests, CI, or unrecognized paths changed: run all platforms."
    return False, "Only documentation or the publishing workflow changed: quality checks suffice."


def main() -> None:
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        if not isinstance(event, dict):
            raise ValueError("Expected an event object")
    except KeyError, OSError, UnicodeError, ValueError:
        event = {}
    full, reason = select_scope(
        os.environ.get("GITHUB_EVENT_NAME", ""),
        event,
        os.environ.get("GITHUB_SHA", ""),
        full_suite=os.environ.get("YTP_FULL_SUITE") == "true",
    )
    print(reason)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"full={str(full).lower()}\n")


if __name__ == "__main__":
    main()
