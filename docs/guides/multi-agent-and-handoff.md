# Multi-Agent Coordination and Handoff

Flotilla coordinates multiple AI coding sessions through explicit communication graphs, role prompts, workspaces, and deterministic cross-driver handoffs.

## Session roles

Every session has one role that shapes its prompt (`prompts/`) and available board tools:

- **`worker`** (default): executes implementation, debugging, or research tasks in its working directory or worktree.
- **`manager`**: coordinates work across the sessions it manages, turns user goals into cards, inspects managed sessions' chats on demand (`session(name, ...)`), and can optionally receive redirected worker questions and permission prompts.
- **`verifier`**: focuses on independent verification and review against specs and tests.

## Communication graph (`graph.json`)

Sessions cannot message arbitrary peers. Who may speak to whom is controlled by undirected pairs stored in `graph.json` (editable from the **Graph** page or `flotilla graph`):

```bash
uv run flotilla graph                    # show current speaking pairs
uv run flotilla graph add lead worker-1  # allow lead <-> worker-1
uv run flotilla graph add lead '*'       # allow lead to talk to every non-isolated session
uv run flotilla graph rm lead worker-1   # remove a pair
```

Sessions communicate with Flotilla MCP tools:

- `tell(to, text, require_ack=false)`: FYI or explicit action request.
- `ask(to, question)`: question requiring `answer(id, text)` or `refuse(id, reason)`.
- `ack(id)` / `refuse(id, reason)`: accept or decline assignments outside a session's summary.
- `inbox()` / `messages(...)` / `peers()`: inspect open requests, visible history, and peer availability.

Open `ask` requests and `require_ack=true` tasks surface as overdue after 15 minutes without a reply. Sessions marked **Isolated** cannot send or receive peer messages regardless of wildcard (`*`) edges.

## Delegating a task

Use `delegate(prompt, driver="codex", access="read")` for a read-only check. Claude, Antigravity and Codex can run delegates. Follow progress in **Agents** and use `delegate_send` for follow-ups. Usage Left credits the provider running the delegate, even if the caller uses a different driver. Delegates at every access level must return blockers to the caller, which can use `ask_user`.

To keep new subagents on the board, leave **Delegating subagents** enabled and set **Native subagent spawning** to **Off**. **Ask** prompts on Claude and Antigravity. Codex blocks native spawning in both **Ask** and **Off** because it cannot prompt for each spawn.

## Manager policies and redirection

A `manager` session only manages peers whose graph pair has **Manages** enabled (pairs with `implementer` or another manager default to Manages off; other pairs default to on).

### Opt-in manager control policies

By default, only the human user starts, edits pairs for, or controls sessions. Under **Settings** (board-wide default) and **Session settings** (per-manager override), you can opt a manager into three separate policies (each set to `Off`, `Ask`, or `On`, with **Off** as the default):

1. **Start sessions** (`start_session` tool with driver/model/root/concurrency limits).
2. **Edit managed peers** (`set_pair` tool).
3. **Control managed sessions** (`compact_session`, `reload_session`, `stop_session`, `resume_session`, `interrupt_session`, `set_session_model_effort`, `set_session_guardrails`, `set_session_summary`, `rename_session`).

Under `Ask`, every manager request creates an approval card on the board and in Telegram before executing.

A manager can launch a worker with `start_session(..., guardrails="ask")` or change a managed worker with `set_session_guardrails(name="worker", mode="ask")`. Explicit modes must be at least as strict as the manager’s effective mode. Omit the launch setting to inherit the board default.

### Question and approval redirection

- **Redirect worker questions to manager:** when enabled (board default or per-session override), a worker with exactly one active manager sends its `ask_user` questions to that manager first as peer `ask` messages. The manager can answer each question directly or call `refuse(id, reason)` to escalate it to you.
- **Redirect worker approvals to manager:** when enabled (Off by default in Settings, overridable per worker), driver permission prompts (including Guardrails `Ask` prompts) route to the worker’s manager without paging you first. The manager replies with the chosen option label or number via `answer(id, text)` or escalates via `refuse(id, reason)`. If the manager stops, sleeps, or loses authority, routed prompts escalate to you automatically. You can override any open routed prompt directly from Chat, Questions, CLI, or Telegram.

## Workspaces, Shared Facts, and Shared Starred Files

Use **Workspaces** (`/workspaces`) to group sessions working on the same initiative. A session can belong to multiple workspaces.

Each workspace provides:

- **Chats** and **Grid:** view member sessions side by side.
- **Notes:** shared user checklists.
- **Facts (`/workspaces/<id>/facts`):** replayable **Shared Facts** (up to 2,000 characters with optional file/symbol source) readable via `workspace_facts` and writable via `add_workspace_fact`, plus **Shared Starred Files** deduplicating files starred by member sessions and linking straight into Specs.
- **Messages:** all peer messages scoped to the workspace.

## Safe compact and cross-driver handoff

### Safe compact

When a conversation approaches its context limit, open **Safe compact…** from the session `…` menu (or run `flotilla clear <name> --yes` for an empty restart, adding `--compact` on drivers that support handoff compaction):

1. Flotilla saves a full snapshot of the current conversation (listed on the session's **Overview** tab) on drivers with the `snapshots` capability (Claude Code, Antigravity, Codex).
2. On drivers with the `compact_clear` capability (Claude Code and Codex), **With handoff** (`--compact`) asks the outgoing conversation to produce a structured handoff summary (`handoff.md`), then starts a fresh conversation on the same board session seeded with that handoff. Antigravity supports snapshot + empty restart (`flotilla clear <name> --yes`), not `--compact`.
3. Session identity, folder, notes, summary, flags, workspaces, messages, and queued sends stay intact. You can also configure an automatic token threshold in Settings.

### Cross-driver handoff and Verified State Packets

Need to move a session from Claude Code to Codex, Antigravity, or OpenCode (for example when approaching a provider quota limit or wanting a second model's perspective)? Open **Handoff / Switch agent** in the session menu or run:

```bash
uv run flotilla switch-agent worker-1 --driver codex --yes
uv run flotilla switch-agent worker-1 --driver claude --model claude-opus-4-6 --effort high --yes
```

In the dialog, choose a **Target agent**. You can set a model and effort where supported and add a first message. Select **Switch agent** to submit. If the session is busy, check **Interrupt the current turn** and select **Interrupt and switch**.

Before launching the target driver, Flotilla compiles a deterministic **Verified State Packet** (`<flotilla-state-packet>`) directly from live disk, Git, and board state:

- current branch/worktree, dirty file list, and `git diff --stat`;
- open cards, open tasks, and unchecked session notes;
- starred files, workspace Shared Facts, and Shared Starred Files;
- latest stored handoff excerpt (plus a short source-chat excerpt when the source driver lacks snapshots).

You can preview or uncheck the state packet in the dialog (or pass `--no-state-packet` on the CLI). Earlier chat remains visible above a switch divider, and the session keeps its name, folder, graph pairs, notes, workspaces, and tracked runs.

## Parallel worktrees

Create an isolated Git worktree for each session from **New sessions** or with `worktree_create`. The **Worktrees** page shows uncommitted changes, commits ahead of or behind the base branch, and merge status. Run `flotilla workspaces --stale` to see which worktrees are `safe_to_prune`, `dirty`, `unmerged`, or `orphan`.

Check for conflicts from **Worktrees** or run `flotilla workspaces --conflicts`. The check uses `git merge-tree` and leaves your working files untouched.
