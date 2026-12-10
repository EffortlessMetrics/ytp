from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci_scope.py"
_SPEC = importlib.util.spec_from_file_location("ci_scope", SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
scope = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(scope)


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)

    def git(*arguments: str) -> str:
        return subprocess.run(
            ["git", *arguments], check=True, capture_output=True, text=True, timeout=10
        ).stdout.strip()

    git("init", "--object-format=sha256")
    # Disposable fixture identity, independent of the contributor's Git settings.
    monkeypatch.setenv("GIT_AUTHOR_NAME", "YTP fixture")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "fixture@example.test")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "YTP fixture")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "fixture@example.test")
    (tmp_path / "README.md").write_text("Example\n")
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "-m", "initial")
    return tmp_path, git, git("rev-parse", "HEAD")


@pytest.mark.parametrize("event_name", ["pull_request", "push"])
@pytest.mark.parametrize(
    ("path", "full"),
    [
        ("README.md", False),
        ("docs/archives.md", False),
        (".github/workflows/publish.yml", False),
        (".github/workflows/ci.yml", True),
        ("scripts/ci_scope.py", True),
        ("src/ytp/cli.py", True),
        ("tests/test_cli.py", True),
        ("uv.lock", True),
        ("pyproject.toml", True),
        ("docs/example.py", True),
        ("new-build-config", True),
        pytest.param(
            "name\nwith-newline.py",
            True,
            marks=pytest.mark.skipif(sys.platform == "win32", reason="POSIX filename"),
        ),
    ],
)
def test_real_git_diff_selects_native_checks(repository, path: str, full: bool, event_name: str):
    root, git, base = repository
    changed = root / path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text("Changed\n")
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "-m", "candidate")
    event = {"pull_request": {"base": {"sha": base}}, "before": base}
    assert scope.select_scope(event_name, event, git("rev-parse", "HEAD"))[0] is full


def test_rename_into_documentation_still_checks_deleted_runtime_code(repository):
    root, git, _ = repository
    (root / "module.py").write_text("source\n")
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "-m", "source")
    base = git("rev-parse", "HEAD")
    (root / "docs").mkdir()
    git("mv", "module.py", "docs/moved.md")
    git("-c", "commit.gpgsign=false", "commit", "-m", "rename")
    assert scope.select_scope("push", {"before": base}, git("rev-parse", "HEAD"))[0]


@pytest.mark.parametrize("event_name", ["workflow_dispatch", "workflow_call", "schedule", ""])
def test_manual_release_and_unknown_invocations_always_run_full_suite(repository, event_name: str):
    _, _, base = repository
    assert scope.select_scope(event_name, {"before": base}, base)[0]


def test_reusable_default_overrides_inherited_pull_request_event(repository):
    root, git, base = repository
    (root / "README.md").write_text("Changed\n")
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "-m", "documentation")
    event = {"pull_request": {"base": {"sha": base}}}
    head = git("rev-parse", "HEAD")
    assert not scope.select_scope("pull_request", event, head)[0]
    assert scope.select_scope("pull_request", event, head, full_suite=True)[0]


@pytest.mark.parametrize("base", [None, "0" * 40, "0" * 64, "--stat", "a" * 64])
def test_missing_invalid_or_unavailable_base_cannot_skip_checks(repository, base):
    _, _, head = repository
    assert scope.select_scope("push", {"before": base}, head)[0]


def test_empty_diff_is_conservative(repository):
    _, _, head = repository
    assert scope.select_scope("push", {"before": head}, head)[0]


def test_invalid_event_file_writes_full_output(repository, monkeypatch: pytest.MonkeyPatch):
    root, _, head = repository
    event = root / "event.json"
    event.write_text(json.dumps(["not an event"]))
    output = root / "output.txt"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_SHA", head)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    subprocess.run([sys.executable, str(SCRIPT)], check=True, capture_output=True, timeout=10)
    assert output.read_text() == "full=true\n"
