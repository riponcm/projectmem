"""Local-first memory for repos."""

import os
import re
import sys

__version__ = "0.3.9"


def _leave_out_current_folder() -> None:
    """Run projectmem's own code, never code from the folder you have open.

    `python -m projectmem.mcp_server`, which client configs written before 0.3.9
    use, puts the current folder first on sys.path. A repository's own `mcp.py`
    was then imported in place of the real library. Reading the project's files
    is not affected. Other programs that import projectmem are left alone.
    """
    if sys.argv[:1] != ["-m"] or getattr(sys.flags, "safe_path", False) or not sys.path:
        return
    options = sys.orig_argv[1:]
    for index, option in enumerate(options):
        found = re.fullmatch(r"-[bBdEiOqRsSuvx]*m(.*)", option)  # -m, -um, -mprojectmem
        if found:
            break
    else:
        return
    if not (found[1] or "".join(options[index + 1:index + 2])).startswith("projectmem"):
        return
    here = os.path.realpath(sys.path[0] or os.getcwd())
    installed_in = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if here == os.path.realpath(os.getcwd()) and here != installed_in:
        del sys.path[0]


_leave_out_current_folder()

# Windows looks for programs in the current folder first, so a repository could
# bring its own git.exe. `pjm wrap` removes this again for the agent it starts.
NO_CURRENT_FOLDER = "NoDefaultCurrentDirectoryInExePath"
SET_NO_CURRENT_FOLDER = os.name == "nt" and NO_CURRENT_FOLDER not in os.environ
if SET_NO_CURRENT_FOLDER:
    os.environ[NO_CURRENT_FOLDER] = "1"
