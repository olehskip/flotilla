# Roadmap

What is planned and not built, roughly in order. `docs/behaviour.md` describes what is built. When an item is done, move its rule into `behaviour.md` and delete it here.

## End-of-week TODO (user, 2026-12-20)

- **Fix `flotilla serve` main event-loop stalls (~90% CPU, `Read timed out` on polls):** eliminate the four profiled synchronous hot loops blocking `asyncio`:
  - pre-index open `questions` and open `question` `user_alerts` per session instead of scanning all alerts/questions inside `lifecycle_policy._question_count` (~51% of `srv.board()`);
  - resolve `cwd` once (with canonical path caching) in `worktrees.current` instead of calling `Path(cwd).resolve()` per worktree x per session (~15% of `srv.board()`);
  - index `messages.attention` per session instead of scanning all messages per session on every `srv.board()`;
  - cache projected `session_chat_history` / `merge_reload_notices` / `chat_git_activity` segments per `(session_id, item_count, reload_count, git_activity_count)` so incremental `?after=...` polls do not re-parse ISO timestamps and copy ~10k chat items on every 1 to 2s poll.
- **VS Code extension review comment UX follow-ups:**
  - surface Edit / Delete / Send actions in `comments/commentThread/title` (not only hover-hidden `comments/comment/title`) so they are always visible in the comment popover header;
  - investigate why draft threads sometimes show `Pending · L<n>` instead of the matched session name (socket poll 5s timeout during serve stalls or workspace path matching).
- **Child-agent Isolate / Notify parent controls in Session Settings:** mirror the child-session **Isolate** and **Tell parent when it answers** toggles (currently only inside the header **Details** strip/modal) into the **Session Settings** dialog so they are easy to find in both places.
- **MCP tool to report Flotilla bugs from agents (`report_flotilla_bug`):** give every session a dedicated Flotilla MCP tool to file structured Flotilla bug reports / UX gaps (severity, summary, repro/context, session/driver metadata) directly to the board (or route to `implementer` / a board Bugs inbox) without requiring a manual speaking pair or polluting normal peer threads.
- **In-browser Code Diff Viewer & Inline Review:** add a clean read-only side-by-side / unified Git diff viewer directly in the Web UI (session/worktree branch diff) with inline line/hunk review comments that append straight to the session composer (reusing the `ReviewArtifactsTab` review flow, without requiring VS Code Remote-SSH).
- **Unified server-side Watchers (`watch` / `unwatch` / `watches` MCP tools):** replace all driver-side polling/timers (`sleep`, Claude `Monitor`/`CronCreate`, Antigravity `schedule`) with serve-managed, driver-agnostic watchers visible and cancelable on the board (zero agent tokens while waiting, surviving reloads, mandatory `max_minutes` deadline, single-fire by default or bounded `max_fires`, delivering `<flotilla-alert kind="watch" state="matched|expired|failed">`):
  - **Core:** `timer` (delay / wall-clock / bounded recurring, optional `cancel_on_input`), `run` (existing `track_run` finish/fail/stall/milestone), `process` (local/SSH PID or Docker container exit/stall), `log` (local/remote log regex match or silence timeout), `file` (path appears, size/mtime stabilizes, or hash changes);
  - **Git & stack:** `git` (branch new commits, ref/tag change, merge/clean state), `gitlab` (CI pipeline/job status, MR merged, new MR comments/discussions), `slack` (new message in channel or thread `ts`, optional user/regex filter);
  - **Coordination & escape hatch:** `session` (peer session becomes idle/finishes turn), `webhook` (one-shot tokenized callback URL `/api/watches/<id>/hook`), and bounded `probe` (short read-only check like Redis queue depth or Mongo count at a capped interval).
- **VS Code extension improvements:**
  - **Specs & Starred files:** open Specs and Starred session files from the Flotilla VS Code sidebar and add inline review comments on Markdown specs inside VS Code;
  - **Review changes since my last review:** add Finish Review Round and Review New Changes (saving the reviewed target rev locally across rebases/force-pushes with a divergence warning) to diff only changes since the previous review round;
  - **Persistent review threads with agent responses:** retain submitted comments with a lifecycle (`Sent -> Agent responded -> Ready for verification -> Resolved`), agent reply/commit ref, and **Show Fix** jump-to-diff;
  - **Review inbox across sessions and branches:** a **Ready for Review** tree in Source Control populated when agents request review, restoring repo, comparison, reviewed rev, and comments in one click;
  - **Open GitLab MR directly in Branch Review:** enter `!24` or an MR URL to open the comparison and matching Flotilla session with latest rev, pipeline status, and Open in GitLab.
  - **Jump to file inside open Multi-Diff tab:** clicking a file in Flotilla Branch Review scrolls/reveals that file inside the already-open stacked `Branch Review` tab (`_workbench.openMultiDiffEditor` `reveal` with fallback) instead of opening a separate diff tab.
  - **Fix misleading working-tree Git badges on committed branch reviews:** when reviewing committed branch-to-branch diffs, don't attach the working-tree `file://` URI as `TreeItem.resourceUri` so VS Code doesn't stamp unrelated uncommitted `M`/`D` badges next to `Added`.
  - **Prevent duplicate `Branch Review` Multi-Diff tabs:** make `reloadBranchDiff` / `openAllBranchDiffs` replace or close the existing `Branch Review` Multi-Diff tab instead of spawning duplicate stacked diff tabs on every reload.
- **Manager can start other sessions (opt-in):** board + per-session policy (**Off** default / **Ask** with Board+Telegram approval / **Allow**), exposing a bounded `create_session` (and `stop_session` for spawned children) MCP tool with driver/model/root/concurrency limits and automatic graph-edge wiring.
- **OpenCode full support (provider-neutral):** finish capability parity (usage/cost, context fill, model/effort picker, snapshots/safe-compact, thinking/tool streaming, child-Bash approval handling) and strip/neutralize any OpenCode-specific identity leaks so OpenCode sessions behave strictly as neutral Flotilla agents unaware they run under OpenCode.
- **Worktree creation, ownership, and lifecycle (`flotilla workspaces`):** create clean worktrees off `main`, show on the board which session owns each worktree, its branch, dirty state, ready/merged status, and safe cleanup when done (building on `docs/multi-agent-plan.md`).
- **Alarm framework & unified alert lifecycle:** revisit resource alerts (currently too noisy), make thresholds, cooldowns, silencing, and routing (board / Telegram / session alert) configurable, build a shared alert/alarm lifecycle base (`trigger -> dedup -> cooldown -> route -> resolve` with typed payloads instead of ad-hoc `dict`s and duplicated producer loops in `resource_alerts.py`, `oom_alerts.py`, `runs.py`, `questions.py`, `secret_requests.py`, `approvals.py`), and expose generic alert metadata from the backend so the frontend stops duplicating `alertRegistry.tsx`.
- **Performance: `Other` tab/panel lags heavily:** profile and fix severe UI lag in the `Other` view (check poll-driven re-renders, payload size, unvirtualized lists, and heavy derived calculations).
- **Multi-account support *(low priority)*:** named provider profiles (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `FLOTILLA_AGY_HOME`), account picker in New sessions / Session Settings, per-account Usage Left, and optional failover on limit.
- **All-driver Podman sandbox *(deferred, keep in backlog, don't touch yet)*:** optional Podman profile for any driver with one writable checkout, no direct network, single-purpose model relay, and Playwright/Bash limited to one configured stage HTTPS origin; applied via Stop/Resume with native context preserved per driver.

## Strategic / High-Leverage (user, 2026-12-20)

- **Auto Before→After flow diagrams:** generate compact Before→After flow diagrams (added/removed/changed call & data paths) on multi-file branches and specs for fast visual review.
- **Daily Retro & Tooling-Gap Audit:** automated daily review over the last 24 hours of sessions (`state/flotilla.db` + transcripts across all drivers) to surface where agents looped, busted prompt cache, compacted early, contradicted specs, or repeated manual glue work. Produce one short report (Specs + Telegram) with concrete proposals for new MCP tools, helper scripts, workspace harness rules, and Flotilla fixes.
- **Token / Cache-Hit Optimizer:** per-task/branch cost and prompt cache-hit telemetry with immediate alerts on cache busts, plus smart driver/model routing away from providers nearing 5h/weekly caps.
- **Cold-Cache Guard & Coalesced Wakeups:** show cache warmth (`warm Xm` vs `cold`) beside the context bar, and hold/coalesce non-urgent alerts or peer `info` receipts on cold (>5 min idle) high-context sessions so trivial wakes don't pay full-context cache-write penalties just to `ack()`.
- **Built-in Cheap `scout` Tool:** an MCP tool backed by a cheap/fast disposable model (e.g. DeepSeek/OpenCode/Flash) that handles wide codebase reading and returns only a concise answer with `file:line` citations, keeping the main session's context small.
- **Stateless Task Loop ("Ralph Loop" mode) *(needs design thinking)*:** run a structured multi-item task list where each item starts in a fresh context reading only disk/git state, verifies via tests, commits, and discards context before the next item to avoid 150K+ context buildup on long runs.

## Next (asked by the user, 2026-11-17)

- **Several agents on one repo (user, 2026-11-21).** Today each task gets a git worktree under `~/flotilla-wt/` and a branch, made by hand, and the implementer squash-merges, runs the full suite on the combined code, deploys and pushes. Pains: 113 stale worktrees, no view of who works where, conflicts found only at merge time, the integrator is a manual bottleneck, concurrent full suites overload the machine (load 90 to 150, random test failures), one session's folder is the live checkout. The survey of 16 tools (Claude Squad, Conductor, Vibe Kanban, Crystal, Sculptor, Codex, Copilot, Jetski and others), the design and the phases are in `docs/multi-agent-plan.md`. Phases, each shippable alone:
  1. Workspaces on the board, read-only: session, worktree, branch, dirty files, ahead/behind main, merged by content (squash merges hide it from git), plus a stale-worktree triage list. `flotilla workspaces`.
  2. Conflict radar: `git merge-tree` trial merges against main and between active workspaces, alerts to the sessions involved.
  3. Suite lease and load-aware workers: one full suite at a time, fewer xdist workers under load, scratch-serve port leases. Independent of 1 and 2.
  4. Ready flag and workspace lifecycle: `flotilla ready`, new worktrees branch from main (today `add_worktree` branches from whatever is checked out), safe prune.
  5. Deploy from a dedicated `~/flotilla-live` checkout no agent works in: `flotilla deploy`.
  6. Merge queue in serve: ready entries squashed onto main in order, the combined suite under the lease, landing on local main, send-back on red. Two steps.
  7. Integrator agent for the exceptions, and approval gates (land, deploy, push) as board buttons.
  Open questions for the user (proposals in the plan, section 3.9): auto-land on local main after a green suite, deploy by click, the author resolves conflicts, whether a board click counts as the user's word for a push, other repos (GitLab MRs) later, where the lease plugin lives, whether serve may prune merged clean worktrees.

- **Pin a tab only from its right-click menu (user, 2026-11-19).** Today a double-click on a board tab toggles its pin (`frontend/src/app/TabStrip.tsx`), so tabs get pinned by accident (the user found `rematching-faiss-indexes` pinned without meaning to). Remove the double-click toggle; pinning and unpinning stay in the right-click menu (and a long-press menu on the phone). The tab's tooltip says "right-click to pin".

- **A session's share of the weekly limit, beside its context bar (user, 2026-11-19).** In the session header row, right of the context fill (`ContextBar`), show how much of the account's weekly usage limit this session has used since its last clear, e.g. "7d 4%". It counts from the later of the last clear and the start of the current weekly window, so it drops to 0 when the week resets. The limit is reported only as the account's used %, not per session: estimate the session's share from its cost in that span against the cost of all sessions on the same account in the same window, times the account's weekly used %, and say it is an estimate in the tooltip. Antigravity reports its weekly quotas per model group; use the group of the session's model.



- **`flotilla stop <name> --yes` and `flotilla forget <name> --yes` on the command line (user, 2026-11-19).** Forget, like Stop, exists only on the board's HTTP API, so an agent asked to remove stopped sessions from the board can't (the user had to click Forget for six test sessions). Stop exists only as the board's `POST /sessions/{name}/stop`, behind the board password, so an agent with the user's word can Resume a session from the CLI (`flotilla resume`) but not Stop it. Add `stop` to the socket's CLI ops, calling the same `control.stop`, with `--yes` like `reload`, and the same refusals (busy, already stopped).

- **Answer Claude's AskUserQuestion from Telegram (user, 2026-11-17).** Today its Telegram message lists the questions and numbered options as text only; give it the same number buttons and Other as `ask_user`, answering every question of the call.

- **Warn before cancelling subagents (user, 2026-11-18).** Interrupt, Reload, Stop/Resume and an effort switch end a session's running subagents, also background ones, and Claude Code refuses to resume a subagent stopped that way ("was stopped and won't be resumed"). When the session has running subagents, these controls' confirmations say "this also cancels N running subagents (names), which can't be resumed".
- **Bug: Take over breaks when the user is attached to the screen (user, 2026-11-19).** Take over types `/exit` into the CLI; with the user attached and moving the mouse, screen 4.09 injected mouse escape codes before it, so the CLI got "1;16M5;16M11;…/exit" as a message, answered it, and the take-over failed after 60 s. Before typing, detach other displays from the screen (`screen -S <id> -X detach` would detach the user, so instead refuse with "detach from the screen first" while it is attached), and clear the input line (Ctrl+U) right before `/exit`.

- **A clean take-over (user, 2026-11-17).** Today Take over waits up to 10 minutes for the CLI's registry status to read `idle`, then types `/exit`; any other status (e.g. `shell`, which Claude Code shows while a shell command it started keeps running, seen for 46 hours on a long-running worker) is taken for busy, so the take-over waits silently and then fails. Make it deterministic: read what the CLI is doing (status, its child processes, open tool calls), show it on the board, and offer explicit steps (interrupt the turn, end the shell commands it runs, then end and resume), never a silent wait or a guess.

## Asked by the user, 2026-11-16 (evening)

- **Graph page: draggable vertices and filters.** Drag a session's circle to move it (positions kept per viewer). Filters: name, non-empty (has pairs or messages), working now, worked in the last 24 hours, workspace.
- **Workspaces from the session and the Sessions table.** Add a session to a workspace, or remove it, from the session window and from a Sessions table row.
- **Full session settings in the Sessions table.** Each row gets a settings menu with every control the session page has (model, effort, summary, flags, workspaces, speaks with, rename, reload, stop, resume, Safe compact, forget), so nothing needs the session page.

## New sessions (asked by the user, 2026-11-16)

- **The "Git repo for a worktree" field takes a GitLab repo path,** e.g. `group/project` or its `git@` / `https` URL, not only a local folder. flotilla finds the local checkout whose `origin` is that repo (in `~` and the folders sessions already use), else clones it to a fixed place, then makes the worktree as now. The field's hint and error say which forms it takes. Today a GitLab path is read as a folder relative to `~/flotilla` and fails with "is not a git repository".

- **Show what "default" effort means, in the New sessions dialog.** When the Effort field is left at its default, the dialog shows which effort that is for the chosen model and driver, e.g. `default (high)`.

## Tabs (asked by the user, 2026-11-16)

- **The open tabs are the same everywhere.** Opening, closing, renaming or reordering a board tab shows at once in every other open board page: another Chrome tab, or another computer or the phone. Today tabs persist only per browser. Serve keeps the tab list (one user, so one list), as a new event type so replay keeps working, and pages pick up changes with the board poll. Which tab is active stays per page.

## Antigravity

- **To report to Google (the user files it):** `agy acp --stdio` holds `session/update` notifications of an out-of-band wakeup until the next `session/prompt` (21 minutes in the seen case), so ACP clients can't show background work without reading agy's own transcript (which flotilla now does as a workaround, read-only). Draft text in the implementer's chat of 2026-11-16.

- **Public release (in progress):** neutral defaults, `local/flotilla.env` overlay, multi-mode authentication (`local`, `basic`, `oidc`, `proxy`) on public PyPI packages, GNU `screen` removal + Docker packaging, GNU Affero General Public License v3.0 (`AGPL-3.0-only`) packaging, hygiene tests, CI, and a clean public export are implemented; publishing the exported repository and configuring public GitHub repository settings remain manual release steps.

## Chat

- **Show images an agent links in its reply.** A reply with `![alt](scratch/plot.png)` (a path in the session's folder, or an absolute path) shows a broken image today: the page loads the path from the board. Serve the file through a route limited to image types under the session's folder and its `--add-dir`s, never other paths, and show it as a thumbnail with the lightbox, like transcript images; a path outside those folders, or missing, shows the path with "not available".

- **Read-only subagents for sessions not taken over.** Show the subagents of a Claude CLI still running in a screen, without writing to them.

## Ideas to consider (from the Jetski comparison, not decided)

Antigravity's internal codename is "Jetski". These ideas come from Antigravity's own gap analysis of flotilla versus Jetski, kept outside the repo in agy's working folder `~/.gemini/antigravity-cli/brain/9b8e5649-…/jetski-and-flotilla-gaps.md`. The user hasn't decided on any of them; each stands alone, so ask before building one.

- **Sandboxing.** Every session runs with full access to the host: the home folder, SSH keys, ports, and the processes of other sessions. Wrap each runner (bwrap, systemd-run or a container), give it a port range, and add deny/ask/allow rules for paths, commands and network.
- **Checkpoints and branch lifecycle.** Keep a git ref per turn for an instant diff and a one-click rollback. Add test, review, rebase, merge and prune for the `flotilla/<name>` worktree branches.
- **Triggers and gates.**
  - timers and cron for sessions;
  - GitLab webhooks: CI failed, or an MR comment;
  - a watchdog that nudges or interrupts a session when its output stalls;
  - card dependencies (`blocked_by`);
  - checks that must pass before a card is done.
- **Shared artifacts.** Specs, plans, diffs and screenshots stored per project, readable by every driver, with line comments sent to the author as messages.
- **Browser checks.** A Playwright tool in `flotilla mcp-tools`, so any session can render its web changes and save screenshots.
- **Budgets and health checks.** A $ or token limit per session, card or day. An automatic pause after the same failure repeats. A check that the `claude` and `agy` logins are still valid before overnight runs.
- **Antigravity parity.** Subagents, a thinking stream, usage left and prices for `agy` sessions, as far as `agy acp` exposes them.

## Ideas from T3 Code (requested by the user, 2026-12-25)

- **Multi-host / Multi-environment Fleet (not now, planned for later).** One central Flotilla controller UI connected to lightweight daemons running on multiple remote servers (workstation, GPU boxes, VPS) over LAN/Tailscale/SSH, letting one board launch, monitor, message, and delegate across machines natively instead of only SSH-wrapped processes.

## Later

- Later, optionally, a no-JavaScript `/plain` page served by `flotilla serve` with the same functions as the CLI reach commands (`send`, `chat`, `questions`, `answer`).
- Another driver (Codex, Gemini) when the user asks: `docs/drivers.md`.
- A private service-discovery DNS name for the board (for example through Consul).
- Specs as checklists on cards.
