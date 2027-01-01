# Drivers: adding an agent system

Every agent driver must inherit from `Driver` in `flotilla/drivers/base.py`. Above `flotilla/drivers/`, no feature may target a single driver or branch on a driver name. Declare metadata, capabilities and hooks on `Driver` and use the `DRIVERS` registry.

Each session runs one driver inside its runner. The drivers are `claude` (the Claude Agent SDK), `antigravity` (`agy acp`, the Agent Client Protocol), `codex` (`codex app-server`), and `opencode` (`opencode acp`).

## OpenCode ACP

Install OpenCode on the PATH inherited by Flotilla. Configure the provider, model,
and permissions in OpenCode. It reads the session directory’s `AGENTS.md` and
other project configuration through its usual startup path. For LiteLLM, use
OpenCode’s provider settings and reference a trusted environment variable for the
API key. See the [OpenCode provider guide](https://opencode.ai/docs/providers).

```bash
uv run flotilla new deepseek-test --driver opencode --dir /path/to/checkout
```

Open the CLI-created session in the board to chat, answer pending tool permission
prompts, or interrupt its current turn. Stop closes OpenCode, and Resume attaches
to the saved OpenCode conversation ID. Flotilla records the visible transcript
in its own state. The board reads the model selector from ACP config options and changes it with `session/set_config_option`. A background `opencode models --verbose` lookup supplies context windows and token prices. Missing metadata leaves estimates unknown.

The ACP driver keeps calls with incomplete arguments provisional by call ID. It
records one tool use when usable `rawInput` arrives, then sends any buffered
output snapshot with that tool’s metadata. A pending shell call with only
working directory metadata waits for command arguments. If a call ends first,
the driver records its stored input and then its terminal result.

With OpenCode 1.19.6, set `permission.bash` to `"ask"` for Bash commands to
reach Flotilla Guardrails. Any native allow rule for a command skips the ACP
permission request for that command. Keep `permission.external_directory` set
to `"deny"` in the OpenCode trial. OpenCode enforces that policy before its
Bash permission check.

With Guardrails Off, the driver selects `allow_once` for a well-formed ACP
`execute` permission request with a known command, without a host lookup or
board prompt. Under Observe or Ask, it matches the command on the request with
`rawInput` on a tool update for the same call ID and turn. It sends `Bash`, the
full command, and the tool’s resolved working directory to `guardrail_check`.
OpenCode 1.19.6 uses `workdir` to select the shell directory. An update with
only `cwd` establishes the working directory if it resolves to the ACP session
root, where OpenCode runs Bash by default.
Under Observe or Ask, approvals use ACP’s `allow_once` option. An Ask hit
shows Allow and Deny, and an unavailable check leaves a manual one-time
permission prompt. Interrupt, Stop, turn end, and ACP exit cancel pending
checks and close permission prompts. External-directory and edit requests
that reach ACP use OpenCode’s native permission flow.

New, resume, load and fork attach Flotilla stdio MCP for board sessions and
optionally codebase memory. Disposable handoffs omit the board server.
OpenCode accepts images, peer input and headless delegates. Delegate access
checks apply to ACP permission requests. Configure OpenCode to ask for
restricted operations because native auto-approval bypasses ACP.

Snapshots store board history and the native conversation reference. The first
launch of a restored copy or child requests `session/fork` with its own working
directory and servers. Keep the original in OpenCode storage for future restores.

## Startup instructions

| Driver | Flotilla instructions on startup and resume |
|---|---|
| Claude | The Claude Code preset takes the current file as `append`. |
| Antigravity | `session/new` takes the current file as `_meta.antigravity.systemPrompt.append`. Ordinary resume retains the creation instructions. The first resume of a child fork appends the child contract. |
| Codex | `thread/start`, `thread/resume` and `thread/fork` take the current file as `developerInstructions`. |
| OpenCode | The first ACP prompt includes neutral identity guidance and the contract. A child receives changed instructions once. Ordinary resume omits the block. |

Without a file the driver omits the extra instructions. The task is a separate user input. The ordered board tool definitions come from `tools_for` and depend on role and delegate visibility. Runtime transport settings and provider instructions are outside this comparison.

Antigravity retains the creation instructions. In a native system prompt after resume, the original contract appeared immediately before the updated resume contract, while the file held one copy. The different versions identify the two sources. Sending the file again on the first resume therefore duplicates the contract. Reload still rebuilds the file and refreshes the MCP servers. Changed instructions reach a fresh conversation. Existing sessions continue to receive graph alerts and can query `peers()`.

To replay this with the ACP fake, start worker A in an empty project with peer B and codebase memory off. Send `ping`, stop, resume the saved ID, reload twice and send `pong`. Count `# Speaking contract (flotilla)` and `## The tools` separately. At `7cc73425` each file and startup append was 12,424 bytes with one heading and one body. Modeling the observed native retention gives 24,848 contract bytes and two of each marker on resume. With the static peer description and the fix, each file and the creation append have 12,430 bytes, each resume adds zero, and the same model gives one heading and one body throughout. Both user prompts contain only the requested words. These byte totals cover contract text alone, excluding provider instructions and separators.

## The interface (`flotilla/drivers/base.py`)

A driver is a class registered in `flotilla/drivers/__init__.py`. It receives a `SessionConfig`:
- `session_id`, `cwd`, `serve_socket`;
- `model`, `effort`;
- `append_file`, the prompt file to append;
- `role`, `add_dirs`, `flotilla_id`, `resume`;
- `native_auto_compact`, the effective built-in compaction policy for a normal runner launch;
- Delegate launches carry the selected model, optional inherited `effort` (Claude SDK options or Codex `turn/start`) and `codebase_memory` from the independent board switch `delegate_codebase_memory`. The latter defaults off and requires full access and an installed executable. Follow-ups reuse the choices saved at launch. Claude, ACP and Codex add the memory instructions alongside the server. ACP load restores the server list while retaining the original conversation instructions.
- `codebase_memory`, whether to attach the built-in `codebase-memory-mcp` stdio MCP server when resolved via `FLOTILLA_CODEBASE_MEMORY_BIN` or `PATH` (default On at board level when installed, gracefully skipped when uninstalled, and always skipped on `handoff=True`; install the binary with `curl -fsSL https://raw.githubusercontent.com/DeusData/codebase-memory-mcp/main/install.sh | bash`).

### Commands (async)

| Command | Must do |
|---|---|
| `start(config)` | apply the driver’s startup instructions and available tools, continuing the conversation when `config.resume` |
| `resume(session_ref)` | interrupt if busy, stop, start again resuming |
| `send(text, images)` | a user message; `images` is `[(media_type, bytes)]`; may be called while busy (queue it or pass it on) |
| `send_with_ref(text, images, ref)` | what the runner calls: `send` with the user send id `ref` (`u…`, or null for the terminal and the startup prompt); the base class drops `ref` and calls `send`, and a driver that queues inputs itself overrides it to report `ref` in `input_queue` |
| `peer(text, meta)` | deliver `<flotilla-peer from kind id>text</flotilla-peer>` (meta has `from`) or `<flotilla-alert kind>` as a user turn |
| `interrupt()` · `stop()` · `set_model(model)` | as named; a later resume keeps the model |
| `set_effort(effort)` | switch the effort for the rest of the session, a later resume keeping it; the base class raises `DriverError` (capability false) |
| `answer(question_id, answers)` · `open_questions()` | answer an agent's question or permission prompt (raise `NoQuestion` if there is none) |
| `set_native_spawn(mode)` | apply `allow` (default), `ask` or `off` to subsequent native spawns |
| `set_guardrails(mode)` | set `guardrails_mode` (`"off"`, `"observe"`, or `"ask"`, default `"off"`) |
| `subagent_send(agent_id, text, send_id)` · `stop_subagent(agent_id)` | `subagent_send` returns `"hook"` if it holds the text for the running subagent itself, `"main"` if it forwarded it through the main agent; raise `DriverError` when not supported |
| `retry_subagent_send(agent_id, text, send_id)` | replay a queued send after reload. The default calls `subagent_send`. Antigravity keeps a pending forward on the hook receipt path until the parent accepts it. |
| `running_subagents()` | the ids of the subagents known to be running (the base class: none) |
| `background_tasks()` | active background tasks (`{id, kind, command, waits_for, started_at}`, sorted by `(started_at, id)`; the base class: none) |
| `reload_work()` · `check_reload_work()` (async) | count of driver work a reload would stop (`len(running_subagents()) + len(background_tasks())` by default; `check_reload_work()` awaits an async scan for drivers whose work lives outside the event loop, e.g. Antigravity internal OOB subagents) |
| `movable_tools()` | the main agent's running calls `background_tool` can move, `{tool_use_id, tool, since}`, oldest first (the base class: none) |
| `background_tool(tool_use_id)` | move a running call to the background; return whether the agent moved it (`False` for a call it cannot move); an error of the agent is a `DriverError`; the base class raises `DriverError` (capability false) |
| `capabilities()` | the flags below |
| `chat_source(claude_home, session_id, state)` (classmethod) | the transcripts reader for chat, usage, harness and `tasks()` |
| `conversation_dir(claude_home, session_id, state)` · `save_snapshot(...)` · `restore_snapshot(...)` (classmethods) | snapshot hooks for Safe compact and restore |
| `native_conversation(state, session_id)` · `restore_reuses(src, session_id, agy_home)` (classmethods; the base class returns `None`) | the agent system's own id of the conversation a session runs, and the native id a restore of a snapshot would resume as it is (`None` when it makes a new one); Restore refuses when another board session has that id. Both read only and return `None` for unreadable files |

### Events (emitted to the runner, broadcast to subscribers)

| Event | Shape |
|---|---|
| `message` | `{message: item}`; the item is user, assistant, thinking, tool_use or tool_result, each with `ts` and `agent` |
| `delta` / `block_end` | live text: `{block: text\|thinking, index, text}` |
| `tool_output` | incremental live output for an open main-thread tool call: `{id, text}` (the runner attaches `tool`, `input`, and `truncated`, tail-capping each buffer and chunk to 32,768 chars across at most 16 concurrent open tools, never writing deltas to the transcript or event log) |
| `status` | `{busy, phase: idle\|model\|preparing\|tool\|retrying, detail?}`; `detail` is included only when non-empty and `phase` is `retrying` or `preparing` |
| `rate_limit` | `{rate_limit_type, status, utilization 0-1, resets_at}` |
| `question` | `{id, questions}` (with optional `kind: "permission"\|"question"`, `tool_use_id`, `tool`, `ts` for interactive driver prompts; questions carry `allowOther`, optional `isSecret`, and `{label, description?, optionId?, kind?}` options) |
| `question_closed` | optional `{id, reason: "answered"\|"cancelled", answer?}`; `answer` is present when `reason` is `"answered"` and no sub-question has `isSecret: true`, and omitted when secret or `"cancelled"` |
| `usage` | `{context{used, window, pct}, cost_usd}` |
| `models` | Optional `{models: [{id, name}], default: id or null}` when the driver has a catalog. Report model selectors accepted by that driver. Optional `default_known: false` marks a catalog whose default is unknown. Serve keeps the previous default if it is still listed. |
| `compact_context` | `{used}` confirms the latest completed context in tokens for automatic Compact, or null when unknown |
| `error` | `{text, ended?}`; `ended:true` ends the runner; the runner attaches `id` and `ts`, and user-initiated `interrupt()` does not emit `error` |
| `background_tasks` | `{tasks}`: active background tasks (`shell`, `monitor`, `cron`, `timer`, etc.) whenever they start, change, end or clear |
| `running_subagents` | `{ids}`: the sorted ids of the subagents known to be running (as `running_subagents()`), whenever that set changes: a start, an end, or the clear on reconnect/stop (emitted by Claude and Antigravity) |
| `reload_work` | `{count}`: updated driver count of running work a reload would stop (`antigravity` emits this when internal OOB subagent or background task work changes, always after `background_tasks` and `running_subagents`) |
| `subagent_delivered` / `subagent_forwarded` | `{ids}`: held subagent sends given to their subagent by a hook, or forwarded through the main agent instead |
| `movable_tools` | `{tools}`: the calls `movable_tools()` gives, whenever they change |
| `input_queue` | `{items}`: the inputs a driver that queues them itself holds for a later turn, oldest first, each `{kind: user\|peer\|alert, ref}` (`ref` the user send id, the peer message id, or null for an alert, a wakeup or a send without id), whenever the queue changes (a put, a take into a turn, a clear on start); drivers that pass input directly into the running turn (Claude, or Codex when `turn/steer` accepts the input) do not add those items to `input_queue`, while Codex still emits `input_queue` when queueing for a new turn or falling back from a non-steerable turn |

Drivers emit the status phases above alongside `delta` and `block_end`. The runner and RunnerLink derive the live `typing` phase from non-whitespace reply text while in `model`, and extract a live 1-line `thinking_detail` heading from `delta(block="thinking")` while in `model` without emitting extra `status` events. A thinking delta, block end, or explicit status ends `typing`; `block_end`, leaving `model`, starting a new turn, or disconnecting clears `thinking_detail`.

Antigravity reports the ACP model catalog from session creation and resume responses. The initial selection on creation is the default. A resumed selection is specific to the session. Claude uses the catalog returned with SDK initialization when available. Codex reads its app-server's model list in the background. The runner retains the latest report for new subscribers. A missing or unreadable catalog leaves the last known list available, with built-in suggestions for drivers that have never reported one.

### Capabilities

`streaming`, `images`, `questions`, `subagents`, `native_spawn`, `native_auto_compact`, `interrupt_subagent`, `recent_subagents`, `tasks_cover_reload_work`, `delegates`, `interrupt`, `set_model`, `set_effort`, `usage_left`, `thinking`, `compaction`, `snapshots`, `fork`, `compact_clear`, `background_tool`. The page shows a feature only when its flag is true, and a missing flag counts as false.

| | claude | antigravity | codex | opencode |
|---|---|---|---| --- |
| streaming, interrupt, peer_input | yes | yes | yes | yes |
| images, set_model | yes | yes | yes | yes |
| questions (interactive driver prompts answered on the board; sessions use `ask_user` for agent questions) | yes (`AskUserQuestion` and guardrail prompts) | yes (ACP permission prompts) | yes (`item/tool/requestUserInput` and app-server command/file approval prompts) | yes (ACP permission prompts) |
| thinking | yes | yes | yes | yes |
| compaction | yes | no | yes | no |
| subagents | yes | yes | no | no |
| native_spawn | yes | yes | no | no |
| native_auto_compact | Default, Custom %, Off | Default, Custom % | Default, Custom tokens | no |
| interrupt_subagent (stop cuts off the current tool) | yes | no | no | no |
| recent_subagents (count recent transcripts as active) | yes | no | no | no |
| tasks_cover_reload_work (legacy tasks reply covers all reload work) | yes | no | no | no |
| delegates (driver-selectable runs via flotilla tools, Agents tab) | yes | yes | yes | yes |
| usage_left | yes | yes (`agy -p "/usage" --output-format json`) | yes (`account/rateLimits/read`) | no |
| set_effort (Claude: effort is a start option, so it reconnects resuming the conversation) | yes | no (no ACP call for it) | yes (subsequent turns) | no |
| snapshots, fork (Safe compact and restore) | yes | yes | yes | yes |
| compact_clear (Safe compact with a private continuation handoff) | yes | yes | yes | yes |
| background_tool (move a running Bash or Agent call to the background) | yes | no (ACP has no such request) | no | no |

**Private handoffs.** All four drivers use a disposable snapshot for one summary turn. Codex disables MCP and uses a temporary read-only sandbox. Antigravity requires an independent copy of the native conversation database. It resumes the copy without board or codebase memory servers, denies tool requests and removes the temporary conversation after the turn. If the copy cannot be made, Safe compact reports the missing handoff and Switch agent can use a transcript excerpt.

**Native agent settings.** A driver exposes `NATIVE_AUTO_COMPACT` with its allowed modes,
unit and range. Claude sends Custom and Off through the SDK startup settings overlay.
Antigravity passes its Custom percentage in `AGY_CLI_AUTO_COMPACT_OVERRIDE`, and Codex
passes its Custom token threshold as `model_auto_compact_token_limit`. The harness
applies its own threshold caps. Default uses the native settings stack. The
`native_retention(config, days)` hook reads the driver's retention setting or sets it
when a day count is supplied. Claude uses `cleanupPeriodDays` and the other drivers
report manual cleanup. Safe compact has separate capabilities and controls.

**Delegate clients.** Each driver can host a headless delegate selected by the caller. Older runners support only Antigravity delegates until Reload picks up the new clients. The delegate uses the caller's flotilla identity and can query delegate results. Starting, resuming, or stopping another delegate requires the calling session. The runner persists the delegate's driver and native conversation ID and writes a normalized transcript for the Agents tab. Claude applies tool hooks and permission callbacks. Codex uses the selected sandbox mode for its thread and turns. Antigravity uses ACP permissions and retains its ACP session ID for existing runs.

Switch agent starts a new conversation on the chosen driver. The opening message comes from the source conversation’s handoff. The board reads model choices from the target driver’s reported catalog and uses its capabilities and usage windows after the switch.

### Native subagent spawning

Check owner and child calls before Guardrails. Claude intercepts exact `Agent` and `Task` in the long-running PreToolUse hook even under bypassPermissions. Antigravity checks child stops first, then `invoke_subagent`, `run_workflow` and `swarm` with `action == "add"`. Ask emits a fresh permission ID per call for board or Telegram. Off denies immediately.

The Antigravity hook returns `force_ask` without waiting for input. The following ACP permission consumes the matching tool call ID or a compatible same-tool FIFO entry when both lack IDs. Metadata expires after 30 seconds. Missing or ambiguous matches and missing original `allow_once` or `reject_once` choices cancel the request. The current Codex app-server integration has no verified trusted spawn veto. Monitoring remains independent.

## Transcripts

The chat, usage and harness readers expect Claude's transcript format: JSONL records of type user, assistant, attachment and system, with `message.content` blocks and `message.usage`.
- **Claude** already writes it, to `~/.claude/projects/*/<session id>.jsonl`. `SessionTranscripts.tasks()` reads `<claude_home>/tasks/<session id>/*.json` in numeric id order.
- **Antigravity** writes a normalized copy itself, to `state/antigravity/<session id>.jsonl`. User and peer messages, assistant text, tool_use and tool_result, and model records in the same format, so the same readers work. `AntigravityTranscripts` observes raw untruncated `Run update_steps` / `update_steps` `tool_use` blocks from `self.main` during `Transcript.update()` (resetting on `Tail` restart/truncation, ignoring subagent and delegate transcripts, staging updates and publishing `self._tasks` atomically on completion) and exposes them via `tasks()` with `done`/`completed` mapped to `completed` alongside `in_progress`, `skipped`, `failed`, and `pending`: each valid call replaces the checklist, `steps: []` clears it, scope is per conversation (`session_id`), and existing sessions work immediately after a serve restart with no runner reload. `AntigravityTranscripts` also discovers native `invoke_subagent` subagents read-only from `$FLOTILLA_AGY_HOME/brain/<acp_sid>/.system_generated/subagents/*.json` and normalizes each `transcript_full.jsonl` incrementally in memory (`AgySubagentTranscript`). Running ones surface via `running_subagents()` into Doing → Subagents, Overview `subagents`, and `phase == "subagents"` (never duplicated in `background_tasks`).

- **Codex** writes normalized chat, tools, reasoning summaries and usage to `state/codex/<session id>.jsonl`. `CodexTranscripts.tasks()` returns `[]`.

The chat reader makes `turn` items (the cost of each turn, `docs/api.md`) from the assistant records that have a `message.usage`, by their `message.id`, `message.model` and `message.usage`. Claude and Codex chats get them: Codex writes cumulative `usageOnly` assistant records per turn segment (advancing to `codex-usage-<thread>-<turn>-<segment>` on each mid-turn steer so each steered segment keeps its own non-overlapping delta), so its turns have no call count and take their context from `usage.context.used`. Antigravity records each planner step with usage and reconciles the remaining tokens at turn end.

A new driver does the same: either point `chat_source` at the agent's own transcript, or write a Claude-compatible one.

## Board tools

Tools are defined once in `flotilla/coordination/tools.py`; a call becomes `{"op":"sdk_tool", id: FLOTILLA_ID, tool, args}` on serve's socket. How a driver exposes them:
- **in-process,** like the Claude driver, which runs an SDK MCP server;
- **over stdio MCP,** by starting `python -P -m flotilla mcp-tools --role <role>` as an MCP server for the agent. Antigravity passes it in ACP `mcpServers`. It inherits `FLOTILLA_ID` and `FLOTILLA_HOME` from the runner.

Serve applies the board tool output limit for both transports. Large results arrive in the usual text content block as a JSON descriptor containing `total_bytes`, `preview`, and the path of a file under private serve state. The original success or error status is preserved. Native driver tools, live output chunks and third-party MCP results use their existing paths.

`mcp-tools` speaks the legacy MCP protocol: it answers `server/discover` with -32601 and accepts `initialize` 2025-11-25.

## Adding one

1. Write `flotilla/drivers/<name>.py` with a `Driver` subclass. Map the agent's protocol onto the commands and events above.
2. Register the class in `DRIVERS` and set `DISPLAY_NAME` and `PROCESS_NAMES`. CLI and API choices follow the registry. The page keeps separate session and delegate lists in `frontend/src/entities/sessions/model.ts`. Update the applicable lists, display names and model suggestions there.
3. Provide `chat_source` (see Transcripts above).
4. Declare defaults, rate-limit windows and optional hooks on the subclass. Set `DELEGATE_SUPPORTED` only if the driver implements `delegate_client`. The `delegates` capability controls whether a session can launch delegates.
5. Tests: write a fake of the agent's CLI (see `tests/sdk_fake.py`, `tests/acp_fake.py`), add it to `tests/test_driver_contract.py`'s `DRIVERS`, and make the contract scenarios pass. A scenario whose capability the driver lacks is skipped.

## The Claude driver (`drivers/claude.py`)

- **Options:** `ClaudeSDKClient` with:
  - `cli_path` = `which claude`;
  - `permission_mode="bypassPermissions"`;
  - `disallowed_tools=["AskUserQuestion"]` (sessions use `ask_user`);
  - `setting_sources` user, project and local (without them `CLAUDE.md` and memory don't load);
  - the `claude_code` system prompt preset with the prompt file appended;
  - `include_partial_messages`;
  - `can_use_tool`;
  - the board tools in-process, plus optional stdio MCP server `codebase-memory-mcp` (`command`, `args: []`, `env: {"FLOTILLA_ID": "", "FLOTILLA_NAME": ""}`) when `codebase_memory.resolve_command(config)` finds the binary (retained across `resume` / `set_effort`, omitted on `handoff=True` or missing binary);
  - `hooks`: `PreToolUse` (matcher `Bash|Edit|MultiEdit|Write|NotebookEdit|^Agent$|^Task$`, `timeout=86400`, omitted for handoffs, checking native spawns and evaluating host guardrails on Bash and file writes), `PostToolUse`, and `SubagentStop` (for subagent sends).
- **Resume:** reconnect with `resume=<session id>`.
- **Sending:** images are base64 image blocks in the user message. A send while busy is absorbed into the running turn.
- **Questions:** `AskUserQuestion` is disallowed in `options()`; `can_use_tool` / `answer` stay for sessions on older runners (intercepting `AskUserQuestion`, emitting `question` and waiting for `answer`). Under guardrails `ask` mode, `PreToolUse` emits a canonical `kind: "permission"` `question` event and awaits `answer()` (returning `{}` on Allow or `permissionDecision: "deny"` on Deny or cancellation via `interrupt()`, `resume()`, `disconnect()`, `stop()`, turn end, or pump exit, leaving `AskUserQuestion` untouched).
- **Rate limits:** from `RateLimitEvent.raw.unifiedWindows`, one event per window.
- **Moving a call to the background:** `background_tool` sends the CLI's `background_tasks` control request with the call's `tool_use_id` through the SDK's private `_query._send_control_request` (claude-agent-sdk 0.2.182 has no public method; 10 s timeout); the CLI answers `backgrounded` true or false. Any exception (an error answer, a timeout) becomes a `DriverError`. The movable calls are the main agent's foreground `local_bash` and `local_agent` tasks (`is_backgrounded: false` in `task_started`, whose tool_use has no parent agent), from their `task_started` until `task_updated {is_backgrounded: true}`, their end, their tool_result or a disconnect. A moved Bash task then shows as a background task; a moved Agent stays a running subagent.
- **Subagents:** a subagent runs from its `TaskStartedMessage` until a `TaskNotificationMessage` or a `TaskUpdatedMessage` with a terminal status for its task id, which is its agent id. `subagent_send` holds the text for a running one. The `PostToolUse` hook input has `agent_id` for a subagent's tool calls (none for the main agent's); the hook returns the held texts as `hookSpecificOutput.additionalContext`. The `SubagentStop` hook returns them as `{"decision": "block", "reason"}` unless `stop_hook_active`. Each text is framed as `Message from the user, sent to you from the flotilla board while you work: <text>`, several joined by a blank line. Texts still held when the task ends, or on resume or stop, are queried as `<flotilla-forward>` blocks, one per send. A subagent not running gets its text as a `<flotilla-forward>` block at once.
- **Turn end:** a `ResultMessage` ends the turn (idle, usage report), except a task-notification prelude while a query the driver sent awaits its result: `num_turns` 0, not an error, `origin.kind` `task-notification` (claude-agent-sdk parses `origin` into `ResultMessage.origin`). A resumed CLI sends it once, after a `TaskNotificationMessage` per background task the old process left (status `stopped`, "Orphaned by a previous Claude Code process exit..."), and only then runs the query's turn, which ends with its own result. The prelude emits nothing and leaves the interrupt suppression as it is. With no query awaiting it ends the turn as any result does, which changes nothing on an idle session. If the real result never comes, the session stays busy until an Interrupt or a Reload, and a handoff fails by its `HANDOFF_SECONDS` timeout.
- **Turn errors:** `interrupt()` and `resume()` suppress emitting `error` for the resulting cancellation `ResultMessage`; real `ResultMessage(is_error=True)` failures still emit `error`.

## The Antigravity driver (`drivers/antigravity/`)

Antigravity and OpenCode share `base.AcpTransport` for JSON-RPC, update routing,
permission replies and process shutdown. Both use the ACP image and edited-path
helpers in `base.py`. Antigravity's `_AcpSession` adds session negotiation, replay
suppression during delegate loads and a local hook socket. OpenCode uses the
transport directly and has its own update filter.

- **Protocol:** ACP JSON-RPC 2.0 over the stdio of `agy acp --stdio --dangerously-skip-permissions [--add-dir D]`.
- **Start:** `initialize`, then `session/new`, or `session/resume` with the ACP id saved in `state/antigravity/<id>.json`. `mcpServers` always carries `flotilla` at index 0 and appends `codebase-memory-mcp` (with empty `FLOTILLA_ID`/`FLOTILLA_NAME`) at index 1 when `codebase_memory.resolve_command(config)` succeeds. `_has_live_command_child_sync` ignores `codebase-memory-mcp` machinery alongside `mcp-tools`.
- **Turns:** `session/prompt` runs turns one at a time; user sends, peer messages, alerts and wakeups wait in one FIFO queue, reported as `input_queue` (wakeups as `alert`). At startup, both `AntigravityDriver` and `AcpDelegateClient` idempotently install the `flotilla-midturn` `PreInvocation` hook plugin under `$HOME/.gemini/config/plugins/flotilla-midturn/` (suppressing `OSError`) and pass a per-subprocess `0600` Unix socket via `FLOTILLA_AGY_MIDTURN_SOCK` (when unset, the hook immediately prints `{}` and exits `0`). While an `AntigravityDriver` turn is active and un-interrupted (`_in_turn` and not `_interrupted_turn` or `_stopping`) and `PreInvocation` matches `conversationId == _acp_session_id`, the driver pops contiguous text-only user/peer/alert items from the head of the queue (stopping before any image-bearing send or wakeup), flushes open live text, appends their `user` JSONL records, updates `input_queue`, and returns `{"injectSteps": [{"userMessage": ...}, ...]}`. Items not consumed mid-turn (or when no later `PreInvocation` fires) run sequentially via `session/prompt`.
- **Native children.** The socket routes hooks by `conversationId` even while the parent is idle. `PreInvocation` injects pending user messages in order. `Stop` can continue a `NO_TOOL_CALL` finish once when `continuationActive` is false. A stopping child gets a denial at every `PreToolUse` and termination at `PreInvocation`. The running-set scan clears the request on exit. A hook commits child delivery or parent forwarding after writing its reply. A retried send to an exited child follows the same receipt path as a child that exited with messages waiting. Delegates ignore `Stop`. Reload older runners to enable these controls.
- **Turn errors:** `session/prompt` emits `error` before `status: idle` on a non-empty `result.error`, an abnormal `stopReason` (anything other than `end_turn`, or `cancelled` when `interrupt()` was not called), a JSON-RPC error response, or trailing `⚠` warning text (`extract_warning_error`) not followed by a tool call or non-`⚠` text; trailing text flushed outside a turn, or read from the transcript by a poll, the idle flush or at a turn's start or end, is checked the same way. A warning seen from both the stream and the transcript raises one error.
- **Other calls:** `session/cancel` interrupts, `session/set_model` switches the model, `session/close` stops.
- **Updates:** `agent_message_chunk` and `agent_thought_chunk` stream as text and thinking deltas. A change of block type flushes the previous block. `tool_call` and `tool_call_update` with `status == "pending"` stash the pending tool and emit `status {busy: true, phase: "preparing", detail: <tool>}` without emitting `tool_use` until execution starts (`in_progress` or terminal), when `tool_use` and `tool_result` are emitted; `usage_update` becomes context.
- **Usage:** each model call agy writes to its transcript (a `PLANNER_RESPONSE` line with `input_tokens`, `cache_read_tokens` and `output_tokens`) becomes a `usageOnly` record in `state/antigravity/<id>.jsonl` as the transcript is read, message id `agy_<acp sid>_<step>`, with the latest `usage_update` context, so the session's Usage tab, turn line and cost count its tokens at the Gemini list prices. At a turn's end, what `session/prompt`'s usage reports beyond the calls read goes into one more `usageOnly` record; calls read later take from that first, so no token counts twice. A resumed session records the calls of its history written after the last one it recorded (none when it has recorded none, so old sessions are not counted all at once).
- **Outside-turn flush:** `session/update` chunks arriving outside a turn are debounced (`IDLE_FLUSH_SECONDS`, default 2 s) and flushed on quiet (closing with `"ended"` the still-open tools that have no line in the transcript, and returning to idle), or flushed at the start of the next turn before the new user record is written.
- **Out-of-band transcript sync:** the driver reads agy's own transcript, `$FLOTILLA_AGY_HOME/brain/<acp_id>/.system_generated/logs/transcript_full.jsonl`, read-only, and stores what the live stream didn't show. It never loads or closes the conversation from a second process.
  - **Read:** while idle every `DB_POLL_SECONDS` (default 2 s), before a live item, at idle flush and at a turn's start and end. What the file holds before agy is spawned on a resume is history and is not shown. A stop or an unexpected exit reads once more after the process has ended, and only then closes calls without a result. Lines written while no runner ran are not copied.
  - **Items:** assistant texts, calls, their results, and errors as `⚠ <error>`. A result is the line at step i+1+k for call k of step i; a call without one ends `ended` once a higher step appears. Call ids are `agy_<acp_id>_<step>_<k>`. Names are as agy's ACP titles: the command, `File <path from cwd>` or `Run <name>`.
  - **Matching with the live stream:** calls match on input alone, texts ignoring whitespace (also split or joined), and each occurrence once. A live item matches lines until the end of the next turn. A line shown first matches a live item within two bounds: until `IDLE_FLUSH_SECONDS` after it was shown (for a call also after its result), and, as agy streams the steps done between turns again after the next prompt, a line shown since the previous turn's end matches until `IDLE_FLUSH_SECONDS` after the next `session/prompt` was sent.
  - **The DB** (`$FLOTILLA_AGY_HOME/conversations/<acp_id>.db`, read-only) is polled every `DB_POLL_SECONDS` alongside `$FLOTILLA_AGY_HOME/brain/<acp_id>/.system_generated/subagents/*.json` for active background steps (`status IN (1, 2) AND task_details IS NOT NULL`), running internal `invoke_subagent` subagents, step counts, and wakeups. `parse_agy_task_details` decodes protobuf `steps.task_details` using Python stdlib only into `{id, kind, command, waits_for, started_at}` (`cron`, `timer`, or `shell`) plus `is_daemon`, excluding orphaned steps snapshotted at startup. Running non-preexisting, non-woken, non-killed subagents (`state != "SUBAGENT_STATE_KILLED"`) surface in `running_subagents()` as sorted unique child conversation IDs (never in `background_tasks()`). Subagent and delegate DB signatures (`_DbSig = (count, max_idx, active_count, last_step_type, last_status)`) treat `status IN (1, 2, 8)` (`WAITING`, `RUNNING`, `GENERATING`) as active and, when `steps.step_type` exists, classify a conversation as finished only when `count > 0`, `active_count == 0`, and the highest-`idx` step is `status IN (6, 7)` (`CANCELED`/`ERROR`) or `(step_type IN (15, 17) AND status == 3)` (falling back to `count > 0 and active_count == 0` on legacy schemas lacking `step_type` or with `step_type IS NULL`). Running subagents live in `_running_subagents` and are excluded from `extra_oob_work` (which holds only unwoken finished subagents, unreadable directories, corrupt `.json` files, and unreadable DBs on tracked pre-existing/woken subagents), so `reload_work` equals `extra_oob_work + len(_bg_tasks) + len(_running_subagents)`; whenever `_bg_tasks` or `_running_subagents` changes, the driver emits `background_tasks` and/or `running_subagents` first and forced `reload_work` immediately after so `RunnerLink` never double-counts.
  - **Parked background turns:** when an active `session/prompt` turn has zero active non-background steps (`task_details IS NULL AND status IN (1, 2, 8)`), at least one non-preexisting non-daemon DB background task or running internal subagent, a finished `PLANNER_RESPONSE` (`step_type == 15, status == 3`) after both `_turn_start_max_idx` and `max(active_bg_idxs + running_sub_spawn_step_idxs)` (using `spawnStepIndex` when `int`, else `-1`), no open permission prompt, `not config.handoff`, and quiet for `min(PARK_SETTLE_SECONDS, DB_POLL_SECONDS)`, the driver parks the RPC without sending `session/cancel`: any still-open background tool call closes with `("running in background", False)` chronologically before the flushed assistant reply, `finish_startup_input()` runs, and status becomes `idle` (or immediately supersedes the parked RPC if prompts are queued). Queued/incoming prompts supersede the parked RPC into `_superseded_rpcs`, whose completion reconciles usage against its own `step_tokens` silently without emitting `idle` or `error`; autonomous wakeups (`agent_message_chunk`, new `tool_call`, `session/request_permission`, or DB `active_non_bg > 0`) unpark back to `busy` (while lone terminal `tool_call_update` notifications do not unpark or duplicate `tool_result`), and a clean un-interrupted completion of a previously parked turn snapshots finished subagents before refreshing background tasks so `reload_work` drops to `0` before `status: idle`. `interrupt()` while parked cancels the parked RPC cleanly without emitting `error`. `AcpDelegateClient` is unchanged and does not park.
  - **A running runner keeps its old code until Reload:** an Antigravity runner started before this change still runs `session/load` and closes from a second process until its own Reload by name. A serve restart does not change it.
- **Wakeups:** on the same poll, while idle or quietly parked (when `steps.task_details` exists with `step_count > 0` and `active_non_bg == 0`, or falling back to `_is_finished_sig` when `task_details` is absent), it also checks `brain/<acp_id>/.system_generated/messages/undelivered/` (with `<id>.json` and `read.json`) and `subagents/*.json` + `conversations/<sub_id>.db` read-only in a worker thread: it snapshots pre-existing state at start and finished subagents at turn start, ignores `MESSAGE_PRIORITY_LOW` and `SUBAGENT_STATE_KILLED`, defers automatic system subagent-idle notices while another awaited subagent is running, wakes at most once per high-priority message (`OOB_WAKE_PROMPT`) or finished awaited subagent set (`SUBAGENT_WAKE_PROMPT`, supporting revived DB signatures and skipping in-turn-delivered completions), and logs each wakeup as a `<task-notification>` notice without setting `Runner.ordinary_input`. While parked (`_parked_rpc is not None`), an actionable OOB wakeup observes a 1-poll grace (`_parked_oob_grace_rpc`) without marking messages/subagents woken or dropping `reload_work`, giving `agy` one `DB_POLL_SECONDS` cycle to wake natively inside the open `session/prompt` before falling back to a superseding wakeup on the next poll.
- **Rate limits:** One task coalesces periodic and turn-end refreshes. `agy -p "/usage" --output-format json` runs in the background after start, after each turn and every `FLOTILLA_AGY_USAGE_INTERVAL` seconds (default 600) while the session lives, idle or not; each bucket becomes a `rate_limit` event (`agy_<id>`). A turn error that matches "quota reached" (case-insensitive) is a quota `/usage` does not report: before the `error` event the driver emits a `rate_limit` event `agy_individual_quota`, `status: rejected`, `utilization: 1.0`, `resets_at` the error's time plus its "Resets in <duration>" (`1h47m32s`, `32s`, `1d 2h`), capped at 8 days and rounded to the second; without a readable duration it emits no `rate_limit` event. It is the cause of the session's limit error, so the limit ends at that reset.
- **System prompt:** send `_meta.antigravity.systemPrompt.append` on `session/new`. A forked child resumes its cloned database with the child contract and a precedence instruction for the current identity. Native resume retains the original instructions, so later resumes omit the append even if the file changed. The optional fork notice travels as a separate user input.
- **Delegates** use `AntigravityDriver` (also exported as `AcpDelegateClient`) for per-run ACP subagent processes spawned inside the caller session's runner (`delegates.py`). Each running delegate binds its own `FLOTILLA_AGY_MIDTURN_SOCK` hook socket so board sends queued via `DelegateManager.send(..., expect_running=True, send_id=...)` are injected mid-turn via `PreInvocation` (`conversationId == _acp_session_id`, flushing thought/text, appending non-internal `user` JSONL, emitting `subagent_delivered`, and resetting prior turn-answer and `child_wait` state) or delivered as the next `session/prompt` in the same `run_turn` (waking `_wait_for_async_work` immediately). `full` mode starts `agy acp --stdio --dangerously-skip-permissions`; `read` and `edit` omit `--dangerously-skip-permissions`, set `plan` / `accept-edits` mode, answer `session/request_permission` for read/search tools (anywhere in every access mode), `run_command`, and `mcp_flotilla_*`, cancel immediately on out-of-policy file writes, snapshot pre-existing active steps to ignore them and wait for new background steps/internal OOB subagents/messages (using `DB_POLL_SECONDS`, gating live non-`mcp-tools` command child waits strictly on active steps of the current turn up to `CHILD_WAIT_SECONDS` (`FLOTILLA_AGY_CHILD_WAIT_SECONDS`, default 600 s) before prompting the agent to stop the command or restart long-lived services detached (`setsid nohup … &`) and give its final answer or reply briefly that it is still waiting; after that reply, if still running it records a status note and waits another cap, if ended and the reply's turn made tool calls that reply ends `done` with no extra wake, and if ended with no tool calls it records the reply as a status note and sends one `COMMAND_FINISHED_WAKE_PROMPT` (`"The command has finished. Give your final answer."`, or subagent/OOB prompt only when those arrived) whose non-empty reply becomes final while empty falls back to the pre-wake answer; waking on async completion with `SUBAGENT_WAKE_PROMPT`, `OOB_WAKE_PROMPT` (only when an OOB message arrived), or `COMMAND_FINISHED_WAKE_PROMPT` (when a background step finished), and applying a bounded quiet window capped by `STUCK_STEP_SECONDS` only when no live child is tied to an active step so stuck steps do not block a non-empty answer), keep the last non-empty reply across wakeups, retry once when all replies are empty (failing with `"no answer"` if still empty), suppress replay updates during `session/load` on follow-up `delegate_send` resumes, and record usage into `state/delegates/<caller_id>/<d_id>.jsonl` while the turn runs: every `DB_POLL_SECONDS` it reads the new `PLANNER_RESPONSE` lines of agy's own transcript (`brain/<acp sid>/.system_generated/logs/transcript_full.jsonl`), each one model call with `input_tokens`, `cache_read_tokens` and `output_tokens`, and writes each step once as a `usageOnly` record (message id `agy_<acp sid>_<step>`) carrying the latest `usage_update` context. A context reported after its step was read is written on the next read, as the last step's record again (same id and tokens, so it counts once), or before any step as a record of no tokens (`agy_<acp sid>_context`). A resumed run skips the steps of earlier turns. At the turn's end the summed `session/prompt` usage only reconciles: a last `usageOnly` record holds what it reports beyond the steps already written (zero when they match) and the final context. The latest context is kept per run and goes out with `delegate_end`; while the turn runs, `delegate_result`, `delegates()` and the Agents tab read it from the transcript, as serve last read it. A running delegate's tokens and cost in `delegate_result` and `delegates()` are those its transcript has recorded so far. Its progress (`latest`, `steps`, `updated`) comes from the same transcript as serve reads it (`SubagentWatch`), in serve's memory only.
- **Questions & permission prompts:** ACP has no per-tool disallow list (`disableBuiltInTools` disables all built-in tools), so `initialize` sends `clientCapabilities: {}` (omitting `elicitation`), `elicitation/create` and other unknown server-to-client requests get JSON-RPC `-32601`, and preventing `ask_question` relies on the speaking contract. The `flotilla-midturn` plugin also registers a `PreToolUse` hook matching all tools for child stops and checking guardrails for shell and write tools over the same `FLOTILLA_AGY_MIDTURN_SOCK` socket: `AntigravityDriver._handle_pre_tool_use` checks child stops before native spawning and returns allow for remaining tools when guardrails are `off`, calls `guardrail_check` under `observe`/`ask`, and in `ask` mode stashes the `(rule, reason)` by `toolCallId` (30 s TTL, bounded FIFO fallback, cleared on turn end/stop/interrupt/resume) and returns `{"decision": "force_ask", "reason": ...}` (delegates allow this hook and apply their access policy at the ACP permission request). `session/request_permission` (with dict `params`, from flotilla guardrails or `guard.py --agy`) is handled interactively: `AntigravityDriver` pops any stashed guardrail reason to prepend `Guardrail (<rule>): <reason>\n`, normalizes its options (synthesizing Allow/Deny if missing/malformed, deduplicating `optionId` first-wins, disambiguating duplicate labels), stores the pending request synchronously, emits `question` (`kind: "permission"`, `allowOther: false`), and keeps it open until `answer()` sends `{"outcome": {"outcome": "selected", "optionId": ...}}` and emits `question_closed(reason="answered", answer=label)`, or until `interrupt()` / `stop()` / `resume()` / `_end_turn()` / unexpected exit cancels pending prompts (replying `{"outcome": {"outcome": "cancelled"}}` best-effort when alive) and emits `question_closed(reason="cancelled")`. Open permission prompts keep `_is_idle_for_wakeup()` false and suppress the outside-turn idle flush. `AcpDelegateClient` keeps its own non-interactive access-policy auto-response.
- **Snapshots:** saves `state/antigravity/<id>.jsonl` and `.json`, plus (when `$FLOTILLA_AGY_HOME/conversations/<acp_id>.db` exists) an `agy/` backup of that database, `brain/<acp_id>/`, and the `conversation_summaries` row. Restore writes a fresh Flotilla id and, when `agy/<acp_id>.db` is present, clones it under a new ACP session id (`trajectory_meta.cascade_id` updated), `brain/`, and summary row. Without `agy/<acp_id>.db` (or without `FLOTILLA_AGY_HOME`) the restore reuses the old ACP session id, so serve refuses it while another board session has that id.
- **Take over of an `agy` screen:** the conversation id comes from the `/proc/<pid>/fd` link to `presence/<id>.lock`. The CLI is signalled (SIGTERM, then SIGKILL after `EXIT_SECONDS`). Once its pid has ended (a zombie counts; one still alive 5 s after SIGKILL fails with 500 and nothing is resumed), `backfill_history` copies the history from agy's transcript into an empty or missing `state/antigravity/<id>.jsonl`, and the runner resumes the conversation through `session/resume`. Take over never loads the conversation and starts no other agy.
  - The history keeps each line's time and model. It lacks what the transcript lacks: commands' exit codes, executor errors and part of some long outputs. A history that can't be read or written does not stop the resume.
  - Refused with 409, before any signal: a conversation a board session has, running or stopped (`conversation <id> is already on the board as <name>`); a screen or conversation whose take-over is ending or starting (`take over of <screen> is already in progress`).
  - Another agy left open on that conversation (a second CLI, or an `agy acp` started outside flotilla) is not detected: close it before Take over. The runner's resume may cancel its pending steps, and each stop of the runner closes the conversation, which force-stops that agy's background tasks and subagents.

## The Codex driver (`drivers/codex.py`)

- Start `codex app-server` over stdio with the board's MCP server registered as `flotilla`. When `codebase_memory.resolve_command(config)` succeeds for a non-handoff session or enabled full-access delegate, `connect_app_server` also appends `-c` TOML entries for `mcp_servers.codebase-memory-mcp` (`command`, `args=[]`, `default_tools_approval_mode="approve"`, empty `FLOTILLA_ID`/`FLOTILLA_NAME`, plus `env_vars=["CBM_CACHE_DIR"]` when `CBM_CACHE_DIR` is in the environment). `wait_for_mcp` waits solely on `flotilla`, so `codebase-memory-mcp` never blocks startup. The speaking contract and role prompt are sent as developer instructions. New Codex sessions start with approval policy `never` and sandbox `danger-full-access`. A resumed thread uses its existing permissions. The runner waits for the flotilla MCP server to be ready before accepting turns. Calls to that server use flotilla’s board permissions.
- Approval policy switching for guardrails happens solely in `turn/start` (`approvalPolicy="untrusted"` under `observe`/`ask`, restoring `start_permissions.get("approvalPolicy") or "never"` when returning to `off`, omitting `approvalPolicy` otherwise so taken-over CLI threads keep their native policy; handoffs keep `never`). Server requests `item/commandExecution/requestApproval` and `item/fileChange/requestApproval` (using `changes` cached from `item/started(fileChange)` with `grantRoot` fallback) are dispatched asynchronously without blocking `read()`: guardrail-managed turns auto-accept safe/`observe`/`off` actions and prompt Allow/Deny (`accept`/`decline`) on `ask` hits. With Guardrails Off, regular board threads whose startup response reports `approvalPolicy: "never"` and sandbox type `dangerFullAccess` also reply `{"decision": "accept"}` once per request, including requests from native children and requests between turns. Other requests outside guardrail-managed turns surface native approvals as `question(kind="permission")`. In `observe` mode, `item/completed(fileChange)` runs a non-blocking `guardrail_check` once if no approval request arrived for that item.
- Interactive `item/tool/requestUserInput` requests emit `question` events with `kind: "question"`. Answers send `{"id", "result": {"answers": {<q.id>: {"answers": [<text>]}}}}` under the same stdio write lock used for approval responses. Secret sub-questions (`isSecret: true`) omit the answer from `question_closed` and are redacted in runner logs. Questions in handoff runs, mismatched-thread or malformed user-input requests, and unsupported methods such as `mcpServer/elicitation/request` receive JSON-RPC `-32601`.
- A `serverRequest/resolved` notification for the thread cancels the matching approval check or open prompt without replying. It is handled before active-turn filtering and matches the exact request ID type and value. Interrupt, stop, resume, turn completion, and app-server EOF cancel outstanding approval checks and close open prompts. Lifecycle cancellation sends `-32000` for open prompts while the child process is alive.
- User text, uploaded images, peer messages and alerts run in arrival order. While a normal turn is active and steerable with an empty queue, mid-turn sends (serialized by `_send_lock`) deliver directly via `turn/steer` without interrupting the turn, recording the user block immediately and advancing `ThreadUsage`'s billing segment so post-steer usage does not double-count. If `turn/steer` reports a turn-completion race (`no active turn` / mismatch), a non-steerable turn (`activeTurnNotSteerable` / `-32601`, marking `turn.steerable = False`), or if `interrupt()` was called (`turn.steerable = False`), the input falls back cleanly to `input_queue` and starts via `turn/start` without emitting a spurious `idle` or error; transport/timeout failures raise `DriverError`. Non-handoff `turn/start` requests `"summary": "detailed"` (handoffs omit `"summary"`). `item/agentMessage/delta` and `item/reasoning/summaryTextDelta` stream into chat, inserting a single `"\n\n"` separator when `summaryIndex` advances across streamed parts. A different live item closes any superseded text or thinking stream without writing its partial text. Turn completion still saves a tail stream with no successor. Commands, file edits and MCP calls have paired tool results and drive `status` `phase` between `"tool"` and `"model"`. While a `commandExecution` item is open, `item/commandExecution/outputDelta` and `item/commandExecution/terminalInteraction` (`[stdin] <text>\n`) clear `retrying` and emit live `tool_output` events without writing to `state/codex/<session id>.jsonl` until `item/completed`. `error` notifications with `willRetry: true` emit `status {busy: true, phase: "retrying", detail}` (formatted single-line up to 200 chars, cleared on the next forward-progress notification) without emitting a driver `error` event; `error` with `willRetry: false` attaches to the active turn for `turn/completed(failed)` or emits `error` immediately outside a turn. `turn/interrupt` interrupts the active turn.
- Model and effort changes apply on the next turn. Stop/Resume retains board settings.
- Codex reports 5-hour and weekly plan windows through `account/rateLimits/read` and `account/rateLimits/updated`. The driver records per-turn increments from native cumulative token usage and uses the last request's counts for context fill. Known models have standard short-context API cost estimates.
- Codex reports a single native boundary per compacted turn. Matching context compaction start and completion notifications supply elapsed time when available.
- Safe compact saves the thread checkpoint and board transcript, then starts a fresh thread. Restore uses `thread/fork` through a saved turn checkpoint, or starts a new empty native thread for a snapshot taken before the first turn. The board transcript starts from the saved copy. A nonempty restore requires the original native thread in Codex storage. Child forks copy the board transcript through the byte offset saved with the native checkpoint. For a legacy checkpoint without an offset, Reload the source or Resume it if stopped to start a runner with current code, then complete a turn before forking. Ordinary snapshot restore still accepts legacy checkpoints.
- Codex exposes some child-thread telemetry. The board's targeted subagent send and stop controls require lifecycle support beyond that telemetry. The app-server process commands manage caller-owned commands, so there is no control for moving an already-running model tool to the background.
- Stop/Resume retains the native thread ID in `state/codex/<session id>.json`. Take over of a CLI in a screen requires a unique writable rollout in the same Codex home. The runner resumes that thread and loads its prior text messages into chat.
- Take over lists a managed Codex TUI when its own daemon holds one matching top-level rollout. It waits for the CLI's current turn to end, then signals the TUI. After the writer closes it quits the old screen and starts the runner. If release exceeds `FLOTILLA_CODEX_DAEMON_RELEASE_SECONDS` (90 seconds by default), retry the same screen on the running board. A daemon started elsewhere does not provide a process-local association to the TUI. A same-screen daemon with multiple matching rollouts requires `flotilla take-over SCREEN --thread-id UUID`.


## Peer input

`peer_input` marks drivers that accept peer messages. Serve defers initial FYIs while the recipient is idle. The runner can recheck idle state before calling the driver and recognize a repeated initial message ID. Once accepted, the driver handles the peer block through its existing input path. A recorded delivery receipt does not imply that the model has consumed the block.

## Inspector evidence

After a successful launch the driver retains the supplied MCP names and appendix channel.
Claude uses `system_prompt.append`, Codex uses `developerInstructions` and Antigravity uses
`_meta.antigravity.systemPrompt.append`. OpenCode uses `session/prompt` for pending instructions. Ordinary OpenCode resumes and Antigravity delegate loads report
`none`. Delegate clients keep the exact appendix sent on that launch. The delegate manager
keeps it in memory when the client ends. A new client supplies its own evidence. The runner
records the shim directories prepended at startup. These fields describe configuration only.
