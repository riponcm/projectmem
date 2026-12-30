from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from projectmem.models import Event
from projectmem.safepath import memory_problem, problem, run_git

MEM_DIR = ".projectmem"
SUMMARY_FILE = "summary.md"
EVENTS_FILE = "events.jsonl"
CONFIG_FILE = "config.toml"
ISSUES_DIR = "issues"
AI_INSTRUCTIONS_FILE = "AI_INSTRUCTIONS.md"
PROJECT_MAP_FILE = "PROJECT_MAP.md"
PLAN_FILE = "plan.md"

# Bump when the generated AI_INSTRUCTIONS.md changes in a way an existing
# project should pick up. `pjm init` rewrites a file whose marker is missing or
# older than this (keeping a .bak); a file at this version is the user's and is
# left alone. The marker is written into the template by ai_instructions().
INSTRUCTIONS_VERSION = 2
INSTRUCTIONS_BACKUP_FILE = AI_INSTRUCTIONS_FILE + ".bak"
_INSTRUCTIONS_MARKER_RE = re.compile(r"<!--\s*projectmem-instructions:\s*(\d+)\s*-->")
GLOBAL_MEMORY_HEADING = "## Global Memory — Inherited Knowledge"

TITLE_CHARS = 140
RECORD_CHARS = 300


class ProjectMemError(RuntimeError):
    pass


def clip_record(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= RECORD_CHARS:
        return text
    head = text[: RECORD_CHARS - 3]
    boundary = head.rfind(" ", RECORD_CHARS // 2 + 1)
    if boundary != -1:
        head = head[:boundary]
    return head.rstrip(" ,;:") + "..."


def mem_path(root: Path | None = None) -> Path:
    return (root or Path.cwd()) / MEM_DIR


def is_project_mem_dir(candidate: Path) -> bool:
    """True if `candidate` is a real, initialized project memory dir.

    `pjm init` always writes config.toml; the machine-wide global store at
    `~/.projectmem/` never has one. Without this check, walk-up discovery
    from any directory under $HOME that lacks its own project would land on
    the global store and misread it as project memory (0.1.4 fix — writes
    were silently accreting into `~/.projectmem/events.jsonl`).

    A project that lost its config.toml but still has its log counts as well.
    `os.path` rather than `Path`, which raises on a folder it may not read.
    """
    if os.path.isfile(candidate / CONFIG_FILE):
        return True
    return os.path.isfile(candidate / EVENTS_FILE) and not (
        os.path.exists(candidate / "global") or os.path.exists(candidate / "projects.json")
    )


def discover_mem_dir(start: Path | None = None) -> Path | None:
    """Walk up from `start` looking for `.projectmem/`, like git does for `.git/`.

    Returns the discovered .projectmem path, or None if none found in any
    parent. Only initialized project dirs count — see is_project_mem_dir.
    """
    cur = (start or Path.cwd()).resolve()
    for path in [cur, *cur.parents]:
        candidate = path / MEM_DIR
        if is_project_mem_dir(candidate):
            return candidate
    return None


def _checked(mem: Path) -> Path:
    found = memory_problem(mem)
    if found:
        raise ProjectMemError(found)
    return mem


def leaves_project(path: Path, root: Path) -> bool:
    """For the files beside `.projectmem/`: warn, so the caller can skip one."""
    found = problem(path, root)
    if found:
        print(f"projectmem: skipped. {found}", file=sys.stderr)
    return bool(found)


def require_mem_dir(root: Path | None = None) -> Path:
    # If an explicit root was given, honor only that root (back-compat).
    if root is not None:
        path = mem_path(root)
        if path.exists():
            return _checked(path)
        raise ProjectMemError(
            f"No .projectmem directory found in {root}. Run `projectmem init`."
        )

    # No explicit root: try CWD first, then walk up the directory tree.
    # The CWD candidate gets the same initialized-project validation as the
    # walk-up — running pjm from $HOME must not mistake the global store
    # (`~/.projectmem/`, no config.toml) for a project.
    cwd_path = mem_path(None)
    if is_project_mem_dir(cwd_path):
        return _checked(cwd_path)
    found = discover_mem_dir(None)
    if found is not None:
        return _checked(found)
    raise ProjectMemError(
        f"No .projectmem directory found in {Path.cwd()} or any parent. "
        f"If running over MCP, set the project root via the `cwd` field in your "
        f"MCP client config or via the PROJECTMEM_ROOT environment variable. "
        f"Otherwise run `projectmem init` to create one."
    )


def events_path(root: Path | None = None) -> Path:
    return require_mem_dir(root) / EVENTS_FILE


def summary_path(root: Path | None = None) -> Path:
    return require_mem_dir(root) / SUMMARY_FILE


def ai_instructions_path(root: Path | None = None) -> Path:
    return require_mem_dir(root) / AI_INSTRUCTIONS_FILE


def project_map_path(root: Path | None = None) -> Path:
    return require_mem_dir(root) / PROJECT_MAP_FILE


def plan_path(root: Path | None = None) -> Path:
    return require_mem_dir(root) / PLAN_FILE


def issues_dir(root: Path | None = None) -> Path:
    return require_mem_dir(root) / ISSUES_DIR


def project_root(root: Path | None = None) -> Path:
    """`root`, or the project the current folder belongs to."""
    return root or require_mem_dir().parent


def initialize(root: Path | None = None) -> Path:
    root_path = root or Path.cwd()
    project_dir = mem_path(root_path)
    _checked(project_dir)  # before anything is created through a link
    project_dir.mkdir(exist_ok=True)
    (project_dir / ISSUES_DIR).mkdir(exist_ok=True)
    (project_dir / EVENTS_FILE).touch(exist_ok=True)

    config = project_dir / CONFIG_FILE
    if not config.exists():
        # No `summary_size_limit_kb`: nothing ever read it, so it promised a
        # cap that did not exist. summary.md is bounded in summary.py (#19).
        config.write_text(
            'recent_days = 30\nproject_description = ""\n',
            encoding="utf-8",
        )

    summary = project_dir / SUMMARY_FILE
    if not summary.exists():
        summary.write_text(initial_summary(root_path), encoding="utf-8")

    # Written only when missing: initialize() must never rewrite a file the
    # user may have edited. Refreshing a stale one is `pjm init`'s job
    # (refresh_ai_instructions), so it never happens as a side effect of
    # some other caller.
    instructions = project_dir / AI_INSTRUCTIONS_FILE
    if not instructions.exists():
        instructions.write_text(ai_instructions(), encoding="utf-8")

    project_map = project_dir / PROJECT_MAP_FILE
    if not project_map.exists():
        project_map.write_text(initial_project_map(root_path), encoding="utf-8")

    plan = project_dir / PLAN_FILE
    if not plan.exists():
        plan.write_text(initial_plan(root_path), encoding="utf-8")

    ensure_gitignore_entry(root_path)
    register_project(root_path)
    return project_dir


_NOT_SHARED = re.compile(r"^\s*global_memory\s*=\s*false\b", re.MULTILINE)


def shares_globally(root: Path | None = None) -> bool:
    """False for a project set up with `pjm init --no-global`."""
    mem = discover_mem_dir(root)  # walks up, so it holds in the subfolders too
    try:
        text = (mem / CONFIG_FILE).read_bytes() if mem else b""
    except OSError:
        return True
    return not _NOT_SHARED.search(text.decode("utf-8-sig", errors="replace"))


def keep_out_of_global(root: Path | None = None) -> None:
    """Remember `--no-global`: later notes stay out of the shared store as well."""
    if shares_globally(root):
        config = mem_path(root) / CONFIG_FILE
        # At the top, where it cannot land inside a [table].
        config.write_bytes(
            b"global_memory = false\n" + config.read_bytes().removeprefix(b"\xef\xbb\xbf")
        )


def registry_path() -> Path:
    """The opt-in cross-project registry used by `pjm dashboard` and routing.

    Kept here as a re-export so existing callers (and tests) keep working; the
    file itself is owned by `projectmem.project_registry`, which also handles
    the v0.2.0 plain-list format.
    """
    from projectmem.project_registry import registry_path as _path

    return _path()


def register_project(root: Path) -> None:
    """Add a project to the global registry (idempotent).

    Populated only by `pjm init` / `pjm project register` — never a filesystem
    crawl — so the dashboard shows ONLY projects you explicitly initialised.
    No memory is copied here, just how to find each repo.
    """
    from projectmem.project_registry import RegistryError, register

    try:
        register(root)
    except (RegistryError, OSError):
        # Registration is a convenience; never let it fail `pjm init`.
        return


def registered_projects() -> list[Path]:
    """Registered projects that still exist and still have a `.projectmem/`.

    Stale entries (deleted repos, removed memory) are skipped, not pruned —
    forgetting a project is an explicit act (`pjm project remove`), not a
    side effect of it being briefly unavailable.
    """
    from projectmem.project_registry import projects as _projects

    out: list[Path] = []
    seen: set[str] = set()
    for record in _projects():
        key = str(record.path)
        if key in seen:
            continue
        seen.add(key)
        if is_project_mem_dir(record.path / MEM_DIR):
            out.append(record.path)
    return out


def initial_summary(root: Path) -> str:
    project_name = root.name
    return (
        f"# projectmem - {project_name}\n\n"
        "_Last updated: never (placeholder — populate via `pjm decision` / "
        "`pjm note` or the `add_decision` / `add_note` MCP tools)._\n\n"
        "## Project purpose\n"
        "Replace this placeholder with a concise description of what this project "
        "does, who it serves, and the main technologies or runtime assumptions.\n\n"
        "## How to use this memory\n"
        "AI assistants and human contributors should read this file before making "
        "changes. Keep it focused on durable context: current issues, decisions, "
        "failed attempts, gotchas, and files that matter.\n\n"
        "**For AI assistants finding this placeholder:** you are in Setup Mode. "
        "Read README, package metadata, and obvious entry points, then call "
        "`add_decision` and `add_note` (MCP) — or `pjm decision` / `pjm note` "
        "(CLI) — to record what you learned. Each call appends an event and "
        "auto-regenerates this summary. **Do NOT edit this file directly** — "
        "it is derived from `events.jsonl`. See `.projectmem/AI_INSTRUCTIONS.md` "
        "for the full Setup Mode workflow.\n\n"
        "## Current issues\n"
        "- None logged yet.\n\n"
        "## Recent fixes\n"
        "- None logged yet.\n\n"
        "## Decisions\n"
        "- None logged yet.\n\n"
        "## Known gotchas\n"
        "- None logged yet.\n\n"
        "## Key files\n"
        "- None logged yet.\n\n"
        "## Open questions\n"
        "- None logged yet.\n"
    )


def instructions_version(text: str) -> int:
    """The marker version in an AI_INSTRUCTIONS.md, 0 if it has none."""
    match = _INSTRUCTIONS_MARKER_RE.search(text)
    return int(match.group(1)) if match else 0


def _global_memory_span(content: str) -> tuple[int, int] | None:
    """Where the `## Global Memory` section sits in `content`, if it does.

    The section runs to the next `## ` heading (its own `### ` subheadings do
    not end it) or the end of the file.
    """
    start = content.find(GLOBAL_MEMORY_HEADING)
    if start < 0:
        return None
    body = start + len(GLOBAL_MEMORY_HEADING)
    nxt = content[body:].find("\n## ")
    return start, len(content) if nxt < 0 else body + nxt


def extract_global_memory_block(content: str) -> str:
    """The `## Global Memory` section of `content`, or "" if there is none."""
    span = _global_memory_span(content)
    return content[span[0]:span[1]].rstrip("\n") + "\n" if span else ""


def splice_global_memory_block(content: str, block: str) -> str:
    """`content` with its Global Memory section replaced by `block`.

    Any existing section is dropped first; the new one goes before the
    `## Rules` section if there is one, else at the end.
    """
    span = _global_memory_span(content)
    if span:
        content = content[:span[0]].rstrip("\n") + "\n\n" + content[span[1]:].lstrip("\n")
    rules_marker = "## Rules"
    if rules_marker in content:
        idx = content.index(rules_marker)
        return content[:idx] + block + "\n" + content[idx:]
    return content.rstrip("\n") + "\n\n" + block


def refresh_ai_instructions(root: Path | None = None) -> bool:
    """Bring an existing AI_INSTRUCTIONS.md up to the current template.

    initialize() writes the file only when it is missing, so a project created
    by an older release kept that release's guidance forever — including call
    shapes that have since been corrected. Called from `pjm init` only:

    - marker at INSTRUCTIONS_VERSION: left untouched, user edits and all
    - marker absent or older: the file is copied to AI_INSTRUCTIONS.md.bak and
      rewritten from the template, carrying over its Global Memory section
    - file missing: nothing to refresh (initialize() writes it)

    Returns True when it rewrote the file.
    """
    root_path = root or Path.cwd()
    path = mem_path(root_path) / AI_INSTRUCTIONS_FILE
    if not path.exists():
        return False
    current = path.read_text(encoding="utf-8")
    if instructions_version(current) >= INSTRUCTIONS_VERSION:
        return False

    backup = path.with_name(INSTRUCTIONS_BACKUP_FILE)
    backup.write_text(current, encoding="utf-8")
    fresh = ai_instructions()
    block = extract_global_memory_block(current)
    if block:
        fresh = splice_global_memory_block(fresh, block)
    path.write_text(fresh, encoding="utf-8")
    ensure_gitignore_entry(root_path, extra=[f"{MEM_DIR}/{INSTRUCTIONS_BACKUP_FILE}"])
    return True


def ai_instructions() -> str:
    return (
        "# projectmem AI Instructions\n\n"
        f"<!-- projectmem-instructions: {INSTRUCTIONS_VERSION} -->\n\n"
        "These instructions are MANDATORY for all AI coding agents working in this "
        "project. Failure to follow them means your work is incomplete and the audit "
        "trail is corrupted.\n\n"
        "This file is stable operating guidance. Do not rewrite it unless the user "
        "asks or projectmem itself changes.\n\n"
        "## Start of every session\n\n"
        "**Step 1 — Identify your mode by reading `.projectmem/summary.md` and "
        "`.projectmem/PROJECT_MAP.md`.**\n\n"
        "- **Setup Mode** — `summary.md` and/or `PROJECT_MAP.md` still contain the "
        "**placeholder text** from `pjm init`. Concrete signals you are in Setup Mode:\n"
        "  - `summary.md` contains the phrase *\"Replace this placeholder with a "
        "concise description...\"*\n"
        "  - Section bodies say *\"None logged yet.\"*\n"
        "  - `PROJECT_MAP.md` contains *\"Status: not created yet\"* and its "
        "`## Structure` / `## Relationships` sections are still empty (or say "
        "*\"Not described yet.\"*).\n\n"
        "  → **You MUST populate both files with real project content before doing "
        "any other work for the user.** This is not optional and not deferred — your "
        "first response in a Setup Mode session is the memory-population pass. "
        "Procedure:\n\n"
        "  1. Read `README.md`, `package.json` / `pyproject.toml` / `Cargo.toml`, "
        "entry-point files (typically `src/main.*`, `index.html`, "
        "`app/__init__.py`, etc.), and any obvious architectural files.\n"
        "  2. For **each architectural choice** you identify (frameworks, language, "
        "build system, deployment target, data flow): call `add_decision` (MCP) or "
        "`pjm decision` (CLI) — one call per decision.\n"
        "  3. For **each gotcha / setup detail / library quirk**: call `add_note` "
        "(MCP) or `pjm note` (CLI) — one call per gotcha.\n"
        "  4. Each `add_decision` / `add_note` call appends to `events.jsonl` AND "
        "auto-regenerates `summary.md`. **NEVER edit `summary.md` directly** — it is "
        "derived; your edits will be overwritten on the next event.\n"
        "  5. **DO edit `PROJECT_MAP.md` directly** to replace its placeholder. "
        "`PROJECT_MAP.md` is structural and is NOT derived from events. Author these "
        "core sections (if `pjm init` already pre-added `## Stack` or `## Entry "
        "points` from manifest detection, keep them):\n"
        "     - `## Project purpose` — one or two sentences on what the project does. "
        "REQUIRED: this section is auto-copied into `summary.md`'s Project purpose on "
        "the next regeneration (the only path by which it gets populated; there is "
        "intentionally no MCP tool for it).\n"
        "     - `## Structure` — the project's real folders and key files **as "
        "paths**, nested, each with a one-line description. `pjm init` already "
        "pre-seeds the top-level folders (e.g. `core/`, `features/`); your job is to "
        "list the key files under each with their real paths and describe them, "
        "like:\n\n"
        "       ```\n"
        "       ## Structure\n"
        "       - `core/` — engine\n"
        "         - `core/run.py` — entry point / runner\n"
        "         - `core/parser.py` — input parsing\n"
        "       ```\n\n"
        "       Treat `## Structure` as a **navigable path index**: a later session "
        "must be able to locate any important file from this section alone, WITHOUT "
        "re-scanning the repo. That path index is exactly what saves tokens — it "
        "replaces re-reading the codebase every session.\n"
        "     - `## Relationships` — how the main pieces connect, one bullet each, "
        "using real paths and a verb: `core/run.py calls core/parser.py`, "
        "`ui/Chart.tsx reads store/events.py`, `api/auth.py writes store/events.py`.\n"
        "  6. After step 5, summary.md and PROJECT_MAP.md both contain real content "
        "(summary.md picks up the Project purpose from PROJECT_MAP.md on the next "
        "`add_decision` / `add_note` call's auto-regen — or you can force it now "
        "with `pjm regenerate`). The project is in Maintenance Mode for every "
        "subsequent session.\n\n"
        "- **Maintenance Mode** — `summary.md` AND `PROJECT_MAP.md` contain **real "
        "project content, NOT the `pjm init` placeholder text**. Concrete signals "
        "you are in Maintenance Mode:\n"
        "  - `summary.md` describes the actual project, lists real issues / "
        "decisions / notes by content.\n"
        "  - `PROJECT_MAP.md` has a real `## Structure` (folders and files with "
        "paths) and `## Relationships` — not *\"Status: not created yet.\"*\n\n"
        "  → **STOP analyzing the project structure.** The memory is already built. "
        "Use the existing summary + map. Focus exclusively on the user's actual task "
        "and on logging your own work via the trigger table.\n"
        "  - Do NOT re-scan source files. Trust the memory.\n"
        "  - Do NOT re-write `summary.md` or `PROJECT_MAP.md`. They are already "
        "correct; if you find an out-of-date detail, fix it through the trigger "
        "table (`add_note` / `add_decision` / `log_issue`) — never via direct file "
        "edit on summary.md.\n\n"
        "**Step 2 — Read these files (or call the MCP equivalents):**\n\n"
        "| File | MCP tool | Purpose |\n"
        "| --- | --- | --- |\n"
        "| `.projectmem/AI_INSTRUCTIONS.md` | `get_instructions()` | Workflow rules (this file) |\n"
        "| `.projectmem/summary.md` | `get_summary()` | Distilled project memory (what HAPPENED) |\n"
        "| `.projectmem/PROJECT_MAP.md` | `get_project_map()` | Structural layout |\n"
        "| `.projectmem/plan.md` | `get_plan()` | Ideas + plans (what we INTEND to do) |\n\n"
        "**`plan.md` — intent, not memory.** It records what the team *means to do* "
        "(ideas, active plans, next steps) — separate from the event log, which "
        "records what *happened*. When the user shares an idea or a plan, **edit "
        "`plan.md` directly** (add a bullet, tick `- [x]` items off, move finished "
        "plans down to Shipped) — exactly like you edit `PROJECT_MAP.md`. NEVER log a "
        "plan/idea as an event, and never add a new event type for it; the vocabulary "
        "stays the six typed events.\n\n"
        "Prefer the MCP tools when available — they're cheaper than reading files "
        "individually (the summary is a bounded snapshot, a few hundred tokens on a "
        "young project and a few thousand on an aged one) and they auto-resolve the project root regardless of your "
        "working directory.\n\n"
        "**Step 3 — Check `.projectmem/issues/` only when a logged issue looks "
        "relevant to the current task** (use `get_issue(issue_id)` via MCP, or read "
        "the file). Don't read every issue on every session — that's wasteful.\n\n"
        "**Step 4 — Treat `.projectmem/events.jsonl` as the append-only raw log.** "
        "Do not edit it by hand unless repairing corruption. Use write tools.\n\n"
        "## Working on a file — navigate by the map, do NOT scan the repo\n\n"
        "Before you read, grep, or edit any file, use the map instead of exploring "
        "the codebase:\n\n"
        "1. **Locate it in `PROJECT_MAP.md` `## Structure`** — the path index tells "
        "you where the file lives and what it does; check `## Relationships` for what "
        "it connects to. (`get_project_map()` via MCP.)\n"
        "2. **Call `precheck_file(file_path)`** (MCP) or `pjm precheck <path>` (CLI) — "
        "MANDATORY before proposing ANY change to a file. It surfaces that file's "
        "failed past approaches, open issues, and churn in ~100 tokens, so you never "
        "re-try a known dead-end.\n"
        "3. **Then read ONLY that file** — not the whole codebase.\n\n"
        "This is the core token-saving loop: navigate by the map + memory instead of "
        "grepping the repo, and avoid repeating a fix that already failed. A richer "
        "`## Structure` (more files listed with paths) means fewer tokens spent "
        "searching.\n\n"
        "## MANDATORY Triggers — You MUST act on these automatically\n\n"
        "When a trigger fires, you MUST call the corresponding tool IMMEDIATELY, "
        "before continuing any other work. **Prefer MCP tools** (left column) when "
        "you're connected via an MCP-capable client; **fall back to CLI** (right "
        "column) otherwise.\n\n"
        "| Trigger | MCP tool | CLI command |\n"
        "| --- | --- | --- |\n"
        "| Bug, error, or unexpected behavior | `log_issue(summary, location)` | `pjm log \"<text>\" --at \"<file:line>\"` |\n"
        "| Fix attempt FAILED | `record_attempt(summary, outcome=\"failed\")` | `pjm attempt \"<text>\" --failed --at \"<file:line>\"` |\n"
        "| Fix attempt PARTIAL (helped but didn't fully fix) | `record_attempt(summary, outcome=\"partial\")` | `pjm attempt \"<text>\" --partial --at \"<file:line>\"` |\n"
        "| Fix attempt WORKED | `record_attempt(summary, outcome=\"worked\")` | `pjm attempt \"<text>\" --worked --at \"<file:line>\"` |\n"
        "| Fix confirmed — close the issue | `record_fix(summary)` | `pjm fix \"<text>\" --at \"<file:line>\"` |\n"
        "| Architectural / design decision | `add_decision(summary)` | `pjm decision \"<text>\" --at \"<file:line>\"` |\n"
        "| Gotcha / setup detail / constraint discovered | `add_note(summary)` | `pjm note \"<text>\" --at \"<file:line>\"` |\n"
        "| Before finishing the session | `get_summary()` | `pjm show` |\n\n"
        "All write tools auto-append to `events.jsonl` AND auto-regenerate "
        "`summary.md`. You do NOT need to call a separate \"save\" or \"regenerate\" "
        "command after each tool. The summary follows the events automatically.\n\n"
        "## Execution Rules\n\n"
        "1. **Log BEFORE you fix.** When you see a bug, call `log_issue` (or "
        "`pjm log`) BEFORE writing fix code. The issue survives interruptions and "
        "session boundaries; in-flight fix work does not.\n"
        "2. **Record IMMEDIATELY after each attempt.** Do not batch multiple attempts "
        "into one entry. Each distinct approach gets its own `record_attempt` call.\n"
        "3. **Close with `record_fix` only after evidence.** Test passes, error is "
        "gone, or the user confirms — anything less and the issue stays open.\n"
        "4. **Never skip logging because it feels minor.** A small fix today is a "
        "mystery regression tomorrow. Log it.\n"
        "5. **NEVER edit `.projectmem/summary.md` or `.projectmem/events.jsonl` "
        "directly via filesystem write.** Both are derived/append-only. Use the "
        "write tools. (You MAY edit `PROJECT_MAP.md` directly when restructuring it; "
        "it's not derived from events.)\n\n"
        "## What to track\n\n"
        "Use projectmem to preserve the development story that would otherwise be "
        "lost between chats, terminal sessions, and commits.\n\n"
        "Track:\n\n"
        "- new issues, bugs, regressions, unclear behavior, or investigation topics\n"
        "- hypotheses about causes\n"
        "- attempted fixes or experiments (each as its own `record_attempt`)\n"
        "- whether each attempt worked, failed, or partially helped\n"
        "- final fixes and the files involved\n"
        "- architectural, product, or implementation decisions and their reasons\n"
        "- gotchas, setup requirements, flaky tests, environment notes, "
        "important constraints\n"
        "- key files future contributors or AI agents should read first\n\n"
        "Do NOT track secrets, credentials, private customer data, access tokens, "
        "or large transcripts.\n\n"
        "### When a decision replaces an earlier one\n\n"
        "The log is append-only, so a later decision does not overwrite an "
        "earlier one — both stay, and `summary.md` shows both. A reader then "
        "cannot tell which is current, and neither can you next session.\n\n"
        "When a new decision contradicts or replaces an older one, retire the "
        "old one explicitly:\n\n"
        "- MCP: `add_decision(summary, supersedes=\"<old event id>\")`\n"
        "- CLI: `pjm decision \"...\" --supersedes <old event id>`\n\n"
        "The old event stays in `events.jsonl` — history is never rewritten — "
        "but it is tagged retired and drops out of `summary.md`. Event ids come "
        "from `get_summary()` or `search_events(query)`.\n\n"
        "Do this whenever you change your mind: swapping a library, reversing "
        "an approach, revising a value you set earlier. Two decisions that "
        "disagree are worse than one decision, because they make the memory "
        "untrustworthy.\n\n"
        "## Auto-Capture (active)\n\n"
        "Git hooks installed by `pjm init` automatically capture:\n\n"
        "- Commits (post-commit hook)\n"
        "- Reverts (auto-classified as failed approaches)\n"
        "- Merges (auto-classified as milestones)\n"
        "- File churn (the `pjm watch` daemon flags rapid same-file edits)\n\n"
        "You do NOT need to manually log any of those. You SHOULD still manually log:\n\n"
        "- Decisions with rationale (`add_decision` / `pjm decision`)\n"
        "- Pre-attempt context for complex fixes (`record_attempt` / `pjm attempt`)\n"
        "- External factors and gotchas (`add_note` / `pjm note`)\n"
        "- Failure context that commit messages don't capture\n\n"
        "## Pre-commit safety net\n\n"
        "Every `git commit` automatically runs `pjm precheck` against the staged "
        "files. If you're about to commit a file with unresolved issues, recent "
        "failed attempts, or high churn, you'll see a warning block before the "
        "commit lands. Read it; it exists to stop you from repeating known "
        "failures. To bypass once: `git commit --no-verify`.\n\n"
        "## Rules summary\n\n"
        "- **MANDATORY: Log before you exit.** Work is not finished until project "
        "memory reflects what happened.\n"
        "- **MANDATORY: Record failed and partial attempts.** Negative and "
        "partial-credit knowledge is often the most valuable part of project memory.\n"
        "- Keep entries concise but specific enough that another person or AI can "
        "avoid repeating work. Include file paths, error names, test names.\n"
        "- Prefer several small accurate entries over one vague long entry.\n"
        f"- Keep an issue title under {TITLE_CHARS} characters and an attempt, fix, "
        f"note or decision under {RECORD_CHARS}. `summary.md` is read at every "
        f"session start and clips longer records at {RECORD_CHARS} characters; put "
        "further evidence into another `record_attempt` instead of one long entry.\n"
        "- Do not claim something is fixed until tests, reproduction, or user "
        "confirmation supports it.\n"
        "- Do not overwrite history. `events.jsonl` is append-only; `summary.md` "
        "is derived from it.\n"
        "- If MCP is unavailable, use the CLI (`pjm log`, `pjm attempt`, "
        "`pjm fix`, `pjm decision`, `pjm note`). If neither is available, clearly "
        "tell the user what should be recorded.\n"
        "- **`pjm` is the canonical CLI command** (since v0.0.4). The legacy "
        "`projectmem` alias still works if installed.\n\n"
        "## Minimal prompt for AI tools (Universal Mode)\n\n"
        "Read `.projectmem/AI_INSTRUCTIONS.md`, `.projectmem/summary.md`, and "
        "`.projectmem/PROJECT_MAP.md` before working. This project uses mandatory "
        "memory tracking with auto-capture enabled. If summary.md contains "
        "placeholder text, populate it via `pjm decision` and `pjm note` (or the "
        "`add_decision` / `add_note` MCP tools) — never edit summary.md directly. "
        "Git hooks log commits, reverts, and merges automatically. You MUST still "
        "run `pjm log` when you find a bug, `pjm attempt` for fix attempts, "
        "`pjm fix` when confirmed, and `pjm decision` for architectural choices. "
        "Skipping these steps means your work is incomplete.\n"
    )


def initial_project_map(root: Path) -> str:
    project_name = root.name
    return (
        f"# Project Map - {project_name}\n\n"
        "Status: not created yet. Fill the sections below with the project's real "
        "structure and key relationships — the first AI session can do it "
        "(see `.projectmem/AI_INSTRUCTIONS.md`).\n\n"
        "## Project purpose\n"
        "Not described yet.\n\n"
        "## Structure\n\n"
        "## Relationships\n"
    )


def initial_plan(root: Path) -> str:
    project_name = root.name
    return (
        f"# {project_name} — plan\n\n"
        "> Editable **intent** file: ideas + plans — what we *mean to do*.\n"
        "> This is NOT the event log. `events.jsonl` -> `summary.md` records what\n"
        "> *happened*; this file records what we *intend*. The AI reads it at\n"
        "> session start and edits it directly (like `PROJECT_MAP.md`): add ideas\n"
        "> and plans, check items off, move done work down to Shipped. Plans are\n"
        "> never logged as events.\n\n"
        "## Ideas\n"
        "_Loose thoughts, not yet committed to._\n\n"
        "## Active plans\n"
        "_What we're working toward now. Use `- [ ]` / `- [x]` checklists._\n\n"
        "## Next\n"
        "_Queued, but not started._\n\n"
        "## Someday / maybe\n\n"
        "## Shipped\n"
        "_Move completed plans here so the top stays about the future._\n"
    )


def ensure_gitignore_entry(
    root: Path, extra: list[str] | None = None, *, only: str | None = None
) -> None:
    """Add projectmem's runtime + private files to .gitignore.

    Default policy: commit distilled team knowledge (summary.md, PROJECT_MAP.md,
    AI_INSTRUCTIONS.md, issues/), ignore the raw log, runtime files and the
    generated files that repeat the log (viz.html, context_inject.md).
    For total privacy, users can manually add `.projectmem/` to their .gitignore.

    `only` is for commands other than `pjm init`, about to leave one private file
    behind: just that file is added, and only if git does not ignore it already
    (.git/info/exclude, a global or parent .gitignore count too).

    Only appends, so the user's lines and line endings stay as they are.
    """
    gitignore = root / ".gitignore"
    entries = [
        f"{MEM_DIR}/{EVENTS_FILE}",
        f"{MEM_DIR}/watch.pid",
        f"{MEM_DIR}/watch.log",
        f"{MEM_DIR}/precheck.snooze",
        f"{MEM_DIR}/structure.json",
        f"{MEM_DIR}/viz.html",
        f"{MEM_DIR}/context_inject.md",
        f"{MEM_DIR}/{CURRENT_ISSUE_MARKER}",
        *(extra or []),
    ]
    if leaves_project(gitignore, root):
        return
    if only:
        entries = [f"{MEM_DIR}/{only}"]
        # git does not look behind a linked memory folder either.
        if mem_path(root).is_symlink() or run_git(root, "check-ignore", "--", entries[0]):
            return
    new_entries = entries
    try:
        exists = gitignore.exists()
        if only and not exists:
            resolved = root.resolve()
            if not any((p / ".git").exists() for p in (resolved, *resolved.parents)):
                return
        existing = gitignore.read_bytes() if exists else b""
        lines = existing.decode("utf-8-sig", errors="replace").splitlines()
        present = {line.rstrip() for line in lines}
        # `!entry` is the user's own choice to commit the file.
        new_entries = [e for e in entries if e not in present and f"!{e}" not in present]
        if not new_entries:
            return
        newline = "\r\n" if b"\r\n" in existing else "\n"
        prefix = "" if not existing or existing.endswith((b"\n", b"\r")) else newline
        added = prefix + "".join(entry + newline for entry in new_entries)
        with gitignore.open("ab") as handle:
            handle.write(added.encode("utf-8"))
    except OSError:
        print(
            f"projectmem: could not update {gitignore}. Add these lines yourself: "
            + " ".join(new_entries),
            file=sys.stderr,
        )


def read_events(root: Path | None = None) -> list[Event]:
    path = events_path(root)
    events: list[Event] = []
    # utf-8-sig, not utf-8: opening events.jsonl in Notepad and saving adds a
    # UTF-8 BOM, and the plain codec then fails on line 1 — the whole project's
    # memory unreadable because of three invisible bytes.
    for line_number, line in enumerate(
        path.read_text(encoding="utf-8-sig").splitlines(), 1
    ):
        if not line.strip():
            continue
        try:
            events.append(Event.from_dict(json.loads(line)))
        except (json.JSONDecodeError, KeyError, ValueError) as exc:
            raise ProjectMemError(f"Invalid event at {path}:{line_number}: {exc}") from exc
    return events


def append_jsonl(path: Path, record: dict) -> None:
    """Append one record on a line of its own.

    An editor can save the file without its last newline. Appending then
    glued two records onto one line, which made the whole log unreadable.
    """
    try:
        with path.open("rb") as handle:
            handle.seek(-1, os.SEEK_END)
            joiner = "" if handle.read(1) in b"\r\n" else "\n"
    except OSError:  # missing or empty
        joiner = ""
    with path.open("a", encoding="utf-8") as handle:
        handle.write(joiner + json.dumps(record, sort_keys=True) + "\n")


@contextmanager
def issue_lock(root: Path | None = None) -> Iterator[None]:
    """Held from reading the last issue number to writing the next one.

    Without it two sessions that log an issue at the same moment get the same
    number, and one fix closes both. Best effort: after a few seconds, or where
    the file cannot be created, the issue is logged anyway.
    """
    lock = require_mem_dir(root) / ".issue.lock"
    held, give_up = False, time.monotonic() + 5
    while time.monotonic() < give_up:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            held = True
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 10:  # its process was killed
                    lock.unlink()
            except OSError:
                pass
        except OSError as error:
            # Windows says "denied" for a moment while the file is being deleted.
            if os.name != "nt" or not isinstance(error, PermissionError):
                break
        time.sleep(0.02)
    try:
        yield
    finally:
        if held:
            try:
                lock.unlink()
            except OSError:
                pass


def append_event(event: Event, root: Path | None = None, share: bool = True) -> Event:
    """Log one event. `share=False` keeps its text out of the machine-wide store,
    for text somebody else may have written, such as a commit message."""
    # Scrub known secret patterns out of user-supplied text fields BEFORE
    # they touch disk. "100% local" implies "100% your responsibility" only
    # if we let secrets leak through; default-on redaction is the trust
    # contract. Opt out via ``PROJECTMEM_NO_REDACT=1``.
    try:
        from projectmem.redaction import print_notice, redact_event_fields

        print_notice(redact_event_fields(event))
    except Exception:
        # Redaction is a guardrail, not a gatekeeper — if anything goes
        # wrong inside the scrubber we still write the event. Better a
        # logged secret than a lost event in a tool whose job is logging.
        pass

    root = root or require_mem_dir().parent
    append_jsonl(events_path(root), event.to_dict())

    # Auto-promote library-mentioning attempts/decisions/notes to the
    # machine-wide global store so projects with overlapping stacks inherit
    # the lesson. We pass the project's detected libraries so the promotion
    # is filtered by the current stack — a vite project mentioning "next"
    # in plain English won't surface a fake Next.js gotcha to other projects.
    # Failures here are non-fatal — the local event is already persisted;
    # only the optional cross-project propagation is at risk.
    if (
        share
        and event.type in ("attempt", "decision", "note")
        and event.summary
        and shares_globally(root)
    ):
        try:
            from projectmem.global_memory import auto_promote_event, detect_stack

            stack = detect_stack(root)
            auto_promote_event(
                event_summary=event.summary,
                event_type=event.type,
                project_name=root.name,
                project_libraries=stack.get("libraries", []) + stack.get("tags", []),
                outcome=getattr(event, "outcome", None),
            )
        except Exception:
            # Auto-promote is a best-effort enrichment. Never let it break
            # the primary write path.
            pass

    return event


def next_issue_id(events: list[Event]) -> str:
    issue_ids = [
        int(event.issue_id)
        for event in events
        if event.type == "issue" and event.issue_id and event.issue_id.isdigit()
    ]
    return f"{(max(issue_ids) if issue_ids else 0) + 1:04d}"


def current_issue_id(events: list[Event]) -> str | None:
    closed = {event.issue_id for event in events if event.type == "fix" and event.issue_id}
    for event in reversed(events):
        if event.type == "issue" and event.issue_id not in closed:
            return event.issue_id
    return None


CURRENT_ISSUE_MARKER = ".current_issue"


def current_issue_marker_path(root: Path | None = None) -> Path:
    return require_mem_dir(root) / CURRENT_ISSUE_MARKER


def write_current_issue(issue_id: str, root: Path | None = None) -> None:
    """Persist the active issue ID. Cleared on `pjm fix`."""
    try:
        current_issue_marker_path(root).write_text(issue_id, encoding="utf-8")
    except OSError:
        pass  # marker is advisory; don't fail the command


def read_current_issue(root: Path | None = None) -> str | None:
    """Read the active issue ID, if any. Returns None if no marker present."""
    try:
        path = current_issue_marker_path(root)
    except ProjectMemError:
        return None
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


OPEN_ISSUES_LISTED = 10


def open_issue_ids(events: list[Event]) -> list[str]:
    closed = {e.issue_id for e in events if e.type == "fix" and e.issue_id}
    newest_first = [
        e.issue_id
        for e in reversed(events)
        if e.type == "issue" and e.issue_id and e.issue_id not in closed
    ]
    return list(dict.fromkeys(newest_first))


def sole_open_issue(events: list[Event]) -> str | None:
    open_ids = open_issue_ids(events)
    if len(open_ids) > 1:
        shown = ", ".join(f"#{i}" for i in open_ids[:OPEN_ISSUES_LISTED])
        hidden = len(open_ids) - OPEN_ISSUES_LISTED
        more = f" and {hidden} more" if hidden > 0 else ""
        raise ProjectMemError(
            f"{len(open_ids)} issues are open, so pass issue_id (the id "
            f"log_issue returned). Open issues, newest first: {shown}{more}."
        )
    return open_ids[0] if open_ids else None


def normalize_issue_id(issue_id: str | None) -> str | None:
    """Normalize issue IDs so `1`, `001`, and `0001` all become `0001`."""
    if issue_id is None:
        return None
    cleaned = issue_id.strip().lstrip("#")
    if not cleaned:
        return None
    if cleaned.isdecimal():
        return cleaned.zfill(4)
    return cleaned


def issue_exists(events: list[Event], issue_id: str) -> bool:
    """Return True if an issue event exists for the requested issue ID."""
    return any(event.type == "issue" and event.issue_id == issue_id for event in events)


def active_issue_marker(events: list[Event], root: Path | None = None) -> str | None:
    """The `.current_issue` marker, if it names an issue that exists.

    A marker can outlive its issue (a hand-edited log, a copied .projectmem/).
    Trusting it wrote attempts and fixes against an id with no issue behind
    it, so a stale marker is cleared and treated as absent.
    """
    marker = read_current_issue(root)
    if marker and not issue_exists(events, marker):
        clear_current_issue(root)
        return None
    return marker


def clear_current_issue(root: Path | None = None) -> None:
    """Clear the active-issue marker. No-op if it does not exist."""
    try:
        path = current_issue_marker_path(root)
    except ProjectMemError:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def latest_open_issue_within(
    events: list[Event], minutes: int = 5
) -> str | None:
    """Return the most recent OPEN issue ID iff it was opened within `minutes`.

    Used as a time-fenced fallback for `pjm attempt` when no current-issue
    marker exists — avoids silently attaching an attempt to a stale issue.
    """
    from datetime import datetime, timezone, timedelta
    closed = {e.issue_id for e in events if e.type == "fix" and e.issue_id}
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    for event in reversed(events):
        if event.type != "issue" or event.issue_id in closed:
            continue
        try:
            ts = datetime.fromisoformat(event.timestamp.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            return None
        if ts >= cutoff:
            return event.issue_id
        return None  # most recent open is older than the window — no auto-attach
    return None


def git_file_list(args: list[str], root: Path, timeout: int = 5) -> list[str]:
    """The NUL-separated entries of a git command run with ``-z``.

    Without ``-z`` git C-quotes a non-ASCII path, and
    ``"src/caf\\303\\251.py"`` matches no recorded file. The output is decoded
    here because `text=True` uses the locale's encoding, which is not UTF-8 on
    most Windows setups.
    """
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=root,
            check=True,
            capture_output=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return []
    entries = result.stdout.decode("utf-8", errors="replace").split("\0")
    return [entry for entry in entries if entry.strip()]


def get_git_commit(root: Path | None = None) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root or Path.cwd(),
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    commit = result.stdout.strip()
    return commit or None
