# Agent Tasks

**English** | [Tiếng Việt](README.vi.md)

An MCP server that manages tasks for Claude Code and Codex: plan → tasks (dependencies, subtasks, scope) → run in parallel → mandatory progress updates → dashboard.
Shared across **many projects**, with one DB and one dashboard per machine.

**Everything runs entirely on your own machine.** Tasks live in a local SQLite file, the dashboard listens only on
`127.0.0.1`, and nothing is sent to any server: no account, no cloud, no telemetry. The network is only needed to
install (clone the repo, download dependencies).

![Overview tab](docs/images/overview-en.png)

![Task board with the task detail drawer](docs/images/board-en.png)

![Map view: dependency chains laid out by wave, with chains that cross plans grouped at the top](docs/images/map-en.png)

![Gantt view: each task on a real timeline, Now line, due dates, tasks not started yet as dashed boxes](docs/images/gantt-en.png)

| Component | File |
|---|---|
| Core + SQLite (WAL) | `agent_tasks/core.py` |
| MCP over stdio (29 tools) | `agent_tasks/server.py` |
| Hooks that enforce the workflow | `agent_tasks/hooks.py` |
| Dashboard: Overview (today's to-do, what needs a decision, KPIs, burn-up by time range), Task board as Columns / Map / Gantt, Log; EN · VI | `agent_tasks/dashboard.py` + `dashboard.html` |
| Workflow skill | `skill/agent-tasks/SKILL.md` |
| Install + project management | `install.py` |

Data lives per user, separate from the code (the code can sit anywhere):

| | Default | Override with environment variable |
|---|---|---|
| Config | `~/.config/agent_tasks/config.json` | `AGENT_TASKS_CONFIG` |
| DB + dashboard log | `~/.local/share/agent_tasks/` | `AGENT_TASKS_DATA` (or `AGENT_TASKS_DB` for the DB file only) |

## How to use

After installing, just talk to your agent; the skill turns these requests into tool calls.
To make sure the agent follows the workflow, start the request with the skill: `/agent-tasks <request>`.

| You want to | Say to Claude Code / Codex |
|---|---|
| Enable a project | `Add project /path/to/project-repo/ to agent-tasks` or `Add @project-repo/ to agent-tasks` |
| Turn a plan into tasks | `Break docs/plan/feature-x.md into tasks with agent-tasks` (or describe the work) |
| Start the next piece of work | `Do the next task` · `Do T12` |
| Run tasks in parallel | `Run the ready tasks in parallel with subagents` |
| See dashboard | `Open the dashboard` · `Report progress on P3` |
| Pick up later | In a new session: `Continue P3` |
| Change many tasks at once | `Move the due date of all P3 tasks to Friday` |
| Review a plan that has run for a while | `Replan P5` · `Review all plans` · `Clean up plans` |

While a task is in progress, the agent must post progress and finish it (`done` / `blocked` / `paused`) before ending its turn.
In Claude Code the hooks enforce this. On the dashboard you can follow everything live, open **ⓘ** for a plan's goal and
context, set start and due dates, and mark tasks blocked or done. Tasks for you (assignee `human`) are never picked up by an agent.

## Installation

### Claude Code

Copy this prompt and paste it into Claude Code:

```text
Install https://github.com/getlogidata/agent-tasks
```

### Codex

Copy this prompt and paste it into Codex:

```text
Install https://github.com/getlogidata/agent-tasks for Codex
```

On Codex you get the MCP server and the skill, **without hooks**: the dashboard doesn't start on its own (see
[Opening the dashboard](#opening-the-dashboard)) and nothing blocks a turn from ending with a task left un-updated. Codex sessions still show up in the Log tab
("Agent sessions (24h)", tagged Codex): the MCP server records them itself, and when Codex closes, tasks the session
still holds go to `paused`.

### Opening the dashboard

- In Claude Code or Codex, just say **"open the dashboard"** → the `dashboard_open` tool starts it if needed, opens the browser and returns the link.
- From a terminal: `python3 install.py dashboard` (same thing, run from the repo folder).
  Stop / restart: `python3 install.py dashboard stop` / `restart` (only stops it if the port really is the agent_tasks dashboard).
- In Claude Code it also starts by itself with every session, at http://127.0.0.1:8765 (port set by `dashboard_port`).

### Steps for the agent doing the install

**Requirements:** `git`, [uv](https://docs.astral.sh/uv/), Python ≥ 3.11, and the `claude` or `codex` CLI. macOS, Linux and Windows
(on Windows, use `python` instead of `python3` below).

1. Clone the repo to a fixed location, e.g. `~/agent-tasks` (if it's already cloned, `git pull`). Hook, MCP and skill paths are absolute, so don't install from a temp folder.
2. Install for the user:
   - Claude Code: `python3 install.py` → user-scope MCP + 6 hooks in `~/.claude/settings.json` (backed up) + skill + permission.
   - Codex: `python3 install.py codex` → MCP in `~/.codex/config.toml` + skill in `~/.codex/skills`.
3. Ask the user which projects to enable, then:
   ```bash
   python3 install.py add ~/code/project-a            # register in this machine's config
   python3 install.py add ~/code/project-b --marker   # or create .agent_tasks.json in the repo → commit it for the team
   python3 install.py all on                          # or enable for EVERY git repo
   ```
4. Verify: `python3 install.py list`, then `claude mcp get agent_tasks` (Status: ✔ Connected) or `codex mcp list`.
5. Tell the user to open a **new session** in the project. In Claude Code it starts with an `[agent_tasks] Project "<name>"…`
   block and the dashboard comes up at http://127.0.0.1:8765.

`install.py` handles on its own: finding a Python ≥ 3.11 for the hooks (or `AGENT_TASKS_PYTHON`), paths with spaces,
copying the skill when Windows can't create symlinks (re-run `install.py` after editing the skill), and retrying
`uv sync` with `--native-tls` behind an SSL-intercepting proxy. Uninstall: `install.py uninstall` / `install.py codex uninstall`.

### Updating

After the repo changes on GitHub, do this once on each machine. Paste into Claude Code or Codex:

```text
update version agent-tasks
```

It calls the `upgrade_software` tool. ("update task…" means updating a task's status, which is different.)
Without Claude/Codex, or on a version older than that tool, run in the repo folder:

```bash
python3 install.py update
```

Either way it does `git pull --ff-only`, re-installs whatever is already installed (Claude Code and/or Codex) using the freshly pulled
`install.py`, and restarts the dashboard if it was running. Then open a **new session** so the MCP server loads the new code.
If the pull fails (local edits in the repo or a diverged branch), sort out git first and run it again.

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
| `review_stale_days` | `plan_review` treats a plan / blocked task with no events for this many days as dormant / stuck (default 7) |
| `review_after_days` | remind to replan a plan not reviewed for this many days; a reviewed plan's findings stay hidden this long (default 7; `0` = no reminders) |
| `context_hint` | default `true`; `false` = never suggest clearing a heavy session |
| `context_hint_soft` | from this many tokens, suggest it after a task when at least 2 agent tasks are ready or the next one is in another plan (default 150000) |
| `context_hint_hard` | above this, suggest it when any agent task is ready (default 200000) |
| `context_hint_idle` | above this, suggest it when you come back after the prompt cache expired (default 100000) |
| `dashboard_port` | default 8765 |
| `db` | DB file path (default `~/.local/share/agent_tasks/tasks.db`) |

### What the hooks do

SessionStart (loads the rules + the project's task state + plans due for a replan, starts the dashboard) · UserPromptSubmit (reminds about held tasks; heavy session with an expired cache) ·
PostToolUse (links task ↔ session, autopilot run ↔ session; heavy session after a task) · Stop/SubagentStop (blocks stopping while an in_progress task wasn't updated this turn; in **autopilot** it also blocks stopping while the plan still has ready agent tasks) ·
SessionEnd (unfinished tasks → paused).

### Heavy session hint

Every call in a long session re-reads its whole context, so the cheapest moment to start fresh is right after a task: progress
is already in the DB, and a new session picks up the next task. When a task finishes (or autopilot stops) in a heavy session,
the hook tells the agent to suggest `/clear` or a new session, with a line to paste such as "continue T13 of plan P5". It only
suggests; you decide. It reads the context size from the end of the session transcript, speaks once and again only after
another 50k tokens, and stays silent in autopilot, in subagents, and while the session still holds an in_progress task.
Claude Code only; on Codex the skill carries the same advice.

### Autopilot (run continuously)

Tell the agent "run plan P3 continuously" (plus what it may do without asking, e.g. "commit + push OK, no deploy").
It calls `autopilot(action="start", plan_id, allow)` and works through every ready agent task without pausing between tasks;
a blocked task is marked `blocked` and it moves on. It stops only where a human is needed — no agent task left, an
irreversible/outward action outside `allow`, a decision, or a login/manual step — and calls `autopilot(action="stop", reason)`.
The Stop hook enforces this; `autopilot(action="status")` lists active runs. Codex (no hooks) relies only on the `autopilot`
hint returned by `task_finish`.

### Replan

Plans that run for weeks drift: new tasks appear, context goes stale, tasks sit blocked or paused. Say "replan P5"
(or "review all plans"). The agent:

1. calls `plan_review` (read-only) → findings ranked by impact (how many open tasks wait on it, across plans):
   plans with nothing left open, tasks stuck for days and what is stuck behind them, overdue work, plans that overlap or
   were superseded by a newer plan, dormant plans, stale context, priority drift, tasks worth splitting;
2. re-reads the plan's source/docs and git history to refresh the context;
3. proposes changes and **waits for you to decide**;
4. applies what you approved in one `task_batch(atomic=true, replan={plan_id, rationale})` — with structural ops
   `split` (one task → parts; work that can go ahead is separated from the part that waits), `merge` (duplicates),
   `move` (to another plan) and `supersede` (an old plan replaced by a new one) — which records a replan history
   (before/after of every task) shown in the plan drawer.

Waiting is modelled explicitly instead of leaving tasks `paused` forever: a task blocked on a client gets
`blocked_on="external"` + `follow_up="+3d"` (silent until the follow-up date, then raised in *Needs attention*), and
a "check again tomorrow" task gets `wake="+1d"` (back in the queue on time). A plan put on hold gets `status="on_hold"`.
The dashboard's plan drawer has a **Review plan** button with the same findings.

### Notes

- Tests: `python -m unittest discover -s tests` (standard library, temporary SQLite DBs).
- Moved the code folder? Re-run `install.py` (hook/MCP/skill paths are absolute). Editing the code needs no reinstall.
- The DB is per machine. To move machines, copy `~/.local/share/agent_tasks/tasks.db` while no Claude session is running.
- Many projects share one DB/dashboard; plans and tasks carry the project name (`repo`) for filtering.
- Manage projects over MCP: `project_list`, `project_add` (name a folder; `marker=true` writes `.agent_tasks.json`), `project_rename` (renames existing plans/tasks + config/marker; `merge=true` to merge), `plan_update(repo=…)` moves one plan to another project; `project_info` / `project_update` (description, `add_path` / `remove_path` — a project can have several paths) / `project_install` (declare paths + reinstall hooks/MCP when missing; a repo that disables hooks/MCP itself is only reported); `system_info` = version, MCP, hooks, DB, config.
- Dashboard: ⚙ (left of EN/VI) opens the System panel, its dot shows health; ⓘ next to a project name opens the project drawer (description, paths and whether hooks/MCP apply there).
- Uninstall: `python3 install.py uninstall` (keeps config + DB). Drop one project: `install.py remove <path>` or delete `.agent_tasks.json`.
- Run the dashboard in the foreground (to debug): `uv run --project . agent-tasks-dashboard`; its log is `dashboard.log` in the data folder.
