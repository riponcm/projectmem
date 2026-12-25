"""Shared project ignore rules for the watcher, structure and precheck.

Git supplies exact ignore semantics for untracked paths. Without Git, the
root .gitignore uses a deliberately limited matcher (see IgnoreRules).
The built-in obj directory rule is independent of Git.
"""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import warnings
from pathlib import Path


def relative_name(path: str, windows: bool = False) -> str | None:
    """Accept only project-relative names, without traversal."""
    name = path.replace("\\", "/") if windows else path
    if not name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return None
    parts = name.rstrip("/").split("/")
    if any(p in ("", "..") for p in parts) or "\0" in name:
        return None
    clean = "/".join(p for p in parts if p != ".")
    return clean or None


def _match(pattern: str, path: str, directory: bool, windows: bool) -> bool:
    """Root-relative glob, or segment glob; also match directory ancestors.

    The fallback is not a full gitignore parser: slash globs use fnmatch,
    and nested ignore files, escaped spaces and Git-specific ** semantics
    are not reproduced. The native Git backend handles those cases.
    """
    directory_only = pattern.endswith("/")
    anchored = pattern.startswith("/")
    pattern = pattern.strip("/")
    if not pattern:
        return False
    if windows:
        pattern, path = pattern.casefold(), path.casefold()
    parts = path.split("/")
    for i in range(1, len(parts) + 1):
        is_dir = i < len(parts) or directory
        if directory_only and not is_dir:
            continue
        candidate = "/".join(parts[:i]) if anchored or "/" in pattern else parts[i - 1]
        if fnmatch.fnmatchcase(candidate, pattern):
            return True
    return False


class IgnoreRules:
    """Shared rules; Git checks accept batches without caching path results."""

    def __init__(self, root: Path, *, windows: bool | None = None):
        self.root = root.resolve()
        self.windows = os.name == "nt" if windows is None else windows
        self.patterns = self._patterns()
        self.git = False
        try:
            result = self._git(["rev-parse", "--is-inside-work-tree"])
            self.git = result.returncode == 0 and result.stdout.strip() == b"true"
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _git(self, args: list[str], data: bytes | None = None):
        return subprocess.run(["git", *args], cwd=self.root, input=data,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=5, check=False,
                              **({"stdin": subprocess.DEVNULL} if data is None else {}))

    def _patterns(self) -> list[str]:
        try:
            return [line.rstrip() for line in (self.root / ".gitignore")
                    .read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.startswith("#")]
        except FileNotFoundError:
            return []
        except (OSError, UnicodeError) as exc:
            warnings.warn(f"projectmem: cannot read .gitignore: {exc}", RuntimeWarning)
            return []

    def tracked_directories(self) -> set[str] | None:
        """Avoid pruning a Git-ignored directory containing tracked files.

        None means tracking could not be determined; then do not prune on
        native Git rules alone. The built-in obj rule still applies.
        """
        if not self.git:
            return set()
        try:
            result = self._git(["ls-files", "-z", "--", "."])
            if result.returncode != 0:
                return None
            dirs = set()
            for raw in result.stdout.split(b"\0"):
                name = os.fsdecode(raw)
                parts = name.split("/")
                dirs.update("/".join(parts[:i]) for i in range(1, len(parts)))
            return dirs
        except (OSError, subprocess.TimeoutExpired):
            return None

    def ignored(self, paths: list[str], *, directories: set[str] | None = None,
                tracked_dirs: set[str] | None = None) -> set[str]:
        """Return original names to exclude. Outside/invalid paths are not matched."""
        dirs = directories or set()
        names = {p: relative_name(p, self.windows) for p in paths}
        result = set()
        pending = {}
        for original, name in names.items():
            if name is None:
                continue
            is_dir = original in dirs
            parts = name.split("/")
            if any(p.casefold() == "obj" for p in (parts if is_dir else parts[:-1])):
                result.add(original)
            else:
                pending[original] = name + ("/" if is_dir else "")
        if not pending:
            return result
        if self.git:
            try:
                data = b"".join(os.fsencode(p) + b"\0" for p in pending.values())
                checked = self._git(["check-ignore", "--stdin", "-z"], data)
                if checked.returncode not in (0, 1):
                    raise RuntimeError("git check-ignore failed")
                ignored = set(checked.stdout.split(b"\0")) - {b""}
                for original, name in pending.items():
                    if os.fsencode(name) not in ignored:
                        continue
                    if original in dirs and (tracked_dirs is None or
                            name.rstrip("/") in tracked_dirs):
                        continue
                    result.add(original)
                return result
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                # Fail open on unexpected Git failure; do not hide tracked files.
                warnings.warn(f"projectmem: {exc}; skipping Git ignore rules", RuntimeWarning)
                return result
        for original, name in pending.items():
            matched = False
            for pattern in self.patterns:
                negated = pattern.startswith("!")
                rule = pattern[1:] if negated else pattern
                if rule.startswith((r"\!", r"\#")):
                    rule = rule[1:]
                if _match(rule, name.rstrip("/"), original in dirs, self.windows):
                    matched = not negated
            if matched:
                result.add(original)
        return result
