"""UTF-8 BOM regression tests for score, stats, and MCP get_score.

Opening `.projectmem/events.jsonl` in Windows Notepad or PowerShell's
``Out-File`` prepends a UTF-8 BOM (``\\xef\\xbb\\xbf``). ``storage.read_events``
already decodes with ``utf-8-sig``; ``pjm score``, ``pjm stats``, and MCP
``get_score`` must accept the same BOM-prefixed file.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from projectmem import mcp_server
from projectmem.cli import app
from projectmem.models import Event
from projectmem.storage import append_event, events_path, initialize, read_events

runner = CliRunner()


@pytest.fixture
def bom_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    initialize(tmp_path)
    append_event(
        Event(
            type="attempt",
            outcome="failed",
            summary="retrying without backoff hits rate limit",
        ),
        root=tmp_path,
    )
    path = events_path(tmp_path)
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_read_events_accepts_bom(bom_project: Path) -> None:
    events = read_events(bom_project)
    assert len(events) == 1
    assert events[0].type == "attempt"


def test_score_accepts_bom(bom_project: Path) -> None:
    result = runner.invoke(app, ["score", "--format", "json"])
    assert result.exit_code == 0, (result.output, repr(result.exception))
    payload = json.loads(result.output)
    assert payload["components"]["failed_approaches"] == 1


def test_stats_accepts_bom(bom_project: Path) -> None:
    result = runner.invoke(app, ["stats", "--format", "json"])
    assert result.exit_code == 0, (result.output, repr(result.exception))
    payload = json.loads(result.output)
    assert payload["components"]["failed_approaches"] == 1


def test_mcp_get_score_accepts_bom(bom_project: Path) -> None:
    out = mcp_server.get_score(project=str(bom_project))
    assert "projectmem Prevention Score:" in out, out
    assert "Failed approaches on record: 1" in out, out
