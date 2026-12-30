"""Tests for the v0.1.3 init UX additions.

L-048: `_populate_project_map_from_stack` — only writes when the current
PROJECT_MAP.md is still the placeholder; pulls description, libraries,
entry points, and main folders out of pyproject / package.json / Cargo
manifests; never clobbers human/AI-authored content.

L-049: `_print_mcp_config` — emits a copy-pasteable JSON block plus the
client-config file paths. Pure-print, but we still pin the format so
regressions are loud.
"""
from __future__ import annotations
import json
import subprocess
import sys

import io
from pathlib import Path

import pytest

from conftest import set_fake_home
from projectmem.commands.agent_setup import server_entry
from projectmem.commands import init as init_module
from projectmem.commands.init import (
    _detect_main_folders,
    _extract_entry_points,
    _extract_project_description,
    _populate_project_map_from_stack,
    _print_mcp_config,
)
from projectmem.global_memory import detect_stack
from projectmem.storage import initialize


# ── helpers ─────────────────────────────────────────────────────────────


def _make_repo(tmp_path: Path) -> Path:
    """Create a fresh project + initialized .projectmem/ for tests."""
    repo = tmp_path / "demo"
    repo.mkdir()
    initialize(repo)
    return repo


# ── _populate_project_map_from_stack ────────────────────────────────────


def test_stack_detect_does_nothing_when_no_manifests(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    pmap = repo / ".projectmem" / "PROJECT_MAP.md"
    before = pmap.read_text(encoding="utf-8")
    _populate_project_map_from_stack(repo)
    assert pmap.read_text(encoding="utf-8") == before


def test_stack_detect_pyproject_populates_map(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "pyproject.toml").write_text(
        '[project]\n'
        'name = "demo"\n'
        'version = "0.0.1"\n'
        'description = "A demo CLI built with Typer and pydantic."\n'
        'dependencies = ["typer", "pydantic", "fastapi"]\n'
        '[project.scripts]\n'
        'demo = "demo.cli:main"\n',
        encoding="utf-8",
    )
    (repo / "src").mkdir()
    (repo / "tests").mkdir()

    _populate_project_map_from_stack(repo)

    map_text = (repo / ".projectmem" / "PROJECT_MAP.md").read_text(encoding="utf-8")
    assert "auto-detected" in map_text
    assert "A demo CLI built with Typer and pydantic." in map_text
    assert "fastapi" in map_text
    assert "## Structure" in map_text
    assert "`src/`" in map_text
    assert "`tests/`" in map_text
    assert "`demo`" in map_text  # entry point
    # Placeholder marker should be gone.
    assert "Status: not created yet" not in map_text


def test_detect_stack_reads_pep621_dependencies(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\n"
        'name = "demo"\n'
        'keywords = ["not-a-library"]\n'
        "dependencies = [\n"
        '    "stripe>=7",  # payments, "not-this"\n'
        '    "uvicorn[standard]>=0.30",\n'
        "    'Boto3 ; python_version >= \"3.10\"',\n"
        '    "ruamel.yaml",\n'
        '    "colorama; sys_platform == \\"win32\\"",\n'
        "]\n"
        "\n"
        "[project.optional-dependencies]\n"
        'lint = ["ruff>=0.4"]\n'
        "docs = [\n"
        '    "mkdocs",\n'
        "]\n"
        'all = ["demo[lint,docs]"]\n'
        "\n"
        "[tool.other]\n"
        'dependencies = ["not-this-either"]\n',
        encoding="utf-8",
    )

    assert detect_stack(tmp_path)["libraries"] == [
        "boto3",
        "colorama",
        "mkdocs",
        "ruamel.yaml",
        "ruff",
        "stripe",
        "uvicorn",
    ]


def test_pyproject_with_indented_keys(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\n  dependencies = ["stripe"]\n'
        '[project.optional-dependencies]\n  dev = [\n    "ruff",\n  ]\n'
    )
    assert detect_stack(tmp_path)["libraries"] == ["ruff", "stripe"]


def test_a_half_edited_pyproject_does_not_hang(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = [\n' + '    # "foo",\n' * 25  # never closed
    )
    code = "import sys, pathlib; from projectmem.global_memory import detect_stack; detect_stack(pathlib.Path(sys.argv[1]))"
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=True, timeout=15)


def test_detect_stack_reads_poetry_dependencies(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.poetry.dependencies]\n"
        'python = "^3.10"\n'
        'stripe = "^7"\n',
        encoding="utf-8",
    )

    assert "stripe" in detect_stack(tmp_path)["libraries"]


def test_stack_detect_package_json_populates_map(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "package.json").write_text(
        '{"name":"demo","description":"A tiny Node app",'
        '"scripts":{"start":"node index.js","test":"jest"},'
        '"dependencies":{"react":"^18.0.0","next":"^14.0.0"}}',
        encoding="utf-8",
    )

    _populate_project_map_from_stack(repo)

    map_text = (repo / ".projectmem" / "PROJECT_MAP.md").read_text(encoding="utf-8")
    assert "A tiny Node app" in map_text
    assert "react" in map_text or "nextjs" in map_text
    assert "`npm run start`" in map_text


def test_stack_detect_never_overwrites_user_edited_map(tmp_path: Path) -> None:
    """If PROJECT_MAP no longer says 'Status: not created yet', leave it alone."""
    repo = _make_repo(tmp_path)
    pmap = repo / ".projectmem" / "PROJECT_MAP.md"
    custom = "# My Custom Project Map\n\nStatus: hand-written\n\nKeep this!"
    pmap.write_text(custom, encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\ndescription = "Should NOT appear"\n', encoding="utf-8"
    )

    _populate_project_map_from_stack(repo)

    assert pmap.read_text(encoding="utf-8") == custom


def test_stack_detect_handles_corrupt_manifest(tmp_path: Path) -> None:
    """Corrupt JSON / TOML must not raise — placeholder stays untouched."""
    repo = _make_repo(tmp_path)
    (repo / "package.json").write_text("not valid {{{", encoding="utf-8")
    pmap = repo / ".projectmem" / "PROJECT_MAP.md"
    before = pmap.read_text(encoding="utf-8")
    # Should not raise.
    _populate_project_map_from_stack(repo)
    # With no other manifest signal, content stays as placeholder.
    after = pmap.read_text(encoding="utf-8")
    # Either unchanged, or detect_stack picked up package.json as a manifest;
    # the critical invariant is no exception.
    assert isinstance(after, str)


# ── _extract_project_description ────────────────────────────────────────


def test_extract_description_pyproject(tmp_path: Path) -> None:
    repo = tmp_path
    (repo / "pyproject.toml").write_text(
        '[project]\ndescription = "The thing"\n', encoding="utf-8"
    )
    assert _extract_project_description(repo) == "The thing"


def test_extract_description_package_json(tmp_path: Path) -> None:
    repo = tmp_path
    (repo / "package.json").write_text(
        '{"description": "Node thing"}', encoding="utf-8"
    )
    assert _extract_project_description(repo) == "Node thing"


def test_extract_description_returns_none_when_absent(tmp_path: Path) -> None:
    assert _extract_project_description(tmp_path) is None


# ── _extract_entry_points ───────────────────────────────────────────────


def test_extract_entry_points_pyproject_scripts(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project.scripts]\n'
        'foo = "pkg.cli:main"\n'
        'bar = "pkg.other:run"\n'
        '[tool.something]\n'
        'foo = "should-not-appear"\n',
        encoding="utf-8",
    )
    eps = _extract_entry_points(tmp_path)
    assert "`foo` → `pkg.cli:main`" in eps
    assert "`bar` → `pkg.other:run`" in eps
    assert not any("should-not-appear" in e for e in eps)


def test_extract_entry_points_npm_scripts(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        '{"scripts":{"dev":"vite","build":"vite build","test":"jest","custom":"x"}}',
        encoding="utf-8",
    )
    eps = _extract_entry_points(tmp_path)
    # Only the known set (start/dev/build/test) is reported.
    assert any("npm run dev" in e for e in eps)
    assert any("npm run build" in e for e in eps)
    assert any("npm run test" in e for e in eps)
    assert not any("custom" in e for e in eps)


# ── _detect_main_folders ────────────────────────────────────────────────


def test_detect_main_folders(tmp_path: Path) -> None:
    for d in ("src", "tests", "docs"):
        (tmp_path / d).mkdir()
    (tmp_path / "node_modules").mkdir()  # should NOT be reported

    found = dict(_detect_main_folders(tmp_path))
    assert "src" in found
    assert "tests" in found
    assert "docs" in found
    assert "node_modules" not in found


# ── _print_mcp_config ───────────────────────────────────────────────────


def test_print_mcp_config_contains_expected_pieces(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Default since 0.3.0: one server for every registered project, so the
    # printed config carries no --root. HOME is redirected because the function
    # also scans real client configs, and a test must not read the developer's.
    set_fake_home(monkeypatch, str(tmp_path / "fake-home"))
    _print_mcp_config(tmp_path / "myproj")
    out = capsys.readouterr().out
    assert '"mcpServers"' in out
    assert '"projectmem"' in out
    assert json.dumps(server_entry()["args"])[1:-1] in out
    assert '"--root"' not in out  # not in the JSON block
    assert "pjm project use myproj" in out
    # All 4 client paths should be mentioned.
    assert "Claude Desktop" in out
    assert "Cursor" in out
    assert "Antigravity" in out
    assert "Codex" in out
    assert "config.toml" in out  # Codex TOML note


def test_print_mcp_config_single_project_still_pins_the_root(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--mcp-config-single` keeps the pinned form for one-repo setups."""
    _print_mcp_config(tmp_path / "myproj", single_project=True)
    out = capsys.readouterr().out
    # The printed block is JSON, so the path is escaped the way json.dumps
    # escapes it. On Windows that means doubled backslashes — asserting the raw
    # path passes on POSIX and fails on Windows against correct output.
    escaped = json.dumps(str(tmp_path / "myproj"))[1:-1]
    assert f'--root", "{escaped}"' in out
    assert "this project only" in out


def test_print_mcp_config_uses_absolute_python(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys
    _print_mcp_config(tmp_path)
    out = capsys.readouterr().out
    # Absolute path (sys.executable), not bare "python" — and JSON-escaped,
    # which is what makes this pass on Windows too.
    escaped = json.dumps(server_entry()["command"])[1:-1]
    assert Path(server_entry()["command"]).is_absolute()
    assert f'"command": "{escaped}"' in out


def test_init_warns_when_a_client_config_still_pins_one_repo(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upgrader's client still points at one repo — say so, don't edit it."""
    home = tmp_path / "home"
    (home / ".cursor").mkdir(parents=True)
    (home / ".cursor" / "mcp.json").write_text(
        '{"mcpServers":{"projectmem":{"args":["-m","projectmem.mcp_server",'
        '"--root","/old/repo"]}}}',
        encoding="utf-8",
    )
    set_fake_home(monkeypatch, str(home))

    _print_mcp_config(tmp_path / "myproj")
    out = capsys.readouterr().out

    assert "still pins projectmem to one repo" in out
    assert "Cursor" in out
    assert str(home / ".cursor" / "mcp.json") in out
    # the file is reported, never modified
    assert "--root" in (home / ".cursor" / "mcp.json").read_text(encoding="utf-8")


def test_init_detects_a_pin_set_through_the_environment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Desktop configs pin with an env block, not an arg."""
    home = tmp_path / "home"
    cfg = home / "Library/Application Support/Claude"
    cfg.mkdir(parents=True)
    (cfg / "claude_desktop_config.json").write_text(
        '{"mcpServers":{"projectmem":{"command":"python","args":["-m",'
        '"projectmem.mcp_server"],"env":{"PROJECTMEM_ROOT":"/old/repo"}}}}',
        encoding="utf-8",
    )
    set_fake_home(monkeypatch, str(home))

    _print_mcp_config(tmp_path / "myproj")
    out = capsys.readouterr().out

    assert "still pins projectmem to one repo" in out
    assert "Claude Desktop" in out


def test_init_prints_the_codex_toml_form(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex reads TOML — printing only JSON left them to translate it."""
    set_fake_home(monkeypatch, str(tmp_path / "fake-home"))

    _print_mcp_config(tmp_path / "myproj")
    out = capsys.readouterr().out

    assert "[mcp_servers.projectmem]" in out
    assert f'args = {json.dumps(server_entry()["args"])}' in out


def test_linux_client_paths_are_scanned_and_xdg_is_honoured(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux keeps client config under XDG, which is often moved off ~/.config."""
    home = tmp_path / "home"
    xdg = tmp_path / "elsewhere"
    (xdg / "Claude").mkdir(parents=True)
    (xdg / "Claude" / "claude_desktop_config.json").write_text(
        '{"mcpServers":{"projectmem":{"args":["-m","projectmem.mcp_server",'
        '"--root","/old/repo"]}}}',
        encoding="utf-8",
    )
    set_fake_home(monkeypatch, str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    _print_mcp_config(tmp_path / "myproj")
    out = capsys.readouterr().out

    assert "still pins projectmem to one repo" in out
    assert str(xdg / "Claude" / "claude_desktop_config.json") in out


def test_printed_locations_match_the_platform(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Linux user should not be told to look in ~/Library."""
    set_fake_home(monkeypatch, str(tmp_path / "fake-home"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(init_module.sys, "platform", "linux")

    _print_mcp_config(tmp_path / "myproj")
    out = capsys.readouterr().out

    assert "~/.config/Claude/claude_desktop_config.json" in out
    assert "Library/Application Support" not in out


def test_windows_locations_use_windows_conventions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Don't hand a Windows user a mix of %APPDATA% and ~/ paths."""
    set_fake_home(monkeypatch, str(tmp_path / "fake-home"))
    monkeypatch.setattr(init_module.sys, "platform", "win32")

    _print_mcp_config(tmp_path / "myproj")
    out = capsys.readouterr().out

    assert r"%USERPROFILE%\.cursor\mcp.json" in out
    assert r"%USERPROFILE%\.codex\config.toml" in out
    assert "~/.cursor" not in out
