from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import typer

from projectmem.safepath import (
    confirm_link,
    memory_entries,
    one_line,
    problem,
    refused_beside,
    refused_link,
)
from projectmem.glyphs import ARROW, RULE_DOUBLE, WARN
from projectmem.storage import (
    initialize,
    keep_out_of_global,
    leaves_project,
    refresh_ai_instructions,
    shares_globally,
    splice_global_memory_block,
)


def run(
    no_hooks: bool = False,
    no_global: bool = False,
    no_watch: bool = False,
    no_backfill: bool = False,
    no_claude_md: bool = False,
    no_stack_detect: bool = False,
    no_mcp_config: bool = False,
    mcp_config_single: bool = False,
    no_structure: bool = False,
    global_tags: str | None = None,
    root: Path | None = None,
    agents: list[str] | None = None,
) -> None:
    from projectmem.commands import agent_setup

    # Check the agent names first, so a typo stops before anything is written.
    agent_keys = agent_setup.resolve(agents) if agents else []
    _confirm_links(root or Path.cwd())
    path = initialize(root)
    typer.echo(f"Initialized {path}")
    if no_global:
        keep_out_of_global(root)  # before backfill logs anything

    # initialize() leaves an existing AI_INSTRUCTIONS.md alone, so a project
    # made by an older release would keep that release's guidance for good.
    # Refresh it here — and only here — so no other command rewrites it.
    if refresh_ai_instructions(root):
        typer.echo(
            "  Refreshed .projectmem/AI_INSTRUCTIONS.md to the current guidance "
            "(previous copy saved as AI_INSTRUCTIONS.md.bak)."
        )

    root_path = root or Path.cwd()

    # Drop a CLAUDE.md bridge so AI clients (Claude Code / Antigravity /
    # Cursor) call our MCP tools instead of re-scanning source. AI clients
    # honor root-level rule files even before the MCP server's own
    # `instructions=` field takes effect (L-004f).
    if not no_claude_md:
        # The registered name, so the bridge can tell an agent what to pass as
        # `project=`. Registration is best-effort elsewhere in init, so fall
        # back to the folder name — which is what slugify() derives the id from
        # anyway — rather than omitting it.
        try:
            from projectmem.project_registry import load_registry, slugify

            record = load_registry().find(str(root_path))
            project_name = record.name if record else slugify(root_path.name)
        except Exception:
            project_name = root_path.name
        _ensure_claude_md(root_path, project_name)

    # Auto-detect the stack and pre-populate PROJECT_MAP.md so Setup Mode
    # has something to refine instead of starting from a blank placeholder.
    # Safe: only writes when the current PROJECT_MAP is still the
    # placeholder, never clobbers AI/human edits.
    if not no_stack_detect:
        _populate_project_map_from_stack(root_path)

    # Build the code-structure cache (recursive files + Python import
    # relationships) so the Project Map view renders the real structure right
    # away. Derived from code into .projectmem/structure.json — a disposable,
    # gitignored cache that never touches memory (events/summary/PROJECT_MAP).
    if not no_structure:
        try:
            from projectmem.structure import write_structure

            _, _sdata = write_structure(root_path)
            _st = _sdata["stats"]
            typer.echo(
                f"  Code structure mapped — {_st['files']} files, "
                f"{_st['relationships']} relationships (see the Project Map)."
            )
        except Exception:
            pass  # structure is a nicety; never let it break init

    # Auto-install git hooks unless opted out
    if not no_hooks:
        hooks_dir = root_path / ".git" / "hooks"
        if hooks_dir.exists():
            from projectmem.commands.hooks import install_hooks

            install_hooks(hooks_dir)
            typer.echo("  Auto-capture active — events will be logged automatically.")
        else:
            typer.echo(
                "  Note: No .git directory found. Run `pjm hooks install` after `git init`."
            )

    # Backfill from recent git history so the dashboard is meaningful immediately
    if not no_backfill:
        _try_auto_backfill(root_path)

    # Inherit global memory unless opted out
    if not no_global and shares_globally(root):
        _inherit_global_memory(root_path, global_tags)

    # Auto-start the file watcher (guarded — skips in CI / non-interactive / no-watchdog)
    if not no_watch:
        _try_auto_start_watch(root_path)

    # Print a copy-pasteable MCP client config block — removes the
    # "how do I wire this up?" friction that hits every new user.
    if agent_keys:
        # --agent writes the config itself, so the paste-this block is not needed.
        typer.echo("")
        typer.echo("  Connecting your AI client (once; it serves every project):")
        setup_ok = agent_setup.run(agent_keys)
        typer.echo(f"\n  This project is registered as '{_registered_name(root_path)}'.")
        typer.echo(
            "  The projectmem tools appear in the next session; the one that ran "
            "this command does not see them yet."
        )
        if not setup_ok:
            typer.echo("\n  Some steps above need your attention.", err=True)
            raise typer.Exit(1)
    elif not no_mcp_config:
        _print_mcp_config(root_path, single_project=mcp_config_single)

    typer.echo(
        "\n  Next: Start an AI session to refine PROJECT_MAP.md and capture decisions."
    )


def _registered_name(root: Path) -> str:
    """The name `pjm project use` and `project=` accept, not always the folder's."""
    try:
        from projectmem.project_registry import load_registry

        record = load_registry().find(str(root.resolve()))
    except Exception:
        record = None
    return (record.alias or record.id) if record else root.name


def _confirm_links(root: Path) -> None:
    """Ask once about links that lead outside the project.

    Only a person can tell a link they made from one that came in a download, so
    without a terminal nothing is asked and initialize() refuses it.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return
    asked: set[Path] = set()
    while True:  # behind a confirmed folder there may be more
        paths = memory_entries(root / ".projectmem")
        refused = [r for path in paths if (r := refused_link(path, root))] + refused_beside(root)
        refused = [r for r in refused if r[0] not in asked]
        if not refused:
            return
        for link, target in dict.fromkeys(refused):
            asked.add(link)
            typer.echo(f"{one_line(link)}\n  is a link to {one_line(target)}, outside this project.")
            if typer.confirm("  Did you make this link yourself, and should projectmem use it?"):
                confirm_link(link)


_CLAUDE_MD_BRIDGE_START = "<!-- >>> projectmem bridge >>> -->"
_CLAUDE_MD_BRIDGE_END = "<!-- <<< projectmem bridge <<< -->"


def _claude_md_bridge(project_name: str | None = None) -> str:
    """The bridge block written into CLAUDE.md.

    Mirrors the MCP server's `instructions=` field (`mcp_server.py`):
    same session start, same write-side rule. Keep the two in sync
    — divergence between them was the L-031 finding: CLAUDE.md said
    "call get_summary first" while the MCP field said "call
    get_instructions first," confusing AI clients that read both.

    Markers (`>>> projectmem bridge >>>` / `<<< projectmem bridge <<<`) let
    us safely re-emit / replace the block on later `pjm init` runs without
    clobbering the rest of the file.
    """
    # Naming the project is what stops the first tool call going out without
    # it. One server serves every repo, so a call that names no project gets
    # refused — correctly, since guessing would write into the wrong audit
    # trail — and the agent only learns the name from the error and retries.
    # That round trip happened on every session because nothing ever told it
    # (reported as #14 against 0.3.2).
    named = (
        f"This project is registered with projectmem as **{project_name}**.\n"
        f"Pass `project=\"{project_name}\"` on any projectmem tool call.\n\n"
        if project_name else ""
    )
    return (
        f"{_CLAUDE_MD_BRIDGE_START}\n"
        "## projectmem (MANDATORY)\n\n"
        "This project uses projectmem for persistent memory + workflow rules.\n\n"
        f"{named}"
        "SESSION START — call `start_session()` once, BEFORE answering ANY\n"
        "question about this project. It returns the project's mandatory\n"
        "workflow rules, the memory summary and the current plan in one\n"
        "response. Do NOT answer from conversation history or by re-reading\n"
        "package.json / README / source files. Call `get_project_map()` only\n"
        "when the file layout matters.\n\n"
        "BEFORE modifying ANY file:\n"
        "  - Call `precheck_file(file_path)` — check failure history first.\n\n"
        "DURING work — use MCP write tools, NEVER edit `.projectmem/`\n"
        "files directly via filesystem write:\n"
        "  - On a bug discovery → `log_issue(summary, location)`.\n"
        "  - After each fix attempt → `record_attempt(summary, outcome, issue_id)`.\n"
        "  - After confirmation → `record_fix(summary, issue_id)`.\n"
        "    Pass the id `log_issue` returned: while several issues are open,\n"
        "    both calls are refused without it.\n"
        "  - On a design choice → `add_decision(summary)`.\n"
        "  - On a gotcha / setup detail → `add_note(summary)`.\n"
        "  - When a new decision REPLACES an older one → pass\n"
        "    `supersedes=\"<old event id>\"` to `add_decision`. The log stays\n"
        "    append-only; the old decision is tagged retired and drops out of\n"
        "    summary.md, so the summary never shows two answers to the same\n"
        "    question. add_decision replies with each decision's id;\n"
        "    search_events(query) finds older ones.\n\n"
        "Editing `.projectmem/summary.md` or `.projectmem/PROJECT_MAP.md`\n"
        "directly bypasses event logging and breaks audit replay. The\n"
        "summary file regenerates from `events.jsonl` automatically — write\n"
        "via the MCP tools and the summary will follow.\n\n"
        "Do not re-scan source files when MCP tools can give you the same\n"
        "answer for a fraction of the tokens a re-scan costs. This is not optional.\n"
        f"{_CLAUDE_MD_BRIDGE_END}\n"
    )


def _ensure_bridge_file(
    path: Path, title: str, project_name: str | None = None
) -> None:
    """Create or safely-update one rule file with the projectmem bridge block.

    The markers make this idempotent: a later `pjm init` replaces the block in
    place and leaves everything the user wrote around it alone.
    """
    bridge = _claude_md_bridge(project_name)
    label = path.name
    if leaves_project(path, path.parent):
        return
    if path.exists():
        content = path.read_text(encoding="utf-8")
        if _CLAUDE_MD_BRIDGE_START in content and _CLAUDE_MD_BRIDGE_END in content:
            start = content.index(_CLAUDE_MD_BRIDGE_START)
            end = content.index(_CLAUDE_MD_BRIDGE_END) + len(_CLAUDE_MD_BRIDGE_END)
            new_content = content[:start] + bridge.rstrip() + content[end:]
            if new_content == content:
                return
            path.write_text(new_content, encoding="utf-8")
            typer.echo(f"  {label}: projectmem bridge refreshed.")
            return
        path.write_text(content.rstrip("\n") + "\n\n" + bridge, encoding="utf-8")
        typer.echo(f"  {label}: projectmem bridge appended.")
        return
    path.write_text(f"# {title}\n\n" + bridge, encoding="utf-8")
    typer.echo(f"  {label}: created with projectmem bridge.")


def _ensure_claude_md(root: Path, project_name: str | None = None) -> None:
    """Write the bridge to both rule files agents actually read.

    CLAUDE.md alone was an assumption that stopped being true. Antigravity
    never reads it — a user reported copying the block into AGENTS.md by hand
    to make it work (#14) — and Codex reads AGENTS.md too.

    Both files, always, rather than detecting the client: `pjm init` runs once
    and the choice of tool comes later, so detection would leave the file
    missing exactly when someone adopts a new one. Both are generated from the
    same function, so they cannot say different things.
    """
    _ensure_bridge_file(root / "CLAUDE.md", "CLAUDE.md", project_name)
    _ensure_bridge_file(root / "AGENTS.md", "AGENTS.md", project_name)


def _try_auto_backfill(root: Path) -> None:
    """Backfill recent git history into events.jsonl.

    Safe in all cases:
      - Fresh project (no commits) → silent no-op
      - Existing project → ingests last 20 commits, dedup'd against existing events
      - Not a git repo → silent skip
    """
    # Only run if we're in a git repo
    if not (root / ".git").exists():
        return

    try:
        from projectmem.commands.backfill import run as backfill_run
        # Capture stdout + stderr; we'll print our own one-liner.
        import io, contextlib
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            backfill_run(limit=20, root=root)
        # Extract success line if present; ignore "no git history" style errors.
        out = out_buf.getvalue().strip().splitlines()
        ingested = next((ln for ln in out if "Backfilled" in ln or "Added" in ln), None)
        if ingested:
            typer.echo(f"  History: {ingested.strip()}")
        # else: fresh repo or already up-to-date — stay quiet
    except Exception:
        # Never let backfill break init
        pass


def _try_auto_start_watch(root: Path) -> None:
    """Start pjm watch --daemon automatically if the environment supports it."""
    # Skip in CI / pipelines
    ci_markers = ("CI", "CONTINUOUS_INTEGRATION", "GITHUB_ACTIONS", "GITLAB_CI",
                  "JENKINS_HOME", "TRAVIS", "CIRCLECI", "BUILDKITE")
    if any(os.environ.get(m) for m in ci_markers):
        return  # silently skip — don't spawn daemons in pipelines

    # Skip if stdout isn't a TTY (scripted / piped)
    if not sys.stdout.isatty():
        return

    # watchdog is a required dependency — start the daemon (handles its own fork-and-detach)
    try:
        from projectmem.commands.watch import _running_pid, _run_as_daemon

        if _running_pid(root) is not None:
            return  # Already running
        _run_as_daemon(root)
    except Exception:
        # Silent fallback — never block init on watcher failure
        pass


def _inherit_global_memory(root: Path, filter_tags: str | None = None) -> None:
    """Detect stack and inject relevant global memory into AI_INSTRUCTIONS.md."""
    from projectmem.global_memory import (
        detect_stack,
        get_relevant_entries,
        build_inherited_instructions,
        global_dir,
    )

    # Check if global memory exists at all
    gdir = global_dir()
    patterns_file = gdir / "patterns.jsonl"
    gotchas_file = gdir / "library_gotchas.jsonl"

    if not patterns_file.exists() and not gotchas_file.exists():
        return  # No global memory yet — skip silently

    # Detect stack
    stack = detect_stack(root)
    if not stack["tags"] and not stack["libraries"]:
        return  # Can't detect stack — skip

    # Parse filter tags
    tag_list = None
    if filter_tags:
        tag_list = [t.strip() for t in filter_tags.split(",")]

    # Get relevant entries
    relevant = get_relevant_entries(stack, filter_tags=tag_list)
    r_patterns = relevant["patterns"]
    r_gotchas = relevant["gotchas"]

    if not r_patterns and not r_gotchas:
        return  # Nothing relevant

    # Build and inject the instructions section
    instructions_section = build_inherited_instructions(relevant)
    if not instructions_section:
        return

    ai_path = root / ".projectmem" / "AI_INSTRUCTIONS.md"
    if ai_path.exists():
        content = ai_path.read_text(encoding="utf-8")

        content = splice_global_memory_block(content, instructions_section)

        ai_path.write_text(content, encoding="utf-8")

    # Report
    tags_str = ", ".join(stack["tags"][:5])
    typer.echo(f"\n  Global memory: Detected stack [{tags_str}]")
    if r_gotchas:
        typer.echo(f"    {ARROW} {len(r_gotchas)} library gotchas injected into AI_INSTRUCTIONS.md")
    if r_patterns:
        typer.echo(f"    {ARROW} {len(r_patterns)} patterns injected into AI_INSTRUCTIONS.md")


# ── L-048: pre-populate PROJECT_MAP.md from detected stack ──────────────
#
# Replaces the manual "let the AI scan source files" Setup-Mode step with
# a concrete map built from the project's manifest files. Only writes when
# the current PROJECT_MAP.md is still the unedited placeholder — never
# clobbers content authored by a human or earlier AI session.

_PROJECT_MAP_PLACEHOLDER_MARKER = "Status: not created yet"


def _populate_project_map_from_stack(root: Path) -> None:
    """If PROJECT_MAP.md is still the placeholder, replace it with detected info."""
    project_map = root / ".projectmem" / "PROJECT_MAP.md"
    if not project_map.exists():
        return
    current = project_map.read_text(encoding="utf-8")
    if _PROJECT_MAP_PLACEHOLDER_MARKER not in current:
        return  # User or AI has already edited — never overwrite.

    try:
        from projectmem.global_memory import detect_stack
        stack = detect_stack(root)
    except Exception:
        return

    description = _extract_project_description(root)
    entry_points = _extract_entry_points(root)
    main_folders = _detect_main_folders(root)

    # If we detected literally nothing useful, leave the placeholder so the
    # AI's Setup Mode prompt can still fill it in the old way.
    has_signal = bool(
        stack.get("tags") or stack.get("libraries")
        or description or entry_points or main_folders
    )
    if not has_signal:
        return

    project_name = root.name
    lines: list[str] = [
        f"# Project Map - {project_name}",
        "",
        "Status: auto-detected from project manifests "
        "(an AI session may refine this).",
        "",
    ]
    if description:
        lines.extend(["## Project purpose", description, ""])

    if stack.get("tags") or stack.get("libraries") or stack.get("manifest_files"):
        lines.append("## Stack")
        if stack.get("tags"):
            lines.append(f"- Tags: {', '.join(sorted(stack['tags'])[:10])}")
        if stack.get("frameworks"):
            lines.append(f"- Frameworks: {', '.join(sorted(stack['frameworks']))}")
        if stack.get("libraries"):
            lines.append(f"- Key libraries: {', '.join(sorted(stack['libraries'])[:10])}")
        if stack.get("manifest_files"):
            lines.append(f"- Detected from: {', '.join(stack['manifest_files'])}")
        lines.append("")

    if main_folders:
        lines.append("## Structure")
        for name, desc in main_folders:
            lines.append(f"- `{name}/` — {desc}" if desc else f"- `{name}/`")
        lines.append("")

    if entry_points:
        lines.append("## Entry points")
        for ep in entry_points:
            lines.append(f"- {ep}")
        lines.append("")

    lines.append(
        "_Generated by `pjm init`. Refine via your AI session: add architecture,"
        " relationships, suggested first reads, and anything stack detection_"
    )
    lines.append("_missed._")

    project_map.write_text("\n".join(lines) + "\n", encoding="utf-8")

    detected_summary = []
    if stack.get("frameworks"):
        detected_summary.append(", ".join(sorted(stack["frameworks"])[:3]))
    elif stack.get("tags"):
        detected_summary.append(", ".join(sorted(stack["tags"])[:3]))
    suffix = f" ({detected_summary[0]})" if detected_summary else ""
    typer.echo(f"  PROJECT_MAP.md: pre-populated from project manifests{suffix}.")


def _extract_project_description(root: Path) -> str | None:
    """Pull a one-line description out of pyproject / package.json / Cargo."""
    # pyproject.toml [project] description = "..."
    py = root / "pyproject.toml"
    if py.exists() and not problem(py, root):
        try:
            content = py.read_text(encoding="utf-8")
            m = re.search(
                r'^\s*description\s*=\s*["\'](.+?)["\']',
                content,
                re.MULTILINE,
            )
            if m:
                return m.group(1).strip()
        except Exception:
            pass
    # package.json "description"
    pj = root / "package.json"
    if pj.exists() and not problem(pj, root):
        try:
            data = json.loads(pj.read_text(encoding="utf-8-sig"))
            desc = data.get("description")
            if isinstance(desc, str) and desc.strip():
                return desc.strip()
        except Exception:
            pass
    # Cargo.toml [package] description = "..."
    cargo = root / "Cargo.toml"
    if cargo.exists() and not problem(cargo, root):
        try:
            content = cargo.read_text(encoding="utf-8")
            m = re.search(
                r'^\s*description\s*=\s*["\'](.+?)["\']',
                content,
                re.MULTILINE,
            )
            if m:
                return m.group(1).strip()
        except Exception:
            pass
    # go.mod has no description field — return None.
    return None


def _extract_entry_points(root: Path) -> list[str]:
    """Pull entry-point command lines from pyproject / package.json scripts."""
    entries: list[str] = []
    py = root / "pyproject.toml"
    if py.exists() and not problem(py, root):
        try:
            content = py.read_text(encoding="utf-8")
            in_scripts = False
            for line in content.split("\n"):
                stripped = line.strip()
                if re.match(r"^\[project\.scripts\]\s*$", stripped):
                    in_scripts = True
                    continue
                if in_scripts and stripped.startswith("["):
                    in_scripts = False
                    continue
                if in_scripts and "=" in stripped:
                    m = re.match(
                        r'^\s*([a-zA-Z0-9_-]+)\s*=\s*["\'](.+?)["\']',
                        line,
                    )
                    if m:
                        entries.append(f"`{m.group(1)}` → `{m.group(2)}`")
        except Exception:
            pass
    pj = root / "package.json"
    if pj.exists() and not problem(pj, root):
        try:
            data = json.loads(pj.read_text(encoding="utf-8-sig"))
            scripts = data.get("scripts", {})
            for k in ("start", "dev", "build", "test"):
                if k in scripts and isinstance(scripts[k], str):
                    entries.append(f"`npm run {k}` → `{scripts[k]}`")
        except Exception:
            pass
    return entries[:8]  # Cap to avoid runaway lists.


_COMMON_FOLDERS = {
    "src": "package or application code",
    "lib": "library code",
    "app": "application code",
    "tests": "test suite",
    "test": "test suite",
    "docs": "documentation",
    "examples": "examples / demos",
    "scripts": "scripts and utilities",
    "public": "static public assets",
    "assets": "images / fonts / static assets",
    "components": "UI components",
    "pages": "route pages",
}


# Top-level folders that never belong in a project map (deps, caches, VCS,
# build output, virtualenvs). Everything else is real project structure.
_IGNORE_FOLDERS = {
    ".git", ".hg", ".svn", ".projectmem", ".idea", ".vscode",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "__pycache__",
    "node_modules", "venv", "env", "virtualenv", ".tox", ".eggs",
    "build", "dist", "target", ".gradle", "htmlcov", "coverage",
    ".next", ".nuxt", ".cache", "site-packages",
}


def _detect_main_folders(root: Path) -> list[tuple[str, str]]:
    """List the project's REAL top-level folders (skipping deps/caches/build).

    Walks the actual directory instead of matching a fixed name list, so the
    map reflects THIS project's structure (e.g. `core/`, `features/`) rather
    than only ever finding `src/`/`tests/`. Known names keep a friendly
    description; the rest are listed as-is for an AI session to annotate.
    """
    found: list[tuple[str, str]] = []
    try:
        entries = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return found
    for path in entries:
        name = path.name
        if name.startswith(".") or name in _IGNORE_FOLDERS:
            continue
        found.append((name, _COMMON_FOLDERS.get(name, "")))
        if len(found) >= 15:  # keep the map readable on sprawling repos
            break
    return found


# ── L-049: print MCP client config block at end of init ─────────────────
#
# The first thing every new user asks after `pjm init` is "how do I wire
# this into my client?" Printing the exact JSON they need (with the
# absolute Python path baked in to dodge the Claude-Desktop/Cursor PATH
# gotcha documented in the README) removes a whole class of support questions.

# Known client config locations. We READ these to tell the user what to change
# — projectmem never edits an MCP client's settings. Printing the config is the
# whole contract; the user stays in control of their own tooling.
def _client_configs(project_root: Path | None = None) -> list[tuple[str, Path]]:
    """Where each client keeps its MCP settings.

    Built per call, not at import: a module-level Path.home() freezes the home
    directory for the life of the process, which is wrong for anything that
    changes HOME (tests, sandboxes) and hides the dependency.
    """
    home = Path.home()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    # %APPDATA% is the client's own answer for where this lives. home/AppData/
    # Roaming is only the default it usually resolves to, and is wrong wherever
    # the profile is redirected — roaming profiles, OneDrive Known Folder Move,
    # most managed corporate setups.
    appdata = Path(os.environ.get("APPDATA") or (home / "AppData/Roaming"))
    local = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData/Local"))

    entries = [
        # macOS
        (
            "Claude Desktop",
            home / "Library/Application Support/Claude/claude_desktop_config.json",
        ),
        # Windows
        ("Claude Desktop", appdata / "Claude/claude_desktop_config.json"),
        # Linux — Claude Desktop has no official build, but the community ones
        # follow XDG, and $XDG_CONFIG_HOME is frequently moved off ~/.config.
        ("Claude Desktop", xdg / "Claude/claude_desktop_config.json"),
        # Same on every platform
        ("Cursor", home / ".cursor/mcp.json"),
        ("Antigravity", home / ".gemini/antigravity/mcp_config.json"),
        ("Codex", home / ".codex/config.toml"),
        ("Claude Code", home / ".claude.json"),
    ]

    # A Microsoft Store (MSIX) install runs in an AppContainer, where the app's
    # writes to %APPDATA% are redirected into the package's LocalCache. Inside
    # the container the config still appears at %APPDATA%\Claude — that is a
    # genuine view, not a fake one — but from any ordinary process it does not
    # exist there at all. Without this, doctor finds nothing on a Store install
    # and reports a clean bill of health while a pinned server is running, which
    # is worse than missing the problem: it ends the investigation.
    #
    # Glob the publisher hash rather than hardcoding it; sorted() keeps the
    # output stable when more than one package matches.
    try:
        for pkg in sorted((local / "Packages").glob("Claude_*")):
            entries.append((
                "Claude Desktop (Store)",
                pkg / "LocalCache/Roaming/Claude/claude_desktop_config.json",
            ))
    except OSError:
        pass

    if project_root is not None:
        # A per-repo config pins just as effectively as a global one. Doctor
        # cannot enumerate every repo on the machine, but the one you are
        # standing in is the one you are asking about.
        entries.append(("This project (.mcp.json)", project_root / ".mcp.json"))
        entries.append(
            ("This project (.cursor/mcp.json)", project_root / ".cursor/mcp.json")
        )

    return entries


def _projectmem_client_configs(
    project_root: Path | None = None,
) -> list[tuple[str, Path, str]]:
    """Every client config that mentions projectmem, and whether it is pinned.

    Each entry is (client, path, state) where state is "pinned", "clean" or
    "unreadable".

    One scan, several callers. `pjm doctor` needs the clean ones as well as the
    pinned ones so it can notice a config that was clean and has been pinned
    again — and a second scan somewhere else would drift from this one the
    first time a client changes how it stores things.
    """
    found = []
    for name, path in _client_configs(project_root):
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue          # not installed — nothing to say
        except OSError:
            # Present but unreadable: permissions, a lock, a broken link. This
            # used to be swallowed, which made "I could not look" identical to
            # "I looked and it is fine" — the same false-green that the Store
            # path bug produced, from a different direction.
            found.append((name, path, "unreadable"))
            continue
        if "projectmem" not in text:
            continue
        # Crude on purpose: JSON and TOML both, without parsing either. All
        # three pinning mechanisms count — args, cwd, and the environment
        # variable, which is how Claude Desktop configs usually do it.
        pinned = (
            "--root" in text
            or '"cwd"' in text
            or "cwd =" in text
            or "PROJECTMEM_ROOT" in text
        )
        found.append((name, path, "pinned" if pinned else "clean"))
    return found


def _pinned_client_configs(
    project_root: Path | None = None,
) -> list[tuple[str, Path]]:
    """Client configs that still pin projectmem to one repo.

    A 0.2.x user upgrading has `--root` (or a `cwd`) in their client config. It
    keeps working — but only for that one repository, so a project they init
    today is invisible to the server they already have. Detecting it is the
    difference between "it just works" and a silent dead end.
    """
    return [
        (name, path)
        for name, path, state in _projectmem_client_configs(project_root)
        if state == "pinned"
    ]


def _print_mcp_config(root: Path, single_project: bool = False) -> None:
    """Print a copy-pasteable MCP client config block + client-config paths.

    Since 0.3.0 the default is one server for every registered project: the
    config carries no --root, and each tool call names its project (or uses the
    active one). Paste it once and every repo you `pjm init` from then on is
    served by it. `--mcp-config-single` still prints the pinned form, which
    stays supported and remains the stricter choice — a pinned server refuses
    to touch any repo but its own.
    """
    from projectmem.commands.agent_setup import server_entry

    # Absolute path — subprocesses don't inherit shell PATH. json.dumps() rather
    # than the bare string: on Windows sys.executable is C:\Users\...\python.exe,
    # and pasting that raw produces JSON with invalid \U and \n escapes that the
    # client silently fails to parse.
    entry = server_entry()
    py = json.dumps(entry["command"])[1:-1]
    args = [json.dumps(arg) for arg in entry["args"]]
    if single_project:
        args += ['"--root"', json.dumps(str(root))]
    bar = RULE_DOUBLE * 62
    typer.echo("")
    typer.echo(bar)
    if single_project:
        typer.echo("  MCP client configuration — this project only:")
    else:
        typer.echo("  MCP client configuration — paste this ONCE for all projects:")
    typer.echo("")
    typer.echo("    {")
    typer.echo('      "mcpServers": {')
    typer.echo('        "projectmem": {')
    typer.echo(f'          "command": "{py}",')
    typer.echo('          "args": [')
    typer.echo(f"            {', '.join(args)}")
    typer.echo('          ]')
    typer.echo("        }")
    typer.echo("      }")
    typer.echo("    }")
    typer.echo("")
    if not single_project:
        # Upgraders are the ones most likely to get this wrong: their client
        # still holds a --root entry from an older release, so a newly inited
        # repo is invisible to it until that entry is replaced.
        try:
            from projectmem.project_registry import projects as _registered

            others = [p for p in _registered() if p.path != root]
        except Exception:
            others = []
        if others:
            typer.echo(
                f"  You already have {len(others)} other project(s) registered. "
                "The config"
            )
            typer.echo("  above reaches all of them from one server.")
            typer.echo("")
        pinned = _pinned_client_configs()
        if pinned:
            typer.secho(
                f"  {WARN} An existing config still pins projectmem to one repo:",
                fg=typer.colors.YELLOW,
            )
            for client, path in pinned:
                typer.echo(f"      {client}  {path}")
            typer.echo(
                "    Point that server at the config above — drop --root, cwd, "
                "and any"
            )
            typer.echo("    PROJECTMEM_ROOT env entry —")
            typer.echo(
                "    to serve every project, then fully restart the client. "
                "Leaving it as"
            )
            typer.echo(
                "    it is keeps working, but only for the repo it points at."
            )
            typer.echo("")
        name = _registered_name(root)
        typer.echo(f"  This project is registered as '{name}'. Your AI can")
        typer.echo("  pass project=\"<name>\" on any call, or you can set a default:")
        typer.echo(f"    pjm project use {name}")
        typer.echo("")
    win = sys.platform.startswith("win")
    tilde = "%USERPROFILE%\\" if win else "~/"
    sep = "\\" if win else "/"
    typer.echo(
        f"  Codex uses TOML, not JSON — for {tilde}.codex{sep}config.toml:"
    )
    typer.echo("")
    typer.echo("    [mcp_servers.projectmem]")
    typer.echo(f'    command = "{py}"')
    typer.echo(f"    args = [{', '.join(args)}]")
    typer.echo("")
    typer.echo("  Client config file locations:")
    if sys.platform == "darwin":
        typer.echo(
            "    Claude Desktop  ~/Library/Application Support/Claude/"
            "claude_desktop_config.json"
        )
    elif sys.platform.startswith("win"):
        typer.echo(
            "    Claude Desktop  %APPDATA%\\Claude\\claude_desktop_config.json"
        )
    else:
        typer.echo(
            "    Claude Desktop  ~/.config/Claude/claude_desktop_config.json  "
            "($XDG_CONFIG_HOME)"
        )
    typer.echo(
        f"    Cursor          {tilde}.cursor{sep}mcp.json  (global; per-project "
        f"is <repo>{sep}.cursor{sep}mcp.json)"
    )
    typer.echo(
        f"    Antigravity     {tilde}.gemini{sep}antigravity{sep}mcp_config.json  "
        "(legacy IDE; v2 path may differ)"
    )
    typer.echo(f"    Codex (TOML!)   {tilde}.codex{sep}config.toml")
    typer.echo(f"    Claude Code     claude mcp add  (or {tilde}.claude.json)")
    typer.echo("")
    typer.echo("  After pasting: fully quit and restart your client (cold start).")
    if not single_project:
        typer.echo("  Pinned to one repo instead:  pjm init --mcp-config-single")
    typer.echo(bar)
