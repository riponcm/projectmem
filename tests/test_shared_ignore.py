"""Issue #27: shared ignore rules and the Visual Studio build tree."""
import shutil
import subprocess

import pytest

from projectmem.commands.precheck import _analyze_files
from projectmem.commands.watch import _should_ignore
from projectmem.ignore import IgnoreRules
from projectmem.models import Event
from projectmem.structure import build_structure


def write(root, name, contents="x = 1\n"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    return path


def git(root, *args):
    if shutil.which("git") is None:
        pytest.skip("Git executable required")
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def test_visual_studio_shared_policy(tmp_path):
    git(tmp_path, "init", "-q")
    write(tmp_path, ".gitignore", "[Bb]in/\n[Oo]bj/\n")
    noise = ["client/Bin/generated.json", "client/obj/a.json", "bin/a.py"]
    for name in noise + ["src/main.py", "binary/main.py"]:
        write(tmp_path, name)
    rules = IgnoreRules(tmp_path)
    assert rules.git
    assert rules.ignored(noise + ["src/main.py", "binary/main.py"]) == set(noise)
    assert all(_should_ignore(tmp_path / n, tmp_path, rules) for n in noise)
    files = set(build_structure(tmp_path)["files"])
    assert files == {"src/main.py", "binary/main.py"}


def test_windows_fallback_brackets_and_segments(tmp_path, monkeypatch):
    write(tmp_path, ".gitignore", "[Bb]in/\n[Oo]bj/\n")
    def unavailable(*args):
        raise FileNotFoundError("git")
    monkeypatch.setattr(IgnoreRules, "_git", unavailable)
    rules = IgnoreRules(tmp_path, windows=True)
    assert not rules.git
    paths = [r"client\BIN\generated.json", r"client\Obj\a.json", r"binary\main.py"]
    assert rules.ignored(paths) == set(paths[:2])


def test_default_obj_without_git(tmp_path):
    rules = IgnoreRules(tmp_path)
    rules.git = False
    paths = ["a/packages/lib.py", "client/out/a.py", "a/Obj/a.py", "bin/tool.py", "obj.py", "obj"]
    assert rules.ignored(paths) == {paths[2]}


def test_git_keeps_tracked_bin_even_with_ignored_directory(tmp_path):
    git(tmp_path, "init", "-q")
    write(tmp_path, "bin/tool.py")
    git(tmp_path, "add", "bin/tool.py")
    write(tmp_path, ".gitignore", "bin/\n")
    write(tmp_path, "bin/noise.json")
    rules = IgnoreRules(tmp_path)
    assert rules.ignored(["bin/tool.py", "bin/noise.json"]) == {"bin/noise.json"}
    assert "bin/tool.py" in build_structure(tmp_path)["files"]
    assert "bin/noise.json" not in build_structure(tmp_path)["files"]


def test_native_nested_negation_and_spaces(tmp_path):
    git(tmp_path, "init", "-q")
    write(tmp_path, "src/.gitignore", "*.log\n!keep.log\nwith space.py\n")
    rules = IgnoreRules(tmp_path)
    paths = ["src/a.log", "src/keep.log", "src/with space.py", "a.log"]
    assert rules.ignored(paths) == {paths[0], paths[2]}


def test_precheck_uses_shared_rules(tmp_path):
    write(tmp_path, ".gitignore", "generated/\n")
    write(tmp_path, "generated/file.py")
    event = Event(type="attempt", issue_id="0001", outcome="failed", summary="bad fix", location="generated/file.py")
    issue = Event(type="issue", issue_id="0001", summary="bug", location="generated/file.py")
    assert _analyze_files(["generated/file.py"], [issue, event], root=tmp_path) == []
    write(tmp_path, ".gitignore", "")
    assert _analyze_files(["generated/file.py"], [issue, event], root=tmp_path)


def test_unexpected_git_failure_is_not_silent(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    write(tmp_path, ".gitignore", "bin/\n")
    rules = IgnoreRules(tmp_path)
    def fail(*args):
        raise OSError("simulated")
    monkeypatch.setattr(rules, "_git", fail)
    with pytest.warns(RuntimeWarning, match="skipping Git"):
        assert rules.ignored(["bin/tool.py", "obj/generated.py"]) == {"obj/generated.py"}


def test_watcher_batch_preserves_events_and_checks_distinct_paths_once(tmp_path):
    from unittest.mock import Mock
    from projectmem.commands.watch import _eligible_changes

    names = ["src/a.py", "bin/a.py", "src/a.py", "node_modules/a.py", "src/b.py"]
    events = [(str(tmp_path / name), float(i)) for i, name in enumerate(names)]
    rules = Mock()
    rules.ignored.return_value = {"bin/a.py"}
    assert _eligible_changes(events, tmp_path, rules) == [events[0], events[2], events[4]]
    rules.ignored.assert_called_once_with(["src/a.py", "bin/a.py", "src/b.py"])


def test_watcher_batch_native_git_matches_individual_and_refreshes(tmp_path):
    from projectmem.commands.watch import _eligible_changes

    git(tmp_path, "init", "-q")
    write(tmp_path, ".gitignore", "bin/\n")
    rules = IgnoreRules(tmp_path)
    names = ["src/a.py", "bin/a.py", "src/a.py", "obj/a.py", "bin/b.py"]
    events = [(str(tmp_path / name), float(i)) for i, name in enumerate(names)]
    assert _eligible_changes(events, tmp_path, rules) == [
        event for event in events if not _should_ignore(tmp_path / event[0], tmp_path, rules)]
    write(tmp_path, ".gitignore", "src/\n")
    assert _eligible_changes(events, tmp_path, rules) == [events[1], events[4]]


def test_watcher_dispatch_bounds_batches_and_filters_event_types(tmp_path, monkeypatch):
    import queue
    from unittest.mock import Mock
    from watchdog.events import (DirModifiedEvent, FileCreatedEvent,
                                 FileDeletedEvent, FileModifiedEvent)
    from projectmem.commands import watch

    monkeypatch.setattr(watch, "IGNORE_BATCH_SIZE", 4)
    monkeypatch.setattr(watch, "IGNORE_BATCH_SECONDS", 1)
    stamps = iter([10.0, 11.0, 12.0])
    monkeypatch.setattr(watch.time, "time", lambda: next(stamps))
    events = queue.Queue()
    stop = object()
    path = str(tmp_path / "a.py")
    for event in [FileCreatedEvent(path), DirModifiedEvent(str(tmp_path)),
                  FileModifiedEvent(path), FileDeletedEvent(path), FileModifiedEvent(path)]:
        events.put((event, None))
    events.put(stop)
    rules = Mock()
    rules.ignored.return_value = set()
    change = Mock()
    watch._dispatch_changes(events, stop, tmp_path, rules, change)
    assert events.qsize() == 2
    assert events.unfinished_tasks == 2
    assert [call.args for call in change.call_args_list] == [(path, 10.0), (path, 11.0)]
    watch._dispatch_changes(events, stop, tmp_path, rules, change)
    assert events.empty() and events.unfinished_tasks == 0
    assert change.call_args.args == (path, 12.0)
    assert rules.ignored.call_count == 2


def test_watcher_dispatch_idle_batch_and_cheap_exclusions(tmp_path, monkeypatch):
    import queue
    from unittest.mock import Mock
    from watchdog.events import FileModifiedEvent
    from projectmem.commands import watch

    monkeypatch.setattr(watch, "IGNORE_BATCH_SECONDS", 0.001)
    events = queue.Queue()
    events.put((FileModifiedEvent(str(tmp_path / "node_modules/a.py")), None))
    rules = Mock()
    change = Mock()
    watch._dispatch_changes(events, object(), tmp_path, rules, change)
    assert events.unfinished_tasks == 0
    rules.ignored.assert_not_called()
    change.assert_not_called()
