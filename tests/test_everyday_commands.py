"""Small things people run into in a normal day."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from projectmem.cli import app
from projectmem.commands import wrap
from projectmem.project_registry import projects
from projectmem.storage import ensure_gitignore_entry, initialize, issue_lock, read_events


def run(*args: str):
    return CliRunner().invoke(app, list(args))


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "shop"
    (root / "src").mkdir(parents=True)
    (root / "src" / "auth.py").write_text("x = 1\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    monkeypatch.chdir(root)
    initialize(root)
    run("log", "login loops", "--at", "src/auth.py:1")
    run("attempt", "cleared the cookie", "--failed", "--at", "src/auth.py:1")
    return root


@pytest.mark.parametrize("command", [("brief",), ("export", "--stdout"), ("context",),
                                     ("wrap", "claude", "--preview"), ("precheck", "src/auth.py")])
def test_a_subfolder_shows_the_same_as_the_project(project, monkeypatch, command):
    top = run(*command)
    monkeypatch.chdir(project / "src")
    below = run(*command)
    assert (below.exit_code, below.output) == (top.exit_code, top.output)


def test_precheck_takes_a_file_name_relative_to_the_subfolder(project, monkeypatch):
    monkeypatch.chdir(project / "src")
    assert "cleared the cookie" in run("precheck", "auth.py").output


def test_export_from_a_subfolder_writes_the_project_file(project, monkeypatch):
    monkeypatch.chdir(project / "src")
    run("export")
    assert (project / "CLAUDE.md").exists() and not (project / "src" / "CLAUDE.md").exists()


def test_precheck_hook_is_silent_in_another_repository_inside(project, monkeypatch):
    inner = project / "vendor" / "lib"
    inner.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=inner, check=True)
    monkeypatch.chdir(inner)
    assert run("precheck").output == ""


@pytest.mark.parametrize("agent", ["generic", "some-new-agent"])
def test_wrap_generic_copies_to_the_clipboard(project, monkeypatch, agent):
    copied, real = [], subprocess.Popen

    class Clipboard:
        returncode = 0

        def communicate(self, data, timeout=None):
            copied.append(data)
            return b"", b""

    def popen(argv, **kwargs):
        if argv[0] not in ("pbcopy", "xclip", "clip"):
            return real(argv, **kwargs)
        assert set(kwargs) == {"stdin"}  # Popen has no `timeout`
        return Clipboard()

    monkeypatch.setattr(wrap.subprocess, "Popen", popen)
    result = run("wrap", agent)
    assert result.exit_code == 0, result.output
    assert copied or (project / ".projectmem" / "context_inject.md").exists()


def test_init_prints_the_name_that_works(tmp_path, monkeypatch):
    for parent in ("a", "b"):
        root = tmp_path / parent / "My App"
        root.mkdir(parents=True)
        monkeypatch.chdir(root)
        shown = run("init", "--no-watch").output
        name = re.search(r"pjm project use (.+)", shown).group(1).strip()
        assert name in {p.id for p in projects()}
        assert run("project", "use", name).exit_code == 0


def test_snooze_marker_is_not_committed(project):
    ensure_gitignore_entry(project)
    assert ".projectmem/precheck.snooze" in (project / ".gitignore").read_text().splitlines()


def test_issues_logged_at_the_same_moment_get_their_own_numbers(project):
    code = "from projectmem.cli import app; app()"
    started = [subprocess.Popen([sys.executable, "-c", code, "log", f"bug {i}"], cwd=project,
                                stdout=subprocess.DEVNULL) for i in range(6)]
    assert all(p.wait(60) == 0 for p in started)
    ids = [e.issue_id for e in read_events(project) if e.type == "issue"]
    assert len(ids) == 7 and len(set(ids)) == 7
    assert not (project / ".projectmem" / ".issue.lock").exists()


def test_a_lock_left_by_a_killed_process_does_not_block(project):
    lock = project / ".projectmem" / ".issue.lock"
    lock.touch()
    os.utime(lock, (1, 1))
    with issue_lock(project):
        assert lock.exists()
    assert not lock.exists()
