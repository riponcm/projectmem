"""File names read from git must match the names stored in memory.

git C-quotes a non-ASCII path unless it is asked for NUL-separated output, so
`"src/caf\\303\\251.py"` never matched the recorded `src/café.py`.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from projectmem import edit_hook
from projectmem.commands import backfill, context, precheck
from projectmem.models import Event
from projectmem.safepath import unquote_git_name
from projectmem.storage import append_event, initialize, read_events

NAMES = ["src/café.py", "src/登录.py", "src/two words.py", "src/plain.py"]


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "src").mkdir()
    for name in NAMES:
        (tmp_path / name).write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "initial")
    return tmp_path


def _edit_all(root: Path) -> None:
    for name in NAMES:
        (root / name).write_text("x = 2\n", encoding="utf-8")


def test_precheck_reads_staged_and_working_tree_names(repo):
    _edit_all(repo)
    assert sorted(precheck._get_working_tree_files(repo)) == sorted(NAMES)

    _git(repo, "add", ".")
    assert sorted(precheck._get_staged_files(repo)) == sorted(NAMES)


def test_precheck_warns_about_a_staged_non_ascii_file(repo, capsys):
    initialize(repo)
    append_event(
        Event(type="attempt", outcome="failed", summary="tried a global lock", location="src/café.py"),
        repo,
    )
    _edit_all(repo)
    _git(repo, "add", "src/café.py")

    precheck.run(root=repo)

    assert "tried a global lock" in capsys.readouterr().out


def test_backfill_reads_commit_names(repo):
    assert sorted(backfill.get_commit_files("HEAD", repo)) == sorted(NAMES)


def test_context_keeps_the_first_letter_of_an_unstaged_file(repo):
    """An unstaged entry starts with a space, which is part of its status."""
    (repo / "src/plain.py").write_text("x = 2\n", encoding="utf-8")
    assert context._get_git_status_files(repo) == ["src/plain.py"]


def test_context_reads_status_names(repo):
    _edit_all(repo)
    assert sorted(context._get_git_status_files(repo)) == sorted(NAMES)


def test_names_older_versions_saved_quoted_still_match(repo, capsys):
    initialize(repo)
    old = {
        "type": "attempt", "outcome": "failed", "summary": "tried a global lock",
        "files": [r'"src/caf\303\251.py"', r'"src/\347\231\273\345\275\225.py"', "src/plain.py"],
    }
    log = repo / ".projectmem" / "events.jsonl"
    log.write_text(json.dumps(old) + "\n", encoding="utf-8")
    assert read_events(repo)[0].files == ["src/café.py", "src/登录.py", "src/plain.py"]
    assert "global lock" in edit_hook.ProjectMemory(repo).report("src/café.py")
    assert r"caf\\303" in log.read_text(encoding="utf-8")  # the log itself is not rewritten


@pytest.mark.parametrize("name", ['"', '""', r"src\303.py", r'"C:\new\dir"', '"a\\', r'"\q"', r'"\30"'])
def test_other_names_are_left_alone(name):
    assert unquote_git_name(name) == name


def test_backfill_asks_git_for_names_only(repo, monkeypatch):
    # With log.showSignature, the check of a signed commit is printed first.
    asked = []
    monkeypatch.setattr(backfill, "git_file_list", lambda args, root, timeout: asked.append((args, timeout)) or [])
    backfill.get_commit_files("HEAD", repo)
    [(args, timeout)] = asked
    assert "--no-show-signature" in args and timeout >= 30  # a huge commit takes a while
