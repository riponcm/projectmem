"""Files edited or produced outside projectmem must not break a project's memory.

Three ways that happened: an editor dropping the last newline of events.jsonl,
a lone surrogate in imported text, and a UTF-8 BOM in the global memory files
or in a client's config.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from projectmem import global_memory
from projectmem.cli import app
from projectmem.commands import agent_hooks, agent_setup
from projectmem.commands.dashboard import _plan_todos
from projectmem.models import Event
from projectmem.storage import append_event, events_path, initialize, read_events, summary_path

runner = CliRunner()
BOM = b"\xef\xbb\xbf"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    initialize(root)
    monkeypatch.chdir(root)
    return root


def _add_bom(path: Path) -> None:
    path.write_bytes(BOM + path.read_bytes())


# ── a missing last newline ───────────────────────────────────────────────


@pytest.mark.parametrize("bom", [b"", BOM], ids=["plain", "bom"])
def test_appending_after_a_missing_last_newline_keeps_both_events(repo: Path, bom: bytes) -> None:
    append_event(Event(type="note", summary="first"), repo)
    log = events_path(repo)
    log.write_bytes(bom + log.read_bytes().rstrip(b"\r\n"))

    append_event(Event(type="note", summary="second"), repo)
    append_event(Event(type="note", summary="third"), repo)

    assert [e.summary for e in read_events(repo)] == ["first", "second", "third"]
    assert b"\n\n" not in log.read_bytes().replace(b"\r\n", b"\n")


def test_appending_to_an_empty_log_adds_no_blank_line(repo: Path) -> None:
    append_event(Event(type="note", summary="only"), repo)
    assert events_path(repo).read_bytes().startswith(b"{")


def test_global_memory_append_after_a_missing_last_newline(tmp_path: Path) -> None:
    path = tmp_path / "gotchas.jsonl"
    global_memory._append_jsonl(path, {"id": "a"})
    path.write_bytes(path.read_bytes().rstrip(b"\r\n"))
    global_memory._append_jsonl(path, {"id": "b"})
    assert [e["id"] for e in global_memory._read_jsonl(path)] == ["a", "b"]


# ── lone surrogates ──────────────────────────────────────────────────────


def test_import_with_a_lone_surrogate_keeps_the_summary(repo: Path, tmp_path: Path) -> None:
    export = tmp_path / "mem0.json"
    export.write_text(r'[{"memory": "caf\u00e9 \ud83d\ude00 bad \ud800 end", "id": "s\ud800"}]', encoding="utf-8")
    args = ["import", str(export), "--from", "mem0"]

    preview = runner.invoke(app, args)
    assert preview.exit_code == 0, (preview.output, repr(preview.exception))
    applied = runner.invoke(app, [*args, "--apply"])
    assert applied.exit_code == 0, (applied.output, repr(applied.exception))

    assert [e.summary for e in read_events(repo)] == ["café 😀 bad \ufffd end"]
    assert "bad \ufffd end" in summary_path(repo).read_text(encoding="utf-8")
    assert "1 already imported" in runner.invoke(app, [*args, "--apply"]).output


def test_a_log_that_already_holds_a_lone_surrogate_recovers(repo: Path) -> None:
    # What 0.3.7 left behind: the event was saved, then summary.md failed.
    append_event(Event(type="note", summary="marker", location="src/a.py"), repo)
    log = events_path(repo)
    log.write_text(log.read_text(encoding="utf-8").replace("marker", r"bad \ud800 one"), encoding="utf-8")
    summary_path(repo).write_text("", encoding="utf-8")

    result = runner.invoke(app, ["regenerate"])
    assert result.exit_code == 0, (result.output, repr(result.exception))
    assert "bad \ufffd one" in summary_path(repo).read_text(encoding="utf-8")


def test_ordinary_text_is_not_changed() -> None:
    text = "naïve 命中 😀 \u200d ok"
    event = Event(type="note", summary=text, notes=text, files=[text])
    assert (event.summary, event.notes, event.files) == (text, text, [text])


# ── a UTF-8 BOM ──────────────────────────────────────────────────────────


def test_global_gotchas_with_a_bom(tmp_path: Path) -> None:
    path = tmp_path / "gotchas.jsonl"
    global_memory._append_jsonl(path, {"id": "a"})
    _add_bom(path)
    global_memory._append_jsonl(path, {"id": "b"})
    assert [e["id"] for e in global_memory._read_jsonl(path)] == ["a", "b"]


def test_requirements_with_a_bom_names_the_first_library(tmp_path: Path) -> None:
    path = tmp_path / "requirements.txt"
    path.write_bytes(BOM + b"requests>=2\nflask\n")
    assert set(global_memory._parse_requirements(path)["libraries"]) == {"requests", "flask"}


def test_client_configs_with_a_bom_are_read(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_bytes(BOM + json.dumps({"mcpServers": {"other": {"command": "x"}}, "hooks": {}}).encode())
    assert agent_setup.read_json_config(path)["mcpServers"] == {"other": {"command": "x"}}
    assert agent_hooks.read_config(path)["mcpServers"] == {"other": {"command": "x"}}


def test_plan_with_a_bom_keeps_its_first_todo(repo: Path) -> None:
    (repo / ".projectmem" / "plan.md").write_bytes(BOM + b"- [ ] first\n- [ ] second\n")
    assert _plan_todos(repo) == ["first", "second"]
