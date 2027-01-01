# Safety, Secrets, and Watchdogs

Running autonomous coding agents concurrently on a shared machine requires host-side boundaries, safe credential handling, and visibility into runaway jobs. Flotilla enforces these controls in `flotilla serve` rather than relying on agent self-discipline.

## Host-enforced Guardrails

Guardrails run centrally in `flotilla serve` across Claude Code, Antigravity, Codex, and OpenCode Bash calls. Configure the board default in **Settings** and override any session via the session's **Settings…** dialog (**Guardrails**) on a 3-step trust ladder:

| Mode | Behaviour |
|---|---|
| **Off** (default) | Hooks return allow in-process with zero socket overhead. |
| **Observe** | Matching calls proceed unblocked and record an amber `GUARDRAIL` alert on the board. |
| **Ask** | Matching calls pause and surface an **Allow / Deny** prompt on the board (and Telegram, or to the session’s manager when approval redirection is enabled). |

Guardrails enforce three multi-session rules:

1. **`cross_worktree_write`:** blocks writes or deletes targeting another active session's directory (resolving symlinks and respecting `--add-dir` and nested worktree ownership).
2. **`sibling_process_kill`:** blocks `kill`, `pkill`, and `killall` calls targeting processes owned by sibling sessions.
3. **`destructive_command`:** flags force pushes, pushes to `main`/`master` (exempting non-force pushes in scratch `/tmp` repositories), `git reset --hard`, and recursive `rm` on `/`, `~`, `$HOME`, or another active session's directory or ancestor.

Each check waits up to eight seconds for serve by default (`FLOTILLA_GUARDRAIL_CHECK_SECONDS`). A timeout, socket error or empty reply causes one retry after 250 ms. This timeout applies to the host check. You can still take time to answer a permission prompt.

### Protected directories for delegates

For `edit`-mode subagent delegates (`delegate(..., access="edit")`), configure colon-separated read-only host paths via `FLOTILLA_PROTECTED_DIRS` in `local/flotilla.env` or the environment:

```bash
FLOTILLA_PROTECTED_DIRS=~/workspace-rules:/srv/shared-config
```

Edit delegates are blocked from writing to configured protected directories (as well as `state/` and `graph.json`) and are informed of those paths in their system prompt.

## Private in-thread secret request cards (`request_secret`)

Agents often need a temporary API key, staging password, or token without pasting plaintext into chat transcripts or SQLite. Any non-read-only SDK session (including `full` and `edit` delegates) can call:

```text
request_secret(name, label, description?, env_var?, target_file?)
```

How secret delivery works:

1. An inline password-masked card renders in **Chat**, the **Questions** tab, and the alert drawer (Telegram sends only a link notice so values are never entered in Telegram).
2. When you click **Provide**, `flotilla serve` writes a shell-sourceable mode `0600` file under `state/secrets/<session-id>/<id>-<name>.env` inside mode `0700` directories (and optionally writes `<env_var>=...` to a validated session-local `.env` file if you tick the checkbox).
3. The session receives a non-secret wake message containing only the file path and `set -a; source <path>; set +a`. Plaintext never enters `state/flotilla.db`, transcripts, access logs, or browser storage.
4. Click **Revoke** in the **Questions** tab (or forget the session) to overwrite the file with zeros, `fsync`, unlink it, and remove the line from any updated target file.

## Tracked detached runs

Use `flotilla run --name checks -- uv run pytest` to detach a command and capture its exit code. For a job already running, call `track_run(name, log, pid=..., stall_minutes=15)` with its absolute log path. Both default to `auto`. No wrapper or special output is required.

Flotilla shows the job in **Runs** and the session's Doing panel. In auto mode, a live PID keeps a silent job active. Without a PID, a quiet or missing log triggers a stall alert after `stall_minutes` and the job resumes when the log grows. An independently tracked PID exiting without a result is shown as `process exited`.

For more detail, the job can optionally emit structured reports. Choose `parser="progress"` on `track_run` to require an initial progress or status report within the stall interval.

```text
FLOTILLA_PROGRESS {"done": 420, "total": 1000, "unit": "files", "rate": "85/s", "eta": "7s", "eta_seconds": 7}
FLOTILLA_PROGRESS {"finished": true, "summary": {"processed": 1000}}
```

## Host and SSH process monitoring and OOM-kill alerts

Flotilla prepends `bin/` to every session's `PATH`:

- **`bin/docker`** labels `docker run` and `docker create` containers with `flotilla.session` and `flotilla.id`.
- **`bin/ssh`** tags commands sent to hosts matching `FLOTILLA_SSH_HOSTS` (disabled by default until configured) with `FLOTILLA_ID`/`FLOTILLA_NAME` and records the host for `flotilla serve` to poll.

The **Processes** page (`/processes`) shows host CPU/RAM alongside every session's local and remote processes and containers, flagging forgotten jobs (stopped sessions or idle 3h+) and letting you **Ping** or **Stop** (`SIGTERM`, then `SIGKILL`) individual or selected jobs.

### Kernel and Docker OOM-kill alerts

During local and remote SSH scans, Flotilla checks Linux kernel OOM events (`journalctl -k`, falling back to `dmesg` and `/proc/vmstat` plus cgroup `memory.events`) and exited Flotilla-labeled Docker containers with `State.OOMKilled: true`.

- Only kills attributed to Flotilla sessions or labeled containers trigger alerts. A rise in the shared host’s `vmstat` counter alone is ignored. Cached PID ownership can identify a session or tracked run after exit.
- Immediate `oom_kill` alerts appear on the board and Telegram (toggleable in **Settings → Resource alerts → OOM kills**) and wake the owning session with `<flotilla-alert kind="oom_kill">`.
- If a tracked run's PID is OOM-killed before printing `"finished": true`, the run transitions to `failed` with outcome `OOM-killed`.

### Resource pressure alerts

Configure global resource alerting in **Settings → Resource alerts** (`Off`, `Alert only`, or `Alert & stop biggest job`) with individual Warning and Critical thresholds for memory, swap, load, RSS, and CPU.

## Cold-Cache Guard

Prompt-caching drivers (Claude Code, Antigravity, Codex) show a warmth pill (`warm Xm` / `cold`) beside the context bar. When a high-context session goes cold (idle past its cache TTL, default 5 minutes or 1 hour after a 1h cache write), waking it for a trivial `ack` or status notice pays a full prompt cache-write penalty.

Enable **Cold-Cache Guard** in **Settings** (with configurable minimum context tokens, default `50,000`, and idle threshold, default `300s`, plus per-session `Inherit` / `Off` / `On` overrides):

- Low-urgency wakeups (`graph`, `summary`, `session`, `peer_stopped`, `role`, `process_ping`, and `reply_required=false` peer FYIs/`ack`s) are held in a per-session queue while the session is cold and above the token threshold.
- Urgent messages (user messages, `ask`/`task`/`answer`, `overdue`, `run`, `delegate`, `resource`, `oom_kill`, `usage_reset`) are never held and flush all held notices in a single coalesced wakeup.
- Use **Flush held (N)** in the session header whenever you want to deliver held items immediately.
