<div align="center">
  <img src="docs/images/logo.svg" alt="Flotilla" width="180" height="180">
  <h1>Flotilla</h1>
  <h3>A self-hosted board orchestrator for Claude Code, Codex, Antigravity, and OpenCode.</h3>
  Flotilla organizes coding agents from different vendors into one unified system so they can work efficiently and interchangeably together: one board, one MCP coordination graph, isolated Git worktrees, and in-app diff review and specs.
</div>

<br>

![Flotilla sessions, activity, and costs](docs/images/board-sessions.png)

## Core features

- **Multi-vendor orchestration:** Run Claude Code, Codex, Antigravity, and OpenCode side by side behind one capability-driven API and UI, and delegate subagent tasks across vendors (`delegate(...)`). Flotilla runs each vendor's existing official CLI binary with your own login directly, so it stays fully compliant with no scraping, token extraction, or forbidden workarounds.
- **Reversible, controllable compacts (even to another vendor):** Save a restorable transcript snapshot before every Safe Compact or Safe Clear, control exactly what stays with custom compaction instructions, revert if a compaction drops critical context, or hand off the compacted summary directly to another vendor's official CLI (for example Claude to Codex or Antigravity) mid-task.
- **Universal Auto-Continue and usage management:** Track per-session token/USD spend and multi-provider 5-hour and weekly quota windows in one place, configure usage pauses, and automatically resume rate-limited sessions across vendors as soon as quotas reset.
- **Harnesses and prompt-cache protection:** Audit harness and instruction health across repositories from the Harness tab, protect prompt-cache warmth with Cold-Cache Guard, and reclaim idle runners with Auto-Hibernate.
- **Tracked runs and server watchers:** Follow detached long-running jobs with live progress, ETA, and stall alerts (`track_run`), and arm persistent server watchers (`watch(...)` for git, file, log regex, GitLab CI, Slack, process, timer, or webhook triggers) that survive restarts without consuming agent turns.
- **Alerts and Telegram:** Surface overdue messages, pending questions, permission approvals, stalls, OOM kills, and urgent `alert_user` notices as real-time board toasts and inbox alerts, mirrored to Telegram on your phone so you can answer questions or approve actions away from your desk.
- **Local and remote resources:** Monitor CPU, RAM, processes, and Docker containers on the host and over SSH, label and stop runaway jobs directly from the board, and receive session-attributed OOM kill alerts.
- **Peer coordination and Manager role:** Define speaking pairs in `graph.json`, coordinate through typed MCP messages (`tell`, `ask`, `answer`, `ack`, `refuse`) and task cards, and optionally enable a Manager session with `Off / Ask / On` policies for spawning workers, controlling sessions, and redirecting worker questions or approvals.
- **Git worktrees and merge-conflict checks:** Give each session an isolated Git worktree (`--repo`) and surface stale checkouts and committed merge conflicts across repositories (`flotilla workspaces --conflicts`).
- **In-app diffs and code review:** Inspect working-tree and branch diffs right inside the app (split desktop and unified mobile views with syntax highlighting) and leave inline line comments or multi-block review notes sent straight to the session's chat.
- **Live specs and interactive Mermaid diagrams:** Browse and review repository specs (`specs/*.md`), notes, and artifacts inline, with theme-aware Mermaid diagrams across Chat, Specs, and Notes supporting zoom, pan, fullscreen, and source view.
- **VS Code extension and remote control:** Use the bundled Flotilla VS Code extension and Remote-SSH deep links to jump directly between sessions, files, lines, and worktrees, or steer detached `setsid` runners from desktop and mobile web (with local auth or OIDC SSO).
- **Guardrails and private secrets:** Enforce host-level shell and path guardrails (`Off / Observe / Ask`), non-escalating manager controls, and password-masked `request_secret` cards (`0600` files, never in chat or logs).

## How multi-vendor teams work together

Sessions from different vendors share one speaking graph (`graph.json`) and coordinate over MCP without leaving their own drivers or worktrees. You can stack multiple layers of orchestration (Manager, Tech Lead, Architect & Specs, parallel Implementers in isolated worktrees, and an independent Reviewer):

![Flotilla multi-vendor team orchestration](docs/images/team-orchestration.svg)

## Quickstart

On Linux, install Git, Python 3.13+, [uv](https://docs.astral.sh/uv/), and Node.js 22+ with npm. Sign in to at least one agent CLI, then run these commands from the repository root.

```bash
uv sync
(cd frontend && npm ci && npm run build)
uv run flotilla passwd
uv run flotilla up
```

Open [127.0.0.1:8005](http://127.0.0.1:8005) and sign in as `flotilla` with the password you just set. Choose **New sessions** to start an agent or import a conversation from a local CLI.

## Orchestrate agents in parallel

Start two sessions on different vendors in isolated worktrees and wire them to coordinate over MCP:

```bash
uv run flotilla new qa --driver claude --repo "$PWD"
uv run flotilla new api --driver codex --repo "$PWD" --speaks-to qa \
  --prompt 'Trace GET /api/board. Ask qa to check which response fields the tests cover.'
uv run flotilla chat api --follow
```

| Session transcript and tool calls | Overview and peer messages |
|---|---|
| ![Session chat](docs/images/session-chat.png) | ![Overview with Claude, Codex, and Antigravity](docs/images/overview-grid.png) |

Press Ctrl-C to stop following. Sessions keep running in detached runners. Send follow-ups, answer pending questions, or check merge conflicts across worktrees from the CLI or web UI:

```bash
uv run flotilla send qa 'Add a regression test for the first uncovered field.'
uv run flotilla questions
uv run flotilla workspaces --conflicts
```

### In-app diff review and inline comments

Inspect working-tree or branch diffs right inside a session with split or unified views, syntax highlighting, and inline review comments sent straight back to the agent's chat:

![In-app Git diff review with inline comments](docs/images/diff-review.png)

### Git worktrees and mobile control

![Git worktrees and conflict checks](docs/images/worktrees.png)

<div align="center">
  <img src="docs/images/mobile-chat.png" alt="Session chat on a phone" width="340"><br>
  <sub>Mobile web UI: steer sessions, read transcripts, and approve actions from your phone.</sub>
</div>

## Docs

[Setup, Docker, and CLI](docs/guides/getting-started.md) · [Coordination and handoffs](docs/guides/multi-agent-and-handoff.md) · [Guardrails and secrets](docs/guides/safety-and-watchdogs.md) · [Auth, Telegram, and VS Code](docs/guides/auth-and-remote.md)

## License

[GNU Affero General Public License v3.0 only](LICENSE) (`AGPL-3.0-only`). Copyright (C) 2026 Oleh Skip.
