# Several agents on one repo in flotilla: survey and plan (n1121)

Research only; no repo was changed. Date 2026-11-21. Sources are URLs; anything I inferred is marked **(inferred)**, and what I could not find is marked **(not found)**. Many tool READMEs are thin; where a page said nothing about a topic I say so instead of guessing.

## 0. Facts about this machine and repo (measured today)

- 64 cores, load average 32 to 39 (15 days up, 26 users logged in), git 2.53 (`git merge-tree --write-tree` works; I checked that it exits 1 and names the conflicting file on a conflict, and 0 and prints a tree id on a clean merge).
- `git worktree list` shows 113 worktrees, `~/flotilla-wt` holds 87 folders and 4.6 GB (one has 424 MB, with its own `.venv`/`node_modules`). Root disk is 97% full (95 GB free).
- 180 local branches, but only 28 are `--merged main`. Main gets squash commits, so ancestry can never say "merged". Any merged/ready detection must use content (see 3.5), not `merge-base --is-ancestor`.
- `add_worktree` in `flotilla/server.py` runs `git worktree add -b flotilla/<name> <folder>` from the repo's current HEAD. It does not branch from `main`, it refuses an existing branch, and nothing records the base commit. The session model already carries `repo` and `branch` (`frontend/src/entities/sessions/model.ts`).
- `FLOTILLA_HOME` (state, `graph.json`, `.env`, default session folders) is already separate from the code checkout in `server.py`. That makes "serve runs from a checkout no agent works in" possible without moving state.
- `flotilla/lifecycle/git_work.py` already observes commits, pushes and MRs from tool calls. A workspace view can reuse its git helpers.
- Roadmap items that touch this: "Checkpoints and branch lifecycle" (ideas section, undecided), "A toast before a redeploy" (`flotilla deploy-notice`), "Git repo for a worktree takes a GitLab path", "Test suites as tracked runs".

## 1. Survey

Selection: the 12 most relevant and adopted tools for parallel agents on one codebase from https://github.com/andyrewlee/awesome-agent-orchestrators (I read the list; it has about 300 entries, 35+ of them worktree-per-agent TUIs), plus the three clouds the user named and Jetski. Pages are READMEs or docs fetched on 2026-11-21.

### 1.1 Per-tool findings

| Tool | Isolation unit and task mapping | Status | Merge | Conflicts | Cleanup | Resources | Gates |
|---|---|---|---|---|---|---|---|
| **Claude Squad** (https://github.com/smtg-ai/claude-squad) | git worktree + own branch + tmux session per session | preview and diff tabs in a TUI | `s` commits and pushes the branch; no merge step | none beyond "isolation, so no conflicts" | `D` kills the session; README does not say if worktree/branch are removed (not found) | none (not found) | diff review by hand; `--autoyes` is experimental and bypasses it |
| **Conductor** (https://www.conductor.build/docs/workflow) | workspace = own branch + working tree + app processes + agent context; "the workspace is the unit of delegation, the branch and PR the unit of integration"; start from a branch, PR, GitHub or Linear issue | Checks tab: git status, CI, deployments, comments, todos | open PR from the app, merge when approved, checks green, comments resolved, todos done | "ask an agent to resolve them, then rerun tests and review the diff" | archive finished workspaces; restore from History with chat | not in the docs I could read (scripts, ports: not found) | diff viewer with inline comments sent back to the agent; an agent `Review` action |
| **Vibe Kanban** (https://github.com/BloopAI/vibe-kanban) | kanban issue, workspace = own branch, terminal and dev server (worktrees implied) | kanban | PR with generated description, review on GitHub, merge | not covered | orphan and expired workspace cleanup, switch `DISABLE_WORKTREE_CLEANUP` | not covered | inline diff comments back to the agent; **README says the project is sunsetting** (a warning about how a pure kanban-of-worktrees product fared) |
| **Crystal / Nimbalyst** (https://github.com/stravu/crystal) | parallel Claude Code and Codex sessions in git worktrees | desktop app | not described | not described | not described | not described | deprecated Feb 2026 in favour of Nimbalyst |
| **Sculptor (Imbue)** (https://github.com/imbue-ai/sculptor) | workspace = isolated worktree + branch; container backend is experimental | PR status tracking | review changes, merge back to main, or open a GitHub PR | not covered | not covered | not covered | research preview |
| **container-use (Dagger)** (https://github.com/dagger/container-use) | one container + one git branch per agent environment, as an MCP server | full command history and logs per environment; you can open a terminal in any agent's container | normal git: `git checkout <branch>` to inspect; `cu merge`/`apply` exist but the pages I read do not describe them (not found) | not described | discarding failed environments | whatever the container gets (not found) | human review through git; takeover by terminal |
| **uzi** (https://github.com/devflowinc/uzi) | worktree + tmux per agent; the same prompt can fan out to several agents | `uzi ls`: model, status, diff stats (+n/-m), address, prompt; `-w` refreshes every second | `uzi checkpoint <agent> "msg"` commits and **rebases onto your current branch** | not described | `kill <agent>`, `kill all` | `portRange` in `uzi.yaml` (e.g. 3000-3010) with `$PORT` in `devCommand`; how ports are handed out and collisions: not stated | manual |
| **Gas Town** (https://github.com/gastownhall/gastown) | per agent ("polecat") a git worktree "hook"; work items are git-backed "beads"; roles Mayor (plans), Witness (watches agents, cleans sessions), **Refinery (per-rig merge queue)** | `gt feed --problems` classes agents as working, idle, stalled, zombie, "GUPP violation" | polecats finish with `gt done` and **never push to main**; the Refinery batches merge requests, runs gates on the **merged stack**, lands the batch if green, **bisects** if red, then fixes inline or re-dispatches | not described | Witness manages session cleanup; worktree removal not detailed | `scheduler.max_polecats` caps concurrent workers; default unlimited; aims at 20-30 agents, no benchmarks | escalation levels P0-P2 to Mayor and human |
| **YYLO** (https://github.com/yylo-dev/yylo) | task start freezes the target SHA and makes a branch + worktree, hydrates dependencies before reporting WORKING | per-task state | `merge land` composes one immutable task source in a private detached candidate, then updates the target with an expected-old-ref check; if the target moved, recompose and recheck; ledger update is separate and retryable | a conflict stays private to its task and never blocks an unrelated task; never reset/stash/force to get past it | planned, reversible | tests are explicit project checks, not scheduled by merge | `task finish` checks scope, dirty files, runtime, requirements, validation and needs a clean committed tip; push to a remote is a separate authority |
| **Orbi** (https://github.com/orbi-build/orbi) | claims an `ai-ready` issue: branch + worktree from a frozen `origin/main` SHA | issue labels (`ai-blocked`) | runner pushes and opens a PR; an independent review session checks it; merge needs CI green on the latest base; if base moved and no conflict the runner merges base in and waits for CI again | conflicts or an outside push send the PR back to review; "AI never merges or pushes protected branches" | not stated | not stated | independent reviewer; human decides on unrecoverable failures |
| **fanout** (https://github.com/Breadstick-Crumbs/fanout) | add-on for parallel Claude Code and Codex sessions, each on a worktree | `fanout status`: per session branch, commits, files, flags | `fanout rehearse` merges every branch on a scratch copy, runs the tests once, and **names the branch that broke it** (`BROKE after money`, `FLAKY`, `BASE FAILS`) | **conflict radar**: lists files two sessions both change, with a dry-run merge (needs git 2.38+; the page does not name the command); `CLASH a <-> b: file` when two plans own the same file; refuses a new session whose task duplicates a live claim (about 15 s and 1.2 cents per check) | not covered | sessions share ports and databases (stated limit) | not CI, does not fix flaky tests |
| **foremerge** (https://github.com/naw103/foremerge) | worktrees; shared state in SQLite under the git common dir | intents and claims | does **not** merge; sequence is intent, claim, commit, publish ChangeSet, validate, accept (`refs/foremerge/accepted/<id>`), then ordinary git or PR | agents declare scoped operations (`symbol:Foo=replace`); overlapping `replace` vs `extend` gives a HIGH finding; "claims warn, they never lock"; admits it can miss synonyms | not covered | none | acceptance needs a clean worktree and validation |
| **Claude Code worktrees and background agents** (https://code.claude.com/docs/en/worktrees.md, https://code.claude.com/docs/en/agent-view.md) | `claude --worktree name` makes `.claude/worktrees/<name>` on branch `worktree-<name>` from the default branch (`worktree.baseRef` fresh or head); background sessions move into a worktree before their first edit; subagents can use `isolation: worktree`; `.worktreeinclude` copies `.env` | `claude agents`: groups Ready for review, Needs input, Working, Completed; PR label `#1234` with colours for checks and review | session commits and pushes the branch, may open a **draft PR**, "never pushes to main/master, force-pushes, or merges" | none built in; docs only advise one owner per file | clean worktree removed on exit; dirty one prompts; a periodic sweep removes subagent and background worktrees older than `cleanupPeriodDays`, but never one holding changed files or unpushed commits, nor an unbackgrounded session's; `git worktree lock` while running | each session uses quota independently; idle sessions' processes stop after about an hour | isolation is enforced by tool checks that block edits, cwd and git redirects into the main checkout (but not `cp`/redirects) |
| **Claude Code agent teams** (https://code.claude.com/docs/en/agent-teams) | lead + teammates in one working directory unless worktrees are used (experimental); shared task list with dependencies and file-locked claiming; mailboxes | task states pending, in progress, completed, blocked | not a merge tool | "two teammates editing the same file leads to overwrites: give each its own files" | team config removed at session end; tasks stay on disk | 3-5 teammates advised; cost scales linearly | `TeammateIdle`, `TaskCreated`, `TaskCompleted` hooks (exit 2 blocks); plan approval before implementing |
| **Cursor** (https://cursor.com/docs/configuration/worktrees) | worktree per agent; `/best-of-n` runs one task on several models, each in its own worktree | agents window | `/apply-worktree` brings changes into the main checkout (conflict handling: not described) | not described | cleanup on an interval, **default cap 25 worktrees per machine**, oldest first; `/delete-worktree` | not addressed (ports, databases) | best-of-n only compares |
| **Codex app and cloud** (https://learn.chatgpt.com/docs/environments/git-worktrees, https://learn.chatgpt.com/docs/cloud) | app: worktree in `$CODEX_HOME/worktrees`, **detached HEAD** by default, "Create branch here" to name it; cloud: a workspace per task from a shared environment | app: per chat; CLI lists cloud tasks | handoff moves a chat and its code between Local and worktree; cloud: commit or open a PR | one branch per worktree (git refuses a second checkout); no merge docs | **keeps the 15 newest managed worktrees**, never one in use or pinned, saves a snapshot before deleting and offers to restore | cloud: network allowlists, scoped secrets; CPU and time not documented | review changed files and checks before commit |
| **GitHub Copilot coding agent** (https://docs.github.com/en/copilot/concepts/agents/coding-agent/about-coding-agent) | Actions runner or cloud sandbox; one branch and **one PR per task** | session logs, shared sessions | PR; Agent Merge can "Watch and fix" failed workflows and merge conflicts on a PR | by an agent on the PR | session data kept 28 days (Actions) | **59-minute cap** on an Actions session | branch protection and rulesets can block it; humans review the PR |
| **Devin** (https://docs.devin.ai/get-started/devin-intro) | per session machine with Shell, IDE and Browser; tasks from Slack, Linear, API, CLI; CLI `/handoff` sends a task to a cloud Devin | session progress steps | draft PRs for review | not found | not found | not found; CLI subagents (https://docs.devin.ai/cli/subagents.md) have **no filesystem isolation** and docs do not say how conflicts are handled | PR review by a human |
| **Jetski / Google Antigravity** (see 1.2) | subagent workspace modes `inherit`, `share`, `branch` (isolated worktree) | Agent Manager and inbox; subagent panel | merge-back not documented | not documented | killed subagent's temporary worktrees are removed | nesting depth 10 | review policies, plan artifacts |

Other tools in the list worth knowing, not studied in depth: Aperant ("AI-powered merge", automatic conflict resolution when integrating into main, up to 12 terminals; the 2.x app is in maintenance mode, https://github.com/AndyMik90/Aperant), scion (Google Cloud Platform: containers plus worktrees or clones per agent, `scion delete` removes agent, container and worktree, https://github.com/GoogleCloudPlatform/scion), Mercury CLI (worktrees with "file leases", mechanism not described on its page, https://github.com/Whq02/MercuryCLI), claude-bulkhead and Concord MCP (collision hooks and claims, https://github.com/dooly6276/claude-bulkhead, https://github.com/Get-Concord-AI/concord-mcp; I did not read them).

### 1.2 Jetski

- **What the name is.** Public sources do not confirm it. A reverse-engineering write-up of Antigravity's binary reports the internal codename "Jetski" (paths such as `third_party/jetski/...`, a `jetski-server.corp.goog` flag) and Hacker News comments use it for Antigravity; an anonymous insider claim is unverified. See https://hn.jakechampion.name/reader/https://alokbishoyi.com/blogposts/reverse-engineering-browser-automation.html and the search results at https://runtimewire.com/article/google-s-antigravity-binary-reportedly-contains-four-model-codenames-and-agent-t. The user's reading (Jetski is Antigravity's internal name) is likely correct. **(inferred)**
- **Public design.** The Agent Manager is "a surface to spawn, orchestrate, and observe multiple agents working asynchronously across different workspaces" (https://developers.googleblog.com/build-with-google-antigravity-our-new-agentic-development-platform/). Agents leave **Artifacts** (task lists, plans, screenshots, recordings) that the user comments on; review policies (for example "request review") stop the agent after planning. Antigravity 2.0 is the standalone Manager app, with "multiple workspaces and worktrees" (Product Hunt page, found through search).
- **Parallel isolation.** Subagent docs (https://www.antigravity.google/docs/subagents): a parent starts concurrent subagents with `invoke_subagent`; the workspace is chosen per call: `inherit` (parent's), `branch` ("an isolated Git worktree"), `share` (shared directory storage). The parent keeps full access to its subagents' workspaces. States are running, idle (wakes on a message) and killed (temporary worktrees cleaned up, transcripts stay). Nesting depth is capped at 10. The page **does not say how worktree changes get merged back or how conflicts are handled**, and gives no cap on concurrent subagents.
- **Local check (read-only).** `agy --help` has no worktree flag; it has `--project`, `--new-project`, `--add-dir`, `--sandbox`, `--remote-agent` and subcommands `acp`, `agents`, `mcp`, `plugin`, `remote-control`. `agy changelog` mentions `run_workflow` (a Python script that fans out to many subagents in parallel or stages and combines results) and a background request that generates "a conversation title, worktree name, or commit message", which suggests the CLI itself names worktrees **(inferred)**. The existing agy-written note `~/.gemini/antigravity-cli/brain/9b8e5649-.../jetski-and-flotilla-gaps.md` (not independent evidence, it is a model's own summary) lists the same three subagent workspace modes but describes `share` as a `.git`-sharing working copy and `branch` as a full clone, which differs from the public page; it also names a `swarm` mode with a `swarm_monitor` watchdog, Artifacts with inline review comments, and a permission engine (Deny > Ask > Allow, sandbox, per-project presets). I could not confirm any of that publicly.
- **Takeaway for flotilla.** Jetski's strong parts are review artifacts and per-agent workspace modes. Its public docs show no merge queue, conflict radar or cleanup policy, so there is nothing to copy for integration; the board-level inbox is what flotilla already has.

## 2. Patterns that work, and the failure modes they report

### 2.1 Patterns seen in several tools

1. **One task, one workspace, one branch, one PR/merge unit.** Conductor ("workspace is the unit of delegation, the branch and PR the unit of integration"), Copilot (one PR per task), Orbi, YYLO, Claude Code background sessions. Workspace creation freezes a base SHA (YYLO, Orbi) or branches from the default branch (Claude Code `baseRef: fresh`).
2. **Workers never land on the protected branch.** Gas Town polecats, Claude Code background sessions, Orbi ("AI never merges or pushes protected branches"), Copilot. A separate process or a human lands the work.
3. **Land through a queue that tests the combined code.** Gas Town Refinery (batch, test the merged stack, bisect on failure), fanout `rehearse` (all branches on a scratch copy, name the culprit), YYLO (recompose when the target moved, expected-old-ref update), Orbi (CI green on the latest base). GitHub's merge queue follows the same idea (general knowledge, not fetched).
4. **Conflicts go back to the author.** Orbi, Conductor ("ask an agent to resolve, rerun tests"), Copilot Agent Merge. The agent that wrote the change has the context. Only Aperant claims automatic AI resolution at integration.
5. **A conflict radar before merge time.** fanout's overlap and dry-run merge, foremerge's declared intents, Concord claims. Advisory ("claims warn, they never lock") beats locks, since locks block legitimate work and tasks have hidden ordering dependencies (a commenter on https://dev.to/gaganaryan/how-i-run-20-claude-code-agents-in-parallel-without-git-conflicts-4hmg).
6. **A status line per workspace.** uzi (`+n/-m`, status, address), Claude Code (state groups, PR colour), Conductor (Checks tab), fanout status (branch, commits, files, flags), Gas Town (`--problems`: stalled, zombie).
7. **Cleanup has safety rules, a cap and a way back.** Claude Code never sweeps worktrees with changed files or unpushed commits, uses `git worktree lock` while running, and marks the worktrees it created so it never removes one it did not make. Codex keeps 15, never deletes one in use or pinned, and snapshots before deleting. Cursor caps at 25 per machine.
8. **Review gates are separate steps, not the same agent.** Orbi's independent reviewer, Conductor's diff comments sent back, Claude Code `TaskCompleted` hooks, YYLO's `task finish` check of a clean committed tip.
9. **Concurrency caps.** Gas Town `max_polecats`, Claude agent teams "3-5 teammates", practitioner reports of 3-4 as the ceiling a person can supervise (https://medium.com/@koriigami/running-parallel-claude-code-agents-on-a-single-codebase-927d70e7349d and search results, anecdotal).
10. **Dedicated checkout for the live thing.** Claude Code enforces that an isolated session cannot edit the main checkout (tool checks on edits, cwd and git redirects). Nobody documents "deploy from a checkout no agent touches", but it follows from pattern 2 **(inferred)**.

### 2.2 Failure modes reported

- **Silent overwrites in a shared directory** (two agents on one file, one's work vanished): https://dev.to/battyterm/5-lessons-from-running-ai-coding-agents-in-parallel-53on. Worktrees move conflicts to merge time, they do not remove them.
- **Vague tasks produce incompatible changes** (three agents told "refactor the backend": nothing merged cleanly) and **duplicated work** when agents pick from a backlog (same source). fanout's duplicate-claim check and a visible one-task-per-agent board are the fixes reported.
- **Cascading failures**: one agent changes a shared interface and two branches break. Requiring a green test exit before merge cut "agent broke something" by about 80 percent in that author's account (anecdotal).
- **Merge conflicts can cost more than running tasks sequentially** (practitioner reports found through search, anecdotal). Overlap is best caught at task assignment, not at merge.
- **Stale and half-finished worktrees accumulate.** The reason Codex, Cursor and Claude Code all cap or sweep them, and why Vibe Kanban has `DISABLE_WORKTREE_CLEANUP` for "orphan and expired workspace cleanup".
- **Shared ports and databases** collide across worktrees. fanout lists it as a known limit; uzi adds a port range per agent; Cursor's docs do not address it.
- **Agents drift or loop** (one spent an hour on the wrong approach; another sat in a retry loop). Gas Town's Witness and `--problems` view and uzi's auto-confirm exist for this.
- **Agents declare "done" when it only looks right**, so a gate must run code, not trust the claim.
- **Quota and cost scale linearly** with sessions (agent teams docs).
- **A product built only on "N worktrees plus a kanban" can fail commercially** (Vibe Kanban sunsetting, Crystal deprecated). **(inferred; the READMEs give no reasons.)**
- Nobody in the sources documents **CPU overload from several full test suites at once**, which is this machine's biggest cost. It has to be designed here; only Gas Town's `max_polecats` and Copilot's 59-minute cap are in the neighbourhood.

## 3. Plan for flotilla

### 3.1 Target workflow

```
task (card)                          user or manager
  |
workspace  = git worktree `~/flotilla-wt/<name>` on `flotilla/<name>`, from a recorded base SHA (current main tip)
  |         board shows: session, branch, dirty files, ahead/behind main, conflict radar, state
work        author runs targeted tests only, commits, rebases on main when the radar says so
  |
ready       author calls `flotilla ready` (clean tree, committed tip, reviewer subagent done, targeted run ids)
  |         serve checks: clean, ahead>0, trial merge into main is clean; else it refuses and tells the author why
integrate   merge queue in serve: batch of non-overlapping ready branches, squash each as one commit onto a temp branch in a
  |         serve-owned integration worktree, ONE combined full suite under the resource budget, then land on local `main`
deploy      one click or `flotilla deploy`: dedicated live checkout moves to the new main, build, restart serve with the toast
  |
push        only on the user's word, one approval per push (button or chat; see question 4)
cleanup     merged branch + clean worktree + session stopped: pruned after a grace period, tip kept as an archive ref
```

### 3.2 Who does what

| Concern | `flotilla serve` (deterministic, no model) | Integrator agent (a normal session) | Author session | User |
|---|---|---|---|---|
| Workspace facts (dirty, ahead/behind, merged) | computes, caches in memory, shows | reads through the CLI | reads its own | looks |
| Conflict radar | trial merges and file overlap, alerts the pair | not needed | rebases when alerted | looks |
| Ready check | verifies clean tree, committed tip, clean trial merge | no | calls `flotilla ready` | no |
| Queue order and batching | decides (FIFO, user can reorder, dependencies) | no | no | may reorder |
| Combined suite | runs in the integration worktree under the budget lease, tracked as a run | no (reads the log when red) | no | no |
| Land on local main | fast-forwards with expected-old-ref, logs `land` | no | no | optional approval, see 3.4 |
| Failure handling | bisects, names the culprit, sends it back to its author | triages unclear failures, flaky tests, base failures | fixes its branch | no |
| Conflicts the author cannot resolve, docs consistency (`behaviour.md`, `api.md`), commit message wording | no | does it, in its own workspace | helps | decides disputes |
| Deploy | runs the steps (build, restart) on the user's click or setting | may drive it by calling the same command | no | clicks |
| Push to origin | never by itself | only after the user's word | never | approves each push |

Rationale: the mechanical path (trial merge, combine, test, land) has no judgement in it, and a bottleneck that is a person-like agent doing it by hand is the pain. The agent is called only for exceptions (serve sends it a `tell` with the state and the failing log). This also respects the rules: serve runs `git` and the suite as subprocesses like it already runs `screen`, runs no LLM, and writes only to the event log and to git through narrow commands in a worktree it owns; agents still never write the DB.

### 3.3 Board features

1. **Workspaces page and session chip**: one row per workspace: session (link), repo, branch, base SHA, last commit time, `dirty N`, `+A / -B` against main, state badge (`active`, `idle`, `ready`, `queued`, `landing`, `landed`, `stale`), conflict badges (`conflicts with main: 2 files`, `overlaps with <session>: file`). A Sessions-table column and a chip in the session header show the same.
2. **Queue panel**: ordered list, per entry its checks and state, the batch's suite run with its progress bar (the existing tracked-run view), buttons Reorder, Hold, Remove, Land (if approval is on), Deploy, Push.
3. **Stale triage**: filter `stale` shows merged and clean worktrees (safe to prune), dirty ones, unmerged ones with commits, orphans (no session), with a dry-run list and a Prune button that refuses anything not clean and merged unless the user confirms each one.
4. **Machine panel**: current load, suite slots in use and waiting, who holds them, leased ports.
5. **CLI and tools** (so agents and the page share one path): `flotilla workspaces` (JSON), `flotilla ready`, `flotilla queue`, `flotilla suite`, `flotilla port`, `flotilla deploy`, `flotilla prune`. Tools go through the existing socket and MCP tools, agent-neutral; nothing branches on the driver.

### 3.4 Merge queue design

- **Entry.** `flotilla ready [--summary T]` from the session (or the page's Ready button). Serve records `workspace_ready {session, head, base, evidence}` and refuses with a reason if: tree dirty, no new commits, tip not committed, trial merge into main conflicts (the reason names the files and tells the author to rebase). Evidence is advisory text and run ids; it is not trusted (agents say "done" too early). The check that counts is the combined suite.
- **Order.** FIFO by ready time. The user can move an entry (drag), mark `hotfix` (front), or set `after <session>` for a known dependency. Two entries whose trial merge conflicts with each other are never in the same batch: the first lands, then serve re-runs the radar against the new main and alerts the second author to rebase (YYLO: a conflict stays private to its task).
- **Batch and combined suite.** Serve builds a batch of up to K ready, non-overlapping entries (K default 3; K=1 when the queue is short). In the integration worktree (`~/flotilla-wt/_integrate`, owned by serve, no agent works there) it resets a temp branch `flotilla/queue/<id>` to main's tip and squash-merges each member as its own commit (so main keeps one commit per fix, as AGENTS.md requires). It then runs the full suite once, holding the full-suite lease (3.6). A suite run on 3 combined branches costs 3.5 minutes instead of 10.5 minutes of separate runs and tests the code that will actually be deployed.
- **Land.** On green, `git update-ref refs/heads/main <tip> <expected-old>`. If main moved meanwhile (the user committed there, or another batch landed) the batch is recomposed and re-run (YYLO's expected-old-ref pattern, Orbi's "CI green on the latest base"). Landing is local only. A setting says whether it needs a click: default **auto-land**, because local main is reversible through the reflog and nothing leaves the machine; the user may switch it to `approve`.
- **Failure.** On red, serve first checks whether main itself is red (`BASE FAILS`: run the suite on main's tip, or reuse the last green result for that SHA; if red, pause the queue and alert the user, nobody is blamed). If the batch has more than one member it bisects by stack prefix (run members 1..k/2; at most log2 K extra runs, Gas Town's approach), names the culprit, sends it back to its author with the failing log (as an alert), removes it from the queue, and re-forms a batch from the rest. A failure that passes on one rerun of the same commit is marked `FLAKY` and logged without blaming anyone (fanout's flag). If bisect cannot pin one member (an interaction between two), both are sent back and the integrator agent is told.
- **Approvals (user's gates).** Three explicit gates, each configurable and logged as an event: land (default auto), deploy (default needs a click, because it restarts serve and shows the toast to every open page), push (always needs the user; one approval is one push). Question 4 asks whether a button click on the page counts as "the user's word" for a push; until answered, push stays with the integrator agent after the user says so in chat, as today.
- **Why not make the integrator the queue.** The queue is a state machine and a suite run; an agent doing it burns tokens waiting, can be interrupted by its context filling, and is a single point where all progress waits. The agent keeps the work that needs judgement.

### 3.5 Conflict radar

- **Per workspace, against main.** `git merge-tree --write-tree --name-only main <branch>` (git 2.38+, here 2.53). Exit 1 plus a `CONFLICT` list means it would conflict; exit 0 and a tree id means clean. This also detects "already merged": if the result tree equals `main^{tree}`, the branch adds nothing, which is the squash-safe test the 180-branch repo needs (28 of 180 are `--merged` today). `git rev-list --left-right --count main...<branch>` gives ahead/behind.
- **Pairwise between workspaces.** Cheap first step: intersect `git diff --name-only <merge-base>..<branch>` sets plus the dirty files from `git status --porcelain=v2`. For pairs that overlap (and only those) run `git merge-tree --write-tree <A> <B>`. With ten active workspaces that is at most 45 pairs and, in practice, a few trial merges. Dirty uncommitted files count as a soft overlap warning (only file names, no trial merge, since `merge-tree` needs commits).
- **When it runs.** In the poller, per workspace, when its HEAD, index or main changed (cheap `rev-parse` plus a stat of `.git/worktrees/<name>/index`), debounced to 30 s per workspace, with a timeout, `nice` and a small concurrency of 2 so 90 stale worktrees never make the poll slow. Stale workspaces are refreshed every 10 minutes or on demand. `merge-tree --write-tree` writes loose objects; `git gc --auto` is enough, and I would measure object growth in phase 2.
- **What it says.** Facts go on the board. A **new** pair overlap or a new conflict with main also sends one alert to the sessions involved (never repeated until the state changes, using the existing alert path that does not need a graph edge): "your branch now conflicts with main in a.py; rebase" or "overlaps with session X in b.py; talk to X". This is advisory, as in foremerge and fanout, and never blocks work.
- **Planned overlap (later).** At `new session` time compare the task text with live workspaces' changed files (fanout's duplicate-claim check, costs a model call); optional, phase 8.
- **Limits.** It sees textual conflicts only. Semantic breakage (two edits that merge clean and fail together) is found by the combined suite, which is why the queue exists.

### 3.6 Worktree lifecycle and cleanup

- **Creation.** The New session dialog and `flotilla new --repo` keep working, with fixes: branch from the repo's `main` tip (or a chosen base) rather than whatever HEAD is checked out, record the base SHA in the `workspace_new` event, handle an existing branch by offering to reuse it, copy gitignored files listed in a `.worktreeinclude` (Claude Code and Codex use the same file), run a per-repo setup command (`uv sync`), and lock the worktree while its session runs (`git worktree lock`, as Claude Code does). Repo config lives in one place per repo (base branch, setup, suite, deploy commands), for flotilla itself and any other repo a session uses.
- **States.** `active` (a running session's cwd is inside it), `idle` (session stopped, no commits for N days), `ready`, `queued`, `landed` (a `land` event, or the content test in 3.5), `stale` (landed or idle with nothing unsaved), `removed`. State is derived from events plus git facts; only transitions caused by decisions are events (`workspace_new`, `workspace_ready`, `queue_*`, `land`, `workspace_removed`), folded in `log.py` and listed in `docs/api.md`. The git facts themselves (dirty, ahead/behind) are recomputed observations, so they stay in serve's memory like `run_live`, not in the log.
- **Cleanup rules.** Prune only when: the worktree is clean, nothing untracked, its branch is landed or contains nothing new (3.5), no running session has its cwd inside it, and the session has been stopped for the grace period (default 3 days). Before removal serve writes `refs/flotilla/archive/<name>` at the branch tip (kept 30 days, as Codex keeps a snapshot) so a mistake is undoable. Dirty or unmerged worktrees are never removed without an explicit per-item confirmation. Serve never touches a worktree it cannot tie to a flotilla workspace (Claude Code's marker idea) unless the user lists it in the triage view. A soft cap (default 30 workspaces, Codex 15, Cursor 25) shows a warning rather than deleting.
- **One-time backlog.** The 113 stale worktrees get the triage report in phase 1, then a bulk dry-run and prune in phase 4.
- **Disk.** Worktrees duplicate `.venv` and `node_modules` (424 MB for one; 4.6 GB total) while the disk is 97 percent full. Setup should hardlink from the uv cache (default) and reuse `frontend/node_modules` through a per-repo option only if testing proves it safe; do not symlink dependencies (Cursor's docs advise against it).

### 3.7 Shared-resource budget

The harm is real and specific: a full suite uses all 64 workers, and two at once gave load 90 to 150 and random failures. The biggest lever is a process change, then enforcement.

1. **Process change: authors run targeted tests; only the queue runs the full suite**, once per batch on the combined code. Update `AGENTS.md` step 3/4 accordingly. This removes most concurrent full suites without any code.
2. **Suite lease in serve.** A socket op `lease {class, want}` returning `{workers, wait}`. Classes: `full` (queue first, then agent-requested; at most one at a time), `targeted` (default 8 workers, several at once). Capacity = `FLOTILLA_SUITE_CAPACITY`, default 75 percent of cores. A `full` grant is `min(capacity*0.6, free)`, never below 16. Grants shrink with measured load: workers = clamp(capacity - (load1 minus the load flotilla leases itself), 4, want). Waiters are shown on the board with position and estimate. A lease ends when the process exits or the session stops (serve checks the pid), so a dead run never holds it.
3. **Make plain `pytest` obey.** In flotilla's own `conftest.py`, the xdist hook `pytest_xdist_auto_num_workers` (a real xdist hook) asks serve for a lease when `FLOTILLA_ID` is set and no lease env is present; otherwise it uses the current behaviour. `flotilla suite run [--full|files...]` is the explicit wrapper and also registers the run as a tracked run with a progress bar. Agents have full host access, so this is advisory enforcement (convention plus defaults), and a wrapper on `PATH` is not proposed. For other repos the same plugin is a snippet. Question 6 asks whether this belongs in the repo's conftest or in the user's local, git-ignored setup.
4. **Scratch-serve ports.** `flotilla port` leases a free port from a range (default 18100-18999) to a session, released when it stops (uzi's `portRange` and `$PORT` idea; its collision handling is not documented, so serve does the bookkeeping here). The contract tells agents to use it for any scratch serve, with a temp `FLOTILLA_HOME` under `/tmp/flotilla-<session>`. Existing tests already pick their own port.
5. **Quota and concurrency caps.** `max_active_workspaces` per repo (default 6) and a board warning when more than 4 sessions are in `working`; this mirrors "3-5 teammates" and Gas Town's `max_polecats`. It is a warning first, a refusal only if the user turns it on.
6. **Out of scope here:** shared databases of other repos (the art ETL repos use Mongo); fanout lists this as an unsolved limit.

### 3.8 Deploying from a dedicated checkout

- **Layout.** `~/flotilla-live` is a git worktree of the repo, detached at the deployed commit, with its own `.venv` and built `frontend/dist`. No session folder is set to it; the board marks it `live` and the workspace view refuses to create sessions there. `FLOTILLA_HOME` stays `~/flotilla` (state, `graph.json`, `.env`), which `server.py` already allows. `~/flotilla` stops being a place where `git checkout <branch>` happens. Later the home can move to `~/flotilla-home`, but that is a separate, user-decided change because runners keep sockets in `state/run/`.
- **Deploy command.** `flotilla deploy [<sha>]`: refuse if the sha is not on main or the user did not approve (3.4), then in `~/flotilla-live`: `git checkout --detach <sha>`, `uv sync`, `npm run build`, back up `graph.json`, `flotilla deploy-notice` (the roadmap's toast, 3 s), quit the `flotilla-serve` screen by id, start `flotilla up` with the existing bind. Then it checks the HTTP code, the log tail and that every session is listed as before, and logs `deploy {sha, result}`. These are today's AGENTS.md steps made one command; a frontend-only change keeps the no-restart path.
- **Runners and `bin/flotilla`.** Sessions' `PATH` starts with `~/flotilla/bin`. Changing it to the live checkout needs a session reload, which belongs to the user, so phase 5 ships the checkout and deploy but leaves PATH alone and says so on the board (the existing "stale flotilla code" marker already shows who runs old code).
- **Who restarts serve.** Serve cannot restart itself safely in the middle of a request; `flotilla deploy` is run by the CLI (from the page's button through a small helper, or by an agent when the user said deploy), not inside serve's process. This matches the existing practice with `screen -S ... -X quit` followed by `flotilla up`.

### 3.9 Questions for the user (they change the design)

1. **Auto-land to local main** after a green combined suite, or a click each time? (Proposed: auto, because local main is reversible and unpushed.)
2. **Deploy**: a click each time (proposed), or auto after every land? Auto would restart serve many times a day and toast every open page.
3. **Who resolves conflicts at ready time**: the author (proposed, with serve refusing ready and naming files) or an integrator agent?
4. **Push**: does a click on the board count as "the user's word"? If not, the integrator agent keeps pushing after the user says so in chat.
5. **Other repos**: should the queue handle the art repos (GitLab, MRs, remote CI) too, where landing means an MR rather than a local fast-forward? The plan keeps repo config generic but only builds the local path first.
6. **The suite-lease plugin** in flotilla's own `conftest.py` (generic, shared with any clone) or in the user's local overlay like the progress plugin?
7. **Existing 113 worktrees**: can serve prune the ones that are merged and clean after the dry-run, or only list them?

## 4. Phases

Each task is independently shippable. Sizes assume one implementer session working with the usual spec, test-writer and review; S is 1 to 2 days, M is 3 to 5, L is 1 to 2 weeks. Every behaviour change starts in `docs/behaviour.md`, new events go in `log.py` and `docs/api.md`, and the full suite is run once, in the background.

### Phase 1 (S, high value): Workspaces on the board, read-only, with stale triage

- **Goal.** Answer "which session works in which worktree and branch, is it dirty, ahead or behind, merged?" and give the 113 stale worktrees a triage list.
- **Behaviour.**
  - Serve finds workspaces: a session's `repo` and `branch` (already in the model) plus `git worktree list --porcelain` for every repo any session used, mapping a session to the worktree that contains its cwd; unmatched worktrees are `orphan`.
  - Facts per workspace: dirty and untracked counts, ahead/behind main, last commit time, merged-or-empty by the tree test (3.5), locked, size. They are kept in memory, computed with a timeout and low priority, active workspaces every 30 s on change, stale ones every 10 minutes.
  - Surfaces: `flotilla workspaces` (JSON, works inside sessions), `GET /api/workspaces`, a Workspaces page with the stale triage groups (safe to prune, dirty, unmerged with commits, orphan), a Sessions-table column and a header chip.
  - No writes and no new events: the page only reads.
- **Depends on.** Nothing.
- **Why first.** It is read-only, so it cannot hurt a live session, and every later phase reads these facts.

### Phase 2 (S to M, high value): Conflict radar and alerts

- **Goal.** Find conflicts before merge time.
- **Behaviour.** Phase 1's poller adds the merge-tree trial merge against main, the file-overlap pass between active workspaces, and trial merges for overlapping pairs (3.5). The page shows badges and a "Conflicts" filter. A **new** conflict or overlap sends one alert to the sessions involved (an alert, not a peer message, so no graph edge is needed), recorded as a `radar_alert {a, b, files, kind}` event so it is not repeated and replay is unchanged. A setting turns alerts off per session.
- **Depends on.** Phase 1.
- **Check.** Measure `merge-tree` time and loose-object growth on this repo with 10 workspaces before shipping; if it exceeds budget, lengthen the debounce.

### Phase 3 (S to M, high value; independent of 1 and 2): Suite lease and load-aware workers

- **Goal.** Stop concurrent full suites from overloading the machine.
- **Behaviour.** `lease` socket op with classes `full` and `targeted`, capacity and load-aware grants (3.7), a `flotilla suite run` wrapper that registers a tracked run and waits visibly for a slot, and `flotilla port` leases. Flotilla's `conftest.py` uses `pytest_xdist_auto_num_workers` to take a lease when run inside a session. The board shows the Machine panel. New events: `lease_granted` and `lease_released` are not needed (the lease is live state, kept in serve's memory like runner state), but a `lease_wait` summary per run goes into the existing run record. `AGENTS.md` and the contract text change: authors run targeted tests, the full suite runs through the lease.
- **Depends on.** Nothing. Can run in parallel with phases 1 and 2.

### Phase 4 (M): Ready flag and workspace lifecycle

- **Goal.** A shared definition of "ready", branches from the right base, and safe cleanup.
- **Behaviour.**
  - `flotilla ready` and the page's Ready button, with the refusals in 3.4. Events `workspace_new {session, repo, path, branch, base}` and `workspace_ready {session, head, base}`.
  - New worktrees branch from main's tip or a chosen base, reuse an existing branch on request, and honour `.worktreeinclude` and a per-repo setup command.
  - Prune action following 3.6 (per item, plus a bulk "prune everything safe" after a dry-run list), archive ref, `workspace_removed` event, soft cap warning.
  - Stop and Forget of a session mention its workspace state in their confirmation ("branch has 3 commits not on main").
- **Depends on.** Phase 1. Benefits from 2 (the ready check uses the trial merge).

### Phase 5 (M): Deploy from a dedicated checkout

- **Goal.** No agent works in the checkout the live serve runs from; deploys are one command.
- **Behaviour.** `~/flotilla-live` worktree, `flotilla deploy [<sha>]` with the steps in 3.8, `deploy {sha, result}` event, the toast (builds on the roadmap's `deploy-notice` item), the board marks the live checkout and refuses sessions there. `AGENTS.md` "The live board" section is rewritten around the command.
- **Depends on.** The roadmap's `deploy-notice` (small). Otherwise independent.

### Phase 6 (L): Merge queue, mechanical path

- **Goal.** Remove the integrator as a manual bottleneck for the normal case.
- **Behaviour.** Queue state machine in serve (3.4): ready entries, ordering and user reorder, batching of non-overlapping entries, integration worktree, squash commits per member, combined suite under the full lease and as a tracked run, `update-ref` landing with expected-old, recompose on a moved main, red handling with `BASE FAILS`, bisect, `FLAKY`, send-back alerts. Events `queue_enter`, `queue_run`, `queue_result`, `land`, `queue_hold`. Queue panel on the board. Land gate setting (auto or approve).
- **Depends on.** Phases 3 (lease) and 4 (ready). Phase 5 is not required, but the queue's output is what phase 5 deploys.
- **Risk.** Biggest phase; ship in two steps: (a) queue with batch size 1 and manual Land, (b) batching, bisect and auto-land.

### Phase 7 (S to M): Integrator agent hooks and approval gates

- **Goal.** The integrator handles only exceptions, and the user's gates are explicit.
- **Behaviour.** A `role: integrator` session type (prompt in `prompts/`) that serve tells when: a conflict between ready branches persists, a red suite has no culprit, the base is red, or a batch is waiting for approval. It reads the queue through the CLI and works in its own workspace, never in the integration or live checkouts. Gates for land, deploy and push become board buttons with the exact commits shown; the push gate follows the answer to question 4. Every gate decision is an event.
- **Depends on.** Phase 6.

### Phase 8 (later, each optional)

- Duplicate-task check at session start (fanout style, one model call, shows the overlapping workspace).
- Checkpoints: a git ref per turn for diff and rollback (existing roadmap idea).
- Per-session sandbox and path rules, a separate decision from this plan (existing roadmap idea).
- Queue for repos where landing means a GitLab MR (question 5): open the MR, watch the pipeline, merge on approval.
- Concurrency cap refusal (3.7 item 5) if warnings prove insufficient.

### Suggested order and parallelism

Phases 1, 3 and 5 touch different code and can start together in separate workspaces (which is itself the use case). Phase 2 follows 1. Phase 4 needs 1. Phase 6 needs 3 and 4. Phase 7 needs 6. The first two ship in about a week of one implementer's time and fix the two most visible pains: not knowing who works where, and finding conflicts late. Phase 3 stops the random test failures and could replace phase 2 as the second phase if the failures are the more urgent pain; the user should say which.

## 5. Rules check (AGENTS.md)

- **SDK-only:** nothing types into a screen; serve talks to git, the suite runner and sockets. The integrator is an ordinary session.
- **Serve is the only writer of `flotilla.db`:** every new fact is an event appended by serve; tools and the CLI call the socket. Git facts that can be recomputed are not logged.
- **New state is a new event type, folded in `log.py`, listed in `docs/api.md`:** `workspace_new`, `workspace_ready`, `workspace_removed`, `radar_alert`, `queue_*`, `land`, `deploy`.
- **Agent-neutral above drivers:** workspaces, radar, queue and leases use `FLOTILLA_ID`, the socket and the CLI; no driver branching. The page shows only what exists for the session (a session without a repo has no workspace row).
- **Live sessions belong to the user:** the plan never stops or reloads a session; prune refuses worktrees of running sessions; the PATH move waits for the user's reload.
- **Behaviour first:** each phase starts as a `docs/behaviour.md` change, and the choices above (auto-land, content-based merged test, lease as advisory) go into `docs/decisions.md`.
- **Never modify protected instruction directories.** If the process change in 3.7 item 1 should reach other repos, that is a note for the user to put in their own docs.

## 6. Sources

Primary docs fetched: https://github.com/andyrewlee/awesome-agent-orchestrators, https://github.com/smtg-ai/claude-squad, https://www.conductor.build/docs/workflow, https://github.com/BloopAI/vibe-kanban, https://github.com/stravu/crystal, https://github.com/imbue-ai/sculptor, https://github.com/dagger/container-use, https://github.com/devflowinc/uzi, https://github.com/gastownhall/gastown, https://github.com/yylo-dev/yylo, https://github.com/orbi-build/orbi, https://github.com/Breadstick-Crumbs/fanout, https://github.com/naw103/foremerge, https://github.com/AndyMik90/Aperant, https://github.com/GoogleCloudPlatform/scion, https://github.com/Whq02/MercuryCLI, https://code.claude.com/docs/en/worktrees.md, https://code.claude.com/docs/en/agent-view.md, https://code.claude.com/docs/en/agent-teams, https://code.claude.com/docs/en/common-workflows, https://cursor.com/docs/configuration/worktrees, https://learn.chatgpt.com/docs/environments/git-worktrees, https://learn.chatgpt.com/docs/cloud, https://docs.github.com/en/copilot/concepts/agents/coding-agent/about-coding-agent, https://docs.devin.ai/get-started/devin-intro, https://docs.devin.ai/cli/subagents.md, https://developers.googleblog.com/build-with-google-antigravity-our-new-agentic-development-platform/, https://www.antigravity.google/docs/subagents.

Secondary (anecdotal, treat as opinion): https://dev.to/battyterm/5-lessons-from-running-ai-coding-agents-in-parallel-53on, https://dev.to/gaganaryan/how-i-run-20-claude-code-agents-in-parallel-without-git-conflicts-4hmg, https://medium.com/@koriigami/running-parallel-claude-code-agents-on-a-single-codebase-927d70e7349d, the Jetski codename reports linked in 1.2.

Local: this repo's `README.md`, `AGENTS.md`, `docs/behaviour.md`, `docs/design.md`, `docs/api.md`, `docs/roadmap.md`, `flotilla/server.py` (`add_worktree`), `flotilla/lifecycle/git_work.py`; `agy --help`, `agy changelog`; `git merge-tree` checked in a temp repo.

Not verified: Conductor scripts and ports, container-use `cu merge`, Mercury file leases, Devin parallel limits and merge handling, Cursor conflict handling at apply, any public statement about how Antigravity merges subagent worktrees back.
