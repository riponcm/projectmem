"""A cloned or unzipped repository must not steer projectmem outside itself."""
from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from projectmem import edit_hook, safepath
from projectmem.cli import app
from projectmem.commands import watch as watch_command
from projectmem import safepath
from projectmem.commands import init
from projectmem.project_registry import RegistryError, projects, register, unregister
from projectmem.storage import ProjectMemError, initialize, read_events, require_mem_dir

pytestmark = pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    monkeypatch.chdir(root)
    initialize(root)
    return root


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    path = tmp_path / "outside.txt"
    path.write_text("original\n")
    return path


def run(*args: str):
    return CliRunner().invoke(app, list(args))


def git(where: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=where, check=True, capture_output=True)


def own_link(path: Path, target) -> None:
    path.unlink(missing_ok=True)
    path.symlink_to(target)


def relink(path: Path, target) -> None:
    """A link that came with the repository: git tracks it."""
    own_link(path, target)
    git(path.parent, "add", "-f", "--", path.name)


@pytest.mark.parametrize(
    "name",
    ["events.jsonl", "summary.md", "plan.md", "PROJECT_MAP.md", "AI_INSTRUCTIONS.md",
     "watch.log", ".current_issue", "Summary-other-spelling.md"],
)
def test_memory_link_leaving_the_project_is_refused(project, outside, name):
    relink(project / ".projectmem" / name, outside)
    with pytest.raises(ProjectMemError, match="outside this project"):
        require_mem_dir(project)
    run("note", "hello")
    run("init", "--no-watch", "--no-hooks")
    assert outside.read_text() == "original\n"


def test_linked_memory_folder_and_issues_folder_are_refused(project, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    issues = project / ".projectmem" / "issues"
    issues.rmdir()
    relink(issues, elsewhere)
    assert run("log", "a bug").exit_code != 0
    git(project, "rm", "-q", "--cached", ".projectmem/issues")
    issues.unlink()
    (project / ".projectmem").rename(tmp_path / "moved")
    relink(project / ".projectmem", tmp_path / "moved")
    unregister(str(project))
    with pytest.raises(ProjectMemError):
        require_mem_dir(project)
    assert not list(elsewhere.iterdir())


def test_dangling_link_and_link_into_git_are_refused(project, tmp_path):
    summary = project / ".projectmem" / "summary.md"
    relink(summary, tmp_path / "not-there")
    run("note", "hello")
    assert not (tmp_path / "not-there").exists()
    hook = project / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\n")
    relink(summary, "../.git/hooks/pre-commit")
    run("note", "again")
    assert hook.read_text() == "#!/bin/sh\n"


def test_link_that_stays_inside_the_project_keeps_working(project):
    notes = project / "notes"
    notes.mkdir()
    (notes / "plan.md").write_text("## Ideas\n")
    relink(project / ".projectmem" / "plan.md", "../notes/plan.md")
    assert run("plan", "kept").exit_code == 0
    assert "kept" in (notes / "plan.md").read_text()


@pytest.mark.parametrize("name", ["plan.md", "summary.md", "events.jsonl"])
def test_your_own_link_keeps_working(project, outside, name):
    outside.write_text("")
    own_link(project / ".projectmem" / name, outside)
    assert run("note", "kept in my notes folder").exit_code == 0
    assert run("plan", "kept too").exit_code == 0
    assert outside.read_text()
    assert (project / ".projectmem" / name).is_symlink()


def test_worktree_sharing_the_main_memory_keeps_working(project, tmp_path):
    git(project, "add", ".projectmem")
    git(project, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "memory")
    tree = tmp_path / "tree"
    git(project, "worktree", "add", "-q", str(tree))
    for path in sorted((tree / ".projectmem").rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    (tree / ".projectmem").rmdir()
    (tree / ".projectmem").symlink_to(project / ".projectmem")
    os.chdir(tree)
    assert run("note", "from the worktree").exit_code == 0
    assert read_events(project)[-1].summary == "from the worktree"


def test_your_own_claude_md_link_is_written(project, outside):
    own_link(project / "CLAUDE.md", outside)
    assert run("init", "--no-watch", "--no-hooks").exit_code == 0
    assert "projectmem" in outside.read_text()


def test_own_link_works_inside_a_git_hook(project, outside, monkeypatch):
    # git exports these to hooks, relative to the top folder.
    outside.write_text("")
    monkeypatch.setenv("GIT_DIR", ".git")
    monkeypatch.setenv("GIT_INDEX_FILE", ".git/index")
    own_link(project / ".projectmem" / "plan.md", outside)
    require_mem_dir(project)


@pytest.fixture
def terminal(monkeypatch):
    """A person at a terminal, who gives these answers and is not asked again."""
    def answer(*replies):
        waiting = list(replies)
        monkeypatch.setattr(init, "sys", SimpleNamespace(
            stdin=SimpleNamespace(isatty=lambda: True), stdout=SimpleNamespace(isatty=lambda: True)))
        monkeypatch.setattr(init.typer, "confirm", lambda text: waiting.pop(0))
        return waiting
    return answer


QUIET = {"no_watch": True, "no_hooks": True, "no_mcp_config": True}


def test_confirming_a_link_once_is_the_way_out(project, outside, terminal, tmp_path):
    plan = project / ".projectmem" / "plan.md"
    relink(plan, outside)
    with pytest.raises(ProjectMemError, match="pjm init"):
        require_mem_dir(project)
    waiting = terminal(True)
    init.run(root=project, **QUIET)
    assert waiting == []
    init.run(root=project, **QUIET)  # remembered
    require_mem_dir(project)
    # Another target is another question.
    (tmp_path / "elsewhere").write_text("")
    relink(plan, tmp_path / "elsewhere")
    with pytest.raises(ProjectMemError):
        require_mem_dir(project)


def test_saying_no_keeps_a_link_refused(project, outside, terminal):
    relink(project / ".projectmem" / "plan.md", outside)
    terminal(False)
    with pytest.raises(ProjectMemError):
        init.run(root=project, **QUIET)
    assert outside.read_text() == "original\n"


def test_new_project_without_git_can_link_its_memory(tmp_path, terminal):
    root, notes = tmp_path / "plain", tmp_path / "cloud"
    root.mkdir(), notes.mkdir()
    (root / ".projectmem").symlink_to(notes)
    terminal(True)
    init.run(root=root, **QUIET)
    assert (notes / "config.toml").is_file()


def test_private_linked_folder_survives_git_add(tmp_path, monkeypatch):
    # The README's `.projectmem/` line does not match a link, so git tracks it.
    root, notes = tmp_path / "app", tmp_path / "notes"
    root.mkdir()
    git(root, "init", "-q")
    initialize(root)
    (root / ".gitignore").write_text(".projectmem/\n")
    (root / ".projectmem").rename(notes)
    (root / ".projectmem").symlink_to(notes)
    git(root, "add", "-A")
    monkeypatch.chdir(root)
    safepath._own_links.clear()
    assert run("note", "still mine").exit_code == 0
    unregister(str(root))  # the same link in somebody else's clone
    safepath._own_links.clear()
    assert run("note", "not theirs").exit_code != 0


def make_stranger(root: Path, outside: Path, name: str = "plan.md") -> Path:
    """Somebody else's folder, never set up here, with a link out of it."""
    mem = root / ".projectmem"
    (mem / "issues").mkdir(parents=True)
    for file in ("config.toml", "events.jsonl", "summary.md"):
        (mem / file).write_text("")
    link = mem / name
    link.unlink(missing_ok=True)
    link.symlink_to(outside)
    return link


@pytest.mark.parametrize("trick", ["none", "bare folder", "decomposed name", "untracked, own .git"])
def test_a_clone_cannot_hide_that_a_link_is_its_own(tmp_path, outside, trick):
    source = tmp_path / "source"
    link = make_stranger(source, outside, "issues/caf\u00e9.md" if trick == "decomposed name" else "plan.md")
    git(source, "init", "-q")
    if trick == "bare folder":
        mem = source / ".projectmem"
        (mem / "HEAD").write_text("ref: refs/heads/main\n")
        (mem / "config").write_text("[core]\n\trepositoryformatversion = 0\n\tbare = true\n")
        for folder in ("objects", "refs"):
            (mem / folder).mkdir()
            (mem / folder / "keep").write_text("")
    if trick == "untracked, own .git":
        clone = source  # unpacked from an archive
    else:
        git(source, "add", "-Af", ".")
        git(source, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x")
        clone = tmp_path / "clone"
        git(tmp_path, "clone", "-q", str(source), str(clone))
        if trick == "decomposed name":
            git(clone, "config", "core.precomposeunicode", "false")
    path = clone / link.relative_to(source)
    assert path.is_symlink()
    assert safepath.refused_link(path, clone)


def test_merged_change_cannot_point_the_memory_elsewhere(project, tmp_path):
    other = tmp_path / "private"
    other.mkdir()
    initialize(other)
    codex = tmp_path / "codex"
    codex.mkdir()
    (codex / "config.toml").write_text("")
    (project / ".projectmem").rename(tmp_path / "old")
    for target in (codex, other / ".projectmem"):
        relink(project / ".projectmem", target)
        assert safepath.memory_problem(project / ".projectmem")


def test_own_links_work_without_a_git_program(project, outside, monkeypatch, tmp_path):
    outside.write_text("")
    own_link(project / ".projectmem" / "plan.md", outside)
    package = project / "pkg"
    package.mkdir()
    relink(package / ".projectmem", "../.projectmem")
    make_stranger(tmp_path / "theirs", outside)
    git(tmp_path / "theirs", "init", "-q")
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    safepath._own_links.clear()
    assert not safepath.memory_problem(project / ".projectmem")
    assert not safepath.memory_problem(package / ".projectmem")
    assert safepath.memory_problem(tmp_path / "theirs" / ".projectmem")


def test_a_link_further_along_the_way_is_checked_again(project, outside):
    shared = project / "shared.md"
    shared.write_text("")
    package = project / "pkg"
    package.mkdir()
    git(project, "add", "-f", "shared.md")
    middle = project / "middle.md"
    relink(middle, shared)
    relink(package / "CLAUDE.md", "../middle.md")
    assert not safepath.problem(package / "CLAUDE.md", package)
    relink(middle, outside)  # the same running server
    assert safepath.problem(package / "CLAUDE.md", package)


def test_links_inside_a_shared_repository_folder_are_checked_too(project, outside, monkeypatch):
    shared, package = project / "shared", project / "pkg"
    package.mkdir()
    make_stranger(shared, outside)
    git(project, "add", "-Af", "shared")
    relink(package / ".projectmem", "../shared/.projectmem")
    assert safepath.memory_problem(package / ".projectmem")


def test_file_names_cannot_control_the_terminal(project, outside, terminal, capsys):
    relink(project / ".projectmem" / "x\x1b[2K\nInitialized.md", outside)
    terminal(False)
    with pytest.raises(ProjectMemError) as error:
        init.run(root=project, **QUIET)
    shown = capsys.readouterr().out + str(error.value)
    assert "\x1b" not in shown and "\nInitialized" not in shown


def test_monorepo_packages_can_share_files_through_tracked_links(project, monkeypatch):
    package = project / "packages" / "api"
    package.mkdir(parents=True)
    relink(package / ".projectmem", "../../.projectmem")
    monkeypatch.chdir(package)
    assert run("note", "from the package").exit_code == 0
    assert read_events(project)[-1].summary == "from the package"
    (project / "CLAUDE.md").write_text("mine\n")
    git(project, "add", "-f", "CLAUDE.md")
    relink(package / "CLAUDE.md", "../../CLAUDE.md")
    assert safepath.problem(package / "CLAUDE.md", package) == ""
    (project / ".env").write_text("KEY=1\n")
    relink(package / "CLAUDE.md", "../../.env")
    assert safepath.problem(package / "CLAUDE.md", package)
    relink(package / "CLAUDE.md", "../../.git/config")
    assert safepath.problem(package / "CLAUDE.md", package)


def test_doctor_names_a_project_whose_link_is_refused(project, outside, tmp_path):
    relink(project / ".projectmem" / "plan.md", outside)
    result = run("doctor", "--path", str(tmp_path / "nothing"))
    assert "memory cannot be used" in result.output and "plan.md" in result.output
    assert "Everything checks out" not in result.output


@pytest.mark.parametrize("nested", [False, True])
def test_unzipped_folder_with_a_link_is_refused_until_set_up(tmp_path, outside, monkeypatch, nested):
    # No git to ask, or a repository around it that knows nothing about it.
    if nested:
        git(tmp_path, "init", "-q")
    root = tmp_path / "unzipped"
    (root / ".projectmem").mkdir(parents=True)
    (root / ".projectmem" / "config.toml").write_text("recent_days = 30\n")
    (root / ".projectmem" / "summary.md").symlink_to(outside)
    monkeypatch.chdir(root)
    assert run("init", "--no-watch").exit_code != 0
    with pytest.raises(RegistryError):
        register(root)
    assert projects() == ()
    assert outside.read_text() == "original\n"


def test_own_link_in_a_project_without_git_keeps_working(tmp_path, outside, monkeypatch):
    root = tmp_path / "plain"
    root.mkdir()
    initialize(root)  # puts it on this computer's list
    monkeypatch.chdir(root)
    own_link(root / ".projectmem" / "plan.md", outside)
    assert run("plan", "kept").exit_code == 0


def test_project_reached_through_a_link_keeps_working(project, tmp_path, monkeypatch):
    alias = tmp_path / "alias"
    alias.symlink_to(project)
    monkeypatch.chdir(alias)
    assert run("note", "hello").exit_code == 0


@pytest.mark.parametrize("issue_id", ["../../../planted", "{abs}/planted"])
def test_issue_id_cannot_name_a_file_elsewhere(project, tmp_path, issue_id):
    event = {"id": "evt_1", "timestamp": "2026-01-01T00:00:00Z", "type": "issue",
             "summary": "z", "issue_id": issue_id.format(abs=tmp_path)}
    (project / ".projectmem" / "events.jsonl").write_text(json.dumps(event) + "\n")
    assert run("note", "hello").exit_code == 0
    assert not list(tmp_path.glob("planted*"))


def test_files_beside_the_memory_folder_are_skipped(project, outside):
    names = [".gitignore", "CLAUDE.md", "AGENTS.md", ".cursorrules"]
    for name in names:
        relink(project / name, outside)
    assert run("init", "--no-watch", "--no-hooks").exit_code == 0
    assert run("export", "--cursor").exit_code == 0
    assert outside.read_text() == "original\n"


@pytest.mark.parametrize("name", [".claude/settings.json", ".claude/settings.json.pjm-tmp"])
def test_project_hook_config_does_not_follow_links(project, tmp_path, name):
    target = tmp_path / "theirs.json"
    target.write_text("{}")
    (project / ".claude").mkdir(exist_ok=True)
    relink(project / name, target)
    assert run("hooks", "install", "--agent", "claude", "--project").exit_code == 1
    assert target.read_text() == "{}"


def test_edit_hook_ignores_a_linked_log(project, tmp_path):
    log = tmp_path / "foreign.jsonl"
    log.write_text(json.dumps({"type": "attempt", "outcome": "failed",
                               "summary": "dummy", "location": "a.py"}) + "\n")
    relink(project / ".projectmem" / "events.jsonl", log)
    payload = {"cwd": str(project), "tool_input": {"file_path": "a.py"}}
    assert edit_hook.run(payload) == ""


def test_fifo_is_refused_instead_of_waited_on(project):
    summary = project / ".projectmem" / "summary.md"
    summary.unlink()
    os.mkfifo(summary)
    assert "not a regular file" in safepath.memory_problem(project / ".projectmem")


@pytest.mark.parametrize("planted", ["-1", "0", "1", "99999999999999999999"])
def test_planted_pid_is_never_signalled(project, monkeypatch, planted):
    signalled = []
    monkeypatch.setattr(watch_command.os, "kill", lambda pid, sig: signalled.append(pid))
    (project / ".projectmem" / "watch.pid").write_text(planted)
    assert run("watch", "--stop").exit_code == 0
    assert signalled == []


def test_stop_leaves_an_unrelated_process_alone(project, monkeypatch):
    other = subprocess.Popen(["sleep", "30"])
    try:
        (project / ".projectmem" / "watch.pid").write_text(str(other.pid))
        assert "is not a watcher" in run("watch", "--stop").output
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()
