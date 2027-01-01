# Roadmap

What is planned and not built, roughly in order. `docs/behaviour.md` describes what is built. When an item is done, move its rule into `behaviour.md` and delete it here.

## Strategic / High-Leverage

- **Token / Cache-Hit Optimizer:** per-task/branch cost and prompt cache-hit telemetry with immediate alerts on cache busts, plus smart driver/model routing away from providers nearing 5h/weekly caps.
- **Built-in `scout` tool:** a disposable low-cost reader MCP tool returning concise `file:line` answers.
- **Path-restricted delegate access:** allow data and model runs while forbidding source edits.
- **Auto Before->After flow diagrams:** generate compact Mermaid Before->After flow diagrams (added/removed/changed call & data paths) on multi-file branches and specs for fast visual review.
- **Stateless Task Loop ("Ralph Loop" mode) *(needs design thinking)*:** run a structured multi-item task list where each item starts in a fresh context reading only disk/git state, verifies via tests, commits, and discards context before the next item to avoid 150K+ context buildup on long runs.

## Multi-Agent Delivery (remaining phases of `docs/multi-agent-plan.md`)

Phases 1-4 (worktree ownership, `flotilla workspaces`, conflict checks, safe worktree lifecycle) are built. Remaining phases:

- **Suite lease and load-aware workers (phase 3):** one full suite at a time, fewer xdist workers under load, scratch-serve port leases.
- **Deploy from a dedicated `~/flotilla-live` checkout (phase 5):** run live `flotilla serve` from a clean checkout no agent edits directly.
- **Merge queue & integrator gates (phases 6-7):** squash ready entries onto local `main` in order, run the combined suite under the lease, send back on red, with approval gates (land, deploy, push) on the board.

## Board & Session UX

- **Child-agent Isolate / Notify parent controls in Session Settings:** mirror the child-session **Isolate** and **Tell parent when it answers** toggles (currently in the header **Details** strip/modal) into the **Session Settings** dialog.
- **`flotilla stop <name> --yes` on the command line:** add `stop` to the socket's CLI ops (matching `flotilla forget --yes` and `flotilla reload --yes`).
- **Workspaces & full session settings in the Sessions table:** add/remove workspaces and open full session controls directly from a Sessions table row.
- **GitLab repo path in New sessions "Git repo for a worktree":** accept `group/project` or `git@`/`https` URLs, locate or clone the repo automatically, and create the worktree.
- **Show images an agent links in its reply:** render Markdown links like `![alt](scratch/plot.png)` via a path-restricted image route (session folder and `--add-dir`s only) with thumbnail + lightbox, showing "not available" when missing or outside allowed dirs.

## Longer-Term / Backlog

- **Multi-host / Multi-environment Fleet (planned for later):** one central Flotilla controller UI connected to lightweight daemons on remote servers (workstation, GPU boxes, VPS) over LAN/Tailscale/SSH.
- **Multi-account support *(low priority)*:** named provider profiles (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `FLOTILLA_AGY_HOME`), account picker, per-account Usage Left, and optional failover on limit.
- **All-driver Podman sandbox *(deferred, keep in backlog, don't touch yet)*:** optional Podman profile for any driver with one writable checkout, no direct network, single-purpose model relay, and stage-only browser access; applied via Stop/Resume with native context preserved.
- **Budgets & pre-run health checks:** per-session/day cost or token caps, auto-pause on repeated identical failures, and login-expiry checks before overnight runs.
- **Checkpoints per turn & card dependencies:** git ref per turn for instant diff/rollback, `blocked_by` dependencies, and completion check gates.
- **Antigravity upstream issue (for Google):** `agy acp --stdio` holds `session/update` notifications of out-of-band wakeups until the next `session/prompt`, requiring Flotilla's read-only transcript workaround.
- **Optional later items:** no-JS `/plain` page, additional drivers (`docs/drivers.md`), private service-discovery DNS name, specs as checklists on cards.
