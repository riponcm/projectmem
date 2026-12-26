"""File names read from git must match the names stored in memory.

git C-quotes a non-ASCII path unless it is asked for NUL-separated output, so
`"src/caf\\303\\251.py"` never matched the recorded `src/café.py`.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from projectmem.commands import backfill, context, precheck
from projectmem.models import Event
from projectmem.storage import append_event, initialize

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
