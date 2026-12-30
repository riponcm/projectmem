"""Tests for the cross-project registry + global dashboard (dashboard.py).

The PROJECTMEM_HOME registry is isolated per-test by conftest, so these never
touch the real ~/.projectmem/projects.json.
"""
import http.server
import json
import re
import shutil
import socket
import threading

import pytest
import typer

from projectmem.storage import initialize, register_project, registered_projects
from projectmem.commands import dashboard as dashboard_command


def _resolved(projects):
    return {p.resolve() for p in projects}


def _make(root, name, events):
    """Create a registered project with a known set of events."""
    proj = root / name
    proj.mkdir()
    initialize(proj)  # scaffolds .projectmem AND registers the project
    (proj / ".projectmem" / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    return proj


def _data(index_path):
    html = index_path.read_text(encoding="utf-8")
    return json.loads(re.search(r"var DATA=(\{.*?\});", html, re.S).group(1))


ISSUE = {"id": "i1", "type": "issue", "summary": "bug",
         "timestamp": "2026-06-01T00:00:00Z", "issue_id": "0001"}
FAIL = {"id": "a1", "type": "attempt", "summary": "try",
        "timestamp": "2026-06-02T00:00:00Z", "outcome": "failed", "issue_id": "0001"}
FIX = {"id": "f1", "type": "fix", "summary": "fixed",
       "timestamp": "2026-06-03T00:00:00Z", "issue_id": "0001"}


# ── registry ────────────────────────────────────────────────────────────

def test_register_project_is_idempotent(tmp_path):
    p = tmp_path / "a"
    p.mkdir()
    initialize(p)
    register_project(p)
    register_project(p)  # again
    matches = [x for x in registered_projects() if x.resolve() == p.resolve()]
    assert len(matches) == 1


def test_init_registers_the_project(tmp_path):
    p = tmp_path / "proj"
    p.mkdir()
    initialize(p)
    assert p.resolve() in _resolved(registered_projects())


def test_registered_projects_skips_deleted_memory(tmp_path):
    p = tmp_path / "gone"
    p.mkdir()
    initialize(p)
    assert p.resolve() in _resolved(registered_projects())
    shutil.rmtree(p / ".projectmem")  # memory removed — path stays in registry
    assert p.resolve() not in _resolved(registered_projects())  # but reader filters it


# ── dashboard generation ────────────────────────────────────────────────

def test_dashboard_with_no_projects_exits_cleanly(tmp_path):
    with pytest.raises(typer.Exit):
        dashboard_command.run(output=tmp_path / "out", open_browser=False)


def test_dashboard_generates_index_and_per_project_dashboards(tmp_path):
    _make(tmp_path, "alpha", [ISSUE, FAIL, FIX])
    _make(tmp_path, "beta", [ISSUE, FIX])
    out = tmp_path / "gdash"
    dashboard_command.run(output=out, open_browser=False)

    assert (out / "index.html").exists()
    assert (out / "p0.html").exists() and (out / "p1.html").exists()
    data = _data(out / "index.html")
    assert data["agg"]["projects"] == 2
    assert len(data["projects"]) == 2
    assert all(p["href"] for p in data["projects"])  # every card is clickable


def test_dashboard_back_link_injected_into_project_dashboards(tmp_path):
    _make(tmp_path, "alpha", [ISSUE, FIX])
    out = tmp_path / "gdash"
    dashboard_command.run(output=out, open_browser=False)
    assert "All projects" in (out / "p0.html").read_text(encoding="utf-8")


def test_dashboard_open_and_fix_totals(tmp_path):
    _make(tmp_path, "alpha", [ISSUE, FIX])   # 1 issue closed by fix → 0 open, 1 fix
    _make(tmp_path, "beta", [ISSUE])         # 1 issue never closed  → 1 open, 0 fix
    out = tmp_path / "g"
    dashboard_command.run(output=out, open_browser=False)
    data = _data(out / "index.html")
    assert data["agg"]["open"] == 1
    assert data["agg"]["fixes"] == 1
    assert data["agg"]["events"] == 3  # 2 in alpha + 1 in beta


def test_dashboard_never_writes_to_the_projects(tmp_path):
    """The global view only READS each project — it must not mutate them."""
    proj = _make(tmp_path, "alpha", [ISSUE, FAIL, FIX])
    events_file = proj / ".projectmem" / "events.jsonl"
    before = events_file.read_text(encoding="utf-8")
    dashboard_command.run(output=tmp_path / "g", open_browser=False)
    assert events_file.read_text(encoding="utf-8") == before


# ── serve (live) vs static (snapshot) mode ──────────────────────────────

def _data_from_html(html):
    return json.loads(re.search(r"var DATA=(\{.*?\});", html, re.S).group(1))


def test_static_mode_marks_the_page_as_a_snapshot(tmp_path):
    """Default `pjm dashboard` is a serverless snapshot: live flag is False."""
    _make(tmp_path, "alpha", [ISSUE, FIX])
    html, count = dashboard_command._global_html()  # static default
    assert count == 1
    assert _data_from_html(html)["live"] is False


def test_serve_mode_marks_the_page_as_live(tmp_path):
    """`--serve` renders each load fresh, so the page advertises itself live."""
    _make(tmp_path, "alpha", [ISSUE, FIX])
    html, _ = dashboard_command._global_html(live=True)
    assert _data_from_html(html)["live"] is True


def test_back_linked_injects_before_body_and_is_safe_without_one():
    injected = dashboard_command._back_linked("<html><body>hi</body></html>")
    assert "All projects" in injected
    assert injected.index("All projects") < injected.index("</body>")
    # no </body> → returned untouched, never corrupted
    assert dashboard_command._back_linked("<div>x</div>") == "<div>x</div>"


def test_dashboard_output_follows_projectmem_home(tmp_path, monkeypatch):
    """A sandboxed run must not overwrite the real dashboard.

    $PROJECTMEM_HOME moves the registry; the output directory has to move with
    it, or a test run reads isolated projects and writes over ~/.projectmem.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("PROJECTMEM_HOME", str(home))
    project = tmp_path / "proj"
    project.mkdir()
    initialize(project)
    register_project(project)

    dashboard_command.run(open_browser=False)

    assert (home / "dashboard" / "index.html").is_file()


# ── live server: only this machine's own names (DNS rebinding) ──────────


@pytest.fixture
def live_port(tmp_path, monkeypatch):
    """A real `--serve` server on a free port, stopped after the test."""
    _make(tmp_path, "alpha", [ISSUE, FIX])
    started = []
    ready = threading.Event()

    class Recorded(http.server.ThreadingHTTPServer):
        def serve_forever(self, *args, **kwargs):
            started.append(self)
            ready.set()
            super().serve_forever(*args, **kwargs)

    monkeypatch.setattr(http.server, "ThreadingHTTPServer", Recorded)
    thread = threading.Thread(
        target=dashboard_command._serve, args=(0, False), daemon=True
    )
    thread.start()
    assert ready.wait(10)
    yield started[0].server_address[1]
    started[0].shutdown()
    thread.join(10)


def _get(port, host, path="/"):
    """One raw request; `host=None` sends no Host header at all."""
    header = "" if host is None else f"Host: {host}\r\n"
    request = f"GET {path} HTTP/1.0\r\n{header}\r\n"
    with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
        conn.sendall(request.encode("latin-1"))
        reply = b"".join(iter(lambda: conn.recv(65536), b""))
    head, _, body = reply.decode("utf-8").partition("\r\n\r\n")
    return int(head.split()[1]), head, body


@pytest.mark.parametrize("host", [
    None, "127.0.0.1", "127.0.0.1:8787", "localhost:9999", "LocalHost.:80",
    "127.0.0.1.", "[::1]", "[::1]:12345",
])
def test_serve_answers_this_machines_names_on_any_port(live_port, host):
    status, head, body = _get(live_port, host)
    assert status == 200 and "var DATA=" in body
    assert "X-Content-Type-Options: nosniff" in head
    assert "Referrer-Policy: no-referrer" in head


@pytest.mark.parametrize("host", [
    "evil.example", "evil.example:8787", "localhost.evil.example",
    "127.0.0.1.evil.example", "evil.example@localhost", "0.0.0.0:8787",
    "[::2]", "::1", "localhost:80:evil.example", "",
])
@pytest.mark.parametrize("path", ["/", "/p0.html"])
def test_serve_refuses_any_other_host(live_port, host, path):
    status, head, body = _get(live_port, host, path)
    assert status == 403
    assert "text/plain" in head
    assert "only answers to" in body
    assert "alpha" not in body


def test_served_project_page_uses_the_packaged_chart_library(
    live_port, tmp_path, monkeypatch
):
    from projectmem.commands import visualize

    fake = tmp_path / "d3.v7.min.js"
    fake.write_text('var fake="</body>";', encoding="utf-8")
    monkeypatch.setattr(visualize, "D3_ASSET", fake)

    status, _, body = _get(live_port, "localhost", "/p0.html")

    assert status == 200
    assert '<script>\nvar fake="</body>";\n</script>' in body
    assert "d3js.org/d3" not in body
    assert body.rindex("All projects") < body.rindex("</body>")
