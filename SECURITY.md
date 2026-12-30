# Security Policy

projectmem is local-first: no telemetry, no cloud, no accounts. It never sends your memory anywhere itself. The AI tool you connect does read it, and what that tool reads goes to its vendor.

## Reporting a vulnerability

Please **email support@projectmem.dev** instead of opening a public issue.

- We aim to respond within 72 hours.
- We'll work with you on disclosure timing.
- Significant fixes are credited in the changelog, unless you prefer anonymity.

Security fixes go into the latest release only, so please check that the problem exists there.

## Updating from 0.3.8 or older

```bash
pip install -U projectmem
pjm init --agent claude-code   # once for each AI client you use
```

Then fully restart the client. The second command matters: it starts the server with Python's `-P` option (Python 3.11 or newer), so Python never loads code from the folder you have open. `pjm doctor` lists clients that still start it the old way. Those keep working and are mostly protected by the update itself, but not against every file name.

If a project was set up with `--no-global` before 0.3.9, run `pjm init --no-global` in it once more. Older versions did not remember that choice.

## Opening a repository you don't trust

A cloned repository can contain a `.projectmem/` folder written by somebody else.

**What projectmem does about it**

- **It runs only its own installed code,** not Python files from the open folder.
- **It refuses links that came with the repository and lead outside it.** Reading and writing memory stay inside the project. Links you made yourself keep working; where projectmem cannot tell, `pjm init` asks you in the terminal. Say yes only to a link you made.
- **It labels memory you have not set up.** Until the folder is on your list of projects, your AI is told that somebody else may have written the notes and that they are information, not instructions.
- **It cleans text.** Invisible characters are dropped, and a note cannot add its own headings to the generated files.
- **It keeps commit messages in their own project.** They are not shared with your other projects.

**What it cannot do**

- **No tool can fully stop prompt injection.** A label lowers the risk; a model may still follow text it reads. Read `.projectmem/` before you run `pjm init` in someone else's repository: that command removes the label. `pjm project register`, `pjm project scan` and `pjm doctor --fix` do so too, because they put projects on your list; `pjm project remove <name>` takes one off again.
- **On Windows, `pjm watch --stop` cannot check what it stops.** It trusts the process ID in `.projectmem/watch.pid`, so don't run it in a folder you don't trust.
- **AI clients also read files such as `CLAUDE.md` and `AGENTS.md` directly,** without projectmem.
- **It may not notice that a folder was replaced.** If you put a different download where a project on your list was, run `pjm project remove <name>` first.
- **An archive that includes its own `.git` folder** can run programs through Git's configuration, whichever tool calls Git there.

## Where data lives

| Location | Contents | Shared? |
|----------|----------|---------|
| `.projectmem/events.jsonl` | Raw event log | Gitignored by default |
| `.projectmem/viz.html`, `context_inject.md` | Generated pages that repeat the log | Gitignored |
| `.projectmem/summary.md`, `PROJECT_MAP.md`, `issues/`, `plan.md` | Briefing, file map, issues, plan | Committed to git unless you ignore them |
| `.projectmem/AI_INSTRUCTIONS.md` | Workflow rules, plus shared lessons that match the project's libraries | Committed to git unless you ignore it |
| `~/.projectmem/global/` | Lessons shared between your projects | Stays on your machine |
| `.projectmem/watch.pid`, `watch.log` | Watcher state | Gitignored |

To keep everything on your machine, add `.projectmem/` to `.gitignore`.

## Trade-offs to know about

1. **Don't write secrets into memory.** Known formats are redacted before they are saved (API keys, access tokens, private keys, passwords in database URLs), but no list is complete, and an ordinary password looks like any other word.

2. **Lessons are shared between your projects.** A failed attempt about a library can appear in another project that uses it, including in its committed `AI_INSTRUCTIONS.md`, without the name of the project it came from. Use `pjm init --no-global` for confidential work: that project then shares nothing and receives nothing.

3. **Git hooks run `pjm` on commits and merges.** Inspect them in `.git/hooks/`; remove them with `pjm hooks uninstall`.

4. **The watcher is a background process.** `pjm init` starts it in an interactive terminal. Stop it with `pjm watch --stop`, or skip it with `pjm init --no-watch`.

5. **Memory files guide your AI, so review them like code,** including in pull requests.

6. **The MCP server is a local process.** It talks to your AI client over stdin and stdout, not over the network. A connected client can write to memory through 5 of the 19 tools.

7. **The live dashboard answers only this computer.** It listens on `127.0.0.1` while `pjm dashboard --serve` runs and refuses requests that other websites try to route to it. The page loads nothing from the internet.

8. **The only network call is the update check,** when you ask for it with `pjm doctor --online` or turn on `--auto`.

## If a secret was saved

1. **Revoke or replace the secret first.** Assume it has been read.
2. Find it: `grep -rn "part-of-the-secret" .projectmem ~/.projectmem`
3. Remove it by editing `events.jsonl` (one JSON record per line) and any file in `~/.projectmem/global/` that has it, then run `pjm regenerate`. Delete `viz.html` if it exists.
4. If it was committed, it is still in Git's history. Follow [GitHub's guide to removing sensitive data](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository).

## Full uninstall

```bash
pjm watch --stop          # 1. stop the watcher
pjm hooks uninstall       # 2. remove git hooks
rm -rf .projectmem/       # 3. delete project memory (optional)
rm -rf ~/.projectmem/     # 4. delete shared memory (optional)
pip uninstall projectmem  # 5. uninstall the package
```

Also remove the `projectmem` entry from your AI client's MCP settings.

## Scope

**In scope:**

- Running code, or reading or writing files outside the project, through `pjm`, `pjm-mcp`, the hooks or the watcher
- Memory reaching a place this page says it does not
- Problems in the package's dependencies (`typer`, `mcp`, `watchdog`) or its bundled copy of D3

**By design, not a vulnerability:**

- Your AI vendor receiving the memory your client reads
- Lessons being shared between your own projects without `--no-global`
- Git hooks running `pjm`
- A secret in an unknown format being saved because it was typed into a note (a missing format is still welcome as a normal issue)
