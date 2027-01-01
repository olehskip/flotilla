# Getting Started with Flotilla

This guide covers installing Flotilla on a Linux host or in Docker, checking your local tool environment, starting the web board, and creating or importing your first agent session.

## Prerequisites

- **OS:** Linux (x86_64 or arm64).
- **Git:** `git` installed on `PATH` (required by `flotilla doctor` and worktree workflows).
- **Python:** Python 3.13+ and [uv](https://docs.astral.sh/uv/).
- **Node.js:** Node.js 22+ and `npm` (to build the React/Vite frontend bundle into `frontend/dist`).
- **Agent CLI:** at least one supported driver installed and authenticated on `PATH`:
  - `claude` (Claude Code)
  - `agy` (Antigravity CLI)
  - `codex` (OpenAI Codex CLI)
  - `opencode` (OpenCode CLI)

Optional host tools detected by `flotilla doctor`: `docker` (container monitoring and OOM alerts), `codebase-memory-mcp` (AST/call-graph MCP), and `rtk`.

## Local installation

Clone the repository, sync Python dependencies, and build the frontend:

```bash
git clone <repo-url> ~/flotilla
cd ~/flotilla
uv sync
(cd frontend && npm ci && npm run build)
```

`flotilla serve` requires `frontend/dist` to exist before starting.

### Check tool readiness

Run `flotilla doctor` before starting the board to verify which required, driver, and optional tools are available on `PATH`:

```bash
uv run flotilla doctor
uv run flotilla doctor --json
```

`flotilla doctor` exits with code `0` if it finds `git` and `1` otherwise. You can also check installed tools under **Settings → External tools & dependencies**.

### Set the board password and start serve

In default `local` auth mode, create the `flotilla` login password stored in `state/passwd`:

```bash
uv run flotilla passwd
uv run flotilla up
```

- `flotilla up` starts `flotilla serve` as a detached `setsid` daemon (`state/serve.pid`, logs in `state/serve.log`) and waits until both HTTP and `state/flotilla.sock` respond.
- `flotilla down` stops the detached server cleanly without stopping running agent sessions.
- `flotilla serve` runs in the foreground (useful under `systemd` or containers).

Open `http://127.0.0.1:8005` in your browser and sign in with username `flotilla` and the password you set.

### Accessing a remote host over SSH

By default `flotilla serve` listens only on loopback (`127.0.0.1:8005`). If Flotilla runs on a workstation or remote server, forward the port over SSH:

```bash
ssh -L 8005:127.0.0.1:8005 <host>
```

Then open `http://127.0.0.1:8005` locally. To bind to a LAN interface or place Flotilla behind a reverse proxy with OIDC SSO or forward-auth, see [Auth and Remote Access](auth-and-remote.md).

## Creating and importing sessions

### Start a new session

From the web UI, click **New sessions**, choose a driver, directory (or Git repo for an isolated worktree), model/effort, role, and initial prompt.

From the CLI:

```bash
# Claude Code worker in an existing folder
uv run flotilla new api-worker --dir /path/to/repo --prompt "Run pytest and list failing tests"

# Codex manager session
uv run flotilla new lead --driver codex --dir /path/to/repo --role manager

# Worker in a new isolated Git worktree off main
uv run flotilla new feat-auth --repo /path/to/repo --driver claude
```

### Import an existing local conversation

If you already started a conversation in standalone Claude Code, Codex, OpenCode, or Antigravity, bring it into Flotilla without losing history:

1. Close the standalone CLI that currently owns the conversation.
2. In the web UI, open **New sessions → Import existing** to browse discovered projects on disk (filtered by search or driver), or run:

```bash
uv run flotilla import /path/to/project
uv run flotilla import /path/to/project --driver codex --name my-session --workspace backend
```

Flotilla opens local conversation files and SQLite databases in read-only mode to load earlier messages into the board. A detached runner then resumes the conversation in place.

### Reading Chat on a phone

When following a long conversation on a narrow screen, Chat opens on the latest 60 blocks. Tap **Show earlier messages** to expand the history without losing your place. Pending questions and secret requests remain available even when older messages are hidden.

### Managing sessions from the CLI

```bash
uv run flotilla board                       # JSON summary of sessions, cards, and open messages
uv run flotilla send api-worker "Add tests" # queue a message to a running session
uv run flotilla chat api-worker --follow    # tail live chat output in the terminal
uv run flotilla reload api-worker --yes     # replace the runner while keeping the conversation
uv run flotilla rename api-worker backend   # rename while keeping id, notes, and queue
uv run flotilla resume backend              # resume a stopped session
uv run flotilla forget backend --yes        # remove a stopped session from the board
```

### CLI quick reference

Choose one command per line. Brackets mark optional arguments and vertical bars separate alternatives.

```text
uv run flotilla up  |  down  |  serve  |  doctor
uv run flotilla new <name> [--driver claude|antigravity|codex|opencode] [--dir D | --repo PATH] [--model M] [--effort E] [--role worker|verifier|manager] [--speaks-to a,b] [--prompt TEXT]
uv run flotilla import <path> [--driver claude|codex|opencode|antigravity] [--session-id ID] [--name N] [--workspace W] [--summary TEXT]
uv run flotilla rename <old> <new>  |  reload <name> --yes  |  resume <name>
uv run flotilla graph [add|rm <a> <b>]
uv run flotilla workspaces [--conflicts] [--stale] [--json]
uv run flotilla send <name> "<message>"  |  chat <name> --follow
```

For the complete list, see the [CLI and API reference](../api.md). If the board is unavailable, see [Manual control](../manual_control.md).

## Running with Docker Compose

Flotilla ships a multi-stage `Dockerfile` and `docker-compose.yml` running as non-root user `flotilla` (UID 1000) under `tini`:

```bash
docker compose build
docker compose run --rm -it flotilla uv run --no-sync flotilla passwd
docker compose up -d
```

Inside the container, `FLOTILLA_HOME=/app`, `FLOTILLA_BIND=0.0.0.0`, and `FLOTILLA_PORT=8005`.

Default mounts in `docker-compose.yml`:

- `./state:/app/state`: persistent SQLite event log (`flotilla.db`), password file, and run logs.
- `./workspaces:/workspaces`: project directories accessible to sessions.
- Optional commented mounts for `./local:/app/local:ro` (`local/flotilla.env`), `./.env:/app/.env:ro` (Telegram token), and driver auth folders (`~/.claude`, `~/.codex`, `~/.gemini`).

Base images do not bundle proprietary agent CLIs. Mount the driver binaries you use or build a small derived image from `Dockerfile` that installs your preferred agent CLIs.

## Driver capabilities

| Driver | Flag | Protocol / CLI | Supported features |
|---|---|---|---|
| Claude Code | `--driver claude` | Claude Agent SDK | Streaming, thinking, model and effort switch, snapshots, Safe compact, subagents, delegates, usage limits |
| Antigravity | `--driver antigravity` | `agy acp` (ACP) | Streaming, model switch, snapshots, background tasks, native subagents, delegates, quota polling |
| Codex | `--driver codex` | `codex app-server` | Streaming, model and effort switch, snapshots, Safe compact, native spawn controls, delegates, usage limits |
| OpenCode | `--driver opencode` | `opencode acp` (ACP) | Streaming, tool approvals, Guardrails integration, Codebase Memory MCP, resume |

See [Driver details](../drivers.md) for protocol and session support.

## Architecture

```mermaid
flowchart LR
    UI["Web board, phone, VS Code"] -->|"Authentication (local, basic, OIDC, proxy) and SSE"| Serve["flotilla serve<br/>(FastAPI + SQLite event log)"]
    CLI["flotilla CLI"] -->|Unix socket| Serve
    TG["Telegram bot (optional)"] <-->|"Long polling and forum topics"| Serve

    Serve <-->|Runner sockets| R1["Detached runner (setsid)<br/>Claude Code"]
    Serve <-->|Runner sockets| R2["Detached runner (setsid)<br/>Antigravity"]
    Serve <-->|Runner sockets| R3["Detached runner (setsid)<br/>Codex or OpenCode"]

    R1 & R2 & R3 -->|MCP tools| Serve
    R1 & R2 & R3 -->|"bin/docker and bin/ssh shims"| Jobs["Local and remote processes"]
```

`flotilla serve` is the single writer of `state/flotilla.db` (an append-only SQLite WAL event log). Each session runs its own detached `setsid` runner (`state/run/<id>.pid`, `state/run/<id>.log`), so agents keep working across `flotilla serve` restarts and UI rebuilds.

## Next steps

- Configure persistent host settings with `local/flotilla.env`: [Auth and Remote Access](auth-and-remote.md)
- Wire up multi-agent teams and cross-driver handoffs: [Multi-Agent and Handoff](multi-agent-and-handoff.md)
- Enable Guardrails, private secret cards, and OOM alerts: [Safety and Watchdogs](safety-and-watchdogs.md)
