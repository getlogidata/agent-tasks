# Agent Tasks

**English** | [Tiếng Việt](README.vi.md)

An MCP server that manages tasks for Claude Code: plan → tasks (dependencies, subtasks, scope) → run in parallel → mandatory progress updates → dashboard.
Shared across **many projects**, with one DB and one dashboard per machine.

| Component | File |
|---|---|
| Core + SQLite (WAL) | `agent_tasks/core.py` |
| MCP over stdio (14 tools) | `agent_tasks/server.py` |
| Hooks that enforce the workflow | `agent_tasks/hooks.py` |
| Dashboard: Overview tab (KPIs, status breakdown, burn-up, tasks done per day, by plan/project, needs a decision, longest running) + Task board tab | `agent_tasks/dashboard.py` + `dashboard.html` |
| Workflow skill | `skill/agent-tasks/SKILL.md` |
| Install + project management | `install.py` |

Data lives per user, separate from the code (the code can sit anywhere):

| | Default | Override with environment variable |
|---|---|---|
| Config | `~/.config/agent_tasks/config.json` | `AGENT_TASKS_CONFIG` |
| DB + dashboard log | `~/.local/share/agent_tasks/` | `AGENT_TASKS_DATA` (or `AGENT_TASKS_DB` for the DB file only) |

The DB is **not** in the source tree, so `git pull`, `git clean` or a fresh clone never loses data, and it can't be committed by mistake.
To move the DB, add `"db": "/path/to/tasks.db"` to `config.json` (the MCP server, hooks and dashboard all read it). Avoid the
environment variable for this: it must be set for all 3 processes, and missing one means writing to 2 DBs. Close every Claude session and copy the old `tasks.db` over before switching.
Each machine has its own DB; nothing syncs between machines.

## Installation (same on every machine)

**Requirements:** Claude Code CLI (`claude`), [uv](https://docs.astral.sh/uv/), Python ≥ 3.11 — on macOS, Linux or Windows.
Hooks run on a fixed system Python (standard library only): `install.py` uses the Python that runs it, otherwise searches `PATH`;
set `AGENT_TASKS_PYTHON` to pick one explicitly. On Windows use `python` instead of `python3` in the commands below.

```bash
# 1. Put the code in a fixed location (clone this repo)
cd /path/to/agent-tasks

# 2. One-time install for the user: uv sync + user-scope MCP + 6 hooks (~/.claude/settings.json, backed up) + skill + permission
python3 install.py

# 3. Enable projects (pick one or combine)
python3 install.py add ~/code/project-a                 # a) register in this machine's config
python3 install.py add ~/code/project-b --marker        # b) create .agent_tasks.json in the repo → commit it for the team
python3 install.py all on                               # c) enable for EVERY git repo

# 4. Verify
python3 install.py list
python3 install.py check ~/code/project-a/src           # which project this folder belongs to
claude mcp get agent_tasks                       # Status: ✔ Connected
```

5. Open a **new Claude session** in the project → it starts with an `[agent_tasks] Project "<name>"…` block, and the dashboard starts automatically at
   http://127.0.0.1:8765.

### Install with Claude Code

On a new machine, open Claude Code in this repo and paste:

> Install agent-tasks following README.md: run `python3 install.py` (on Windows `python install.py`), fix any missing
> requirement it reports, then enable it for `<path to my project>` with `install.py add`, and verify with
> `install.py list` and `claude mcp get agent_tasks`.

Then open a **new** Claude session in that project (hooks load at session start). Things `install.py` handles on its own:

- Finds a Python ≥ 3.11 for the hooks; quotes every path, so folders with spaces work.
- Windows without Developer Mode can't create symlinks → the skill is copied instead (re-run `install.py` after editing it).
- `uv sync` fails with an SSL error behind a corporate proxy → retries with `--native-tls` (system certificate store) and registers the MCP server with the same flag.

### How a project is detected

From the Claude session's working directory, in order of priority:

1. The nearest `.agent_tasks.json` walking up parent folders: `{"name": "...", "strict": true}`; `{"enabled": false}` **disables** it (even under `all on`).
2. `projects` in the config (longest matching path wins; subfolders such as `repo/code/apps/de` are allowed).
3. `all_git_repos: true` → the git repo root; worktrees resolve to the main repo, so they share the project name.

Outside those projects the hooks stay silent; MCP tools still work but nothing is enforced.

### `config.json` options

| Key | Meaning |
|---|---|
| `projects` | `[{name, path, strict?}]` — edit with `install.py add/remove` |
| `all_git_repos` | enable for every git repo |
| `strict` | default `false`; `true` = also block stopping when files were edited without a task attached |
| `stale_minutes` | an in_progress task with no update for this many minutes is flagged "silent" (default 30) |
| `dashboard_port` | default 8765 |

### What the hooks do

SessionStart (loads the rules + the project's task state, starts the dashboard) · UserPromptSubmit (reminds about held tasks) ·
PostToolUse (links task ↔ session) · Stop/SubagentStop (blocks stopping while an in_progress task wasn't updated this turn) ·
SessionEnd (unfinished tasks → paused).

### Notes

- Moved the code folder? Re-run `install.py` (hook/MCP/skill paths are absolute). Editing the code needs no reinstall.
- The DB is per machine. To move machines, copy `~/.local/share/agent_tasks/tasks.db` while no Claude session is running.
- Many projects share one DB/dashboard; plans and tasks carry the project name (`repo`) for filtering.
- Uninstall: `python3 install.py uninstall` (keeps config + DB). Drop one project: `install.py remove <path>` or delete `.agent_tasks.json`.
- Run the dashboard manually: `uv run --project . agent-tasks-dashboard`.
